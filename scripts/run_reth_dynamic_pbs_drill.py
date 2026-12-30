#!/usr/bin/env python3
"""Multi-Regime Osaka Anvil Mainnet Fork Drill for Dynamic Route-Arbiter -> PBS Shadow Router.

Rehearses end-to-end dynamic cross-venue route arbitration (``reth_burn_arbiter``),
fail-closed route-to-PBS-mode selection & atomic anti-self-bid locking (``reth_arbiter_pbs``),
hard PBS envelope policy validation & redacted ``eth_callBundle`` / ``mev_simBundle`` payload
construction (``pbs_bundle``), and actual Osaka EVM execution against Ethereum Mainnet bytecode
on a pinned loopback Anvil fork (``evm_snapshot`` / ``evm_revert``).

On the forked Anvil block, the drill:
1. Verifies runtime bytecode & SHA-256 digests for ``rETH``, ``Ekubo Core``,
   ``Uniswap v4 PoolManager``, and ``wstETH``, reads ``rETH`` exchange rate, deploys
   ``OasisAtomicRethBurnExecutor`` with ``0 wei`` starting inventory and owner approvals for
   Ekubo ``0xb89fdd4f`` and UniV4 ``0xf24af07c``, and captures a pristine ``evm_snapshot``.
2. Quotes LIVE on-chain state via read-only ``eth_call`` for BOTH direct ``Ekubo 0x964a1828``
   (exact-out ``probe_size_reth_wei``) AND two-hop ``Ekubo 0xb89fdd4f -> UniV4 0xf24af07c``
   (exact-out ``probe_size_reth_wei``), constructs the ``light_inventory`` candidate when
   ``inventory_reth_wei >= probe_size_reth_wei``, and computes exact rational pairwise base-fee
   crossovers (``compute_base_fee_crossover_wei``).
3. Executes 3 isolated scenarios from restored snapshots (each with a fresh ``AntiSelfBidLedger``
   enforcing ``self_bid_collisions_admitted == 0``):
   - ``regime_low_base_fee``: below crossover (auto-bracketed when enabled); dynamically selects
     the highest-EV route (typically ``wsteth_two_hop`` -> ``atomic_wsteth_two_hop``), locks the
     epoch, executes the signed tx on Osaka Anvil, verifies ``status == 1``, ``0 wei`` residuals
     across ETH/rETH/wstETH/coinbase/operator, and proves the rival route is rejected with
     ``submission_in_flight_locked``.
   - ``regime_normal_base_fee``: above ``direct_single vs wsteth_two_hop`` crossover; dynamically
     flips to ``direct_single`` (``atomic_ekubo``), locks the epoch, executes on Osaka Anvil,
     verifies ``status == 1`` and ``0 wei`` residuals, and proves the rival route is rejected with
     ``submission_in_flight_locked``.
   - ``regime_high_base_fee_inventory``: above ``direct_single vs light_inventory`` crossover;
     dynamically flips to ``light_inventory`` (``inventory``), builds & validates the redacted
     ``inventory`` shadow PBS envelope, locks ``AntiSelfBidLedger``, proves BOTH competing
     ``atomic_ekubo`` and ``atomic_wsteth_two_hop`` routes are rejected with
     ``submission_in_flight_locked``, and when ``--execute-inventory-onchain`` is enabled deploys
     ``OasisInventoryBurnExecutor``, funds it from a non-DEX Ethereum Mainnet ``rETH`` vault
     before snapshotting, executes ``executeInventoryBurnExact`` on Osaka Anvil, and verifies
     ``status == 1``, canonical ``TokensBurned``, ``1 wei`` warm dust sentinel preservation, and
     ``0 wei`` residuals across executor ETH/rETH, coinbase, and operator.

Security & authority invariants:
- Uses ONLY runtime ephemeral keys (``Account.create()``), never reads ``.env``.
- Binds Anvil strictly to ``127.0.0.1`` and never broadcasts externally.
- Never writes raw signed transaction hex to stdout, logs, or JSON reports.
- 100% pure ``int`` / ``Fraction`` arithmetic in all calculations and outputs (ZERO floats).
- Locks ``shadow_only: true``, ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

# Allow running directly as `python scripts/run_reth_dynamic_pbs_drill.py`.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.exceptions import ContractLogicError, Web3Exception
from web3.types import RPCEndpoint

from oasis_agent import commands
from oasis_agent.fastpath.bridge import (
    LIB_ENV_VAR,
    FastpathBridge,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.opportunity_lifecycle import (
    DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    OpportunityLifecycleModel,
)
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES,
    ATOMIC_EKUBO_BURN_PACKED1_SELECTOR,
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR,
    DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    DEFAULT_MAX_BRIBE_WEI,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ETHEREUM_MAINNET_CHAIN_ID,
    INVENTORY_BURN_PACKED2_CALLDATA_BYTES,
    INVENTORY_BURN_PACKED2_SELECTOR,
    INVENTORY_PACKED_0D_SELECTOR,
    INVENTORY_PACKED_1D_SELECTOR,
    AtomicEkuboBurnPackedIntent,
    AtomicWstethTwoHopBurnPackedIntent,
    BundleSimulationResult,
    InventoryBurnPackedIntent,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    WstethTwoHopBurnIntent,
    build_wsteth_two_hop_bundle_envelope,
    encode_wsteth_two_hop_burn_calldata,
    reconcile_bundle_simulation,
)
from oasis_agent.fastpath.pbs_bundle import (
    encode_atomic_ekubo_burn_packed_calldata as _pbs_encode_atomic_ekubo_burn_packed_calldata,
)
from oasis_agent.fastpath.pbs_bundle import (
    encode_atomic_wsteth_two_hop_packed_calldata as _pbs_encode_atomic_twohop_packed_calldata,
)
from oasis_agent.fastpath.pbs_bundle import (
    encode_inventory_burn_packed_calldata as _pbs_encode_inventory_burn_packed_calldata,
)
from oasis_agent.fastpath.pbs_bundle import (
    pack_atomic_ekubo_burn_words as _pbs_pack_atomic_ekubo_burn_words,
)
from oasis_agent.fastpath.pbs_bundle import (
    pack_atomic_wsteth_two_hop_words as _pbs_pack_atomic_wsteth_two_hop_words,
)
from oasis_agent.fastpath.pbs_bundle import (
    pack_inventory_burn_words as _pbs_pack_inventory_burn_words,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES,
    CANONICAL_ROCKET_INFLOW_CODEHASHES,
    DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_MAX_UINT64,
    INVENTORY_RAW_FALLBACK_MAX_UINT80,
    ROCKET_MEGAPOOL_CODEHASH,
    ROCKET_MINIPOOL_LEGACY_CODEHASH,
    ROCKET_MINIPOOL_V3_CODEHASH,
    ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    SUPPORTED_INVENTORY_CALL_STYLES,
    ArbiterPbsSelection,
    CompetingRouteBlockCheck,
    InventoryCallStyle,
    RustArbiterBridge,
    apply_lifecycle_model_to_candidates,
    decode_inventory_burn_raw_fallback_calldata,
    encode_inventory_burn_raw_fallback_calldata,
    load_and_verify_lifecycle_model_json,
    resolve_verified_lifecycle_model,
    select_and_lock_pbs_route,
    verify_competing_route_blocked,
    verify_decision_with_rust_arbiter,
    verify_selection_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    WAD,
    AntiSelfBidLedger,
    RethBurnArbitrationDecision,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_AMOUNT_UNIT
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    ROCKET_TOKEN_RETH_ADDRESS,
    UNIV3_100_POOL_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    WSTETH_ADDRESS,
    _assert_loopback_w3_provider,
    _assert_no_floats,
    _assert_no_raw_tx_leak,
    _build_atomic_contract_fn,
    _build_optimal_access_list,
    _call_setup_fn,
    _deploy_atomic_executor,
    _deploy_executor,
    _encode_calldata,
    _find_free_port,
    _receipt_tx_hash_hex,
    _rpc_request,
    _sign_eip1559_tx,
    build_anvil_command,
    derive_ekubo_pool_id,
    derive_univ4_pool_id,
    extract_all_tokens_burned_events,
    extract_ekubo_swap_event,
    extract_erc20_transfer_event,
    extract_univ4_swap_event,
    load_atomic_executor_artifact,
    load_executor_artifact,
    parse_minipools_arg,
    parse_pool_config,
    parse_sqrt_price_limit_x96,
    parse_sqrt_ratio_limit,
    redact_url_for_log,
    resolve_anvil_backend,
    validate_fork_url,
)

DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
RUST_FASTPATH_LIB_ENV: Final[str] = "OASIS_FASTPATH_LIB"

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
_SUPPORTED_HARDFORKS: Final[tuple[str, ...]] = ("osaka", "prague", "cancun")
_DEFAULT_HARDFORK: Final[str] = "osaka"
_DEFAULT_FORK_URL: Final[str] = "https://eth.drpc.org"
_DEFAULT_FORK_BLOCK: Final[int] = 26_715_160
_DEFAULT_DOCKER_IMAGE: Final[str] = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_ARTIFACTS_DIR: Final[Path] = Path("contracts/out")
_DEFAULT_STARTUP_TIMEOUT_S: Final[int] = 45

_DEFAULT_FUND_RETH_COLLATERAL_WEI: Final[int] = 200_000_000_000_000_000
_DEFAULT_PROBE_SIZE_RETH_WEI: Final[int] = 100_000_000_000_000_000
_DEFAULT_BRIBE_WEI: Final[int] = 100_000_000_000_000
_DEFAULT_INVENTORY_RETH_WEI: Final[int] = 200_000_000_000_000_000
_DEFAULT_INVENTORY_REFILL_COST_BPS: Final[int] = 5
_DEFAULT_LOW_BASE_FEE_WEI: Final[int] = 10_000_000
_DEFAULT_NORMAL_BASE_FEE_WEI: Final[int] = 100_000_000
_DEFAULT_HIGH_BASE_FEE_WEI: Final[int] = 2_000_000_000

_DEFAULT_BUNDLE_GAS_LIMIT: Final[int] = 1_000_000
_ADMITTED_FEE_MULTIPLIER_BPS: Final[int] = 11_250
_ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
_MAX_INT128: Final[int] = (1 << 127) - 1
_MAX_UINT96: Final[int] = (1 << 96) - 1
_MAX_UINT64: Final[int] = (1 << 64) - 1
_EKUBO_IS_TOKEN1_BIT: Final[int] = 1 << 31
_SUPPORTED_INVENTORY_CALL_STYLES: Final[tuple[str, ...]] = SUPPORTED_INVENTORY_CALL_STYLES
_SUPPORTED_ATOMIC_CALL_STYLES: Final[tuple[str, ...]] = ("struct", "packed")
_MAX_INVENTORY_SENTINEL_WEI: Final[int] = 1_000_000_000
_MAX_FUND_MINIPOOLS_WEI: Final[int] = 100_000_000_000_000_000_000

_DIRECT_EKUBO_POOL_CONFIG_HEX: Final[str] = (
    "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
)
_DEFAULT_SQRT_RATIO_LIMIT_HEX: Final[str] = "0x00000000400065a8177fae27"
_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96: Final[str] = "4295128740"

_ERR_STRING_SELECTOR: Final[str] = "0x08c379a0"
_ERR_PANIC_SELECTOR: Final[str] = "0x4e487b71"
_ERR_INSUFFICIENT_BURN_PROCEEDS_SELECTOR: Final[str] = (
    "0x" + keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4].hex()
)
_KNOWN_EXECUTOR_ERRORS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "0x" + keccak(sig.encode("ascii"))[:4].hex(): (name, types)
    for sig, name, types in (
        ("ZeroAddress()", "ZeroAddress", ()),
        ("ZeroAmount()", "ZeroAmount", ()),
        ("NoStateChange()", "NoStateChange", ()),
        ("InvalidPackedParams()", "InvalidPackedParams", ()),
        (
            "ConfigValueOutOfBounds(uint256,uint256)",
            "ConfigValueOutOfBounds",
            ("uint256", "uint256"),
        ),
        ("ExecutorPaused()", "ExecutorPaused", ()),
        ("ReentrantCall()", "ReentrantCall", ()),
        ("UnauthorizedOperator(address)", "UnauthorizedOperator", ("address",)),
        ("DeadlinePassed(uint64)", "DeadlinePassed", ("uint64",)),
        ("TooManyMinipools(uint256)", "TooManyMinipools", ("uint256",)),
        ("UnapprovedMinipool(address)", "UnapprovedMinipool", ("address",)),
        ("BribeExceedsCap(uint256,uint256)", "BribeExceedsCap", ("uint256", "uint256")),
        ("InvalidPoolConfig()", "InvalidPoolConfig", ()),
        ("DisallowedEkuboExtension(address)", "DisallowedEkuboExtension", ("address",)),
        ("ZeroSqrtRatioLimit()", "ZeroSqrtRatioLimit", ()),
        ("InsufficientRethOut(uint256,uint256)", "InsufficientRethOut", ("uint256", "uint256")),
        (
            "InsufficientBurnProceeds(uint256,uint256)",
            "InsufficientBurnProceeds",
            ("uint256", "uint256"),
        ),
        ("InsufficientEthOut(uint256,uint256)", "InsufficientEthOut", ("uint256", "uint256")),
        (
            "InsufficientNetEthAfterBribe(uint256,uint256,uint256)",
            "InsufficientNetEthAfterBribe",
            ("uint256", "uint256", "uint256"),
        ),
        (
            "InsufficientRethForSentinel(uint256,uint256,uint256)",
            "InsufficientRethForSentinel",
            ("uint256", "uint256", "uint256"),
        ),
        (
            "InsufficientEthForSentinel(uint256,uint256,uint256)",
            "InsufficientEthForSentinel",
            ("uint256", "uint256", "uint256"),
        ),
        (
            "TwoHopEthOwedExceedsMax(uint256,uint256)",
            "TwoHopEthOwedExceedsMax",
            ("uint256", "uint256"),
        ),
        ("BribeTransferFailed()", "BribeTransferFailed", ()),
        ("EthTransferFailed()", "EthTransferFailed", ()),
        ("EkuboPaymentFailed()", "EkuboPaymentFailed", ()),
    )
}
_INVENTORY_EXACT_TUPLE_ABI: Final[str] = "(uint64,uint256,uint256,uint256,uint256,address[])"
_INVENTORY_EXACT_SELECTOR: Final[bytes] = keccak(
    f"executeInventoryBurnExact({_INVENTORY_EXACT_TUPLE_ABI})".encode("ascii")
)[:4]
_INVENTORY_PACKED_SELECTOR: Final[bytes] = INVENTORY_PACKED_0D_SELECTOR
_INVENTORY_PACKED_0D_CALLDATA_BYTES: Final[int] = 68
_INVENTORY_PACKED1_SELECTOR: Final[bytes] = INVENTORY_PACKED_1D_SELECTOR
_INVENTORY_PACKED_1D_CALLDATA_BYTES: Final[int] = 100
_INVENTORY_PACKED2_SELECTOR: Final[bytes] = INVENTORY_BURN_PACKED2_SELECTOR
_INVENTORY_PACKED2_CALLDATA_BYTES: Final[int] = INVENTORY_BURN_PACKED2_CALLDATA_BYTES
_ATOMIC_EKUBO_PACKED_SELECTOR: Final[bytes] = ATOMIC_EKUBO_PACKED_SELECTOR
_ATOMIC_EKUBO_PACKED_CALLDATA_BYTES: Final[int] = ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
_ATOMIC_EKUBO_PACKED1_SELECTOR: Final[bytes] = ATOMIC_EKUBO_BURN_PACKED1_SELECTOR
_ATOMIC_EKUBO_PACKED1_CALLDATA_BYTES: Final[int] = ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES
_ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR: Final[bytes] = ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR
_ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES: Final[int] = (
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
)
_ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR: Final[bytes] = ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
_ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES: Final[int] = (
    ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES
)
_INVENTORY_MAX_MINIPOOLS: Final[int] = 8
_INVENTORY_REQUIRED_SETUP_FNS: Final[frozenset[str]] = frozenset(
    {
        "executeInventoryBurn",
        "executeInventoryBurnExact",
        "setOperator",
        "setApprovedMinipool",
        "setEnforceMinipoolAllowlist",
        "enforceMinipoolAllowlist",
        "maxBribeWei",
        "minDustSentinelWei",
    }
)

# Real non-DEX Ethereum Mainnet rETH vaults probed in order when funding OasisInventoryBurnExecutor
# before snapshotting. NEVER includes EKUBO_CORE, UNIV4_POOL_MANAGER, or UniV3 pools so DEX pool
# state remains 100% untouched.
NON_DEX_RETH_DONOR_CANDIDATES: Final[tuple[str, ...]] = (
    "0xCc9EE9483f662091a1de4795249E24aC0aC2630f",  # Aave v3 aEthrETH
    "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb",  # Morpho Blue
    "0xA17581A9E3356d9A858b789D68B4d866e593aE94",  # Compound v3 cWETHv3
    "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2",  # EigenLayer rETH Strategy
    "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Balancer V2 Vault
    "0x000000003f645570B6f04a9dB0F0623c96A2b081",  # Known non-DEX rETH holder
)

_RETH_QUOTE_ABI: Final[list[dict[str, Any]]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "transfer",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "type": "function",
        "name": "getEthValue",
        "stateMutability": "view",
        "inputs": [{"name": "_rethAmount", "type": "uint256"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getExchangeRate",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getTotalCollateral",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

_ERC20_BALANCE_ABI: Final[list[dict[str, Any]]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


def _authority_flags() -> dict[str, bool]:
    return {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _require_strict_int(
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


def _ceil_div(numerator: int, denominator: int) -> int:
    return (numerator + denominator - 1) // denominator


def _median_int(values: Sequence[int]) -> int:
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return 0
    mid = count // 2
    if count % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


def init_rust_arbiter_bridge(
    rust_bridge: RustArbiterBridge | None = None,
) -> RustArbiterBridge:
    """Resolve and validate a single compiled Rust ``FastpathBridge`` fail-closed."""
    if rust_bridge is not None:
        if (
            isinstance(rust_bridge, FastpathBridge)
            and getattr(rust_bridge, "_arbitrate_reth_burn_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {rust_bridge.lib_path} lacks oasis_arbitrate_reth_burn_json export"
            )
        return rust_bridge

    if os.environ.get(LIB_ENV_VAR):
        bridge = FastpathBridge()
    else:
        alt_env = os.environ.get(RUST_FASTPATH_LIB_ENV)
        if alt_env:
            bridge = FastpathBridge(lib_path=Path(alt_env).expanduser())
        else:
            bridge = FastpathBridge()

    if getattr(bridge, "_arbitrate_reth_burn_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_arbitrate_reth_burn_json export"
        )
    return bridge


def encode_inventory_burn_exact_calldata(
    *,
    deadline: int,
    reth_burn_wei: int,
    min_eth_out_wei: int,
    bribe_wei: int,
    min_net_eth_after_bribe_wei: int,
    minipools: Sequence[str] = (),
) -> str:
    """Pure-integer ABI encoder for `OasisInventoryBurnExecutor.executeInventoryBurnExact`."""
    dl = _require_strict_int(deadline, "deadline", low=1, high=_MAX_UINT64)
    burn = _require_strict_int(reth_burn_wei, "reth_burn_wei", low=1)
    min_eth = _require_strict_int(min_eth_out_wei, "min_eth_out_wei", low=0)
    bribe = _require_strict_int(bribe_wei, "bribe_wei", low=0)
    min_net = _require_strict_int(min_net_eth_after_bribe_wei, "min_net_eth_after_bribe_wei", low=0)
    mps = [Web3.to_checksum_address(normalize_address(addr)) for addr in minipools]
    encoded = abi_encode(
        [_INVENTORY_EXACT_TUPLE_ABI],
        [(dl, burn, min_eth, bribe, min_net, mps)],
    )
    return "0x" + (_INVENTORY_EXACT_SELECTOR + encoded).hex()


def _coerce_packed_pool_config_hex(pool_config: bytes | str, name: str) -> str:
    """Coerce a 32-byte bytes/bytearray or hex str poolConfig into lowercase 0x-prefixed hex."""
    if isinstance(pool_config, str):
        pool_cfg_bytes = parse_pool_config(pool_config)
    elif isinstance(pool_config, bytes | bytearray):
        pool_cfg_bytes = bytes(pool_config)
        if len(pool_cfg_bytes) != 32:
            raise ValueError(f"{name} must be 32 bytes, got {len(pool_cfg_bytes)}")
    else:
        raise TypeError(
            f"{name} must be bytes or 32-byte hex str, got {type(pool_config).__name__}"
        )
    return "0x" + pool_cfg_bytes.hex()


def pack_inventory_burn_words(
    *,
    deadline: int,
    reth_burn_wei: int,
    min_eth_out_wei: int,
    bribe_wei: int,
    min_net_eth_after_bribe_wei: int,
) -> tuple[int, int]:
    """Pack inventory burn parameters into canonical ``(word0, word1)`` uint256 words.

    Delegates to ``oasis_agent.fastpath.pbs_bundle.pack_inventory_burn_words``.
    """
    intent = InventoryBurnPackedIntent(
        deadline=deadline,
        reth_burn_amount_wei=reth_burn_wei,
        min_eth_out_wei=min_eth_out_wei,
        bribe_wei=bribe_wei,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
    )
    return _pbs_pack_inventory_burn_words(intent)


def encode_inventory_burn_packed_calldata(
    *,
    deadline: int,
    reth_burn_wei: int,
    min_eth_out_wei: int,
    bribe_wei: int,
    min_net_eth_after_bribe_wei: int,
    minipools: Sequence[str] = (),
) -> str:
    """Pure-integer ABI encoder for packed inventory burn (68B 0d / 100B 1d / 132B 2d).

    Delegates to ``oasis_agent.fastpath.pbs_bundle.encode_inventory_burn_packed_calldata``.
    """
    if isinstance(minipools, str | bytes):
        raise TypeError("minipools must be a sequence of addresses, not str/bytes")
    intent = InventoryBurnPackedIntent(
        deadline=deadline,
        reth_burn_amount_wei=reth_burn_wei,
        min_eth_out_wei=min_eth_out_wei,
        bribe_wei=bribe_wei,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
        minipools=tuple(minipools),
    )
    return "0x" + _pbs_encode_inventory_burn_packed_calldata(intent).hex()


def pack_atomic_ekubo_words(
    *,
    abs_swap_amount_wei: int,
    sqrt_ratio_limit: int,
    bribe_wei: int,
    min_reth_out_wei: int,
    deadline: int,
    min_net_eth_after_bribe_wei: int,
    skip_ahead: int = 0,
) -> tuple[int, int]:
    """Pack exact-out atomic Ekubo burn parameters into canonical ``(word0, word1)`` words.

    Delegates to ``oasis_agent.fastpath.pbs_bundle.pack_atomic_ekubo_burn_words``.
    """
    intent = AtomicEkuboBurnPackedIntent(
        pool_config=_DIRECT_EKUBO_POOL_CONFIG_HEX,
        abs_swap_amount_wei=abs_swap_amount_wei,
        sqrt_ratio_limit=sqrt_ratio_limit,
        bribe_wei=bribe_wei,
        min_reth_out_wei=min_reth_out_wei,
        deadline=deadline,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
        skip_ahead=skip_ahead,
    )
    return _pbs_pack_atomic_ekubo_burn_words(intent)


def encode_atomic_ekubo_packed_calldata(
    *,
    pool_config: bytes | str,
    abs_swap_amount_wei: int,
    sqrt_ratio_limit: int,
    bribe_wei: int,
    min_reth_out_wei: int,
    deadline: int,
    min_net_eth_after_bribe_wei: int,
    skip_ahead: int = 0,
    minipools: Sequence[str] = (),
) -> str:
    """Pure-integer ABI encoder for `executeAtomicBurnEkuboPacked` (100B 0d) / `Packed1` (132B 1d).

    Delegates to ``oasis_agent.fastpath.pbs_bundle.encode_atomic_ekubo_burn_packed_calldata``.
    """
    if isinstance(minipools, str | bytes):
        raise TypeError("minipools must be a sequence of addresses, not str/bytes")
    pool_cfg_hex = _coerce_packed_pool_config_hex(pool_config, "pool_config")
    intent = AtomicEkuboBurnPackedIntent(
        pool_config=pool_cfg_hex,
        abs_swap_amount_wei=abs_swap_amount_wei,
        sqrt_ratio_limit=sqrt_ratio_limit,
        bribe_wei=bribe_wei,
        min_reth_out_wei=min_reth_out_wei,
        deadline=deadline,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
        skip_ahead=skip_ahead,
        minipools=tuple(minipools),
    )
    return "0x" + _pbs_encode_atomic_ekubo_burn_packed_calldata(intent).hex()


def pack_atomic_wsteth_two_hop_words(
    *,
    intermediate_token: str,
    univ4_fee: int,
    univ4_tick_spacing: int,
    ekubo_skip_ahead: int = 0,
    reth_out_wei: int,
    ekubo_sqrt_ratio_limit: int,
    bribe_wei: int,
    max_eth_owed_wei: int,
    min_reth_out_wei: int,
    deadline: int,
    univ4_sqrt_price_limit_x96: int,
    min_net_eth_after_bribe_wei: int,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
) -> tuple[int, int, int, int]:
    """Pack hookless two-hop atomic burn parameters into canonical ``(word0..word3)`` words.

    Delegates to ``oasis_agent.fastpath.pbs_bundle.pack_atomic_wsteth_two_hop_words``.
    """
    if not isinstance(intermediate_token, str):
        raise TypeError(f"intermediate_token must be str, got {type(intermediate_token).__name__}")
    if not isinstance(reth_address, str):
        raise TypeError(f"reth_address must be str, got {type(reth_address).__name__}")
    intent = AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        intermediate_token=intermediate_token,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        ekubo_skip_ahead=ekubo_skip_ahead,
        reth_out_wei=reth_out_wei,
        ekubo_sqrt_ratio_limit=ekubo_sqrt_ratio_limit,
        bribe_wei=bribe_wei,
        max_eth_owed_wei=max_eth_owed_wei,
        min_reth_out_wei=min_reth_out_wei,
        deadline=deadline,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
        reth_address=reth_address,
    )
    return _pbs_pack_atomic_wsteth_two_hop_words(intent)


def encode_atomic_wsteth_two_hop_packed_calldata(
    *,
    ekubo_pool_config: bytes | str,
    intermediate_token: str,
    univ4_fee: int,
    univ4_tick_spacing: int,
    ekubo_skip_ahead: int = 0,
    reth_out_wei: int,
    ekubo_sqrt_ratio_limit: int,
    bribe_wei: int,
    max_eth_owed_wei: int,
    min_reth_out_wei: int,
    deadline: int,
    univ4_sqrt_price_limit_x96: int,
    min_net_eth_after_bribe_wei: int,
    univ4_hooks: str = _ZERO_ADDRESS,
    minipools: Sequence[str] = (),
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
) -> str:
    """Pure-integer ABI encoder for packed wstETH two-hop burn (164B 0d / 196B 1d).

    Delegates to ``oasis_agent.fastpath.pbs_bundle.encode_atomic_wsteth_two_hop_packed_calldata``.
    """
    if isinstance(minipools, str | bytes):
        raise TypeError("minipools must be a sequence of addresses, not str/bytes")
    if not isinstance(univ4_hooks, str):
        raise TypeError(f"univ4_hooks must be str, got {type(univ4_hooks).__name__}")
    if not isinstance(intermediate_token, str):
        raise TypeError(f"intermediate_token must be str, got {type(intermediate_token).__name__}")
    if not isinstance(reth_address, str):
        raise TypeError(f"reth_address must be str, got {type(reth_address).__name__}")
    pool_cfg_hex = _coerce_packed_pool_config_hex(ekubo_pool_config, "ekubo_pool_config")
    intent = AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=pool_cfg_hex,
        intermediate_token=intermediate_token,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        ekubo_skip_ahead=ekubo_skip_ahead,
        reth_out_wei=reth_out_wei,
        ekubo_sqrt_ratio_limit=ekubo_sqrt_ratio_limit,
        bribe_wei=bribe_wei,
        max_eth_owed_wei=max_eth_owed_wei,
        min_reth_out_wei=min_reth_out_wei,
        deadline=deadline,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        min_net_eth_after_bribe_wei=min_net_eth_after_bribe_wei,
        univ4_hooks=univ4_hooks,
        minipools=tuple(minipools),
        reth_address=reth_address,
    )
    return "0x" + _pbs_encode_atomic_twohop_packed_calldata(intent).hex()


def _contract_abi_has_function(contract: Any, fn_name: str) -> bool:
    """Return True iff ``contract.abi`` declares a function named ``fn_name``."""
    abi = getattr(contract, "abi", None)
    if not isinstance(abi, Sequence) or isinstance(abi, (str, bytes)):
        return False
    return any(
        isinstance(item, Mapping) and item.get("type") == "function" and item.get("name") == fn_name
        for item in abi
    )


def _contract_abi_has_fallback(contract: Any) -> bool:
    """Return True iff ``contract.abi`` declares a ``fallback()`` entrypoint."""
    abi = getattr(contract, "abi", None)
    if not isinstance(abi, Sequence) or isinstance(abi, (str, bytes)):
        return False
    return any(isinstance(item, Mapping) and item.get("type") == "fallback" for item in abi)


def select_non_dex_reth_donor(
    reth_contract: Any,
    *,
    amount_wei: int,
    donor_candidates: Sequence[str] = NON_DEX_RETH_DONOR_CANDIDATES,
    forbidden_dex_addresses: Sequence[str] = (),
) -> str:
    """Select a non-DEX Ethereum Mainnet ``rETH`` donor holding at least ``amount_wei``.

    Fail-closed rejects any candidate matching Ekubo Core, Uniswap v4 PoolManager, Uniswap v3
    rETH/WETH pool, or any caller-specified DEX address so DEX pool state is 100% untouched.
    """
    required_wei = _require_strict_int(amount_wei, "amount_wei", low=1)
    if not donor_candidates:
        raise ValueError("donor_candidates must be non-empty")

    forbidden_norm = {
        normalize_address(EKUBO_CORE_ADDRESS),
        normalize_address(UNIV4_POOL_MANAGER_ADDRESS),
        normalize_address(UNIV3_100_POOL_ADDRESS),
        *(normalize_address(addr) for addr in forbidden_dex_addresses),
    }

    checked: list[str] = []
    for raw_candidate in donor_candidates:
        cand_norm = normalize_address(raw_candidate)
        if cand_norm == _ZERO_ADDRESS:
            raise ValueError("rETH donor candidate must not be the zero address")
        if cand_norm in forbidden_norm:
            raise ValueError(f"forbidden DEX address cannot be used as rETH donor: {cand_norm}")
        donor_cs = Web3.to_checksum_address(cand_norm)
        bal = int(reth_contract.functions.balanceOf(donor_cs).call())
        checked.append(f"{donor_cs}={bal}")
        if bal >= required_wei:
            return donor_cs

    raise RuntimeError(
        f"no non-DEX rETH donor holds >= {required_wei} wei on fork (checked: {', '.join(checked)})"
    )


def fund_inventory_executor_reth_from_non_dex_donor(
    w3: Web3,
    *,
    reth_contract: Any,
    inventory_executor_cs: str,
    amount_wei: int,
    donor_candidates: Sequence[str] = NON_DEX_RETH_DONOR_CANDIDATES,
    forbidden_dex_addresses: Sequence[str] = (),
) -> str:
    """Fund ``OasisInventoryBurnExecutor`` with real ``rETH`` via non-DEX Anvil impersonation.

    Leaves DEX pool balances strictly unchanged and verifies exact post-transfer rETH balance
    before the caller captures ``evm_snapshot``.
    """
    required_wei = _require_strict_int(amount_wei, "amount_wei", low=1)
    inv_exec_cs = Web3.to_checksum_address(normalize_address(inventory_executor_cs))
    pre_inv_bal = int(reth_contract.functions.balanceOf(inv_exec_cs).call())
    if pre_inv_bal != 0:
        raise RuntimeError(
            f"inventory executor must start with 0 wei rETH before funding, got {pre_inv_bal}"
        )

    dex_cs_list = [
        Web3.to_checksum_address(normalize_address(addr)) for addr in forbidden_dex_addresses
    ]
    dex_pre_balances = {
        dex_cs: int(reth_contract.functions.balanceOf(dex_cs).call()) for dex_cs in dex_cs_list
    }

    donor_cs = Web3.to_checksum_address(
        select_non_dex_reth_donor(
            reth_contract,
            amount_wei=required_wei,
            donor_candidates=donor_candidates,
            forbidden_dex_addresses=forbidden_dex_addresses,
        )
    )

    donor_eth_before = int(w3.eth.get_balance(donor_cs))
    _rpc_request(w3, "anvil_setBalance", [donor_cs, hex(donor_eth_before + 10 * 10**18)])
    _rpc_request(w3, "anvil_impersonateAccount", [donor_cs])
    try:
        latest_block = w3.eth.get_block("latest")
        base_fee = int(latest_block.get("baseFeePerGas", 0))
        tx = reth_contract.functions.transfer(inv_exec_cs, required_wei).build_transaction(
            {
                "from": donor_cs,
                "chainId": ETHEREUM_MAINNET_CHAIN_ID,
                "nonce": int(w3.eth.get_transaction_count(donor_cs)),
                "gas": 250_000,
                "maxFeePerGas": max(base_fee * 2 + 1_000_000_000, 2_000_000_000),
                "maxPriorityFeePerGas": 0,
            }
        )
        tx_hash = w3.eth.send_transaction(tx)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
        if int(receipt["status"]) != 1:
            raise RuntimeError(
                f"impersonated rETH funding transfer from {donor_cs} reverted "
                f"(status={receipt['status']})"
            )
    finally:
        _rpc_request(w3, "anvil_stopImpersonatingAccount", [donor_cs])

    funded_bal = int(reth_contract.functions.balanceOf(inv_exec_cs).call())
    if funded_bal != required_wei:
        raise RuntimeError(
            f"inventory executor rETH balance mismatch after funding: "
            f"expected {required_wei}, got {funded_bal}"
        )

    for dex_cs, expected_bal in dex_pre_balances.items():
        after_bal = int(reth_contract.functions.balanceOf(dex_cs).call())
        if after_bal != expected_bal:
            raise RuntimeError(
                f"DEX pool {dex_cs} rETH balance contaminated during inventory funding: "
                f"before={expected_bal}, after={after_bal}"
            )
    return donor_cs


def _validate_atomic_executor_abi(
    atomic_abi: Sequence[Mapping[str, Any]],
    *,
    atomic_allow_canonical_minipool_codehash: bool,
) -> None:
    """Fail-closed verify compiled ``OasisAtomicRethBurnExecutor`` ABI for enabled options."""
    if type(atomic_allow_canonical_minipool_codehash) is not bool:
        raise TypeError("atomic_allow_canonical_minipool_codehash must be a strict bool")
    if not atomic_allow_canonical_minipool_codehash:
        return
    fn_names = {
        item.get("name")
        for item in atomic_abi
        if isinstance(item, Mapping) and item.get("type") == "function"
    }
    if "setAllowCanonicalMinipoolCodehash" not in fn_names:
        raise RuntimeError(
            "OasisAtomicRethBurnExecutor artifact missing setAllowCanonicalMinipoolCodehash "
            "required for --atomic-allow-canonical-minipool-codehash"
        )
    if "enforceMinipoolAllowlist" not in fn_names and "setEnforceMinipoolAllowlist" not in fn_names:
        raise RuntimeError(
            "OasisAtomicRethBurnExecutor artifact missing enforceMinipoolAllowlist/"
            "setEnforceMinipoolAllowlist required for --atomic-allow-canonical-minipool-codehash"
        )


def deploy_atomic_executor_on_w3(
    w3: Web3,
    *,
    owner: Any,
    operator_cs: str,
    guardian_cs: str,
    treasury_cs: str,
    revenue_sink_cs: str,
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    wsteth_cs: str,
    artifacts_dir: Path,
    checksum_minipools: Sequence[str],
    target_bribe_cap_wei: int,
    twohop_pool_config_bytes: bytes | None = None,
    twohop_pool_key: tuple[str, str, int, int, str] | None = None,
    atomic_allow_canonical_minipool_codehash: bool = False,
    atomic_abi: Sequence[Mapping[str, Any]] | None = None,
    atomic_bin: str | None = None,
) -> Any:
    """Load, deploy, and configure ``OasisAtomicRethBurnExecutor`` fail-closed."""
    if type(atomic_allow_canonical_minipool_codehash) is not bool:
        raise TypeError("atomic_allow_canonical_minipool_codehash must be a strict bool")
    if atomic_abi is None or atomic_bin is None:
        loaded_abi, loaded_bin = load_atomic_executor_artifact(
            artifacts_dir,
            require_wsteth_two_hop=True,
        )
    else:
        loaded_abi = [dict(item) for item in atomic_abi]
        loaded_bin = atomic_bin
    if len(loaded_bin) <= 2:
        raise ValueError("OasisAtomicRethBurnExecutor deployment bytecode is empty")
    _validate_atomic_executor_abi(
        loaded_abi,
        atomic_allow_canonical_minipool_codehash=atomic_allow_canonical_minipool_codehash,
    )

    operator_norm_cs = Web3.to_checksum_address(normalize_address(operator_cs))
    guardian_norm_cs = Web3.to_checksum_address(normalize_address(guardian_cs))
    treasury_norm_cs = Web3.to_checksum_address(normalize_address(treasury_cs))
    revenue_sink_norm_cs = Web3.to_checksum_address(normalize_address(revenue_sink_cs))
    reth_norm_cs = Web3.to_checksum_address(normalize_address(reth_cs))
    ekubo_norm_cs = Web3.to_checksum_address(normalize_address(ekubo_cs))
    univ4_norm_cs = Web3.to_checksum_address(normalize_address(univ4_cs))
    wsteth_norm_cs = Web3.to_checksum_address(normalize_address(wsteth_cs))

    resolved_twohop_cfg = (
        parse_pool_config(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG)
        if twohop_pool_config_bytes is None
        else twohop_pool_config_bytes
    )
    resolved_twohop_key = (
        (
            wsteth_norm_cs,
            reth_norm_cs,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        if twohop_pool_key is None
        else twohop_pool_key
    )

    exec_contract = _deploy_atomic_executor(
        w3,
        owner,
        loaded_abi,
        loaded_bin,
        reth_address=reth_norm_cs,
        ekubo_core_address=ekubo_norm_cs,
        univ4_pool_manager_address=univ4_norm_cs,
        guardian_address=guardian_norm_cs,
        treasury_address=treasury_norm_cs,
        revenue_sink_address=revenue_sink_norm_cs,
    )
    _call_setup_fn(w3, owner, exec_contract.functions.setOperator(operator_norm_cs, True))
    if atomic_allow_canonical_minipool_codehash:
        canonical_already_enabled = (
            bool(exec_contract.functions.allowCanonicalMinipoolCodehash().call())
            if _contract_abi_has_function(exec_contract, "allowCanonicalMinipoolCodehash")
            else False
        )
        if not canonical_already_enabled:
            _call_setup_fn(
                w3,
                owner,
                exec_contract.functions.setAllowCanonicalMinipoolCodehash(True),
            )
        if _contract_abi_has_function(exec_contract, "allowCanonicalMinipoolCodehash") and not bool(
            exec_contract.functions.allowCanonicalMinipoolCodehash().call()
        ):
            raise RuntimeError(
                "OasisAtomicRethBurnExecutor allowCanonicalMinipoolCodehash readback was False "
                "after setAllowCanonicalMinipoolCodehash(True)"
            )
        if _contract_abi_has_function(exec_contract, "enforceMinipoolAllowlist"):
            if not bool(exec_contract.functions.enforceMinipoolAllowlist().call()):
                if not _contract_abi_has_function(exec_contract, "setEnforceMinipoolAllowlist"):
                    raise RuntimeError(
                        "OasisAtomicRethBurnExecutor artifact missing setEnforceMinipoolAllowlist "
                        "required for --atomic-allow-canonical-minipool-codehash"
                    )
                _call_setup_fn(
                    w3,
                    owner,
                    exec_contract.functions.setEnforceMinipoolAllowlist(True),
                )
            if not bool(exec_contract.functions.enforceMinipoolAllowlist().call()):
                raise RuntimeError(
                    "OasisAtomicRethBurnExecutor enforceMinipoolAllowlist readback was False "
                    "after setEnforceMinipoolAllowlist(True)"
                )
        else:
            _call_setup_fn(
                w3,
                owner,
                exec_contract.functions.setEnforceMinipoolAllowlist(True),
            )
        # Intentionally skip setApprovedMinipool(mp, True) when canonical codehash mode is
        # enabled so enforceMinipoolAllowlist stays True and canonical Rocket Pool minipools,
        # Saturn-1 Megapools, and Node Distributors execute strictly through the zero-SLOAD
        # EXTCODEHASH verification path.
    else:
        if (
            checksum_minipools
            and _contract_abi_has_function(exec_contract, "enforceMinipoolAllowlist")
            and not bool(exec_contract.functions.enforceMinipoolAllowlist().call())
        ):
            _call_setup_fn(
                w3,
                owner,
                exec_contract.functions.setEnforceMinipoolAllowlist(True),
            )
        for mp in checksum_minipools:
            _call_setup_fn(
                w3,
                owner,
                exec_contract.functions.setApprovedMinipool(
                    Web3.to_checksum_address(normalize_address(mp)), True
                ),
            )

    _call_setup_fn(
        w3,
        owner,
        exec_contract.functions.setApprovedEkuboTwoHopPool(
            wsteth_norm_cs,
            resolved_twohop_cfg,
            True,
        ),
    )
    _call_setup_fn(
        w3,
        owner,
        exec_contract.functions.setApprovedUniV4Pool(resolved_twohop_key, True),
    )
    default_max_bribe = int(exec_contract.functions.maxBribeWei().call())
    if target_bribe_cap_wei <= _MAX_UINT64 and target_bribe_cap_wei != default_max_bribe:
        _call_setup_fn(
            w3,
            owner,
            exec_contract.functions.setMaxBribeWei(target_bribe_cap_wei),
        )
    return exec_contract


def deploy_and_configure_inventory_executor(
    w3: Web3,
    *,
    owner: Any,
    operator_cs: str,
    guardian_cs: str,
    treasury_cs: str,
    revenue_sink_cs: str,
    reth_cs: str,
    artifacts_dir: Path,
    checksum_minipools: Sequence[str],
    target_bribe_cap_wei: int,
    inventory_sentinel_wei: int = 1,
    inventory_allow_canonical_minipool_codehash: bool = False,
    require_fallback_abi: bool = False,
) -> tuple[Any, int]:
    """Load, deploy, and configure ``OasisInventoryBurnExecutor`` fail-closed."""
    if type(inventory_allow_canonical_minipool_codehash) is not bool:
        raise TypeError("inventory_allow_canonical_minipool_codehash must be a strict bool")
    if type(require_fallback_abi) is not bool:
        raise TypeError("require_fallback_abi must be a strict bool")
    target_sentinel = _require_strict_int(
        inventory_sentinel_wei,
        "inventory_sentinel_wei",
        low=0,
        high=_MAX_INVENTORY_SENTINEL_WEI,
    )
    inv_abi, inv_bin = load_executor_artifact(artifacts_dir)
    if len(inv_bin) <= 2:
        raise ValueError("OasisInventoryBurnExecutor deployment bytecode is empty")
    fn_names = {
        item.get("name")
        for item in inv_abi
        if isinstance(item, Mapping) and item.get("type") == "function"
    }
    missing_fns = sorted(_INVENTORY_REQUIRED_SETUP_FNS - fn_names)
    if missing_fns:
        raise ValueError(
            f"OasisInventoryBurnExecutor artifact missing required functions: {missing_fns}"
        )
    if (
        inventory_allow_canonical_minipool_codehash
        and "setAllowCanonicalMinipoolCodehash" not in fn_names
    ):
        raise RuntimeError(
            "OasisInventoryBurnExecutor artifact missing setAllowCanonicalMinipoolCodehash "
            "required for --inventory-allow-canonical-minipool-codehash"
        )
    if require_fallback_abi and not any(
        isinstance(item, Mapping) and item.get("type") == "fallback" for item in inv_abi
    ):
        raise RuntimeError(
            "OasisInventoryBurnExecutor artifact missing fallback() entrypoint "
            "required for inventory_call_style='raw_fallback'"
        )

    inv_contract = _deploy_executor(
        w3,
        owner,
        inv_abi,
        inv_bin,
        reth_address=reth_cs,
        guardian_address=guardian_cs,
        treasury_address=treasury_cs,
        revenue_sink_address=revenue_sink_cs,
    )
    _call_setup_fn(w3, owner, inv_contract.functions.setOperator(operator_cs, True))
    if inventory_allow_canonical_minipool_codehash:
        canonical_already_enabled = (
            bool(inv_contract.functions.allowCanonicalMinipoolCodehash().call())
            if _contract_abi_has_function(inv_contract, "allowCanonicalMinipoolCodehash")
            else False
        )
        if not canonical_already_enabled:
            _call_setup_fn(
                w3,
                owner,
                inv_contract.functions.setAllowCanonicalMinipoolCodehash(True),
            )
        if _contract_abi_has_function(inv_contract, "allowCanonicalMinipoolCodehash") and not bool(
            inv_contract.functions.allowCanonicalMinipoolCodehash().call()
        ):
            raise RuntimeError(
                "OasisInventoryBurnExecutor allowCanonicalMinipoolCodehash readback was False "
                "after setAllowCanonicalMinipoolCodehash(True)"
            )
    allowlist_enforced = bool(inv_contract.functions.enforceMinipoolAllowlist().call())
    if inventory_allow_canonical_minipool_codehash:
        if not allowlist_enforced:
            _call_setup_fn(w3, owner, inv_contract.functions.setEnforceMinipoolAllowlist(True))
        # Intentionally skip setApprovedMinipool(mp, True) when canonical codehash mode is
        # enabled so enforceMinipoolAllowlist stays True and canonical Rocket Pool minipools
        # execute strictly through the zero-SLOAD EXTCODEHASH verification path.
    elif checksum_minipools:
        if not allowlist_enforced:
            _call_setup_fn(w3, owner, inv_contract.functions.setEnforceMinipoolAllowlist(True))
        for mp in checksum_minipools:
            _call_setup_fn(w3, owner, inv_contract.functions.setApprovedMinipool(mp, True))
    elif allowlist_enforced:
        _call_setup_fn(w3, owner, inv_contract.functions.setEnforceMinipoolAllowlist(False))

    default_max_bribe = int(inv_contract.functions.maxBribeWei().call())
    if target_bribe_cap_wei <= _MAX_UINT64 and target_bribe_cap_wei != default_max_bribe:
        _call_setup_fn(w3, owner, inv_contract.functions.setMaxBribeWei(target_bribe_cap_wei))

    current_sentinel = int(inv_contract.functions.minDustSentinelWei().call())
    if current_sentinel != target_sentinel:
        if not _contract_abi_has_function(inv_contract, "setMinDustSentinelWei"):
            raise RuntimeError(
                "OasisInventoryBurnExecutor artifact missing setMinDustSentinelWei required to "
                f"update minDustSentinelWei from {current_sentinel} to {target_sentinel}"
            )
        _call_setup_fn(w3, owner, inv_contract.functions.setMinDustSentinelWei(target_sentinel))
        min_dust_sentinel_wei = int(inv_contract.functions.minDustSentinelWei().call())
    else:
        min_dust_sentinel_wei = current_sentinel
    if min_dust_sentinel_wei != target_sentinel:
        raise RuntimeError(
            "OasisInventoryBurnExecutor minDustSentinelWei mismatch: "
            f"expected {target_sentinel}, got {min_dust_sentinel_wei}"
        )
    return inv_contract, min_dust_sentinel_wei


def _build_inventory_access_list(
    w3: Web3,
    *,
    sender_cs: str,
    target_cs: str,
    calldata: str,
    coinbase_cs: str,
) -> list[dict[str, Any]]:
    """Build optimal EIP-2930 access list, falling back to ``[]`` if RPC lacks support."""
    try:
        return _build_optimal_access_list(
            w3,
            sender_cs=sender_cs,
            target_cs=target_cs,
            calldata=calldata,
            coinbase_cs=coinbase_cs,
        )
    except RuntimeError, Web3Exception, ValueError, KeyError, TypeError, AttributeError:
        return []


def _classify_canonical_rocket_inflow_codehash(code_keccak256: str) -> str | None:
    """Classify a 32-byte ``0x``-prefixed runtime ``EXTCODEHASH`` across Wave 47 canonical kinds."""
    if code_keccak256 == ROCKET_MINIPOOL_V3_CODEHASH:
        return "minipool_v3"
    if code_keccak256 == ROCKET_MINIPOOL_LEGACY_CODEHASH:
        return "minipool_legacy"
    if code_keccak256 == ROCKET_MEGAPOOL_CODEHASH:
        return "megapool"
    if code_keccak256 == ROCKET_NODE_DISTRIBUTOR_CODEHASH:
        return "node_distributor"
    return None


def verify_and_fund_minipools_on_w3(
    w3: Web3,
    *,
    checksum_minipools: Sequence[str],
    fund_minipools_wei: int = 0,
) -> list[dict[str, Any]]:
    """Verify non-empty bytecode on every inflow target and optionally top up ETH before snapshot.

    Fail-closed rejects any target address with empty runtime bytecode (EOA). Accepts classic
    Rocket Pool Minipools, Saturn-1 Megapools, Node Distributors, and custom test contracts while
    recording both ``code_sha256`` and ``code_keccak256`` canonical classification. When
    ``fund_minipools_wei > 0``, adds ``fund_minipools_wei`` to each target's existing ETH balance
    via ``anvil_setBalance`` and verifies the resulting balance before returning.
    """
    fund_wei = _require_strict_int(
        fund_minipools_wei,
        "fund_minipools_wei",
        low=0,
        high=_MAX_FUND_MINIPOOLS_WEI,
    )
    records: list[dict[str, Any]] = []
    for raw_mp in checksum_minipools:
        mp_norm = normalize_address(raw_mp)
        if mp_norm == _ZERO_ADDRESS:
            raise ValueError("minipools must not contain the zero address")
        mp_cs = Web3.to_checksum_address(mp_norm)
        mp_code = bytes(w3.eth.get_code(mp_cs))
        if not mp_code:
            raise RuntimeError(f"minipool target {mp_cs} has empty runtime bytecode (EOA) on fork")
        pre_balance_wei = int(w3.eth.get_balance(mp_cs))
        if fund_wei > 0:
            target_balance_wei = pre_balance_wei + fund_wei
            _rpc_request(w3, "anvil_setBalance", [mp_cs, hex(target_balance_wei)])
            post_balance_wei = int(w3.eth.get_balance(mp_cs))
            if post_balance_wei != target_balance_wei:
                raise RuntimeError(
                    f"anvil_setBalance failed to fund minipool {mp_cs}: "
                    f"expected {target_balance_wei}, got {post_balance_wei}"
                )
        else:
            post_balance_wei = pre_balance_wei
        code_keccak256 = "0x" + keccak(mp_code).hex()
        canonical_inflow_kind = _classify_canonical_rocket_inflow_codehash(code_keccak256)
        records.append(
            {
                "address": mp_norm,
                "code_bytes": len(mp_code),
                "code_sha256": sha256_hex(mp_code),
                "code_keccak256": code_keccak256,
                "is_canonical_rocket_inflow": code_keccak256 in CANONICAL_ROCKET_INFLOW_CODEHASHES,
                "uses_distribute_noarg": (
                    code_keccak256 in CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES
                ),
                "canonical_inflow_kind": canonical_inflow_kind,
                "pre_funding_balance_wei": pre_balance_wei,
                "funded_delta_wei": post_balance_wei - pre_balance_wei,
                "post_funding_balance_wei": post_balance_wei,
            }
        )
    return records


def decode_revert_reason(revert_hex: str, rpc_resp: Any = None) -> str:
    """Decode EVM revert bytes (Error(string), Panic(uint256), known custom errors, or raw hex)."""
    normalized = revert_hex.strip().lower() if isinstance(revert_hex, str) else ""
    if normalized.startswith("0x") and len(normalized) >= 10:
        selector = normalized[:10]
        payload_hex = normalized[10:]
        try:
            payload = bytes.fromhex(payload_hex)
        except ValueError:
            payload = b""
        if selector == _ERR_STRING_SELECTOR and payload:
            try:
                (msg,) = abi_decode(["string"], payload)
                return f"Error({str(msg)!r})"
            except DecodingError, ValueError, TypeError, UnicodeDecodeError:
                return f"Error(malformed_data={normalized})"
        if selector == _ERR_PANIC_SELECTOR and len(payload) == 32:
            try:
                (code,) = abi_decode(["uint256"], payload)
                return f"Panic(0x{int(code):02x})"
            except DecodingError, ValueError, TypeError:
                return f"Panic(malformed_data={normalized})"
        known = _KNOWN_EXECUTOR_ERRORS.get(selector)
        if known is not None:
            err_name, param_types = known
            if not param_types:
                return f"{err_name}()"
            try:
                decoded_args = abi_decode(list(param_types), payload)
                formatted = ", ".join(str(arg) for arg in decoded_args)
                return f"{err_name}({formatted})"
            except DecodingError, ValueError, TypeError, UnicodeDecodeError:
                return f"{err_name}(malformed_data={normalized})"
        return f"CustomError(selector={selector}, data={normalized})"

    if isinstance(rpc_resp, Mapping):
        err = rpc_resp.get("error")
        if isinstance(err, Mapping):
            msg = err.get("message")
            if isinstance(msg, str) and msg.strip():
                return f"RpcError({msg.strip()!r})"
    return "EmptyRevert()"


def _probe_revert_reason_via_eth_call(
    w3: Web3,
    *,
    from_cs: str,
    to_cs: str,
    calldata: str,
) -> str:
    """Replay a call via read-only ``eth_call`` on the current block to decode its revert reason."""
    try:
        resp = w3.provider.make_request(
            RPCEndpoint("eth_call"),
            [{"from": from_cs, "to": to_cs, "data": calldata}, "latest"],
        )
    except (RuntimeError, Web3Exception, ValueError, TypeError) as exc:
        return f"EthCallProbeError({exc})"
    revert_hex = _extract_revert_hex(resp)
    return decode_revert_reason(revert_hex, resp)


def _execute_and_verify_atomic_burn_on_w3(
    w3: Web3,
    *,
    reth_contract: Any,
    wsteth_contract: Any,
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    wsteth_cs: str,
    executor_cs: str,
    operator_cs: str,
    coinbase_cs: str,
    active_mode: Literal["atomic_ekubo", "atomic_wsteth_two_hop"],
    expected_direct_ekubo_pool_id: str,
    expected_twohop_ekubo_pool_id: str,
    expected_twohop_univ4_pool_id: str,
    raw_tx_bytes: bytes,
    built_env: PbsBundleEnvelope,
    policy: PbsBundlePolicy,
    resolved_bribe: int,
    scen_base_fee: int,
    access_list_used: Sequence[Mapping[str, Any]],
    path_name: str,
    calldata_bytes: int | None,
    intent_calldata_parity: bool | None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Execute a signed atomic burn tx and verify logs, 0-wei residuals, and PBS simulation."""
    is_twohop_mode = active_mode == "atomic_wsteth_two_hop"
    exec_cs = Web3.to_checksum_address(normalize_address(executor_cs))
    op_cs = Web3.to_checksum_address(normalize_address(operator_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))
    exec_eth_before = int(w3.eth.get_balance(exec_cs))
    exec_reth_before = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_before = int(wsteth_contract.functions.balanceOf(exec_cs).call())

    # Pin the next mined Anvil block baseFeePerGas to the exact scenario regime fee.
    _rpc_request(w3, "anvil_setNextBlockBaseFeePerGas", [hex(scen_base_fee)])
    op_eth_before = int(w3.eth.get_balance(op_cs))
    cb_eth_before = int(w3.eth.get_balance(cb_cs))

    tx_hash = w3.eth.send_raw_transaction(raw_tx_bytes)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    mined_block = w3.eth.get_block(receipt["blockNumber"])

    exec_eth_after = int(w3.eth.get_balance(exec_cs))
    exec_reth_after = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_after = int(wsteth_contract.functions.balanceOf(exec_cs).call())
    op_eth_after = int(w3.eth.get_balance(op_cs))
    cb_eth_after = int(w3.eth.get_balance(cb_cs))

    status = int(receipt["status"])
    gas_used = int(receipt["gasUsed"])
    eff_gas_price = int(receipt.get("effectiveGasPrice", 0))
    block_base_fee = int(mined_block.get("baseFeePerGas", 0))
    tx_gas_fee = gas_used * eff_gas_price
    coinbase_diff = cb_eth_after - cb_eth_before
    bribe_paid = resolved_bribe if status == 1 else 0
    op_residual = (op_eth_before - op_eth_after) - tx_gas_fee

    logs = list(receipt["logs"])
    all_burned = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=executor_cs,
    )
    tokens_burned_count = len(all_burned)
    burned_evt = all_burned[0] if tokens_burned_count == 1 else None
    single_burn_ok = tokens_burned_count == 1 and burned_evt is not None

    ekubo_evt = extract_ekubo_swap_event(
        logs,
        expected_ekubo_address=ekubo_cs,
        expected_sender=executor_cs,
        expected_pool_id=(
            expected_twohop_ekubo_pool_id if is_twohop_mode else expected_direct_ekubo_pool_id
        ),
    )
    ekubo_swap_ok = False
    ekubo_eth_owed = 0
    ekubo_wsteth_out = 0
    ekubo_reth_out = 0
    if ekubo_evt is not None:
        d0 = int(ekubo_evt["delta0"])
        d1 = int(ekubo_evt["delta1"])
        if d0 > 0 and d1 < 0 and bool(ekubo_evt.get("pool_id_matches", True)):
            ekubo_eth_owed = d0
            if is_twohop_mode:
                ekubo_wsteth_out = -d1
            else:
                ekubo_reth_out = -d1
            ekubo_swap_ok = True

    univ4_evt = None
    univ4_swap_ok = False
    univ4_wsteth_in = 0
    univ4_reth_out = 0
    wsteth_xfer_evt = None
    wsteth_xfer_ok = False
    wsteth_xfer_wei = 0
    wsteth_conservation_ok = False
    if is_twohop_mode:
        univ4_evt = extract_univ4_swap_event(
            logs,
            expected_pool_manager_address=univ4_cs,
            expected_pool_id=expected_twohop_univ4_pool_id,
            expected_sender=executor_cs,
        )
        if univ4_evt is not None and bool(univ4_evt.get("pool_id_matches")):
            a0 = int(univ4_evt["amount0"])
            a1 = int(univ4_evt["amount1"])
            if a0 < 0 and a1 > 0:
                univ4_wsteth_in = -a0
                univ4_reth_out = a1
                univ4_swap_ok = True
        wsteth_xfer_evt = extract_erc20_transfer_event(
            logs,
            expected_token_address=wsteth_cs,
            expected_from=ekubo_cs,
            expected_to=univ4_cs,
        )
        if wsteth_xfer_evt is not None and int(wsteth_xfer_evt["amount_wei"]) > 0:
            wsteth_xfer_wei = int(wsteth_xfer_evt["amount_wei"])
            wsteth_xfer_ok = True
        wsteth_conservation_ok = (
            ekubo_swap_ok
            and univ4_swap_ok
            and wsteth_xfer_ok
            and (ekubo_wsteth_out == wsteth_xfer_wei == univ4_wsteth_in)
        )

    swap_verified = wsteth_conservation_ok if is_twohop_mode else ekubo_swap_ok
    eth_owed_actual = ekubo_eth_owed if swap_verified else 0
    reth_swapped_actual = (
        (univ4_reth_out if is_twohop_mode else ekubo_reth_out) if swap_verified else 0
    )
    reth_burned_actual = burned_evt["reth_amount_wei"] if burned_evt is not None else 0
    eth_redeemed_actual = burned_evt["eth_amount_wei"] if burned_evt is not None else 0
    gross_profit_actual = (
        eth_redeemed_actual - eth_owed_actual
        if (status == 1 and burned_evt is not None and swap_verified)
        else 0
    )
    exec_eth_delta = exec_eth_after - exec_eth_before
    exec_eth_residual = exec_eth_delta - (gross_profit_actual - bribe_paid) if status == 1 else 0
    log_reth_residual = (
        reth_burned_actual - reth_swapped_actual
        if (burned_evt is not None and swap_verified)
        else 0
    )
    log_eth_residual = (
        (exec_eth_delta + bribe_paid + eth_owed_actual) - eth_redeemed_actual
        if (status == 1 and burned_evt is not None and swap_verified)
        else 0
    )

    sim_result = BundleSimulationResult(
        status=status,
        reverting=status != 1,
        coinbase_diff_wei=coinbase_diff,
        gas_used=gas_used,
        eth_received_wei=max(0, gross_profit_actual),
        bribe_wei=bribe_paid,
        tx_gas_fee_wei=tx_gas_fee,
        tx_hash=_receipt_tx_hash_hex(receipt),
        executor_eth_before_wei=exec_eth_before,
        executor_reth_before_wei=exec_reth_before,
        executor_eth_after_wei=exec_eth_after,
        executor_reth_after_wei=exec_reth_after,
        eth_redeemed_wei=eth_redeemed_actual,
        eth_owed_wei=eth_owed_actual,
        gross_profit_wei=gross_profit_actual,
        tokens_burned_event_count=tokens_burned_count if is_twohop_mode else None,
        univ4_reth_swapped_wei=univ4_reth_out if is_twohop_mode else None,
        ekubo_swap_event_verified=ekubo_swap_ok if is_twohop_mode else None,
        univ4_swap_event_verified=univ4_swap_ok if is_twohop_mode else None,
        single_burn_verified=single_burn_ok if is_twohop_mode else None,
        executor_wsteth_before_wei=exec_wsteth_before if is_twohop_mode else None,
        executor_wsteth_after_wei=exec_wsteth_after if is_twohop_mode else None,
        ekubo_wsteth_out_wei=ekubo_wsteth_out if is_twohop_mode else None,
        univ4_wsteth_in_wei=univ4_wsteth_in if is_twohop_mode else None,
        wsteth_transfer_wei=wsteth_xfer_wei if is_twohop_mode else None,
        wsteth_transfer_event_verified=wsteth_xfer_ok if is_twohop_mode else None,
        wsteth_conservation_verified=wsteth_conservation_ok if is_twohop_mode else None,
    )
    sim_verdict = reconcile_bundle_simulation(
        built_env,
        sim_result,
        policy=policy,
        executor_mode=active_mode,
    )
    sim_verdict_dict: dict[str, Any] = {
        "admitted": sim_verdict.admitted,
        "rejection_reasons": list(sim_verdict.rejection_reasons),
        "coinbase_residual_wei": str(sim_verdict.coinbase_residual_wei),
        "net_profit_wei": str(sim_verdict.net_profit_wei),
        "execution_eligible": sim_verdict.execution_eligible,
        "release_permitted": sim_verdict.release_permitted,
    }

    zero_inventory_start = (
        exec_eth_before == 0 and exec_reth_before == 0 and exec_wsteth_before == 0
    )
    zero_reth_residual = exec_reth_after == 0
    zero_wsteth_residual = exec_wsteth_after == 0
    zero_wei_all_residuals = bool(
        status == 1
        and zero_inventory_start
        and zero_reth_residual
        and zero_wsteth_residual
        and exec_eth_residual == 0
        and sim_verdict.coinbase_residual_wei == 0
        and op_residual == 0
        and log_eth_residual == 0
        and log_reth_residual == 0
        and single_burn_ok
        and swap_verified
        and (not is_twohop_mode or wsteth_conservation_ok)
    )
    execution_dict: dict[str, Any] = {
        "executed_on_fork": True,
        "path": path_name,
        **({"calldata_bytes": int(calldata_bytes)} if calldata_bytes is not None else {}),
        "tx_hash": _receipt_tx_hash_hex(receipt),
        "block_number": int(receipt["blockNumber"]),
        "status": status,
        "gas_used": gas_used,
        "effective_gas_price_wei": str(eff_gas_price),
        "block_base_fee_wei": str(block_base_fee),
        "tx_gas_fee_wei": str(tx_gas_fee),
        "executor_eth_before_wei": str(exec_eth_before),
        "executor_reth_before_wei": str(exec_reth_before),
        "executor_wsteth_before_wei": str(exec_wsteth_before),
        "executor_eth_after_wei": str(exec_eth_after),
        "executor_reth_after_wei": str(exec_reth_after),
        "executor_wsteth_after_wei": str(exec_wsteth_after),
        "eth_owed_wei": str(eth_owed_actual),
        "reth_burned_wei": str(reth_burned_actual),
        "eth_redeemed_wei": str(eth_redeemed_actual),
        "gross_profit_wei": str(gross_profit_actual),
        "bribe_paid_wei": str(bribe_paid),
        "coinbase_diff_wei": str(coinbase_diff),
        "coinbase_residual_wei": str(sim_verdict.coinbase_residual_wei),
        "operator_residual_wei": str(op_residual),
        "executor_eth_residual_wei": str(exec_eth_residual),
        "log_eth_residual_wei": str(log_eth_residual),
        "log_reth_residual_wei": str(log_reth_residual),
        "tokens_burned_event_count": tokens_burned_count,
        "single_burn_verified": single_burn_ok,
        "ekubo_swap_event_verified": ekubo_swap_ok,
        "ekubo_pool_id": None if ekubo_evt is None else ekubo_evt["pool_id"],
        "swap_event_verified": swap_verified,
        "zero_inventory_start": zero_inventory_start,
        "zero_reth_residual": zero_reth_residual,
        "zero_wsteth_residual": zero_wsteth_residual,
        "zero_wei_residuals": zero_wei_all_residuals,
        "access_list_entries": len(access_list_used),
    }
    if is_twohop_mode:
        execution_dict.update(
            {
                "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                "univ4_swap_event_verified": univ4_swap_ok,
                "univ4_pool_id": None if univ4_evt is None else univ4_evt["pool_id"],
                "ekubo_wsteth_out_wei": str(ekubo_wsteth_out),
                "wsteth_transfer_wei": str(wsteth_xfer_wei),
                "univ4_wsteth_in_wei": str(univ4_wsteth_in),
                "wsteth_transfer_event_verified": wsteth_xfer_ok,
                "wsteth_conservation_verified": wsteth_conservation_ok,
                "intent_calldata_parity": intent_calldata_parity,
            }
        )
    exec_ok = bool(
        sim_verdict.admitted and zero_wei_all_residuals and block_base_fee == scen_base_fee
    )
    return execution_dict, sim_verdict_dict, exec_ok


def execute_and_verify_inventory_burn_on_w3(
    w3: Web3,
    *,
    reth_contract: Any,
    reth_cs: str,
    inventory_executor_cs: str,
    operator_cs: str,
    coinbase_cs: str,
    raw_tx_bytes: bytes,
    built_envelope: PbsBundleEnvelope,
    policy: PbsBundlePolicy,
    probe_size_reth_wei: int,
    min_eth_out_wei: int,
    bribe_wei: int,
    min_dust_sentinel_wei: int,
    scen_base_fee_wei: int,
    access_list_used: Sequence[Mapping[str, Any]],
    path_name: str = "executeInventoryBurnExact",
    calldata_bytes: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Execute a signed inventory burn tx and verify 0-wei residuals & warm dust sentinel."""
    probe_size = _require_strict_int(probe_size_reth_wei, "probe_size_reth_wei", low=1)
    min_eth_out = _require_strict_int(min_eth_out_wei, "min_eth_out_wei", low=0)
    resolved_bribe = _require_strict_int(bribe_wei, "bribe_wei", low=0)
    sentinel_wei = _require_strict_int(
        min_dust_sentinel_wei,
        "min_dust_sentinel_wei",
        low=0,
        high=_MAX_INVENTORY_SENTINEL_WEI,
    )
    scen_base_fee = _require_strict_int(scen_base_fee_wei, "scen_base_fee_wei", low=1)
    validated_calldata_bytes = (
        None
        if calldata_bytes is None
        else _require_strict_int(calldata_bytes, "calldata_bytes", low=4)
    )

    inv_exec_cs = Web3.to_checksum_address(normalize_address(inventory_executor_cs))
    op_cs = Web3.to_checksum_address(normalize_address(operator_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))

    inv_eth_before = int(w3.eth.get_balance(inv_exec_cs))
    inv_reth_before = int(reth_contract.functions.balanceOf(inv_exec_cs).call())
    op_eth_before = int(w3.eth.get_balance(op_cs))
    cb_eth_before = int(w3.eth.get_balance(cb_cs))

    _rpc_request(w3, "anvil_setNextBlockBaseFeePerGas", [hex(scen_base_fee)])
    tx_hash = w3.eth.send_raw_transaction(raw_tx_bytes)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    mined_block = w3.eth.get_block(receipt["blockNumber"])

    inv_eth_after = int(w3.eth.get_balance(inv_exec_cs))
    inv_reth_after = int(reth_contract.functions.balanceOf(inv_exec_cs).call())
    op_eth_after = int(w3.eth.get_balance(op_cs))
    cb_eth_after = int(w3.eth.get_balance(cb_cs))

    status = int(receipt["status"])
    gas_used = int(receipt["gasUsed"])
    eff_gas_price = int(receipt.get("effectiveGasPrice", 0))
    block_base_fee = int(mined_block.get("baseFeePerGas", 0))
    tx_gas_fee = gas_used * eff_gas_price
    tx_hash_hex = _receipt_tx_hash_hex(receipt)

    logs = list(receipt["logs"])
    all_burned = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=inventory_executor_cs,
    )
    tokens_burned_count = len(all_burned)
    burned_evt = all_burned[0] if tokens_burned_count == 1 else None
    single_burn_ok = tokens_burned_count == 1 and burned_evt is not None
    reth_burned_evt = int(burned_evt["reth_amount_wei"]) if burned_evt is not None else 0
    eth_received_evt = int(burned_evt["eth_amount_wei"]) if burned_evt is not None else 0
    tokens_burned_verified = bool(
        single_burn_ok and reth_burned_evt == probe_size and eth_received_evt >= min_eth_out
    )

    bribe_paid = resolved_bribe if status == 1 else 0
    eth_received = eth_received_evt if burned_evt is not None else 0
    executor_eth_delta = inv_eth_after - inv_eth_before
    executor_reth_delta = inv_reth_after - inv_reth_before
    coinbase_eth_delta = cb_eth_after - cb_eth_before
    operator_eth_delta = op_eth_after - op_eth_before

    executor_eth_residual = executor_eth_delta - (eth_received - bribe_paid)
    executor_reth_residual = executor_reth_delta + probe_size
    coinbase_residual = coinbase_eth_delta - bribe_paid
    operator_residual = operator_eth_delta + tx_gas_fee
    dust_sentinel_preserved = bool(
        inv_reth_after >= sentinel_wei and executor_reth_delta == -probe_size
    )

    sim_result = BundleSimulationResult(
        status=status,
        reverting=status != 1,
        coinbase_diff_wei=coinbase_eth_delta,
        gas_used=gas_used,
        eth_received_wei=max(0, eth_received),
        bribe_wei=bribe_paid,
        tx_gas_fee_wei=tx_gas_fee,
        tx_hash=tx_hash_hex,
    )
    sim_verdict = reconcile_bundle_simulation(
        built_envelope,
        sim_result,
        policy=policy,
        executor_mode="inventory",
    )
    sim_verdict_dict: dict[str, Any] = {
        "admitted": sim_verdict.admitted,
        "rejection_reasons": list(sim_verdict.rejection_reasons),
        "coinbase_residual_wei": str(sim_verdict.coinbase_residual_wei),
        "net_profit_wei": str(sim_verdict.net_profit_wei),
        "execution_eligible": sim_verdict.execution_eligible,
        "release_permitted": sim_verdict.release_permitted,
    }

    zero_wei_all_residuals = bool(
        status == 1
        and tokens_burned_verified
        and dust_sentinel_preserved
        and executor_eth_residual == 0
        and executor_reth_residual == 0
        and coinbase_residual == 0
        and operator_residual == 0
        and sim_verdict.coinbase_residual_wei == 0
    )
    execution_ok = bool(
        sim_verdict.admitted and zero_wei_all_residuals and block_base_fee == scen_base_fee
    )
    execution_dict: dict[str, Any] = {
        "executed_on_fork": True,
        "path": path_name,
        **(
            {"calldata_bytes": validated_calldata_bytes}
            if validated_calldata_bytes is not None
            else {}
        ),
        "tx_hash": tx_hash_hex,
        "block_number": int(receipt["blockNumber"]),
        "status": status,
        "gas_used": gas_used,
        "effective_gas_price_wei": eff_gas_price,
        "block_base_fee_wei": block_base_fee,
        "tx_gas_fee_wei": tx_gas_fee,
        "inventory_executor": normalize_address(inventory_executor_cs),
        "reth_burned_wei": (
            reth_burned_evt if burned_evt is not None else max(0, inv_reth_before - inv_reth_after)
        ),
        "eth_received_wei": eth_received,
        "bribe_paid_wei": bribe_paid,
        "net_eth_retained_wei": eth_received - bribe_paid,
        "remaining_reth_balance_wei": inv_reth_after,
        "min_dust_sentinel_wei": sentinel_wei,
        "dust_sentinel_preserved": dust_sentinel_preserved,
        "tokens_burned_event_count": tokens_burned_count,
        "single_burn_verified": single_burn_ok,
        "tokens_burned_event_verified": tokens_burned_verified,
        "inventory_envelope_validated": True,
        "residuals_wei": {
            "executor_eth": executor_eth_residual,
            "executor_reth": executor_reth_residual,
            "coinbase": coinbase_residual,
            "operator": operator_residual,
        },
        "zero_wei_residuals": zero_wei_all_residuals,
        "access_list_entries": len(access_list_used),
    }
    return execution_dict, sim_verdict_dict, execution_ok


def validate_dynamic_drill_params(
    *,
    anvil_backend: str,
    hardfork: str,
    fork_url: str,
    fork_block: int,
    fund_reth_collateral_wei: int,
    probe_size_reth_wei: int,
    bribe_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    low_base_fee_wei: int,
    normal_base_fee_wei: int,
    high_base_fee_wei: int,
    auto_bracket_crossover: bool,
    minipools: tuple[str, ...] = (),
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    rust_arbiter_verify: bool = False,
    lifecycle_model_json: Path | None = None,
    fast_inclusion_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_inclusion_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    verify_both_atomic_paths: bool = False,
    execute_inventory_onchain: bool = False,
    inventory_call_style: InventoryCallStyle = "exact",
    atomic_call_style: Literal["struct", "packed"] = "struct",
    inventory_sentinel_wei: int = 1,
    inventory_allow_canonical_minipool_codehash: bool = False,
    atomic_allow_canonical_minipool_codehash: bool = False,
    fund_minipools_wei: int = 0,
    benchmark_minipool_gas_increment: bool = False,
) -> dict[str, Any]:
    """Fail-closed validation of all dynamic drill CLI parameters before launching Anvil."""
    if anvil_backend not in ("local", "docker"):
        raise ValueError(
            f"unsupported anvil_backend: {anvil_backend!r}; expected 'local' or 'docker'"
        )
    if hardfork not in _SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {hardfork!r}; expected one of {_SUPPORTED_HARDFORKS}"
        )
    if (
        type(inventory_call_style) is not str
        or inventory_call_style not in _SUPPORTED_INVENTORY_CALL_STYLES
    ):
        raise ValueError(
            f"unsupported inventory_call_style: {inventory_call_style!r}; "
            f"expected one of {_SUPPORTED_INVENTORY_CALL_STYLES}"
        )
    if type(atomic_call_style) is not str or atomic_call_style not in _SUPPORTED_ATOMIC_CALL_STYLES:
        raise ValueError(
            f"unsupported atomic_call_style: {atomic_call_style!r}; "
            f"expected one of {_SUPPORTED_ATOMIC_CALL_STYLES}"
        )
    if type(auto_bracket_crossover) is not bool:
        raise TypeError("auto_bracket_crossover must be a strict bool")
    if type(rust_arbiter_verify) is not bool:
        raise TypeError("rust_arbiter_verify must be a strict bool")
    if type(verify_both_atomic_paths) is not bool:
        raise TypeError("verify_both_atomic_paths must be a strict bool")
    if type(execute_inventory_onchain) is not bool:
        raise TypeError("execute_inventory_onchain must be a strict bool")
    if type(inventory_allow_canonical_minipool_codehash) is not bool:
        raise TypeError("inventory_allow_canonical_minipool_codehash must be a strict bool")
    if type(atomic_allow_canonical_minipool_codehash) is not bool:
        raise TypeError("atomic_allow_canonical_minipool_codehash must be a strict bool")
    if type(benchmark_minipool_gas_increment) is not bool:
        raise TypeError("benchmark_minipool_gas_increment must be a strict bool")

    safe_fork_url = validate_fork_url(fork_url)
    blk = _require_strict_int(fork_block, "fork_block", low=1)
    collateral = _require_strict_int(fund_reth_collateral_wei, "fund_reth_collateral_wei", low=0)
    fund_mp_wei = _require_strict_int(
        fund_minipools_wei,
        "fund_minipools_wei",
        low=0,
        high=_MAX_FUND_MINIPOOLS_WEI,
    )
    probe_size = _require_strict_int(
        probe_size_reth_wei, "probe_size_reth_wei", low=1, high=_MAX_INT128
    )
    bribe = _require_strict_int(bribe_wei, "bribe_wei", low=0, high=DEFAULT_MAX_BRIBE_WEI)
    inv_reth = _require_strict_int(inventory_reth_wei, "inventory_reth_wei", low=0)
    inv_sentinel = _require_strict_int(
        inventory_sentinel_wei,
        "inventory_sentinel_wei",
        low=0,
        high=_MAX_INVENTORY_SENTINEL_WEI,
    )
    refill_bps = _require_strict_int(
        inventory_refill_cost_bps,
        "inventory_refill_cost_bps",
        low=0,
        high=BPS_DENOM,
    )
    low_fee = _require_strict_int(low_base_fee_wei, "low_base_fee_wei", low=1)
    normal_fee = _require_strict_int(normal_base_fee_wei, "normal_base_fee_wei", low=1)
    high_fee = _require_strict_int(high_base_fee_wei, "high_base_fee_wei", low=1)
    timeout_s = _require_strict_int(startup_timeout_s, "startup_timeout_s", low=1, high=600)
    fast_lag = _require_strict_int(fast_inclusion_lag_blocks, "fast_inclusion_lag_blocks", low=1)
    slow_lag = _require_strict_int(slow_inclusion_lag_blocks, "slow_inclusion_lag_blocks", low=1)
    revert_share = _require_strict_int(
        revert_share_of_miss_bps,
        "revert_share_of_miss_bps",
        low=0,
        high=BPS_DENOM,
    )

    loaded_lifecycle_model: dict[str, Any] | None = None
    if lifecycle_model_json is not None:
        if not isinstance(lifecycle_model_json, Path):
            raise TypeError(
                "lifecycle_model_json must be a Path or None, "
                f"got {type(lifecycle_model_json).__name__}"
            )
        loaded_lifecycle_model = load_and_verify_lifecycle_model_json(
            lifecycle_model_json,
            fast_lag_blocks=fast_lag,
            slow_lag_blocks=slow_lag,
        )

    normalized_minipools: list[str] = []
    for raw_mp in minipools:
        addr = normalize_address(raw_mp)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools must not contain the zero address")
        normalized_minipools.append(addr)

    if benchmark_minipool_gas_increment:
        if len(normalized_minipools) < 1 or len(normalized_minipools) > 2:
            raise ValueError(
                "benchmark_minipool_gas_increment requires 1 or 2 unique non-zero minipools; "
                f"got {len(normalized_minipools)}"
            )
        if len(set(normalized_minipools)) != len(normalized_minipools):
            raise ValueError(
                "benchmark_minipool_gas_increment minipools must not contain duplicates"
            )
        has_packed_inv = execute_inventory_onchain and inventory_call_style in (
            "packed",
            "raw_fallback",
        )
        has_packed_atomic = atomic_call_style == "packed"
        if not (has_packed_inv or has_packed_atomic):
            raise ValueError(
                "benchmark_minipool_gas_increment requires either "
                "(execute_inventory_onchain and inventory_call_style in "
                "('packed', 'raw_fallback')) or atomic_call_style='packed'"
            )

    if inventory_call_style == "packed":
        if len(normalized_minipools) > 2:
            raise ValueError(
                "inventory_call_style='packed' supports at most 2 minipools (0d/1d/2d); "
                f"got {len(normalized_minipools)}"
            )
        if len(set(normalized_minipools)) != len(normalized_minipools):
            raise ValueError("inventory_call_style='packed' minipools must not contain duplicates")
        if probe_size > _MAX_UINT96:
            raise ValueError(
                "inventory_call_style='packed' requires probe_size_reth_wei < 2**96; "
                f"got {probe_size}"
            )
        if bribe > _MAX_UINT64:
            raise ValueError(
                f"inventory_call_style='packed' requires bribe_wei < 2**64; got {bribe}"
            )
    elif inventory_call_style == "raw_fallback":
        if len(normalized_minipools) > 2:
            raise ValueError(
                "inventory_call_style='raw_fallback' supports at most 2 minipools (0d/1d/2d); "
                f"got {len(normalized_minipools)}"
            )
        if len(set(normalized_minipools)) != len(normalized_minipools):
            raise ValueError(
                "inventory_call_style='raw_fallback' minipools must not contain duplicates"
            )
        if probe_size > INVENTORY_RAW_FALLBACK_MAX_UINT80:
            raise ValueError(
                "inventory_call_style='raw_fallback' requires probe_size_reth_wei < 2**80; "
                f"got {probe_size}"
            )
        if bribe > INVENTORY_RAW_FALLBACK_MAX_UINT64:
            raise ValueError(
                f"inventory_call_style='raw_fallback' requires bribe_wei < 2**64; got {bribe}"
            )

    if atomic_call_style == "packed":
        if not benchmark_minipool_gas_increment and len(normalized_minipools) > 1:
            raise ValueError(
                "atomic_call_style='packed' supports at most 1 minipool (0d or 1d); "
                f"got {len(normalized_minipools)}"
            )
        if probe_size > _MAX_UINT96:
            raise ValueError(
                f"atomic_call_style='packed' requires probe_size_reth_wei < 2**96; got {probe_size}"
            )
        if bribe > _MAX_UINT64:
            raise ValueError(f"atomic_call_style='packed' requires bribe_wei < 2**64; got {bribe}")

    if execute_inventory_onchain:
        if inv_reth < probe_size + inv_sentinel:
            raise ValueError(
                "execute_inventory_onchain requires inventory_reth_wei >= "
                f"probe_size_reth_wei + {inv_sentinel} "
                f"to preserve the {inv_sentinel} wei warm dust sentinel; "
                f"got inventory_reth_wei={inv_reth}, probe_size_reth_wei={probe_size}"
            )
        if len(normalized_minipools) > _INVENTORY_MAX_MINIPOOLS:
            raise ValueError(
                f"execute_inventory_onchain supports at most {_INVENTORY_MAX_MINIPOOLS} minipools; "
                f"got {len(normalized_minipools)}"
            )

    policy = PbsBundlePolicy(
        max_bribe_wei=DEFAULT_MAX_BRIBE_WEI,
        max_bribe_share_of_gross_bps=DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    )
    return {
        "anvil_backend": anvil_backend,
        "hardfork": hardfork,
        "fork_url": safe_fork_url,
        "fork_block": blk,
        "fund_reth_collateral_wei": collateral,
        "probe_size_reth_wei": probe_size,
        "bribe_wei": bribe,
        "inventory_reth_wei": inv_reth,
        "inventory_sentinel_wei": inv_sentinel,
        "inventory_refill_cost_bps": refill_bps,
        "low_base_fee_wei": low_fee,
        "normal_base_fee_wei": normal_fee,
        "high_base_fee_wei": high_fee,
        "auto_bracket_crossover": auto_bracket_crossover,
        "minipools": tuple(normalized_minipools),
        "startup_timeout_s": timeout_s,
        "rust_arbiter_verify": rust_arbiter_verify,
        "lifecycle_model_json": lifecycle_model_json,
        "lifecycle_model": loaded_lifecycle_model,
        "fast_inclusion_lag_blocks": fast_lag,
        "slow_inclusion_lag_blocks": slow_lag,
        "revert_share_of_miss_bps": revert_share,
        "verify_both_atomic_paths": verify_both_atomic_paths,
        "execute_inventory_onchain": execute_inventory_onchain,
        "inventory_call_style": inventory_call_style,
        "atomic_call_style": atomic_call_style,
        "inventory_allow_canonical_minipool_codehash": inventory_allow_canonical_minipool_codehash,
        "atomic_allow_canonical_minipool_codehash": atomic_allow_canonical_minipool_codehash,
        "fund_minipools_wei": fund_mp_wei,
        "benchmark_minipool_gas_increment": benchmark_minipool_gas_increment,
        "policy": policy,
    }


def _max_profitable_base_fee_wei(candidate: RethBurnRouteCandidate, eth_redeemed_wei: int) -> int:
    net_before_gas = (
        eth_redeemed_wei
        - candidate.eth_in_wei
        - candidate.extra_cost_wei
        - candidate.opportunity_cost_wei
        - candidate.bribe_wei
    )
    margin = net_before_gas - 1
    if margin < 0 or candidate.win_prob_bps <= 0:
        return -1
    raw_max = margin // candidate.gas_used
    if candidate.win_prob_bps == BPS_DENOM and candidate.revert_prob_bps == 0:
        return raw_max
    gas_coeff = (
        candidate.win_prob_bps * candidate.gas_used
        + candidate.revert_prob_bps * candidate.effective_revert_gas_used
    )
    ev_margin_num = candidate.win_prob_bps * net_before_gas - BPS_DENOM
    if ev_margin_num < 0 or gas_coeff <= 0:
        return -1
    return min(raw_max, ev_margin_num // gas_coeff)


def resolve_regime_base_fees(
    *,
    low_base_fee_wei: int,
    normal_base_fee_wei: int,
    high_base_fee_wei: int,
    auto_bracket_crossover: bool,
    direct_candidate: RethBurnRouteCandidate,
    twohop_candidate: RethBurnRouteCandidate,
    inventory_candidate: RethBurnRouteCandidate | None,
    eth_redeemed_wei: int,
) -> dict[str, dict[str, Any]]:
    """Compute pure-integer scenario base fees for low, normal, and high regimes.

    When ``auto_bracket_crossover`` is True and exact crossovers exist, brackets:
    - ``regime_low_base_fee`` strictly below the ``direct_single vs wsteth_two_hop`` crossover
      (where ``wsteth_two_hop`` wins),
    - ``regime_normal_base_fee`` at/above ``direct_single vs wsteth_two_hop`` and below
      ``direct_single vs light_inventory`` (where ``direct_single`` wins),
    - ``regime_high_base_fee_inventory`` at/above both inventory crossovers (where
      ``light_inventory`` wins, clamped to its profitability ceiling when feasible).
    """
    direct_vs_twohop = compute_base_fee_crossover_wei(direct_candidate, twohop_candidate)
    direct_vs_inv = (
        compute_base_fee_crossover_wei(direct_candidate, inventory_candidate)
        if inventory_candidate is not None
        else None
    )
    twohop_vs_inv = (
        compute_base_fee_crossover_wei(twohop_candidate, inventory_candidate)
        if inventory_candidate is not None
        else None
    )

    chosen_low = low_base_fee_wei
    chosen_normal = normal_base_fee_wei
    chosen_high = high_base_fee_wei

    if auto_bracket_crossover:
        max_prof_twohop = _max_profitable_base_fee_wei(twohop_candidate, eth_redeemed_wei)
        max_prof_direct = _max_profitable_base_fee_wei(direct_candidate, eth_redeemed_wei)

        cross_dt = direct_vs_twohop.get("crossover_base_fee_wei")
        cross_di = None if direct_vs_inv is None else direct_vs_inv.get("crossover_base_fee_wei")
        cross_ti = None if twohop_vs_inv is None else twohop_vs_inv.get("crossover_base_fee_wei")

        if direct_vs_twohop["dominance"] == "crossover" and isinstance(cross_dt, int):
            # Low regime: strictly below cross_dt (and below twohop_vs_inv if crossover).
            upper_low_excl = cross_dt
            if isinstance(cross_ti, int) and cross_ti < upper_low_excl:
                upper_low_excl = cross_ti
            upper_low_incl = min(upper_low_excl - 1, max_prof_twohop)
            if upper_low_incl >= 1 and not (1 <= chosen_low <= upper_low_incl):
                candidate_low = (
                    upper_low_excl - 5_000_000
                    if upper_low_excl > 5_000_000
                    else max(1, upper_low_excl // 2)
                )
                chosen_low = max(1, min(candidate_low, upper_low_incl))

            # Normal regime: >= cross_dt and strictly below direct_vs_inv crossover.
            lower_norm = cross_dt
            upper_norm_incl = (
                min(cross_di - 1, max_prof_direct) if isinstance(cross_di, int) else max_prof_direct
            )
            if lower_norm <= upper_norm_incl and not (
                lower_norm <= chosen_normal <= upper_norm_incl
            ):
                span = upper_norm_incl - lower_norm
                step = min(50_000_000, max(1, span // 2)) if span > 0 else 0
                chosen_normal = min(upper_norm_incl, lower_norm + step)

        if inventory_candidate is not None:
            max_prof_inv = _max_profitable_base_fee_wei(inventory_candidate, eth_redeemed_wei)
            inv_floors = [1]
            if isinstance(cross_di, int):
                inv_floors.append(cross_di)
            if isinstance(cross_ti, int):
                inv_floors.append(cross_ti)
            lower_high = max(inv_floors)
            if lower_high <= max_prof_inv:
                if not (lower_high <= chosen_high <= max_prof_inv):
                    target_high = max(high_base_fee_wei, lower_high + 500_000_000)
                    chosen_high = max(lower_high, min(target_high, max_prof_inv))
            elif chosen_high < lower_high:
                chosen_high = max(high_base_fee_wei, lower_high + 500_000_000)

    return {
        "regime_low_base_fee": {
            "requested_base_fee_wei": low_base_fee_wei,
            "scenario_base_fee_wei": chosen_low,
            "auto_bracketed": chosen_low != low_base_fee_wei,
        },
        "regime_normal_base_fee": {
            "requested_base_fee_wei": normal_base_fee_wei,
            "scenario_base_fee_wei": chosen_normal,
            "auto_bracketed": chosen_normal != normal_base_fee_wei,
        },
        "regime_high_base_fee_inventory": {
            "requested_base_fee_wei": high_base_fee_wei,
            "scenario_base_fee_wei": chosen_high,
            "auto_bracketed": chosen_high != high_base_fee_wei,
        },
    }


def _read_reth_exchange_rate_wad(
    reth_contract: Any,
    probe_size_reth_wei: int,
) -> tuple[int, int, str]:
    """Read live rETH exchange rate WAD and verify exact consistency with ``getEthValue``."""
    source = "getExchangeRate"
    try:
        rate_wad = int(reth_contract.functions.getExchangeRate().call())
    except ContractLogicError, Web3Exception, ValueError:
        source = "getEthValue_1e18"
        rate_wad = int(reth_contract.functions.getEthValue(WAD).call())
    if rate_wad <= 0:
        raise RuntimeError(f"invalid rETH exchange_rate_wad: {rate_wad}")
    eth_redeemed_wei = int(reth_contract.functions.getEthValue(probe_size_reth_wei).call())
    expected_eth_redeemed = (probe_size_reth_wei * rate_wad) // WAD
    # Rocket Pool mainnet `getEthValue` performs a single floor division while `getExchangeRate`
    # truncates at 1e18 precision first, so they can differ by at most `ceil(probe_size / WAD)` wei.
    max_rounding_wei = max(1, _ceil_div(probe_size_reth_wei, WAD))
    if abs(eth_redeemed_wei - expected_eth_redeemed) > max_rounding_wei:
        raise RuntimeError(
            f"rETH getEthValue({probe_size_reth_wei})={eth_redeemed_wei} diverged from "
            f"(probe * rate_wad)//WAD={expected_eth_redeemed} beyond {max_rounding_wei} wei"
        )
    return rate_wad, eth_redeemed_wei, source


def _extract_revert_hex(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    err = resp.get("error")
    if not isinstance(err, dict):
        return ""
    raw_data: Any = err.get("data")
    if isinstance(raw_data, dict):
        raw_data = raw_data.get("data")
    if isinstance(raw_data, str) and raw_data.lower().startswith("0x"):
        return raw_data.lower()
    return ""


def _preview_atomic_eth_call(
    w3: Web3,
    *,
    from_cs: str,
    to_cs: str,
    calldata: str,
    expected_reth_wei: int,
    route_label: str,
) -> dict[str, Any]:
    """Execute read-only ``eth_call`` on the deployed executor to obtain exact EVM quote."""
    resp = w3.provider.make_request(
        RPCEndpoint("eth_call"),
        [{"from": from_cs, "to": to_cs, "data": calldata}, "latest"],
    )
    if isinstance(resp, dict) and resp.get("error") is None and isinstance(resp.get("result"), str):
        raw_res = bytes.fromhex(resp["result"].removeprefix("0x"))
        if len(raw_res) != 128:
            raise RuntimeError(
                f"unexpected {route_label} eth_call return size: {len(raw_res)} bytes"
            )
        reth_burned, eth_owed, eth_redeemed, net_eth = abi_decode(
            ["uint256", "uint256", "uint256", "uint256"],
            raw_res,
        )
        reth_burned_i = int(reth_burned)
        eth_owed_i = int(eth_owed)
        eth_redeemed_i = int(eth_redeemed)
        net_eth_i = int(net_eth)
        if reth_burned_i != expected_reth_wei:
            raise RuntimeError(
                f"{route_label} preview reth_burned ({reth_burned_i}) != expected "
                f"probe_size ({expected_reth_wei})"
            )
        return {
            "route": route_label,
            "executable_positive_spread": True,
            "reth_burn_wei": reth_burned_i,
            "eth_in_wei": eth_owed_i,
            "eth_redeemed_wei": eth_redeemed_i,
            "gross_spread_wei": eth_redeemed_i - eth_owed_i,
            "preview_net_eth_wei": net_eth_i,
        }

    revert_hex = _extract_revert_hex(resp)
    if (
        revert_hex.startswith(_ERR_INSUFFICIENT_BURN_PROCEEDS_SELECTOR)
        and len(revert_hex) == 2 + 8 + 128
    ):
        eth_redeemed_r, eth_owed_r = abi_decode(
            ["uint256", "uint256"],
            bytes.fromhex(revert_hex[10:]),
        )
        eth_redeemed_i = int(eth_redeemed_r)
        eth_owed_i = int(eth_owed_r)
        return {
            "route": route_label,
            "executable_positive_spread": False,
            "reth_burn_wei": expected_reth_wei,
            "eth_in_wei": eth_owed_i,
            "eth_redeemed_wei": eth_redeemed_i,
            "gross_spread_wei": eth_redeemed_i - eth_owed_i,
            "preview_net_eth_wei": 0,
        }
    decoded_reason = decode_revert_reason(revert_hex, resp)
    raise RuntimeError(
        f"{route_label} read-only eth_call preview reverted: {decoded_reason} (resp={resp!r})"
    )


def _build_competing_decision_for_candidate(
    *,
    candidate: RethBurnRouteCandidate,
    block_number: int,
    block_hash: str,
    collateral_epoch_id: str,
    exchange_rate_wad: int,
    preferred_base_fee_wei: int,
    fallback_base_fee_wei: int,
    inventory_reth_wei: int,
    max_bribe_share_bps: int,
) -> tuple[RethBurnArbitrationDecision, int]:
    """Build an eligible competing single-route decision on the SAME block & collateral epoch."""
    decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=collateral_epoch_id,
        reth_burn_wei=candidate.reth_burn_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=preferred_base_fee_wei,
        candidates=(candidate,),
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=1,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    if decision.has_eligible_route:
        return decision, preferred_base_fee_wei

    # If high gas priced out the rival route at `preferred_base_fee_wei`, model a stale/optimistic
    # rival worker evaluating the same locked epoch under `fallback_base_fee_wei`.
    fallback_decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=collateral_epoch_id,
        reth_burn_wei=candidate.reth_burn_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=fallback_base_fee_wei,
        candidates=(candidate,),
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=1,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    if fallback_decision.has_eligible_route:
        return fallback_decision, fallback_base_fee_wei

    zero_fee_decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=collateral_epoch_id,
        reth_burn_wei=candidate.reth_burn_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=0,
        candidates=(candidate,),
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=1,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    return zero_fee_decision, 0


def run_dynamic_pbs_drill_on_w3(
    w3: Web3,
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    hardfork: str = _DEFAULT_HARDFORK,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    ekubo_core_address: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager_address: str = UNIV4_POOL_MANAGER_ADDRESS,
    wsteth_address: str = WSTETH_ADDRESS,
    fund_reth_collateral_wei: int = _DEFAULT_FUND_RETH_COLLATERAL_WEI,
    probe_size_reth_wei: int = _DEFAULT_PROBE_SIZE_RETH_WEI,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    inventory_reth_wei: int = _DEFAULT_INVENTORY_RETH_WEI,
    inventory_refill_cost_bps: int = _DEFAULT_INVENTORY_REFILL_COST_BPS,
    low_base_fee_wei: int = _DEFAULT_LOW_BASE_FEE_WEI,
    normal_base_fee_wei: int = _DEFAULT_NORMAL_BASE_FEE_WEI,
    high_base_fee_wei: int = _DEFAULT_HIGH_BASE_FEE_WEI,
    auto_bracket_crossover: bool = True,
    minipools: tuple[str, ...] = (),
    use_access_list: bool = True,
    rust_arbiter_verify: bool = False,
    rust_bridge: RustArbiterBridge | None = None,
    lifecycle_model_json: Path | None = None,
    lifecycle_model: OpportunityLifecycleModel | Mapping[str, Any] | None = None,
    fast_inclusion_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_inclusion_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    verify_both_atomic_paths: bool = False,
    execute_inventory_onchain: bool = False,
    inventory_call_style: InventoryCallStyle = "exact",
    atomic_call_style: Literal["struct", "packed"] = "struct",
    inventory_sentinel_wei: int = 1,
    inventory_allow_canonical_minipool_codehash: bool = False,
    atomic_allow_canonical_minipool_codehash: bool = False,
    inventory_donor_candidates: Sequence[str] | None = None,
    fund_minipools_wei: int = 0,
    benchmark_minipool_gas_increment: bool = False,
) -> dict[str, Any]:
    """Execute the multi-regime dynamic arbiter -> PBS Osaka Anvil drill on an active ``Web3``."""
    if lifecycle_model_json is not None and lifecycle_model is not None:
        raise ValueError("pass at most one of lifecycle_model_json or lifecycle_model")
    validated = validate_dynamic_drill_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=1,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        probe_size_reth_wei=probe_size_reth_wei,
        bribe_wei=bribe_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        low_base_fee_wei=low_base_fee_wei,
        normal_base_fee_wei=normal_base_fee_wei,
        high_base_fee_wei=high_base_fee_wei,
        auto_bracket_crossover=auto_bracket_crossover,
        minipools=minipools,
        startup_timeout_s=1,
        rust_arbiter_verify=rust_arbiter_verify,
        lifecycle_model_json=lifecycle_model_json,
        fast_inclusion_lag_blocks=fast_inclusion_lag_blocks,
        slow_inclusion_lag_blocks=slow_inclusion_lag_blocks,
        revert_share_of_miss_bps=revert_share_of_miss_bps,
        verify_both_atomic_paths=verify_both_atomic_paths,
        execute_inventory_onchain=execute_inventory_onchain,
        inventory_call_style=inventory_call_style,
        atomic_call_style=atomic_call_style,
        inventory_sentinel_wei=inventory_sentinel_wei,
        inventory_allow_canonical_minipool_codehash=inventory_allow_canonical_minipool_codehash,
        atomic_allow_canonical_minipool_codehash=atomic_allow_canonical_minipool_codehash,
        fund_minipools_wei=fund_minipools_wei,
        benchmark_minipool_gas_increment=benchmark_minipool_gas_increment,
    )
    fast_lag: int = validated["fast_inclusion_lag_blocks"]
    slow_lag: int = validated["slow_inclusion_lag_blocks"]
    revert_share: int = validated["revert_share_of_miss_bps"]
    active_lifecycle_model: dict[str, Any] | None = validated["lifecycle_model"]
    if active_lifecycle_model is None and lifecycle_model is not None:
        active_lifecycle_model = resolve_verified_lifecycle_model(
            lifecycle_model,
            fast_lag_blocks=fast_lag,
            slow_lag_blocks=slow_lag,
        )
    active_rust_bridge: RustArbiterBridge | None = (
        init_rust_arbiter_bridge(rust_bridge) if validated["rust_arbiter_verify"] else None
    )
    policy: PbsBundlePolicy = validated["policy"]
    resolved_minipools: tuple[str, ...] = validated["minipools"]
    checksum_minipools = [Web3.to_checksum_address(mp) for mp in resolved_minipools]
    probe_size: int = validated["probe_size_reth_wei"]
    resolved_bribe: int = validated["bribe_wei"]
    synthetic_collateral: int = validated["fund_reth_collateral_wei"]
    resolved_fund_minipools_wei: int = validated["fund_minipools_wei"]
    benchmark_mp_gas: bool = validated["benchmark_minipool_gas_increment"]
    minipools_funded = resolved_fund_minipools_wei > 0 and len(checksum_minipools) > 0

    _assert_loopback_w3_provider(w3)
    chain_id = int(w3.eth.chain_id)
    if chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        raise RuntimeError(f"expected Ethereum mainnet chain_id=1 on fork, got {chain_id}")

    fork_block = w3.eth.get_block("latest")
    fork_block_number = int(fork_block["number"])
    fork_hash_raw = fork_block["hash"]
    fork_block_hash = (
        fork_hash_raw.lower()
        if isinstance(fork_hash_raw, str)
        else ("0x" + bytes(fork_hash_raw).hex())
    )
    fork_block_timestamp = int(fork_block["timestamp"])
    fork_base_fee_wei = int(fork_block.get("baseFeePerGas", 0))

    reth_cs = Web3.to_checksum_address(normalize_address(reth_address))
    ekubo_cs = Web3.to_checksum_address(normalize_address(ekubo_core_address))
    univ4_cs = Web3.to_checksum_address(normalize_address(univ4_pool_manager_address))
    wsteth_cs = Web3.to_checksum_address(normalize_address(wsteth_address))
    if int(normalize_address(wsteth_cs), 16) >= int(normalize_address(reth_cs), 16):
        raise ValueError("wsteth_address must be strictly less than reth_address for UniV4")

    reth_code = bytes(w3.eth.get_code(reth_cs))
    ekubo_code = bytes(w3.eth.get_code(ekubo_cs))
    univ4_code = bytes(w3.eth.get_code(univ4_cs))
    wsteth_code = bytes(w3.eth.get_code(wsteth_cs))
    for label, addr, code in (
        ("rETH", reth_cs, reth_code),
        ("Ekubo Core", ekubo_cs, ekubo_code),
        ("Uniswap v4 PoolManager", univ4_cs, univ4_code),
        ("wstETH", wsteth_cs, wsteth_code),
    ):
        if not code:
            raise RuntimeError(f"{label} target {addr} has empty runtime bytecode on fork")

    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )
    atomic_abi, atomic_bin = load_atomic_executor_artifact(
        resolved_artifacts,
        require_wsteth_two_hop=True,
    )
    _validate_atomic_executor_abi(
        atomic_abi,
        atomic_allow_canonical_minipool_codehash=validated[
            "atomic_allow_canonical_minipool_codehash"
        ],
    )

    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    coinbase_acct = Account.create()
    inventory_shadow_target = Account.create()
    if (
        len(
            {
                normalize_address(acct.address)
                for acct in (
                    owner,
                    operator,
                    guardian,
                    treasury,
                    revenue_sink,
                    coinbase_acct,
                    inventory_shadow_target,
                )
            }
        )
        != 7
    ):
        raise RuntimeError("ephemeral drill accounts must be strictly distinct")

    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * 10**18)])
    _rpc_request(w3, "anvil_setBalance", [operator.address, hex(100 * 10**18)])
    coinbase_cs = Web3.to_checksum_address(coinbase_acct.address)
    _rpc_request(w3, "anvil_setCoinbase", [coinbase_cs])
    _rpc_request(w3, "anvil_setBalance", [coinbase_cs, hex(10 * 10**18)])

    if synthetic_collateral > 0:
        reth_eth_before = int(w3.eth.get_balance(reth_cs))
        target_reth_eth = reth_eth_before + synthetic_collateral
        _rpc_request(w3, "anvil_setBalance", [reth_cs, hex(target_reth_eth)])
        if int(w3.eth.get_balance(reth_cs)) != target_reth_eth:
            raise RuntimeError("anvil_setBalance failed to seed synthetic rETH collateral")

    minipools_provenance: list[dict[str, Any]] = []
    if checksum_minipools and (minipools_funded or benchmark_mp_gas):
        minipools_provenance = verify_and_fund_minipools_on_w3(
            w3,
            checksum_minipools=checksum_minipools,
            fund_minipools_wei=resolved_fund_minipools_wei,
        )

    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_QUOTE_ABI)
    wsteth_contract = w3.eth.contract(address=wsteth_cs, abi=_ERC20_BALANCE_ABI)
    exchange_rate_wad, eth_redeemed_wei, rate_source = _read_reth_exchange_rate_wad(
        reth_contract,
        probe_size,
    )

    direct_pool_config_bytes = parse_pool_config(_DIRECT_EKUBO_POOL_CONFIG_HEX)
    twohop_pool_config_bytes = parse_pool_config(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG)
    sqrt_ratio_limit = parse_sqrt_ratio_limit(_DEFAULT_SQRT_RATIO_LIMIT_HEX)
    univ4_sqrt_price_limit_x96 = parse_sqrt_price_limit_x96(_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96)

    twohop_pool_key = (
        wsteth_cs,
        reth_cs,
        DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        Web3.to_checksum_address(_ZERO_ADDRESS),
    )
    target_contract_bribe_cap = max(policy.max_bribe_wei, resolved_bribe)
    operator_cs = Web3.to_checksum_address(operator.address)
    exec_contract = deploy_atomic_executor_on_w3(
        w3,
        owner=owner,
        operator_cs=operator_cs,
        guardian_cs=Web3.to_checksum_address(guardian.address),
        treasury_cs=Web3.to_checksum_address(treasury.address),
        revenue_sink_cs=Web3.to_checksum_address(revenue_sink.address),
        reth_cs=reth_cs,
        ekubo_cs=ekubo_cs,
        univ4_cs=univ4_cs,
        wsteth_cs=wsteth_cs,
        artifacts_dir=resolved_artifacts,
        checksum_minipools=checksum_minipools,
        target_bribe_cap_wei=target_contract_bribe_cap,
        twohop_pool_config_bytes=twohop_pool_config_bytes,
        twohop_pool_key=twohop_pool_key,
        atomic_allow_canonical_minipool_codehash=validated[
            "atomic_allow_canonical_minipool_codehash"
        ],
        atomic_abi=atomic_abi,
        atomic_bin=atomic_bin,
    )

    executor_cs = Web3.to_checksum_address(exec_contract.address)
    inventory_target_cs = Web3.to_checksum_address(inventory_shadow_target.address)

    # Enforce 0-wei starting inventory across ETH, rETH, and wstETH on atomic executor.
    pre_eth = int(w3.eth.get_balance(executor_cs))
    pre_reth = int(reth_contract.functions.balanceOf(executor_cs).call())
    pre_wsteth = int(wsteth_contract.functions.balanceOf(executor_cs).call())
    if pre_eth != 0 or pre_reth != 0 or pre_wsteth != 0:
        raise RuntimeError(
            f"atomic executor must start with 0 wei ETH/rETH/wstETH; "
            f"got eth={pre_eth}, reth={pre_reth}, wsteth={pre_wsteth}"
        )

    inv_exec_contract: Any | None = None
    inv_executor_cs: str | None = None
    inv_donor_cs: str | None = None
    inv_min_dust_sentinel_wei: int = validated["inventory_sentinel_wei"]
    if validated["execute_inventory_onchain"]:
        inv_exec_contract, inv_min_dust_sentinel_wei = deploy_and_configure_inventory_executor(
            w3,
            owner=owner,
            operator_cs=operator_cs,
            guardian_cs=Web3.to_checksum_address(guardian.address),
            treasury_cs=Web3.to_checksum_address(treasury.address),
            revenue_sink_cs=Web3.to_checksum_address(revenue_sink.address),
            reth_cs=reth_cs,
            artifacts_dir=resolved_artifacts,
            checksum_minipools=checksum_minipools,
            target_bribe_cap_wei=target_contract_bribe_cap,
            inventory_sentinel_wei=validated["inventory_sentinel_wei"],
            inventory_allow_canonical_minipool_codehash=validated[
                "inventory_allow_canonical_minipool_codehash"
            ],
            require_fallback_abi=validated["inventory_call_style"] == "raw_fallback",
        )
        inv_exec_addr_cs = Web3.to_checksum_address(inv_exec_contract.address)
        inv_executor_cs = inv_exec_addr_cs
        inv_reth_target: int = validated["inventory_reth_wei"]
        if inv_reth_target < probe_size + inv_min_dust_sentinel_wei:
            raise ValueError(
                f"inventory_reth_wei ({inv_reth_target}) must be >= probe_size_reth_wei "
                f"({probe_size}) + minDustSentinelWei ({inv_min_dust_sentinel_wei})"
            )
        inv_pre_eth = int(w3.eth.get_balance(inv_exec_addr_cs))
        if inv_pre_eth != 0:
            raise RuntimeError(f"inventory executor must start with 0 wei ETH, got {inv_pre_eth}")
        inv_donor_cs = fund_inventory_executor_reth_from_non_dex_donor(
            w3,
            reth_contract=reth_contract,
            inventory_executor_cs=inv_exec_addr_cs,
            amount_wei=inv_reth_target,
            donor_candidates=(
                NON_DEX_RETH_DONOR_CANDIDATES
                if inventory_donor_candidates is None
                else inventory_donor_candidates
            ),
            forbidden_dex_addresses=(ekubo_cs, univ4_cs),
        )
        inventory_target_cs = inv_exec_addr_cs

    # Capture clean parent snapshot shared by all 3 isolated regime scenarios.
    active_snapshot = _rpc_request(w3, "evm_snapshot", [])
    state_block = w3.eth.get_block("latest")
    state_block_number = int(state_block["number"])
    state_hash_raw = state_block["hash"]
    state_block_hash = (
        state_hash_raw.lower()
        if isinstance(state_hash_raw, str)
        else ("0x" + bytes(state_hash_raw).hex())
    )
    state_timestamp = int(state_block["timestamp"])
    target_block = state_block_number + 1
    deadline = state_timestamp + 600
    operator_nonce = w3.eth.get_transaction_count(operator.address)

    expected_direct_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=reth_cs,
        pool_config=direct_pool_config_bytes,
    )
    expected_twohop_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=wsteth_cs,
        pool_config=twohop_pool_config_bytes,
    )
    expected_twohop_univ4_pool_id = derive_univ4_pool_id(
        currency0=wsteth_cs,
        reth_address=reth_cs,
        fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    )

    # ------------------------------------------------------------------
    # Live on-chain quotes via read-only eth_call at exact probe_size
    # ------------------------------------------------------------------
    direct_preview_fn = _build_atomic_contract_fn(
        exec_contract,
        executor_mode="atomic_ekubo",
        deadline=deadline,
        reth_cs=reth_cs,
        checksum_minipools=checksum_minipools,
        bribe_wei=0,
        min_reth_out_wei=probe_size,
        min_net_eth_wei=0,
        pool_config_bytes=direct_pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=-probe_size,
        skip_ahead=_EKUBO_IS_TOKEN1_BIT,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        univ4_amount_specified=1,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
    )
    direct_quote = _preview_atomic_eth_call(
        w3,
        from_cs=operator_cs,
        to_cs=executor_cs,
        calldata=_encode_calldata(direct_preview_fn),
        expected_reth_wei=probe_size,
        route_label="direct_single:ekubo_0x964a1828",
    )

    twohop_max_eth_preview = max(eth_redeemed_wei * 2, probe_size * 4)
    twohop_preview_fn = _build_atomic_contract_fn(
        exec_contract,
        executor_mode="atomic_wsteth_two_hop",
        deadline=deadline,
        reth_cs=reth_cs,
        checksum_minipools=checksum_minipools,
        bribe_wei=0,
        min_reth_out_wei=probe_size,
        min_net_eth_wei=0,
        pool_config_bytes=direct_pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=1,
        skip_ahead=0,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        univ4_amount_specified=1,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        wsteth_cs=wsteth_cs,
        twohop_ekubo_pool_config_bytes=twohop_pool_config_bytes,
        twohop_univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        twohop_univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        twohop_reth_out_wei=probe_size,
        twohop_max_eth_owed_wei=twohop_max_eth_preview,
    )
    twohop_quote = _preview_atomic_eth_call(
        w3,
        from_cs=operator_cs,
        to_cs=executor_cs,
        calldata=_encode_calldata(twohop_preview_fn),
        expected_reth_wei=probe_size,
        route_label="wsteth_two_hop:ekubo_0xb89fdd4f_univ4_0xf24af07c",
    )

    direct_candidate = RethBurnRouteCandidate(
        route_id=f"direct_single:{EKUBO_ETH_RETH_VENUE}",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(expected_direct_ekubo_pool_id,),
        reth_burn_wei=probe_size,
        eth_in_wei=direct_quote["eth_in_wei"],
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
        bribe_wei=resolved_bribe,
    )
    twohop_venue = f"wsteth_two_hop:{expected_twohop_univ4_pool_id[:10]}"
    twohop_candidate = RethBurnRouteCandidate(
        route_id=twohop_venue,
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue=twohop_venue,
        pool_ids=(expected_twohop_ekubo_pool_id, expected_twohop_univ4_pool_id),
        reth_burn_wei=probe_size,
        eth_in_wei=twohop_quote["eth_in_wei"],
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
        bribe_wei=resolved_bribe,
    )

    inventory_candidate: RethBurnRouteCandidate | None = None
    inv_reth_avail: int = validated["inventory_reth_wei"]
    refill_bps: int = validated["inventory_refill_cost_bps"]
    if inv_reth_avail >= probe_size:
        best_dex_eth_in = min(direct_candidate.eth_in_wei, twohop_candidate.eth_in_wei)
        refill_cost_wei = (
            0 if refill_bps == 0 else _ceil_div(best_dex_eth_in * refill_bps, BPS_DENOM)
        )
        inventory_candidate = RethBurnRouteCandidate(
            route_id="light_inventory",
            route_family="light_inventory",
            path_tier="fast",
            venue="light_inventory",
            pool_ids=(),
            reth_burn_wei=probe_size,
            eth_in_wei=best_dex_eth_in,
            gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
            bribe_wei=resolved_bribe,
            extra_cost_wei=refill_cost_wei,
            requires_inventory_reth_wei=probe_size,
        )

    raw_all_candidates: tuple[RethBurnRouteCandidate, ...] = (
        (direct_candidate, twohop_candidate, inventory_candidate)
        if inventory_candidate is not None
        else (direct_candidate, twohop_candidate)
    )

    global_lifecycle_meta: dict[str, Any] | None = None
    if active_lifecycle_model is not None:
        active_all_candidates, global_lifecycle_meta = apply_lifecycle_model_to_candidates(
            raw_all_candidates,
            active_lifecycle_model,
            fast_lag_blocks=fast_lag,
            slow_lag_blocks=slow_lag,
            revert_share_of_miss_bps=revert_share,
        )
        active_by_route_id = {cand.route_id: cand for cand in active_all_candidates}
        active_direct_candidate = active_by_route_id[direct_candidate.route_id]
        active_twohop_candidate = active_by_route_id[twohop_candidate.route_id]
    else:
        active_all_candidates = raw_all_candidates
        active_direct_candidate = direct_candidate
        active_twohop_candidate = twohop_candidate

    direct_vs_twohop_cross = compute_base_fee_crossover_wei(direct_candidate, twohop_candidate)
    direct_vs_inv_cross = (
        compute_base_fee_crossover_wei(direct_candidate, inventory_candidate)
        if inventory_candidate is not None
        else None
    )
    twohop_vs_inv_cross = (
        compute_base_fee_crossover_wei(twohop_candidate, inventory_candidate)
        if inventory_candidate is not None
        else None
    )

    regime_fees = resolve_regime_base_fees(
        low_base_fee_wei=validated["low_base_fee_wei"],
        normal_base_fee_wei=validated["normal_base_fee_wei"],
        high_base_fee_wei=validated["high_base_fee_wei"],
        auto_bracket_crossover=validated["auto_bracket_crossover"],
        direct_candidate=direct_candidate,
        twohop_candidate=twohop_candidate,
        inventory_candidate=inventory_candidate,
        eth_redeemed_wei=eth_redeemed_wei,
    )

    builder_targets = tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG)
    all_raw_txs: list[str] = []
    scenarios_out: dict[str, dict[str, Any]] = {}
    rust_arbiter_us_samples: list[int] = []
    rust_scenarios_verified = 0
    rust_all_sha256_matched = True
    raw_vs_calibrated_winner_flips = 0
    natural_scenario_order = (
        "regime_low_base_fee",
        "regime_normal_base_fee",
        "regime_high_base_fee_inventory",
    )
    req_id_cursor = 1

    def _run_scenario(
        *,
        scenario_name: str,
        requested_base_fee_wei: int,
        scen_base_fee: int,
        auto_bracketed: bool,
        scenario_raw_candidates: tuple[RethBurnRouteCandidate, ...],
        scenario_active_candidates: tuple[RethBurnRouteCandidate, ...],
        explicit_route_isolation: bool = False,
    ) -> None:
        nonlocal active_snapshot
        nonlocal req_id_cursor
        nonlocal rust_scenarios_verified
        nonlocal rust_all_sha256_matched
        nonlocal raw_vs_calibrated_winner_flips

        # Restore identical parent snapshot for every scenario and re-snapshot for the next.
        reverted = _rpc_request(w3, "evm_revert", [active_snapshot])
        if reverted is not True:
            raise RuntimeError(f"evm_revert({active_snapshot}) failed for {scenario_name}")
        active_snapshot = _rpc_request(w3, "evm_snapshot", [])

        admitted_max_fee_wei = max(
            scen_base_fee,
            (scen_base_fee * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
        )
        epoch_id = f"epoch:{state_block_number}:{scenario_name}"
        ledger = AntiSelfBidLedger()

        decision = arbitrate_reth_burn_routes(
            block_number=state_block_number,
            block_hash=state_block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=probe_size,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=scen_base_fee,
            candidates=scenario_active_candidates,
            inventory_reth_wei=inv_reth_avail,
            min_net_profit_wei=1,
            max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
        )
        if not verify_decision_seal(decision.to_dict()):
            raise RuntimeError(f"arbiter decision seal verification failed in {scenario_name}")

        scenario_lifecycle_info: dict[str, Any] | None = None
        if active_lifecycle_model is not None and global_lifecycle_meta is not None:
            raw_decision = arbitrate_reth_burn_routes(
                block_number=state_block_number,
                block_hash=state_block_hash,
                collateral_epoch_id=f"{epoch_id}:raw",
                reth_burn_wei=probe_size,
                exchange_rate_wad=exchange_rate_wad,
                base_fee_wei=scen_base_fee,
                candidates=scenario_raw_candidates,
                inventory_reth_wei=inv_reth_avail,
                min_net_profit_wei=1,
                max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
            )
            raw_winner_id = (
                None if raw_decision.selected is None else raw_decision.selected.candidate.route_id
            )
            raw_winner_family = (
                None
                if raw_decision.selected is None
                else raw_decision.selected.candidate.route_family
            )
            cal_winner_id = (
                None if decision.selected is None else decision.selected.candidate.route_id
            )
            cal_winner_family = (
                None if decision.selected is None else decision.selected.candidate.route_family
            )
            winner_flipped = raw_winner_id != cal_winner_id
            if winner_flipped:
                raw_vs_calibrated_winner_flips += 1
            scen_route_ids = {cand.route_id for cand in scenario_active_candidates}
            scenario_lifecycle_info = {
                "enabled": True,
                "model_sha256": global_lifecycle_meta["model_sha256"],
                "fast_lag_blocks": fast_lag,
                "slow_lag_blocks": slow_lag,
                "revert_share_of_miss_bps": revert_share,
                "raw_selected_route_id": raw_winner_id,
                "raw_selected_route_family": raw_winner_family,
                "calibrated_selected_route_id": cal_winner_id,
                "calibrated_selected_route_family": cal_winner_family,
                "winner_flipped": winner_flipped,
                "calibrated_route_ids": [
                    rid
                    for rid in global_lifecycle_meta["calibrated_route_ids"]
                    if rid in scen_route_ids
                ],
                "uncalibrated_route_ids": [
                    rid
                    for rid in global_lifecycle_meta["uncalibrated_route_ids"]
                    if rid in scen_route_ids
                ],
                **_authority_flags(),
            }

        rust_consensus_check: dict[str, Any] | None = None
        if active_rust_bridge is not None:
            rust_consensus_check = verify_decision_with_rust_arbiter(
                decision,
                scenario_active_candidates,
                active_rust_bridge,
                inventory_reth_wei=inv_reth_avail,
                min_net_profit_wei=1,
                max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
            )
            rust_scenarios_verified += 1
            rust_arbiter_us_samples.append(int(rust_consensus_check["rust_arbiter_us"]))
            if (
                rust_consensus_check["verified"] is not True
                or rust_consensus_check["python_decision_sha256"] != decision.decision_sha256
                or rust_consensus_check["rust_decision_sha256"] != decision.decision_sha256
            ):
                rust_all_sha256_matched = False

        exec_eth_before = int(w3.eth.get_balance(executor_cs))
        exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
        exec_wsteth_before = int(wsteth_contract.functions.balanceOf(executor_cs).call())

        built_state: dict[str, Any] = {}

        def _build_envelope_for_mode(
            _decision_dict: dict[str, Any],
            mode_str: str,
            *,
            _max_fee: int = admitted_max_fee_wei,
            _built: dict[str, Any] = built_state,
        ) -> PbsBundleEnvelope:
            if mode_str == "atomic_wsteth_two_hop":
                twohop_call_style: Literal["struct", "packed"] = validated["atomic_call_style"]
                twohop_step_mps = (
                    resolved_minipools[:1]
                    if (twohop_call_style == "packed" and benchmark_mp_gas)
                    else resolved_minipools
                )
                twohop_step_cs_mps = (
                    checksum_minipools[:1]
                    if (twohop_call_style == "packed" and benchmark_mp_gas)
                    else checksum_minipools
                )
                intent = WstethTwoHopBurnIntent(
                    deadline=deadline,
                    ekubo_pool_config="0x" + twohop_pool_config_bytes.hex(),
                    ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                    ekubo_skip_ahead=0,
                    univ4_currency0=wsteth_cs,
                    univ4_currency1=reth_cs,
                    univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                    univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                    reth_out_wei=probe_size,
                    univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                    max_eth_owed_wei=twohop_quote["eth_in_wei"],
                    min_reth_out_wei=probe_size,
                    bribe_wei=resolved_bribe,
                    min_net_eth_wei=1,
                    minipools=twohop_step_mps,
                    wsteth_address=wsteth_cs,
                    reth_address=reth_cs,
                    max_bribe_wei=max(policy.max_bribe_wei, resolved_bribe),
                )
                if twohop_call_style == "packed":
                    if len(twohop_step_mps) > 1:
                        raise ValueError(
                            "atomic_call_style='packed' supports at most 1 minipool (0d or 1d); "
                            f"got {len(twohop_step_mps)}"
                        )
                    twohop_path_name = (
                        "executeAtomicBurnWstethTwoHopPacked1"
                        if len(twohop_step_mps) == 1
                        else "executeAtomicBurnWstethTwoHopPacked"
                    )
                    twohop_w0, twohop_w1, twohop_w2, twohop_w3 = pack_atomic_wsteth_two_hop_words(
                        intermediate_token=wsteth_cs,
                        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                        ekubo_skip_ahead=0,
                        reth_out_wei=probe_size,
                        ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                        bribe_wei=resolved_bribe,
                        max_eth_owed_wei=twohop_quote["eth_in_wei"],
                        min_reth_out_wei=probe_size,
                        deadline=deadline,
                        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                        min_net_eth_after_bribe_wei=1,
                        reth_address=reth_cs,
                    )
                    calldata = encode_atomic_wsteth_two_hop_packed_calldata(
                        ekubo_pool_config=twohop_pool_config_bytes,
                        intermediate_token=wsteth_cs,
                        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                        ekubo_skip_ahead=0,
                        reth_out_wei=probe_size,
                        ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                        bribe_wei=resolved_bribe,
                        max_eth_owed_wei=twohop_quote["eth_in_wei"],
                        min_reth_out_wei=probe_size,
                        deadline=deadline,
                        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                        min_net_eth_after_bribe_wei=1,
                        minipools=twohop_step_mps,
                        reth_address=reth_cs,
                    )
                    twohop_intent_parity: bool | None = None
                    if _contract_abi_has_function(exec_contract, twohop_path_name):
                        twohop_fn_builder = getattr(exec_contract.functions, twohop_path_name)
                        twohop_contract_fn = (
                            twohop_fn_builder(
                                twohop_pool_config_bytes,
                                twohop_step_cs_mps[0],
                                twohop_w0,
                                twohop_w1,
                                twohop_w2,
                                twohop_w3,
                            )
                            if len(twohop_step_cs_mps) == 1
                            else twohop_fn_builder(
                                twohop_pool_config_bytes,
                                twohop_w0,
                                twohop_w1,
                                twohop_w2,
                                twohop_w3,
                            )
                        )
                        expected_twohop_abi_cd = _encode_calldata(twohop_contract_fn)
                        if expected_twohop_abi_cd.lower() != calldata.lower():
                            raise RuntimeError(
                                "encode_atomic_wsteth_two_hop_packed_calldata diverged from "
                                f"Solidity ABI ({twohop_path_name})"
                            )
                        twohop_intent_parity = True
                else:
                    twohop_path_name = "executeAtomicBurnWstethTwoHop"
                    twohop_fn = _build_atomic_contract_fn(
                        exec_contract,
                        executor_mode="atomic_wsteth_two_hop",
                        deadline=deadline,
                        reth_cs=reth_cs,
                        checksum_minipools=checksum_minipools,
                        bribe_wei=resolved_bribe,
                        min_reth_out_wei=probe_size,
                        min_net_eth_wei=1,
                        pool_config_bytes=direct_pool_config_bytes,
                        sqrt_ratio_limit=sqrt_ratio_limit,
                        eth_swap_in_wei=1,
                        skip_ahead=0,
                        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                        univ4_amount_specified=1,
                        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                        wsteth_cs=wsteth_cs,
                        twohop_ekubo_pool_config_bytes=twohop_pool_config_bytes,
                        twohop_univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                        twohop_univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                        twohop_reth_out_wei=probe_size,
                        twohop_max_eth_owed_wei=twohop_quote["eth_in_wei"],
                    )
                    calldata = _encode_calldata(twohop_fn)
                    if encode_wsteth_two_hop_burn_calldata(intent) != calldata.lower():
                        raise RuntimeError(
                            "WstethTwoHopBurnIntent calldata diverged from Solidity ABI"
                        )
                    twohop_intent_parity = True
                twohop_calldata_byte_len = len(bytes.fromhex(calldata.removeprefix("0x")))
                access_list: list[dict[str, Any]] = []
                if use_access_list:
                    access_list = _build_optimal_access_list(
                        w3,
                        sender_cs=operator_cs,
                        target_cs=executor_cs,
                        calldata=calldata,
                        coinbase_cs=coinbase_cs,
                    )
                raw_bytes, raw_hex = _sign_eip1559_tx(
                    operator,
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    nonce=operator_nonce,
                    to_address=executor_cs,
                    data=calldata,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    access_list=access_list or None,
                )
                all_raw_txs.append(raw_hex)
                env = build_wsteth_two_hop_bundle_envelope(
                    intent,
                    raw_txs=(raw_hex,),
                    target_block=target_block,
                    state_block_number=state_block_number,
                    min_timestamp=state_timestamp,
                    max_timestamp=state_timestamp + policy.max_slot_window_s,
                    expected_gross_wei=twohop_quote["gross_spread_wei"],
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    builder_targets=builder_targets,
                    policy=policy,
                )
                _built.update(
                    {
                        "envelope": env,
                        "raw_bytes": raw_bytes,
                        "access_list": access_list,
                        "path": twohop_path_name,
                        "calldata_bytes": twohop_calldata_byte_len,
                        "intent_calldata_parity": twohop_intent_parity,
                    }
                )
                return env

            if mode_str == "atomic_ekubo":
                atomic_call_style: Literal["struct", "packed"] = validated["atomic_call_style"]
                if atomic_call_style == "packed":
                    ekubo_step_mps = (
                        resolved_minipools[:1] if benchmark_mp_gas else resolved_minipools
                    )
                    ekubo_step_cs_mps = (
                        checksum_minipools[:1] if benchmark_mp_gas else checksum_minipools
                    )
                    if len(ekubo_step_mps) > 1:
                        raise ValueError(
                            "atomic_call_style='packed' supports at most 1 minipool (0d or 1d); "
                            f"got {len(ekubo_step_mps)}"
                        )
                    atomic_path_name = (
                        "executeAtomicBurnEkuboPacked1"
                        if len(ekubo_step_mps) == 1
                        else "executeAtomicBurnEkuboPacked"
                    )
                    word0, word1 = pack_atomic_ekubo_words(
                        abs_swap_amount_wei=probe_size,
                        sqrt_ratio_limit=sqrt_ratio_limit,
                        bribe_wei=resolved_bribe,
                        min_reth_out_wei=probe_size,
                        deadline=deadline,
                        min_net_eth_after_bribe_wei=1,
                        skip_ahead=0,
                    )
                    calldata = encode_atomic_ekubo_packed_calldata(
                        pool_config=direct_pool_config_bytes,
                        abs_swap_amount_wei=probe_size,
                        sqrt_ratio_limit=sqrt_ratio_limit,
                        bribe_wei=resolved_bribe,
                        min_reth_out_wei=probe_size,
                        deadline=deadline,
                        min_net_eth_after_bribe_wei=1,
                        skip_ahead=0,
                        minipools=ekubo_step_mps,
                    )
                    if _contract_abi_has_function(exec_contract, atomic_path_name):
                        ekubo_fn_builder = getattr(exec_contract.functions, atomic_path_name)
                        ekubo_contract_fn = (
                            ekubo_fn_builder(
                                direct_pool_config_bytes,
                                ekubo_step_cs_mps[0],
                                word0,
                                word1,
                            )
                            if len(ekubo_step_cs_mps) == 1
                            else ekubo_fn_builder(
                                direct_pool_config_bytes,
                                word0,
                                word1,
                            )
                        )
                        expected_abi_calldata = _encode_calldata(ekubo_contract_fn)
                        if expected_abi_calldata.lower() != calldata.lower():
                            raise RuntimeError(
                                "encode_atomic_ekubo_packed_calldata diverged from "
                                f"Solidity ABI ({atomic_path_name})"
                            )
                else:
                    atomic_path_name = "executeAtomicBurnEkubo"
                    ekubo_fn = _build_atomic_contract_fn(
                        exec_contract,
                        executor_mode="atomic_ekubo",
                        deadline=deadline,
                        reth_cs=reth_cs,
                        checksum_minipools=checksum_minipools,
                        bribe_wei=resolved_bribe,
                        min_reth_out_wei=probe_size,
                        min_net_eth_wei=1,
                        pool_config_bytes=direct_pool_config_bytes,
                        sqrt_ratio_limit=sqrt_ratio_limit,
                        eth_swap_in_wei=-probe_size,
                        skip_ahead=_EKUBO_IS_TOKEN1_BIT,
                        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                        univ4_amount_specified=1,
                        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                    )
                    calldata = _encode_calldata(ekubo_fn)
                calldata_byte_len = len(bytes.fromhex(calldata.removeprefix("0x")))
                access_list = []
                if use_access_list:
                    access_list = _build_optimal_access_list(
                        w3,
                        sender_cs=operator_cs,
                        target_cs=executor_cs,
                        calldata=calldata,
                        coinbase_cs=coinbase_cs,
                    )
                raw_bytes, raw_hex = _sign_eip1559_tx(
                    operator,
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    nonce=operator_nonce,
                    to_address=executor_cs,
                    data=calldata,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    access_list=access_list or None,
                )
                all_raw_txs.append(raw_hex)
                env = PbsBundleEnvelope(
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    target_block=target_block,
                    state_block_number=state_block_number,
                    min_timestamp=state_timestamp,
                    max_timestamp=state_timestamp + policy.max_slot_window_s,
                    raw_txs=(raw_hex,),
                    reverting_tx_hashes=(),
                    expected_bribe_wei=resolved_bribe,
                    expected_gross_wei=direct_quote["gross_spread_wei"],
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    builder_targets=builder_targets,
                    shadow_only=True,
                    execution_eligible=False,
                    release_permitted=False,
                    executor_mode="atomic_ekubo",
                )
                _built.update(
                    {
                        "envelope": env,
                        "raw_bytes": raw_bytes,
                        "access_list": access_list,
                        "path": atomic_path_name,
                        "calldata_bytes": calldata_byte_len,
                        "intent_calldata_parity": None,
                    }
                )
                return env

            if mode_str == "inventory":
                min_net_inv = max(1, eth_redeemed_wei - resolved_bribe)
                inv_call_style: InventoryCallStyle = validated["inventory_call_style"]
                if inv_call_style == "raw_fallback":
                    if len(resolved_minipools) > 2:
                        raise ValueError(
                            "inventory_call_style='raw_fallback' supports at most 2 minipools "
                            f"(0d/1d/2d); got {len(resolved_minipools)}"
                        )
                    inv_path_name = f"fallback_raw_{len(resolved_minipools)}d"
                    calldata = encode_inventory_burn_raw_fallback_calldata(
                        deadline=deadline,
                        reth_burn_wei=probe_size,
                        min_eth_out_wei=eth_redeemed_wei,
                        bribe_wei=resolved_bribe,
                        min_net_eth_after_bribe_wei=min_net_inv,
                        minipools=resolved_minipools,
                    )
                    expected_raw_len = (
                        INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
                        INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
                        INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
                    )[len(resolved_minipools)]
                    decoded_raw = decode_inventory_burn_raw_fallback_calldata(calldata)
                    if int(decoded_raw["calldata_bytes"]) != expected_raw_len or int(
                        decoded_raw["mode"]
                    ) != len(resolved_minipools):
                        raise RuntimeError(
                            f"unexpected {inv_path_name} raw_fallback calldata: "
                            f"len={decoded_raw['calldata_bytes']} (expected {expected_raw_len})"
                        )
                elif inv_call_style == "packed":
                    if len(resolved_minipools) == 0:
                        inv_path_name = "executeInventoryBurnPacked"
                    elif len(resolved_minipools) == 1:
                        inv_path_name = "executeInventoryBurnPacked1"
                    elif len(resolved_minipools) == 2:
                        inv_path_name = "executeInventoryBurnPacked2"
                    else:
                        raise ValueError(
                            "inventory_call_style='packed' supports at most 2 minipools "
                            f"(0d/1d/2d); got {len(resolved_minipools)}"
                        )
                    word0, word1 = pack_inventory_burn_words(
                        deadline=deadline,
                        reth_burn_wei=probe_size,
                        min_eth_out_wei=eth_redeemed_wei,
                        bribe_wei=resolved_bribe,
                        min_net_eth_after_bribe_wei=min_net_inv,
                    )
                    calldata = encode_inventory_burn_packed_calldata(
                        deadline=deadline,
                        reth_burn_wei=probe_size,
                        min_eth_out_wei=eth_redeemed_wei,
                        bribe_wei=resolved_bribe,
                        min_net_eth_after_bribe_wei=min_net_inv,
                        minipools=resolved_minipools,
                    )
                    if inv_exec_contract is not None and _contract_abi_has_function(
                        inv_exec_contract, inv_path_name
                    ):
                        fn_builder = getattr(inv_exec_contract.functions, inv_path_name)
                        if len(checksum_minipools) == 2:
                            contract_fn = fn_builder(
                                word0,
                                word1,
                                checksum_minipools[0],
                                checksum_minipools[1],
                            )
                        elif len(checksum_minipools) == 1:
                            contract_fn = fn_builder(word0, word1, checksum_minipools[0])
                        else:
                            contract_fn = fn_builder(word0, word1)
                        expected_abi_calldata = _encode_calldata(contract_fn)
                        if expected_abi_calldata.lower() != calldata.lower():
                            raise RuntimeError(
                                "encode_inventory_burn_packed_calldata diverged from "
                                f"Solidity ABI ({inv_path_name})"
                            )
                else:
                    inv_path_name = "executeInventoryBurnExact"
                    calldata = encode_inventory_burn_exact_calldata(
                        deadline=deadline,
                        reth_burn_wei=probe_size,
                        min_eth_out_wei=eth_redeemed_wei,
                        bribe_wei=resolved_bribe,
                        min_net_eth_after_bribe_wei=min_net_inv,
                        minipools=resolved_minipools,
                    )
                    if inv_exec_contract is not None:
                        expected_abi_calldata = _encode_calldata(
                            inv_exec_contract.functions.executeInventoryBurnExact(
                                (
                                    deadline,
                                    probe_size,
                                    eth_redeemed_wei,
                                    resolved_bribe,
                                    min_net_inv,
                                    checksum_minipools,
                                )
                            )
                        )
                        if expected_abi_calldata.lower() != calldata.lower():
                            raise RuntimeError(
                                "encode_inventory_burn_exact_calldata diverged from Solidity ABI"
                            )
                calldata_byte_len = len(bytes.fromhex(calldata.removeprefix("0x")))
                access_list = []
                if validated["execute_inventory_onchain"] and use_access_list:
                    access_list = _build_inventory_access_list(
                        w3,
                        sender_cs=operator_cs,
                        target_cs=inventory_target_cs,
                        calldata=calldata,
                        coinbase_cs=coinbase_cs,
                    )
                raw_bytes, raw_hex = _sign_eip1559_tx(
                    operator,
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    nonce=operator_nonce,
                    to_address=inventory_target_cs,
                    data=calldata,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    access_list=access_list or None,
                )
                all_raw_txs.append(raw_hex)
                env = PbsBundleEnvelope(
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    target_block=target_block,
                    state_block_number=state_block_number,
                    min_timestamp=state_timestamp,
                    max_timestamp=state_timestamp + policy.max_slot_window_s,
                    raw_txs=(raw_hex,),
                    reverting_tx_hashes=(),
                    expected_bribe_wei=resolved_bribe,
                    expected_gross_wei=eth_redeemed_wei,
                    max_fee_per_gas_wei=_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    builder_targets=builder_targets,
                    shadow_only=True,
                    execution_eligible=False,
                    release_permitted=False,
                    executor_mode="inventory",
                )
                _built.update(
                    {
                        "envelope": env,
                        "raw_bytes": raw_bytes,
                        "access_list": access_list,
                        "path": inv_path_name,
                        "calldata_bytes": calldata_byte_len,
                        "intent_calldata_parity": None,
                    }
                )
                return env

            raise ValueError(f"unsupported executor_mode in dynamic drill: {mode_str!r}")

        winner_is_atomic = (
            decision.selected is not None
            and decision.selected.candidate.route_family != "light_inventory"
        )
        selection: ArbiterPbsSelection = select_and_lock_pbs_route(
            decision,
            ledger,
            policy,
            _build_envelope_for_mode,
            scen_base_fee,
            state_timestamp,
            executor_eth_before_wei=exec_eth_before if winner_is_atomic else None,
            executor_reth_before_wei=exec_reth_before if winner_is_atomic else None,
            executor_wsteth_before_wei=(
                exec_wsteth_before
                if (
                    decision.selected is not None
                    and decision.selected.candidate.route_family == "wsteth_two_hop"
                )
                else None
            ),
            request_id_base=req_id_cursor,
            rust_consensus_check=rust_consensus_check,
        )
        req_id_cursor += 2
        selection_dict = selection.to_dict()
        selection_seal_ok = verify_selection_seal(selection_dict)

        # Verify competing rival routes on the SAME (block_number, collateral_epoch_id) are
        # rejected fail-closed with `submission_in_flight_locked`.
        competing_checks: list[dict[str, Any]] = []
        competing_all_blocked = False
        if selection.admitted and selection.ledger_locked and decision.selected is not None:
            winner_family = decision.selected.candidate.route_family
            rival_pairs: list[tuple[RethBurnRouteCandidate, RethBurnRouteCandidate]] = []
            if winner_family == "wsteth_two_hop":
                rival_pairs = [(active_direct_candidate, direct_candidate)]
            elif winner_family == "direct_single":
                rival_pairs = [(active_twohop_candidate, twohop_candidate)]
            elif winner_family == "light_inventory":
                rival_pairs = [
                    (active_direct_candidate, direct_candidate),
                    (active_twohop_candidate, twohop_candidate),
                ]

            competing_all_blocked = len(rival_pairs) > 0
            for active_rival, raw_rival in rival_pairs:
                comp_decision, comp_fee = _build_competing_decision_for_candidate(
                    candidate=active_rival,
                    block_number=state_block_number,
                    block_hash=state_block_hash,
                    collateral_epoch_id=epoch_id,
                    exchange_rate_wad=exchange_rate_wad,
                    preferred_base_fee_wei=scen_base_fee,
                    fallback_base_fee_wei=regime_fees["regime_low_base_fee"][
                        "scenario_base_fee_wei"
                    ],
                    inventory_reth_wei=inv_reth_avail,
                    max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
                )
                if not comp_decision.has_eligible_route and active_rival != raw_rival:
                    comp_decision, comp_fee = _build_competing_decision_for_candidate(
                        candidate=raw_rival,
                        block_number=state_block_number,
                        block_hash=state_block_hash,
                        collateral_epoch_id=epoch_id,
                        exchange_rate_wad=exchange_rate_wad,
                        preferred_base_fee_wei=scen_base_fee,
                        fallback_base_fee_wei=regime_fees["regime_low_base_fee"][
                            "scenario_base_fee_wei"
                        ],
                        inventory_reth_wei=inv_reth_avail,
                        max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
                    )
                if not comp_decision.has_eligible_route:
                    competing_all_blocked = False
                    competing_checks.append(
                        {
                            "blocked": False,
                            "admitted": False,
                            "reason": "rival_unprofitable_even_at_zero_gas",
                            "competing_route_id": active_rival.route_id,
                            "competing_route_family": active_rival.route_family,
                            "competing_base_fee_wei": comp_fee,
                        }
                    )
                    continue
                check: CompetingRouteBlockCheck = verify_competing_route_blocked(
                    comp_decision,
                    ledger,
                )
                check_dict = check.to_dict()
                check_dict["competing_base_fee_wei"] = comp_fee
                competing_checks.append(check_dict)
                if (
                    check.blocked is not True
                    or check.admitted is not False
                    or check.reason != "submission_in_flight_locked"
                ):
                    competing_all_blocked = False

        ledger_summary = ledger.summary()
        execution_dict: dict[str, Any]
        sim_verdict_dict: dict[str, Any] | None = None
        scenario_passed = False
        inventory_execution_executed: bool | None = None

        if selection.admitted and selection.executor_mode in (
            "atomic_wsteth_two_hop",
            "atomic_ekubo",
        ):
            active_mode: Literal["atomic_ekubo", "atomic_wsteth_two_hop"] = (
                "atomic_wsteth_two_hop"
                if selection.executor_mode == "atomic_wsteth_two_hop"
                else "atomic_ekubo"
            )
            built_env: PbsBundleEnvelope = built_state["envelope"]
            raw_tx_bytes: bytes = built_state["raw_bytes"]
            access_list_used: list[dict[str, Any]] = built_state["access_list"]
            atomic_calldata_bytes = (
                int(built_state["calldata_bytes"])
                if validated["atomic_call_style"] == "packed"
                else None
            )
            execution_dict, sim_verdict_dict, atomic_exec_ok = (
                _execute_and_verify_atomic_burn_on_w3(
                    w3,
                    reth_contract=reth_contract,
                    wsteth_contract=wsteth_contract,
                    reth_cs=reth_cs,
                    ekubo_cs=ekubo_cs,
                    univ4_cs=univ4_cs,
                    wsteth_cs=wsteth_cs,
                    executor_cs=executor_cs,
                    operator_cs=operator_cs,
                    coinbase_cs=coinbase_cs,
                    active_mode=active_mode,
                    expected_direct_ekubo_pool_id=expected_direct_ekubo_pool_id,
                    expected_twohop_ekubo_pool_id=expected_twohop_ekubo_pool_id,
                    expected_twohop_univ4_pool_id=expected_twohop_univ4_pool_id,
                    raw_tx_bytes=raw_tx_bytes,
                    built_env=built_env,
                    policy=policy,
                    resolved_bribe=resolved_bribe,
                    scen_base_fee=scen_base_fee,
                    access_list_used=access_list_used,
                    path_name=str(built_state["path"]),
                    calldata_bytes=atomic_calldata_bytes,
                    intent_calldata_parity=built_state["intent_calldata_parity"],
                )
            )
            scenario_passed = bool(
                selection.admitted
                and selection.ledger_locked
                and selection_seal_ok
                and atomic_exec_ok
                and competing_all_blocked
                and ledger_summary["self_bid_collisions_admitted"] == 0
            )
        elif selection.admitted and selection.executor_mode == "inventory":
            blocked_modes = {item.get("competing_executor_mode") for item in competing_checks}
            both_atomic_blocked = {
                "atomic_ekubo",
                "atomic_wsteth_two_hop",
            }.issubset(blocked_modes) and competing_all_blocked
            if validated["execute_inventory_onchain"]:
                if inv_executor_cs is None:
                    raise RuntimeError(
                        "inventory executor not deployed despite execute_inventory_onchain=True"
                    )
                inv_built_env: PbsBundleEnvelope = built_state["envelope"]
                inv_raw_bytes: bytes = built_state["raw_bytes"]
                inv_access_list: list[dict[str, Any]] = built_state["access_list"]
                inv_calldata_bytes = (
                    int(built_state["calldata_bytes"])
                    if validated["inventory_call_style"] in ("packed", "raw_fallback")
                    else None
                )
                execution_dict, sim_verdict_dict, inv_exec_ok = (
                    execute_and_verify_inventory_burn_on_w3(
                        w3,
                        reth_contract=reth_contract,
                        reth_cs=reth_cs,
                        inventory_executor_cs=inv_executor_cs,
                        operator_cs=operator_cs,
                        coinbase_cs=coinbase_cs,
                        raw_tx_bytes=inv_raw_bytes,
                        built_envelope=inv_built_env,
                        policy=policy,
                        probe_size_reth_wei=probe_size,
                        min_eth_out_wei=eth_redeemed_wei,
                        bribe_wei=resolved_bribe,
                        min_dust_sentinel_wei=inv_min_dust_sentinel_wei,
                        scen_base_fee_wei=scen_base_fee,
                        access_list_used=inv_access_list,
                        path_name=str(built_state["path"]),
                        calldata_bytes=inv_calldata_bytes,
                    )
                )
                execution_dict["both_competing_atomic_routes_blocked"] = both_atomic_blocked
                inventory_execution_executed = True
                scenario_passed = bool(
                    selection.admitted
                    and selection.ledger_locked
                    and selection_seal_ok
                    and inv_exec_ok
                    and both_atomic_blocked
                    and ledger_summary["self_bid_collisions_admitted"] == 0
                )
            else:
                latest_after = int(w3.eth.get_block("latest")["number"])
                state_unchanged = latest_after == state_block_number
                execution_dict = {
                    "executed_on_fork": False,
                    "path": built_state["path"],
                    **(
                        {"calldata_bytes": int(built_state["calldata_bytes"])}
                        if validated["inventory_call_style"] in ("packed", "raw_fallback")
                        else {}
                    ),
                    "inventory_envelope_validated": True,
                    "state_block_unchanged": state_unchanged,
                    "both_competing_atomic_routes_blocked": both_atomic_blocked,
                }
                scenario_passed = bool(
                    selection.admitted
                    and selection.ledger_locked
                    and selection_seal_ok
                    and state_unchanged
                    and both_atomic_blocked
                    and ledger_summary["self_bid_collisions_admitted"] == 0
                )
        else:
            execution_dict = {
                "executed_on_fork": False,
                "path": None,
                "skipped_reason": (
                    list(selection.rejection_reasons)
                    if selection.rejection_reasons
                    else ["no_eligible_route"]
                ),
            }
            if (
                validated["execute_inventory_onchain"]
                and scenario_name == "regime_high_base_fee_inventory"
            ):
                inventory_execution_executed = False
            scenario_passed = False

        scenario_record: dict[str, Any] = {
            "scenario": scenario_name,
            "requested_base_fee_wei": str(requested_base_fee_wei),
            "scenario_base_fee_wei": str(scen_base_fee),
            "auto_bracketed": auto_bracketed,
            "collateral_epoch_id": epoch_id,
            "arbiter_decision": decision.to_dict(),
            "pbs_selection": selection_dict,
            "pbs_selection_seal_verified": selection_seal_ok,
            "ledger_summary": ledger_summary,
            "competing_route_checks": competing_checks,
            "execution": execution_dict,
            "simulation_verdict": sim_verdict_dict,
            "passed": scenario_passed,
            **_authority_flags(),
        }
        if inventory_execution_executed is not None:
            scenario_record["execution_executed"] = inventory_execution_executed
        if explicit_route_isolation:
            scenario_record["explicit_route_isolation"] = True
            scenario_record["natural_regime_winner"] = False
        if scenario_lifecycle_info is not None:
            scenario_record["lifecycle_calibration"] = scenario_lifecycle_info
        scenarios_out[scenario_name] = scenario_record

    for scenario_name in natural_scenario_order:
        fee_cfg = regime_fees[scenario_name]
        _run_scenario(
            scenario_name=scenario_name,
            requested_base_fee_wei=fee_cfg["requested_base_fee_wei"],
            scen_base_fee=fee_cfg["scenario_base_fee_wei"],
            auto_bracketed=bool(fee_cfg["auto_bracketed"]),
            scenario_raw_candidates=raw_all_candidates,
            scenario_active_candidates=active_all_candidates,
            explicit_route_isolation=False,
        )

    natural_executed_modes = {
        scenarios_out[name]["pbs_selection"]["executor_mode"]
        for name in natural_scenario_order
        if scenarios_out[name]["execution"].get("executed_on_fork") is True
        and scenarios_out[name]["execution"].get("status") == 1
        and scenarios_out[name]["execution"].get("zero_wei_residuals") is True
    }
    natural_selected_modes = [
        scenarios_out[name]["pbs_selection"]["executor_mode"] for name in natural_scenario_order
    ]
    both_atomic_paths_selected_naturally = {
        "atomic_wsteth_two_hop",
        "atomic_ekubo",
    }.issubset(natural_executed_modes)

    secondary_atomic_verification: dict[str, Any] | None = None
    if validated["verify_both_atomic_paths"]:
        missing_atomic_modes = [
            mode
            for mode in ("atomic_wsteth_two_hop", "atomic_ekubo")
            if mode not in natural_executed_modes
        ]
        if not missing_atomic_modes:
            secondary_atomic_verification = {
                "needed": False,
                "already_covered_naturally": True,
            }
        elif len(missing_atomic_modes) == 1:
            missing_mode = missing_atomic_modes[0]
            if missing_mode == "atomic_wsteth_two_hop":
                target_quote = twohop_quote
                raw_target = twohop_candidate
                active_target = active_twohop_candidate
            else:
                target_quote = direct_quote
                raw_target = direct_candidate
                active_target = active_direct_candidate

            if target_quote.get("executable_positive_spread") is True:
                requested_sec_fee: int = validated["low_base_fee_wei"]
                max_prof_sec = _max_profitable_base_fee_wei(active_target, eth_redeemed_wei)
                if max_prof_sec >= 1 and requested_sec_fee > max_prof_sec:
                    sec_base_fee = max_prof_sec
                    sec_auto_bracketed = True
                else:
                    sec_base_fee = requested_sec_fee
                    sec_auto_bracketed = False

                _run_scenario(
                    scenario_name="regime_explicit_secondary_atomic",
                    requested_base_fee_wei=requested_sec_fee,
                    scen_base_fee=sec_base_fee,
                    auto_bracketed=sec_auto_bracketed,
                    scenario_raw_candidates=(raw_target,),
                    scenario_active_candidates=(active_target,),
                    explicit_route_isolation=True,
                )
                sec_scen = scenarios_out["regime_explicit_secondary_atomic"]
                sec_exec_ok = bool(
                    sec_scen["execution"].get("executed_on_fork") is True
                    and sec_scen["execution"].get("status") == 1
                    and sec_scen["execution"].get("zero_wei_residuals") is True
                    and sec_scen["pbs_selection"]["executor_mode"] == missing_mode
                )
                secondary_atomic_verification = {
                    "needed": True,
                    "already_covered_naturally": False,
                    "missing_natural_modes": [missing_mode],
                    "executed_mode": missing_mode if sec_exec_ok else None,
                    "scenario": "regime_explicit_secondary_atomic",
                    "explicit_route_isolation": True,
                    "natural_regime_winner": False,
                    "live_quote_executable_positive_spread": True,
                    "passed": bool(sec_scen["passed"] and sec_exec_ok),
                }
            else:
                secondary_atomic_verification = {
                    "needed": True,
                    "already_covered_naturally": False,
                    "missing_natural_modes": [missing_mode],
                    "executed_mode": None,
                    "scenario": None,
                    "skipped_reason": "live_quote_not_executable_positive_spread",
                    "live_quote_executable_positive_spread": False,
                    "passed": False,
                }
        else:
            secondary_atomic_verification = {
                "needed": True,
                "already_covered_naturally": False,
                "missing_natural_modes": missing_atomic_modes,
                "executed_mode": None,
                "scenario": None,
                "skipped_reason": "multiple_atomic_paths_missing_naturally",
                "passed": False,
            }

    executed_atomic_gas_used: dict[str, int | None] = {
        "atomic_ekubo": None,
        "atomic_wsteth_two_hop": None,
    }
    executed_inventory_gas_used: int | None = None
    executed_modes: set[str] = set()
    for scen in scenarios_out.values():
        if (
            scen["execution"].get("executed_on_fork") is True
            and scen["execution"].get("status") == 1
            and scen["execution"].get("zero_wei_residuals") is True
        ):
            exec_mode = scen["pbs_selection"]["executor_mode"]
            if isinstance(exec_mode, str):
                executed_modes.add(exec_mode)
                if (
                    exec_mode in executed_atomic_gas_used
                    and executed_atomic_gas_used[exec_mode] is None
                ):
                    executed_atomic_gas_used[exec_mode] = int(scen["execution"]["gas_used"])
                elif exec_mode == "inventory" and executed_inventory_gas_used is None:
                    executed_inventory_gas_used = int(scen["execution"]["gas_used"])

    selected_modes = [scen["pbs_selection"]["executor_mode"] for scen in scenarios_out.values()]
    total_collisions_admitted = sum(
        int(scen["ledger_summary"]["self_bid_collisions_admitted"])
        for scen in scenarios_out.values()
    )
    total_collisions_prevented = sum(
        int(scen["ledger_summary"]["self_bid_collisions_prevented"])
        for scen in scenarios_out.values()
    )
    all_scenarios_passed = all(bool(scen["passed"]) for scen in scenarios_out.values())
    all_seals_verified = all(
        bool(scen["pbs_selection_seal_verified"]) for scen in scenarios_out.values()
    )
    all_competing_blocked = all(
        len(scen["competing_route_checks"]) > 0
        and all(
            chk.get("blocked") is True
            and chk.get("admitted") is False
            and chk.get("reason") == "submission_in_flight_locked"
            for chk in scen["competing_route_checks"]
        )
        for scen in scenarios_out.values()
    )
    rust_dual_engine_consensus_passed = True
    if active_rust_bridge is not None:
        rust_dual_engine_consensus_passed = bool(
            rust_scenarios_verified == len(scenarios_out)
            and rust_all_sha256_matched
            and all(
                isinstance(scen["pbs_selection"].get("rust_consensus"), Mapping)
                and scen["pbs_selection"]["rust_consensus"].get("verified") is True
                and scen["pbs_selection_seal_verified"] is True
                for scen in scenarios_out.values()
            )
        )

    minipool_gas_benchmark: dict[str, Any] | None = None
    if benchmark_mp_gas:

        def _revert_for_benchmark(step_label: str) -> None:
            nonlocal active_snapshot
            reverted = _rpc_request(w3, "evm_revert", [active_snapshot])
            if reverted is not True:
                raise RuntimeError(
                    f"evm_revert({active_snapshot}) failed for benchmark {step_label}"
                )
            active_snapshot = _rpc_request(w3, "evm_snapshot", [])
            latest_blk = int(w3.eth.get_block("latest")["number"])
            if latest_blk != state_block_number:
                raise RuntimeError(
                    f"benchmark snapshot block mismatch for {step_label}: "
                    f"expected {state_block_number}, got {latest_blk}"
                )
            latest_nonce = int(w3.eth.get_transaction_count(operator.address))
            if latest_nonce != operator_nonce:
                raise RuntimeError(
                    f"benchmark snapshot nonce mismatch for {step_label}: "
                    f"expected {operator_nonce}, got {latest_nonce}"
                )

        def _run_inventory_bench_step(
            step_label: str,
            step_mps: tuple[str, ...],
            bench_base_fee: int,
        ) -> tuple[dict[str, Any], bool]:
            if inv_exec_contract is None or inv_executor_cs is None:
                raise RuntimeError(
                    "inventory executor not deployed despite execute_inventory_onchain=True"
                )
            _revert_for_benchmark(f"inventory:{step_label}")
            step_cs_mps = [Web3.to_checksum_address(mp) for mp in step_mps]
            inv_bench_style: InventoryCallStyle = validated["inventory_call_style"]
            min_net_inv = max(1, eth_redeemed_wei - resolved_bribe)
            if inv_bench_style == "raw_fallback":
                if len(step_mps) > 2:
                    raise ValueError(
                        "inventory raw_fallback benchmark supports 0/1/2 minipools; "
                        f"got {len(step_mps)}"
                    )
                if not _contract_abi_has_fallback(inv_exec_contract):
                    raise RuntimeError(
                        "compiled OasisInventoryBurnExecutor artifact missing fallback() "
                        "entrypoint required for inventory_call_style='raw_fallback'"
                    )
                path_name = f"fallback_raw_{len(step_mps)}d"
                expected_len = (
                    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
                    INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
                    INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
                )[len(step_mps)]
                calldata = encode_inventory_burn_raw_fallback_calldata(
                    deadline=deadline,
                    reth_burn_wei=probe_size,
                    min_eth_out_wei=eth_redeemed_wei,
                    bribe_wei=resolved_bribe,
                    min_net_eth_after_bribe_wei=min_net_inv,
                    minipools=step_mps,
                )
                raw_cd = bytes.fromhex(calldata.removeprefix("0x"))
                decoded_raw = decode_inventory_burn_raw_fallback_calldata(calldata)
                if len(raw_cd) != expected_len or int(decoded_raw["mode"]) != len(step_mps):
                    raise RuntimeError(
                        f"unexpected {path_name} raw_fallback calldata: len={len(raw_cd)} "
                        f"(expected {expected_len})"
                    )
            elif inv_bench_style == "packed":
                if len(step_mps) == 0:
                    path_name = "executeInventoryBurnPacked"
                    expected_len = _INVENTORY_PACKED_0D_CALLDATA_BYTES
                    expected_sel = _INVENTORY_PACKED_SELECTOR
                elif len(step_mps) == 1:
                    path_name = "executeInventoryBurnPacked1"
                    expected_len = _INVENTORY_PACKED_1D_CALLDATA_BYTES
                    expected_sel = _INVENTORY_PACKED1_SELECTOR
                elif len(step_mps) == 2:
                    path_name = "executeInventoryBurnPacked2"
                    expected_len = _INVENTORY_PACKED2_CALLDATA_BYTES
                    expected_sel = _INVENTORY_PACKED2_SELECTOR
                else:
                    raise ValueError(
                        f"inventory packed benchmark supports 0/1/2 minipools; got {len(step_mps)}"
                    )
                if not _contract_abi_has_function(inv_exec_contract, path_name):
                    raise RuntimeError(
                        f"compiled OasisInventoryBurnExecutor artifact missing {path_name}"
                    )
                word0, word1 = pack_inventory_burn_words(
                    deadline=deadline,
                    reth_burn_wei=probe_size,
                    min_eth_out_wei=eth_redeemed_wei,
                    bribe_wei=resolved_bribe,
                    min_net_eth_after_bribe_wei=min_net_inv,
                )
                calldata = encode_inventory_burn_packed_calldata(
                    deadline=deadline,
                    reth_burn_wei=probe_size,
                    min_eth_out_wei=eth_redeemed_wei,
                    bribe_wei=resolved_bribe,
                    min_net_eth_after_bribe_wei=min_net_inv,
                    minipools=step_mps,
                )
                raw_cd = bytes.fromhex(calldata.removeprefix("0x"))
                if len(raw_cd) != expected_len or raw_cd[:4] != expected_sel:
                    raise RuntimeError(
                        f"unexpected {path_name} packed calldata: len={len(raw_cd)} "
                        f"(expected {expected_len})"
                    )
                fn_builder = getattr(inv_exec_contract.functions, path_name)
                if len(step_cs_mps) == 2:
                    contract_fn = fn_builder(word0, word1, step_cs_mps[0], step_cs_mps[1])
                elif len(step_cs_mps) == 1:
                    contract_fn = fn_builder(word0, word1, step_cs_mps[0])
                else:
                    contract_fn = fn_builder(word0, word1)
                if _encode_calldata(contract_fn).lower() != calldata.lower():
                    raise RuntimeError(
                        "encode_inventory_burn_packed_calldata diverged from "
                        f"Solidity ABI ({path_name})"
                    )
            else:
                raise ValueError(
                    f"unsupported inventory_call_style for benchmark: {inv_bench_style!r}"
                )

            bench_max_fee = max(
                bench_base_fee,
                (bench_base_fee * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
            )
            access_list = (
                _build_inventory_access_list(
                    w3,
                    sender_cs=operator_cs,
                    target_cs=inv_executor_cs,
                    calldata=calldata,
                    coinbase_cs=coinbase_cs,
                )
                if use_access_list
                else []
            )
            raw_bytes, raw_hex = _sign_eip1559_tx(
                operator,
                chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                nonce=operator_nonce,
                to_address=inv_executor_cs,
                data=calldata,
                gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                max_fee_per_gas_wei=bench_max_fee,
                max_priority_fee_per_gas_wei=0,
                access_list=access_list or None,
            )
            all_raw_txs.append(raw_hex)
            inv_env = PbsBundleEnvelope(
                chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                target_block=target_block,
                state_block_number=state_block_number,
                min_timestamp=state_timestamp,
                max_timestamp=state_timestamp + policy.max_slot_window_s,
                raw_txs=(raw_hex,),
                reverting_tx_hashes=(),
                expected_bribe_wei=resolved_bribe,
                expected_gross_wei=eth_redeemed_wei,
                max_fee_per_gas_wei=bench_max_fee,
                max_priority_fee_per_gas_wei=0,
                gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                builder_targets=builder_targets,
                shadow_only=True,
                execution_eligible=False,
                release_permitted=False,
                executor_mode="inventory",
            )
            reth_coll_before = int(reth_contract.functions.getTotalCollateral().call())
            exec_dict, sim_dict, exec_ok = execute_and_verify_inventory_burn_on_w3(
                w3,
                reth_contract=reth_contract,
                reth_cs=reth_cs,
                inventory_executor_cs=inv_executor_cs,
                operator_cs=operator_cs,
                coinbase_cs=coinbase_cs,
                raw_tx_bytes=raw_bytes,
                built_envelope=inv_env,
                policy=policy,
                probe_size_reth_wei=probe_size,
                min_eth_out_wei=eth_redeemed_wei,
                bribe_wei=resolved_bribe,
                min_dust_sentinel_wei=inv_min_dust_sentinel_wei,
                scen_base_fee_wei=bench_base_fee,
                access_list_used=access_list,
                path_name=path_name,
                calldata_bytes=len(raw_cd),
            )
            if int(exec_dict["status"]) != 1:
                _revert_for_benchmark(f"inventory:{step_label}:revert_probe")
                reason = _probe_revert_reason_via_eth_call(
                    w3,
                    from_cs=operator_cs,
                    to_cs=inv_executor_cs,
                    calldata=calldata,
                )
                raise RuntimeError(
                    f"minipool_gas_benchmark inventory {step_label} ({path_name}, "
                    f"minipools={list(step_mps)}) reverted on fork: {reason}"
                )
            reth_coll_after = int(reth_contract.functions.getTotalCollateral().call())
            eth_received_i = int(exec_dict["eth_received_wei"])
            reth_coll_delta = (reth_coll_after - reth_coll_before) + eth_received_i
            coll_ok = (reth_coll_delta == 0) if len(step_mps) == 0 else (reth_coll_delta >= 0)
            step_ok = bool(
                exec_ok
                and int(exec_dict["status"]) == 1
                and exec_dict["zero_wei_residuals"] is True
                and exec_dict["dust_sentinel_preserved"] is True
                and sim_dict["admitted"] is True
                and coll_ok
            )
            return (
                {
                    "path": path_name,
                    "calldata_bytes": len(raw_cd),
                    "minipools": list(step_mps),
                    "tx_hash": exec_dict["tx_hash"],
                    "status": int(exec_dict["status"]),
                    "gas_used": int(exec_dict["gas_used"]),
                    "reth_collateral_before_wei": reth_coll_before,
                    "reth_collateral_after_wei": reth_coll_after,
                    "reth_collateral_delta_wei": reth_coll_delta,
                    "zero_wei_residuals": bool(exec_dict["zero_wei_residuals"]),
                    "dust_sentinel_preserved": bool(exec_dict["dust_sentinel_preserved"]),
                    "access_list_entries": int(exec_dict["access_list_entries"]),
                    "simulation_admitted": bool(sim_dict["admitted"]),
                },
                step_ok,
            )

        def _run_atomic_bench_step(
            mode_name: Literal["atomic_ekubo", "atomic_wsteth_two_hop"],
            step_label: str,
            step_mps: tuple[str, ...],
            bench_base_fee: int,
        ) -> tuple[dict[str, Any], bool]:
            _revert_for_benchmark(f"{mode_name}:{step_label}")
            step_cs_mps = [Web3.to_checksum_address(mp) for mp in step_mps]
            if len(step_mps) > 1:
                raise ValueError(
                    f"atomic packed benchmark supports 0 or 1 minipool; got {len(step_mps)}"
                )
            bench_max_fee = max(
                bench_base_fee,
                (bench_base_fee * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
            )
            intent_parity: bool | None = None
            if mode_name == "atomic_ekubo":
                if len(step_mps) == 1:
                    path_name = "executeAtomicBurnEkuboPacked1"
                    expected_len = _ATOMIC_EKUBO_PACKED1_CALLDATA_BYTES
                    expected_sel = _ATOMIC_EKUBO_PACKED1_SELECTOR
                else:
                    path_name = "executeAtomicBurnEkuboPacked"
                    expected_len = _ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
                    expected_sel = _ATOMIC_EKUBO_PACKED_SELECTOR
                if not _contract_abi_has_function(exec_contract, path_name):
                    raise RuntimeError(
                        f"compiled OasisAtomicRethBurnExecutor artifact missing {path_name}"
                    )
                word0, word1 = pack_atomic_ekubo_words(
                    abs_swap_amount_wei=probe_size,
                    sqrt_ratio_limit=sqrt_ratio_limit,
                    bribe_wei=resolved_bribe,
                    min_reth_out_wei=probe_size,
                    deadline=deadline,
                    min_net_eth_after_bribe_wei=1,
                    skip_ahead=0,
                )
                calldata = encode_atomic_ekubo_packed_calldata(
                    pool_config=direct_pool_config_bytes,
                    abs_swap_amount_wei=probe_size,
                    sqrt_ratio_limit=sqrt_ratio_limit,
                    bribe_wei=resolved_bribe,
                    min_reth_out_wei=probe_size,
                    deadline=deadline,
                    min_net_eth_after_bribe_wei=1,
                    skip_ahead=0,
                    minipools=step_mps,
                )
                raw_cd = bytes.fromhex(calldata.removeprefix("0x"))
                if len(raw_cd) != expected_len or raw_cd[:4] != expected_sel:
                    raise RuntimeError(
                        f"unexpected {path_name} packed calldata: len={len(raw_cd)} "
                        f"(expected {expected_len})"
                    )
                fn_builder = getattr(exec_contract.functions, path_name)
                contract_fn = (
                    fn_builder(direct_pool_config_bytes, step_cs_mps[0], word0, word1)
                    if len(step_cs_mps) == 1
                    else fn_builder(direct_pool_config_bytes, word0, word1)
                )
                if _encode_calldata(contract_fn).lower() != calldata.lower():
                    raise RuntimeError(
                        f"encode_atomic_ekubo_packed_calldata diverged from Solidity ABI "
                        f"({path_name})"
                    )
                access_list = (
                    _build_inventory_access_list(
                        w3,
                        sender_cs=operator_cs,
                        target_cs=executor_cs,
                        calldata=calldata,
                        coinbase_cs=coinbase_cs,
                    )
                    if use_access_list
                    else []
                )
                raw_bytes, raw_hex = _sign_eip1559_tx(
                    operator,
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    nonce=operator_nonce,
                    to_address=executor_cs,
                    data=calldata,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    max_fee_per_gas_wei=bench_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    access_list=access_list or None,
                )
                all_raw_txs.append(raw_hex)
                atomic_env = PbsBundleEnvelope(
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    target_block=target_block,
                    state_block_number=state_block_number,
                    min_timestamp=state_timestamp,
                    max_timestamp=state_timestamp + policy.max_slot_window_s,
                    raw_txs=(raw_hex,),
                    reverting_tx_hashes=(),
                    expected_bribe_wei=resolved_bribe,
                    expected_gross_wei=direct_quote["gross_spread_wei"],
                    max_fee_per_gas_wei=bench_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    builder_targets=builder_targets,
                    shadow_only=True,
                    execution_eligible=False,
                    release_permitted=False,
                    executor_mode="atomic_ekubo",
                )
            else:
                if len(step_mps) == 1:
                    path_name = "executeAtomicBurnWstethTwoHopPacked1"
                    expected_len = _ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES
                    expected_sel = _ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
                else:
                    path_name = "executeAtomicBurnWstethTwoHopPacked"
                    expected_len = _ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
                    expected_sel = _ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR
                if not _contract_abi_has_function(exec_contract, path_name):
                    raise RuntimeError(
                        f"compiled OasisAtomicRethBurnExecutor artifact missing {path_name}"
                    )
                th_w0, th_w1, th_w2, th_w3 = pack_atomic_wsteth_two_hop_words(
                    intermediate_token=wsteth_cs,
                    univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                    univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                    ekubo_skip_ahead=0,
                    reth_out_wei=probe_size,
                    ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                    bribe_wei=resolved_bribe,
                    max_eth_owed_wei=twohop_quote["eth_in_wei"],
                    min_reth_out_wei=probe_size,
                    deadline=deadline,
                    univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                    min_net_eth_after_bribe_wei=1,
                    reth_address=reth_cs,
                )
                calldata = encode_atomic_wsteth_two_hop_packed_calldata(
                    ekubo_pool_config=twohop_pool_config_bytes,
                    intermediate_token=wsteth_cs,
                    univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                    univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                    ekubo_skip_ahead=0,
                    reth_out_wei=probe_size,
                    ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                    bribe_wei=resolved_bribe,
                    max_eth_owed_wei=twohop_quote["eth_in_wei"],
                    min_reth_out_wei=probe_size,
                    deadline=deadline,
                    univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                    min_net_eth_after_bribe_wei=1,
                    minipools=step_mps,
                    reth_address=reth_cs,
                )
                raw_cd = bytes.fromhex(calldata.removeprefix("0x"))
                if len(raw_cd) != expected_len or raw_cd[:4] != expected_sel:
                    raise RuntimeError(
                        f"unexpected {path_name} packed calldata: len={len(raw_cd)} "
                        f"(expected {expected_len})"
                    )
                fn_builder = getattr(exec_contract.functions, path_name)
                contract_fn = (
                    fn_builder(
                        twohop_pool_config_bytes,
                        step_cs_mps[0],
                        th_w0,
                        th_w1,
                        th_w2,
                        th_w3,
                    )
                    if len(step_cs_mps) == 1
                    else fn_builder(twohop_pool_config_bytes, th_w0, th_w1, th_w2, th_w3)
                )
                if _encode_calldata(contract_fn).lower() != calldata.lower():
                    raise RuntimeError(
                        "encode_atomic_wsteth_two_hop_packed_calldata diverged from "
                        f"Solidity ABI ({path_name})"
                    )
                intent_parity = True
                access_list = (
                    _build_inventory_access_list(
                        w3,
                        sender_cs=operator_cs,
                        target_cs=executor_cs,
                        calldata=calldata,
                        coinbase_cs=coinbase_cs,
                    )
                    if use_access_list
                    else []
                )
                raw_bytes, raw_hex = _sign_eip1559_tx(
                    operator,
                    chain_id=ETHEREUM_MAINNET_CHAIN_ID,
                    nonce=operator_nonce,
                    to_address=executor_cs,
                    data=calldata,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    max_fee_per_gas_wei=bench_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    access_list=access_list or None,
                )
                all_raw_txs.append(raw_hex)
                twohop_intent = WstethTwoHopBurnIntent(
                    deadline=deadline,
                    ekubo_pool_config="0x" + twohop_pool_config_bytes.hex(),
                    ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                    ekubo_skip_ahead=0,
                    univ4_currency0=wsteth_cs,
                    univ4_currency1=reth_cs,
                    univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                    univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                    reth_out_wei=probe_size,
                    univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                    max_eth_owed_wei=twohop_quote["eth_in_wei"],
                    min_reth_out_wei=probe_size,
                    bribe_wei=resolved_bribe,
                    min_net_eth_wei=1,
                    minipools=step_mps,
                    wsteth_address=wsteth_cs,
                    reth_address=reth_cs,
                    max_bribe_wei=max(policy.max_bribe_wei, resolved_bribe),
                )
                atomic_env = build_wsteth_two_hop_bundle_envelope(
                    twohop_intent,
                    raw_txs=(raw_hex,),
                    target_block=target_block,
                    state_block_number=state_block_number,
                    min_timestamp=state_timestamp,
                    max_timestamp=state_timestamp + policy.max_slot_window_s,
                    expected_gross_wei=twohop_quote["gross_spread_wei"],
                    max_fee_per_gas_wei=bench_max_fee,
                    max_priority_fee_per_gas_wei=0,
                    gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
                    builder_targets=builder_targets,
                    policy=policy,
                )

            reth_coll_before = int(reth_contract.functions.getTotalCollateral().call())
            exec_dict, sim_dict, exec_ok = _execute_and_verify_atomic_burn_on_w3(
                w3,
                reth_contract=reth_contract,
                wsteth_contract=wsteth_contract,
                reth_cs=reth_cs,
                ekubo_cs=ekubo_cs,
                univ4_cs=univ4_cs,
                wsteth_cs=wsteth_cs,
                executor_cs=executor_cs,
                operator_cs=operator_cs,
                coinbase_cs=coinbase_cs,
                active_mode=mode_name,
                expected_direct_ekubo_pool_id=expected_direct_ekubo_pool_id,
                expected_twohop_ekubo_pool_id=expected_twohop_ekubo_pool_id,
                expected_twohop_univ4_pool_id=expected_twohop_univ4_pool_id,
                raw_tx_bytes=raw_bytes,
                built_env=atomic_env,
                policy=policy,
                resolved_bribe=resolved_bribe,
                scen_base_fee=bench_base_fee,
                access_list_used=access_list,
                path_name=path_name,
                calldata_bytes=len(raw_cd),
                intent_calldata_parity=intent_parity,
            )
            if int(exec_dict["status"]) != 1:
                _revert_for_benchmark(f"{mode_name}:{step_label}:revert_probe")
                reason = _probe_revert_reason_via_eth_call(
                    w3,
                    from_cs=operator_cs,
                    to_cs=executor_cs,
                    calldata=calldata,
                )
                raise RuntimeError(
                    f"minipool_gas_benchmark {mode_name} {step_label} ({path_name}, "
                    f"minipools={list(step_mps)}) reverted on fork: {reason}"
                )
            reth_coll_after = int(reth_contract.functions.getTotalCollateral().call())
            eth_redeemed_i = int(exec_dict["eth_redeemed_wei"])
            reth_coll_delta = (reth_coll_after - reth_coll_before) + eth_redeemed_i
            coll_ok = (reth_coll_delta == 0) if len(step_mps) == 0 else (reth_coll_delta >= 0)
            twohop_ok = (
                bool(exec_dict.get("wsteth_conservation_verified"))
                if mode_name == "atomic_wsteth_two_hop"
                else True
            )
            step_ok = bool(
                exec_ok
                and int(exec_dict["status"]) == 1
                and exec_dict["zero_wei_residuals"] is True
                and sim_dict["admitted"] is True
                and coll_ok
                and twohop_ok
            )
            step_record: dict[str, Any] = {
                "path": path_name,
                "calldata_bytes": len(raw_cd),
                "minipools": list(step_mps),
                "tx_hash": exec_dict["tx_hash"],
                "status": int(exec_dict["status"]),
                "gas_used": int(exec_dict["gas_used"]),
                "reth_collateral_before_wei": reth_coll_before,
                "reth_collateral_after_wei": reth_coll_after,
                "reth_collateral_delta_wei": reth_coll_delta,
                "zero_wei_residuals": bool(exec_dict["zero_wei_residuals"]),
                "access_list_entries": int(exec_dict["access_list_entries"]),
                "simulation_admitted": bool(sim_dict["admitted"]),
            }
            if mode_name == "atomic_wsteth_two_hop":
                step_record["wsteth_conservation_verified"] = bool(
                    exec_dict.get("wsteth_conservation_verified")
                )
                step_record["intent_calldata_parity"] = exec_dict.get("intent_calldata_parity")
            return step_record, step_ok

        bench_low_fee = int(regime_fees["regime_low_base_fee"]["scenario_base_fee_wei"])
        inv_bench_result: dict[str, Any] | None = None
        if validated["execute_inventory_onchain"] and validated["inventory_call_style"] in (
            "packed",
            "raw_fallback",
        ):
            inv_bench_fee = bench_low_fee
            if inventory_candidate is not None:
                max_p_inv = _max_profitable_base_fee_wei(inventory_candidate, eth_redeemed_wei)
                if max_p_inv >= 1:
                    inv_bench_fee = min(inv_bench_fee, max(1, max_p_inv // 2))
            inv_0d, inv_0d_ok = _run_inventory_bench_step("0d", (), inv_bench_fee)
            inv_1d, inv_1d_ok = _run_inventory_bench_step(
                "1d",
                (resolved_minipools[0],),
                inv_bench_fee,
            )
            inv_2d: dict[str, Any] | None = None
            inv_2d_ok = True
            if len(resolved_minipools) == 2:
                inv_2d, inv_2d_ok = _run_inventory_bench_step(
                    "2d",
                    (resolved_minipools[0], resolved_minipools[1]),
                    inv_bench_fee,
                )
            inv_0d_gas = int(inv_0d["gas_used"])
            inv_1d_gas = int(inv_1d["gas_used"])
            inv_2d_gas = None if inv_2d is None else int(inv_2d["gas_used"])
            inv_1d_inc = inv_1d_gas - inv_0d_gas
            inv_2d_inc = None if inv_2d_gas is None else (inv_2d_gas - inv_0d_gas)
            inv_2d_avg = None if inv_2d_inc is None else (inv_2d_inc // 2)
            inv_2d_marginal = None if inv_2d_gas is None else (inv_2d_gas - inv_1d_gas)
            inv_bench_result = {
                "benchmarked": True,
                "passed": bool(inv_0d_ok and inv_1d_ok and inv_2d_ok),
                "base_fee_wei": inv_bench_fee,
                "zero_d_gas": inv_0d_gas,
                "one_d_gas": inv_1d_gas,
                "two_d_gas": inv_2d_gas,
                "empirical_1d_increment_gas": inv_1d_inc,
                "empirical_2d_increment_gas": inv_2d_inc,
                "per_minipool_avg_2d_gas": inv_2d_avg,
                "marginal_2nd_minipool_gas": inv_2d_marginal,
                "zero_d": inv_0d,
                "one_d": inv_1d,
                "two_d": inv_2d,
            }

        atomic_ekubo_bench_result: dict[str, Any] | None = None
        atomic_twohop_bench_result: dict[str, Any] | None = None
        if validated["atomic_call_style"] == "packed":
            atomic_bench_specs: tuple[
                tuple[
                    Literal["atomic_ekubo", "atomic_wsteth_two_hop"],
                    dict[str, Any],
                    RethBurnRouteCandidate,
                ],
                ...,
            ] = (
                ("atomic_ekubo", direct_quote, direct_candidate),
                ("atomic_wsteth_two_hop", twohop_quote, twohop_candidate),
            )
            for atomic_mode, atomic_quote, atomic_cand in atomic_bench_specs:
                max_p_atomic = _max_profitable_base_fee_wei(atomic_cand, eth_redeemed_wei)
                bribe_share_ok = (
                    int(atomic_quote["gross_spread_wei"]) > 0
                    and resolved_bribe * BPS_DENOM
                    <= int(atomic_quote["gross_spread_wei"]) * policy.max_bribe_share_of_gross_bps
                )
                path_eligible = (atomic_mode in executed_modes) or (
                    atomic_quote.get("executable_positive_spread") is True
                    and max_p_atomic >= 1
                    and bribe_share_ok
                )
                if not path_eligible:
                    skipped_entry: dict[str, Any] = {
                        "benchmarked": False,
                        "passed": False,
                        "skipped_reason": "live_quote_not_profitable",
                        "live_quote_executable_positive_spread": bool(
                            atomic_quote.get("executable_positive_spread")
                        ),
                    }
                    if atomic_mode == "atomic_ekubo":
                        atomic_ekubo_bench_result = skipped_entry
                    else:
                        atomic_twohop_bench_result = skipped_entry
                    continue

                atomic_bench_fee = bench_low_fee
                if max_p_atomic >= 1:
                    atomic_bench_fee = min(atomic_bench_fee, max(1, max_p_atomic // 2))
                a_0d, a_0d_ok = _run_atomic_bench_step(atomic_mode, "0d", (), atomic_bench_fee)
                a_1d, a_1d_ok = _run_atomic_bench_step(
                    atomic_mode,
                    "1d",
                    (resolved_minipools[0],),
                    atomic_bench_fee,
                )
                a_0d_gas = int(a_0d["gas_used"])
                a_1d_gas = int(a_1d["gas_used"])
                atomic_entry: dict[str, Any] = {
                    "benchmarked": True,
                    "passed": bool(a_0d_ok and a_1d_ok),
                    "base_fee_wei": atomic_bench_fee,
                    "zero_d_gas": a_0d_gas,
                    "one_d_gas": a_1d_gas,
                    "empirical_1d_increment_gas": a_1d_gas - a_0d_gas,
                    "zero_d": a_0d,
                    "one_d": a_1d,
                }
                if atomic_mode == "atomic_ekubo":
                    atomic_ekubo_bench_result = atomic_entry
                else:
                    atomic_twohop_bench_result = atomic_entry

        benchmarked_sections = [
            sec
            for sec in (inv_bench_result, atomic_ekubo_bench_result, atomic_twohop_bench_result)
            if sec is not None and sec.get("benchmarked") is True
        ]
        bench_passed = bool(
            len(benchmarked_sections) >= 1
            and all(bool(sec.get("passed")) for sec in benchmarked_sections)
        )
        minipool_gas_benchmark = {
            "enabled": True,
            "passed": bench_passed,
            "snapshot_block_number": state_block_number,
            "snapshot_block_hash": state_block_hash,
            "minipools": list(resolved_minipools),
            "minipool_count": len(resolved_minipools),
            "fund_minipools_wei": resolved_fund_minipools_wei,
            "minipools_provenance": minipools_provenance,
            "use_access_list": use_access_list,
            **(
                {"inventory_allow_canonical_minipool_codehash": True}
                if validated["inventory_allow_canonical_minipool_codehash"]
                else {}
            ),
            **(
                {"atomic_allow_canonical_minipool_codehash": True}
                if validated["atomic_allow_canonical_minipool_codehash"]
                else {}
            ),
            "inventory": inv_bench_result,
            "atomic_ekubo": atomic_ekubo_bench_result,
            "atomic_wsteth_two_hop": atomic_twohop_bench_result,
            **_authority_flags(),
        }

    all_invariants_passed = bool(
        all_scenarios_passed
        and all_seals_verified
        and all_competing_blocked
        and total_collisions_admitted == 0
        and (rust_dual_engine_consensus_passed if active_rust_bridge is not None else True)
        and (
            minipool_gas_benchmark is not None and minipool_gas_benchmark["passed"] is True
            if benchmark_mp_gas
            else True
        )
    )

    real_state_only = synthetic_collateral == 0 and not minipools_funded
    report: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "real_state_only": real_state_only,
        "synthetic_backrun_collateral_wei": str(synthetic_collateral),
        "all_scenarios_passed": all_scenarios_passed,
        "all_invariants_passed": all_invariants_passed,
        "self_bid_collisions_admitted": total_collisions_admitted,
        "self_bid_collisions_prevented": total_collisions_prevented,
        "raw_signed_tx_redacted": True,
        **_authority_flags(),
        "fork_provenance": {
            "anvil_backend": anvil_backend,
            "hardfork": validated["hardfork"],
            "fork_url_redacted": redact_url_for_log(validated["fork_url"]),
            "chain_id": chain_id,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash,
            "fork_block_timestamp": fork_block_timestamp,
            "fork_base_fee_wei": str(fork_base_fee_wei),
            "state_block_number": state_block_number,
            "state_block_hash": state_block_hash,
            "target_block": target_block,
            "reth_address": normalize_address(reth_cs),
            "reth_code_sha256": sha256_hex(reth_code),
            "ekubo_core_address": normalize_address(ekubo_cs),
            "ekubo_code_sha256": sha256_hex(ekubo_code),
            "univ4_pool_manager_address": normalize_address(univ4_cs),
            "univ4_code_sha256": sha256_hex(univ4_code),
            "wsteth_address": normalize_address(wsteth_cs),
            "wsteth_code_sha256": sha256_hex(wsteth_code),
            "atomic_executor_address": normalize_address(executor_cs),
            **(
                {
                    "inventory_executor_address": normalize_address(inv_executor_cs),
                    "inventory_reth_donor_address": normalize_address(inv_donor_cs),
                    "inventory_min_dust_sentinel_wei": inv_min_dust_sentinel_wei,
                }
                if (
                    validated["execute_inventory_onchain"]
                    and inv_executor_cs is not None
                    and inv_donor_cs is not None
                )
                else {}
            ),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": rate_source,
            "probe_size_reth_wei": str(probe_size),
            "eth_redeemed_wei": str(eth_redeemed_wei),
            "bribe_wei": str(resolved_bribe),
            "inventory_reth_wei": str(inv_reth_avail),
            "inventory_refill_cost_bps": refill_bps,
            "auto_bracket_crossover": validated["auto_bracket_crossover"],
            **(
                {"inventory_call_style": validated["inventory_call_style"]}
                if validated["inventory_call_style"] in ("packed", "raw_fallback")
                else {}
            ),
            **(
                {"inventory_allow_canonical_minipool_codehash": True}
                if validated["inventory_allow_canonical_minipool_codehash"]
                else {}
            ),
            **(
                {"atomic_allow_canonical_minipool_codehash": True}
                if validated["atomic_allow_canonical_minipool_codehash"]
                else {}
            ),
            **(
                {"atomic_call_style": "packed"}
                if validated["atomic_call_style"] == "packed"
                else {}
            ),
            **(
                {"synthetic_minipool_funding_wei": resolved_fund_minipools_wei}
                if minipools_funded
                else {}
            ),
            **({"minipools_provenance": minipools_provenance} if minipools_provenance else {}),
        },
        **(
            {
                "deployed_contracts": {
                    "atomic_executor": normalize_address(executor_cs),
                    "inventory_executor": normalize_address(inv_executor_cs),
                }
            }
            if validated["execute_inventory_onchain"] and inv_executor_cs is not None
            else {}
        ),
        "live_quotes_and_crossovers": {
            "direct_single_quote": direct_quote,
            "wsteth_two_hop_quote": twohop_quote,
            "light_inventory_candidate": (
                None if inventory_candidate is None else inventory_candidate.to_dict()
            ),
            "crossovers": {
                "direct_single_vs_wsteth_two_hop": direct_vs_twohop_cross,
                "direct_single_vs_light_inventory": direct_vs_inv_cross,
                "wsteth_two_hop_vs_light_inventory": twohop_vs_inv_cross,
            },
        },
        "scenarios": scenarios_out,
        "summary": {
            "all_scenarios_passed": all_scenarios_passed,
            "all_invariants_passed": all_invariants_passed,
            "selected_executor_modes": selected_modes,
            "dynamic_regime_switching_verified": len(set(natural_selected_modes)) >= 2,
            "both_atomic_paths_executed_onchain": {
                "atomic_wsteth_two_hop",
                "atomic_ekubo",
            }.issubset(executed_modes),
            "inventory_regime_validated": (
                scenarios_out["regime_high_base_fee_inventory"]["pbs_selection"]["executor_mode"]
                == "inventory"
                and scenarios_out["regime_high_base_fee_inventory"]["passed"] is True
            ),
            "all_competing_routes_blocked": all_competing_blocked,
            "self_bid_collisions_admitted": total_collisions_admitted,
            "self_bid_collisions_prevented": total_collisions_prevented,
            "raw_signed_tx_redacted": True,
            **(
                {
                    "all_three_paths_executed_onchain": {
                        "atomic_wsteth_two_hop",
                        "atomic_ekubo",
                        "inventory",
                    }.issubset(executed_modes),
                    **(
                        {"executed_inventory_gas_used": executed_inventory_gas_used}
                        if executed_inventory_gas_used is not None
                        else {}
                    ),
                }
                if validated["execute_inventory_onchain"]
                else {}
            ),
            **(
                {
                    "both_atomic_paths_selected_naturally": both_atomic_paths_selected_naturally,
                    "executed_atomic_gas_used": executed_atomic_gas_used,
                    "secondary_atomic_verification": secondary_atomic_verification,
                }
                if validated["verify_both_atomic_paths"]
                else {}
            ),
            **(
                {
                    "lifecycle_calibration": {
                        "enabled": True,
                        "model_sha256": global_lifecycle_meta["model_sha256"],
                        "fast_lag_blocks": fast_lag,
                        "slow_lag_blocks": slow_lag,
                        "revert_share_of_miss_bps": revert_share,
                        "scenarios_calibrated": len(scenarios_out),
                        "raw_vs_calibrated_winner_flips": raw_vs_calibrated_winner_flips,
                        "calibrated_route_ids": list(global_lifecycle_meta["calibrated_route_ids"]),
                        "uncalibrated_route_ids": list(
                            global_lifecycle_meta["uncalibrated_route_ids"]
                        ),
                        **_authority_flags(),
                    }
                }
                if active_lifecycle_model is not None and global_lifecycle_meta is not None
                else {}
            ),
            **(
                {
                    "rust_dual_engine_consensus_passed": rust_dual_engine_consensus_passed,
                    "rust_dual_engine_consensus": {
                        "enabled": True,
                        "scenarios_verified": rust_scenarios_verified,
                        "all_sha256_matched": rust_all_sha256_matched,
                        "median_rust_arbiter_us": _median_int(rust_arbiter_us_samples),
                    },
                }
                if active_rust_bridge is not None
                else {}
            ),
            **_authority_flags(),
        },
        **(
            {"minipool_gas_benchmark": minipool_gas_benchmark}
            if minipool_gas_benchmark is not None
            else {}
        ),
    }

    _assert_no_floats(report)
    canonical_body = canonical_json(report)
    _assert_no_raw_tx_leak(canonical_body, tuple(all_raw_txs))
    report["report_sha256"] = sha256_hex(canonical_body)
    return report


def run_reth_dynamic_pbs_drill(
    *,
    out_path: Path,
    anvil_backend: str = "local",
    hardfork: str = _DEFAULT_HARDFORK,
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int = _DEFAULT_FORK_BLOCK,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    fund_reth_collateral_wei: int = _DEFAULT_FUND_RETH_COLLATERAL_WEI,
    probe_size_reth_wei: int = _DEFAULT_PROBE_SIZE_RETH_WEI,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    inventory_reth_wei: int = _DEFAULT_INVENTORY_RETH_WEI,
    inventory_refill_cost_bps: int = _DEFAULT_INVENTORY_REFILL_COST_BPS,
    low_base_fee_wei: int = _DEFAULT_LOW_BASE_FEE_WEI,
    normal_base_fee_wei: int = _DEFAULT_NORMAL_BASE_FEE_WEI,
    high_base_fee_wei: int = _DEFAULT_HIGH_BASE_FEE_WEI,
    auto_bracket_crossover: bool = True,
    minipools: tuple[str, ...] = (),
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
    rust_arbiter_verify: bool = False,
    lifecycle_model_json: Path | None = None,
    fast_inclusion_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_inclusion_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    verify_both_atomic_paths: bool = False,
    execute_inventory_onchain: bool = False,
    inventory_call_style: InventoryCallStyle = "exact",
    atomic_call_style: Literal["struct", "packed"] = "struct",
    inventory_sentinel_wei: int = 1,
    inventory_allow_canonical_minipool_codehash: bool = False,
    atomic_allow_canonical_minipool_codehash: bool = False,
    fund_minipools_wei: int = 0,
    benchmark_minipool_gas_increment: bool = False,
) -> dict[str, Any]:
    """Validate parameters, spin up loopback Osaka Anvil fork, run regimes, write JSON."""
    validated = validate_dynamic_drill_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=fork_block,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        probe_size_reth_wei=probe_size_reth_wei,
        bribe_wei=bribe_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        low_base_fee_wei=low_base_fee_wei,
        normal_base_fee_wei=normal_base_fee_wei,
        high_base_fee_wei=high_base_fee_wei,
        auto_bracket_crossover=auto_bracket_crossover,
        minipools=minipools,
        startup_timeout_s=startup_timeout_s,
        rust_arbiter_verify=rust_arbiter_verify,
        lifecycle_model_json=lifecycle_model_json,
        fast_inclusion_lag_blocks=fast_inclusion_lag_blocks,
        slow_inclusion_lag_blocks=slow_inclusion_lag_blocks,
        revert_share_of_miss_bps=revert_share_of_miss_bps,
        verify_both_atomic_paths=verify_both_atomic_paths,
        execute_inventory_onchain=execute_inventory_onchain,
        inventory_call_style=inventory_call_style,
        atomic_call_style=atomic_call_style,
        inventory_sentinel_wei=inventory_sentinel_wei,
        inventory_allow_canonical_minipool_codehash=inventory_allow_canonical_minipool_codehash,
        atomic_allow_canonical_minipool_codehash=atomic_allow_canonical_minipool_codehash,
        fund_minipools_wei=fund_minipools_wei,
        benchmark_minipool_gas_increment=benchmark_minipool_gas_increment,
    )
    active_rust_bridge: RustArbiterBridge | None = (
        init_rust_arbiter_bridge() if validated["rust_arbiter_verify"] else None
    )
    backend = resolve_anvil_backend(validated["anvil_backend"])
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    cmd, container_name = build_anvil_command(
        backend=backend,
        port=port,
        fork_url=validated["fork_url"],
        fork_block=validated["fork_block"],
        hardfork=validated["hardfork"],
        docker_image=docker_image,
    )
    proc = commands.Child(cmd)
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 15}))
        wait_deadline = time.monotonic() + validated["startup_timeout_s"]
        while time.monotonic() < wait_deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"anvil exited early ({proc.returncode})")
            if w3.is_connected():
                break
            time.sleep(0.1)
        if not w3.is_connected():
            raise RuntimeError(
                f"timed out waiting {validated['startup_timeout_s']}s for Anvil fork RPC"
            )

        report = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=validated["fork_url"],
            hardfork=validated["hardfork"],
            artifacts_dir=artifacts_dir,
            fund_reth_collateral_wei=validated["fund_reth_collateral_wei"],
            probe_size_reth_wei=validated["probe_size_reth_wei"],
            bribe_wei=validated["bribe_wei"],
            inventory_reth_wei=validated["inventory_reth_wei"],
            inventory_refill_cost_bps=validated["inventory_refill_cost_bps"],
            low_base_fee_wei=validated["low_base_fee_wei"],
            normal_base_fee_wei=validated["normal_base_fee_wei"],
            high_base_fee_wei=validated["high_base_fee_wei"],
            auto_bracket_crossover=validated["auto_bracket_crossover"],
            minipools=validated["minipools"],
            use_access_list=use_access_list,
            rust_arbiter_verify=validated["rust_arbiter_verify"],
            rust_bridge=active_rust_bridge,
            lifecycle_model=validated["lifecycle_model"],
            fast_inclusion_lag_blocks=validated["fast_inclusion_lag_blocks"],
            slow_inclusion_lag_blocks=validated["slow_inclusion_lag_blocks"],
            revert_share_of_miss_bps=validated["revert_share_of_miss_bps"],
            verify_both_atomic_paths=validated["verify_both_atomic_paths"],
            execute_inventory_onchain=validated["execute_inventory_onchain"],
            inventory_call_style=validated["inventory_call_style"],
            atomic_call_style=validated["atomic_call_style"],
            inventory_sentinel_wei=validated["inventory_sentinel_wei"],
            inventory_allow_canonical_minipool_codehash=validated[
                "inventory_allow_canonical_minipool_codehash"
            ],
            atomic_allow_canonical_minipool_codehash=validated[
                "atomic_allow_canonical_minipool_codehash"
            ],
            fund_minipools_wei=validated["fund_minipools_wei"],
            benchmark_minipool_gas_increment=validated["benchmark_minipool_gas_increment"],
        )
    finally:
        commands.stop_anvil(proc, container_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report))
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-regime Osaka Anvil mainnet-fork drill for Dynamic Route-Arbiter -> "
            "PBS shadow envelope routing (shadow-only, zero signing/execution authority)."
        )
    )
    parser.add_argument("--anvil-backend", choices=("local", "docker"), default="local")
    parser.add_argument("--hardfork", choices=_SUPPORTED_HARDFORKS, default=_DEFAULT_HARDFORK)
    parser.add_argument("--docker-image", default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", default=_DEFAULT_FORK_URL)
    parser.add_argument("--fork-block", type=int, default=_DEFAULT_FORK_BLOCK)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument(
        "--fund-reth-collateral-wei",
        type=int,
        default=_DEFAULT_FUND_RETH_COLLATERAL_WEI,
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=int,
        default=_DEFAULT_PROBE_SIZE_RETH_WEI,
    )
    parser.add_argument("--bribe-wei", type=int, default=_DEFAULT_BRIBE_WEI)
    parser.add_argument(
        "--inventory-reth-wei",
        type=int,
        default=_DEFAULT_INVENTORY_RETH_WEI,
    )
    parser.add_argument(
        "--inventory-refill-cost-bps",
        type=int,
        default=_DEFAULT_INVENTORY_REFILL_COST_BPS,
    )
    parser.add_argument("--low-base-fee-wei", type=int, default=_DEFAULT_LOW_BASE_FEE_WEI)
    parser.add_argument("--normal-base-fee-wei", type=int, default=_DEFAULT_NORMAL_BASE_FEE_WEI)
    parser.add_argument("--high-base-fee-wei", type=int, default=_DEFAULT_HIGH_BASE_FEE_WEI)
    parser.add_argument(
        "--auto-bracket-crossover",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument("--minipools", default="")
    parser.add_argument("--startup-timeout-s", type=int, default=_DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true")
    parser.add_argument(
        "--rust-arbiter-verify",
        action="store_true",
        default=False,
        help=(
            "Run dual-engine compiled Rust reth_arbiter consensus verification on all regime "
            "decisions before PBS envelope construction and ledger lock."
        ),
    )
    parser.add_argument(
        "--lifecycle-model-json",
        type=Path,
        default=None,
        help=(
            "Opt-in sealed oasis.opportunity-lifecycle-model.v1 or "
            "oasis.opportunity-lifecycle-report.v1 JSON for calibrated EV arbitration "
            "(strictly non-symlink, bounded, zero floats, verified seal)."
        ),
    )
    parser.add_argument(
        "--fast-inclusion-lag-blocks",
        type=int,
        default=DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
        help="Inclusion lag in blocks for fast-tier lifecycle calibration (default: 1).",
    )
    parser.add_argument(
        "--slow-inclusion-lag-blocks",
        type=int,
        default=DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
        help="Inclusion lag in blocks for slow-tier lifecycle calibration (default: 2).",
    )
    parser.add_argument(
        "--revert-share-of-miss-bps",
        type=int,
        default=DEFAULT_REVERT_SHARE_OF_MISS_BPS,
        help=(
            "Share of missed lifecycle opportunities billed as revert gas in bps "
            "(0..10000, default: 2500)."
        ),
    )
    parser.add_argument(
        "--verify-both-atomic-paths",
        action="store_true",
        default=False,
        help=(
            "If only one atomic path executed naturally across the 3 regimes and the other "
            "atomic path's live quote has positive spread, run a 4th isolated shadow scenario "
            "to verify both atomic paths on Osaka Anvil without fabricating quotes."
        ),
    )
    parser.add_argument(
        "--execute-inventory-onchain",
        action="store_true",
        default=False,
        help=(
            "Opt-in: deploy OasisInventoryBurnExecutor, fund from a non-DEX Ethereum Mainnet "
            "rETH vault before snapshotting, and execute executeInventoryBurnExact (or "
            "executeInventoryBurnPacked / Packed1 / Packed2 with --inventory-call-style packed, "
            "or raw-bytes fallback() 33B/53B/73B with --inventory-call-style raw_fallback) "
            "on Osaka Anvil in regime_high_base_fee_inventory with 0-wei residual and warm dust "
            "sentinel verification."
        ),
    )
    parser.add_argument(
        "--inventory-call-style",
        choices=_SUPPORTED_INVENTORY_CALL_STYLES,
        default="exact",
        help=(
            "Inventory burn calldata encoding: 'exact' (Wave 38 default, "
            "executeInventoryBurnExact), 'packed' (executeInventoryBurnPacked 68B 0d / "
            "executeInventoryBurnPacked1 100B 1d / executeInventoryBurnPacked2 132B 2d), or "
            "'raw_fallback' (Wave 46 ultra-compact raw-bytes fallback() 33B 0d / 53B 1d / 73B 2d)."
        ),
    )
    parser.add_argument(
        "--inventory-allow-canonical-minipool-codehash",
        action="store_true",
        default=False,
        help=(
            "Opt-in: enable OasisInventoryBurnExecutor.setAllowCanonicalMinipoolCodehash(True) "
            "while keeping enforceMinipoolAllowlist=True and skipping "
            "setApprovedMinipool(mp, True) calls to exercise the zero-SLOAD canonical "
            "Rocket Pool EXTCODEHASH verification path."
        ),
    )
    parser.add_argument(
        "--atomic-allow-canonical-minipool-codehash",
        action="store_true",
        default=False,
        help=(
            "Opt-in: enable OasisAtomicRethBurnExecutor.setAllowCanonicalMinipoolCodehash(True) "
            "while keeping enforceMinipoolAllowlist=True and skipping "
            "setApprovedMinipool(mp, True) calls to exercise the zero-SLOAD canonical "
            "Rocket Pool EXTCODEHASH verification path (Minipools + Saturn-1 Megapools + "
            "Node Distributors)."
        ),
    )
    parser.add_argument(
        "--atomic-call-style",
        choices=_SUPPORTED_ATOMIC_CALL_STYLES,
        default="struct",
        help=(
            "Atomic burn calldata encoding: 'struct' (Wave 38/39 default, "
            "executeAtomicBurnEkubo 356B / executeAtomicBurnWstethTwoHop 580B) or 'packed' "
            "(executeAtomicBurnEkuboPacked 100B 0d / Packed1 132B 1d / "
            "executeAtomicBurnWstethTwoHopPacked 164B 0d / Packed1 196B 1d)."
        ),
    )
    parser.add_argument(
        "--inventory-sentinel-wei",
        type=int,
        default=1,
        help=(
            "Warm dust sentinel configured on OasisInventoryBurnExecutor before evm_snapshot "
            "(0..1000000000 wei, default: 1; set 0 to benchmark sentinel=0 gas head-to-head)."
        ),
    )
    parser.add_argument(
        "--fund-minipools-wei",
        type=int,
        default=0,
        help=(
            "Opt-in synthetic ETH top-up added to each --minipools contract on the local Osaka "
            "Anvil fork via anvil_setBalance before evm_snapshot (0..100000000000000000000 wei, "
            "default: 0). Verifies non-empty bytecode on every minipool fail-closed."
        ),
    )
    parser.add_argument(
        "--benchmark-minipool-gas-increment",
        action="store_true",
        default=False,
        help=(
            "Opt-in: after primary scenarios, revert to the clean primed snapshot and execute "
            "same-snapshot head-to-head 0d vs 1d (and 2d for packed inventory) comparisons using "
            "compiled Wave 43 packed entrypoints, recording exact gas increments and rETH "
            "collateral deltas in minipool_gas_benchmark."
        ),
    )
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    minipools = parse_minipools_arg(args.minipools)
    report = run_reth_dynamic_pbs_drill(
        out_path=args.out,
        anvil_backend=args.anvil_backend,
        hardfork=args.hardfork,
        docker_image=args.docker_image,
        fork_url=args.fork_url,
        fork_block=args.fork_block,
        artifacts_dir=args.artifacts_dir,
        fund_reth_collateral_wei=args.fund_reth_collateral_wei,
        probe_size_reth_wei=args.probe_size_reth_wei,
        bribe_wei=args.bribe_wei,
        inventory_reth_wei=args.inventory_reth_wei,
        inventory_refill_cost_bps=args.inventory_refill_cost_bps,
        low_base_fee_wei=args.low_base_fee_wei,
        normal_base_fee_wei=args.normal_base_fee_wei,
        high_base_fee_wei=args.high_base_fee_wei,
        auto_bracket_crossover=args.auto_bracket_crossover,
        minipools=minipools,
        startup_timeout_s=args.startup_timeout_s,
        use_access_list=not args.no_access_list,
        rust_arbiter_verify=args.rust_arbiter_verify,
        lifecycle_model_json=args.lifecycle_model_json,
        fast_inclusion_lag_blocks=args.fast_inclusion_lag_blocks,
        slow_inclusion_lag_blocks=args.slow_inclusion_lag_blocks,
        revert_share_of_miss_bps=args.revert_share_of_miss_bps,
        verify_both_atomic_paths=args.verify_both_atomic_paths,
        execute_inventory_onchain=args.execute_inventory_onchain,
        inventory_call_style=args.inventory_call_style,
        atomic_call_style=args.atomic_call_style,
        inventory_sentinel_wei=args.inventory_sentinel_wei,
        inventory_allow_canonical_minipool_codehash=args.inventory_allow_canonical_minipool_codehash,
        atomic_allow_canonical_minipool_codehash=args.atomic_allow_canonical_minipool_codehash,
        fund_minipools_wei=args.fund_minipools_wei,
        benchmark_minipool_gas_increment=args.benchmark_minipool_gas_increment,
    )
    print(
        f"Dynamic PBS drill complete: schema={report['schema']} "
        f"all_scenarios_passed={report['all_scenarios_passed']} "
        f"all_invariants_passed={report['all_invariants_passed']} "
        f"modes={report['summary']['selected_executor_modes']} "
        f"self_bid_collisions_admitted={report['self_bid_collisions_admitted']} "
        f"report_sha256={report['report_sha256']}"
    )
    return 0 if report["all_invariants_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
