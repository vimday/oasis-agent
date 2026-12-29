#!/usr/bin/env python3
"""Unified Multi-Executor Ethereum Mainnet-Fork PBS bundle simulation drill.

Rehearses end-to-end PBS bundle construction, fee-cap bid-explosion gating, zero-revert
reconciliation, bribe-cap policy gating, and exact ``block.coinbase`` balance-diff accounting
against REAL Ethereum Mainnet bytecode on a pinned loopback Anvil fork (`evm_snapshot` /
`evm_revert`) across all 7 executor modes:

- ``--executor inventory`` (default, Cancun): ``OasisInventoryBurnExecutor``
  (``executeInventoryBurnExact`` + filtered EIP-2930 access list + light-inventory sentinel).
- ``--executor atomic_ekubo`` (Osaka default for EIP-7939 ``CLZ``):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnEkubo``, `0 wei` ETH & `0 wei` rETH
  starting inventory, `real_state_only: true`, default block `26,676,074`).
- ``--executor atomic_univ4`` (Osaka default):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnUniV4``, `0 wei` ETH & `0 wei` rETH
  starting inventory, default block `26,688,871`, optional loopback-only
  ``--fund-reth-collateral-wei`` explicitly recorded as ``real_state_only: false`` and
  ``synthetic_backrun_collateral_wei`` when `> 0`).
- ``--executor atomic_split_ekubo_univ4`` (Osaka default):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnEkuboUniV4Split``, nested
  ``Ekubo.lock() -> UniV4.unlock() -> SINGLE rETH.burn() -> settle both``, `0 wei` ETH &
  `0 wei` rETH starting inventory, default block `26,688,871`, Ekubo `0.95 ETH` exact-in leg +
  UniV4 `4.1836 rETH` exact-out leg, default loopback-only `6 ETH` synthetic rETH collateral
  explicitly recorded as ``real_state_only: false``; verifies exactly ONE ``TokensBurned`` event
  and BOTH Ekubo and UniV4 ``Swap`` events).
- ``--executor atomic_split_univ4_univ3`` (Osaka default):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnUniV4UniV3Split``, 2-venue nested
  ``UniV4.unlock() -> UniV3.swap() -> SINGLE rETH.burn() -> pay UniV3 WETH -> settle UniV4 ETH``,
  zero Ekubo Core interaction, `0 wei` ETH & `0 wei` rETH starting inventory, owner calls
  ``setApprovedUniV3Pool(univ3_pool, weth)`` before snapshot, default block `26,701,700`, default
  loopback-only `21 ETH` synthetic rETH collateral (recorded as ``real_state_only: false``);
  verifies exactly ONE ``TokensBurned`` event and BOTH UniV4 and UniV3 ``Swap`` events).
- ``--executor atomic_tri_split`` (Osaka default):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnTriSplit``, 3-venue nested
  ``Ekubo.lock() -> UniV4.unlock() -> UniV3.swap() -> SINGLE rETH.burn() -> pay UniV3 WETH ->
  settle UniV4 -> settle Ekubo``, `0 wei` ETH & `0 wei` rETH starting inventory, owner calls
  ``setApprovedUniV3Pool(univ3_pool, weth)`` before snapshot, default block `26,701,700`
  calibrated from Wave 15's verified 20 rETH Aleph Osaka proof, default loopback-only `24 ETH`
  synthetic rETH collateral explicitly recorded as ``real_state_only: false``; verifies exactly
  ONE ``TokensBurned`` event and ALL THREE Ekubo, UniV4, and UniV3 ``Swap`` events).
- ``--executor atomic_wsteth_two_hop`` (Osaka default):
  ``OasisAtomicRethBurnExecutor`` (``executeAtomicBurnWstethTwoHop``, sequential 2-hop nested
  ``Ekubo.lock() -> UniV4.unlock() -> UniV4.swap(wstETH->rETH exactOut) -> UniV4.sync(wstETH) ->
  Ekubo.swap(ETH->wstETH exactOut) -> Ekubo.withdraw(wstETH->PoolManager) -> UniV4.settle() ->
  UniV4.take(rETH) -> SINGLE rETH.burn() -> Ekubo.pay(ETH)``, `0 wei` ETH/rETH/wstETH starting
  inventory, owner calls ``setApprovedEkuboTwoHopPool`` + ``setApprovedUniV4Pool`` before
  snapshot, default block `26,715,160` calibrated from Wave 23's verified 271k-gas Aleph Osaka
  proof, default loopback-only `0.2 ETH` synthetic rETH collateral explicitly recorded as
  ``real_state_only: false``; verifies Ekubo ``0xb89fdd4f...`` ``log0``, direct ``wstETH``
  ``Transfer(EKUBO_CORE -> UNIV4_POOL_MANAGER)`` with 0-wei conservation, UniV4 ``0xf24af07c...``
  ``Swap``, single ``TokensBurned``, exact ``block.coinbase`` bribe, 0-wei ETH/rETH/wstETH
  residuals, plus adversarial ``maxEthOwed`` slippage cap revert, ``minNetEthAfterBribe`` revert,
  and ``maxBribeWei`` cap enforcement).

Every drill executes 4 scenarios from the identical restored snapshot:
1. **Admitted PBS Bundle:** ``max_priority_fee_per_gas = 0``, ``max_fee_per_gas = 1.125x
   next_base_fee``, BOTH canonical ``eth_callBundle`` and ``mev_simBundle`` payloads built and
   SHA-256 hashed (with all raw signed tx hex strictly redacted), executed on fork, verifying
   ``admitted: true``, ``coinbase_residual_wei == "0"``, `0 wei` start & residual in atomic
   modes, and ``status == 1``.
2. **Negative Control A - 10x Bid Explosion Guard:** rejected pre-simulation with
   ``fee_cap_exceeds_multiplier`` (0 transactions submitted to fork).
3. **Negative Control B - Zero-Revert Gate:** submits impossible ``minEthOut`` (inventory) or
   impossible ``minNetEthAfterBribe`` (atomic) onto restored snapshot, observes ``status == 0``
   and ``0 wei`` paid to ``block.coinbase``, and verifies ``reconcile_bundle_simulation`` rejects
   with ``tx_reverted``.
4. **Negative Control C - Excess Bribe Cap Guard:** builds an envelope with
   ``expected_bribe_wei = policy.max_bribe_wei + 1`` and verifies pre-simulation rejection with
   ``bribe_exceeds_cap`` (0 transactions submitted to fork).

Uses ONLY ephemeral runtime-generated local keys (``Account.create()``), never reads ``.env``,
binds Anvil strictly to ``127.0.0.1``, never submits bundles externally, never writes raw signed
transaction hex to logs or JSON reports, and outputs ``schema: "oasis.pbs-bundle-fork-drill.v1"``
with ``report_sha256``, ``shadow_only: true``, ``execution_eligible: false``, and
``release_permitted: false``.
"""

import argparse
import json
import shutil
import socket
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from eth_abi.abi import decode, encode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import RPCEndpoint, TxReceipt

from oasis_agent import commands
from oasis_agent.fastpath.burn_competition import RETH_TOKEN as _CANONICAL_RETH_ADDRESS
from oasis_agent.fastpath.burn_competition import WETH as _CANONICAL_WETH_ADDRESS
from oasis_agent.fastpath.cl_tick_probe import UNIV3_100_ADDRESS as _CANONICAL_UNIV3_100_ADDRESS
from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_EXECUTOR_MODES,
    ATOMIC_EXECUTOR_MODES,
    DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    DEFAULT_MAX_BRIBE_WEI,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ETHEREUM_MAINNET_CHAIN_ID,
    SPLIT_EXECUTOR_MODE,
    SPLIT_UNIV4_UNIV3_EXECUTOR_MODE,
    TRI_SPLIT_EXECUTOR_MODE,
    WSTETH_TWO_HOP_EXECUTOR_MODE,
    BuilderProbeMethod,
    BuilderProbeResult,
    BundleSimulationResult,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    PbsExecutorMode,
    WstethTwoHopBurnIntent,
    build_eth_call_bundle_payload,
    build_mev_sim_bundle_payload,
    build_wsteth_two_hop_bundle_envelope,
    encode_wsteth_two_hop_burn_calldata,
    probe_builder_endpoints,
    reconcile_bundle_simulation,
    summarize_simulation_payload_redacted,
    validate_pbs_bundle_envelope,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    WSTETH_AMOUNT_UNIT,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_WSTETH_RETH_POOL_ID as _CANONICAL_UNIV4_WSTETH_RETH_POOL_ID,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    WSTETH_TOKEN as _CANONICAL_WSTETH_ADDRESS,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = "oasis.pbs-bundle-fork-drill.v1"
_MAX_MINIPOOLS = 8
_MAX_UINT96 = (1 << 96) - 1
_MAX_UINT128 = (1 << 128) - 1
_MAX_INT128 = (1 << 127) - 1
_MIN_INT128 = -(1 << 127)
_MAX_UINT32 = (1 << 32) - 1
_EKUBO_MAX_SKIP_AHEAD = 0x7FFF_FFFF
_MAX_UINT64 = (1 << 64) - 1
_MIN_INT256 = -(1 << 255)
_MAX_INT256 = (1 << 255) - 1
_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

_SUPPORTED_EXECUTORS: tuple[PbsExecutorMode, ...] = (
    "inventory",
    "atomic_ekubo",
    "atomic_univ4",
    "atomic_split_ekubo_univ4",
    "atomic_split_univ4_univ3",
    "atomic_tri_split",
    "atomic_wsteth_two_hop",
)
AtomicExecutorMode = Literal[
    "atomic_ekubo",
    "atomic_univ4",
    "atomic_split_ekubo_univ4",
    "atomic_split_univ4_univ3",
    "atomic_tri_split",
    "atomic_wsteth_two_hop",
]
# Atomic modes that route an Ekubo leg, a Uniswap v4 leg, and/or a Uniswap v3 leg.
_DIRECT_EKUBO_LEG_EXECUTORS: frozenset[str] = frozenset(
    {"atomic_ekubo", "atomic_split_ekubo_univ4", "atomic_tri_split"}
)
_EKUBO_LEG_EXECUTORS: frozenset[str] = frozenset(
    {"atomic_ekubo", "atomic_split_ekubo_univ4", "atomic_tri_split", "atomic_wsteth_two_hop"}
)
_DIRECT_UNIV4_LEG_EXECUTORS: frozenset[str] = frozenset(
    {
        "atomic_univ4",
        "atomic_split_ekubo_univ4",
        "atomic_split_univ4_univ3",
        "atomic_tri_split",
    }
)
_UNIV4_LEG_EXECUTORS: frozenset[str] = frozenset(
    {
        "atomic_univ4",
        "atomic_split_ekubo_univ4",
        "atomic_split_univ4_univ3",
        "atomic_tri_split",
        "atomic_wsteth_two_hop",
    }
)
_UNIV3_LEG_EXECUTORS: frozenset[str] = frozenset({"atomic_split_univ4_univ3", "atomic_tri_split"})
_MULTI_LEG_EXECUTORS: frozenset[str] = frozenset(
    {"atomic_split_ekubo_univ4", "atomic_split_univ4_univ3", "atomic_tri_split"}
)
_ATOMIC_PATH_BY_MODE: dict[str, str] = {
    "atomic_ekubo": "executeAtomicBurnEkubo",
    "atomic_univ4": "executeAtomicBurnUniV4",
    "atomic_split_ekubo_univ4": "executeAtomicBurnEkuboUniV4Split",
    "atomic_split_univ4_univ3": "executeAtomicBurnUniV4UniV3Split",
    "atomic_tri_split": "executeAtomicBurnTriSplit",
    "atomic_wsteth_two_hop": "executeAtomicBurnWstethTwoHop",
}
_SUPPORTED_HARDFORKS: tuple[str, ...] = ("osaka", "prague", "cancun")
_UNIV4_MAX_LP_FEE = 1_000_000
_UNIV4_MAX_TICK_SPACING = 32_767
_UNIV4_MIN_SQRT_PRICE = 4_295_128_739
_UNIV4_MAX_SQRT_PRICE = 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342

_DEFAULT_DOCKER_IMAGE = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_ARTIFACTS_DIR = Path("contracts/out")
_EXECUTOR_ARTIFACT_REL = "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
_ATOMIC_EXECUTOR_ARTIFACT_REL = "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
_DEFAULT_FORK_URL = "https://eth.drpc.org"

# Inventory executor defaults (backward-compatible).
_DEFAULT_FORK_BLOCK = 26_676_034
_DEFAULT_MINIPOOLS = "0x3c1441be074932d187f6691bc196232d11b1f764"
_DEFAULT_RETH_BURN_WEI = 6_026_358_438_978_224
_DEFAULT_BRIBE_WEI = 91_675_000_000_000
_DEFAULT_EXECUTOR_RETH_WEI = 1_077_280_000_000_000_000
_DEFAULT_EXECUTOR_ETH_WEI = 652_420_000_000_000_000

# Atomic Ekubo executor defaults (matches run_atomic_reth_burn_fork_replay.py).
_DEFAULT_ATOMIC_EKUBO_FORK_BLOCK = 26_676_074
_DEFAULT_ATOMIC_EKUBO_MINIPOOLS = (
    "0xda672d8cdfca3a7ade09cf5aa525376def265b24,"
    "0x58f281001012fbfaacff977ad4f950d50c97eea2,"
    "0x7ceabf13281b1bb6a35b2b4f01c80a40c801e18f"
)
_DEFAULT_ETH_SWAP_IN_WEI = 20_970_089_299_116_378
_DEFAULT_SQRT_RATIO_LIMIT = "0x00000000400065a8177fae27"
_DEFAULT_EKUBO_POOL_CONFIG = "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
_DEFAULT_ATOMIC_EKUBO_BRIBE_WEI = 100_000_000_000_000

# Atomic UniV4 executor defaults (matches Wave 11 block 26,688,871 winner 0x87fdeb79).
_DEFAULT_ATOMIC_UNIV4_FORK_BLOCK = 26_688_871
_DEFAULT_ATOMIC_UNIV4_MINIPOOLS = ""
_DEFAULT_UNIV4_FEE = 20_500
_DEFAULT_UNIV4_TICK_SPACING = 205
_DEFAULT_UNIV4_AMOUNT_SPECIFIED = -871_200_000_000_000_000
_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96 = "4295128740"
_DEFAULT_ATOMIC_UNIV4_BRIBE_WEI = 10_971_309_276_998_870
# Real mainnet winner 0x87fdeb79 bid 96.07% of gross arb profit; bounded < 100% in drill policy.
_DEFAULT_ATOMIC_UNIV4_MAX_BRIBE_SHARE_BPS = 9_700

# Atomic nested Ekubo+UniV4 split defaults (Wave 13 block 26,688,871 head-to-head split proof:
# 0.8167 rETH Ekubo + 4.1836 rETH UniV4 -> single burn, ~0.07118 ETH gross before bribe).
_DEFAULT_ATOMIC_SPLIT_FORK_BLOCK = 26_688_871
_DEFAULT_ATOMIC_SPLIT_MINIPOOLS = ""
_DEFAULT_SPLIT_ETH_SWAP_IN_WEI = 950_000_000_000_000_000
_DEFAULT_SPLIT_UNIV4_AMOUNT_SPECIFIED = 4_183_600_000_000_000_000
# Loopback-only synthetic rETH collateral; always reported as `real_state_only: false`.
_DEFAULT_SPLIT_FUND_RETH_COLLATERAL_WEI = 6_000_000_000_000_000_000
# 0.01 ETH bribe: <= 0.05 ETH cap, ~14% of ~0.0712 ETH gross, leaves ~0.061 ETH net.
_DEFAULT_ATOMIC_SPLIT_BRIBE_WEI = 10_000_000_000_000_000

# Atomic nested Ekubo+UniV4+UniV3 tri-split defaults (Wave 15 block 26,701,700 20.0 rETH
# Aleph Osaka proof: 2.596 rETH Ekubo + 5.085 rETH UniV4 + 12.319 rETH UniV3 -> single burn,
# ~0.09157 ETH gross before bribe, leaving ~0.08157 ETH net after 0.01 ETH bribe).
_DEFAULT_ATOMIC_TRI_SPLIT_FORK_BLOCK = 26_701_700
_DEFAULT_ATOMIC_TRI_SPLIT_MINIPOOLS = ""
_DEFAULT_TRI_SPLIT_ETH_SWAP_IN_WEI = 3_045_300_235_002_381_235
_DEFAULT_TRI_SPLIT_UNIV4_AMOUNT_SPECIFIED = 5_084_749_900_694_520_684
_DEFAULT_TRI_SPLIT_UNIV3_RETH_OUT_WEI = 12_319_208_338_431_984_180
_DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96 = str(_UNIV4_MAX_SQRT_PRICE - 1)
_DEFAULT_TRI_SPLIT_MAX_UNIV3_WETH_IN_WEI = 14_600_000_000_000_000_000
# Loopback-only synthetic rETH collateral; always reported as `real_state_only: false`.
_DEFAULT_TRI_SPLIT_FUND_RETH_COLLATERAL_WEI = 24_000_000_000_000_000_000
# 0.01 ETH bribe: <= 0.05 ETH cap, ~10.9% of ~0.09157 ETH gross, leaves ~0.0815 ETH net.
_DEFAULT_ATOMIC_TRI_SPLIT_BRIBE_WEI = 10_000_000_000_000_000

# Atomic nested UniV4+UniV3 2-venue split defaults (block 26,701,700 UniV4 + UniV3 0.01%,
# zero Ekubo touch: 5.085 rETH UniV4 + 12.319 rETH UniV3 = ~17.404 rETH single burn).
_DEFAULT_ATOMIC_V4V3_SPLIT_FORK_BLOCK = 26_701_700
_DEFAULT_ATOMIC_V4V3_SPLIT_MINIPOOLS = ""
_DEFAULT_V4V3_SPLIT_FUND_RETH_COLLATERAL_WEI = 21_000_000_000_000_000_000
_DEFAULT_ATOMIC_V4V3_SPLIT_BRIBE_WEI = 10_000_000_000_000_000

# Atomic ETH -> wstETH -> rETH two-hop defaults (Wave 23 live mainnet Osaka block 26,715,160
# 271,555-gas proof: 0.1 rETH via Ekubo 0xb89fdd4f...31a1 -> UniV4 0xf24af07c...4f4d).
_DEFAULT_ATOMIC_TWOHOP_FORK_BLOCK = 26_715_160
_DEFAULT_ATOMIC_TWOHOP_MINIPOOLS = ""
_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG = DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG
_DEFAULT_TWOHOP_UNIV4_FEE = DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE
_DEFAULT_TWOHOP_UNIV4_TICK_SPACING = DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING
_DEFAULT_TWOHOP_RETH_OUT_WEI = 100_000_000_000_000_000  # 0.1 rETH
_DEFAULT_TWOHOP_MAX_ETH_OWED_WEI = 200_000_000_000_000_000  # 0.2 ETH
# Loopback-only synthetic rETH collateral; always reported as `real_state_only: false`.
_DEFAULT_TWOHOP_FUND_RETH_COLLATERAL_WEI = 200_000_000_000_000_000
_DEFAULT_ATOMIC_TWOHOP_BRIBE_WEI = 100_000_000_000_000  # 0.0001 ETH

_DEFAULT_STARTUP_TIMEOUT_S = 45
_DEFAULT_BUNDLE_GAS_LIMIT = 1_000_000
_ADMITTED_FEE_MULTIPLIER_BPS = 11_250  # 1.125x next baseFee (within 1.25x policy cap)
_BID_EXPLOSION_MULTIPLIER = 10  # 10x next baseFee (reproduces accidental fee-bug spike)

# Canonical Ethereum Mainnet Rocket Pool rETH, Ekubo Core, Uniswap v4/v3, WETH9, wstETH, & donors.
ROCKET_TOKEN_RETH_ADDRESS = _CANONICAL_RETH_ADDRESS
EKUBO_CORE_ADDRESS = "0x00000000000014aa86c5d3c41765bb24e11bd701"
UNIV4_POOL_MANAGER_ADDRESS = "0x000000000004444c5dc75cb358380d2e3de08a90"
UNIV3_100_POOL_ADDRESS = _CANONICAL_UNIV3_100_ADDRESS
WETH_ADDRESS = _CANONICAL_WETH_ADDRESS
WSTETH_ADDRESS = _CANONICAL_WSTETH_ADDRESS
EKUBO_ETH_RETH_POOL_ID = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"
EKUBO_ETH_WSTETH_POOL_ID = (
    "0x"
    + keccak(
        encode(
            ["address", "address", "bytes32"],
            [
                _ZERO_ADDRESS,
                Web3.to_checksum_address(WSTETH_ADDRESS),
                bytes.fromhex(_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG[2:]),
            ],
        )
    ).hex()
)
UNIV4_ETH_RETH_POOL_ID = "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741"
UNIV4_WSTETH_RETH_POOL_ID = _CANONICAL_UNIV4_WSTETH_RETH_POOL_ID
EKUBO_MIN_SWAP_LOG_BYTES = 84
COMPETITOR_RETH_HOLDER_ADDRESS = "0x000000003f645570b6f04a9db0f0623c96a2b081"
DEFAULT_RETH_DONOR_CANDIDATES: tuple[str, ...] = (
    COMPETITOR_RETH_HOLDER_ADDRESS,
    "0x553e9c493678d8606d6a5ba284643db2110df823",  # UniV3 rETH/WETH 0.01%
    "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613",  # UniV3 rETH/WETH 0.05%
    "0xba12222222228d8ba445958a75a0704d566bf2c8",  # Balancer Vault
)
TOKENS_BURNED_TOPIC0 = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
UNIV4_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
)
UNIV3_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
)
ERR_TWO_HOP_ETH_OWED_EXCEEDS_MAX_SELECTOR = (
    "0x" + keccak(b"TwoHopEthOwedExceedsMax(uint256,uint256)")[:4].hex()
)
ERR_BRIBE_EXCEEDS_CAP_SELECTOR = "0x" + keccak(b"BribeExceedsCap(uint256,uint256)")[:4].hex()
ERR_INSUFFICIENT_NET_ETH_SELECTOR = (
    "0x" + keccak(b"InsufficientNetEthAfterBribe(uint256,uint256,uint256)")[:4].hex()
)

_RETH_MINIMAL_ABI: list[dict[str, Any]] = [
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
            {"name": "recipient", "type": "address"},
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
        "name": "getTotalCollateral",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int = 0,
    max_value: int | None = None,
) -> int:
    if type(value) is not int or value < min_value:
        raise ValueError(f"{name} must be an integer >= {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}")
    return value


def resolve_executor_defaults(executor: str) -> dict[str, Any]:
    """Return canonical fork block, minipools, bribe, hardfork, and share cap for an executor."""
    if type(executor) is not str or executor not in ALLOWED_EXECUTOR_MODES:
        raise ValueError(
            f"unsupported executor: {executor!r}; expected one of {_SUPPORTED_EXECUTORS}"
        )
    leg_defaults: dict[str, Any] = {
        "eth_swap_in_wei": _DEFAULT_ETH_SWAP_IN_WEI,
        "univ4_amount_specified": _DEFAULT_UNIV4_AMOUNT_SPECIFIED,
        "fund_reth_collateral_wei": 0,
        "univ3_pool": UNIV3_100_POOL_ADDRESS,
        "weth_address": WETH_ADDRESS,
        "univ3_reth_out_wei": _DEFAULT_TRI_SPLIT_UNIV3_RETH_OUT_WEI,
        "univ3_sqrt_price_limit_x96": _DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
        "max_univ3_weth_in_wei": _DEFAULT_TRI_SPLIT_MAX_UNIV3_WETH_IN_WEI,
        "wsteth_address": WSTETH_ADDRESS,
        "twohop_ekubo_pool_config": _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
        "twohop_univ4_fee": _DEFAULT_TWOHOP_UNIV4_FEE,
        "twohop_univ4_tick_spacing": _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
        "twohop_reth_out_wei": _DEFAULT_TWOHOP_RETH_OUT_WEI,
        "twohop_max_eth_owed_wei": _DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    }
    if executor == "inventory":
        return {
            "hardfork": "cancun",
            "fork_block": _DEFAULT_FORK_BLOCK,
            "minipools": _DEFAULT_MINIPOOLS,
            "bribe_wei": _DEFAULT_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
        }
    if executor == "atomic_ekubo":
        return {
            "hardfork": "osaka",
            "fork_block": _DEFAULT_ATOMIC_EKUBO_FORK_BLOCK,
            "minipools": _DEFAULT_ATOMIC_EKUBO_MINIPOOLS,
            "bribe_wei": _DEFAULT_ATOMIC_EKUBO_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
        }
    if executor == SPLIT_EXECUTOR_MODE:
        return {
            "hardfork": "osaka",
            "fork_block": _DEFAULT_ATOMIC_SPLIT_FORK_BLOCK,
            "minipools": _DEFAULT_ATOMIC_SPLIT_MINIPOOLS,
            "bribe_wei": _DEFAULT_ATOMIC_SPLIT_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
            "eth_swap_in_wei": _DEFAULT_SPLIT_ETH_SWAP_IN_WEI,
            "univ4_amount_specified": _DEFAULT_SPLIT_UNIV4_AMOUNT_SPECIFIED,
            "fund_reth_collateral_wei": _DEFAULT_SPLIT_FUND_RETH_COLLATERAL_WEI,
        }
    if executor == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
        return {
            "hardfork": "osaka",
            "fork_block": _DEFAULT_ATOMIC_V4V3_SPLIT_FORK_BLOCK,
            "minipools": _DEFAULT_ATOMIC_V4V3_SPLIT_MINIPOOLS,
            "bribe_wei": _DEFAULT_ATOMIC_V4V3_SPLIT_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
            "univ4_amount_specified": _DEFAULT_TRI_SPLIT_UNIV4_AMOUNT_SPECIFIED,
            "fund_reth_collateral_wei": _DEFAULT_V4V3_SPLIT_FUND_RETH_COLLATERAL_WEI,
        }
    if executor == TRI_SPLIT_EXECUTOR_MODE:
        return {
            "hardfork": "osaka",
            "fork_block": _DEFAULT_ATOMIC_TRI_SPLIT_FORK_BLOCK,
            "minipools": _DEFAULT_ATOMIC_TRI_SPLIT_MINIPOOLS,
            "bribe_wei": _DEFAULT_ATOMIC_TRI_SPLIT_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
            "eth_swap_in_wei": _DEFAULT_TRI_SPLIT_ETH_SWAP_IN_WEI,
            "univ4_amount_specified": _DEFAULT_TRI_SPLIT_UNIV4_AMOUNT_SPECIFIED,
            "fund_reth_collateral_wei": _DEFAULT_TRI_SPLIT_FUND_RETH_COLLATERAL_WEI,
        }
    if executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        return {
            "hardfork": "osaka",
            "fork_block": _DEFAULT_ATOMIC_TWOHOP_FORK_BLOCK,
            "minipools": _DEFAULT_ATOMIC_TWOHOP_MINIPOOLS,
            "bribe_wei": _DEFAULT_ATOMIC_TWOHOP_BRIBE_WEI,
            "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
            **leg_defaults,
            "fund_reth_collateral_wei": _DEFAULT_TWOHOP_FUND_RETH_COLLATERAL_WEI,
        }
    return {
        "hardfork": "osaka",
        "fork_block": _DEFAULT_ATOMIC_UNIV4_FORK_BLOCK,
        "minipools": _DEFAULT_ATOMIC_UNIV4_MINIPOOLS,
        "bribe_wei": _DEFAULT_ATOMIC_UNIV4_BRIBE_WEI,
        "max_bribe_share_bps": _DEFAULT_ATOMIC_UNIV4_MAX_BRIBE_SHARE_BPS,
        **leg_defaults,
    }


def resolve_hardfork(executor: str, requested: str | None) -> str:
    """Resolve hardfork: explicit value if provided, else Cancun (inventory) or Osaka (atomic)."""
    defaults = resolve_executor_defaults(executor)
    if requested is None:
        return str(defaults["hardfork"])
    if type(requested) is not str or requested not in _SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {requested!r}; expected one of {_SUPPORTED_HARDFORKS}"
        )
    return requested


def validate_fork_url(url: str) -> str:
    """Validate fork RPC URL, rejecting credentials, query strings, fragments, and non-HTTPS."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("fork URL must be a non-empty string")
    cleaned = url.strip()
    is_https = cleaned.startswith("https://")
    is_loopback_http = cleaned.startswith("http://127.0.0.1:") or cleaned.startswith(
        "http://localhost:"
    )
    if not (is_https or is_loopback_http):
        raise ValueError("fork URL must use https:// (or loopback http://127.0.0.1/localhost)")
    if "@" in cleaned or "?" in cleaned or "#" in cleaned:
        raise ValueError("fork URL must not contain userinfo, query string, or fragment")
    return cleaned


def redact_url_for_log(url: str) -> str:
    """Return scheme + host (+ port) with userinfo, path, query, and fragment redacted."""
    if not isinstance(url, str) or not url.strip():
        return "<empty-url>"
    parsed = urlsplit(url.strip())
    if not parsed.scheme or not parsed.hostname:
        return "<redacted-url>"
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    redacted = f"{parsed.scheme}://{host}{port}"
    if parsed.path and parsed.path != "/":
        redacted += "/<redacted>"
    return redacted


def parse_minipools_arg(raw: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated list of Rocket Pool minipool addresses."""
    if not isinstance(raw, str):
        raise ValueError("minipools must be a string")
    stripped = raw.strip()
    if not stripped:
        return ()
    parts = [item.strip() for item in stripped.split(",")]
    if any(not item for item in parts):
        raise ValueError("minipools list contains an empty address entry")
    if len(parts) > _MAX_MINIPOOLS:
        raise ValueError(f"minipools count {len(parts)} exceeds maximum {_MAX_MINIPOOLS}")
    normalized: list[str] = []
    for item in parts:
        addr = normalize_address(item)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools list must not contain the zero address")
        normalized.append(addr)
    return tuple(normalized)


def parse_sqrt_ratio_limit(raw: str | int) -> int:
    """Parse Ekubo `uint96 sqrtRatioLimit` from hex (`0x...`) or decimal integer (> 0)."""
    if isinstance(raw, bool):
        raise ValueError("sqrt_ratio_limit must be an integer or hex string, not bool")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("sqrt_ratio_limit must be non-empty")
        try:
            value = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 10)
        except ValueError as exc:
            raise ValueError(f"invalid sqrt_ratio_limit: {raw!r}") from exc
    else:
        raise ValueError("sqrt_ratio_limit must be an integer or hex string")
    return _require_int(value, "sqrt_ratio_limit", min_value=1, max_value=_MAX_UINT96)


def parse_pool_config(raw: str) -> bytes:
    """Parse and validate a 32-byte Ekubo `PoolConfig` enforcing zero extension address."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("pool_config must be a non-empty 32-byte hex string")
    cleaned = raw.strip()
    if not cleaned.lower().startswith("0x"):
        raise ValueError("pool_config must be 0x-prefixed hex")
    hex_body = cleaned[2:]
    if len(hex_body) != 64:
        raise ValueError(
            f"pool_config must be exactly 32 bytes (64 hex chars), got {len(hex_body)}"
        )
    try:
        config_bytes = bytes.fromhex(hex_body)
    except ValueError as exc:
        raise ValueError("pool_config contains invalid hex characters") from exc
    if config_bytes == b"\x00" * 32:
        raise ValueError("pool_config must not be all-zero")
    if config_bytes[:20] != b"\x00" * 20:
        raise ValueError("pool_config top 20 bytes (extension address) must be zero")
    return config_bytes


def parse_sqrt_price_limit_x96(
    raw: str | int,
    *,
    name: str = "univ4_sqrt_price_limit_x96",
) -> int:
    """Parse Uniswap v3/v4 `uint160 sqrtPriceLimitX96` strictly within (MIN, MAX) bounds."""
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be an integer or hex string, not bool")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"{name} must be non-empty")
        try:
            value = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 10)
        except ValueError as exc:
            raise ValueError(f"invalid {name}: {raw!r}") from exc
    else:
        raise ValueError(f"{name} must be an integer or hex string")
    return _require_int(
        value,
        name,
        min_value=_UNIV4_MIN_SQRT_PRICE + 1,
        max_value=_UNIV4_MAX_SQRT_PRICE - 1,
    )


def derive_ekubo_pool_id(
    *,
    token1: str,
    pool_config: bytes | str,
    token0: str = _ZERO_ADDRESS,
) -> str:
    """Derive canonical Ekubo Core `PoolId` = keccak256(abi.encode(token0, token1, poolConfig))."""
    token0_norm = normalize_address(token0)
    token1_norm = normalize_address(token1)
    if token1_norm == _ZERO_ADDRESS:
        raise ValueError("token1 must not be the zero address")
    if int(token0_norm, 16) >= int(token1_norm, 16):
        raise ValueError("Ekubo pool tokens must satisfy token0 < token1")
    cfg_bytes = (
        parse_pool_config(pool_config)
        if isinstance(pool_config, str)
        else parse_pool_config("0x" + pool_config.hex())
    )
    encoded = encode(
        ["address", "address", "bytes32"],
        [
            Web3.to_checksum_address(token0_norm),
            Web3.to_checksum_address(token1_norm),
            cfg_bytes,
        ],
    )
    return "0x" + keccak(encoded).hex()


def derive_univ4_pool_id(
    *,
    reth_address: str,
    fee: int,
    tick_spacing: int,
    currency0: str = _ZERO_ADDRESS,
) -> str:
    """Derive canonical v4-core `PoolId` = keccak256(abi.encode(c0, rETH, fee, tickSpacing, 0))."""
    c0_norm = normalize_address(currency0)
    reth_norm = normalize_address(reth_address)
    if reth_norm == _ZERO_ADDRESS:
        raise ValueError("reth_address must not be the zero address")
    if c0_norm != _ZERO_ADDRESS and int(c0_norm, 16) >= int(reth_norm, 16):
        raise ValueError("UniV4 PoolKey currencies must satisfy currency0 < currency1")
    _require_int(fee, "univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
    _require_int(tick_spacing, "univ4_tick_spacing", min_value=1, max_value=_UNIV4_MAX_TICK_SPACING)
    encoded = encode(
        ["address", "address", "uint24", "int24", "address"],
        [
            Web3.to_checksum_address(c0_norm),
            Web3.to_checksum_address(reth_norm),
            fee,
            tick_spacing,
            _ZERO_ADDRESS,
        ],
    )
    return "0x" + keccak(encoded).hex()


def validate_drill_params(
    *,
    executor: str = "inventory",
    anvil_backend: str = "local",
    hardfork: str | None = None,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int | None = None,
    minipools: tuple[str, ...] | None = None,
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int | None = None,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    eth_swap_in_wei: int | None = None,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int | None = None,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int | None = None,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int | None = None,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int | None = None,
    twohop_max_eth_owed_wei: int | None = None,
    fund_reth_collateral_wei: int | None = None,
    min_reth_out_wei: int = 1,
    min_net_eth_wei: int = 1,
    max_bribe_wei: int | None = None,
    max_bribe_share_bps: int | None = None,
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    probe_builders: bool = False,
    probe_method: BuilderProbeMethod = "HEAD",
    rpc_budget_db: Path | None = None,
) -> dict[str, Any]:
    """Validate every CLI and drill parameter strictly BEFORE checking local binaries.

    ``eth_swap_in_wei``, ``univ4_amount_specified``, ``univ3_reth_out_wei``,
    ``max_univ3_weth_in_wei``, and ``fund_reth_collateral_wei`` default to ``None`` and resolve
    to executor-specific defaults (see ``resolve_executor_defaults``).
    """
    defaults = resolve_executor_defaults(executor)
    resolved_executor = cast(PbsExecutorMode, executor)
    if anvil_backend not in ("local", "docker"):
        raise ValueError(
            f"unsupported anvil backend: {anvil_backend!r}; expected 'local' or 'docker'"
        )
    resolved_hardfork = resolve_hardfork(resolved_executor, hardfork)
    safe_fork_url = validate_fork_url(fork_url)
    resolved_fork_block = int(defaults["fork_block"]) if fork_block is None else fork_block
    _require_int(resolved_fork_block, "fork_block", min_value=1)
    _require_int(startup_timeout_s, "startup_timeout_s", min_value=1)

    if type(probe_builders) is not bool:
        raise ValueError("probe_builders must be a strict bool")
    if probe_method not in ("HEAD", "eth_chainId"):
        raise ValueError(f"unsupported probe_method: {probe_method!r}")
    if probe_builders and rpc_budget_db is None:
        raise ValueError("--probe-builders requires --rpc-budget-db pointing to RpcBudget DB")

    resolved_minipools = (
        parse_minipools_arg(str(defaults["minipools"])) if minipools is None else tuple(minipools)
    )
    if len(resolved_minipools) > _MAX_MINIPOOLS:
        raise ValueError(
            f"minipools count {len(resolved_minipools)} exceeds maximum {_MAX_MINIPOOLS}"
        )
    normalized_minipools: list[str] = []
    for mp in resolved_minipools:
        addr = normalize_address(mp)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools list must not contain the zero address")
        normalized_minipools.append(addr)

    resolved_bribe_wei = int(defaults["bribe_wei"]) if bribe_wei is None else bribe_wei
    _require_int(resolved_bribe_wei, "bribe_wei", min_value=0)
    if fund_reth_collateral_wei is None:
        fund_reth_collateral_wei = int(defaults["fund_reth_collateral_wei"])
    _require_int(fund_reth_collateral_wei, "fund_reth_collateral_wei", min_value=0)
    if eth_swap_in_wei is None:
        eth_swap_in_wei = int(defaults["eth_swap_in_wei"])
    if univ4_amount_specified is None:
        univ4_amount_specified = int(defaults["univ4_amount_specified"])
    if univ3_reth_out_wei is None:
        univ3_reth_out_wei = int(defaults["univ3_reth_out_wei"])
    if max_univ3_weth_in_wei is None:
        max_univ3_weth_in_wei = int(defaults["max_univ3_weth_in_wei"])
    if twohop_reth_out_wei is None:
        twohop_reth_out_wei = int(defaults["twohop_reth_out_wei"])
    if twohop_max_eth_owed_wei is None:
        twohop_max_eth_owed_wei = int(defaults["twohop_max_eth_owed_wei"])

    resolved_max_bribe_wei = DEFAULT_MAX_BRIBE_WEI if max_bribe_wei is None else max_bribe_wei
    resolved_max_share_bps = (
        int(defaults["max_bribe_share_bps"]) if max_bribe_share_bps is None else max_bribe_share_bps
    )
    validated_policy = PbsBundlePolicy(
        max_bribe_wei=resolved_max_bribe_wei,
        max_bribe_share_of_gross_bps=resolved_max_share_bps,
    )

    parsed_sqrt_limit = 0
    parsed_pool_config = b""
    parsed_univ4_sqrt_limit = 0
    parsed_univ3_pool = UNIV3_100_POOL_ADDRESS
    parsed_weth_address = WETH_ADDRESS
    parsed_univ3_sqrt_limit = 0
    parsed_wsteth_address = WSTETH_ADDRESS
    parsed_twohop_ekubo_pool_config = b""

    if resolved_executor == "inventory":
        _require_int(reth_burn_wei, "reth_burn_wei", min_value=1)
        _require_int(executor_reth_funding_wei, "executor_reth_funding_wei", min_value=2)
        _require_int(executor_eth_funding_wei, "executor_eth_funding_wei", min_value=0)
        if executor_reth_funding_wei <= reth_burn_wei:
            raise ValueError("executor_reth_funding_wei must strictly exceed reth_burn_wei")
        if fund_reth_collateral_wei > 0:
            raise ValueError("fund_reth_collateral_wei is only supported for atomic executor modes")
    if resolved_executor in _DIRECT_EKUBO_LEG_EXECUTORS:
        _require_int(eth_swap_in_wei, "eth_swap_in_wei", min_value=1, max_value=_MAX_INT128)
        parsed_sqrt_limit = parse_sqrt_ratio_limit(sqrt_ratio_limit)
        parsed_pool_config = parse_pool_config(pool_config)
        _require_int(skip_ahead, "skip_ahead", min_value=0, max_value=_MAX_UINT32)
    if resolved_executor in _DIRECT_UNIV4_LEG_EXECUTORS:
        _require_int(univ4_fee, "univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
        _require_int(
            univ4_tick_spacing,
            "univ4_tick_spacing",
            min_value=1,
            max_value=_UNIV4_MAX_TICK_SPACING,
        )
        if type(univ4_amount_specified) is not int:
            raise ValueError("univ4_amount_specified must be a signed integer")
        if (
            univ4_amount_specified == 0
            or univ4_amount_specified <= _MIN_INT256
            or univ4_amount_specified > _MAX_INT256
        ):
            raise ValueError(
                "univ4_amount_specified must be a non-zero int256 strictly greater than int256.min"
            )
        parsed_univ4_sqrt_limit = parse_sqrt_price_limit_x96(univ4_sqrt_price_limit_x96)
    if resolved_executor in _UNIV3_LEG_EXECUTORS:
        parsed_univ3_pool = normalize_address(univ3_pool)
        if parsed_univ3_pool == _ZERO_ADDRESS:
            raise ValueError("univ3_pool must not be the zero address")
        parsed_weth_address = normalize_address(weth_address)
        if parsed_weth_address == _ZERO_ADDRESS:
            raise ValueError("weth_address must not be the zero address")
        _require_int(
            univ3_reth_out_wei,
            "univ3_reth_out_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )
        parsed_univ3_sqrt_limit = parse_sqrt_price_limit_x96(
            univ3_sqrt_price_limit_x96,
            name="univ3_sqrt_price_limit_x96",
        )
        _require_int(
            max_univ3_weth_in_wei,
            "max_univ3_weth_in_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )
    if resolved_executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        parsed_wsteth_address = normalize_address(wsteth_address)
        if parsed_wsteth_address == _ZERO_ADDRESS:
            raise ValueError("wsteth_address must not be the zero address")
        parsed_twohop_ekubo_pool_config = parse_pool_config(twohop_ekubo_pool_config)
        parsed_sqrt_limit = parse_sqrt_ratio_limit(sqrt_ratio_limit)
        _require_int(skip_ahead, "skip_ahead", min_value=0, max_value=_EKUBO_MAX_SKIP_AHEAD)
        _require_int(twohop_univ4_fee, "twohop_univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
        _require_int(
            twohop_univ4_tick_spacing,
            "twohop_univ4_tick_spacing",
            min_value=1,
            max_value=_UNIV4_MAX_TICK_SPACING,
        )
        _require_int(
            twohop_reth_out_wei,
            "twohop_reth_out_wei",
            min_value=1,
            max_value=_MAX_INT128,
        )
        parsed_univ4_sqrt_limit = parse_sqrt_price_limit_x96(univ4_sqrt_price_limit_x96)
        _require_int(
            twohop_max_eth_owed_wei,
            "twohop_max_eth_owed_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )
    if resolved_executor in ATOMIC_EXECUTOR_MODES:
        _require_int(min_reth_out_wei, "min_reth_out_wei", min_value=0)
        _require_int(min_net_eth_wei, "min_net_eth_wei", min_value=1)

    return {
        "executor": resolved_executor,
        "anvil_backend": anvil_backend,
        "hardfork": resolved_hardfork,
        "fork_url": safe_fork_url,
        "fork_block": resolved_fork_block,
        "minipools": tuple(normalized_minipools),
        "reth_burn_wei": reth_burn_wei,
        "bribe_wei": resolved_bribe_wei,
        "executor_reth_funding_wei": executor_reth_funding_wei,
        "executor_eth_funding_wei": executor_eth_funding_wei,
        "eth_swap_in_wei": eth_swap_in_wei,
        "pool_config": parsed_pool_config,
        "sqrt_ratio_limit": parsed_sqrt_limit,
        "skip_ahead": skip_ahead,
        "univ4_fee": univ4_fee,
        "univ4_tick_spacing": univ4_tick_spacing,
        "univ4_amount_specified": univ4_amount_specified,
        "univ4_sqrt_price_limit_x96": parsed_univ4_sqrt_limit,
        "univ3_pool": parsed_univ3_pool,
        "weth_address": parsed_weth_address,
        "univ3_reth_out_wei": univ3_reth_out_wei,
        "univ3_sqrt_price_limit_x96": parsed_univ3_sqrt_limit,
        "max_univ3_weth_in_wei": max_univ3_weth_in_wei,
        "wsteth_address": parsed_wsteth_address,
        "twohop_ekubo_pool_config": parsed_twohop_ekubo_pool_config,
        "twohop_univ4_fee": twohop_univ4_fee,
        "twohop_univ4_tick_spacing": twohop_univ4_tick_spacing,
        "twohop_reth_out_wei": twohop_reth_out_wei,
        "twohop_max_eth_owed_wei": twohop_max_eth_owed_wei,
        "fund_reth_collateral_wei": fund_reth_collateral_wei,
        "min_reth_out_wei": min_reth_out_wei,
        "min_net_eth_wei": min_net_eth_wei,
        "policy": validated_policy,
        "startup_timeout_s": startup_timeout_s,
    }


def resolve_anvil_backend(
    requested: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Literal["local", "docker"]:
    """Resolve `local|docker` backend against installed executables."""
    if requested not in ("local", "docker"):
        raise ValueError(f"unsupported anvil backend: {requested!r}; expected 'local' or 'docker'")
    if requested == "local":
        if which_fn("anvil") is None:
            raise RuntimeError("requested --anvil-backend local, but `anvil` is not on PATH")
        return "local"
    if which_fn("docker") is None:
        raise RuntimeError("requested --anvil-backend docker, but `docker` is not on PATH")
    return "docker"


def build_anvil_command(
    *,
    backend: Literal["local", "docker"],
    port: int,
    fork_url: str,
    fork_block: int,
    hardfork: str = "cancun",
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    container_name: str | None = None,
) -> tuple[list[str], str | None]:
    """Construct loopback-bound Anvil mainnet-fork command for local or docker backend."""
    _require_int(port, "port", min_value=1, max_value=65535)
    _require_int(fork_block, "fork_block", min_value=1)
    if hardfork not in _SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {hardfork!r}; expected one of {_SUPPORTED_HARDFORKS}"
        )
    safe_url = validate_fork_url(fork_url)
    if backend == "local":
        cmd = [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            hardfork,
            "--chain-id",
            str(ETHEREUM_MAINNET_CHAIN_ID),
            "--fork-url",
            safe_url,
            "--fork-block-number",
            str(fork_block),
            "--silent",
        ]
        return cmd, None
    name = container_name or f"oasis-pbs-drill-{uuid.uuid4().hex[:12]}"
    cmd = commands.docker_anvil(
        name=name,
        image=docker_image,
        port=port,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        hardfork=hardfork,
        fork_url=safe_url,
        block=fork_block,
    )
    return cmd, name


def load_executor_artifact(artifacts_dir: Path) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode for `OasisInventoryBurnExecutor`."""
    artifact_path = artifacts_dir / _EXECUTOR_ARTIFACT_REL
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` before running drill"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed artifact root at {artifact_path}")
    abi = data.get("abi")
    bytecode_obj = data.get("bytecode")
    bytecode = bytecode_obj.get("object") if isinstance(bytecode_obj, dict) else None
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact ABI or bytecode at {artifact_path}")
    fn_names = {item.get("name") for item in abi if item.get("type") == "function"}
    required_fns = {"executeInventoryBurn", "executeInventoryBurnExact"}
    missing_fns = sorted(required_fns - fn_names)
    if missing_fns:
        raise ValueError(f"artifact missing required functions {missing_fns}; rebuild contracts")
    return abi, bytecode


def load_atomic_executor_artifact(
    artifacts_dir: Path,
    *,
    require_split: bool = False,
    require_v4v3_split: bool = False,
    require_tri_split: bool = False,
    require_wsteth_two_hop: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode for `OasisAtomicRethBurnExecutor`.

    ``require_split=True`` additionally requires ``executeAtomicBurnEkuboUniV4Split``.
    ``require_v4v3_split=True`` additionally requires ``executeAtomicBurnUniV4UniV3Split``,
    ``setApprovedUniV3Pool``, and ``uniswapV3SwapCallback``.
    ``require_tri_split=True`` additionally requires ``executeAtomicBurnTriSplit``,
    ``setApprovedUniV3Pool``, and ``uniswapV3SwapCallback``.
    ``require_wsteth_two_hop=True`` additionally requires ``executeAtomicBurnWstethTwoHop``,
    ``setApprovedEkuboTwoHopPool``, and ``setApprovedUniV4Pool``.
    """
    if type(require_split) is not bool:
        raise ValueError("require_split must be a strict bool")
    if type(require_v4v3_split) is not bool:
        raise ValueError("require_v4v3_split must be a strict bool")
    if type(require_tri_split) is not bool:
        raise ValueError("require_tri_split must be a strict bool")
    if type(require_wsteth_two_hop) is not bool:
        raise ValueError("require_wsteth_two_hop must be a strict bool")
    artifact_path = artifacts_dir / _ATOMIC_EXECUTOR_ARTIFACT_REL
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` before running atomic drill"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed artifact root at {artifact_path}")
    abi = data.get("abi")
    bytecode_obj = data.get("bytecode")
    bytecode = bytecode_obj.get("object") if isinstance(bytecode_obj, dict) else None
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact ABI or bytecode at {artifact_path}")
    fn_names = {item.get("name") for item in abi if item.get("type") == "function"}
    required_fns = {
        "executeAtomicBurnEkubo",
        "executeAtomicBurnUniV4",
        "locked_6416899205",
        "unlockCallback",
    }
    if require_split:
        required_fns.add("executeAtomicBurnEkuboUniV4Split")
    if require_v4v3_split:
        required_fns.update(
            {
                "executeAtomicBurnUniV4UniV3Split",
                "setApprovedUniV3Pool",
                "uniswapV3SwapCallback",
            }
        )
    if require_tri_split:
        required_fns.update(
            {
                "executeAtomicBurnTriSplit",
                "setApprovedUniV3Pool",
                "uniswapV3SwapCallback",
            }
        )
    if require_wsteth_two_hop:
        required_fns.update(
            {
                "executeAtomicBurnWstethTwoHop",
                "setApprovedEkuboTwoHopPool",
                "setApprovedUniV4Pool",
            }
        )
    missing_fns = sorted(required_fns - fn_names)
    if missing_fns:
        raise ValueError(f"artifact missing required functions {missing_fns}; rebuild contracts")
    return abi, bytecode


def filter_optimal_access_list(
    raw_access_list: list[dict[str, Any]],
    *,
    warm_addresses: set[str],
) -> list[dict[str, Any]]:
    """Strip already-warm EIP-2930 addresses unless their storageKeys break even (> 24 keys)."""
    warm_norm = {normalize_address(addr) for addr in warm_addresses}
    filtered: list[dict[str, Any]] = []
    for entry in raw_access_list:
        addr_norm = normalize_address(str(entry["address"]))
        keys = list(entry.get("storageKeys") or [])
        if addr_norm in warm_norm and len(keys) <= 24:
            continue
        filtered.append(
            {
                "address": Web3.to_checksum_address(addr_norm),
                "storageKeys": keys,
            }
        )
    return filtered


def predict_next_base_fee_wei(
    parent_base_fee_wei: int,
    parent_gas_used: int,
    parent_gas_limit: int,
) -> int:
    """Compute exact EIP-1559 next-block baseFeePerGas in integer wei."""
    _require_int(parent_base_fee_wei, "parent_base_fee_wei", min_value=0)
    _require_int(parent_gas_used, "parent_gas_used", min_value=0)
    _require_int(parent_gas_limit, "parent_gas_limit", min_value=2)
    gas_target = parent_gas_limit // 2
    if parent_gas_used == gas_target:
        return parent_base_fee_wei
    if parent_gas_used > gas_target:
        gas_delta = parent_gas_used - gas_target
        fee_delta = max((parent_base_fee_wei * gas_delta) // gas_target // 8, 1)
        return parent_base_fee_wei + fee_delta
    gas_delta = gas_target - parent_gas_used
    fee_delta = (parent_base_fee_wei * gas_delta) // gas_target // 8
    return max(parent_base_fee_wei - fee_delta, 1 if parent_base_fee_wei > 0 else 0)


def extract_tokens_burned_event(
    logs: list[Any],
    *,
    expected_reth_address: str,
    expected_burner: str,
) -> dict[str, int] | None:
    """Decode canonical Rocket Pool `TokensBurned(from, amount, ethAmount, time)` log if present."""
    target_reth = normalize_address(expected_reth_address)
    target_burner = normalize_address(expected_burner)
    for entry in logs:
        decoded = _decode_tokens_burned_entry(
            entry, target_reth=target_reth, target_burner=target_burner
        )
        if decoded is not None:
            return decoded
    return None


def extract_all_tokens_burned_events(
    logs: list[Any],
    *,
    expected_reth_address: str,
    expected_burner: str,
) -> list[dict[str, int]]:
    """Decode EVERY matching `TokensBurned` log (nested split must emit exactly one)."""
    target_reth = normalize_address(expected_reth_address)
    target_burner = normalize_address(expected_burner)
    events: list[dict[str, int]] = []
    for entry in logs:
        decoded = _decode_tokens_burned_entry(
            entry, target_reth=target_reth, target_burner=target_burner
        )
        if decoded is not None:
            events.append(decoded)
    return events


def _decode_tokens_burned_entry(
    entry: Any,
    *,
    target_reth: str,
    target_burner: str,
) -> dict[str, int] | None:
    addr = normalize_address(str(entry["address"]))
    topics = entry.get("topics") or []
    if addr != target_reth or len(topics) < 2:
        return None
    topic0 = topics[0]
    topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
    if topic0_hex != TOKENS_BURNED_TOPIC0:
        return None
    topic1 = topics[1]
    burner_bytes = (
        bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
    )
    if len(burner_bytes) != 32 or burner_bytes[:12] != b"\x00" * 12:
        raise ValueError("malformed indexed burner topic in TokensBurned log")
    burner = "0x" + burner_bytes[12:].hex()
    if burner != target_burner:
        return None
    raw_data = entry.get("data", b"")
    data_bytes = (
        bytes.fromhex(raw_data.removeprefix("0x")) if isinstance(raw_data, str) else bytes(raw_data)
    )
    if len(data_bytes) != 96:
        raise ValueError(f"unexpected TokensBurned data length: {len(data_bytes)}")
    reth_amount, eth_amount, burn_time = decode(["uint256", "uint256", "uint256"], data_bytes)
    return {
        "reth_amount_wei": int(reth_amount),
        "eth_amount_wei": int(eth_amount),
        "burn_timestamp": int(burn_time),
    }


def extract_ekubo_swap_event(
    logs: list[Any],
    *,
    expected_ekubo_address: str,
    expected_sender: str,
    expected_pool_id: str | None = None,
) -> dict[str, Any] | None:
    """Decode Ekubo Core anonymous `log0` swap event (`topics == []`, `len(data) >= 84` bytes)."""
    target_ekubo = normalize_address(expected_ekubo_address)
    target_sender = normalize_address(expected_sender)
    target_pool_id = expected_pool_id.lower() if expected_pool_id is not None else None
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_ekubo or len(topics) != 0:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) < EKUBO_MIN_SWAP_LOG_BYTES:
            continue
        sender = "0x" + data_bytes[0:20].hex()
        if sender != target_sender:
            continue
        pool_id = "0x" + data_bytes[20:52].hex()
        if target_pool_id is not None and pool_id != target_pool_id:
            continue
        delta0 = int.from_bytes(data_bytes[52:68], "big", signed=True)
        delta1 = int.from_bytes(data_bytes[68:84], "big", signed=True)
        result: dict[str, Any] = {
            "sender": sender,
            "pool_id": pool_id,
            "delta0": delta0,
            "delta1": delta1,
            "data_bytes": len(data_bytes),
            "is_known_eth_reth_pool": pool_id == EKUBO_ETH_RETH_POOL_ID,
        }
        if target_pool_id is not None:
            result["pool_id_matches"] = True
            result["is_known_eth_wsteth_pool"] = pool_id == EKUBO_ETH_WSTETH_POOL_ID
        return result
    return None


def extract_erc20_transfer_event(
    logs: list[Any],
    *,
    expected_token_address: str,
    expected_from: str,
    expected_to: str,
) -> dict[str, Any] | None:
    """Decode canonical ERC-20 `Transfer(from, to, value)` matching exact token and endpoints."""
    target_token = normalize_address(expected_token_address)
    target_from = normalize_address(expected_from)
    target_to = normalize_address(expected_to)
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_token or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != ERC20_TRANSFER_TOPIC0:
            continue
        topic1 = topics[1]
        from_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(from_bytes) != 32 or from_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed from topic in ERC-20 Transfer log")
        from_addr = "0x" + from_bytes[12:].hex()
        topic2 = topics[2]
        to_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(to_bytes) != 32 or to_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed to topic in ERC-20 Transfer log")
        to_addr = "0x" + to_bytes[12:].hex()
        if from_addr != target_from or to_addr != target_to:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 32:
            raise ValueError(f"unexpected ERC-20 Transfer data length: {len(data_bytes)}")
        (amount_wei,) = decode(["uint256"], data_bytes)
        return {
            "token": target_token,
            "from": from_addr,
            "to": to_addr,
            "amount_wei": int(amount_wei),
        }
    return None


def _check_signed_abi_word(word: bytes, *, byte_width: int, name: str) -> None:
    pad_len = 32 - byte_width
    sign_bit = word[pad_len] & 0x80
    expected_pad = (b"\xff" if sign_bit else b"\x00") * pad_len
    if word[:pad_len] != expected_pad:
        raise ValueError(f"non-canonical signed ABI padding in {name}")


def _check_unsigned_abi_word(word: bytes, *, byte_width: int, name: str) -> None:
    pad_len = 32 - byte_width
    if word[:pad_len] != b"\x00" * pad_len:
        raise ValueError(f"non-canonical unsigned ABI padding in {name}")


def extract_univ4_swap_event(
    logs: list[Any],
    *,
    expected_pool_manager_address: str,
    expected_pool_id: str,
    expected_sender: str,
) -> dict[str, Any] | None:
    """Decode canonical Uniswap v4 `PoolManager.Swap` log with strict topic and word validation."""
    target_mgr = normalize_address(expected_pool_manager_address)
    target_pool_id = expected_pool_id.lower()
    target_sender = normalize_address(expected_sender)
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_mgr or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != UNIV4_SWAP_TOPIC0:
            continue
        topic1 = topics[1]
        pool_id_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(pool_id_bytes) != 32:
            raise ValueError("malformed indexed poolId topic in UniV4 Swap log")
        pool_id = "0x" + pool_id_bytes.hex()
        if pool_id != target_pool_id:
            continue
        topic2 = topics[2]
        sender_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(sender_bytes) != 32 or sender_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed sender topic in UniV4 Swap log")
        sender = "0x" + sender_bytes[12:].hex()
        if sender != target_sender:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 192:
            raise ValueError(f"unexpected UniV4 Swap data length: {len(data_bytes)}")

        _check_signed_abi_word(data_bytes[0:32], byte_width=16, name="amount0")
        _check_signed_abi_word(data_bytes[32:64], byte_width=16, name="amount1")
        _check_unsigned_abi_word(data_bytes[64:96], byte_width=20, name="sqrtPriceX96")
        _check_unsigned_abi_word(data_bytes[96:128], byte_width=16, name="liquidity")
        _check_signed_abi_word(data_bytes[128:160], byte_width=3, name="tick")
        _check_unsigned_abi_word(data_bytes[160:192], byte_width=3, name="fee")

        amount0, amount1, sqrt_price_x96, liquidity, tick, fee = decode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            data_bytes,
        )
        amount0_i = int(amount0)
        amount1_i = int(amount1)
        sqrt_price_i = int(sqrt_price_x96)
        liquidity_i = int(liquidity)
        tick_i = int(tick)
        fee_i = int(fee)
        if not (
            _MIN_INT128 <= amount0_i <= _MAX_INT128 and _MIN_INT128 <= amount1_i <= _MAX_INT128
        ):
            raise ValueError("UniV4 Swap deltas out of int128 bounds")
        if not (_UNIV4_MIN_SQRT_PRICE <= sqrt_price_i <= _UNIV4_MAX_SQRT_PRICE):
            raise ValueError(f"UniV4 Swap sqrtPriceX96 out of bounds: {sqrt_price_i}")
        if fee_i > _UNIV4_MAX_LP_FEE:
            raise ValueError(f"UniV4 Swap fee exceeds MAX_LP_FEE: {fee_i}")
        return {
            "pool_id": pool_id,
            "sender": sender,
            "amount0": amount0_i,
            "amount1": amount1_i,
            "sqrt_price_x96": sqrt_price_i,
            "liquidity": liquidity_i,
            "tick": tick_i,
            "fee": fee_i,
            "pool_id_matches": True,
        }
    return None


def extract_univ3_swap_event(
    logs: list[Any],
    *,
    expected_pool_address: str,
    expected_sender: str,
    expected_recipient: str | None = None,
) -> dict[str, Any] | None:
    """Decode canonical Uniswap v3 `Swap(sender, recipient, amount0, amount1, ...)` log."""
    target_pool = normalize_address(expected_pool_address)
    target_sender = normalize_address(expected_sender)
    target_recipient = (
        target_sender if expected_recipient is None else normalize_address(expected_recipient)
    )
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_pool or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != UNIV3_SWAP_TOPIC0:
            continue
        topic1 = topics[1]
        sender_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(sender_bytes) != 32 or sender_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed sender topic in UniV3 Swap log")
        sender = "0x" + sender_bytes[12:].hex()
        if sender != target_sender:
            continue
        topic2 = topics[2]
        recip_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(recip_bytes) != 32 or recip_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed recipient topic in UniV3 Swap log")
        recipient = "0x" + recip_bytes[12:].hex()
        if recipient != target_recipient:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 160:
            raise ValueError(f"unexpected UniV3 Swap data length: {len(data_bytes)}")

        _check_unsigned_abi_word(data_bytes[64:96], byte_width=20, name="sqrtPriceX96")
        _check_unsigned_abi_word(data_bytes[96:128], byte_width=16, name="liquidity")
        _check_signed_abi_word(data_bytes[128:160], byte_width=3, name="tick")

        amount0, amount1, sqrt_price_x96, liquidity, tick = decode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            data_bytes,
        )
        sqrt_price_i = int(sqrt_price_x96)
        if not (_UNIV4_MIN_SQRT_PRICE <= sqrt_price_i <= _UNIV4_MAX_SQRT_PRICE):
            raise ValueError(f"UniV3 Swap sqrtPriceX96 out of bounds: {sqrt_price_i}")
        return {
            "pool": target_pool,
            "sender": sender,
            "recipient": recipient,
            "amount0": int(amount0),
            "amount1": int(amount1),
            "sqrt_price_x96": sqrt_price_i,
            "liquidity": int(liquidity),
            "tick": int(tick),
        }
    return None


def _assert_no_raw_tx_leak(report_bytes: bytes, raw_txs: tuple[str, ...]) -> None:
    lower_bytes = report_bytes.lower()
    for tx_hex in raw_txs:
        tx_norm = tx_hex.lower().encode("ascii")
        if tx_norm in lower_bytes or tx_norm[2:] in lower_bytes:
            raise RuntimeError("redaction invariant violated: raw signed tx hex found in report")


def _assert_no_floats(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        raise RuntimeError(f"pure-integer invariant violated: float at {path}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def assemble_drill_report(
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    fork_block_number: int,
    fork_block_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    state_block_number: int,
    target_block: int,
    next_base_fee_wei: int,
    reth_address: str,
    reth_code_sha256: str,
    reth_donor: str | None,
    executor_address: str,
    minipools: tuple[str, ...],
    reth_burn_wei: int,
    bribe_wei: int,
    policy: PbsBundlePolicy,
    admitted_scenario: dict[str, Any],
    negative_control_a: dict[str, Any],
    negative_control_b: dict[str, Any],
    negative_control_c: dict[str, Any] | None = None,
    negative_control_d: dict[str, Any] | None = None,
    executor: PbsExecutorMode = "inventory",
    hardfork: str = "cancun",
    synthetic_backrun_collateral_wei: int = 0,
    ekubo_core_address: str | None = None,
    ekubo_code_sha256: str = "",
    univ4_pool_manager_address: str | None = None,
    univ4_code_sha256: str = "",
    univ3_pool_address: str | None = None,
    univ3_pool_code_sha256: str = "",
    weth_address: str | None = None,
    weth_code_sha256: str = "",
    wsteth_address: str | None = None,
    wsteth_code_sha256: str = "",
    atomic_inputs: dict[str, Any] | None = None,
    builder_probes: tuple[BuilderProbeResult, ...] | None = None,
    redacted_raw_txs: tuple[str, ...] = (),
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Assemble deterministic `oasis.pbs-bundle-fork-drill.v1` report with SHA-256 hash."""
    if executor not in ALLOWED_EXECUTOR_MODES:
        raise ValueError(f"unsupported executor: {executor!r}")
    _require_int(
        synthetic_backrun_collateral_wei,
        "synthetic_backrun_collateral_wei",
        min_value=0,
    )
    is_atomic = executor in ATOMIC_EXECUTOR_MODES
    real_state_only = (synthetic_backrun_collateral_wei == 0) if is_atomic else False

    if is_atomic:
        admitted_passed = bool(
            admitted_scenario["pre_sim_validation"]["admitted"] is True
            and admitted_scenario["simulation_verdict"]["admitted"] is True
            and admitted_scenario["execution"]["status"] == 1
            and admitted_scenario["execution"]["coinbase_residual_wei"] == "0"
            and admitted_scenario["execution"]["zero_wei_coinbase_residual"] is True
            and admitted_scenario["execution"]["zero_inventory_start"] is True
            and admitted_scenario["execution"]["zero_reth_residual"] is True
            and admitted_scenario["execution"]["zero_wei_atomic_residual"] is True
            and admitted_scenario["execution"]["tokens_burned_event_verified"] is True
            and admitted_scenario["execution"]["swap_event_verified"] is True
        )
        if executor == SPLIT_EXECUTOR_MODE:
            split_exec = admitted_scenario["execution"]
            admitted_passed = bool(
                admitted_passed
                and split_exec.get("tokens_burned_event_count") == 1
                and split_exec.get("single_burn_verified") is True
                and split_exec.get("ekubo_swap_event_verified") is True
                and split_exec.get("univ4_swap_event_verified") is True
                and split_exec.get("zero_wei_residual") is True
            )
        elif executor == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
            v4v3_exec = admitted_scenario["execution"]
            admitted_passed = bool(
                admitted_passed
                and v4v3_exec.get("tokens_burned_event_count") == 1
                and v4v3_exec.get("single_burn_verified") is True
                and v4v3_exec.get("univ4_swap_event_verified") is True
                and v4v3_exec.get("univ3_swap_event_verified") is True
                and v4v3_exec.get("zero_wei_residual") is True
            )
        elif executor == TRI_SPLIT_EXECUTOR_MODE:
            tri_exec = admitted_scenario["execution"]
            admitted_passed = bool(
                admitted_passed
                and tri_exec.get("tokens_burned_event_count") == 1
                and tri_exec.get("single_burn_verified") is True
                and tri_exec.get("ekubo_swap_event_verified") is True
                and tri_exec.get("univ4_swap_event_verified") is True
                and tri_exec.get("univ3_swap_event_verified") is True
                and tri_exec.get("tri_venue_swap_events_verified") is True
                and tri_exec.get("zero_wei_residual") is True
            )
        elif executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
            twohop_exec = admitted_scenario["execution"]
            admitted_passed = bool(
                admitted_passed
                and twohop_exec.get("tokens_burned_event_count") == 1
                and twohop_exec.get("single_burn_verified") is True
                and twohop_exec.get("ekubo_swap_event_verified") is True
                and twohop_exec.get("univ4_swap_event_verified") is True
                and twohop_exec.get("wsteth_transfer_event_verified") is True
                and twohop_exec.get("wsteth_conservation_verified") is True
                and twohop_exec.get("zero_wsteth_residual") is True
                and twohop_exec.get("zero_wei_residual") is True
            )
    else:
        admitted_passed = bool(
            admitted_scenario["pre_sim_validation"]["admitted"] is True
            and admitted_scenario["simulation_verdict"]["admitted"] is True
            and admitted_scenario["execution"]["status"] == 1
            and admitted_scenario["execution"]["coinbase_residual_wei"] == "0"
            and admitted_scenario["execution"]["zero_wei_coinbase_residual"] is True
            and admitted_scenario["execution"]["sentinel_preserved"] is True
        )

    neg_a_blocked = bool(
        negative_control_a["validation"]["admitted"] is False
        and "fee_cap_exceeds_multiplier" in negative_control_a["validation"]["rejection_reasons"]
        and negative_control_a["executed_on_fork"] is False
        and negative_control_a["blocked_before_simulation"] is True
    )
    neg_b_rejected = bool(
        negative_control_b["execution"]["status"] == 0
        and negative_control_b["execution"]["coinbase_diff_wei"] == "0"
        and negative_control_b["simulation_verdict"]["admitted"] is False
        and "tx_reverted" in negative_control_b["simulation_verdict"]["rejection_reasons"]
        and negative_control_b["execution"]["executor_reth_unchanged"] is True
        and negative_control_b["execution"]["executor_eth_unchanged"] is True
        and (
            executor != WSTETH_TWO_HOP_EXECUTOR_MODE
            or negative_control_b["execution"].get("executor_wsteth_unchanged") is True
        )
    )
    neg_c_blocked: bool | None = None
    if negative_control_c is not None:
        neg_c_blocked = bool(
            negative_control_c["validation"]["admitted"] is False
            and "bribe_exceeds_cap" in negative_control_c["validation"]["rejection_reasons"]
            and negative_control_c["executed_on_fork"] is False
            and negative_control_c["blocked_before_simulation"] is True
            and (
                executor != WSTETH_TWO_HOP_EXECUTOR_MODE
                or negative_control_c.get("onchain_bribe_cap_revert_verified") is True
            )
        )
    elif executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        neg_c_blocked = False

    neg_d_rejected: bool | None = None
    if negative_control_d is not None:
        neg_d_rejected = bool(
            negative_control_d["execution"]["status"] == 0
            and negative_control_d["execution"]["coinbase_diff_wei"] == "0"
            and negative_control_d["simulation_verdict"]["admitted"] is False
            and "tx_reverted" in negative_control_d["simulation_verdict"]["rejection_reasons"]
            and negative_control_d["execution"]["executor_reth_unchanged"] is True
            and negative_control_d["execution"]["executor_eth_unchanged"] is True
            and negative_control_d["execution"].get("executor_wsteth_unchanged") is True
        )
    elif executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        neg_d_rejected = False

    all_passed = (
        admitted_passed
        and neg_a_blocked
        and neg_b_rejected
        and (True if neg_c_blocked is None else neg_c_blocked)
        and (True if neg_d_rejected is None else neg_d_rejected)
    )

    fork_provenance: dict[str, Any] = {
        "fork_url": redact_url_for_log(fork_url),
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash.lower(),
        "fork_block_timestamp": fork_block_timestamp,
        "fork_base_fee_wei": str(fork_base_fee_wei),
        "state_block_number": state_block_number,
        "target_block": target_block,
        "next_base_fee_wei": str(next_base_fee_wei),
        "real_state_only": real_state_only,
        "synthetic_backrun_collateral_wei": str(synthetic_backrun_collateral_wei),
        "reth_address": normalize_address(reth_address),
        "reth_code_sha256": reth_code_sha256,
        "reth_donor": normalize_address(reth_donor) if reth_donor is not None else None,
        "executor_address": normalize_address(executor_address),
    }
    if is_atomic:
        fork_provenance["ekubo_core_address"] = (
            normalize_address(ekubo_core_address)
            if ekubo_core_address is not None
            else EKUBO_CORE_ADDRESS
        )
        fork_provenance["ekubo_code_sha256"] = ekubo_code_sha256
        fork_provenance["univ4_pool_manager_address"] = (
            normalize_address(univ4_pool_manager_address)
            if univ4_pool_manager_address is not None
            else UNIV4_POOL_MANAGER_ADDRESS
        )
        fork_provenance["univ4_code_sha256"] = univ4_code_sha256
    if executor in _UNIV3_LEG_EXECUTORS:
        fork_provenance["univ3_pool_address"] = (
            normalize_address(univ3_pool_address)
            if univ3_pool_address is not None
            else UNIV3_100_POOL_ADDRESS
        )
        fork_provenance["univ3_pool_code_sha256"] = univ3_pool_code_sha256
        fork_provenance["weth_address"] = (
            normalize_address(weth_address) if weth_address is not None else WETH_ADDRESS
        )
        fork_provenance["weth_code_sha256"] = weth_code_sha256
    if executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        fork_provenance["wsteth_address"] = (
            normalize_address(wsteth_address) if wsteth_address is not None else WSTETH_ADDRESS
        )
        fork_provenance["wsteth_code_sha256"] = wsteth_code_sha256

    drill_inputs: dict[str, Any] = {
        "executor": executor,
        "minipools": list(minipools),
        "minipool_count": len(minipools),
        "bribe_wei": str(bribe_wei),
        "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
    }
    if is_atomic:
        if atomic_inputs is not None:
            drill_inputs.update(atomic_inputs)
    else:
        drill_inputs["reth_burn_wei"] = str(reth_burn_wei)

    scenarios: dict[str, Any] = {
        "admitted_pbs_bundle": admitted_scenario,
        "negative_control_a_bid_explosion": negative_control_a,
        "negative_control_b_zero_revert": negative_control_b,
    }
    if negative_control_c is not None:
        scenarios["negative_control_c_bribe_cap"] = negative_control_c
    if negative_control_d is not None:
        scenarios["negative_control_d_max_eth_owed_revert"] = negative_control_d

    summary: dict[str, Any] = {
        "admitted_scenario_passed": admitted_passed,
        "negative_control_a_blocked": neg_a_blocked,
        "negative_control_b_rejected": neg_b_rejected,
        "zero_wei_coinbase_residual": admitted_scenario["execution"]["coinbase_residual_wei"]
        == "0",
        "zero_wei_revert_coinbase_paid": negative_control_b["execution"]["coinbase_diff_wei"]
        == "0",
        "raw_signed_tx_redacted": True,
        "all_invariants_passed": all_passed,
        "all_scenarios_passed": all_passed,
    }
    if neg_c_blocked is not None:
        summary["negative_control_c_blocked"] = neg_c_blocked
    if neg_d_rejected is not None:
        summary["negative_control_d_rejected"] = neg_d_rejected
    if is_atomic:
        summary["zero_inventory_atomic_start"] = bool(
            admitted_scenario["execution"]["zero_inventory_start"]
        )
        summary["zero_wei_atomic_residual"] = bool(
            admitted_scenario["execution"]["zero_wei_atomic_residual"]
        )
    if executor == SPLIT_EXECUTOR_MODE:
        split_exec_summary = admitted_scenario["execution"]
        summary["single_burn_verified"] = bool(
            split_exec_summary.get("tokens_burned_event_count") == 1
            and split_exec_summary.get("single_burn_verified") is True
        )
        summary["dual_venue_swap_events_verified"] = bool(
            split_exec_summary.get("ekubo_swap_event_verified") is True
            and split_exec_summary.get("univ4_swap_event_verified") is True
        )
    elif executor == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
        v4v3_exec_summary = admitted_scenario["execution"]
        summary["single_burn_verified"] = bool(
            v4v3_exec_summary.get("tokens_burned_event_count") == 1
            and v4v3_exec_summary.get("single_burn_verified") is True
        )
        summary["dual_venue_swap_events_verified"] = bool(
            v4v3_exec_summary.get("univ4_swap_event_verified") is True
            and v4v3_exec_summary.get("univ3_swap_event_verified") is True
        )
    elif executor == TRI_SPLIT_EXECUTOR_MODE:
        tri_exec_summary = admitted_scenario["execution"]
        summary["single_burn_verified"] = bool(
            tri_exec_summary.get("tokens_burned_event_count") == 1
            and tri_exec_summary.get("single_burn_verified") is True
        )
        summary["tri_venue_swap_events_verified"] = bool(
            tri_exec_summary.get("ekubo_swap_event_verified") is True
            and tri_exec_summary.get("univ4_swap_event_verified") is True
            and tri_exec_summary.get("univ3_swap_event_verified") is True
            and tri_exec_summary.get("tri_venue_swap_events_verified") is True
        )
    elif executor == WSTETH_TWO_HOP_EXECUTOR_MODE:
        twohop_summary = admitted_scenario["execution"]
        summary["single_burn_verified"] = bool(
            twohop_summary.get("tokens_burned_event_count") == 1
            and twohop_summary.get("single_burn_verified") is True
        )
        summary["wsteth_transfer_event_verified"] = bool(
            twohop_summary.get("wsteth_transfer_event_verified") is True
        )
        summary["wsteth_conservation_verified"] = bool(
            twohop_summary.get("wsteth_conservation_verified") is True
        )
        summary["zero_wsteth_residual"] = bool(twohop_summary.get("zero_wsteth_residual") is True)
        summary["two_hop_swap_events_verified"] = bool(
            twohop_summary.get("ekubo_swap_event_verified") is True
            and twohop_summary.get("univ4_swap_event_verified") is True
            and twohop_summary.get("wsteth_transfer_event_verified") is True
            and twohop_summary.get("wsteth_conservation_verified") is True
        )

    report: dict[str, Any] = {
        "schema": _SCHEMA,
        "executor": executor,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "real_state_only": real_state_only,
        "synthetic_backrun_collateral_wei": str(synthetic_backrun_collateral_wei),
        "retrieved_at": retrieved_at or datetime.now(UTC).isoformat(),
        "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
        "hardfork": hardfork,
        "anvil_backend": anvil_backend,
        "fork_provenance": fork_provenance,
        "drill_inputs": drill_inputs,
        "policy": {
            "max_bribe_wei": str(policy.max_bribe_wei),
            "max_bribe_share_of_gross_bps": policy.max_bribe_share_of_gross_bps,
            "max_priority_fee_wei": str(policy.max_priority_fee_wei),
            "max_base_fee_multiplier_bps": policy.max_base_fee_multiplier_bps,
            "max_slot_window_s": policy.max_slot_window_s,
            "allow_reverting_txs": policy.allow_reverting_txs,
        },
        "builder_catalog": [asdict(ep) for ep in DEFAULT_PBS_BUILDER_CATALOG],
        "builder_probes": None if builder_probes is None else [asdict(p) for p in builder_probes],
        "scenarios": scenarios,
        "summary": summary,
    }
    _assert_no_floats(report)
    canonical_body = canonical_json(report)
    _assert_no_raw_tx_leak(canonical_body, redacted_raw_txs)
    report["report_sha256"] = sha256_hex(canonical_body)
    return report


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _rpc_request(w3: Web3, method: str, params: list[Any]) -> Any:
    resp = w3.provider.make_request(RPCEndpoint(method), params)
    if isinstance(resp, dict) and resp.get("error") is not None:
        raise RuntimeError(f"Anvil JSON-RPC {method} failed: {resp['error']!r}")
    if not isinstance(resp, dict) or "result" not in resp:
        raise RuntimeError(f"malformed Anvil JSON-RPC response for {method}: {resp!r}")
    return resp["result"]


def _verify_eth_call_reverts_with_selector(
    w3: Web3,
    *,
    from_cs: str,
    to_cs: str,
    calldata: str,
    expected_selector: str,
) -> tuple[bool, str]:
    """Run read-only `eth_call` and verify it reverts with the expected 4-byte error selector."""
    resp = w3.provider.make_request(
        RPCEndpoint("eth_call"),
        [{"from": from_cs, "to": to_cs, "data": calldata}, "latest"],
    )
    if not isinstance(resp, dict) or resp.get("error") is None:
        return False, ""
    err = resp["error"]
    raw_data: Any = err.get("data") if isinstance(err, dict) else None
    if isinstance(raw_data, dict):
        raw_data = raw_data.get("data")
    if isinstance(raw_data, str) and raw_data.lower().startswith("0x") and len(raw_data) >= 10:
        observed_selector = raw_data[:10].lower()
        return observed_selector == expected_selector.lower(), observed_selector
    return False, ""


def _assert_loopback_w3_provider(w3: Web3) -> None:
    """Fail closed unless `w3` connects strictly to a local loopback Anvil RPC."""
    endpoint = str(getattr(w3.provider, "endpoint_uri", "") or "").strip()
    if not (endpoint.startswith("http://127.0.0.1:") or endpoint.startswith("http://localhost:")):
        raise ValueError(
            "synthetic collateral funding via anvil_setBalance is permitted ONLY on a local "
            "loopback Anvil RPC (127.0.0.1 / localhost)"
        )


def _sign_eip1559_tx(
    account: Any,
    *,
    chain_id: int,
    nonce: int,
    to_address: str | None,
    data: str,
    gas_limit: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int,
    access_list: list[dict[str, Any]] | None = None,
) -> tuple[bytes, str]:
    tx: dict[str, Any] = {
        "type": 2,
        "chainId": chain_id,
        "nonce": nonce,
        "data": data,
        "gas": gas_limit,
        "maxFeePerGas": max_fee_per_gas_wei,
        "maxPriorityFeePerGas": max_priority_fee_per_gas_wei,
    }
    if to_address is not None:
        tx["to"] = to_address
    if access_list:
        tx["accessList"] = access_list
    signed = account.sign_transaction(tx)
    raw_bytes = bytes(signed.raw_transaction)
    return raw_bytes, "0x" + raw_bytes.hex()


def _send_setup_tx(w3: Web3, account: Any, tx_dict: dict[str, Any]) -> TxReceipt:
    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0))
    max_fee = max(base_fee * 2 + 1_000_000_000, 2_000_000_000)
    raw_bytes, _ = _sign_eip1559_tx(
        account,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=w3.eth.get_transaction_count(account.address),
        to_address=tx_dict.get("to"),
        data=tx_dict["data"],
        gas_limit=int(tx_dict.get("gas", 5_000_000)),
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
    )
    tx_hash = w3.eth.send_raw_transaction(raw_bytes)
    return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)


def _deploy_executor(
    w3: Web3,
    owner: Any,
    abi: list[dict[str, Any]],
    bytecode: str,
    *,
    reth_address: str,
    guardian_address: str,
    treasury_address: str,
    revenue_sink_address: str,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(
        Web3.to_checksum_address(reth_address),
        Web3.to_checksum_address(owner.address),
        Web3.to_checksum_address(guardian_address),
        Web3.to_checksum_address(treasury_address),
        Web3.to_checksum_address(revenue_sink_address),
    ).build_transaction(
        {
            "chainId": ETHEREUM_MAINNET_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(owner.address),
            "gas": 5_000_000,
        }
    )
    receipt = _send_setup_tx(w3, owner, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"OasisInventoryBurnExecutor deployment failed: {receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _deploy_atomic_executor(
    w3: Web3,
    owner: Any,
    abi: list[dict[str, Any]],
    bytecode: str,
    *,
    reth_address: str,
    ekubo_core_address: str,
    univ4_pool_manager_address: str,
    guardian_address: str,
    treasury_address: str,
    revenue_sink_address: str,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(
        Web3.to_checksum_address(reth_address),
        Web3.to_checksum_address(ekubo_core_address),
        Web3.to_checksum_address(univ4_pool_manager_address),
        Web3.to_checksum_address(owner.address),
        Web3.to_checksum_address(guardian_address),
        Web3.to_checksum_address(treasury_address),
        Web3.to_checksum_address(revenue_sink_address),
    ).build_transaction(
        {
            "chainId": ETHEREUM_MAINNET_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(owner.address),
            "gas": 5_000_000,
        }
    )
    receipt = _send_setup_tx(w3, owner, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"OasisAtomicRethBurnExecutor deployment failed: {receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_setup_fn(w3: Web3, account: Any, contract_fn: Any, *, gas: int = 2_000_000) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": ETHEREUM_MAINNET_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gas": gas,
        }
    )
    receipt = _send_setup_tx(w3, account, tx_data)
    if receipt["status"] != 1:
        raise RuntimeError(f"setup transaction reverted: tx={receipt['transactionHash'].hex()}")
    return receipt


def _select_reth_donor(
    reth_contract: Any,
    *,
    explicit_donor: str | None,
    amount_wei: int,
) -> str:
    candidates = (explicit_donor,) if explicit_donor is not None else DEFAULT_RETH_DONOR_CANDIDATES
    checked: list[str] = []
    for candidate in candidates:
        donor_cs = Web3.to_checksum_address(normalize_address(candidate))
        bal = int(reth_contract.functions.balanceOf(donor_cs).call())
        checked.append(f"{donor_cs}={bal}")
        if bal >= amount_wei:
            return donor_cs
    raise RuntimeError(
        f"no rETH donor holds >= {amount_wei} wei on fork (checked: {', '.join(checked)})"
    )


def _fund_executor_reth_via_impersonation(
    w3: Web3,
    *,
    reth_contract: Any,
    donor_address: str | None,
    executor_address: str,
    amount_wei: int,
) -> str:
    donor_cs = _select_reth_donor(
        reth_contract,
        explicit_donor=donor_address,
        amount_wei=amount_wei,
    )
    executor_cs = Web3.to_checksum_address(executor_address)
    _rpc_request(w3, "anvil_setBalance", [donor_cs, hex(10 * 10**18)])
    _rpc_request(w3, "anvil_impersonateAccount", [donor_cs])
    try:
        latest_block = w3.eth.get_block("latest")
        base_fee = int(latest_block.get("baseFeePerGas", 0))
        tx = reth_contract.functions.transfer(executor_cs, amount_wei).build_transaction(
            {
                "from": donor_cs,
                "gas": 250_000,
                "maxFeePerGas": max(base_fee * 2 + 1_000_000_000, 2_000_000_000),
                "maxPriorityFeePerGas": 0,
            }
        )
        tx_hash = w3.eth.send_transaction(tx)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
        if receipt["status"] != 1:
            raise RuntimeError("impersonated rETH funding transfer reverted")
    finally:
        _rpc_request(w3, "anvil_stopImpersonatingAccount", [donor_cs])
    return donor_cs


def _build_optimal_access_list(
    w3: Web3,
    *,
    sender_cs: str,
    target_cs: str,
    calldata: str,
    coinbase_cs: str,
) -> list[dict[str, Any]]:
    res = _rpc_request(
        w3,
        "eth_createAccessList",
        [{"from": sender_cs, "to": target_cs, "data": calldata}],
    )
    raw_list = res.get("accessList") if isinstance(res, dict) else []
    if not isinstance(raw_list, list):
        return []
    return filter_optimal_access_list(
        raw_list,
        warm_addresses={sender_cs, target_cs, coinbase_cs},
    )


def _encode_calldata(contract_fn: Any) -> str:
    encoded = contract_fn._encode_transaction_data()
    if isinstance(encoded, bytes):
        return "0x" + encoded.hex()
    return str(encoded)


def _receipt_tx_hash_hex(receipt: TxReceipt) -> str:
    raw = receipt["transactionHash"]
    return raw.lower() if isinstance(raw, str) else ("0x" + bytes(raw).hex())


def _build_atomic_contract_fn(
    executor_contract: Any,
    *,
    executor_mode: AtomicExecutorMode,
    deadline: int,
    reth_cs: str,
    checksum_minipools: Sequence[str],
    bribe_wei: int,
    min_reth_out_wei: int,
    min_net_eth_wei: int,
    pool_config_bytes: bytes,
    sqrt_ratio_limit: int,
    eth_swap_in_wei: int,
    skip_ahead: int,
    univ4_fee: int,
    univ4_tick_spacing: int,
    univ4_amount_specified: int,
    univ4_sqrt_price_limit_x96: int,
    univ3_pool_cs: str = "",
    univ3_reth_out_wei: int = 0,
    univ3_sqrt_price_limit_x96: int = 0,
    max_univ3_weth_in_wei: int = 0,
    wsteth_cs: str = "",
    twohop_ekubo_pool_config_bytes: bytes = b"",
    twohop_univ4_fee: int = 0,
    twohop_univ4_tick_spacing: int = 0,
    twohop_reth_out_wei: int = 0,
    twohop_max_eth_owed_wei: int = 0,
) -> Any:
    minipools_list = list(checksum_minipools)
    if executor_mode == "atomic_ekubo":
        ekubo_params = (
            deadline,
            pool_config_bytes,
            sqrt_ratio_limit,
            eth_swap_in_wei,
            skip_ahead,
            min_reth_out_wei,
            bribe_wei,
            min_net_eth_wei,
            minipools_list,
        )
        return executor_contract.functions.executeAtomicBurnEkubo(ekubo_params)
    if executor_mode == WSTETH_TWO_HOP_EXECUTOR_MODE:
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            twohop_univ4_fee,
            twohop_univ4_tick_spacing,
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        twohop_params = (
            deadline,
            twohop_ekubo_pool_config_bytes,
            sqrt_ratio_limit,
            skip_ahead,
            twohop_pool_key,
            twohop_reth_out_wei,
            univ4_sqrt_price_limit_x96,
            twohop_max_eth_owed_wei,
            min_reth_out_wei,
            bribe_wei,
            min_net_eth_wei,
            minipools_list,
        )
        return executor_contract.functions.executeAtomicBurnWstethTwoHop(twohop_params)
    pool_key = (
        Web3.to_checksum_address(_ZERO_ADDRESS),
        reth_cs,
        univ4_fee,
        univ4_tick_spacing,
        Web3.to_checksum_address(_ZERO_ADDRESS),
    )
    if executor_mode == SPLIT_EXECUTOR_MODE:
        split_params = (
            deadline,
            pool_config_bytes,
            sqrt_ratio_limit,
            eth_swap_in_wei,
            skip_ahead,
            pool_key,
            univ4_amount_specified,
            univ4_sqrt_price_limit_x96,
            min_reth_out_wei,
            bribe_wei,
            min_net_eth_wei,
            minipools_list,
        )
        return executor_contract.functions.executeAtomicBurnEkuboUniV4Split(split_params)
    if executor_mode == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
        v4v3_split_params = (
            deadline,
            pool_key,
            univ4_amount_specified,
            univ4_sqrt_price_limit_x96,
            univ3_pool_cs,
            univ3_reth_out_wei,
            univ3_sqrt_price_limit_x96,
            max_univ3_weth_in_wei,
            min_reth_out_wei,
            bribe_wei,
            min_net_eth_wei,
            minipools_list,
        )
        return executor_contract.functions.executeAtomicBurnUniV4UniV3Split(v4v3_split_params)
    if executor_mode == TRI_SPLIT_EXECUTOR_MODE:
        tri_split_params = (
            deadline,
            pool_config_bytes,
            sqrt_ratio_limit,
            eth_swap_in_wei,
            skip_ahead,
            pool_key,
            univ4_amount_specified,
            univ4_sqrt_price_limit_x96,
            univ3_pool_cs,
            univ3_reth_out_wei,
            univ3_sqrt_price_limit_x96,
            max_univ3_weth_in_wei,
            min_reth_out_wei,
            bribe_wei,
            min_net_eth_wei,
            minipools_list,
        )
        return executor_contract.functions.executeAtomicBurnTriSplit(tri_split_params)
    univ4_params = (
        deadline,
        pool_key,
        univ4_amount_specified,
        univ4_sqrt_price_limit_x96,
        min_reth_out_wei,
        bribe_wei,
        min_net_eth_wei,
        minipools_list,
    )
    return executor_contract.functions.executeAtomicBurnUniV4(univ4_params)


def run_pbs_bundle_drill_on_w3(
    w3: Web3,
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    executor: PbsExecutorMode = "inventory",
    hardfork: str | None = None,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    ekubo_core_address: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager_address: str = UNIV4_POOL_MANAGER_ADDRESS,
    reth_donor: str | None = None,
    minipools: tuple[str, ...] | None = None,
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int | None = None,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    eth_swap_in_wei: int | None = None,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int | None = None,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int | None = None,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int | None = None,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int | None = None,
    twohop_max_eth_owed_wei: int | None = None,
    fund_reth_collateral_wei: int | None = None,
    min_reth_out_wei: int = 1,
    min_net_eth_wei: int = 1,
    policy: PbsBundlePolicy | None = None,
    use_access_list: bool = True,
    builder_probes: tuple[BuilderProbeResult, ...] | None = None,
) -> dict[str, Any]:
    """Rehearse all canonical PBS bundle scenarios against an already-running Anvil fork."""
    validated = validate_drill_params(
        executor=executor,
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=1,
        minipools=minipools,
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        executor_reth_funding_wei=executor_reth_funding_wei,
        executor_eth_funding_wei=executor_eth_funding_wei,
        eth_swap_in_wei=eth_swap_in_wei,
        pool_config=pool_config,
        sqrt_ratio_limit=sqrt_ratio_limit,
        skip_ahead=skip_ahead,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ4_amount_specified=univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        univ3_pool=univ3_pool,
        weth_address=weth_address,
        univ3_reth_out_wei=univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=max_univ3_weth_in_wei,
        wsteth_address=wsteth_address,
        twohop_ekubo_pool_config=twohop_ekubo_pool_config,
        twohop_univ4_fee=twohop_univ4_fee,
        twohop_univ4_tick_spacing=twohop_univ4_tick_spacing,
        twohop_reth_out_wei=twohop_reth_out_wei,
        twohop_max_eth_owed_wei=twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        min_reth_out_wei=min_reth_out_wei,
        min_net_eth_wei=min_net_eth_wei,
        max_bribe_wei=policy.max_bribe_wei if policy is not None else None,
        max_bribe_share_bps=(policy.max_bribe_share_of_gross_bps if policy is not None else None),
        startup_timeout_s=1,
    )
    resolved_executor: PbsExecutorMode = validated["executor"]
    resolved_hardfork: str = validated["hardfork"]
    resolved_minipools: tuple[str, ...] = validated["minipools"]
    resolved_bribe_wei: int = validated["bribe_wei"]
    synthetic_collateral_wei: int = validated["fund_reth_collateral_wei"]
    active_policy: PbsBundlePolicy = policy if policy is not None else validated["policy"]
    is_atomic = resolved_executor in ATOMIC_EXECUTOR_MODES
    is_twohop = resolved_executor == WSTETH_TWO_HOP_EXECUTOR_MODE

    chain_id = int(w3.eth.chain_id)
    if chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        raise RuntimeError(f"expected Ethereum mainnet chain_id=1 on fork, got {chain_id}")

    fork_block = w3.eth.get_block("latest")
    fork_block_number = int(fork_block["number"])
    fork_block_hash_raw = fork_block["hash"]
    fork_block_hash = (
        fork_block_hash_raw
        if isinstance(fork_block_hash_raw, str)
        else ("0x" + bytes(fork_block_hash_raw).hex())
    )
    fork_block_timestamp = int(fork_block["timestamp"])
    fork_base_fee_wei = int(fork_block.get("baseFeePerGas", 0))

    reth_cs = Web3.to_checksum_address(normalize_address(reth_address))
    reth_code = bytes(w3.eth.get_code(reth_cs))
    if not reth_code:
        raise RuntimeError(f"rETH target {reth_cs} has empty runtime bytecode on fork")
    reth_code_sha256 = sha256_hex(reth_code)

    ekubo_cs = Web3.to_checksum_address(normalize_address(ekubo_core_address))
    univ4_cs = Web3.to_checksum_address(normalize_address(univ4_pool_manager_address))
    univ3_pool_cs = Web3.to_checksum_address(validated["univ3_pool"])
    weth_cs = Web3.to_checksum_address(validated["weth_address"])
    wsteth_cs = Web3.to_checksum_address(validated["wsteth_address"])
    ekubo_code_sha256 = ""
    univ4_code_sha256 = ""
    univ3_pool_code_sha256 = ""
    weth_code_sha256 = ""
    wsteth_code_sha256 = ""
    if is_atomic:
        ekubo_code = bytes(w3.eth.get_code(ekubo_cs))
        if resolved_executor in _EKUBO_LEG_EXECUTORS and not ekubo_code:
            raise RuntimeError(f"Ekubo Core target {ekubo_cs} has empty runtime bytecode on fork")
        ekubo_code_sha256 = sha256_hex(ekubo_code) if ekubo_code else ""
        univ4_code = bytes(w3.eth.get_code(univ4_cs))
        if resolved_executor in _UNIV4_LEG_EXECUTORS and not univ4_code:
            raise RuntimeError(
                f"Uniswap v4 PoolManager target {univ4_cs} has empty runtime bytecode on fork"
            )
        univ4_code_sha256 = sha256_hex(univ4_code) if univ4_code else ""
        if resolved_executor in _UNIV3_LEG_EXECUTORS:
            univ3_pool_code = bytes(w3.eth.get_code(univ3_pool_cs))
            if not univ3_pool_code:
                raise RuntimeError(
                    f"Uniswap v3 pool target {univ3_pool_cs} has empty runtime bytecode on fork"
                )
            univ3_pool_code_sha256 = sha256_hex(univ3_pool_code)
            weth_code = bytes(w3.eth.get_code(weth_cs))
            if not weth_code:
                raise RuntimeError(f"WETH target {weth_cs} has empty runtime bytecode on fork")
            weth_code_sha256 = sha256_hex(weth_code)
        if is_twohop:
            if int(normalize_address(wsteth_cs), 16) >= int(normalize_address(reth_cs), 16):
                raise ValueError("wsteth_address must be strictly less than reth_address for UniV4")
            wsteth_code = bytes(w3.eth.get_code(wsteth_cs))
            if not wsteth_code:
                raise RuntimeError(f"wstETH target {wsteth_cs} has empty runtime bytecode on fork")
            wsteth_code_sha256 = sha256_hex(wsteth_code)

    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )

    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    coinbase_acct = Account.create()
    if (
        len(
            {
                normalize_address(a.address)
                for a in (owner, operator, guardian, treasury, revenue_sink, coinbase_acct)
            }
        )
        != 6
    ):
        raise RuntimeError("ephemeral drill accounts must be strictly distinct")

    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * 10**18)])
    _rpc_request(w3, "anvil_setBalance", [operator.address, hex(100 * 10**18)])
    coinbase_cs = Web3.to_checksum_address(coinbase_acct.address)
    _rpc_request(w3, "anvil_setCoinbase", [coinbase_cs])
    _rpc_request(w3, "anvil_setBalance", [coinbase_cs, hex(10 * 10**18)])

    if is_atomic and synthetic_collateral_wei > 0:
        _assert_loopback_w3_provider(w3)
        reth_eth_before = int(w3.eth.get_balance(reth_cs))
        target_reth_eth = reth_eth_before + synthetic_collateral_wei
        _rpc_request(w3, "anvil_setBalance", [reth_cs, hex(target_reth_eth)])
        if int(w3.eth.get_balance(reth_cs)) != target_reth_eth:
            raise RuntimeError("anvil_setBalance failed to seed synthetic rETH collateral")

    checksum_minipools = [Web3.to_checksum_address(mp) for mp in resolved_minipools]
    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_MINIMAL_ABI)
    wsteth_contract = (
        w3.eth.contract(address=wsteth_cs, abi=_RETH_MINIMAL_ABI) if is_twohop else None
    )

    chosen_donor: str | None = None
    min_dust_sentinel_wei = 0
    if is_atomic:
        atomic_abi, atomic_bin = load_atomic_executor_artifact(
            resolved_artifacts,
            require_split=resolved_executor == SPLIT_EXECUTOR_MODE,
            require_v4v3_split=resolved_executor == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE,
            require_tri_split=resolved_executor == TRI_SPLIT_EXECUTOR_MODE,
            require_wsteth_two_hop=is_twohop,
        )
        exec_contract = _deploy_atomic_executor(
            w3,
            owner,
            atomic_abi,
            atomic_bin,
            reth_address=reth_cs,
            ekubo_core_address=ekubo_cs,
            univ4_pool_manager_address=univ4_cs,
            guardian_address=guardian.address,
            treasury_address=treasury.address,
            revenue_sink_address=revenue_sink.address,
        )
    else:
        exec_abi, exec_bin = load_executor_artifact(resolved_artifacts)
        exec_contract = _deploy_executor(
            w3,
            owner,
            exec_abi,
            exec_bin,
            reth_address=reth_cs,
            guardian_address=guardian.address,
            treasury_address=treasury.address,
            revenue_sink_address=revenue_sink.address,
        )

    _call_setup_fn(w3, owner, exec_contract.functions.setOperator(operator.address, True))
    for mp in checksum_minipools:
        _call_setup_fn(w3, owner, exec_contract.functions.setApprovedMinipool(mp, True))
    if resolved_executor in _UNIV3_LEG_EXECUTORS:
        _call_setup_fn(
            w3,
            owner,
            exec_contract.functions.setApprovedUniV3Pool(univ3_pool_cs, weth_cs),
        )
    if is_twohop:
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            validated["twohop_univ4_fee"],
            validated["twohop_univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        _call_setup_fn(
            w3,
            owner,
            exec_contract.functions.setApprovedEkuboTwoHopPool(
                wsteth_cs,
                validated["twohop_ekubo_pool_config"],
                True,
            ),
        )
        _call_setup_fn(
            w3,
            owner,
            exec_contract.functions.setApprovedUniV4Pool(twohop_pool_key, True),
        )

    default_max_bribe = int(exec_contract.functions.maxBribeWei().call())
    if is_twohop:
        target_contract_bribe_cap = max(active_policy.max_bribe_wei, resolved_bribe_wei)
        if target_contract_bribe_cap <= _MAX_UINT64 and (
            target_contract_bribe_cap != default_max_bribe
        ):
            _call_setup_fn(
                w3,
                owner,
                exec_contract.functions.setMaxBribeWei(target_contract_bribe_cap),
            )
    elif resolved_bribe_wei > default_max_bribe:
        _call_setup_fn(w3, owner, exec_contract.functions.setMaxBribeWei(resolved_bribe_wei))

    if is_atomic:
        # ZERO-INVENTORY invariant: never seed ETH, rETH, or wstETH into `exec_contract`.
        pre_eth = int(w3.eth.get_balance(exec_contract.address))
        pre_reth = int(reth_contract.functions.balanceOf(exec_contract.address).call())
        pre_wsteth = (
            int(wsteth_contract.functions.balanceOf(exec_contract.address).call())
            if wsteth_contract is not None
            else 0
        )
        if pre_eth != 0 or pre_reth != 0 or pre_wsteth != 0:
            raise RuntimeError(
                f"atomic executor must start with 0 wei ETH, rETH, and wstETH; "
                f"got eth={pre_eth}, reth={pre_reth}, wsteth={pre_wsteth}"
            )
    else:
        chosen_donor = _fund_executor_reth_via_impersonation(
            w3,
            reth_contract=reth_contract,
            donor_address=reth_donor,
            executor_address=exec_contract.address,
            amount_wei=executor_reth_funding_wei,
        )
        _rpc_request(w3, "anvil_setBalance", [exec_contract.address, hex(executor_eth_funding_wei)])
        min_dust_sentinel_wei = int(exec_contract.functions.minDustSentinelWei().call())

    # Capture canonical parent snapshot shared by all 4 drill scenarios.
    snapshot_1 = _rpc_request(w3, "evm_snapshot", [])
    state_block = w3.eth.get_block("latest")
    state_block_number = int(state_block["number"])
    target_block = state_block_number + 1
    state_timestamp = int(state_block["timestamp"])
    next_base_fee_wei = predict_next_base_fee_wei(
        int(state_block.get("baseFeePerGas", 0)),
        int(state_block["gasUsed"]),
        int(state_block["gasLimit"]),
    )
    if next_base_fee_wei <= 0:
        raise RuntimeError("fork next_base_fee_wei must be positive under EIP-1559")

    admitted_max_fee_wei = max(
        next_base_fee_wei,
        (next_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // 10_000,
    )
    builder_targets = tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG)
    operator_nonce = w3.eth.get_transaction_count(operator.address)
    operator_cs = Web3.to_checksum_address(operator.address)
    executor_cs = Web3.to_checksum_address(exec_contract.address)
    deadline = state_timestamp + 600
    all_raw_txs: list[str] = []

    expected_ekubo_pool_id: str | None = None
    expected_univ4_pool_id: str | None = None
    atomic_inputs: dict[str, Any] | None = None
    expected_eth_out_wei = 0
    min_net_eth_after_bribe_wei = 0
    admitted_twohop_intent: WstethTwoHopBurnIntent | None = None

    if not is_atomic:
        expected_eth_out_wei = int(reth_contract.functions.getEthValue(reth_burn_wei).call())
        if expected_eth_out_wei <= resolved_bribe_wei:
            raise RuntimeError(
                f"expected ETH out ({expected_eth_out_wei} wei) must exceed bribe "
                f"({resolved_bribe_wei} wei)"
            )
        min_net_eth_after_bribe_wei = expected_eth_out_wei - resolved_bribe_wei
        expected_gross_wei = expected_eth_out_wei
        exact_params = (
            deadline,
            reth_burn_wei,
            expected_eth_out_wei,
            resolved_bribe_wei,
            min_net_eth_after_bribe_wei,
            checksum_minipools,
        )
        admitted_fn = exec_contract.functions.executeInventoryBurnExact(exact_params)
        admitted_path = "executeInventoryBurnExact"
    else:
        atomic_mode = cast(AtomicExecutorMode, resolved_executor)
        atomic_inputs = {}
        if atomic_mode in _DIRECT_EKUBO_LEG_EXECUTORS:
            atomic_inputs.update(
                {
                    "pool_config": "0x" + validated["pool_config"].hex(),
                    "sqrt_ratio_limit": f"0x{validated['sqrt_ratio_limit']:024x}",
                    "eth_swap_in_wei": str(validated["eth_swap_in_wei"]),
                    "skip_ahead": validated["skip_ahead"],
                }
            )
        if atomic_mode in _DIRECT_UNIV4_LEG_EXECUTORS:
            expected_univ4_pool_id = derive_univ4_pool_id(
                reth_address=reth_cs,
                fee=validated["univ4_fee"],
                tick_spacing=validated["univ4_tick_spacing"],
            )
            atomic_inputs.update(
                {
                    "univ4_fee": validated["univ4_fee"],
                    "univ4_tick_spacing": validated["univ4_tick_spacing"],
                    "univ4_amount_specified": str(validated["univ4_amount_specified"]),
                    "univ4_sqrt_price_limit_x96": str(validated["univ4_sqrt_price_limit_x96"]),
                    "univ4_pool_id": expected_univ4_pool_id,
                }
            )
        if atomic_mode in _UNIV3_LEG_EXECUTORS:
            atomic_inputs.update(
                {
                    "univ3_pool": normalize_address(univ3_pool_cs),
                    "weth_address": normalize_address(weth_cs),
                    "univ3_reth_out_wei": str(validated["univ3_reth_out_wei"]),
                    "univ3_sqrt_price_limit_x96": str(validated["univ3_sqrt_price_limit_x96"]),
                    "max_univ3_weth_in_wei": str(validated["max_univ3_weth_in_wei"]),
                }
            )
        if is_twohop:
            expected_ekubo_pool_id = derive_ekubo_pool_id(
                token0=_ZERO_ADDRESS,
                token1=wsteth_cs,
                pool_config=validated["twohop_ekubo_pool_config"],
            )
            expected_univ4_pool_id = derive_univ4_pool_id(
                currency0=wsteth_cs,
                reth_address=reth_cs,
                fee=validated["twohop_univ4_fee"],
                tick_spacing=validated["twohop_univ4_tick_spacing"],
            )
            atomic_inputs.update(
                {
                    "wsteth_address": normalize_address(wsteth_cs),
                    "ekubo_pool_config": "0x" + validated["twohop_ekubo_pool_config"].hex(),
                    "ekubo_pool_id": expected_ekubo_pool_id,
                    "sqrt_ratio_limit": f"0x{validated['sqrt_ratio_limit']:024x}",
                    "skip_ahead": validated["skip_ahead"],
                    "twohop_univ4_fee": validated["twohop_univ4_fee"],
                    "twohop_univ4_tick_spacing": validated["twohop_univ4_tick_spacing"],
                    "univ4_pool_id": expected_univ4_pool_id,
                    "twohop_reth_out_wei": str(validated["twohop_reth_out_wei"]),
                    "univ4_sqrt_price_limit_x96": str(validated["univ4_sqrt_price_limit_x96"]),
                    "twohop_max_eth_owed_wei": str(validated["twohop_max_eth_owed_wei"]),
                }
            )
        atomic_inputs["min_reth_out_wei"] = str(validated["min_reth_out_wei"])
        atomic_inputs["min_net_eth_wei"] = str(validated["min_net_eth_wei"])
        admitted_path = _ATOMIC_PATH_BY_MODE[atomic_mode]

        admitted_fn = _build_atomic_contract_fn(
            exec_contract,
            executor_mode=atomic_mode,
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=checksum_minipools,
            bribe_wei=resolved_bribe_wei,
            min_reth_out_wei=validated["min_reth_out_wei"],
            min_net_eth_wei=validated["min_net_eth_wei"],
            pool_config_bytes=validated["pool_config"],
            sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            univ3_pool_cs=univ3_pool_cs,
            univ3_reth_out_wei=validated["univ3_reth_out_wei"],
            univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"],
            max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
            wsteth_cs=wsteth_cs,
            twohop_ekubo_pool_config_bytes=validated["twohop_ekubo_pool_config"],
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
        )
        # Pure read-only eth_call preview computes exact expected gross profit before signing.
        _prev_reth, prev_eth_owed, prev_eth_redeemed, prev_net_eth = admitted_fn.call(
            {"from": operator_cs}
        )
        expected_gross_wei = int(prev_eth_redeemed) - int(prev_eth_owed)
        preview_gross_from_net = int(prev_net_eth) + resolved_bribe_wei
        if expected_gross_wei != preview_gross_from_net:
            raise RuntimeError(
                "atomic eth_call preview accounting mismatch: "
                f"redeemed-owed={expected_gross_wei}, net+bribe={preview_gross_from_net}"
            )
        if expected_gross_wei <= resolved_bribe_wei:
            raise RuntimeError(
                f"expected atomic gross profit ({expected_gross_wei} wei) must exceed bribe "
                f"({resolved_bribe_wei} wei)"
            )

    admitted_calldata = _encode_calldata(admitted_fn)
    if is_twohop:
        admitted_twohop_intent = WstethTwoHopBurnIntent(
            deadline=deadline,
            ekubo_pool_config="0x" + validated["twohop_ekubo_pool_config"].hex(),
            ekubo_sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            ekubo_skip_ahead=validated["skip_ahead"],
            univ4_currency0=wsteth_cs,
            univ4_currency1=reth_cs,
            univ4_fee=validated["twohop_univ4_fee"],
            univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            reth_out_wei=validated["twohop_reth_out_wei"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
            min_reth_out_wei=validated["min_reth_out_wei"],
            bribe_wei=resolved_bribe_wei,
            min_net_eth_wei=validated["min_net_eth_wei"],
            minipools=resolved_minipools,
            wsteth_address=wsteth_cs,
            reth_address=reth_cs,
            max_bribe_wei=max(active_policy.max_bribe_wei, resolved_bribe_wei),
        )
        encoded_intent_calldata = encode_wsteth_two_hop_burn_calldata(admitted_twohop_intent)
        if encoded_intent_calldata != admitted_calldata.lower():
            raise RuntimeError(
                "pure-integer WstethTwoHopBurnIntent calldata diverged from Solidity ABI encoding"
            )
    access_list: list[dict[str, Any]] = []
    if use_access_list:
        access_list = _build_optimal_access_list(
            w3,
            sender_cs=operator_cs,
            target_cs=executor_cs,
            calldata=admitted_calldata,
            coinbase_cs=coinbase_cs,
        )

    # ------------------------------------------------------------------
    # Scenario 1: Admitted PBS Bundle (0 priority fee, 1.125x baseFee)
    # ------------------------------------------------------------------
    exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
    exec_eth_before = int(w3.eth.get_balance(executor_cs))
    exec_wsteth_before = (
        int(wsteth_contract.functions.balanceOf(executor_cs).call())
        if wsteth_contract is not None
        else 0
    )

    admitted_raw_bytes, admitted_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=admitted_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        access_list=access_list or None,
    )
    all_raw_txs.append(admitted_raw_hex)

    if is_twohop and admitted_twohop_intent is not None:
        admitted_envelope = build_wsteth_two_hop_bundle_envelope(
            admitted_twohop_intent,
            raw_txs=(admitted_raw_hex,),
            target_block=target_block,
            state_block_number=state_block_number,
            min_timestamp=state_timestamp,
            max_timestamp=state_timestamp + active_policy.max_slot_window_s,
            expected_gross_wei=expected_gross_wei,
            max_fee_per_gas_wei=admitted_max_fee_wei,
            max_priority_fee_per_gas_wei=0,
            gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
            builder_targets=builder_targets,
            policy=active_policy,
        )
    else:
        admitted_envelope = PbsBundleEnvelope(
            chain_id=ETHEREUM_MAINNET_CHAIN_ID,
            target_block=target_block,
            state_block_number=state_block_number,
            min_timestamp=state_timestamp,
            max_timestamp=state_timestamp + active_policy.max_slot_window_s,
            raw_txs=(admitted_raw_hex,),
            reverting_tx_hashes=(),
            expected_bribe_wei=resolved_bribe_wei,
            expected_gross_wei=expected_gross_wei,
            max_fee_per_gas_wei=admitted_max_fee_wei,
            max_priority_fee_per_gas_wei=0,
            gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
            builder_targets=builder_targets,
            shadow_only=True,
            execution_eligible=False,
            release_permitted=False,
            executor_mode=resolved_executor,
        )
    admitted_validation = validate_pbs_bundle_envelope(
        admitted_envelope,
        next_base_fee_wei,
        active_policy,
        executor_mode=resolved_executor,
        executor_eth_before_wei=exec_eth_before,
        executor_reth_before_wei=exec_reth_before,
        executor_wsteth_before_wei=exec_wsteth_before if is_twohop else None,
    )
    if not admitted_validation.admitted:
        raise RuntimeError(
            f"admitted scenario unexpectedly rejected pre-sim: "
            f"{admitted_validation.rejection_reasons}"
        )

    call_bundle_summary = summarize_simulation_payload_redacted(
        build_eth_call_bundle_payload(admitted_envelope, request_id=1)
    )
    sim_bundle_summary = summarize_simulation_payload_redacted(
        build_mev_sim_bundle_payload(admitted_envelope, request_id=2)
    )

    op_eth_before = int(w3.eth.get_balance(operator_cs))
    cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

    admitted_tx_hash = w3.eth.send_raw_transaction(admitted_raw_bytes)
    admitted_receipt = w3.eth.wait_for_transaction_receipt(admitted_tx_hash, timeout=30)
    admitted_block = w3.eth.get_block(admitted_receipt["blockNumber"])

    exec_reth_after = int(reth_contract.functions.balanceOf(executor_cs).call())
    exec_eth_after = int(w3.eth.get_balance(executor_cs))
    exec_wsteth_after = (
        int(wsteth_contract.functions.balanceOf(executor_cs).call())
        if wsteth_contract is not None
        else 0
    )
    op_eth_after = int(w3.eth.get_balance(operator_cs))
    cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

    admitted_status = int(admitted_receipt["status"])
    admitted_gas_used = int(admitted_receipt["gasUsed"])
    admitted_eff_gas_price = int(admitted_receipt.get("effectiveGasPrice", 0))
    admitted_block_base_fee = int(admitted_block.get("baseFeePerGas", 0))
    admitted_tx_gas_fee = admitted_gas_used * admitted_eff_gas_price
    admitted_coinbase_diff = cb_eth_after - cb_eth_before
    admitted_bribe_paid = resolved_bribe_wei if admitted_status == 1 else 0
    admitted_op_residual = (op_eth_before - op_eth_after) - admitted_tx_gas_fee

    admitted_logs = list(admitted_receipt["logs"])
    burned_event = extract_tokens_burned_event(
        admitted_logs,
        expected_reth_address=reth_cs,
        expected_burner=executor_cs,
    )

    if not is_atomic:
        admitted_reth_burned = exec_reth_before - exec_reth_after
        admitted_eth_received = (
            (exec_eth_after - exec_eth_before) + admitted_bribe_paid if admitted_status == 1 else 0
        )
        log_eth_residual = (
            admitted_eth_received - burned_event["eth_amount_wei"]
            if burned_event is not None
            else 0
        )
        sentinel_preserved = (
            exec_reth_after >= min_dust_sentinel_wei and admitted_reth_burned == reth_burn_wei
        )
        admitted_sim_result = BundleSimulationResult(
            status=admitted_status,
            reverting=admitted_status != 1,
            coinbase_diff_wei=admitted_coinbase_diff,
            gas_used=admitted_gas_used,
            eth_received_wei=admitted_eth_received,
            bribe_wei=admitted_bribe_paid,
            tx_gas_fee_wei=admitted_tx_gas_fee,
            tx_hash=_receipt_tx_hash_hex(admitted_receipt),
        )
        admitted_sim_verdict = reconcile_bundle_simulation(
            admitted_envelope,
            admitted_sim_result,
            policy=active_policy,
            executor_mode=resolved_executor,
        )
        admitted_execution: dict[str, Any] = {
            "tx_hash": _receipt_tx_hash_hex(admitted_receipt),
            "block_number": int(admitted_receipt["blockNumber"]),
            "status": admitted_status,
            "gas_used": admitted_gas_used,
            "max_fee_per_gas_wei": str(admitted_max_fee_wei),
            "max_priority_fee_per_gas_wei": "0",
            "effective_gas_price_wei": str(admitted_eff_gas_price),
            "block_base_fee_wei": str(admitted_block_base_fee),
            "tx_gas_fee_wei": str(admitted_tx_gas_fee),
            "reth_burned_wei": str(admitted_reth_burned),
            "eth_received_wei": str(admitted_eth_received),
            "bribe_paid_wei": str(admitted_bribe_paid),
            "coinbase_diff_wei": str(admitted_coinbase_diff),
            "coinbase_residual_wei": str(admitted_sim_verdict.coinbase_residual_wei),
            "operator_residual_wei": str(admitted_op_residual),
            "log_eth_residual_wei": str(log_eth_residual),
            "zero_wei_coinbase_residual": admitted_sim_verdict.coinbase_residual_wei == 0,
            "sentinel_preserved": sentinel_preserved,
            "tokens_burned_event_verified": burned_event is not None,
            "access_list_entries": len(access_list),
            "access_list_storage_keys": sum(len(entry["storageKeys"]) for entry in access_list),
        }
    else:
        is_split = resolved_executor == SPLIT_EXECUTOR_MODE
        is_v4v3_split = resolved_executor == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE
        is_tri_split = resolved_executor == TRI_SPLIT_EXECUTOR_MODE
        is_multi_leg = resolved_executor in _MULTI_LEG_EXECUTORS
        has_ekubo_leg = resolved_executor in _EKUBO_LEG_EXECUTORS
        has_univ3_leg = resolved_executor in _UNIV3_LEG_EXECUTORS
        ekubo_swap_evt: dict[str, Any] | None = None
        univ4_swap_evt: dict[str, Any] | None = None
        univ3_swap_evt: dict[str, Any] | None = None
        wsteth_transfer_evt: dict[str, Any] | None = None
        ekubo_eth_owed_wei = 0
        ekubo_reth_swapped_wei = 0
        ekubo_wsteth_out_wei = 0
        ekubo_swap_ok = False
        univ4_eth_owed_wei = 0
        univ4_wsteth_in_wei = 0
        univ4_reth_swapped_wei = 0
        univ4_swap_ok = False
        univ3_weth_owed_wei = 0
        univ3_reth_swapped_wei = 0
        univ3_swap_ok = False
        wsteth_transfer_wei = 0
        wsteth_transfer_ok = False
        if resolved_executor in _EKUBO_LEG_EXECUTORS:
            ekubo_swap_evt = extract_ekubo_swap_event(
                admitted_logs,
                expected_ekubo_address=ekubo_cs,
                expected_sender=executor_cs,
                expected_pool_id=expected_ekubo_pool_id,
            )
            if ekubo_swap_evt is not None:
                delta0 = int(ekubo_swap_evt["delta0"])
                delta1 = int(ekubo_swap_evt["delta1"])
                pool_ok = bool(ekubo_swap_evt.get("pool_id_matches", True))
                if delta0 > 0 and delta1 < 0 and pool_ok:
                    ekubo_eth_owed_wei = delta0
                    if is_twohop:
                        ekubo_wsteth_out_wei = -delta1
                    else:
                        ekubo_reth_swapped_wei = -delta1
                    ekubo_swap_ok = True
        if resolved_executor in _UNIV4_LEG_EXECUTORS:
            if expected_univ4_pool_id is None:
                raise ValueError("expected v4 pool identity missing")
            univ4_swap_evt = extract_univ4_swap_event(
                admitted_logs,
                expected_pool_manager_address=univ4_cs,
                expected_pool_id=expected_univ4_pool_id,
                expected_sender=executor_cs,
            )
            if univ4_swap_evt is not None and bool(univ4_swap_evt.get("pool_id_matches")):
                amount0 = int(univ4_swap_evt["amount0"])
                amount1 = int(univ4_swap_evt["amount1"])
                if amount0 < 0 and amount1 > 0:
                    if is_twohop:
                        univ4_wsteth_in_wei = -amount0
                    else:
                        univ4_eth_owed_wei = -amount0
                    univ4_reth_swapped_wei = amount1
                    univ4_swap_ok = True
        if resolved_executor in _UNIV3_LEG_EXECUTORS:
            univ3_swap_evt = extract_univ3_swap_event(
                admitted_logs,
                expected_pool_address=univ3_pool_cs,
                expected_sender=executor_cs,
                expected_recipient=executor_cs,
            )
            if univ3_swap_evt is not None:
                v3_amount0 = int(univ3_swap_evt["amount0"])
                v3_amount1 = int(univ3_swap_evt["amount1"])
                if v3_amount0 < 0 and v3_amount1 > 0:
                    univ3_reth_swapped_wei = -v3_amount0
                    univ3_weth_owed_wei = v3_amount1
                    univ3_swap_ok = True
        if is_twohop:
            wsteth_transfer_evt = extract_erc20_transfer_event(
                admitted_logs,
                expected_token_address=wsteth_cs,
                expected_from=ekubo_cs,
                expected_to=univ4_cs,
            )
            if wsteth_transfer_evt is not None:
                transfer_amt = int(wsteth_transfer_evt["amount_wei"])
                if transfer_amt > 0:
                    wsteth_transfer_wei = transfer_amt
                    wsteth_transfer_ok = True

        wsteth_conservation_verified = (
            is_twohop
            and ekubo_swap_ok
            and univ4_swap_ok
            and wsteth_transfer_ok
            and (ekubo_wsteth_out_wei == wsteth_transfer_wei == univ4_wsteth_in_wei)
        )
        eth_owed_wei = 0
        reth_swapped_wei = 0
        if resolved_executor == "atomic_ekubo":
            swap_event_verified = ekubo_swap_ok
        elif resolved_executor == "atomic_univ4":
            swap_event_verified = univ4_swap_ok
        elif is_split:
            swap_event_verified = ekubo_swap_ok and univ4_swap_ok
        elif is_v4v3_split:
            swap_event_verified = univ4_swap_ok and univ3_swap_ok
        elif is_twohop:
            swap_event_verified = wsteth_conservation_verified
        else:
            swap_event_verified = ekubo_swap_ok and univ4_swap_ok and univ3_swap_ok
        tri_venue_swap_events_verified = ekubo_swap_ok and univ4_swap_ok and univ3_swap_ok
        if swap_event_verified:
            if is_twohop:
                # Strict asset-unit isolation: eth_owed_wei is strictly ETH_wei from Ekubo leg 1.
                eth_owed_wei = ekubo_eth_owed_wei
                reth_swapped_wei = univ4_reth_swapped_wei
            else:
                eth_owed_wei = ekubo_eth_owed_wei + univ4_eth_owed_wei + univ3_weth_owed_wei
                reth_swapped_wei = (
                    ekubo_reth_swapped_wei + univ4_reth_swapped_wei + univ3_reth_swapped_wei
                )

        tokens_burned_event_count = 1 if burned_event is not None else 0
        if is_multi_leg or is_twohop:
            # Split / tri-split / two-hop MUST emit exactly ONE TokensBurned; >1 or 0 fails closed.
            all_burned_events = extract_all_tokens_burned_events(
                admitted_logs,
                expected_reth_address=reth_cs,
                expected_burner=executor_cs,
            )
            tokens_burned_event_count = len(all_burned_events)
            burned_event = all_burned_events[0] if tokens_burned_event_count == 1 else None
        single_burn_verified = tokens_burned_event_count == 1 and burned_event is not None

        admitted_reth_burned = burned_event["reth_amount_wei"] if burned_event is not None else 0
        eth_redeemed_wei = burned_event["eth_amount_wei"] if burned_event is not None else 0
        eth_profit_wei = exec_eth_after - exec_eth_before
        gross_profit_wei = (eth_profit_wei + admitted_bribe_paid) if admitted_status == 1 else 0
        log_eth_residual = (
            (eth_redeemed_wei - eth_owed_wei - admitted_bribe_paid) - eth_profit_wei
            if (burned_event is not None and swap_event_verified)
            else 0
        )
        log_reth_residual = (
            admitted_reth_burned - reth_swapped_wei
            if (burned_event is not None and swap_event_verified)
            else 0
        )
        zero_inventory_start = (
            exec_eth_before == 0
            and exec_reth_before == 0
            and (not is_twohop or exec_wsteth_before == 0)
        )
        zero_reth_residual = exec_reth_after == 0
        zero_wsteth_residual = exec_wsteth_after == 0

        admitted_sim_result = BundleSimulationResult(
            status=admitted_status,
            reverting=admitted_status != 1,
            coinbase_diff_wei=admitted_coinbase_diff,
            gas_used=admitted_gas_used,
            eth_received_wei=max(0, gross_profit_wei),
            bribe_wei=admitted_bribe_paid,
            tx_gas_fee_wei=admitted_tx_gas_fee,
            tx_hash=_receipt_tx_hash_hex(admitted_receipt),
            executor_eth_before_wei=exec_eth_before,
            executor_reth_before_wei=exec_reth_before,
            executor_eth_after_wei=exec_eth_after,
            executor_reth_after_wei=exec_reth_after,
            eth_redeemed_wei=eth_redeemed_wei,
            eth_owed_wei=eth_owed_wei,
            gross_profit_wei=gross_profit_wei,
            tokens_burned_event_count=(
                tokens_burned_event_count if (is_multi_leg or is_twohop) else None
            ),
            ekubo_reth_swapped_wei=(
                ekubo_reth_swapped_wei if (is_multi_leg and has_ekubo_leg) else None
            ),
            univ4_reth_swapped_wei=(
                univ4_reth_swapped_wei if (is_multi_leg or is_twohop) else None
            ),
            ekubo_swap_event_verified=(
                ekubo_swap_ok if ((is_multi_leg and has_ekubo_leg) or is_twohop) else None
            ),
            univ4_swap_event_verified=univ4_swap_ok if (is_multi_leg or is_twohop) else None,
            single_burn_verified=single_burn_verified if (is_multi_leg or is_twohop) else None,
            univ3_reth_swapped_wei=univ3_reth_swapped_wei if has_univ3_leg else None,
            univ3_weth_owed_wei=univ3_weth_owed_wei if has_univ3_leg else None,
            univ3_swap_event_verified=univ3_swap_ok if has_univ3_leg else None,
            tri_venue_swap_events_verified=(
                tri_venue_swap_events_verified if is_tri_split else None
            ),
            executor_wsteth_before_wei=exec_wsteth_before if is_twohop else None,
            executor_wsteth_after_wei=exec_wsteth_after if is_twohop else None,
            ekubo_wsteth_out_wei=ekubo_wsteth_out_wei if is_twohop else None,
            univ4_wsteth_in_wei=univ4_wsteth_in_wei if is_twohop else None,
            wsteth_transfer_wei=wsteth_transfer_wei if is_twohop else None,
            wsteth_transfer_event_verified=wsteth_transfer_ok if is_twohop else None,
            wsteth_conservation_verified=wsteth_conservation_verified if is_twohop else None,
        )
        admitted_sim_verdict = reconcile_bundle_simulation(
            admitted_envelope,
            admitted_sim_result,
            policy=active_policy,
            executor_mode=resolved_executor,
        )
        zero_wei_atomic_residual = bool(
            admitted_status == 1
            and zero_inventory_start
            and zero_reth_residual
            and (not is_twohop or (zero_wsteth_residual and wsteth_conservation_verified))
            and admitted_op_residual == 0
            and admitted_sim_verdict.coinbase_residual_wei == 0
            and log_eth_residual == 0
            and log_reth_residual == 0
            and burned_event is not None
            and swap_event_verified
            and (single_burn_verified or not (is_multi_leg or is_twohop))
        )
        admitted_execution = {
            "tx_hash": _receipt_tx_hash_hex(admitted_receipt),
            "block_number": int(admitted_receipt["blockNumber"]),
            "status": admitted_status,
            "gas_used": admitted_gas_used,
            "max_fee_per_gas_wei": str(admitted_max_fee_wei),
            "max_priority_fee_per_gas_wei": "0",
            "effective_gas_price_wei": str(admitted_eff_gas_price),
            "block_base_fee_wei": str(admitted_block_base_fee),
            "tx_gas_fee_wei": str(admitted_tx_gas_fee),
            "executor_eth_before_wei": str(exec_eth_before),
            "executor_reth_before_wei": str(exec_reth_before),
            "executor_eth_after_wei": str(exec_eth_after),
            "executor_reth_after_wei": str(exec_reth_after),
            "eth_owed_wei": str(eth_owed_wei),
            "reth_swapped_wei": str(reth_swapped_wei),
            "reth_burned_wei": str(admitted_reth_burned),
            "eth_redeemed_wei": str(eth_redeemed_wei),
            "gross_profit_wei": str(gross_profit_wei),
            "eth_profit_wei": str(eth_profit_wei),
            "bribe_paid_wei": str(admitted_bribe_paid),
            "coinbase_diff_wei": str(admitted_coinbase_diff),
            "coinbase_residual_wei": str(admitted_sim_verdict.coinbase_residual_wei),
            "operator_residual_wei": str(admitted_op_residual),
            "log_eth_residual_wei": str(log_eth_residual),
            "log_reth_residual_wei": str(log_reth_residual),
            "zero_inventory_start": zero_inventory_start,
            "zero_reth_residual": zero_reth_residual,
            "zero_wei_coinbase_residual": admitted_sim_verdict.coinbase_residual_wei == 0,
            "zero_wei_atomic_residual": zero_wei_atomic_residual,
            "tokens_burned_event_verified": burned_event is not None,
            "swap_event_verified": swap_event_verified,
            "access_list_entries": len(access_list),
            "access_list_storage_keys": sum(len(entry["storageKeys"]) for entry in access_list),
        }
        if resolved_executor in _EKUBO_LEG_EXECUTORS:
            admitted_execution["ekubo_swap_event_verified"] = ekubo_swap_ok
            admitted_execution["ekubo_pool_id"] = (
                ekubo_swap_evt["pool_id"] if ekubo_swap_evt is not None else None
            )
        if resolved_executor in _UNIV4_LEG_EXECUTORS:
            admitted_execution["univ4_swap_event_verified"] = univ4_swap_ok
            admitted_execution["univ4_pool_id"] = (
                univ4_swap_evt["pool_id"] if univ4_swap_evt is not None else None
            )
            admitted_execution["univ4_post_sqrt_price_x96"] = (
                str(univ4_swap_evt["sqrt_price_x96"]) if univ4_swap_evt is not None else None
            )
            admitted_execution["univ4_post_tick"] = (
                int(univ4_swap_evt["tick"]) if univ4_swap_evt is not None else None
            )
            admitted_execution["univ4_swap_fee"] = (
                int(univ4_swap_evt["fee"]) if univ4_swap_evt is not None else None
            )
        if is_multi_leg:
            if has_ekubo_leg:
                admitted_execution["ekubo_eth_owed_wei"] = str(ekubo_eth_owed_wei)
                admitted_execution["ekubo_reth_swapped_wei"] = str(ekubo_reth_swapped_wei)
            admitted_execution["univ4_eth_owed_wei"] = str(univ4_eth_owed_wei)
            admitted_execution["univ4_reth_swapped_wei"] = str(univ4_reth_swapped_wei)
            admitted_execution["tokens_burned_event_count"] = tokens_burned_event_count
            admitted_execution["single_burn_verified"] = single_burn_verified
            admitted_execution["zero_wei_residual"] = zero_wei_atomic_residual
        if has_univ3_leg:
            admitted_execution["univ3_swap_event_verified"] = univ3_swap_ok
            admitted_execution["univ3_pool"] = (
                univ3_swap_evt["pool"] if univ3_swap_evt is not None else None
            )
            admitted_execution["univ3_weth_owed_wei"] = str(univ3_weth_owed_wei)
            admitted_execution["univ3_reth_swapped_wei"] = str(univ3_reth_swapped_wei)
            admitted_execution["univ3_post_sqrt_price_x96"] = (
                str(univ3_swap_evt["sqrt_price_x96"]) if univ3_swap_evt is not None else None
            )
            admitted_execution["univ3_post_tick"] = (
                int(univ3_swap_evt["tick"]) if univ3_swap_evt is not None else None
            )
        if is_v4v3_split:
            admitted_execution["dual_venue_swap_events_verified"] = univ4_swap_ok and univ3_swap_ok
        if is_tri_split:
            admitted_execution["tri_venue_swap_events_verified"] = tri_venue_swap_events_verified
        if is_twohop:
            admitted_execution["tokens_burned_event_count"] = tokens_burned_event_count
            admitted_execution["single_burn_verified"] = single_burn_verified
            admitted_execution["wsteth_amount_unit"] = WSTETH_AMOUNT_UNIT
            admitted_execution["ekubo_eth_owed_wei"] = str(ekubo_eth_owed_wei)
            admitted_execution["ekubo_wsteth_out_wei"] = str(ekubo_wsteth_out_wei)
            admitted_execution["univ4_wsteth_in_wei"] = str(univ4_wsteth_in_wei)
            admitted_execution["univ4_reth_swapped_wei"] = str(univ4_reth_swapped_wei)
            admitted_execution["wsteth_transfer_event_verified"] = wsteth_transfer_ok
            admitted_execution["wsteth_transfer_from"] = (
                wsteth_transfer_evt["from"] if wsteth_transfer_evt is not None else None
            )
            admitted_execution["wsteth_transfer_to"] = (
                wsteth_transfer_evt["to"] if wsteth_transfer_evt is not None else None
            )
            admitted_execution["wsteth_transfer_wei"] = str(wsteth_transfer_wei)
            admitted_execution["wsteth_conservation_verified"] = wsteth_conservation_verified
            admitted_execution["executor_wsteth_before_wei"] = str(exec_wsteth_before)
            admitted_execution["executor_wsteth_after_wei"] = str(exec_wsteth_after)
            admitted_execution["zero_wsteth_residual"] = zero_wsteth_residual
            admitted_execution["zero_wei_residual"] = zero_wei_atomic_residual

    admitted_scenario: dict[str, Any] = {
        "scenario": "admitted_pbs_bundle",
        "executor_mode": resolved_executor,
        "path": admitted_path,
        "pre_sim_validation": {
            "admitted": admitted_validation.admitted,
            "rejection_reasons": list(admitted_validation.rejection_reasons),
            "max_allowed_fee_per_gas_wei": str(admitted_validation.max_allowed_fee_per_gas_wei),
            "max_allowed_bribe_wei": str(admitted_validation.max_allowed_bribe_wei),
        },
        "simulation_payloads": {
            "eth_callBundle": call_bundle_summary,
            "mev_simBundle": sim_bundle_summary,
        },
        "execution": admitted_execution,
        "simulation_verdict": {
            "admitted": admitted_sim_verdict.admitted,
            "rejection_reasons": list(admitted_sim_verdict.rejection_reasons),
            "coinbase_residual_wei": str(admitted_sim_verdict.coinbase_residual_wei),
            "net_profit_wei": str(admitted_sim_verdict.net_profit_wei),
            "execution_eligible": admitted_sim_verdict.execution_eligible,
            "release_permitted": admitted_sim_verdict.release_permitted,
        },
    }

    # ------------------------------------------------------------------
    # Restore pinned snapshot for Negative Control A
    # ------------------------------------------------------------------
    reverted = _rpc_request(w3, "evm_revert", [snapshot_1])
    if reverted is not True:
        raise RuntimeError(f"evm_revert({snapshot_1}) failed: {reverted!r}")
    snapshot_2 = _rpc_request(w3, "evm_snapshot", [])

    # ------------------------------------------------------------------
    # Scenario 2: Negative Control A - 10x Bid Explosion Guard
    # ------------------------------------------------------------------
    exploded_max_fee_wei = _BID_EXPLOSION_MULTIPLIER * next_base_fee_wei
    _, exploded_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=admitted_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=exploded_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    all_raw_txs.append(exploded_raw_hex)

    exploded_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(exploded_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=resolved_bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=exploded_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode=resolved_executor,
    )
    exploded_validation = validate_pbs_bundle_envelope(
        exploded_envelope,
        next_base_fee_wei,
        active_policy,
        executor_mode=resolved_executor,
        executor_eth_before_wei=exec_eth_before,
        executor_reth_before_wei=exec_reth_before,
        executor_wsteth_before_wei=exec_wsteth_before if is_twohop else None,
    )
    block_after_neg_a = int(w3.eth.get_block("latest")["number"])

    negative_control_a: dict[str, Any] = {
        "scenario": "negative_control_a_bid_explosion",
        "executor_mode": resolved_executor,
        "bid_multiplier_x": _BID_EXPLOSION_MULTIPLIER,
        "next_base_fee_wei": str(next_base_fee_wei),
        "attempted_max_fee_per_gas_wei": str(exploded_max_fee_wei),
        "max_allowed_fee_per_gas_wei": str(exploded_validation.max_allowed_fee_per_gas_wei),
        "validation": {
            "admitted": exploded_validation.admitted,
            "rejection_reasons": list(exploded_validation.rejection_reasons),
            "execution_eligible": exploded_validation.execution_eligible,
            "release_permitted": exploded_validation.release_permitted,
        },
        "executed_on_fork": False,
        "blocked_before_simulation": not exploded_validation.admitted,
        "state_block_unchanged": block_after_neg_a == state_block_number,
    }

    # Ensure pristine snapshot state before Negative Control B, and keep snapshot_3 for C.
    reverted_2 = _rpc_request(w3, "evm_revert", [snapshot_2])
    if reverted_2 is not True:
        raise RuntimeError(f"evm_revert({snapshot_2}) failed: {reverted_2!r}")
    snapshot_3 = _rpc_request(w3, "evm_snapshot", [])

    # ------------------------------------------------------------------
    # Scenario 3: Negative Control B - Zero-Revert / Under-Margined Gate
    # ------------------------------------------------------------------
    if not is_atomic:
        impossible_floor_wei = expected_eth_out_wei + 10**18
        reverting_fn = exec_contract.functions.executeInventoryBurnExact(
            (
                deadline,
                reth_burn_wei,
                impossible_floor_wei,
                resolved_bribe_wei,
                min_net_eth_after_bribe_wei,
                checksum_minipools,
            )
        )
        fault_injected = "impossible_min_eth_out"
        fault_floor_key = "impossible_min_eth_out_wei"
        expected_revert_reason = "InsufficientEthOut"
    else:
        atomic_mode = cast(AtomicExecutorMode, resolved_executor)
        impossible_floor_wei = expected_gross_wei + 10**18
        reverting_fn = _build_atomic_contract_fn(
            exec_contract,
            executor_mode=atomic_mode,
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=checksum_minipools,
            bribe_wei=resolved_bribe_wei,
            min_reth_out_wei=validated["min_reth_out_wei"],
            min_net_eth_wei=impossible_floor_wei,
            pool_config_bytes=validated["pool_config"],
            sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            univ3_pool_cs=univ3_pool_cs,
            univ3_reth_out_wei=validated["univ3_reth_out_wei"],
            univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"],
            max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
            wsteth_cs=wsteth_cs,
            twohop_ekubo_pool_config_bytes=validated["twohop_ekubo_pool_config"],
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
        )
        fault_injected = "impossible_min_net_eth_after_bribe"
        fault_floor_key = "impossible_min_net_eth_after_bribe_wei"
        expected_revert_reason = "InsufficientNetEthAfterBribe"

    reverting_calldata = _encode_calldata(reverting_fn)
    neg_b_raw_bytes, neg_b_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=reverting_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    all_raw_txs.append(neg_b_raw_hex)

    neg_b_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(neg_b_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=resolved_bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode=resolved_executor,
    )
    neg_b_validation = validate_pbs_bundle_envelope(
        neg_b_envelope,
        next_base_fee_wei,
        active_policy,
        executor_mode=resolved_executor,
        executor_eth_before_wei=exec_eth_before,
        executor_reth_before_wei=exec_reth_before,
        executor_wsteth_before_wei=exec_wsteth_before if is_twohop else None,
    )
    neg_b_call_summary = summarize_simulation_payload_redacted(
        build_eth_call_bundle_payload(neg_b_envelope, request_id=3)
    )
    neg_b_sim_summary = summarize_simulation_payload_redacted(
        build_mev_sim_bundle_payload(neg_b_envelope, request_id=4)
    )

    neg_b_exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
    neg_b_exec_eth_before = int(w3.eth.get_balance(executor_cs))
    neg_b_exec_wsteth_before = (
        int(wsteth_contract.functions.balanceOf(executor_cs).call())
        if wsteth_contract is not None
        else 0
    )
    neg_b_cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

    neg_b_tx_hash = w3.eth.send_raw_transaction(neg_b_raw_bytes)
    neg_b_receipt = w3.eth.wait_for_transaction_receipt(neg_b_tx_hash, timeout=30)

    neg_b_exec_reth_after = int(reth_contract.functions.balanceOf(executor_cs).call())
    neg_b_exec_eth_after = int(w3.eth.get_balance(executor_cs))
    neg_b_exec_wsteth_after = (
        int(wsteth_contract.functions.balanceOf(executor_cs).call())
        if wsteth_contract is not None
        else 0
    )
    neg_b_cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

    neg_b_status = int(neg_b_receipt["status"])
    neg_b_gas_used = int(neg_b_receipt["gasUsed"])
    neg_b_eff_gas_price = int(neg_b_receipt.get("effectiveGasPrice", 0))
    neg_b_tx_gas_fee = neg_b_gas_used * neg_b_eff_gas_price
    neg_b_coinbase_diff = neg_b_cb_eth_after - neg_b_cb_eth_before

    if is_atomic:
        neg_b_sim_result = BundleSimulationResult(
            status=neg_b_status,
            reverting=neg_b_status != 1,
            coinbase_diff_wei=neg_b_coinbase_diff,
            gas_used=neg_b_gas_used,
            eth_received_wei=0,
            bribe_wei=0,
            tx_gas_fee_wei=neg_b_tx_gas_fee,
            tx_hash=_receipt_tx_hash_hex(neg_b_receipt),
            revert_reason=expected_revert_reason if neg_b_status == 0 else "",
            executor_eth_before_wei=neg_b_exec_eth_before,
            executor_reth_before_wei=neg_b_exec_reth_before,
            executor_eth_after_wei=neg_b_exec_eth_after,
            executor_reth_after_wei=neg_b_exec_reth_after,
            eth_redeemed_wei=0,
            eth_owed_wei=0,
            gross_profit_wei=0,
            executor_wsteth_before_wei=neg_b_exec_wsteth_before if is_twohop else None,
            executor_wsteth_after_wei=neg_b_exec_wsteth_after if is_twohop else None,
        )
    else:
        neg_b_sim_result = BundleSimulationResult(
            status=neg_b_status,
            reverting=neg_b_status != 1,
            coinbase_diff_wei=neg_b_coinbase_diff,
            gas_used=neg_b_gas_used,
            eth_received_wei=0,
            bribe_wei=0,
            tx_gas_fee_wei=neg_b_tx_gas_fee,
            tx_hash=_receipt_tx_hash_hex(neg_b_receipt),
            revert_reason=expected_revert_reason if neg_b_status == 0 else "",
        )
    neg_b_verdict = reconcile_bundle_simulation(
        neg_b_envelope,
        neg_b_sim_result,
        policy=active_policy,
        executor_mode=resolved_executor,
    )

    neg_b_exec_dict: dict[str, Any] = {
        "tx_hash": _receipt_tx_hash_hex(neg_b_receipt),
        "block_number": int(neg_b_receipt["blockNumber"]),
        "status": neg_b_status,
        "gas_used": neg_b_gas_used,
        "effective_gas_price_wei": str(neg_b_eff_gas_price),
        "tx_gas_fee_wei": str(neg_b_tx_gas_fee),
        "coinbase_diff_wei": str(neg_b_coinbase_diff),
        "executor_reth_unchanged": neg_b_exec_reth_after == neg_b_exec_reth_before,
        "executor_eth_unchanged": neg_b_exec_eth_after == neg_b_exec_eth_before,
    }
    if is_twohop:
        neg_b_exec_dict["executor_wsteth_unchanged"] = (
            neg_b_exec_wsteth_after == neg_b_exec_wsteth_before
        )
    negative_control_b: dict[str, Any] = {
        "scenario": "negative_control_b_zero_revert",
        "executor_mode": resolved_executor,
        "fault_injected": fault_injected,
        fault_floor_key: str(impossible_floor_wei),
        "pre_sim_validation": {
            "admitted": neg_b_validation.admitted,
            "rejection_reasons": list(neg_b_validation.rejection_reasons),
        },
        "simulation_payloads": {
            "eth_callBundle": neg_b_call_summary,
            "mev_simBundle": neg_b_sim_summary,
        },
        "execution": neg_b_exec_dict,
        "simulation_verdict": {
            "admitted": neg_b_verdict.admitted,
            "rejection_reasons": list(neg_b_verdict.rejection_reasons),
            "coinbase_residual_wei": str(neg_b_verdict.coinbase_residual_wei),
            "net_profit_wei": str(neg_b_verdict.net_profit_wei),
            "execution_eligible": neg_b_verdict.execution_eligible,
            "release_permitted": neg_b_verdict.release_permitted,
        },
    }

    # ------------------------------------------------------------------
    # Restore pinned snapshot for Negative Control C
    # ------------------------------------------------------------------
    reverted_3 = _rpc_request(w3, "evm_revert", [snapshot_3])
    if reverted_3 is not True:
        raise RuntimeError(f"evm_revert({snapshot_3}) failed: {reverted_3!r}")
    snapshot_4 = _rpc_request(w3, "evm_snapshot", []) if is_twohop else None

    # ------------------------------------------------------------------
    # Scenario 4: Negative Control C - Excess Bribe Cap Guard
    # ------------------------------------------------------------------
    excess_bribe_wei = active_policy.max_bribe_wei + 1
    if not is_atomic:
        neg_c_fn = exec_contract.functions.executeInventoryBurnExact(
            (
                deadline,
                reth_burn_wei,
                expected_eth_out_wei,
                excess_bribe_wei,
                0,
                checksum_minipools,
            )
        )
    else:
        atomic_mode = cast(AtomicExecutorMode, resolved_executor)
        neg_c_fn = _build_atomic_contract_fn(
            exec_contract,
            executor_mode=atomic_mode,
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=checksum_minipools,
            bribe_wei=excess_bribe_wei,
            min_reth_out_wei=validated["min_reth_out_wei"],
            min_net_eth_wei=validated["min_net_eth_wei"],
            pool_config_bytes=validated["pool_config"],
            sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            univ3_pool_cs=univ3_pool_cs,
            univ3_reth_out_wei=validated["univ3_reth_out_wei"],
            univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"],
            max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
            wsteth_cs=wsteth_cs,
            twohop_ekubo_pool_config_bytes=validated["twohop_ekubo_pool_config"],
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
        )

    neg_c_calldata = _encode_calldata(neg_c_fn)
    _, neg_c_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=neg_c_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    all_raw_txs.append(neg_c_raw_hex)

    neg_c_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(neg_c_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=excess_bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode=resolved_executor,
    )
    neg_c_validation = validate_pbs_bundle_envelope(
        neg_c_envelope,
        next_base_fee_wei,
        active_policy,
        executor_mode=resolved_executor,
        executor_eth_before_wei=exec_eth_before,
        executor_reth_before_wei=exec_reth_before,
        executor_wsteth_before_wei=exec_wsteth_before if is_twohop else None,
    )
    onchain_bribe_revert_ok = False
    onchain_bribe_revert_selector = ""
    if is_twohop:
        onchain_bribe_revert_ok, onchain_bribe_revert_selector = (
            _verify_eth_call_reverts_with_selector(
                w3,
                from_cs=operator_cs,
                to_cs=executor_cs,
                calldata=neg_c_calldata,
                expected_selector=ERR_BRIBE_EXCEEDS_CAP_SELECTOR,
            )
        )
    block_after_neg_c = int(w3.eth.get_block("latest")["number"])

    negative_control_c: dict[str, Any] = {
        "scenario": "negative_control_c_bribe_cap",
        "executor_mode": resolved_executor,
        "attempted_bribe_wei": str(excess_bribe_wei),
        "policy_max_bribe_wei": str(active_policy.max_bribe_wei),
        "max_allowed_bribe_wei": str(neg_c_validation.max_allowed_bribe_wei),
        "validation": {
            "admitted": neg_c_validation.admitted,
            "rejection_reasons": list(neg_c_validation.rejection_reasons),
            "execution_eligible": neg_c_validation.execution_eligible,
            "release_permitted": neg_c_validation.release_permitted,
        },
        "executed_on_fork": False,
        "blocked_before_simulation": not neg_c_validation.admitted,
        "state_block_unchanged": block_after_neg_c == state_block_number,
    }
    if is_twohop:
        negative_control_c["onchain_bribe_cap_revert_verified"] = onchain_bribe_revert_ok
        negative_control_c["onchain_bribe_cap_revert_selector"] = onchain_bribe_revert_selector

    # ------------------------------------------------------------------
    # Scenario 5 (two-hop): Adversarial maxEthOwed Slippage Cap Revert
    # ------------------------------------------------------------------
    negative_control_d: dict[str, Any] | None = None
    if is_twohop:
        if snapshot_4 is None:
            raise RuntimeError("snapshot_4 missing for two-hop maxEthOwed negative control")
        reverted_4 = _rpc_request(w3, "evm_revert", [snapshot_4])
        if reverted_4 is not True:
            raise RuntimeError(f"evm_revert({snapshot_4}) failed: {reverted_4!r}")

        impossible_max_eth_owed_wei = 1
        neg_d_fn = _build_atomic_contract_fn(
            exec_contract,
            executor_mode="atomic_wsteth_two_hop",
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=checksum_minipools,
            bribe_wei=resolved_bribe_wei,
            min_reth_out_wei=validated["min_reth_out_wei"],
            min_net_eth_wei=validated["min_net_eth_wei"],
            pool_config_bytes=validated["pool_config"],
            sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            wsteth_cs=wsteth_cs,
            twohop_ekubo_pool_config_bytes=validated["twohop_ekubo_pool_config"],
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=impossible_max_eth_owed_wei,
        )
        neg_d_calldata = _encode_calldata(neg_d_fn)
        neg_d_intent = WstethTwoHopBurnIntent(
            deadline=deadline,
            ekubo_pool_config="0x" + validated["twohop_ekubo_pool_config"].hex(),
            ekubo_sqrt_ratio_limit=validated["sqrt_ratio_limit"],
            ekubo_skip_ahead=validated["skip_ahead"],
            univ4_currency0=wsteth_cs,
            univ4_currency1=reth_cs,
            univ4_fee=validated["twohop_univ4_fee"],
            univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            reth_out_wei=validated["twohop_reth_out_wei"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
            max_eth_owed_wei=impossible_max_eth_owed_wei,
            min_reth_out_wei=validated["min_reth_out_wei"],
            bribe_wei=resolved_bribe_wei,
            min_net_eth_wei=validated["min_net_eth_wei"],
            minipools=resolved_minipools,
            wsteth_address=wsteth_cs,
            reth_address=reth_cs,
            max_bribe_wei=max(active_policy.max_bribe_wei, resolved_bribe_wei),
        )
        if encode_wsteth_two_hop_burn_calldata(neg_d_intent) != neg_d_calldata.lower():
            raise RuntimeError(
                "negative control D WstethTwoHopBurnIntent calldata diverged from Solidity ABI"
            )

        neg_d_selector_ok, neg_d_observed_selector = _verify_eth_call_reverts_with_selector(
            w3,
            from_cs=operator_cs,
            to_cs=executor_cs,
            calldata=neg_d_calldata,
            expected_selector=ERR_TWO_HOP_ETH_OWED_EXCEEDS_MAX_SELECTOR,
        )
        neg_d_raw_bytes, neg_d_raw_hex = _sign_eip1559_tx(
            operator,
            chain_id=ETHEREUM_MAINNET_CHAIN_ID,
            nonce=operator_nonce,
            to_address=executor_cs,
            data=neg_d_calldata,
            gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
            max_fee_per_gas_wei=admitted_max_fee_wei,
            max_priority_fee_per_gas_wei=0,
        )
        all_raw_txs.append(neg_d_raw_hex)

        neg_d_envelope = build_wsteth_two_hop_bundle_envelope(
            neg_d_intent,
            raw_txs=(neg_d_raw_hex,),
            target_block=target_block,
            state_block_number=state_block_number,
            min_timestamp=state_timestamp,
            max_timestamp=state_timestamp + active_policy.max_slot_window_s,
            expected_gross_wei=expected_gross_wei,
            max_fee_per_gas_wei=admitted_max_fee_wei,
            max_priority_fee_per_gas_wei=0,
            gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
            builder_targets=builder_targets,
            policy=active_policy,
        )
        neg_d_validation = validate_pbs_bundle_envelope(
            neg_d_envelope,
            next_base_fee_wei,
            active_policy,
            executor_mode="atomic_wsteth_two_hop",
            executor_eth_before_wei=exec_eth_before,
            executor_reth_before_wei=exec_reth_before,
            executor_wsteth_before_wei=exec_wsteth_before,
        )
        neg_d_call_summary = summarize_simulation_payload_redacted(
            build_eth_call_bundle_payload(neg_d_envelope, request_id=5)
        )
        neg_d_sim_summary = summarize_simulation_payload_redacted(
            build_mev_sim_bundle_payload(neg_d_envelope, request_id=6)
        )

        neg_d_exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
        neg_d_exec_eth_before = int(w3.eth.get_balance(executor_cs))
        neg_d_exec_wsteth_before = (
            int(wsteth_contract.functions.balanceOf(executor_cs).call())
            if wsteth_contract is not None
            else 0
        )
        neg_d_cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

        neg_d_tx_hash = w3.eth.send_raw_transaction(neg_d_raw_bytes)
        neg_d_receipt = w3.eth.wait_for_transaction_receipt(neg_d_tx_hash, timeout=30)

        neg_d_exec_reth_after = int(reth_contract.functions.balanceOf(executor_cs).call())
        neg_d_exec_eth_after = int(w3.eth.get_balance(executor_cs))
        neg_d_exec_wsteth_after = (
            int(wsteth_contract.functions.balanceOf(executor_cs).call())
            if wsteth_contract is not None
            else 0
        )
        neg_d_cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

        neg_d_status = int(neg_d_receipt["status"])
        neg_d_gas_used = int(neg_d_receipt["gasUsed"])
        neg_d_eff_gas_price = int(neg_d_receipt.get("effectiveGasPrice", 0))
        neg_d_tx_gas_fee = neg_d_gas_used * neg_d_eff_gas_price
        neg_d_coinbase_diff = neg_d_cb_eth_after - neg_d_cb_eth_before

        neg_d_sim_result = BundleSimulationResult(
            status=neg_d_status,
            reverting=neg_d_status != 1,
            coinbase_diff_wei=neg_d_coinbase_diff,
            gas_used=neg_d_gas_used,
            eth_received_wei=0,
            bribe_wei=0,
            tx_gas_fee_wei=neg_d_tx_gas_fee,
            tx_hash=_receipt_tx_hash_hex(neg_d_receipt),
            revert_reason="TwoHopEthOwedExceedsMax" if neg_d_status == 0 else "",
            executor_eth_before_wei=neg_d_exec_eth_before,
            executor_reth_before_wei=neg_d_exec_reth_before,
            executor_eth_after_wei=neg_d_exec_eth_after,
            executor_reth_after_wei=neg_d_exec_reth_after,
            eth_redeemed_wei=0,
            eth_owed_wei=0,
            gross_profit_wei=0,
            executor_wsteth_before_wei=neg_d_exec_wsteth_before,
            executor_wsteth_after_wei=neg_d_exec_wsteth_after,
        )
        neg_d_verdict = reconcile_bundle_simulation(
            neg_d_envelope,
            neg_d_sim_result,
            policy=active_policy,
            executor_mode="atomic_wsteth_two_hop",
        )
        negative_control_d = {
            "scenario": "negative_control_d_max_eth_owed_revert",
            "executor_mode": "atomic_wsteth_two_hop",
            "fault_injected": "impossible_max_eth_owed",
            "impossible_max_eth_owed_wei": str(impossible_max_eth_owed_wei),
            "expected_revert_selector": ERR_TWO_HOP_ETH_OWED_EXCEEDS_MAX_SELECTOR,
            "observed_revert_selector": neg_d_observed_selector,
            "revert_selector_verified": neg_d_selector_ok,
            "pre_sim_validation": {
                "admitted": neg_d_validation.admitted,
                "rejection_reasons": list(neg_d_validation.rejection_reasons),
            },
            "simulation_payloads": {
                "eth_callBundle": neg_d_call_summary,
                "mev_simBundle": neg_d_sim_summary,
            },
            "execution": {
                "tx_hash": _receipt_tx_hash_hex(neg_d_receipt),
                "block_number": int(neg_d_receipt["blockNumber"]),
                "status": neg_d_status,
                "gas_used": neg_d_gas_used,
                "effective_gas_price_wei": str(neg_d_eff_gas_price),
                "tx_gas_fee_wei": str(neg_d_tx_gas_fee),
                "coinbase_diff_wei": str(neg_d_coinbase_diff),
                "executor_reth_unchanged": neg_d_exec_reth_after == neg_d_exec_reth_before,
                "executor_eth_unchanged": neg_d_exec_eth_after == neg_d_exec_eth_before,
                "executor_wsteth_unchanged": neg_d_exec_wsteth_after == neg_d_exec_wsteth_before,
            },
            "simulation_verdict": {
                "admitted": neg_d_verdict.admitted,
                "rejection_reasons": list(neg_d_verdict.rejection_reasons),
                "coinbase_residual_wei": str(neg_d_verdict.coinbase_residual_wei),
                "net_profit_wei": str(neg_d_verdict.net_profit_wei),
                "execution_eligible": neg_d_verdict.execution_eligible,
                "release_permitted": neg_d_verdict.release_permitted,
            },
        }

    return assemble_drill_report(
        anvil_backend=anvil_backend,
        fork_url=fork_url,
        fork_block_number=fork_block_number,
        fork_block_hash=fork_block_hash,
        fork_block_timestamp=fork_block_timestamp,
        fork_base_fee_wei=fork_base_fee_wei,
        state_block_number=state_block_number,
        target_block=target_block,
        next_base_fee_wei=next_base_fee_wei,
        reth_address=reth_cs,
        reth_code_sha256=reth_code_sha256,
        reth_donor=chosen_donor,
        executor_address=executor_cs,
        minipools=resolved_minipools,
        reth_burn_wei=reth_burn_wei if not is_atomic else 0,
        bribe_wei=resolved_bribe_wei,
        policy=active_policy,
        admitted_scenario=admitted_scenario,
        negative_control_a=negative_control_a,
        negative_control_b=negative_control_b,
        negative_control_c=negative_control_c,
        negative_control_d=negative_control_d,
        executor=resolved_executor,
        hardfork=resolved_hardfork,
        synthetic_backrun_collateral_wei=synthetic_collateral_wei,
        ekubo_core_address=ekubo_cs if is_atomic else None,
        ekubo_code_sha256=ekubo_code_sha256,
        univ4_pool_manager_address=univ4_cs if is_atomic else None,
        univ4_code_sha256=univ4_code_sha256,
        univ3_pool_address=univ3_pool_cs if resolved_executor in _UNIV3_LEG_EXECUTORS else None,
        univ3_pool_code_sha256=univ3_pool_code_sha256,
        weth_address=weth_cs if resolved_executor in _UNIV3_LEG_EXECUTORS else None,
        weth_code_sha256=weth_code_sha256,
        wsteth_address=wsteth_cs if is_twohop else None,
        wsteth_code_sha256=wsteth_code_sha256,
        atomic_inputs=atomic_inputs,
        builder_probes=builder_probes,
        redacted_raw_txs=tuple(all_raw_txs),
    )


def run_pbs_bundle_fork_drill(
    *,
    out_path: Path,
    executor: str = "inventory",
    anvil_backend: str = "local",
    hardfork: str | None = None,
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int | None = None,
    minipools: tuple[str, ...] | None = None,
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int | None = None,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_donor: str | None = None,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    eth_swap_in_wei: int | None = None,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int | None = None,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int | None = None,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int | None = None,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int | None = None,
    twohop_max_eth_owed_wei: int | None = None,
    fund_reth_collateral_wei: int | None = None,
    min_reth_out_wei: int = 1,
    min_net_eth_wei: int = 1,
    max_bribe_wei: int | None = None,
    max_bribe_share_bps: int | None = None,
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
    probe_builders: bool = False,
    probe_method: BuilderProbeMethod = "HEAD",
    rpc_budget_db: Path | None = None,
) -> dict[str, Any]:
    """Validate all params first, launch loopback Anvil fork, execute 4 scenarios, write JSON."""
    # CRITICAL: Validate ALL arguments BEFORE checking local `anvil` / `docker` binaries.
    validated = validate_drill_params(
        executor=executor,
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=fork_block,
        minipools=minipools,
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        executor_reth_funding_wei=executor_reth_funding_wei,
        executor_eth_funding_wei=executor_eth_funding_wei,
        eth_swap_in_wei=eth_swap_in_wei,
        pool_config=pool_config,
        sqrt_ratio_limit=sqrt_ratio_limit,
        skip_ahead=skip_ahead,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ4_amount_specified=univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        univ3_pool=univ3_pool,
        weth_address=weth_address,
        univ3_reth_out_wei=univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=max_univ3_weth_in_wei,
        wsteth_address=wsteth_address,
        twohop_ekubo_pool_config=twohop_ekubo_pool_config,
        twohop_univ4_fee=twohop_univ4_fee,
        twohop_univ4_tick_spacing=twohop_univ4_tick_spacing,
        twohop_reth_out_wei=twohop_reth_out_wei,
        twohop_max_eth_owed_wei=twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        min_reth_out_wei=min_reth_out_wei,
        min_net_eth_wei=min_net_eth_wei,
        max_bribe_wei=max_bribe_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        startup_timeout_s=startup_timeout_s,
        probe_builders=probe_builders,
        probe_method=probe_method,
        rpc_budget_db=rpc_budget_db,
    )
    backend = resolve_anvil_backend(validated["anvil_backend"])
    resolved_executor: PbsExecutorMode = validated["executor"]

    builder_probes: tuple[BuilderProbeResult, ...] | None = None
    if probe_builders:
        if rpc_budget_db is None:
            raise ValueError("builder probes require a budget ledger")
        builder_probes = probe_builder_endpoints(
            DEFAULT_PBS_BUILDER_CATALOG,
            budget_path=rpc_budget_db,
            probe_method=probe_method,
        )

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
        deadline = time.monotonic() + validated["startup_timeout_s"]
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"anvil exited early ({proc.returncode})")
            if w3.is_connected():
                break
            time.sleep(0.1)
        if not w3.is_connected():
            raise RuntimeError(
                f"timed out waiting {validated['startup_timeout_s']}s for Anvil fork RPC"
            )

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=validated["fork_url"],
            executor=resolved_executor,
            hardfork=validated["hardfork"],
            artifacts_dir=artifacts_dir,
            reth_donor=reth_donor,
            minipools=validated["minipools"],
            reth_burn_wei=validated["reth_burn_wei"],
            bribe_wei=validated["bribe_wei"],
            executor_reth_funding_wei=validated["executor_reth_funding_wei"],
            executor_eth_funding_wei=validated["executor_eth_funding_wei"],
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            pool_config=("0x" + validated["pool_config"].hex())
            if resolved_executor in _DIRECT_EKUBO_LEG_EXECUTORS
            else _DEFAULT_EKUBO_POOL_CONFIG,
            sqrt_ratio_limit=validated["sqrt_ratio_limit"]
            if resolved_executor in _EKUBO_LEG_EXECUTORS
            else _DEFAULT_SQRT_RATIO_LIMIT,
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"]
            if resolved_executor in _UNIV4_LEG_EXECUTORS
            else _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
            univ3_pool=validated["univ3_pool"],
            weth_address=validated["weth_address"],
            univ3_reth_out_wei=validated["univ3_reth_out_wei"],
            univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"]
            if resolved_executor in _UNIV3_LEG_EXECUTORS
            else _DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
            max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
            wsteth_address=validated["wsteth_address"],
            twohop_ekubo_pool_config=("0x" + validated["twohop_ekubo_pool_config"].hex())
            if resolved_executor == WSTETH_TWO_HOP_EXECUTOR_MODE
            else _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
            fund_reth_collateral_wei=validated["fund_reth_collateral_wei"],
            min_reth_out_wei=validated["min_reth_out_wei"],
            min_net_eth_wei=validated["min_net_eth_wei"],
            policy=validated["policy"],
            use_access_list=use_access_list,
            builder_probes=builder_probes,
        )
    finally:
        commands.stop_anvil(proc, container_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report))
    return report


class _DrillArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass applying executor-aware defaults when flags are omitted."""

    def parse_known_args(  # type: ignore[override]
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        parsed, remainder = super().parse_known_args(args, namespace)
        defaults = resolve_executor_defaults(parsed.executor)
        if parsed.fork_block is None:
            parsed.fork_block = int(defaults["fork_block"])
        if parsed.minipools is None:
            parsed.minipools = str(defaults["minipools"])
        if parsed.bribe_wei is None:
            parsed.bribe_wei = int(defaults["bribe_wei"])
        if parsed.eth_swap_in_wei is None:
            parsed.eth_swap_in_wei = int(defaults["eth_swap_in_wei"])
        if parsed.univ4_amount_specified is None:
            parsed.univ4_amount_specified = int(defaults["univ4_amount_specified"])
        if parsed.univ3_pool is None:
            parsed.univ3_pool = str(defaults["univ3_pool"])
        if parsed.weth_address is None:
            parsed.weth_address = str(defaults["weth_address"])
        if parsed.univ3_reth_out_wei is None:
            parsed.univ3_reth_out_wei = int(defaults["univ3_reth_out_wei"])
        if parsed.max_univ3_weth_in_wei is None:
            parsed.max_univ3_weth_in_wei = int(defaults["max_univ3_weth_in_wei"])
        if parsed.wsteth_address is None:
            parsed.wsteth_address = str(defaults["wsteth_address"])
        if parsed.twohop_reth_out_wei is None:
            parsed.twohop_reth_out_wei = int(defaults["twohop_reth_out_wei"])
        if parsed.twohop_max_eth_owed_wei is None:
            parsed.twohop_max_eth_owed_wei = int(defaults["twohop_max_eth_owed_wei"])
        if parsed.fund_reth_collateral_wei is None:
            parsed.fund_reth_collateral_wei = int(defaults["fund_reth_collateral_wei"])
        return parsed, remainder


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the unified multi-executor PBS bundle fork drill."""
    parser = _DrillArgumentParser(description=__doc__)
    parser.add_argument(
        "--executor",
        choices=_SUPPORTED_EXECUTORS,
        default="inventory",
    )
    parser.add_argument(
        "--hardfork",
        choices=_SUPPORTED_HARDFORKS,
        default=None,
    )
    parser.add_argument(
        "--anvil-backend",
        choices=("local", "docker"),
        default="local",
    )
    parser.add_argument("--docker-image", type=str, default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", type=str, default=_DEFAULT_FORK_URL)
    parser.add_argument("--fork-block", type=int, default=None)
    parser.add_argument("--minipools", type=str, default=None)
    parser.add_argument("--reth-burn-wei", type=int, default=_DEFAULT_RETH_BURN_WEI)
    parser.add_argument("--bribe-wei", type=int, default=None)
    parser.add_argument("--eth-swap-in-wei", type=int, default=None)
    parser.add_argument("--pool-config", type=str, default=_DEFAULT_EKUBO_POOL_CONFIG)
    parser.add_argument("--sqrt-ratio-limit", type=str, default=_DEFAULT_SQRT_RATIO_LIMIT)
    parser.add_argument("--skip-ahead", type=int, default=0)
    parser.add_argument("--univ4-fee", type=int, default=_DEFAULT_UNIV4_FEE)
    parser.add_argument("--univ4-tick-spacing", type=int, default=_DEFAULT_UNIV4_TICK_SPACING)
    parser.add_argument(
        "--univ4-amount-specified",
        type=int,
        default=None,
    )
    parser.add_argument(
        "--univ4-sqrt-price-limit-x96",
        type=str,
        default=_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    )
    parser.add_argument("--univ3-pool", type=str, default=None)
    parser.add_argument("--weth-address", type=str, default=None)
    parser.add_argument("--univ3-reth-out-wei", type=int, default=None)
    parser.add_argument(
        "--univ3-sqrt-price-limit-x96",
        type=str,
        default=_DEFAULT_TRI_SPLIT_UNIV3_SQRT_PRICE_LIMIT_X96,
    )
    parser.add_argument("--max-univ3-weth-in-wei", type=int, default=None)
    parser.add_argument("--wsteth-address", type=str, default=None)
    parser.add_argument(
        "--twohop-ekubo-pool-config",
        type=str,
        default=_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    )
    parser.add_argument("--twohop-univ4-fee", type=int, default=_DEFAULT_TWOHOP_UNIV4_FEE)
    parser.add_argument(
        "--twohop-univ4-tick-spacing",
        type=int,
        default=_DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    )
    parser.add_argument("--twohop-reth-out-wei", type=int, default=None)
    parser.add_argument("--twohop-max-eth-owed-wei", type=int, default=None)
    parser.add_argument("--fund-reth-collateral-wei", type=int, default=None)
    parser.add_argument("--min-reth-out-wei", type=int, default=1)
    parser.add_argument("--min-net-eth-wei", type=int, default=1)
    parser.add_argument("--max-bribe-wei", type=int, default=None)
    parser.add_argument("--max-bribe-share-bps", type=int, default=None)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--reth-donor", type=str, default=None)
    parser.add_argument("--executor-reth-wei", type=int, default=_DEFAULT_EXECUTOR_RETH_WEI)
    parser.add_argument("--executor-eth-wei", type=int, default=_DEFAULT_EXECUTOR_ETH_WEI)
    parser.add_argument("--startup-timeout-s", type=int, default=_DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument("--probe-builders", action="store_true", default=False)
    parser.add_argument(
        "--probe-method",
        choices=("HEAD", "eth_chainId"),
        default="HEAD",
    )
    parser.add_argument("--rpc-budget-db", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    minipools = parse_minipools_arg(args.minipools)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    budget_path = (
        None
        if args.rpc_budget_db is None
        else (
            args.rpc_budget_db
            if args.rpc_budget_db.is_absolute()
            else _REPO_ROOT / args.rpc_budget_db
        )
    )
    report = run_pbs_bundle_fork_drill(
        out_path=out_path,
        executor=args.executor,
        anvil_backend=args.anvil_backend,
        hardfork=args.hardfork,
        docker_image=args.docker_image,
        fork_url=args.fork_url,
        fork_block=args.fork_block,
        minipools=minipools,
        reth_burn_wei=args.reth_burn_wei,
        bribe_wei=args.bribe_wei,
        artifacts_dir=args.artifacts_dir,
        reth_donor=args.reth_donor,
        executor_reth_funding_wei=args.executor_reth_wei,
        executor_eth_funding_wei=args.executor_eth_wei,
        eth_swap_in_wei=args.eth_swap_in_wei,
        pool_config=args.pool_config,
        sqrt_ratio_limit=args.sqrt_ratio_limit,
        skip_ahead=args.skip_ahead,
        univ4_fee=args.univ4_fee,
        univ4_tick_spacing=args.univ4_tick_spacing,
        univ4_amount_specified=args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=args.univ4_sqrt_price_limit_x96,
        univ3_pool=args.univ3_pool,
        weth_address=args.weth_address,
        univ3_reth_out_wei=args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=args.univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=args.max_univ3_weth_in_wei,
        wsteth_address=args.wsteth_address,
        twohop_ekubo_pool_config=args.twohop_ekubo_pool_config,
        twohop_univ4_fee=args.twohop_univ4_fee,
        twohop_univ4_tick_spacing=args.twohop_univ4_tick_spacing,
        twohop_reth_out_wei=args.twohop_reth_out_wei,
        twohop_max_eth_owed_wei=args.twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=args.fund_reth_collateral_wei,
        min_reth_out_wei=args.min_reth_out_wei,
        min_net_eth_wei=args.min_net_eth_wei,
        max_bribe_wei=args.max_bribe_wei,
        max_bribe_share_bps=args.max_bribe_share_bps,
        startup_timeout_s=args.startup_timeout_s,
        use_access_list=not args.no_access_list,
        probe_builders=args.probe_builders,
        probe_method=args.probe_method,
        rpc_budget_db=budget_path,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
