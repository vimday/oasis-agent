"""Unit & offline Osaka Anvil E2E tests for 3-path dynamic PBS drill (`run_reth_dynamic_pbs_drill`).

Covers:
1. CLI argument parsing & `main()` wiring for `--execute-inventory-onchain` (default `False`).
2. `validate_dynamic_drill_params` strict bool, warm dust sentinel (`inventory_reth_wei >=
   probe_size_reth_wei + 1`), max-minipool cap, and Wave 36 default-off backward compatibility.
3. Non-DEX `rETH` donor selection & impersonation funding (fail-closed DEX pool exclusion,
   exact post-transfer balance check, DEX contamination detection, cleanup on revert).
4. `OasisInventoryBurnExecutor` artifact validation & operator/minipool allowlist configuration.
5. `execute_and_verify_inventory_burn_on_w3` 0-wei residual verification across all 4 deltas
   (`executor_eth`, `executor_reth`, `coinbase`, `operator`), warm dust sentinel violation,
   canonical `TokensBurned` validation, revert handling, and base-fee mismatch detection.
6. Full 3-path on-chain execution (`atomic_wsteth_two_hop` + `atomic_ekubo` + `inventory`) via
   mocked loopback `Web3` (no Anvil required), proving Wave 36 default-off schema parity, Wave 38
   summary/scenario/deployed_contracts schema, raw-tx redaction, EIP-2930 access-list fallback,
   and fail-closed tamper rejection.
7. Real offline local Osaka Anvil E2E executing all 3 compiled Solidity paths when `anvil` and
   compiled Foundry artifacts are present.
"""

import copy
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_account import Account
from eth_account.typed_transactions import TypedTransaction
from eth_hash.auto import keccak
from hexbytes import HexBytes
from web3 import Web3
from web3.types import RPCEndpoint

from oasis_agent.fastpath import pbs_bundle
from oasis_agent.fastpath.pbs_bundle import (
    DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    DEFAULT_MAX_BRIBE_WEI,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ETHEREUM_MAINNET_CHAIN_ID,
    PbsBundleEnvelope,
    PbsBundlePolicy,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES,
    CANONICAL_ROCKET_INFLOW_CODEHASHES,
    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
    ROCKET_MEGAPOOL_CODEHASH,
    ROCKET_MINIPOOL_LEGACY_CODEHASH,
    ROCKET_MINIPOOL_V3_CODEHASH,
    ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    decode_inventory_burn_raw_fallback_calldata,
    encode_inventory_burn_raw_fallback_calldata,
)
from oasis_agent.fastpath.reth_minipool_scheduler import (
    BatchGasProfile,
    gas_profile_from_pbs_drill_report,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts import run_reth_dynamic_pbs_drill as drill_mod
from scripts.backtest_reth_inflow_events import _extract_verified_minipool_gas_benchmark
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    UNIV3_100_POOL_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_ADDRESS,
    _assert_no_floats,
    _sign_eip1559_tx,
)
from scripts.run_reth_dynamic_pbs_drill import (
    DRILL_SCHEMA,
    NON_DEX_RETH_DONOR_CANDIDATES,
    _classify_canonical_rocket_inflow_codehash,
    build_arg_parser,
    decode_revert_reason,
    deploy_and_configure_inventory_executor,
    deploy_atomic_executor_on_w3,
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
    encode_inventory_burn_exact_calldata,
    encode_inventory_burn_packed_calldata,
    execute_and_verify_inventory_burn_on_w3,
    fund_inventory_executor_reth_from_non_dex_donor,
    main,
    pack_atomic_ekubo_words,
    pack_atomic_wsteth_two_hop_words,
    pack_inventory_burn_words,
    run_dynamic_pbs_drill_on_w3,
    select_non_dex_reth_donor,
    validate_dynamic_drill_params,
    verify_and_fund_minipools_on_w3,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROBE_SIZE_WEI = 100_000_000_000_000_000
_EXCHANGE_RATE_WAD = 1_178_000_000_000_000_000
_ETH_REDEEMED_WEI = (_PROBE_SIZE_WEI * _EXCHANGE_RATE_WAD) // 10**18
_BRIBE_WEI = 100_000_000_000_000
_INVENTORY_RETH_WEI = 200_000_000_000_000_000
_TIMESTAMP_S = 1_766_500_000

_ATOMIC_EKUBO_SELECTOR = keccak(
    b"executeAtomicBurnEkubo((uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[]))"
)[:4]
_ATOMIC_EKUBO_PACKED_SELECTOR = keccak(b"executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)")[:4]
_ATOMIC_EKUBO_PACKED1_SELECTOR = keccak(
    b"executeAtomicBurnEkuboPacked1(bytes32,address,uint256,uint256)"
)[:4]
_ATOMIC_TWOHOP_SELECTOR = keccak(
    b"executeAtomicBurnWstethTwoHop((uint64,bytes32,uint96,uint32,(address,address,uint24,int24,address),uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
)[:4]
_ATOMIC_TWOHOP_PACKED_SELECTOR = keccak(
    b"executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)"
)[:4]
_ATOMIC_TWOHOP_PACKED1_SELECTOR = keccak(
    b"executeAtomicBurnWstethTwoHopPacked1(bytes32,address,uint256,uint256,uint256,uint256)"
)[:4]
_INVENTORY_EXACT_SELECTOR = keccak(
    b"executeInventoryBurnExact((uint64,uint256,uint256,uint256,uint256,address[]))"
)[:4]
_INVENTORY_PACKED_SELECTOR = keccak(b"executeInventoryBurnPacked(uint256,uint256)")[:4]
_INVENTORY_PACKED1_SELECTOR = keccak(b"executeInventoryBurnPacked1(uint256,uint256,address)")[:4]
_INVENTORY_PACKED2_SELECTOR = keccak(
    b"executeInventoryBurnPacked2(uint256,uint256,address,address)"
)[:4]


def _minimal_atomic_abi(
    *,
    include_packed: bool = False,
    include_allowlist_toggle: bool = False,
    include_canonical_codehash: bool = False,
) -> list[dict[str, Any]]:
    abi: list[dict[str, Any]] = [
        {
            "type": "constructor",
            "inputs": [
                {"name": "rethToken_", "type": "address"},
                {"name": "ekuboCore_", "type": "address"},
                {"name": "univ4PoolManager_", "type": "address"},
                {"name": "owner_", "type": "address"},
                {"name": "guardian_", "type": "address"},
                {"name": "treasury_", "type": "address"},
                {"name": "revenueSink_", "type": "address"},
            ],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setOperator",
            "inputs": [
                {"name": "operator", "type": "address"},
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setApprovedMinipool",
            "inputs": [
                {"name": "minipool", "type": "address"},
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setApprovedEkuboTwoHopPool",
            "inputs": [
                {"name": "token1", "type": "address"},
                {"name": "poolConfig", "type": "bytes32"},
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setApprovedUniV4Pool",
            "inputs": [
                {
                    "name": "key",
                    "type": "tuple",
                    "components": [
                        {"name": "currency0", "type": "address"},
                        {"name": "currency1", "type": "address"},
                        {"name": "fee", "type": "uint24"},
                        {"name": "tickSpacing", "type": "int24"},
                        {"name": "hooks", "type": "address"},
                    ],
                },
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "maxBribeWei",
            "inputs": [],
            "outputs": [{"name": "", "type": "uint256"}],
            "stateMutability": "view",
        },
        {
            "type": "function",
            "name": "setMaxBribeWei",
            "inputs": [{"name": "newMaxBribeWei", "type": "uint256"}],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "executeAtomicBurnEkubo",
            "inputs": [
                {
                    "name": "params",
                    "type": "tuple",
                    "components": [
                        {"name": "deadline", "type": "uint64"},
                        {"name": "poolConfig", "type": "bytes32"},
                        {"name": "sqrtRatioLimit", "type": "uint96"},
                        {"name": "swapAmount", "type": "int128"},
                        {"name": "skipAhead", "type": "uint32"},
                        {"name": "minRethOut", "type": "uint256"},
                        {"name": "bribeWei", "type": "uint256"},
                        {"name": "minNetEthAfterBribe", "type": "uint256"},
                        {"name": "minipools", "type": "address[]"},
                    ],
                }
            ],
            "outputs": [
                {"name": "rethBurned", "type": "uint256"},
                {"name": "ethOwed", "type": "uint256"},
                {"name": "ethRedeemed", "type": "uint256"},
                {"name": "netEth", "type": "uint256"},
            ],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "executeAtomicBurnUniV4",
            "inputs": [],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "locked_6416899205",
            "inputs": [{"name": "id", "type": "uint256"}],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "unlockCallback",
            "inputs": [{"name": "data", "type": "bytes"}],
            "outputs": [{"name": "", "type": "bytes"}],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "executeAtomicBurnWstethTwoHop",
            "inputs": [
                {
                    "name": "params",
                    "type": "tuple",
                    "components": [
                        {"name": "deadline", "type": "uint64"},
                        {"name": "ekuboPoolConfig", "type": "bytes32"},
                        {"name": "ekuboSqrtRatioLimit", "type": "uint96"},
                        {"name": "ekuboSkipAhead", "type": "uint32"},
                        {
                            "name": "uniV4PoolKey",
                            "type": "tuple",
                            "components": [
                                {"name": "currency0", "type": "address"},
                                {"name": "currency1", "type": "address"},
                                {"name": "fee", "type": "uint24"},
                                {"name": "tickSpacing", "type": "int24"},
                                {"name": "hooks", "type": "address"},
                            ],
                        },
                        {"name": "rethOut", "type": "uint128"},
                        {"name": "univ4SqrtPriceLimitX96", "type": "uint160"},
                        {"name": "maxEthOwed", "type": "uint256"},
                        {"name": "minRethOut", "type": "uint256"},
                        {"name": "bribeWei", "type": "uint256"},
                        {"name": "minNetEthAfterBribe", "type": "uint256"},
                        {"name": "minipools", "type": "address[]"},
                    ],
                }
            ],
            "outputs": [
                {"name": "rethBurned", "type": "uint256"},
                {"name": "ethOwed", "type": "uint256"},
                {"name": "ethRedeemed", "type": "uint256"},
                {"name": "netEth", "type": "uint256"},
            ],
            "stateMutability": "nonpayable",
        },
    ]
    if include_packed:
        abi.append(
            {
                "type": "function",
                "name": "executeAtomicBurnEkuboPacked",
                "inputs": [
                    {"name": "poolConfig", "type": "bytes32"},
                    {"name": "word0", "type": "uint256"},
                    {"name": "word1", "type": "uint256"},
                ],
                "outputs": [
                    {"name": "rethBurned", "type": "uint256"},
                    {"name": "ethProfit", "type": "uint256"},
                ],
                "stateMutability": "nonpayable",
            }
        )
        abi.append(
            {
                "type": "function",
                "name": "executeAtomicBurnEkuboPacked1",
                "inputs": [
                    {"name": "poolConfig", "type": "bytes32"},
                    {"name": "minipool", "type": "address"},
                    {"name": "word0", "type": "uint256"},
                    {"name": "word1", "type": "uint256"},
                ],
                "outputs": [
                    {"name": "rethBurned", "type": "uint256"},
                    {"name": "ethProfit", "type": "uint256"},
                ],
                "stateMutability": "nonpayable",
            }
        )
        abi.append(
            {
                "type": "function",
                "name": "executeAtomicBurnWstethTwoHopPacked",
                "inputs": [
                    {"name": "ekuboPoolConfig", "type": "bytes32"},
                    {"name": "word0", "type": "uint256"},
                    {"name": "word1", "type": "uint256"},
                    {"name": "word2", "type": "uint256"},
                    {"name": "word3", "type": "uint256"},
                ],
                "outputs": [
                    {"name": "rethBurned", "type": "uint256"},
                    {"name": "ethProfit", "type": "uint256"},
                ],
                "stateMutability": "nonpayable",
            }
        )
        abi.append(
            {
                "type": "function",
                "name": "executeAtomicBurnWstethTwoHopPacked1",
                "inputs": [
                    {"name": "ekuboPoolConfig", "type": "bytes32"},
                    {"name": "minipool", "type": "address"},
                    {"name": "word0", "type": "uint256"},
                    {"name": "word1", "type": "uint256"},
                    {"name": "word2", "type": "uint256"},
                    {"name": "word3", "type": "uint256"},
                ],
                "outputs": [
                    {"name": "rethBurned", "type": "uint256"},
                    {"name": "ethProfit", "type": "uint256"},
                ],
                "stateMutability": "nonpayable",
            }
        )
    if include_allowlist_toggle or include_canonical_codehash:
        abi.extend(
            [
                {
                    "type": "function",
                    "name": "setEnforceMinipoolAllowlist",
                    "inputs": [{"name": "enforced", "type": "bool"}],
                    "outputs": [],
                    "stateMutability": "nonpayable",
                },
                {
                    "type": "function",
                    "name": "enforceMinipoolAllowlist",
                    "inputs": [],
                    "outputs": [{"name": "", "type": "bool"}],
                    "stateMutability": "view",
                },
            ]
        )
    if include_canonical_codehash:
        abi.extend(
            [
                {
                    "type": "function",
                    "name": "setAllowCanonicalMinipoolCodehash",
                    "inputs": [{"name": "allowed", "type": "bool"}],
                    "outputs": [],
                    "stateMutability": "nonpayable",
                },
                {
                    "type": "function",
                    "name": "allowCanonicalMinipoolCodehash",
                    "inputs": [],
                    "outputs": [{"name": "", "type": "bool"}],
                    "stateMutability": "view",
                },
            ]
        )
    return abi


def _minimal_inventory_abi(
    *,
    include_packed: bool = False,
    include_set_sentinel: bool = True,
    include_fallback: bool = False,
    include_canonical_codehash: bool = False,
) -> list[dict[str, Any]]:
    abi: list[dict[str, Any]] = [
        {
            "type": "constructor",
            "inputs": [
                {"name": "rethToken_", "type": "address"},
                {"name": "owner_", "type": "address"},
                {"name": "guardian_", "type": "address"},
                {"name": "treasury_", "type": "address"},
                {"name": "revenueSink_", "type": "address"},
            ],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setOperator",
            "inputs": [
                {"name": "operator", "type": "address"},
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setApprovedMinipool",
            "inputs": [
                {"name": "minipool", "type": "address"},
                {"name": "allowed", "type": "bool"},
            ],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "setEnforceMinipoolAllowlist",
            "inputs": [{"name": "enforced", "type": "bool"}],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "enforceMinipoolAllowlist",
            "inputs": [],
            "outputs": [{"name": "", "type": "bool"}],
            "stateMutability": "view",
        },
        {
            "type": "function",
            "name": "maxBribeWei",
            "inputs": [],
            "outputs": [{"name": "", "type": "uint256"}],
            "stateMutability": "view",
        },
        {
            "type": "function",
            "name": "setMaxBribeWei",
            "inputs": [{"name": "newMaxBribeWei", "type": "uint256"}],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "minDustSentinelWei",
            "inputs": [],
            "outputs": [{"name": "", "type": "uint256"}],
            "stateMutability": "view",
        },
        {
            "type": "function",
            "name": "executeInventoryBurn",
            "inputs": [],
            "outputs": [],
            "stateMutability": "nonpayable",
        },
        {
            "type": "function",
            "name": "executeInventoryBurnExact",
            "inputs": [
                {
                    "name": "params",
                    "type": "tuple",
                    "components": [
                        {"name": "deadline", "type": "uint64"},
                        {"name": "rethBurnAmount", "type": "uint256"},
                        {"name": "minEthOut", "type": "uint256"},
                        {"name": "bribeWei", "type": "uint256"},
                        {"name": "minNetEthAfterBribe", "type": "uint256"},
                        {"name": "minipools", "type": "address[]"},
                    ],
                }
            ],
            "outputs": [{"name": "ethReceived", "type": "uint256"}],
            "stateMutability": "nonpayable",
        },
    ]
    if include_set_sentinel:
        abi.append(
            {
                "type": "function",
                "name": "setMinDustSentinelWei",
                "inputs": [{"name": "newSentinelWei", "type": "uint256"}],
                "outputs": [],
                "stateMutability": "nonpayable",
            }
        )
    if include_packed:
        abi.extend(
            [
                {
                    "type": "function",
                    "name": "executeInventoryBurnPacked",
                    "inputs": [
                        {"name": "word0", "type": "uint256"},
                        {"name": "word1", "type": "uint256"},
                    ],
                    "outputs": [{"name": "ethReceived", "type": "uint256"}],
                    "stateMutability": "nonpayable",
                },
                {
                    "type": "function",
                    "name": "executeInventoryBurnPacked1",
                    "inputs": [
                        {"name": "word0", "type": "uint256"},
                        {"name": "word1", "type": "uint256"},
                        {"name": "minipool", "type": "address"},
                    ],
                    "outputs": [{"name": "ethReceived", "type": "uint256"}],
                    "stateMutability": "nonpayable",
                },
                {
                    "type": "function",
                    "name": "executeInventoryBurnPacked2",
                    "inputs": [
                        {"name": "word0", "type": "uint256"},
                        {"name": "word1", "type": "uint256"},
                        {"name": "minipool0", "type": "address"},
                        {"name": "minipool1", "type": "address"},
                    ],
                    "outputs": [{"name": "ethReceived", "type": "uint256"}],
                    "stateMutability": "nonpayable",
                },
            ]
        )
    if include_fallback:
        abi.append({"type": "fallback", "stateMutability": "nonpayable"})
    if include_canonical_codehash:
        abi.extend(
            [
                {
                    "type": "function",
                    "name": "setAllowCanonicalMinipoolCodehash",
                    "inputs": [{"name": "allowed", "type": "bool"}],
                    "outputs": [],
                    "stateMutability": "nonpayable",
                },
                {
                    "type": "function",
                    "name": "allowCanonicalMinipoolCodehash",
                    "inputs": [],
                    "outputs": [{"name": "", "type": "bool"}],
                    "stateMutability": "view",
                },
            ]
        )
    return abi


def _write_fake_artifacts(
    root: Path,
    *,
    include_inventory: bool = True,
    inventory_bytecode: str = "0x6080604052",
    include_packed_abi: bool = False,
    include_atomic_packed_abi: bool = False,
    include_set_sentinel: bool = True,
    include_fallback_abi: bool = False,
    include_canonical_codehash_abi: bool = False,
    include_atomic_allowlist_abi: bool = False,
    include_atomic_canonical_codehash_abi: bool = False,
) -> None:
    atomic_path = root / "OasisAtomicRethBurnExecutor.sol" / "OasisAtomicRethBurnExecutor.json"
    atomic_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_path.write_text(
        json.dumps(
            {
                "abi": _minimal_atomic_abi(
                    include_packed=include_atomic_packed_abi,
                    include_allowlist_toggle=include_atomic_allowlist_abi,
                    include_canonical_codehash=include_atomic_canonical_codehash_abi,
                ),
                "bytecode": {"object": "0x6080604052aa"},
            }
        ),
        encoding="utf-8",
    )
    if include_inventory:
        inv_path = root / "OasisInventoryBurnExecutor.sol" / "OasisInventoryBurnExecutor.json"
        inv_path.parent.mkdir(parents=True, exist_ok=True)
        inv_path.write_text(
            json.dumps(
                {
                    "abi": _minimal_inventory_abi(
                        include_packed=include_packed_abi,
                        include_set_sentinel=include_set_sentinel,
                        include_fallback=include_fallback_abi,
                        include_canonical_codehash=include_canonical_codehash_abi,
                    ),
                    "bytecode": {"object": inventory_bytecode},
                }
            ),
            encoding="utf-8",
        )


def _pad32_addr(addr: str) -> bytes:
    return b"\x00" * 12 + bytes.fromhex(normalize_address(addr)[2:])


def _make_tokens_burned_log(
    *,
    reth_addr: str,
    burner_addr: str,
    reth_amount_wei: int,
    eth_amount_wei: int,
    timestamp_s: int = _TIMESTAMP_S,
) -> dict[str, Any]:
    return {
        "address": Web3.to_checksum_address(normalize_address(reth_addr)),
        "topics": [
            bytes.fromhex(TOKENS_BURNED_TOPIC0[2:]),
            _pad32_addr(burner_addr),
        ],
        "data": abi_encode(
            ["uint256", "uint256", "uint256"],
            [reth_amount_wei, eth_amount_wei, timestamp_s],
        ),
    }


def _make_ekubo_log(
    *,
    ekubo_addr: str,
    sender_addr: str,
    pool_id_hex: str,
    delta0: int,
    delta1: int,
) -> dict[str, Any]:
    data = (
        bytes.fromhex(normalize_address(sender_addr)[2:])
        + bytes.fromhex(pool_id_hex.removeprefix("0x"))
        + int(delta0).to_bytes(16, "big", signed=True)
        + int(delta1).to_bytes(16, "big", signed=True)
    )
    return {
        "address": Web3.to_checksum_address(normalize_address(ekubo_addr)),
        "topics": [],
        "data": data,
    }


def _make_erc20_transfer_log(
    *,
    token_addr: str,
    from_addr: str,
    to_addr: str,
    amount_wei: int,
) -> dict[str, Any]:
    return {
        "address": Web3.to_checksum_address(normalize_address(token_addr)),
        "topics": [
            bytes.fromhex(ERC20_TRANSFER_TOPIC0[2:]),
            _pad32_addr(from_addr),
            _pad32_addr(to_addr),
        ],
        "data": abi_encode(["uint256"], [amount_wei]),
    }


def _make_univ4_swap_log(
    *,
    univ4_addr: str,
    pool_id_hex: str,
    sender_addr: str,
    amount0: int,
    amount1: int,
) -> dict[str, Any]:
    return {
        "address": Web3.to_checksum_address(normalize_address(univ4_addr)),
        "topics": [
            bytes.fromhex(UNIV4_SWAP_TOPIC0[2:]),
            bytes.fromhex(pool_id_hex.removeprefix("0x")),
            _pad32_addr(sender_addr),
        ],
        "data": abi_encode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            [amount0, amount1, 79_228_162_514_264_337_593_543_950_336, 10**18, 0, 100],
        ),
    }


class _MockThreePathWeb3:
    """Deterministic loopback fake ``Web3`` supporting all 3 on-chain paths & fault injection."""

    def __init__(
        self,
        *,
        direct_eth_in_wei: int = 116_020_000_000_000_000,
        twohop_eth_in_wei: int = 116_011_000_000_000_000,
        twohop_wsteth_wei: int = 95_090_983_606_557_377,
        exchange_rate_wad: int = _EXCHANGE_RATE_WAD,
        donor_address: str = NON_DEX_RETH_DONOR_CANDIDATES[0],
        donor_reth_balance_wei: int = 10 * 10**18,
        inv_gas_used: int = 108_420,
        ekubo_gas_used: int = 198_123,
        twohop_gas_used: int = 271_555,
        access_list_supported: bool = True,
        inv_access_list_supported: bool = True,
        inv_min_dust_sentinel_wei: int = 1,
        # Optional fault injection knobs for negative tests.
        inv_status: int = 1,
        inv_executor_eth_tamper_wei: int = 0,
        inv_executor_reth_tamper_wei: int = 0,
        inv_coinbase_tamper_wei: int = 0,
        inv_operator_tamper_wei: int = 0,
        inv_emit_tokens_burned: bool = True,
        inv_tokens_burned_burner_override: str | None = None,
        inv_tokens_burned_reth_override: int | None = None,
        inv_tokens_burned_eth_override: int | None = None,
        inv_block_base_fee_override: int | None = None,
        contaminate_dex_on_fund: bool = False,
        eoa_addresses: Sequence[str] = (),
        minipool_gas_increment: int = 0,
        minipool_distribute_on_burn: bool = False,
        reverting_minipools: dict[str, bytes] | None = None,
        canonical_codehash_minipools: Sequence[str] = (),
        code_by_address: dict[str, bytes] | None = None,
        atomic_allowlist_enforced: bool = True,
        atomic_canonical_readback_false: bool = False,
    ) -> None:
        self._encoder_w3 = Web3()
        self.direct_eth_in_wei = direct_eth_in_wei
        self.twohop_eth_in_wei = twohop_eth_in_wei
        self.twohop_wsteth_wei = twohop_wsteth_wei
        self.exchange_rate_wad = exchange_rate_wad
        self.inv_gas_used = inv_gas_used
        self.ekubo_gas_used = ekubo_gas_used
        self.twohop_gas_used = twohop_gas_used
        self.access_list_supported = access_list_supported
        self.inv_access_list_supported = inv_access_list_supported
        self.inv_min_dust_sentinel_wei = inv_min_dust_sentinel_wei
        self.inv_status = inv_status
        self.inv_executor_eth_tamper_wei = inv_executor_eth_tamper_wei
        self.inv_executor_reth_tamper_wei = inv_executor_reth_tamper_wei
        self.inv_coinbase_tamper_wei = inv_coinbase_tamper_wei
        self.inv_operator_tamper_wei = inv_operator_tamper_wei
        self.inv_emit_tokens_burned = inv_emit_tokens_burned
        self.inv_tokens_burned_burner_override = inv_tokens_burned_burner_override
        self.inv_tokens_burned_reth_override = inv_tokens_burned_reth_override
        self.inv_tokens_burned_eth_override = inv_tokens_burned_eth_override
        self.inv_block_base_fee_override = inv_block_base_fee_override
        self.contaminate_dex_on_fund = contaminate_dex_on_fund
        self.eoa_addresses: set[str] = {normalize_address(a) for a in eoa_addresses}
        self.minipool_gas_increment = minipool_gas_increment
        self.minipool_distribute_on_burn = minipool_distribute_on_burn
        self.reverting_minipools: dict[str, bytes] = (
            {normalize_address(k): bytes(v) for k, v in reverting_minipools.items()}
            if reverting_minipools
            else {}
        )
        self.canonical_codehash_minipools: set[str] = {
            normalize_address(a) for a in canonical_codehash_minipools
        }
        self.code_by_address: dict[str, bytes] = (
            {normalize_address(k): bytes(v) for k, v in code_by_address.items()}
            if code_by_address
            else {}
        )
        self.atomic_allowlist_enforced: bool = atomic_allowlist_enforced
        self.atomic_allow_canonical_codehash: bool = False
        self.atomic_canonical_readback_false: bool = atomic_canonical_readback_false
        self.atomic_approved_minipools: set[str] = set()
        self.atomic_operators: set[str] = set()
        self.atomic_setup_calls: list[str] = []

        self.eth_balances: dict[str, int] = {
            normalize_address(ROCKET_TOKEN_RETH_ADDRESS): 10 * 10**18,
        }
        self.reth_balances: dict[str, int] = {
            normalize_address(donor_address): donor_reth_balance_wei,
            normalize_address(EKUBO_CORE_ADDRESS): 50 * 10**18,
            normalize_address(UNIV4_POOL_MANAGER_ADDRESS): 50 * 10**18,
        }
        self.wsteth_balances: dict[str, int] = {}
        self.nonces: dict[str, int] = {}
        self.coinbase_addr: str = normalize_address("0x000000000000000000000000000000000000cafe")
        self.impersonated: set[str] = set()
        self.impersonation_history: list[tuple[str, str]] = []
        self.next_base_fee_wei: int = 100_000_000
        self.block_number: int = 26_715_160
        self.blocks: dict[int, dict[str, Any]] = {
            self.block_number: {
                "number": self.block_number,
                "hash": keccak(b"mock-fork-block-26715160"),
                "timestamp": _TIMESTAMP_S,
                "baseFeePerGas": 100_000_000,
            }
        }
        self.snapshots: dict[str, dict[str, Any]] = {}
        self._snap_seq: int = 0
        self._tx_seq: int = 0
        self.receipts: dict[bytes, dict[str, Any]] = {}
        self.sent_raw_txs: list[str] = []
        self.deployed_atomic_addr: str | None = None
        self.deployed_inventory_addr: str | None = None
        self.inv_allowlist_enforced: bool = True
        self.inv_allow_canonical_codehash: bool = False
        self.inv_approved_minipools: set[str] = set()
        self.inv_operators: set[str] = set()
        self.inv_max_bribe_wei: int = DEFAULT_MAX_BRIBE_WEI
        self.atomic_max_bribe_wei: int = DEFAULT_MAX_BRIBE_WEI
        self.inv_setup_calls: list[str] = []
        self.last_inv_selector: bytes | None = None
        self.last_inv_raw_fallback_mode: int | None = None
        self.last_inv_calldata_bytes: int | None = None
        self.last_inv_packed_minipool: str | None = None
        self.last_inv_packed_minipools: tuple[str, ...] = ()
        self.last_atomic_ekubo_selector: bytes | None = None
        self.last_atomic_ekubo_calldata_bytes: int | None = None
        self.last_atomic_ekubo_pool_config: bytes | None = None
        self.last_atomic_ekubo_packed_minipool: str | None = None
        self.last_atomic_twohop_selector: bytes | None = None
        self.last_atomic_twohop_calldata_bytes: int | None = None
        self.last_atomic_twohop_pool_config: bytes | None = None
        self.last_atomic_twohop_packed_minipool: str | None = None

        self.provider = _MockProvider(self)
        self.eth = _MockEth(self)

    def _next_tx_hash(self) -> bytes:
        self._tx_seq += 1
        return keccak(f"mock-tx-{self._tx_seq}".encode())

    def _snapshot_state(self) -> str:
        self._snap_seq += 1
        snap_id = hex(self._snap_seq)
        self.snapshots[snap_id] = {
            "eth_balances": dict(self.eth_balances),
            "reth_balances": dict(self.reth_balances),
            "wsteth_balances": dict(self.wsteth_balances),
            "nonces": dict(self.nonces),
            "coinbase_addr": self.coinbase_addr,
            "next_base_fee_wei": self.next_base_fee_wei,
            "block_number": self.block_number,
            "blocks": copy.deepcopy(self.blocks),
        }
        return snap_id

    def _revert_state(self, snap_id: str) -> bool:
        snap = self.snapshots.get(snap_id)
        if snap is None:
            return False
        self.eth_balances = dict(snap["eth_balances"])
        self.reth_balances = dict(snap["reth_balances"])
        self.wsteth_balances = dict(snap["wsteth_balances"])
        self.nonces = dict(snap["nonces"])
        self.coinbase_addr = str(snap["coinbase_addr"])
        self.next_base_fee_wei = int(snap["next_base_fee_wei"])
        self.block_number = int(snap["block_number"])
        self.blocks = copy.deepcopy(snap["blocks"])
        return True

    def _mine_block(self, base_fee_wei: int) -> int:
        self.block_number += 1
        self.blocks[self.block_number] = {
            "number": self.block_number,
            "hash": keccak(f"mock-block-{self.block_number}".encode()),
            "timestamp": _TIMESTAMP_S + (self.block_number - 26_715_160) * 12,
            "baseFeePerGas": base_fee_wei,
        }
        return self.block_number


class _MockProvider:
    def __init__(self, host: _MockThreePathWeb3) -> None:
        self._host = host
        self.endpoint_uri = "http://127.0.0.1:8545"

    def make_request(self, method: RPCEndpoint, params: Sequence[Any]) -> dict[str, Any]:
        m = str(method)
        if m == "anvil_setBalance":
            addr = normalize_address(str(params[0]))
            self._host.eth_balances[addr] = int(str(params[1]), 16)
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_setCoinbase":
            self._host.coinbase_addr = normalize_address(str(params[0]))
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_impersonateAccount":
            addr = normalize_address(str(params[0]))
            self._host.impersonated.add(addr)
            self._host.impersonation_history.append(("start", addr))
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_stopImpersonatingAccount":
            addr = normalize_address(str(params[0]))
            self._host.impersonated.discard(addr)
            self._host.impersonation_history.append(("stop", addr))
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_setNextBlockBaseFeePerGas":
            self._host.next_base_fee_wei = int(str(params[0]), 16)
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "evm_snapshot":
            return {"jsonrpc": "2.0", "id": 1, "result": self._host._snapshot_state()}
        if m == "evm_revert":
            return {"jsonrpc": "2.0", "id": 1, "result": self._host._revert_state(str(params[0]))}
        if m == "eth_createAccessList":
            tx_to = normalize_address(str(params[0].get("to", ""))) if params else ""
            is_inv_target = (
                self._host.deployed_inventory_addr is not None
                and tx_to == self._host.deployed_inventory_addr
            )
            if not self._host.access_list_supported or (
                is_inv_target and not self._host.inv_access_list_supported
            ):
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": -32601, "message": "method eth_createAccessList not found"},
                }
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "accessList": [
                        {
                            "address": Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
                            "storageKeys": ["0x" + "00" * 31 + "01"],
                        }
                    ],
                    "gasUsed": hex(105_000),
                },
            }
        if m == "eth_call":
            tx_obj = params[0]
            data_hex = str(tx_obj["data"])
            raw = bytes.fromhex(data_hex.removeprefix("0x"))
            sel = raw[:4]
            eth_redeemed = (_PROBE_SIZE_WEI * self._host.exchange_rate_wad) // 10**18
            tx_to_norm = normalize_address(str(tx_obj.get("to", ""))) if tx_obj.get("to") else ""
            if (
                self._host.deployed_inventory_addr is not None
                and tx_to_norm == self._host.deployed_inventory_addr
                and len(raw)
                in (
                    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
                    INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
                    INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
                )
                and raw[0] in (0, 1, 2)
            ):
                decoded_fb = decode_inventory_burn_raw_fallback_calldata(data_hex)
                for p_mp in decoded_fb["minipools"]:
                    if p_mp in self._host.reverting_minipools:
                        return {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {
                                "code": 3,
                                "message": "execution reverted",
                                "data": "0x" + self._host.reverting_minipools[p_mp].hex(),
                            },
                        }
                    canonical_ok = (
                        self._host.inv_allow_canonical_codehash
                        and p_mp in self._host.canonical_codehash_minipools
                    )
                    allowlist_ok = p_mp in self._host.inv_approved_minipools
                    if self._host.inv_allowlist_enforced and not (canonical_ok or allowlist_ok):
                        unapproved_sel = keccak(b"UnapprovedMinipool(address)")[:4]
                        err_data = unapproved_sel + abi_encode(["address"], [p_mp])
                        return {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {
                                "code": 3,
                                "message": "execution reverted",
                                "data": "0x" + err_data.hex(),
                            },
                        }
            if sel in (
                _INVENTORY_PACKED1_SELECTOR,
                _INVENTORY_PACKED2_SELECTOR,
                _ATOMIC_EKUBO_PACKED1_SELECTOR,
                _ATOMIC_TWOHOP_PACKED1_SELECTOR,
            ):
                probe_mps: list[str] = []
                if sel == _INVENTORY_PACKED1_SELECTOR:
                    _, _, mp_r = abi_decode(["uint256", "uint256", "address"], raw[4:])
                    probe_mps = [normalize_address(str(mp_r))]
                elif sel == _INVENTORY_PACKED2_SELECTOR:
                    _, _, mp0_r, mp1_r = abi_decode(
                        ["uint256", "uint256", "address", "address"], raw[4:]
                    )
                    probe_mps = [normalize_address(str(mp0_r)), normalize_address(str(mp1_r))]
                elif sel == _ATOMIC_EKUBO_PACKED1_SELECTOR:
                    _, mp_r, _, _ = abi_decode(
                        ["bytes32", "address", "uint256", "uint256"], raw[4:]
                    )
                    probe_mps = [normalize_address(str(mp_r))]
                elif sel == _ATOMIC_TWOHOP_PACKED1_SELECTOR:
                    _, mp_r, _, _, _, _ = abi_decode(
                        ["bytes32", "address", "uint256", "uint256", "uint256", "uint256"],
                        raw[4:],
                    )
                    probe_mps = [normalize_address(str(mp_r))]
                for p_mp in probe_mps:
                    if p_mp in self._host.reverting_minipools:
                        return {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {
                                "code": 3,
                                "message": "execution reverted",
                                "data": "0x" + self._host.reverting_minipools[p_mp].hex(),
                            },
                        }
                    if sel in (_ATOMIC_EKUBO_PACKED1_SELECTOR, _ATOMIC_TWOHOP_PACKED1_SELECTOR):
                        canonical_ok = (
                            self._host.atomic_allow_canonical_codehash
                            and p_mp in self._host.canonical_codehash_minipools
                        )
                        allowlist_ok = p_mp in self._host.atomic_approved_minipools
                        if self._host.atomic_allowlist_enforced and not (
                            canonical_ok or allowlist_ok
                        ):
                            unapproved_sel = keccak(b"UnapprovedMinipool(address)")[:4]
                            err_data = unapproved_sel + abi_encode(["address"], [p_mp])
                            return {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "error": {
                                    "code": 3,
                                    "message": "execution reverted",
                                    "data": "0x" + err_data.hex(),
                                },
                            }
            if sel == _ATOMIC_EKUBO_SELECTOR:
                owed = self._host.direct_eth_in_wei
                if owed >= eth_redeemed:
                    err_sel = keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4]
                    err_data = err_sel + abi_encode(["uint256", "uint256"], [eth_redeemed, owed])
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {
                            "code": 3,
                            "message": "execution reverted",
                            "data": "0x" + err_data.hex(),
                        },
                    }
                encoded = abi_encode(
                    ["uint256", "uint256", "uint256", "uint256"],
                    [_PROBE_SIZE_WEI, owed, eth_redeemed, max(0, eth_redeemed - owed)],
                )
                return {"jsonrpc": "2.0", "id": 1, "result": "0x" + encoded.hex()}
            if sel == _ATOMIC_TWOHOP_SELECTOR:
                owed = self._host.twohop_eth_in_wei
                if owed >= eth_redeemed:
                    err_sel = keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4]
                    err_data = err_sel + abi_encode(["uint256", "uint256"], [eth_redeemed, owed])
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {
                            "code": 3,
                            "message": "execution reverted",
                            "data": "0x" + err_data.hex(),
                        },
                    }
                encoded = abi_encode(
                    ["uint256", "uint256", "uint256", "uint256"],
                    [_PROBE_SIZE_WEI, owed, eth_redeemed, max(0, eth_redeemed - owed)],
                )
                return {"jsonrpc": "2.0", "id": 1, "result": "0x" + encoded.hex()}
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {"code": -32000, "message": f"unexpected eth_call selector {sel.hex()}"},
            }
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": f"unsupported RPC method: {m}"},
        }


class _MockFunctionCall:
    def __init__(
        self,
        host: _MockThreePathWeb3,
        *,
        contract_addr: str | None,
        abi: list[dict[str, Any]],
        bytecode: str | None,
        fn_name: str,
        args: tuple[Any, ...],
    ) -> None:
        self._host = host
        self._contract_addr = contract_addr
        self._abi = abi
        self._bytecode = bytecode
        self._fn_name = fn_name
        self._args = args

    def _real_fn(self) -> Any:
        c = self._host._encoder_w3.eth.contract(abi=self._abi, bytecode=self._bytecode)
        if self._fn_name == "__constructor__":
            return c.constructor(*self._args)
        return getattr(c.functions, self._fn_name)(*self._args)

    def _encode_transaction_data(self) -> str:
        encoded = self._real_fn()._encode_transaction_data()
        return ("0x" + encoded.hex()) if isinstance(encoded, bytes) else str(encoded)

    def build_transaction(self, tx_params: dict[str, Any]) -> dict[str, Any]:
        out = dict(tx_params)
        if self._fn_name == "__constructor__":
            real_tx = self._real_fn().build_transaction(
                {
                    "chainId": int(tx_params.get("chainId", ETHEREUM_MAINNET_CHAIN_ID)),
                    "nonce": int(tx_params.get("nonce", 0)),
                    "gas": int(tx_params.get("gas", 5_000_000)),
                    "maxFeePerGas": int(tx_params.get("maxFeePerGas", 2_000_000_000)),
                    "maxPriorityFeePerGas": int(tx_params.get("maxPriorityFeePerGas", 0)),
                }
            )
            out["data"] = real_tx["data"]
        else:
            out["to"] = (
                Web3.to_checksum_address(self._contract_addr)
                if self._contract_addr is not None
                else None
            )
            out["data"] = self._encode_transaction_data()
        return out

    def call(self) -> Any:
        addr_norm = (
            normalize_address(self._contract_addr) if self._contract_addr is not None else ""
        )
        if self._fn_name == "getExchangeRate":
            return self._host.exchange_rate_wad
        if self._fn_name == "getEthValue":
            return (int(self._args[0]) * self._host.exchange_rate_wad) // 10**18
        if self._fn_name == "getTotalCollateral":
            return self._host.eth_balances.get(addr_norm, 0)
        if self._fn_name == "balanceOf":
            target = normalize_address(str(self._args[0]))
            if addr_norm == normalize_address(ROCKET_TOKEN_RETH_ADDRESS):
                return self._host.reth_balances.get(target, 0)
            if addr_norm == normalize_address(WSTETH_ADDRESS):
                return self._host.wsteth_balances.get(target, 0)
            return 0
        if self._fn_name == "maxBribeWei":
            if addr_norm == self._host.deployed_inventory_addr:
                return self._host.inv_max_bribe_wei
            return self._host.atomic_max_bribe_wei
        if self._fn_name == "enforceMinipoolAllowlist":
            if addr_norm == self._host.deployed_inventory_addr:
                return self._host.inv_allowlist_enforced
            return self._host.atomic_allowlist_enforced
        if self._fn_name == "allowCanonicalMinipoolCodehash":
            if addr_norm == self._host.deployed_inventory_addr:
                return self._host.inv_allow_canonical_codehash
            if self._host.atomic_canonical_readback_false:
                return False
            return self._host.atomic_allow_canonical_codehash
        if self._fn_name == "minDustSentinelWei":
            return self._host.inv_min_dust_sentinel_wei
        raise RuntimeError(f"unexpected mock call: {self._fn_name}")


class _MockFunctionsNamespace:
    def __init__(self, contract: _MockContract) -> None:
        self._contract = contract

    def __getattr__(self, name: str) -> Any:
        def _builder(*args: Any) -> _MockFunctionCall:
            return _MockFunctionCall(
                self._contract._host,
                contract_addr=self._contract.address,
                abi=self._contract.abi,
                bytecode=self._contract.bytecode,
                fn_name=name,
                args=args,
            )

        return _builder


class _MockContract:
    def __init__(
        self,
        host: _MockThreePathWeb3,
        *,
        address: str | None = None,
        abi: list[dict[str, Any]],
        bytecode: str | None = None,
    ) -> None:
        self._host = host
        self.address = address
        self.abi = abi
        self.bytecode = bytecode
        self.functions = _MockFunctionsNamespace(self)

    def constructor(self, *args: Any) -> _MockFunctionCall:
        return _MockFunctionCall(
            self._host,
            contract_addr=None,
            abi=self.abi,
            bytecode=self.bytecode,
            fn_name="__constructor__",
            args=args,
        )


class _MockEth:
    def __init__(self, host: _MockThreePathWeb3) -> None:
        self._host = host
        self.chain_id = ETHEREUM_MAINNET_CHAIN_ID

    def get_block(self, block_id: str | int) -> dict[str, Any]:
        if block_id == "latest":
            return self._host.blocks[self._host.block_number]
        return self._host.blocks[int(block_id)]

    def get_code(self, addr: str) -> bytes:
        addr_norm = normalize_address(addr)
        if addr_norm in self._host.eoa_addresses:
            return b""
        if addr_norm in self._host.code_by_address:
            return self._host.code_by_address[addr_norm]
        return b"\x60\x80\x60\x40\x52"

    def get_balance(self, addr: str) -> int:
        return self._host.eth_balances.get(normalize_address(addr), 0)

    def get_transaction_count(self, addr: str) -> int:
        return self._host.nonces.get(normalize_address(addr), 0)

    def contract(
        self,
        *,
        address: str | None = None,
        abi: list[dict[str, Any]],
        bytecode: str | None = None,
    ) -> _MockContract:
        return _MockContract(self._host, address=address, abi=abi, bytecode=bytecode)

    def send_transaction(self, tx: dict[str, Any]) -> bytes:
        sender = normalize_address(str(tx["from"]))
        if sender not in self._host.impersonated:
            raise RuntimeError(f"send_transaction from non-impersonated account {sender}")
        to_norm = normalize_address(str(tx["to"]))
        if to_norm != normalize_address(ROCKET_TOKEN_RETH_ADDRESS):
            raise RuntimeError(f"unexpected impersonated tx target {to_norm}")
        raw = bytes.fromhex(str(tx["data"]).removeprefix("0x"))
        # ERC-20 transfer(address,uint256)
        recipient, amount = abi_decode(["address", "uint256"], raw[4:])
        recip_norm = normalize_address(str(recipient))
        amt_i = int(amount)
        bal = self._host.reth_balances.get(sender, 0)
        tx_hash = self._host._next_tx_hash()
        blk = self._host._mine_block(self._host.next_base_fee_wei)
        self._host.nonces[sender] = self._host.nonces.get(sender, 0) + 1
        if bal < amt_i:
            self._host.receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "blockNumber": blk,
                "status": 0,
                "gasUsed": 35_000,
                "effectiveGasPrice": self._host.next_base_fee_wei,
                "logs": [],
            }
            return tx_hash
        self._host.reth_balances[sender] = bal - amt_i
        self._host.reth_balances[recip_norm] = self._host.reth_balances.get(recip_norm, 0) + amt_i
        if self._host.contaminate_dex_on_fund:
            ek_norm = normalize_address(EKUBO_CORE_ADDRESS)
            self._host.reth_balances[ek_norm] = self._host.reth_balances.get(ek_norm, 0) - 1
        self._host.receipts[tx_hash] = {
            "transactionHash": tx_hash,
            "blockNumber": blk,
            "status": 1,
            "gasUsed": 52_000,
            "effectiveGasPrice": self._host.next_base_fee_wei,
            "logs": [],
        }
        return tx_hash

    def send_raw_transaction(self, raw_bytes: bytes) -> bytes:
        raw_hex = "0x" + bytes(raw_bytes).hex()
        self._host.sent_raw_txs.append(raw_hex)
        sender = normalize_address(Account.recover_transaction(raw_bytes))
        typed_tx = TypedTransaction.from_bytes(HexBytes(raw_bytes))
        tx_dict = typed_tx.as_dict()
        raw_to = tx_dict.get("to")
        to_norm = (
            normalize_address("0x" + raw_to.hex())
            if isinstance(raw_to, bytes) and len(raw_to) == 20
            else (normalize_address(raw_to) if isinstance(raw_to, str) and raw_to else "")
        )
        raw_data = tx_dict.get("data", b"")
        data_bytes = (
            bytes(raw_data)
            if isinstance(raw_data, bytes)
            else bytes.fromhex(str(raw_data).removeprefix("0x"))
        )
        tx_hash = self._host._next_tx_hash()
        self._host.nonces[sender] = self._host.nonces.get(sender, 0) + 1

        # Contract deployment transaction
        if not to_norm:
            blk = self._host._mine_block(self._host.next_base_fee_wei)
            if data_bytes.startswith(bytes.fromhex("6080604052aa")):
                addr = normalize_address("0x000000000000000000000000000000000000a701")
                self._host.deployed_atomic_addr = addr
            else:
                addr = normalize_address("0x0000000000000000000000000000000000001a02")
                self._host.deployed_inventory_addr = addr
            self._host.receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "blockNumber": blk,
                "status": 1,
                "gasUsed": 1_200_000,
                "effectiveGasPrice": self._host.next_base_fee_wei,
                "contractAddress": Web3.to_checksum_address(addr),
                "logs": [],
            }
            return tx_hash

        sel = data_bytes[:4]

        # Atomic two-hop execution (580B struct, 164B 0d packed, or 196B 1d packed)
        if to_norm == self._host.deployed_atomic_addr and sel in (
            _ATOMIC_TWOHOP_SELECTOR,
            _ATOMIC_TWOHOP_PACKED_SELECTOR,
            _ATOMIC_TWOHOP_PACKED1_SELECTOR,
        ):
            self._host.last_atomic_twohop_selector = sel
            self._host.last_atomic_twohop_calldata_bytes = len(data_bytes)
            self._host.last_atomic_twohop_packed_minipool = None
            if sel in (_ATOMIC_TWOHOP_PACKED_SELECTOR, _ATOMIC_TWOHOP_PACKED1_SELECTOR):
                if sel == _ATOMIC_TWOHOP_PACKED_SELECTOR:
                    if len(data_bytes) != 164:
                        raise RuntimeError(
                            f"packed 0d two-hop calldata must be 164 bytes, got {len(data_bytes)}"
                        )
                    pool_cfg_raw, w0_raw, w1_raw, w2_raw, w3_raw = abi_decode(
                        ["bytes32", "uint256", "uint256", "uint256", "uint256"], data_bytes[4:]
                    )
                else:
                    if len(data_bytes) != 196:
                        raise RuntimeError(
                            f"packed 1d two-hop calldata must be 196 bytes, got {len(data_bytes)}"
                        )
                    pool_cfg_raw, mp_raw, w0_raw, w1_raw, w2_raw, w3_raw = abi_decode(
                        ["bytes32", "address", "uint256", "uint256", "uint256", "uint256"],
                        data_bytes[4:],
                    )
                    mp_norm = normalize_address(str(mp_raw))
                    if mp_norm == "0x0000000000000000000000000000000000000000":
                        raise RuntimeError("packed 1d atomic two-hop minipool must not be zero")
                    self._host.last_atomic_twohop_packed_minipool = mp_norm
                pool_cfg_bytes = bytes(pool_cfg_raw)
                if pool_cfg_bytes == b"\x00" * 32 or pool_cfg_bytes[:20] != b"\x00" * 20:
                    raise RuntimeError("packed atomic two-hop invalid ekuboPoolConfig")
                self._host.last_atomic_twohop_pool_config = pool_cfg_bytes
                w0, w1, w2, w3 = int(w0_raw), int(w1_raw), int(w2_raw), int(w3_raw)
                if (w0 >> 239) != 0 or (w3 >> 224) != 0:
                    raise RuntimeError("packed atomic two-hop reserved bits non-zero")
                mask96 = (1 << 96) - 1
                interm_addr = f"0x{(w0 & ((1 << 160) - 1)):040x}"
                if interm_addr != normalize_address(WSTETH_ADDRESS):
                    raise RuntimeError(f"unexpected two-hop intermediate token {interm_addr}")
                reth_out_i = w1 & mask96
                ekubo_sqrt_i = (w1 >> 96) & mask96
                bribe_i = w1 >> 192
                max_eth_i = w2 & mask96
                min_reth_i = (w2 >> 96) & mask96
                if reth_out_i <= 0 or ekubo_sqrt_i <= 0 or max_eth_i <= 0 or min_reth_i <= 0:
                    raise RuntimeError("packed atomic two-hop zero amount/sqrt")
                burn_twohop_i = reth_out_i
                bribe_twohop_i = bribe_i
            else:
                burn_twohop_i = _PROBE_SIZE_WEI
                bribe_twohop_i = _BRIBE_WEI
            base_fee = self._host.next_base_fee_wei
            blk = self._host._mine_block(base_fee)
            mp_called = (
                (self._host.last_atomic_twohop_packed_minipool,)
                if self._host.last_atomic_twohop_packed_minipool is not None
                else ()
            )
            gas_used = self._host.twohop_gas_used + (
                len(mp_called) * self._host.minipool_gas_increment
            )
            tx_fee = gas_used * base_fee
            self._host.eth_balances[sender] = self._host.eth_balances.get(sender, 0) - tx_fee
            twohop_unapproved = any(
                self._host.atomic_allowlist_enforced
                and not (
                    (
                        self._host.atomic_allow_canonical_codehash
                        and mp in self._host.canonical_codehash_minipools
                    )
                    or mp in self._host.atomic_approved_minipools
                )
                for mp in mp_called
            )
            if twohop_unapproved or any(mp in self._host.reverting_minipools for mp in mp_called):
                self._host.receipts[tx_hash] = {
                    "transactionHash": tx_hash,
                    "blockNumber": blk,
                    "status": 0,
                    "gasUsed": gas_used,
                    "effectiveGasPrice": base_fee,
                    "logs": [],
                }
                return tx_hash
            eth_redeemed = (burn_twohop_i * self._host.exchange_rate_wad) // 10**18
            if self._host.minipool_distribute_on_burn:
                reth_norm = normalize_address(ROCKET_TOKEN_RETH_ADDRESS)
                for mp in mp_called:
                    mp_bal = self._host.eth_balances.get(mp, 0)
                    self._host.eth_balances[mp] = 0
                    self._host.eth_balances[reth_norm] = (
                        self._host.eth_balances.get(reth_norm, 0) + mp_bal
                    )
                self._host.eth_balances[reth_norm] = (
                    self._host.eth_balances.get(reth_norm, 0) - eth_redeemed
                )
            gross = eth_redeemed - self._host.twohop_eth_in_wei
            self._host.eth_balances[to_norm] = (
                self._host.eth_balances.get(to_norm, 0) + gross - bribe_twohop_i
            )
            self._host.eth_balances[self._host.coinbase_addr] = (
                self._host.eth_balances.get(self._host.coinbase_addr, 0) + bribe_twohop_i
            )
            logs = [
                _make_ekubo_log(
                    ekubo_addr=EKUBO_CORE_ADDRESS,
                    sender_addr=to_norm,
                    pool_id_hex=EKUBO_ETH_WSTETH_POOL_ID,
                    delta0=self._host.twohop_eth_in_wei,
                    delta1=-self._host.twohop_wsteth_wei,
                ),
                _make_erc20_transfer_log(
                    token_addr=WSTETH_ADDRESS,
                    from_addr=EKUBO_CORE_ADDRESS,
                    to_addr=UNIV4_POOL_MANAGER_ADDRESS,
                    amount_wei=self._host.twohop_wsteth_wei,
                ),
                _make_univ4_swap_log(
                    univ4_addr=UNIV4_POOL_MANAGER_ADDRESS,
                    pool_id_hex=UNIV4_WSTETH_RETH_POOL_ID,
                    sender_addr=to_norm,
                    amount0=-self._host.twohop_wsteth_wei,
                    amount1=burn_twohop_i,
                ),
                _make_tokens_burned_log(
                    reth_addr=ROCKET_TOKEN_RETH_ADDRESS,
                    burner_addr=to_norm,
                    reth_amount_wei=burn_twohop_i,
                    eth_amount_wei=eth_redeemed,
                ),
            ]
            self._host.receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "blockNumber": blk,
                "status": 1,
                "gasUsed": gas_used,
                "effectiveGasPrice": base_fee,
                "logs": logs,
            }
            return tx_hash

        # Atomic Ekubo execution (356B struct, 100B 0d packed, or 132B 1d packed)
        if to_norm == self._host.deployed_atomic_addr and sel in (
            _ATOMIC_EKUBO_SELECTOR,
            _ATOMIC_EKUBO_PACKED_SELECTOR,
            _ATOMIC_EKUBO_PACKED1_SELECTOR,
        ):
            self._host.last_atomic_ekubo_selector = sel
            self._host.last_atomic_ekubo_calldata_bytes = len(data_bytes)
            self._host.last_atomic_ekubo_packed_minipool = None
            if sel in (_ATOMIC_EKUBO_PACKED_SELECTOR, _ATOMIC_EKUBO_PACKED1_SELECTOR):
                if sel == _ATOMIC_EKUBO_PACKED_SELECTOR:
                    if len(data_bytes) != 100:
                        raise RuntimeError(
                            f"packed 0d Ekubo calldata must be 100 bytes, got {len(data_bytes)}"
                        )
                    pool_cfg_raw, word0_raw, word1_raw = abi_decode(
                        ["bytes32", "uint256", "uint256"], data_bytes[4:]
                    )
                else:
                    if len(data_bytes) != 132:
                        raise RuntimeError(
                            f"packed 1d Ekubo calldata must be 132 bytes, got {len(data_bytes)}"
                        )
                    pool_cfg_raw, mp_raw, word0_raw, word1_raw = abi_decode(
                        ["bytes32", "address", "uint256", "uint256"], data_bytes[4:]
                    )
                    mp_norm = normalize_address(str(mp_raw))
                    if mp_norm == "0x0000000000000000000000000000000000000000":
                        raise RuntimeError("packed 1d atomic Ekubo minipool must not be zero")
                    self._host.last_atomic_ekubo_packed_minipool = mp_norm
                pool_cfg_bytes = bytes(pool_cfg_raw)
                if pool_cfg_bytes == b"\x00" * 32 or pool_cfg_bytes[:20] != b"\x00" * 20:
                    raise RuntimeError("packed atomic Ekubo invalid poolConfig")
                self._host.last_atomic_ekubo_pool_config = pool_cfg_bytes
                word0 = int(word0_raw)
                word1 = int(word1_raw)
                if (word1 >> 255) != 0:
                    raise RuntimeError("packed atomic Ekubo word1 bit 255 non-zero")
                mask96 = (1 << 96) - 1
                abs_swap = word0 & mask96
                sqrt_lim = (word0 >> 96) & mask96
                bribe_i = word0 >> 192
                min_reth = word1 & mask96
                if abs_swap <= 0 or sqrt_lim <= 0 or min_reth <= 0:
                    raise RuntimeError("packed atomic Ekubo zero swap/sqrt/minReth")
                burn_i = abs_swap
            else:
                burn_i = _PROBE_SIZE_WEI
                bribe_i = _BRIBE_WEI
            base_fee = self._host.next_base_fee_wei
            blk = self._host._mine_block(base_fee)
            mp_called = (
                (self._host.last_atomic_ekubo_packed_minipool,)
                if self._host.last_atomic_ekubo_packed_minipool is not None
                else ()
            )
            gas_used = self._host.ekubo_gas_used + (
                len(mp_called) * self._host.minipool_gas_increment
            )
            tx_fee = gas_used * base_fee
            self._host.eth_balances[sender] = self._host.eth_balances.get(sender, 0) - tx_fee
            ekubo_unapproved = any(
                self._host.atomic_allowlist_enforced
                and not (
                    (
                        self._host.atomic_allow_canonical_codehash
                        and mp in self._host.canonical_codehash_minipools
                    )
                    or mp in self._host.atomic_approved_minipools
                )
                for mp in mp_called
            )
            if ekubo_unapproved or any(mp in self._host.reverting_minipools for mp in mp_called):
                self._host.receipts[tx_hash] = {
                    "transactionHash": tx_hash,
                    "blockNumber": blk,
                    "status": 0,
                    "gasUsed": gas_used,
                    "effectiveGasPrice": base_fee,
                    "logs": [],
                }
                return tx_hash
            eth_redeemed = (burn_i * self._host.exchange_rate_wad) // 10**18
            if self._host.minipool_distribute_on_burn:
                reth_norm = normalize_address(ROCKET_TOKEN_RETH_ADDRESS)
                for mp in mp_called:
                    mp_bal = self._host.eth_balances.get(mp, 0)
                    self._host.eth_balances[mp] = 0
                    self._host.eth_balances[reth_norm] = (
                        self._host.eth_balances.get(reth_norm, 0) + mp_bal
                    )
                self._host.eth_balances[reth_norm] = (
                    self._host.eth_balances.get(reth_norm, 0) - eth_redeemed
                )
            gross = eth_redeemed - self._host.direct_eth_in_wei
            self._host.eth_balances[to_norm] = (
                self._host.eth_balances.get(to_norm, 0) + gross - bribe_i
            )
            self._host.eth_balances[self._host.coinbase_addr] = (
                self._host.eth_balances.get(self._host.coinbase_addr, 0) + bribe_i
            )
            logs = [
                _make_ekubo_log(
                    ekubo_addr=EKUBO_CORE_ADDRESS,
                    sender_addr=to_norm,
                    pool_id_hex=EKUBO_ETH_RETH_POOL_ID,
                    delta0=self._host.direct_eth_in_wei,
                    delta1=-burn_i,
                ),
                _make_tokens_burned_log(
                    reth_addr=ROCKET_TOKEN_RETH_ADDRESS,
                    burner_addr=to_norm,
                    reth_amount_wei=burn_i,
                    eth_amount_wei=eth_redeemed,
                ),
            ]
            self._host.receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "blockNumber": blk,
                "status": 1,
                "gasUsed": gas_used,
                "effectiveGasPrice": base_fee,
                "logs": logs,
            }
            return tx_hash

        # Inventory exact, packed (0d/1d/2d), or Wave 46 raw_fallback (33B/53B/73B) burn execution
        is_inv_raw_fallback = (
            to_norm == self._host.deployed_inventory_addr
            and len(data_bytes)
            in (
                INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
                INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
                INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
            )
            and data_bytes[0] in (0, 1, 2)
        )
        if to_norm == self._host.deployed_inventory_addr and (
            is_inv_raw_fallback
            or sel
            in (
                _INVENTORY_EXACT_SELECTOR,
                _INVENTORY_PACKED_SELECTOR,
                _INVENTORY_PACKED1_SELECTOR,
                _INVENTORY_PACKED2_SELECTOR,
            )
        ):
            self._host.last_inv_selector = None if is_inv_raw_fallback else sel
            self._host.last_inv_raw_fallback_mode = None
            self._host.last_inv_calldata_bytes = len(data_bytes)
            self._host.last_inv_packed_minipool = None
            self._host.last_inv_packed_minipools = ()
            inv_unapproved_revert = False
            if is_inv_raw_fallback:
                decoded_fb = decode_inventory_burn_raw_fallback_calldata("0x" + data_bytes.hex())
                self._host.last_inv_raw_fallback_mode = int(decoded_fb["mode"])
                fb_mps: tuple[str, ...] = tuple(decoded_fb["minipools"])
                if len(fb_mps) == 1:
                    self._host.last_inv_packed_minipool = fb_mps[0]
                self._host.last_inv_packed_minipools = fb_mps
                for mp_norm in fb_mps:
                    canonical_ok = (
                        self._host.inv_allow_canonical_codehash
                        and mp_norm in self._host.canonical_codehash_minipools
                    )
                    allowlist_ok = mp_norm in self._host.inv_approved_minipools
                    if self._host.inv_allowlist_enforced and not (canonical_ok or allowlist_ok):
                        inv_unapproved_revert = True
                        break
                burn_i = int(decoded_fb["reth_burn_wei"])
                bribe_i = int(decoded_fb["bribe_wei"])
            elif sel == _INVENTORY_EXACT_SELECTOR:
                (decoded_tuple,) = abi_decode(
                    ["(uint64,uint256,uint256,uint256,uint256,address[])"],
                    data_bytes[4:],
                )
                _dl, burn_amt, _min_eth_out, bribe_amt, _min_net, _mps = decoded_tuple
                burn_i = int(burn_amt)
                bribe_i = int(bribe_amt)
            else:
                if sel == _INVENTORY_PACKED_SELECTOR:
                    if len(data_bytes) != 68:
                        raise RuntimeError(
                            f"packed 0d calldata must be 68 bytes, got {len(data_bytes)}"
                        )
                    word0_raw, word1_raw = abi_decode(["uint256", "uint256"], data_bytes[4:])
                elif sel == _INVENTORY_PACKED1_SELECTOR:
                    if len(data_bytes) != 100:
                        raise RuntimeError(
                            f"packed 1d calldata must be 100 bytes, got {len(data_bytes)}"
                        )
                    word0_raw, word1_raw, mp_raw = abi_decode(
                        ["uint256", "uint256", "address"], data_bytes[4:]
                    )
                    mp_norm = normalize_address(str(mp_raw))
                    if mp_norm == "0x0000000000000000000000000000000000000000":
                        raise RuntimeError("packed 1d minipool must not be zero address")
                    canonical_ok = (
                        self._host.inv_allow_canonical_codehash
                        and mp_norm in self._host.canonical_codehash_minipools
                    )
                    if (
                        self._host.inv_allowlist_enforced
                        and not canonical_ok
                        and mp_norm not in self._host.inv_approved_minipools
                    ):
                        raise RuntimeError(f"packed 1d minipool {mp_norm} not approved")
                    self._host.last_inv_packed_minipool = mp_norm
                    self._host.last_inv_packed_minipools = (mp_norm,)
                else:
                    if len(data_bytes) != 132:
                        raise RuntimeError(
                            f"packed 2d calldata must be 132 bytes, got {len(data_bytes)}"
                        )
                    word0_raw, word1_raw, mp0_raw, mp1_raw = abi_decode(
                        ["uint256", "uint256", "address", "address"], data_bytes[4:]
                    )
                    mp0_norm = normalize_address(str(mp0_raw))
                    mp1_norm = normalize_address(str(mp1_raw))
                    zero_a = "0x0000000000000000000000000000000000000000"
                    if mp0_norm == zero_a or mp1_norm == zero_a:
                        raise RuntimeError("packed 2d minipools must not contain zero address")
                    if mp0_norm == mp1_norm:
                        raise RuntimeError("packed 2d minipools must not contain duplicates")
                    for mp_norm in (mp0_norm, mp1_norm):
                        canonical_ok = (
                            self._host.inv_allow_canonical_codehash
                            and mp_norm in self._host.canonical_codehash_minipools
                        )
                        if (
                            self._host.inv_allowlist_enforced
                            and not canonical_ok
                            and mp_norm not in self._host.inv_approved_minipools
                        ):
                            raise RuntimeError(f"packed 2d minipool {mp_norm} not approved")
                    self._host.last_inv_packed_minipools = (mp0_norm, mp1_norm)
                word0 = int(word0_raw)
                word1 = int(word1_raw)
                if (word1 >> 160) != 0:
                    raise RuntimeError("packed word1 reserved upper bits [160..255] non-zero")
                mask96 = (1 << 96) - 1
                burn_i = word0 & mask96
                bribe_i = word0 >> 192
            base_fee = (
                self._host.next_base_fee_wei
                if self._host.inv_block_base_fee_override is None
                else self._host.inv_block_base_fee_override
            )
            blk = self._host._mine_block(base_fee)
            inv_mps_called = self._host.last_inv_packed_minipools
            gas_used = self._host.inv_gas_used + (
                len(inv_mps_called) * self._host.minipool_gas_increment
            )
            eff_gas_price = self._host.next_base_fee_wei
            tx_fee = gas_used * eff_gas_price
            self._host.eth_balances[sender] = (
                self._host.eth_balances.get(sender, 0) - tx_fee + self._host.inv_operator_tamper_wei
            )
            if inv_unapproved_revert or any(
                mp in self._host.reverting_minipools for mp in inv_mps_called
            ):
                self._host.receipts[tx_hash] = {
                    "transactionHash": tx_hash,
                    "blockNumber": blk,
                    "status": 0,
                    "gasUsed": gas_used,
                    "effectiveGasPrice": eff_gas_price,
                    "logs": [],
                }
                return tx_hash
            eth_redeemed = (burn_i * self._host.exchange_rate_wad) // 10**18
            logs = []
            if self._host.inv_status == 1:
                if self._host.minipool_distribute_on_burn:
                    reth_norm = normalize_address(ROCKET_TOKEN_RETH_ADDRESS)
                    for mp in inv_mps_called:
                        mp_bal = self._host.eth_balances.get(mp, 0)
                        self._host.eth_balances[mp] = 0
                        self._host.eth_balances[reth_norm] = (
                            self._host.eth_balances.get(reth_norm, 0) + mp_bal
                        )
                    self._host.eth_balances[reth_norm] = (
                        self._host.eth_balances.get(reth_norm, 0) - eth_redeemed
                    )
                self._host.reth_balances[to_norm] = (
                    self._host.reth_balances.get(to_norm, 0)
                    - burn_i
                    + self._host.inv_executor_reth_tamper_wei
                )
                self._host.eth_balances[to_norm] = (
                    self._host.eth_balances.get(to_norm, 0)
                    + (eth_redeemed - bribe_i)
                    + self._host.inv_executor_eth_tamper_wei
                )
                self._host.eth_balances[self._host.coinbase_addr] = (
                    self._host.eth_balances.get(self._host.coinbase_addr, 0)
                    + bribe_i
                    + self._host.inv_coinbase_tamper_wei
                )
                if self._host.inv_emit_tokens_burned:
                    logs.append(
                        _make_tokens_burned_log(
                            reth_addr=ROCKET_TOKEN_RETH_ADDRESS,
                            burner_addr=self._host.inv_tokens_burned_burner_override or to_norm,
                            reth_amount_wei=(
                                burn_i
                                if self._host.inv_tokens_burned_reth_override is None
                                else self._host.inv_tokens_burned_reth_override
                            ),
                            eth_amount_wei=(
                                eth_redeemed
                                if self._host.inv_tokens_burned_eth_override is None
                                else self._host.inv_tokens_burned_eth_override
                            ),
                        )
                    )
            self._host.receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "blockNumber": blk,
                "status": self._host.inv_status,
                "gasUsed": gas_used,
                "effectiveGasPrice": eff_gas_price,
                "logs": logs,
            }
            return tx_hash

        # Setup transactions on deployed atomic / inventory contracts
        blk = self._host._mine_block(self._host.next_base_fee_wei)
        if to_norm == self._host.deployed_atomic_addr:
            if sel == keccak(b"setOperator(address,bool)")[:4]:
                op_addr, allowed = abi_decode(["address", "bool"], data_bytes[4:])
                self._host.atomic_setup_calls.append(f"setOperator:{allowed}")
                if allowed:
                    self._host.atomic_operators.add(normalize_address(str(op_addr)))
            elif sel == keccak(b"setEnforceMinipoolAllowlist(bool)")[:4]:
                (enforced,) = abi_decode(["bool"], data_bytes[4:])
                self._host.atomic_setup_calls.append(f"setEnforceMinipoolAllowlist:{enforced}")
                self._host.atomic_allowlist_enforced = bool(enforced)
            elif sel == keccak(b"setAllowCanonicalMinipoolCodehash(bool)")[:4]:
                (allowed,) = abi_decode(["bool"], data_bytes[4:])
                self._host.atomic_setup_calls.append(f"setAllowCanonicalMinipoolCodehash:{allowed}")
                self._host.atomic_allow_canonical_codehash = bool(allowed)
            elif sel == keccak(b"setApprovedMinipool(address,bool)")[:4]:
                mp_addr, allowed = abi_decode(["address", "bool"], data_bytes[4:])
                self._host.atomic_setup_calls.append(f"setApprovedMinipool:{allowed}")
                if allowed:
                    self._host.atomic_approved_minipools.add(normalize_address(str(mp_addr)))
            elif sel == keccak(b"setMaxBribeWei(uint256)")[:4]:
                (new_cap,) = abi_decode(["uint256"], data_bytes[4:])
                self._host.atomic_setup_calls.append(f"setMaxBribeWei:{int(new_cap)}")
                self._host.atomic_max_bribe_wei = int(new_cap)
        if to_norm == self._host.deployed_inventory_addr:
            if sel == keccak(b"setOperator(address,bool)")[:4]:
                op_addr, allowed = abi_decode(["address", "bool"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setOperator:{allowed}")
                if allowed:
                    self._host.inv_operators.add(normalize_address(str(op_addr)))
            elif sel == keccak(b"setEnforceMinipoolAllowlist(bool)")[:4]:
                (enforced,) = abi_decode(["bool"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setEnforceMinipoolAllowlist:{enforced}")
                self._host.inv_allowlist_enforced = bool(enforced)
            elif sel == keccak(b"setAllowCanonicalMinipoolCodehash(bool)")[:4]:
                (allowed,) = abi_decode(["bool"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setAllowCanonicalMinipoolCodehash:{allowed}")
                self._host.inv_allow_canonical_codehash = bool(allowed)
            elif sel == keccak(b"setApprovedMinipool(address,bool)")[:4]:
                mp_addr, allowed = abi_decode(["address", "bool"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setApprovedMinipool:{allowed}")
                if allowed:
                    self._host.inv_approved_minipools.add(normalize_address(str(mp_addr)))
            elif sel == keccak(b"setMaxBribeWei(uint256)")[:4]:
                (new_cap,) = abi_decode(["uint256"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setMaxBribeWei:{int(new_cap)}")
                self._host.inv_max_bribe_wei = int(new_cap)
            elif sel == keccak(b"setMinDustSentinelWei(uint256)")[:4]:
                (new_sentinel,) = abi_decode(["uint256"], data_bytes[4:])
                self._host.inv_setup_calls.append(f"setMinDustSentinelWei:{int(new_sentinel)}")
                self._host.inv_min_dust_sentinel_wei = int(new_sentinel)

        self._host.receipts[tx_hash] = {
            "transactionHash": tx_hash,
            "blockNumber": blk,
            "status": 1,
            "gasUsed": 45_000,
            "effectiveGasPrice": self._host.next_base_fee_wei,
            "logs": [],
        }
        return tx_hash

    def wait_for_transaction_receipt(self, tx_hash: bytes, timeout: int = 30) -> dict[str, Any]:
        del timeout
        return self._host.receipts[tx_hash]


def _make_inventory_test_envelope(
    *,
    operator: Any,
    target_cs: str,
    state_block_number: int,
    max_fee_wei: int,
    bribe_wei: int = _BRIBE_WEI,
) -> tuple[bytes, str, PbsBundleEnvelope]:
    calldata = encode_inventory_burn_exact_calldata(
        deadline=_TIMESTAMP_S + 600,
        reth_burn_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=bribe_wei,
        min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - bribe_wei,
        minipools=(),
    )
    raw_bytes, raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=0,
        to_address=target_cs,
        data=calldata,
        gas_limit=1_000_000,
        max_fee_per_gas_wei=max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    env = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=state_block_number + 1,
        state_block_number=state_block_number,
        min_timestamp=_TIMESTAMP_S,
        max_timestamp=_TIMESTAMP_S + 24,
        raw_txs=(raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=bribe_wei,
        expected_gross_wei=_ETH_REDEEMED_WEI,
        max_fee_per_gas_wei=max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=1_000_000,
        builder_targets=tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG),
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode="inventory",
    )
    return raw_bytes, raw_hex, env


# ---------------------------------------------------------------------------
# 1. CLI arg parsing and parameter validation
# ---------------------------------------------------------------------------


def test_cli_execute_inventory_onchain_default_off_and_main_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_arg_parser()
    out_file = tmp_path / "drill.json"

    args_default = parser.parse_args(["--out", str(out_file)])
    assert args_default.execute_inventory_onchain is False

    args_enabled = parser.parse_args(["--execute-inventory-onchain", "--out", str(out_file)])
    assert args_enabled.execute_inventory_onchain is True

    captured: dict[str, Any] = {}

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "summary": {
                "selected_executor_modes": ["atomic_wsteth_two_hop", "atomic_ekubo", "inventory"]
            },
            "report_sha256": "0" * 64,
        }

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill.run_reth_dynamic_pbs_drill", _fake_runner
    )
    rc = main(["--execute-inventory-onchain", "--out", str(out_file)])
    assert rc == 0
    assert captured["execute_inventory_onchain"] is True


def test_validate_dynamic_drill_params_inventory_sentinel_and_strict_bool() -> None:
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 200_000_000_000_000_000,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _PROBE_SIZE_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }

    # Wave 36 default-off backward compatibility: inventory_reth_wei == probe_size is allowed.
    ok_off = validate_dynamic_drill_params(**base_kwargs)
    assert ok_off["execute_inventory_onchain"] is False

    # Strict bool enforcement.
    with pytest.raises(TypeError, match="execute_inventory_onchain must be a strict bool"):
        validate_dynamic_drill_params(**base_kwargs, execute_inventory_onchain=1)  # type: ignore[arg-type]

    # Fail-closed when execute_inventory_onchain=True and inventory_reth_wei <= probe_size.
    for bad_inv in (0, _PROBE_SIZE_WEI - 1, _PROBE_SIZE_WEI):
        with pytest.raises(ValueError, match="warm dust sentinel"):
            validate_dynamic_drill_params(
                **{**base_kwargs, "inventory_reth_wei": bad_inv},
                execute_inventory_onchain=True,
            )

    # Exact minimum boundary: probe_size + 1 wei succeeds!
    ok_min = validate_dynamic_drill_params(
        **{**base_kwargs, "inventory_reth_wei": _PROBE_SIZE_WEI + 1},
        execute_inventory_onchain=True,
    )
    assert ok_min["execute_inventory_onchain"] is True
    assert ok_min["inventory_reth_wei"] == _PROBE_SIZE_WEI + 1

    # > 8 minipools rejected fail-closed when execute_inventory_onchain=True.
    too_many_mps = tuple(f"0x{i + 1:040x}" for i in range(9))
    with pytest.raises(ValueError, match="at most 8 minipools"):
        validate_dynamic_drill_params(
            **{**base_kwargs, "inventory_reth_wei": _PROBE_SIZE_WEI + 1, "minipools": too_many_mps},
            execute_inventory_onchain=True,
        )


# ---------------------------------------------------------------------------
# 2. Non-DEX donor selection, impersonation funding, and artifact/setup guards
# ---------------------------------------------------------------------------


def test_non_dex_reth_donor_selection_and_dex_exclusion() -> None:
    mock_w3 = _MockThreePathWeb3(
        donor_address=NON_DEX_RETH_DONOR_CANDIDATES[1],
        donor_reth_balance_wei=5 * 10**18,
    )
    reth_contract = mock_w3.eth.contract(address=ROCKET_TOKEN_RETH_ADDRESS, abi=[])

    # Skips empty first candidate and selects Morpho Blue (index 1).
    selected = select_non_dex_reth_donor(reth_contract, amount_wei=_INVENTORY_RETH_WEI)
    assert normalize_address(selected) == normalize_address(NON_DEX_RETH_DONOR_CANDIDATES[1])

    # Fail-closed rejects EKUBO_CORE, UNIV4_POOL_MANAGER, UNIV3_100, and custom forbidden DEX.
    for forbidden in (EKUBO_CORE_ADDRESS, UNIV4_POOL_MANAGER_ADDRESS, UNIV3_100_POOL_ADDRESS):
        with pytest.raises(ValueError, match="forbidden DEX address"):
            select_non_dex_reth_donor(
                reth_contract,
                amount_wei=_INVENTORY_RETH_WEI,
                donor_candidates=(forbidden,),
            )

    custom_dex = "0x000000000000000000000000000000000000dEad"
    with pytest.raises(ValueError, match="forbidden DEX address"):
        select_non_dex_reth_donor(
            reth_contract,
            amount_wei=_INVENTORY_RETH_WEI,
            donor_candidates=(custom_dex,),
            forbidden_dex_addresses=(custom_dex,),
        )

    # Insufficient balance across all candidates fails closed.
    with pytest.raises(RuntimeError, match="no non-DEX rETH donor"):
        select_non_dex_reth_donor(reth_contract, amount_wei=100 * 10**18)


def test_fund_inventory_executor_impersonation_and_contamination_guard() -> None:
    inv_exec = Web3.to_checksum_address("0x0000000000000000000000000000000000001a02")
    mock_w3 = _MockThreePathWeb3()
    reth_contract = mock_w3.eth.contract(
        address=ROCKET_TOKEN_RETH_ADDRESS,
        abi=[
            {
                "type": "function",
                "name": "transfer",
                "stateMutability": "nonpayable",
                "inputs": [
                    {"name": "to", "type": "address"},
                    {"name": "amount", "type": "uint256"},
                ],
                "outputs": [{"name": "", "type": "bool"}],
            }
        ],
    )
    donor = fund_inventory_executor_reth_from_non_dex_donor(
        mock_w3,  # type: ignore[arg-type]
        reth_contract=reth_contract,
        inventory_executor_cs=inv_exec,
        amount_wei=_INVENTORY_RETH_WEI,
        forbidden_dex_addresses=(EKUBO_CORE_ADDRESS, UNIV4_POOL_MANAGER_ADDRESS),
    )
    assert normalize_address(donor) == normalize_address(NON_DEX_RETH_DONOR_CANDIDATES[0])
    assert mock_w3.reth_balances[normalize_address(inv_exec)] == _INVENTORY_RETH_WEI
    assert mock_w3.impersonated == set()
    assert mock_w3.impersonation_history == [
        ("start", normalize_address(donor)),
        ("stop", normalize_address(donor)),
    ]

    # DEX balance contamination during funding MUST fail closed!
    bad_w3 = _MockThreePathWeb3(contaminate_dex_on_fund=True)
    bad_reth = bad_w3.eth.contract(address=ROCKET_TOKEN_RETH_ADDRESS, abi=reth_contract.abi)
    with pytest.raises(RuntimeError, match=r"DEX pool .* contaminated"):
        fund_inventory_executor_reth_from_non_dex_donor(
            bad_w3,  # type: ignore[arg-type]
            reth_contract=bad_reth,
            inventory_executor_cs=inv_exec,
            amount_wei=_INVENTORY_RETH_WEI,
            forbidden_dex_addresses=(EKUBO_CORE_ADDRESS, UNIV4_POOL_MANAGER_ADDRESS),
        )


def test_deploy_and_configure_inventory_executor_artifact_and_minipool_modes(
    tmp_path: Path,
) -> None:
    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()

    # Missing artifact fails closed.
    mock_w3 = _MockThreePathWeb3()
    with pytest.raises(FileNotFoundError, match="Foundry artifact missing"):
        deploy_and_configure_inventory_executor(
            mock_w3,  # type: ignore[arg-type]
            owner=owner,
            operator_cs=operator.address,
            guardian_cs=guardian.address,
            treasury_cs=treasury.address,
            revenue_sink_cs=revenue_sink.address,
            reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            artifacts_dir=tmp_path,
            checksum_minipools=(),
            target_bribe_cap_wei=DEFAULT_MAX_BRIBE_WEI,
        )

    # Empty bytecode fails closed.
    empty_dir = tmp_path / "empty_bc"
    _write_fake_artifacts(empty_dir, include_inventory=True, inventory_bytecode="0x")
    with pytest.raises(ValueError, match="bytecode is empty"):
        deploy_and_configure_inventory_executor(
            mock_w3,  # type: ignore[arg-type]
            owner=owner,
            operator_cs=operator.address,
            guardian_cs=guardian.address,
            treasury_cs=treasury.address,
            revenue_sink_cs=revenue_sink.address,
            reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            artifacts_dir=empty_dir,
            checksum_minipools=(),
            target_bribe_cap_wei=DEFAULT_MAX_BRIBE_WEI,
        )

    # Empty minipools -> disables allowlist enforcement (`setEnforceMinipoolAllowlist(False)`).
    valid_dir = tmp_path / "valid"
    _write_fake_artifacts(valid_dir, include_inventory=True)
    contract_empty, sentinel_empty = deploy_and_configure_inventory_executor(
        mock_w3,  # type: ignore[arg-type]
        owner=owner,
        operator_cs=operator.address,
        guardian_cs=guardian.address,
        treasury_cs=treasury.address,
        revenue_sink_cs=revenue_sink.address,
        reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
        artifacts_dir=valid_dir,
        checksum_minipools=(),
        target_bribe_cap_wei=DEFAULT_MAX_BRIBE_WEI,
    )
    assert sentinel_empty == 1
    assert normalize_address(contract_empty.address) == mock_w3.deployed_inventory_addr
    assert mock_w3.inv_allowlist_enforced is False
    assert "setEnforceMinipoolAllowlist:False" in mock_w3.inv_setup_calls

    # Non-empty minipools -> keeps allowlist enforcement True and approves each minipool.
    mock_w3_mps = _MockThreePathWeb3()
    mp1 = Web3.to_checksum_address("0x3c1441be074932d187f6691bc196232d11b1f764")
    _, sentinel_mps = deploy_and_configure_inventory_executor(
        mock_w3_mps,  # type: ignore[arg-type]
        owner=owner,
        operator_cs=operator.address,
        guardian_cs=guardian.address,
        treasury_cs=treasury.address,
        revenue_sink_cs=revenue_sink.address,
        reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
        artifacts_dir=valid_dir,
        checksum_minipools=(mp1,),
        target_bribe_cap_wei=DEFAULT_MAX_BRIBE_WEI,
    )
    assert sentinel_mps == 1
    assert mock_w3_mps.inv_allowlist_enforced is True
    assert normalize_address(mp1) in mock_w3_mps.inv_approved_minipools
    assert "setEnforceMinipoolAllowlist:False" not in mock_w3_mps.inv_setup_calls


# ---------------------------------------------------------------------------
# 3. 0-wei residual failure detection, sentinel violation, and TokensBurned guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault_kwargs", "expected_bad_residual_key"),
    [
        ({"inv_executor_eth_tamper_wei": 1}, "executor_eth"),
        ({"inv_executor_eth_tamper_wei": -1}, "executor_eth"),
        ({"inv_executor_reth_tamper_wei": 1}, "executor_reth"),
        ({"inv_coinbase_tamper_wei": 1}, "coinbase"),
        ({"inv_operator_tamper_wei": -1}, "operator"),
    ],
)
def test_execute_and_verify_inventory_burn_detects_every_1wei_residual(
    fault_kwargs: dict[str, int],
    expected_bad_residual_key: str,
) -> None:
    operator = Account.create()
    mock_w3 = _MockThreePathWeb3(**fault_kwargs)
    inv_exec = Web3.to_checksum_address("0x0000000000000000000000000000000000001a02")
    mock_w3.deployed_inventory_addr = normalize_address(inv_exec)
    mock_w3.eth_balances[normalize_address(operator.address)] = 10 * 10**18
    mock_w3.reth_balances[normalize_address(inv_exec)] = _INVENTORY_RETH_WEI

    scen_base_fee = 2_000_000_000
    max_fee = (scen_base_fee * 11_250) // 10_000
    raw_bytes, _raw_hex, env = _make_inventory_test_envelope(
        operator=operator,
        target_cs=inv_exec,
        state_block_number=mock_w3.block_number,
        max_fee_wei=max_fee,
    )
    reth_contract = mock_w3.eth.contract(address=ROCKET_TOKEN_RETH_ADDRESS, abi=[])
    policy = PbsBundlePolicy(
        max_bribe_wei=DEFAULT_MAX_BRIBE_WEI,
        max_bribe_share_of_gross_bps=DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    )

    exec_dict, _verdict_dict, ok = execute_and_verify_inventory_burn_on_w3(
        mock_w3,  # type: ignore[arg-type]
        reth_contract=reth_contract,
        reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
        inventory_executor_cs=inv_exec,
        operator_cs=Web3.to_checksum_address(operator.address),
        coinbase_cs=Web3.to_checksum_address(mock_w3.coinbase_addr),
        raw_tx_bytes=raw_bytes,
        built_envelope=env,
        policy=policy,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_dust_sentinel_wei=1,
        scen_base_fee_wei=scen_base_fee,
        access_list_used=[],
    )
    assert ok is False
    assert exec_dict["zero_wei_residuals"] is False
    assert exec_dict["residuals_wei"][expected_bad_residual_key] != 0


def test_execute_and_verify_inventory_burn_rejects_sentinel_violation_and_bad_logs() -> None:
    operator = Account.create()
    inv_exec = Web3.to_checksum_address("0x0000000000000000000000000000000000001a02")
    scen_base_fee = 2_000_000_000
    max_fee = (scen_base_fee * 11_250) // 10_000
    policy = PbsBundlePolicy(
        max_bribe_wei=DEFAULT_MAX_BRIBE_WEI,
        max_bribe_share_of_gross_bps=DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    )

    def _run_case(mock_w3: _MockThreePathWeb3, start_reth: int) -> tuple[dict[str, Any], bool]:
        mock_w3.deployed_inventory_addr = normalize_address(inv_exec)
        mock_w3.eth_balances[normalize_address(operator.address)] = 10 * 10**18
        mock_w3.reth_balances[normalize_address(inv_exec)] = start_reth
        raw_bytes, _raw_hex, env = _make_inventory_test_envelope(
            operator=operator,
            target_cs=inv_exec,
            state_block_number=mock_w3.block_number,
            max_fee_wei=max_fee,
        )
        reth_contract = mock_w3.eth.contract(address=ROCKET_TOKEN_RETH_ADDRESS, abi=[])
        exec_dict, _verdict, ok = execute_and_verify_inventory_burn_on_w3(
            mock_w3,  # type: ignore[arg-type]
            reth_contract=reth_contract,
            reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            inventory_executor_cs=inv_exec,
            operator_cs=Web3.to_checksum_address(operator.address),
            coinbase_cs=Web3.to_checksum_address(mock_w3.coinbase_addr),
            raw_tx_bytes=raw_bytes,
            built_envelope=env,
            policy=policy,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=_ETH_REDEEMED_WEI,
            bribe_wei=_BRIBE_WEI,
            min_dust_sentinel_wei=1,
            scen_base_fee_wei=scen_base_fee,
            access_list_used=[],
        )
        return exec_dict, ok

    # 1. Warm dust sentinel violation: starting with exact probe_size leaves 0 wei (< 1 wei).
    exec_sentinel, ok_sentinel = _run_case(_MockThreePathWeb3(), start_reth=_PROBE_SIZE_WEI)
    assert ok_sentinel is False
    assert exec_sentinel["remaining_reth_balance_wei"] == 0
    assert exec_sentinel["dust_sentinel_preserved"] is False
    assert exec_sentinel["zero_wei_residuals"] is False

    # 2. Missing TokensBurned event.
    exec_nolog, ok_nolog = _run_case(
        _MockThreePathWeb3(inv_emit_tokens_burned=False),
        start_reth=_INVENTORY_RETH_WEI,
    )
    assert ok_nolog is False
    assert exec_nolog["tokens_burned_event_verified"] is False

    # 3. Wrong burner address in TokensBurned event.
    exec_burner, ok_burner = _run_case(
        _MockThreePathWeb3(
            inv_tokens_burned_burner_override="0x000000000000000000000000000000000000bEEF"
        ),
        start_reth=_INVENTORY_RETH_WEI,
    )
    assert ok_burner is False
    assert exec_burner["tokens_burned_event_verified"] is False

    # 4. Short ethAmount in TokensBurned (< min_eth_out).
    exec_short_eth, ok_short_eth = _run_case(
        _MockThreePathWeb3(inv_tokens_burned_eth_override=_ETH_REDEEMED_WEI - 1),
        start_reth=_INVENTORY_RETH_WEI,
    )
    assert ok_short_eth is False
    assert exec_short_eth["tokens_burned_event_verified"] is False

    # 5. Reverted transaction (status == 0).
    exec_revert, ok_revert = _run_case(
        _MockThreePathWeb3(inv_status=0),
        start_reth=_INVENTORY_RETH_WEI,
    )
    assert ok_revert is False
    assert exec_revert["status"] == 0
    assert exec_revert["zero_wei_residuals"] is False

    # 6. Block baseFee mismatch.
    _exec_fee, ok_fee = _run_case(
        _MockThreePathWeb3(inv_block_base_fee_override=scen_base_fee + 1),
        start_reth=_INVENTORY_RETH_WEI,
    )
    assert ok_fee is False


# ---------------------------------------------------------------------------
# 4. Full 3-path end-to-end execution with mocked w3 (default-off compat + on-chain + tamper)
# ---------------------------------------------------------------------------


def test_run_dynamic_pbs_drill_on_w3_default_off_wave36_compatibility(tmp_path: Path) -> None:
    """When execute_inventory_onchain=False, output schema stays 100% Wave 36 compatible."""
    # Intentionally omit OasisInventoryBurnExecutor.json to prove default-off never loads it.
    _write_fake_artifacts(tmp_path, include_inventory=False)
    mock_w3 = _MockThreePathWeb3()

    report = run_dynamic_pbs_drill_on_w3(
        mock_w3,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=tmp_path,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=False,
    )

    assert report["schema"] == DRILL_SCHEMA
    assert report["all_scenarios_passed"] is True
    assert report["all_invariants_passed"] is True
    assert report["raw_signed_tx_redacted"] is True
    assert "deployed_contracts" not in report
    assert "inventory_executor_address" not in report["fork_provenance"]

    summary = report["summary"]
    assert summary["both_atomic_paths_executed_onchain"] is True
    assert summary["inventory_regime_validated"] is True
    assert "all_three_paths_executed_onchain" not in summary
    assert "executed_inventory_gas_used" not in summary

    inv_scen = report["scenarios"]["regime_high_base_fee_inventory"]
    assert "execution_executed" not in inv_scen
    assert inv_scen["execution"]["executed_on_fork"] is False
    assert inv_scen["execution"]["inventory_envelope_validated"] is True
    assert inv_scen["execution"]["state_block_unchanged"] is True
    assert inv_scen["execution"]["both_competing_atomic_routes_blocked"] is True
    assert mock_w3.deployed_inventory_addr is None

    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


def test_run_dynamic_pbs_drill_on_w3_full_3path_mocked_and_raw_tx_redaction(
    tmp_path: Path,
) -> None:
    """Full 3-path on-chain drill with mocked w3, access-list fallback, and raw-tx redaction."""
    _write_fake_artifacts(tmp_path, include_inventory=True)
    # Test clean fallback when eth_createAccessList is unsupported for inventory on a fake w3!
    mock_w3 = _MockThreePathWeb3(inv_access_list_supported=False, inv_gas_used=111_222)

    report = run_dynamic_pbs_drill_on_w3(
        mock_w3,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=tmp_path,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_PROBE_SIZE_WEI + 1,  # Exact 1 wei warm dust sentinel boundary!
        use_access_list=True,
        verify_both_atomic_paths=True,
        execute_inventory_onchain=True,
    )

    assert report["schema"] == DRILL_SCHEMA
    assert report["all_scenarios_passed"] is True
    assert report["all_invariants_passed"] is True
    assert report["self_bid_collisions_admitted"] == 0
    assert report["self_bid_collisions_prevented"] == 4
    assert report["raw_signed_tx_redacted"] is True
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    # Deployed contracts & provenance checks.
    assert mock_w3.deployed_inventory_addr is not None
    assert report["deployed_contracts"]["inventory_executor"] == mock_w3.deployed_inventory_addr
    assert report["deployed_contracts"]["atomic_executor"] == mock_w3.deployed_atomic_addr
    assert (
        report["fork_provenance"]["inventory_executor_address"] == mock_w3.deployed_inventory_addr
    )
    assert report["fork_provenance"]["inventory_reth_donor_address"] == normalize_address(
        NON_DEX_RETH_DONOR_CANDIDATES[0]
    )

    # Exact Track 1 <-> Track 3 summary contract checks.
    summary = report["summary"]
    assert summary["selected_executor_modes"] == [
        "atomic_wsteth_two_hop",
        "atomic_ekubo",
        "inventory",
    ]
    assert summary["both_atomic_paths_executed_onchain"] is True
    assert summary["all_three_paths_executed_onchain"] is True
    assert type(summary["executed_inventory_gas_used"]) is int
    assert summary["executed_inventory_gas_used"] == 111_222
    assert summary["inventory_regime_validated"] is True
    assert summary["all_competing_routes_blocked"] is True

    # Inventory scenario exact execution & 0-wei residual checks.
    inv_scen = report["scenarios"]["regime_high_base_fee_inventory"]
    assert inv_scen["passed"] is True
    assert inv_scen["execution_executed"] is True
    inv_exec = inv_scen["execution"]
    assert inv_exec["executed_on_fork"] is True
    assert inv_exec["status"] == 1
    assert type(inv_exec["gas_used"]) is int
    assert inv_exec["gas_used"] == 111_222
    assert type(inv_exec["effective_gas_price_wei"]) is int
    assert inv_exec["effective_gas_price_wei"] > 0
    assert isinstance(inv_exec["tx_hash"], str) and inv_exec["tx_hash"].startswith("0x")
    assert inv_exec["inventory_executor"] == mock_w3.deployed_inventory_addr
    assert inv_exec["reth_burned_wei"] == _PROBE_SIZE_WEI
    assert inv_exec["eth_received_wei"] == _ETH_REDEEMED_WEI
    assert inv_exec["bribe_paid_wei"] == _BRIBE_WEI
    assert inv_exec["net_eth_retained_wei"] == _ETH_REDEEMED_WEI - _BRIBE_WEI
    assert inv_exec["remaining_reth_balance_wei"] == 1
    assert inv_exec["dust_sentinel_preserved"] is True
    assert inv_exec["tokens_burned_event_verified"] is True
    assert inv_exec["residuals_wei"] == {
        "executor_eth": 0,
        "executor_reth": 0,
        "coinbase": 0,
        "operator": 0,
    }
    assert inv_exec["zero_wei_residuals"] is True
    assert inv_exec["access_list_entries"] == 0
    assert inv_scen["simulation_verdict"]["admitted"] is True

    # Raw signed tx redaction proof: NONE of the signed raw txs may appear in serialized report.
    serialized = canonical_json(report).decode("utf-8").lower()
    assert len(mock_w3.sent_raw_txs) >= 3
    for raw_hex in mock_w3.sent_raw_txs:
        assert raw_hex.lower() not in serialized
        assert raw_hex.removeprefix("0x").lower() not in serialized

    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))

    # Also verify optimal EIP-2930 access list is populated when eth_createAccessList is supported.
    mock_w3_al = _MockThreePathWeb3(inv_access_list_supported=True, inv_gas_used=104_321)
    report_al = run_dynamic_pbs_drill_on_w3(
        mock_w3_al,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=tmp_path,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        use_access_list=True,
        execute_inventory_onchain=True,
    )
    assert report_al["all_invariants_passed"] is True
    assert report_al["summary"]["all_three_paths_executed_onchain"] is True
    assert report_al["summary"]["executed_inventory_gas_used"] == 104_321
    assert (
        report_al["scenarios"]["regime_high_base_fee_inventory"]["execution"]["access_list_entries"]
        == 1
    )


def test_run_dynamic_pbs_drill_on_w3_3path_fails_closed_on_inventory_residual_tamper(
    tmp_path: Path,
) -> None:
    """Any non-zero residual in inventory execution fails closed across scenario and summary."""
    _write_fake_artifacts(tmp_path, include_inventory=True)
    mock_w3 = _MockThreePathWeb3(inv_executor_eth_tamper_wei=1)

    report = run_dynamic_pbs_drill_on_w3(
        mock_w3,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=tmp_path,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=True,
    )

    inv_scen = report["scenarios"]["regime_high_base_fee_inventory"]
    assert inv_scen["execution_executed"] is True
    assert inv_scen["passed"] is False
    assert inv_scen["execution"]["zero_wei_residuals"] is False
    assert inv_scen["execution"]["residuals_wei"]["executor_eth"] == 1
    assert report["all_scenarios_passed"] is False
    assert report["all_invariants_passed"] is False
    assert report["summary"]["all_three_paths_executed_onchain"] is False
    assert "executed_inventory_gas_used" not in report["summary"]
    assert report["summary"]["inventory_regime_validated"] is False


# ---------------------------------------------------------------------------
# 4b. Wave 39 --inventory-call-style packed (68B 0d / 100B 1d) tests
# ---------------------------------------------------------------------------


def test_cli_inventory_call_style_default_exact_and_main_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_arg_parser()
    out_file = tmp_path / "drill_packed.json"

    args_default = parser.parse_args(["--out", str(out_file)])
    assert args_default.inventory_call_style == "exact"

    args_packed = parser.parse_args(["--inventory-call-style", "packed", "--out", str(out_file)])
    assert args_packed.inventory_call_style == "packed"

    with pytest.raises(SystemExit):
        parser.parse_args(["--inventory-call-style", "legacy", "--out", str(out_file)])

    captured: dict[str, Any] = {}

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "summary": {
                "selected_executor_modes": ["atomic_wsteth_two_hop", "atomic_ekubo", "inventory"]
            },
            "report_sha256": "0" * 64,
        }

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill.run_reth_dynamic_pbs_drill", _fake_runner
    )
    rc = main(
        [
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "packed",
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    assert captured["execute_inventory_onchain"] is True
    assert captured["inventory_call_style"] == "packed"


def test_validate_dynamic_drill_params_inventory_call_style_fail_closed() -> None:
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 200_000_000_000_000_000,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _INVENTORY_RETH_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }
    mp1 = "0x0000000000000000000000000000000000000001"
    mp2 = "0x0000000000000000000000000000000000000002"
    mp3 = "0x0000000000000000000000000000000000000003"

    # Default exact allows 2 minipools.
    ok_exact = validate_dynamic_drill_params(**base_kwargs, minipools=(mp1, mp2))
    assert ok_exact["inventory_call_style"] == "exact"

    # Packed allows 0, 1, or 2 unique minipools.
    for valid_mps in ((), (mp1,), (mp1, mp2)):
        assert (
            validate_dynamic_drill_params(
                **base_kwargs, minipools=valid_mps, inventory_call_style="packed"
            )["inventory_call_style"]
            == "packed"
        )

    # Unsupported call style rejected fail-closed.
    for bad_style in ("legacy", "", None, 1):
        with pytest.raises(ValueError, match="unsupported inventory_call_style"):
            validate_dynamic_drill_params(**base_kwargs, inventory_call_style=bad_style)  # type: ignore[arg-type]

    # Packed with >2 minipools or duplicate minipools rejected fail-closed regardless of onchain.
    for onchain in (False, True):
        with pytest.raises(ValueError, match="supports at most 2 minipools"):
            validate_dynamic_drill_params(
                **base_kwargs,
                minipools=(mp1, mp2, mp3),
                execute_inventory_onchain=onchain,
                inventory_call_style="packed",
            )
        with pytest.raises(ValueError, match="duplicates"):
            validate_dynamic_drill_params(
                **base_kwargs,
                minipools=(
                    "0x000000000000000000000000000000000000bEEF",
                    "0x000000000000000000000000000000000000beef",
                ),
                execute_inventory_onchain=onchain,
                inventory_call_style="packed",
            )

    # Packed rejects probe_size >= 2**96 fail-closed.
    with pytest.raises(ValueError, match=r"probe_size_reth_wei < 2\*\*96"):
        validate_dynamic_drill_params(
            **{**base_kwargs, "probe_size_reth_wei": 1 << 96},
            inventory_call_style="packed",
        )


def test_pack_and_encode_inventory_burn_packed_calldata_exact_and_overflow_rejection() -> None:
    mask96 = (1 << 96) - 1
    mask64 = (1 << 64) - 1
    mp_addr = "0x000000000000000000000000000000000000bEEF"
    mp_cs = Web3.to_checksum_address(normalize_address(mp_addr))

    # 1. Exact bit-packing roundtrip on realistic + max boundary + min boundary values.
    cases = [
        (
            _PROBE_SIZE_WEI,
            _ETH_REDEEMED_WEI,
            _BRIBE_WEI,
            _ETH_REDEEMED_WEI - _BRIBE_WEI,
            _TIMESTAMP_S + 600,
        ),
        (mask96, mask96, mask64, mask96, mask64),
        (1, 0, 0, 0, 0),
    ]
    contract = Web3().eth.contract(abi=_minimal_inventory_abi(include_packed=True))
    for burn, min_eth, bribe, min_net, dl in cases:
        word0, word1 = pack_inventory_burn_words(
            deadline=dl,
            reth_burn_wei=burn,
            min_eth_out_wei=min_eth,
            bribe_wei=bribe,
            min_net_eth_after_bribe_wei=min_net,
        )
        assert (word0 & mask96) == burn
        assert ((word0 >> 96) & mask96) == min_eth
        assert (word0 >> 192) == bribe
        assert (word1 & mask96) == min_net
        assert ((word1 >> 96) & mask64) == dl
        assert (word1 >> 160) == 0

        # 0d -> 68 bytes & exact ABI parity with Web3 contract encoding.
        cd0 = encode_inventory_burn_packed_calldata(
            deadline=dl,
            reth_burn_wei=burn,
            min_eth_out_wei=min_eth,
            bribe_wei=bribe,
            min_net_eth_after_bribe_wei=min_net,
            minipools=(),
        )
        raw0 = bytes.fromhex(cd0.removeprefix("0x"))
        assert len(raw0) == 68
        assert raw0[:4] == _INVENTORY_PACKED_SELECTOR
        assert abi_decode(["uint256", "uint256"], raw0[4:]) == (word0, word1)
        abi_cd0 = contract.functions.executeInventoryBurnPacked(
            word0, word1
        )._encode_transaction_data()
        abi_cd0_hex = ("0x" + abi_cd0.hex()) if isinstance(abi_cd0, bytes) else str(abi_cd0)
        assert cd0.lower() == abi_cd0_hex.lower()

        # 1d -> 100 bytes & exact ABI parity with Web3 contract encoding.
        cd1 = encode_inventory_burn_packed_calldata(
            deadline=dl,
            reth_burn_wei=burn,
            min_eth_out_wei=min_eth,
            bribe_wei=bribe,
            min_net_eth_after_bribe_wei=min_net,
            minipools=(mp_addr,),
        )
        raw1 = bytes.fromhex(cd1.removeprefix("0x"))
        assert len(raw1) == 100
        assert raw1[:4] == _INVENTORY_PACKED1_SELECTOR
        dec_w0, dec_w1, dec_mp = abi_decode(["uint256", "uint256", "address"], raw1[4:])
        assert (dec_w0, dec_w1, normalize_address(str(dec_mp))) == (
            word0,
            word1,
            normalize_address(mp_addr),
        )
        abi_cd1 = contract.functions.executeInventoryBurnPacked1(
            word0, word1, mp_cs
        )._encode_transaction_data()
        abi_cd1_hex = ("0x" + abi_cd1.hex()) if isinstance(abi_cd1, bytes) else str(abi_cd1)
        assert cd1.lower() == abi_cd1_hex.lower()

    # 2. Strict overflow, underflow, type, and minipool rejections fail closed.
    valid = {
        "deadline": _TIMESTAMP_S + 600,
        "reth_burn_wei": _PROBE_SIZE_WEI,
        "min_eth_out_wei": _ETH_REDEEMED_WEI,
        "bribe_wei": _BRIBE_WEI,
        "min_net_eth_after_bribe_wei": _ETH_REDEEMED_WEI - _BRIBE_WEI,
    }
    for field, bad_val in (
        ("reth_burn_wei", 0),
        ("reth_burn_wei", -1),
        ("reth_burn_wei", 1 << 96),
        ("min_eth_out_wei", -1),
        ("min_eth_out_wei", 1 << 96),
        ("bribe_wei", -1),
        ("bribe_wei", 1 << 64),
        ("min_net_eth_after_bribe_wei", -1),
        ("min_net_eth_after_bribe_wei", 1 << 96),
        ("deadline", -1),
        ("deadline", 1 << 64),
    ):
        with pytest.raises(ValueError):
            encode_inventory_burn_packed_calldata(**{**valid, field: bad_val})

    for field, bad_type in (
        ("reth_burn_wei", True),
        ("bribe_wei", 1.5),
        ("deadline", "100"),
    ):
        with pytest.raises(TypeError):
            encode_inventory_burn_packed_calldata(**{**valid, field: bad_type})  # type: ignore[arg-type]

    mp2_addr = "0x000000000000000000000000000000000000cAFE"
    mp2_cs = Web3.to_checksum_address(normalize_address(mp2_addr))
    cd2 = encode_inventory_burn_packed_calldata(
        **valid,
        minipools=(mp_addr, mp2_addr),
    )
    raw2 = bytes.fromhex(cd2.removeprefix("0x"))
    assert len(raw2) == 132
    assert raw2[:4] == _INVENTORY_PACKED2_SELECTOR
    w0_v, w1_v = pack_inventory_burn_words(**valid)
    dec_w0_2, dec_w1_2, dec_mp0_2, dec_mp1_2 = abi_decode(
        ["uint256", "uint256", "address", "address"], raw2[4:]
    )
    assert (
        dec_w0_2,
        dec_w1_2,
        normalize_address(str(dec_mp0_2)),
        normalize_address(str(dec_mp1_2)),
    ) == (w0_v, w1_v, normalize_address(mp_addr), normalize_address(mp2_addr))
    abi_cd2 = contract.functions.executeInventoryBurnPacked2(
        w0_v, w1_v, mp_cs, mp2_cs
    )._encode_transaction_data()
    abi_cd2_hex = ("0x" + abi_cd2.hex()) if isinstance(abi_cd2, bytes) else str(abi_cd2)
    assert cd2.lower() == abi_cd2_hex.lower()

    with pytest.raises(ValueError, match="at most 2 minipools"):
        encode_inventory_burn_packed_calldata(
            **valid,
            minipools=(
                "0x0000000000000000000000000000000000000001",
                "0x0000000000000000000000000000000000000002",
                "0x0000000000000000000000000000000000000003",
            ),
        )
    with pytest.raises(ValueError, match="duplicate"):
        encode_inventory_burn_packed_calldata(
            **valid,
            minipools=(mp_addr, mp_addr.lower()),
        )
    with pytest.raises(ValueError, match="zero address"):
        encode_inventory_burn_packed_calldata(
            **valid,
            minipools=("0x0000000000000000000000000000000000000000",),
        )
    with pytest.raises(TypeError, match="sequence of addresses"):
        encode_inventory_burn_packed_calldata(**valid, minipools=mp_addr)


def test_run_dynamic_pbs_drill_on_w3_packed_0d_and_1d_mocked_and_abi_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Packed 0d (68B) & 1d (100B) mocked execution, ABI parity/fallback, and exact compat."""
    # 1. Wave 39 artifact WITH packed ABI: 0d (68B) execution + EIP-2930 access list + redaction.
    w39_dir = tmp_path / "w39_artifacts"
    _write_fake_artifacts(w39_dir, include_inventory=True, include_packed_abi=True)
    mock_w3_0d = _MockThreePathWeb3(inv_access_list_supported=True, inv_gas_used=142_888)
    rep_0d = run_dynamic_pbs_drill_on_w3(
        mock_w3_0d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w39_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_PROBE_SIZE_WEI + 1,
        use_access_list=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
    )
    assert rep_0d["all_scenarios_passed"] is True
    assert rep_0d["all_invariants_passed"] is True
    assert rep_0d["fork_provenance"]["inventory_call_style"] == "packed"
    assert rep_0d["summary"]["all_three_paths_executed_onchain"] is True
    assert rep_0d["summary"]["executed_inventory_gas_used"] == 142_888
    inv_exec_0d = rep_0d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_exec_0d["path"] == "executeInventoryBurnPacked"
    assert inv_exec_0d["calldata_bytes"] == 68
    assert inv_exec_0d["status"] == 1
    assert inv_exec_0d["dust_sentinel_preserved"] is True
    assert inv_exec_0d["tokens_burned_event_verified"] is True
    assert inv_exec_0d["residuals_wei"] == {
        "executor_eth": 0,
        "executor_reth": 0,
        "coinbase": 0,
        "operator": 0,
    }
    assert inv_exec_0d["zero_wei_residuals"] is True
    assert inv_exec_0d["access_list_entries"] == 1
    assert mock_w3_0d.last_inv_selector == _INVENTORY_PACKED_SELECTOR
    assert mock_w3_0d.last_inv_calldata_bytes == 68
    serialized_0d = canonical_json(rep_0d).decode("utf-8").lower()
    for raw_hex in mock_w3_0d.sent_raw_txs:
        assert raw_hex.lower() not in serialized_0d
        assert raw_hex.removeprefix("0x").lower() not in serialized_0d
    _assert_no_floats(rep_0d)
    body_0d = {k: v for k, v in rep_0d.items() if k != "report_sha256"}
    assert rep_0d["report_sha256"] == sha256_hex(canonical_json(body_0d))

    # 2. Wave 39 artifact WITH packed ABI: 1d (100B) execution with approved minipool!
    mp = "0x000000000000000000000000000000000000bEEF"
    mock_w3_1d = _MockThreePathWeb3(inv_access_list_supported=True, inv_gas_used=161_234)
    rep_1d = run_dynamic_pbs_drill_on_w3(
        mock_w3_1d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w39_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp,),
        use_access_list=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
    )
    assert rep_1d["all_scenarios_passed"] is True
    assert rep_1d["all_invariants_passed"] is True
    assert rep_1d["fork_provenance"]["inventory_call_style"] == "packed"
    inv_exec_1d = rep_1d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_exec_1d["path"] == "executeInventoryBurnPacked1"
    assert inv_exec_1d["calldata_bytes"] == 100
    assert inv_exec_1d["zero_wei_residuals"] is True
    assert mock_w3_1d.last_inv_selector == _INVENTORY_PACKED1_SELECTOR
    assert mock_w3_1d.last_inv_calldata_bytes == 100
    assert mock_w3_1d.last_inv_packed_minipool == normalize_address(mp)
    assert mock_w3_1d.inv_allowlist_enforced is True
    assert normalize_address(mp) in mock_w3_1d.inv_approved_minipools

    # 3. Clean fallback against Wave 38 artifact WITHOUT packed methods in ABI.
    w38_dir = tmp_path / "w38_artifacts"
    _write_fake_artifacts(w38_dir, include_inventory=True, include_packed_abi=False)
    mock_w3_fb = _MockThreePathWeb3(inv_gas_used=143_111)
    rep_fb = run_dynamic_pbs_drill_on_w3(
        mock_w3_fb,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w38_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
    )
    assert rep_fb["all_invariants_passed"] is True
    assert (
        rep_fb["scenarios"]["regime_high_base_fee_inventory"]["execution"]["path"]
        == "executeInventoryBurnPacked"
    )
    assert (
        rep_fb["scenarios"]["regime_high_base_fee_inventory"]["execution"]["calldata_bytes"] == 68
    )
    assert mock_w3_fb.last_inv_calldata_bytes == 68

    # 4. Shadow-only (execute_inventory_onchain=False) packed envelope preserves 68B metadata.
    rep_shadow = run_dynamic_pbs_drill_on_w3(
        _MockThreePathWeb3(),  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w38_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=False,
        inventory_call_style="packed",
    )
    assert rep_shadow["all_invariants_passed"] is True
    assert rep_shadow["fork_provenance"]["inventory_call_style"] == "packed"
    shadow_exec = rep_shadow["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert shadow_exec["executed_on_fork"] is False
    assert shadow_exec["path"] == "executeInventoryBurnPacked"
    assert shadow_exec["calldata_bytes"] == 68

    # 5. Default "exact" keeps 100% Wave 38 JSON schema (no inventory_call_style/calldata_bytes).
    mock_w3_exact = _MockThreePathWeb3(inv_gas_used=150_211)
    rep_exact = run_dynamic_pbs_drill_on_w3(
        mock_w3_exact,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w39_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=True,
    )
    assert rep_exact["all_invariants_passed"] is True
    assert "inventory_call_style" not in rep_exact["fork_provenance"]
    inv_exec_exact = rep_exact["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_exec_exact["path"] == "executeInventoryBurnExact"
    assert "calldata_bytes" not in inv_exec_exact

    # 6. Fail-closed if compiled ABI DOES expose executeInventoryBurnPacked and bytes differ!
    orig_encode = __import__(
        "scripts.run_reth_dynamic_pbs_drill", fromlist=["_encode_calldata"]
    )._encode_calldata

    def _tampered_encode(fn: Any) -> str:
        res = orig_encode(fn)
        if getattr(fn, "_fn_name", "") == "executeInventoryBurnPacked":
            return "0x" + ("ff" * 68)
        return str(res)

    monkeypatch.setattr("scripts.run_reth_dynamic_pbs_drill._encode_calldata", _tampered_encode)
    with pytest.raises(
        RuntimeError,
        match="encode_inventory_burn_packed_calldata diverged from Solidity ABI",
    ):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w39_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
        )


# ---------------------------------------------------------------------------
# 5. Real offline local Osaka Anvil 3-path E2E (runs when anvil + compiled artifacts exist)
# ---------------------------------------------------------------------------


def _resolve_compiled_artifacts_dir() -> Path:
    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    if env_out:
        candidate = Path(env_out)
        if candidate.is_dir():
            return candidate
    return _REPO_ROOT / "contracts/out"


def _has_local_anvil_and_3path_artifacts() -> bool:
    if shutil.which("anvil") is None:
        return False
    root = _resolve_compiled_artifacts_dir()
    required = (
        "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json",
        "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
        "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
        "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
        "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
        "PoolManager.sol/PoolManager.json",
    )
    return all((root / rel).is_file() for rel in required)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _deploy_compiled_contract(
    w3: Web3,
    deployer: Any,
    artifacts_dir: Path,
    rel_path: str,
    *ctor_args: Any,
) -> Any:
    data = json.loads((artifacts_dir / rel_path).read_text(encoding="utf-8"))
    abi = data["abi"]
    bytecode = data["bytecode"]["object"]
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx = factory.constructor(*ctor_args).build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(deployer.address),
            "gas": 8_000_000,
            "maxFeePerGas": 10_000_000_000,
            "maxPriorityFeePerGas": 0,
        }
    )
    signed = deployer.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    assert int(receipt["status"]) == 1
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _send_compiled_call(w3: Web3, caller: Any, contract_fn: Any) -> None:
    tx = contract_fn.build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(caller.address),
            "gas": 5_000_000,
            "maxFeePerGas": 10_000_000_000,
            "maxPriorityFeePerGas": 0,
        }
    )
    signed = caller.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    assert int(receipt["status"]) == 1


@pytest.mark.skipif(
    not _has_local_anvil_and_3path_artifacts(),
    reason="requires local `anvil` binary and compiled Inventory + Atomic executors + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_local_osaka_anvil_3path_e2e() -> None:
    """Real offline Osaka Anvil E2E executing all 3 compiled Solidity burn executors."""
    artifacts_dir = _resolve_compiled_artifacts_dir()
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "osaka",
            "--chain-id",
            "1",
            "--base-fee",
            "100000000",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        reth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_compiled_call(
            w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD)
        )

        mock_ekubo = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_compiled_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            "0x0000000000000000000000000000000000000000",
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18)
        )
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        # Seed non-DEX donor (Aave v3 aEthrETH vault) with real rETH balance on local Anvil.
        aave_donor_cs = Web3.to_checksum_address(NON_DEX_RETH_DONOR_CANDIDATES[0])
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(aave_donor_cs, 10 * 10**18))
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        report = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            execute_inventory_onchain=True,
        )

        assert report["all_scenarios_passed"] is True
        assert report["all_invariants_passed"] is True
        assert report["summary"]["all_three_paths_executed_onchain"] is True
        assert report["summary"]["both_atomic_paths_executed_onchain"] is True
        assert type(report["summary"]["executed_inventory_gas_used"]) is int
        assert report["summary"]["executed_inventory_gas_used"] > 0
        inv_scen = report["scenarios"]["regime_high_base_fee_inventory"]
        assert inv_scen["execution_executed"] is True
        assert inv_scen["execution"]["status"] == 1
        assert inv_scen["execution"]["dust_sentinel_preserved"] is True
        assert inv_scen["execution"]["residuals_wei"] == {
            "executor_eth": 0,
            "executor_reth": 0,
            "coinbase": 0,
            "operator": 0,
        }
        assert inv_scen["execution"]["zero_wei_residuals"] is True
        assert inv_scen["execution"]["remaining_reth_balance_wei"] == (
            _INVENTORY_RETH_WEI - _PROBE_SIZE_WEI
        )
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 6. Wave 40: 100B Packed Atomic Ekubo + --inventory-sentinel-wei {0,1}
# ---------------------------------------------------------------------------


def test_cli_parser_and_main_atomic_call_style_and_inventory_sentinel_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI defaults keep Wave 38/39 compat; opt-in packed atomic & sentinel=0 forward cleanly."""
    parser = build_arg_parser()
    out_path = tmp_path / "drill.json"

    default_args = parser.parse_args(["--out", str(out_path)])
    assert default_args.atomic_call_style == "struct"
    assert default_args.inventory_sentinel_wei == 1

    opt_args = parser.parse_args(
        [
            "--out",
            str(out_path),
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "packed",
            "--atomic-call-style",
            "packed",
            "--inventory-sentinel-wei",
            "0",
        ]
    )
    assert opt_args.atomic_call_style == "packed"
    assert opt_args.inventory_sentinel_wei == 0

    with pytest.raises(SystemExit):
        parser.parse_args(["--out", str(out_path), "--atomic-call-style", "invalid"])

    captured: dict[str, Any] = {}

    def _fake_run(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "summary": {
                "selected_executor_modes": ["atomic_wsteth_two_hop", "atomic_ekubo", "inventory"]
            },
            "self_bid_collisions_admitted": 0,
            "report_sha256": "0" * 64,
        }

    monkeypatch.setattr("scripts.run_reth_dynamic_pbs_drill.run_reth_dynamic_pbs_drill", _fake_run)
    rc = main(
        [
            "--out",
            str(out_path),
            "--execute-inventory-onchain",
            "--atomic-call-style",
            "packed",
            "--inventory-sentinel-wei",
            "0",
        ]
    )
    assert rc == 0
    assert captured["atomic_call_style"] == "packed"
    assert captured["inventory_sentinel_wei"] == 0


def test_validate_dynamic_drill_params_atomic_packed_and_inventory_sentinel() -> None:
    """Fail-closed validation for atomic_call_style and inventory_sentinel_wei (0..1e9)."""
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 0,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _PROBE_SIZE_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }

    # Invalid atomic_call_style rejected fail-closed.
    for bad_style in ("exact", "packed1", "", 1, True):
        with pytest.raises(ValueError, match="unsupported atomic_call_style"):
            validate_dynamic_drill_params(**{**base_kwargs, "atomic_call_style": bad_style})  # type: ignore[arg-type]

    # Packed atomic supports 0/1 minipool (0d/1d), rejecting >1 minipool and >=2**96 probe size.
    mp = "0x000000000000000000000000000000000000bEEF"
    mp2 = "0x000000000000000000000000000000000000cAFE"
    ok_atomic_1d = validate_dynamic_drill_params(
        **{**base_kwargs, "atomic_call_style": "packed", "minipools": (mp,)}
    )
    assert ok_atomic_1d["atomic_call_style"] == "packed"
    assert ok_atomic_1d["minipools"] == (normalize_address(mp),)
    with pytest.raises(ValueError, match="at most 1 minipool"):
        validate_dynamic_drill_params(
            **{**base_kwargs, "atomic_call_style": "packed", "minipools": (mp, mp2)}
        )
    with pytest.raises(ValueError, match="probe_size_reth_wei < 2\\*\\*96"):
        validate_dynamic_drill_params(
            **{**base_kwargs, "atomic_call_style": "packed", "probe_size_reth_wei": 1 << 96}
        )

    ok_atomic = validate_dynamic_drill_params(**{**base_kwargs, "atomic_call_style": "packed"})
    assert ok_atomic["atomic_call_style"] == "packed"
    assert ok_atomic["inventory_sentinel_wei"] == 1

    # inventory_sentinel_wei strict int bounds: 0..1_000_000_000.
    for bad_sentinel in (-1, 1_000_000_001):
        with pytest.raises(ValueError, match="inventory_sentinel_wei"):
            validate_dynamic_drill_params(**{**base_kwargs, "inventory_sentinel_wei": bad_sentinel})
    for bad_sentinel_type in (True, False, 1.0, "0"):
        with pytest.raises(TypeError, match="inventory_sentinel_wei"):
            validate_dynamic_drill_params(
                **{**base_kwargs, "inventory_sentinel_wei": bad_sentinel_type}  # type: ignore[arg-type]
            )

    # sentinel=0 allows exact inventory_reth_wei == probe_size_reth_wei on-chain!
    ok_s0 = validate_dynamic_drill_params(
        **{
            **base_kwargs,
            "execute_inventory_onchain": True,
            "inventory_sentinel_wei": 0,
            "inventory_reth_wei": _PROBE_SIZE_WEI,
        }
    )
    assert ok_s0["inventory_sentinel_wei"] == 0
    assert ok_s0["inventory_reth_wei"] == _PROBE_SIZE_WEI

    with pytest.raises(ValueError, match="warm dust sentinel"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "execute_inventory_onchain": True,
                "inventory_sentinel_wei": 0,
                "inventory_reth_wei": _PROBE_SIZE_WEI - 1,
            }
        )

    # Larger sentinel (e.g. 10 wei) requires inventory_reth_wei >= probe_size + 10.
    with pytest.raises(ValueError, match="warm dust sentinel"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "execute_inventory_onchain": True,
                "inventory_sentinel_wei": 10,
                "inventory_reth_wei": _PROBE_SIZE_WEI + 9,
            }
        )
    ok_s10 = validate_dynamic_drill_params(
        **{
            **base_kwargs,
            "execute_inventory_onchain": True,
            "inventory_sentinel_wei": 10,
            "inventory_reth_wei": _PROBE_SIZE_WEI + 10,
        }
    )
    assert ok_s10["inventory_sentinel_wei"] == 10


def test_pack_and_encode_atomic_ekubo_packed_calldata_exactness_and_bounds() -> None:
    """100B exactness, bit-layout roundtrip, overflow/minipool bounds, and compiled ABI parity."""
    mask96 = (1 << 96) - 1
    mask64 = (1 << 64) - 1
    max_skip = 0x7FFF_FFFF
    pool_cfg_hex = "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
    pool_cfg_bytes = bytes.fromhex(pool_cfg_hex[2:])
    default_sqrt = int("0x00000000400065a8177fae27", 16)

    cases = [
        (_PROBE_SIZE_WEI, default_sqrt, _BRIBE_WEI, _PROBE_SIZE_WEI, _TIMESTAMP_S + 600, 1, 0),
        (mask96, mask96, mask64, mask96, mask64, mask64, max_skip),
        (1, 1, 0, 1, 0, 0, 7),
    ]
    contract = Web3().eth.contract(abi=_minimal_atomic_abi(include_packed=True))
    compiled_artifact = (
        _resolve_compiled_artifacts_dir()
        / "OasisAtomicRethBurnExecutor.sol"
        / "OasisAtomicRethBurnExecutor.json"
    )
    compiled_contract = (
        Web3().eth.contract(abi=json.loads(compiled_artifact.read_text(encoding="utf-8"))["abi"])
        if compiled_artifact.is_file()
        else None
    )

    for abs_amt, sqrt_lim, bribe, min_reth, dl, min_net, skip in cases:
        word0, word1 = pack_atomic_ekubo_words(
            abs_swap_amount_wei=abs_amt,
            sqrt_ratio_limit=sqrt_lim,
            bribe_wei=bribe,
            min_reth_out_wei=min_reth,
            deadline=dl,
            min_net_eth_after_bribe_wei=min_net,
            skip_ahead=skip,
        )
        assert (word0 & mask96) == abs_amt
        assert ((word0 >> 96) & mask96) == sqrt_lim
        assert (word0 >> 192) == bribe
        assert (word1 & mask96) == min_reth
        assert ((word1 >> 96) & mask64) == dl
        assert ((word1 >> 160) & mask64) == min_net
        assert (word1 >> 224) == skip
        assert (word1 >> 255) == 0

        cd_bytes_in = encode_atomic_ekubo_packed_calldata(
            pool_config=pool_cfg_bytes,
            abs_swap_amount_wei=abs_amt,
            sqrt_ratio_limit=sqrt_lim,
            bribe_wei=bribe,
            min_reth_out_wei=min_reth,
            deadline=dl,
            min_net_eth_after_bribe_wei=min_net,
            skip_ahead=skip,
        )
        cd_hex_in = encode_atomic_ekubo_packed_calldata(
            pool_config=pool_cfg_hex,
            abs_swap_amount_wei=abs_amt,
            sqrt_ratio_limit=sqrt_lim,
            bribe_wei=bribe,
            min_reth_out_wei=min_reth,
            deadline=dl,
            min_net_eth_after_bribe_wei=min_net,
            skip_ahead=skip,
        )
        assert cd_bytes_in == cd_hex_in
        raw = bytes.fromhex(cd_bytes_in.removeprefix("0x"))
        assert len(raw) == 100
        assert raw[:4] == _ATOMIC_EKUBO_PACKED_SELECTOR
        dec_cfg, dec_w0, dec_w1 = abi_decode(["bytes32", "uint256", "uint256"], raw[4:])
        assert (bytes(dec_cfg), int(dec_w0), int(dec_w1)) == (pool_cfg_bytes, word0, word1)

        # Parity against minimal ABI AND compiled Solidity artifact ABI when present.
        abi_cd = contract.functions.executeAtomicBurnEkuboPacked(
            pool_cfg_bytes, word0, word1
        )._encode_transaction_data()
        abi_cd_hex = ("0x" + abi_cd.hex()) if isinstance(abi_cd, bytes) else str(abi_cd)
        assert cd_bytes_in.lower() == abi_cd_hex.lower()

        if compiled_contract is not None:
            comp_cd = compiled_contract.functions.executeAtomicBurnEkuboPacked(
                pool_cfg_bytes, word0, word1
            )._encode_transaction_data()
            comp_cd_hex = ("0x" + comp_cd.hex()) if isinstance(comp_cd, bytes) else str(comp_cd)
            assert cd_bytes_in.lower() == comp_cd_hex.lower()

    valid: dict[str, Any] = {
        "pool_config": pool_cfg_bytes,
        "abs_swap_amount_wei": _PROBE_SIZE_WEI,
        "sqrt_ratio_limit": default_sqrt,
        "bribe_wei": _BRIBE_WEI,
        "min_reth_out_wei": _PROBE_SIZE_WEI,
        "deadline": _TIMESTAMP_S + 600,
        "min_net_eth_after_bribe_wei": 1,
        "skip_ahead": 0,
    }
    for field, bad_val in (
        ("abs_swap_amount_wei", 0),
        ("abs_swap_amount_wei", -1),
        ("abs_swap_amount_wei", 1 << 96),
        ("sqrt_ratio_limit", 0),
        ("sqrt_ratio_limit", 1 << 96),
        ("bribe_wei", -1),
        ("bribe_wei", 1 << 64),
        ("min_reth_out_wei", 0),
        ("min_reth_out_wei", 1 << 96),
        ("deadline", -1),
        ("deadline", 1 << 64),
        ("min_net_eth_after_bribe_wei", -1),
        ("min_net_eth_after_bribe_wei", 1 << 64),
        ("skip_ahead", -1),
        ("skip_ahead", 1 << 31),
        ("pool_config", b"\x00" * 32),
        ("pool_config", b"\x01" + b"\x00" * 31),
        ("pool_config", b"\x00" * 31),
    ):
        with pytest.raises(ValueError):
            encode_atomic_ekubo_packed_calldata(**{**valid, field: bad_val})

    for field, bad_type in (
        ("abs_swap_amount_wei", True),
        ("bribe_wei", 1.5),
        ("skip_ahead", "0"),
        ("pool_config", 123),
        ("minipools", "0x000000000000000000000000000000000000bEEF"),
    ):
        with pytest.raises(TypeError):
            encode_atomic_ekubo_packed_calldata(**{**valid, field: bad_type})

    mp1 = "0x000000000000000000000000000000000000bEEF"
    mp2 = "0x000000000000000000000000000000000000cAFE"
    cd1 = encode_atomic_ekubo_packed_calldata(**valid, minipools=(mp1,))
    raw1 = bytes.fromhex(cd1.removeprefix("0x"))
    assert len(raw1) == 132
    assert raw1[:4] == _ATOMIC_EKUBO_PACKED1_SELECTOR
    w0_v, w1_v = pack_atomic_ekubo_words(
        abs_swap_amount_wei=valid["abs_swap_amount_wei"],
        sqrt_ratio_limit=valid["sqrt_ratio_limit"],
        bribe_wei=valid["bribe_wei"],
        min_reth_out_wei=valid["min_reth_out_wei"],
        deadline=valid["deadline"],
        min_net_eth_after_bribe_wei=valid["min_net_eth_after_bribe_wei"],
        skip_ahead=valid["skip_ahead"],
    )
    dec_cfg1, dec_mp1, dec_w0_1, dec_w1_1 = abi_decode(
        ["bytes32", "address", "uint256", "uint256"], raw1[4:]
    )
    assert (bytes(dec_cfg1), normalize_address(str(dec_mp1)), int(dec_w0_1), int(dec_w1_1)) == (
        pool_cfg_bytes,
        normalize_address(mp1),
        w0_v,
        w1_v,
    )
    abi_cd1 = contract.functions.executeAtomicBurnEkuboPacked1(
        pool_cfg_bytes, Web3.to_checksum_address(normalize_address(mp1)), w0_v, w1_v
    )._encode_transaction_data()
    abi_cd1_hex = ("0x" + abi_cd1.hex()) if isinstance(abi_cd1, bytes) else str(abi_cd1)
    assert cd1.lower() == abi_cd1_hex.lower()
    if compiled_contract is not None and any(
        entry.get("name") == "executeAtomicBurnEkuboPacked1"
        for entry in compiled_contract.abi
        if isinstance(entry, dict)
    ):
        comp_cd1 = compiled_contract.functions.executeAtomicBurnEkuboPacked1(
            pool_cfg_bytes, Web3.to_checksum_address(normalize_address(mp1)), w0_v, w1_v
        )._encode_transaction_data()
        comp_cd1_hex = ("0x" + comp_cd1.hex()) if isinstance(comp_cd1, bytes) else str(comp_cd1)
        assert cd1.lower() == comp_cd1_hex.lower()

    with pytest.raises(ValueError, match="at most 1 minipool"):
        encode_atomic_ekubo_packed_calldata(**valid, minipools=(mp1, mp2))
    with pytest.raises(ValueError, match="zero address"):
        encode_atomic_ekubo_packed_calldata(**valid, minipools=("0x" + "00" * 20,))


def test_run_dynamic_pbs_drill_on_w3_atomic_packed_and_sentinel_zero_mocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mocked 100B packed atomic Ekubo + sentinel=0 execution, ABI guards, and default compat."""
    w40_dir = tmp_path / "w40_artifacts"
    _write_fake_artifacts(
        w40_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_set_sentinel=True,
    )

    # 1. Combined packed atomic Ekubo (100B) + packed inventory (68B) + sentinel=0 (drains to 0).
    mock_w3 = _MockThreePathWeb3(
        inv_access_list_supported=True,
        ekubo_gas_used=188_900,
        inv_gas_used=143_400,
    )
    rep = run_dynamic_pbs_drill_on_w3(
        mock_w3,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w40_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_PROBE_SIZE_WEI,  # Exact probe_size allowed when sentinel=0!
        use_access_list=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
        inventory_sentinel_wei=0,
    )
    assert rep["all_scenarios_passed"] is True
    assert rep["all_invariants_passed"] is True
    assert rep["fork_provenance"]["atomic_call_style"] == "packed"
    assert rep["fork_provenance"]["inventory_call_style"] == "packed"
    assert rep["fork_provenance"]["inventory_min_dust_sentinel_wei"] == 0
    assert "setMinDustSentinelWei:0" in mock_w3.inv_setup_calls

    ekubo_exec = rep["scenarios"]["regime_normal_base_fee"]["execution"]
    assert ekubo_exec["path"] == "executeAtomicBurnEkuboPacked"
    assert ekubo_exec["calldata_bytes"] == 100
    assert ekubo_exec["status"] == 1
    assert ekubo_exec["zero_wei_residuals"] is True
    assert mock_w3.last_atomic_ekubo_selector == _ATOMIC_EKUBO_PACKED_SELECTOR
    assert mock_w3.last_atomic_ekubo_calldata_bytes == 100

    twohop_exec = rep["scenarios"]["regime_low_base_fee"]["execution"]
    assert twohop_exec["path"] == "executeAtomicBurnWstethTwoHopPacked"
    assert twohop_exec["calldata_bytes"] == 164
    assert twohop_exec["status"] == 1
    assert twohop_exec["zero_wei_residuals"] is True
    assert twohop_exec["wsteth_conservation_verified"] is True
    assert twohop_exec["intent_calldata_parity"] is True
    assert mock_w3.last_atomic_twohop_selector == _ATOMIC_TWOHOP_PACKED_SELECTOR
    assert mock_w3.last_atomic_twohop_calldata_bytes == 164

    inv_exec = rep["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_exec["path"] == "executeInventoryBurnPacked"
    assert inv_exec["calldata_bytes"] == 68
    assert inv_exec["min_dust_sentinel_wei"] == 0
    assert inv_exec["remaining_reth_balance_wei"] == 0
    assert inv_exec["dust_sentinel_preserved"] is True
    assert inv_exec["zero_wei_residuals"] is True

    serialized = canonical_json(rep).decode("utf-8").lower()
    for raw_hex in mock_w3.sent_raw_txs:
        assert raw_hex.lower() not in serialized
        assert raw_hex.removeprefix("0x").lower() not in serialized
    _assert_no_floats(rep)
    body = {k: v for k, v in rep.items() if k != "report_sha256"}
    assert rep["report_sha256"] == sha256_hex(canonical_json(body))

    # 2. Default atomic_call_style="struct" & inventory_sentinel_wei=1 keep Wave 38/39 schema.
    mock_w3_default = _MockThreePathWeb3()
    rep_default = run_dynamic_pbs_drill_on_w3(
        mock_w3_default,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w40_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_PROBE_SIZE_WEI + 1,
        execute_inventory_onchain=True,
    )
    assert rep_default["all_invariants_passed"] is True
    assert "atomic_call_style" not in rep_default["fork_provenance"]
    assert rep_default["fork_provenance"]["inventory_min_dust_sentinel_wei"] == 1
    assert not any(c.startswith("setMinDustSentinelWei:") for c in mock_w3_default.inv_setup_calls)
    ekubo_default = rep_default["scenarios"]["regime_normal_base_fee"]["execution"]
    assert ekubo_default["path"] == "executeAtomicBurnEkubo"
    assert "calldata_bytes" not in ekubo_default
    twohop_default = rep_default["scenarios"]["regime_low_base_fee"]["execution"]
    assert twohop_default["path"] == "executeAtomicBurnWstethTwoHop"
    assert "calldata_bytes" not in twohop_default

    # 3. Clean fallback when atomic ABI lacks executeAtomicBurnEkuboPacked.
    legacy_dir = tmp_path / "legacy_artifacts"
    _write_fake_artifacts(
        legacy_dir,
        include_inventory=True,
        include_atomic_packed_abi=False,
        include_set_sentinel=False,
    )
    mock_w3_fb = _MockThreePathWeb3()
    rep_fb = run_dynamic_pbs_drill_on_w3(
        mock_w3_fb,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=legacy_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        atomic_call_style="packed",
    )
    assert rep_fb["all_invariants_passed"] is True
    assert (
        rep_fb["scenarios"]["regime_normal_base_fee"]["execution"]["path"]
        == "executeAtomicBurnEkuboPacked"
    )
    assert rep_fb["scenarios"]["regime_normal_base_fee"]["execution"]["calldata_bytes"] == 100
    assert (
        rep_fb["scenarios"]["regime_low_base_fee"]["execution"]["path"]
        == "executeAtomicBurnWstethTwoHopPacked"
    )
    assert rep_fb["scenarios"]["regime_low_base_fee"]["execution"]["calldata_bytes"] == 164
    assert rep_fb["scenarios"]["regime_low_base_fee"]["execution"]["intent_calldata_parity"] is None

    # 4. Fail-closed if inventory_sentinel_wei=0 is requested on ABI missing setMinDustSentinelWei.
    with pytest.raises(RuntimeError, match="missing setMinDustSentinelWei"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=legacy_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_PROBE_SIZE_WEI,
            execute_inventory_onchain=True,
            inventory_sentinel_wei=0,
        )

    # 5. Fail-closed if atomic ABI exposes packed functions and encoded bytes diverge.
    orig_encode = __import__(
        "scripts.run_reth_dynamic_pbs_drill", fromlist=["_encode_calldata"]
    )._encode_calldata

    def _tampered_atomic_encode(fn: Any) -> str:
        res = orig_encode(fn)
        if getattr(fn, "_fn_name", "") == "executeAtomicBurnEkuboPacked":
            return "0x" + ("aa" * 100)
        return str(res)

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill._encode_calldata", _tampered_atomic_encode
    )
    with pytest.raises(
        RuntimeError,
        match="encode_atomic_ekubo_packed_calldata diverged from Solidity ABI",
    ):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w40_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            atomic_call_style="packed",
        )

    def _tampered_twohop_encode(fn: Any) -> str:
        res = orig_encode(fn)
        if getattr(fn, "_fn_name", "") == "executeAtomicBurnWstethTwoHopPacked":
            return "0x" + ("bb" * 164)
        return str(res)

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill._encode_calldata", _tampered_twohop_encode
    )
    with pytest.raises(
        RuntimeError,
        match="encode_atomic_wsteth_two_hop_packed_calldata diverged from Solidity ABI",
    ):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w40_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            atomic_call_style="packed",
        )


def test_pack_and_encode_atomic_wsteth_two_hop_packed_calldata_exactness_and_bounds() -> None:
    """164B exactness, bit-layout roundtrip, overflow/hooks/minipools bounds, and ABI parity."""
    mask160 = (1 << 160) - 1
    mask96 = (1 << 96) - 1
    mask64 = (1 << 64) - 1
    mask24 = (1 << 24) - 1
    max_skip = 0x7FFF_FFFF
    min_sqrt_v4 = 4295128739
    max_sqrt_v4 = 1461446703485210103287273052203988822378723970342
    pool_cfg_hex = "0x0000000000000000000000000000000000000000000028f5c28f5c28800000c8"
    pool_cfg_bytes = bytes.fromhex(pool_cfg_hex[2:])
    default_sqrt = int("0x00000000400065a8177fae27", 16)

    cases = [
        (
            WSTETH_ADDRESS,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            0,
            _PROBE_SIZE_WEI,
            default_sqrt,
            _BRIBE_WEI,
            2 * _PROBE_SIZE_WEI,
            _PROBE_SIZE_WEI,
            _TIMESTAMP_S + 600,
            min_sqrt_v4 + 1,
            1,
        ),
        (
            WSTETH_ADDRESS,
            1_000_000,
            32_767,
            max_skip,
            mask96,
            mask96,
            mask64,
            mask96,
            mask96,
            mask64,
            max_sqrt_v4 - 1,
            mask64,
        ),
        (
            "0x0000000000000000000000000000000000000001",
            0,
            1,
            7,
            1,
            1,
            0,
            1,
            1,
            0,
            min_sqrt_v4 + 1,
            0,
        ),
    ]
    contract = Web3().eth.contract(abi=_minimal_atomic_abi(include_packed=True))
    compiled_artifact = (
        _resolve_compiled_artifacts_dir()
        / "OasisAtomicRethBurnExecutor.sol"
        / "OasisAtomicRethBurnExecutor.json"
    )
    compiled_contract = (
        Web3().eth.contract(abi=json.loads(compiled_artifact.read_text(encoding="utf-8"))["abi"])
        if compiled_artifact.is_file()
        else None
    )

    for (
        interm,
        fee,
        ts,
        skip,
        reth_out,
        ek_sqrt,
        bribe,
        max_eth,
        min_reth,
        dl,
        v4_sqrt,
        min_net,
    ) in cases:
        w0, w1, w2, w3 = pack_atomic_wsteth_two_hop_words(
            intermediate_token=interm,
            univ4_fee=fee,
            univ4_tick_spacing=ts,
            ekubo_skip_ahead=skip,
            reth_out_wei=reth_out,
            ekubo_sqrt_ratio_limit=ek_sqrt,
            bribe_wei=bribe,
            max_eth_owed_wei=max_eth,
            min_reth_out_wei=min_reth,
            deadline=dl,
            univ4_sqrt_price_limit_x96=v4_sqrt,
            min_net_eth_after_bribe_wei=min_net,
        )
        assert (w0 & mask160) == int(normalize_address(interm), 16)
        assert ((w0 >> 160) & mask24) == fee
        assert ((w0 >> 184) & mask24) == ts
        assert (w0 >> 208) == skip
        assert (w0 >> 239) == 0
        assert (w1 & mask96) == reth_out
        assert ((w1 >> 96) & mask96) == ek_sqrt
        assert (w1 >> 192) == bribe
        assert (w2 & mask96) == max_eth
        assert ((w2 >> 96) & mask96) == min_reth
        assert (w2 >> 192) == dl
        assert (w3 & mask160) == v4_sqrt
        assert ((w3 >> 160) & mask64) == min_net
        assert (w3 >> 224) == 0

        cd_bytes_in = encode_atomic_wsteth_two_hop_packed_calldata(
            ekubo_pool_config=pool_cfg_bytes,
            intermediate_token=interm,
            univ4_fee=fee,
            univ4_tick_spacing=ts,
            ekubo_skip_ahead=skip,
            reth_out_wei=reth_out,
            ekubo_sqrt_ratio_limit=ek_sqrt,
            bribe_wei=bribe,
            max_eth_owed_wei=max_eth,
            min_reth_out_wei=min_reth,
            deadline=dl,
            univ4_sqrt_price_limit_x96=v4_sqrt,
            min_net_eth_after_bribe_wei=min_net,
        )
        cd_hex_in = encode_atomic_wsteth_two_hop_packed_calldata(
            ekubo_pool_config=pool_cfg_hex,
            intermediate_token=interm,
            univ4_fee=fee,
            univ4_tick_spacing=ts,
            ekubo_skip_ahead=skip,
            reth_out_wei=reth_out,
            ekubo_sqrt_ratio_limit=ek_sqrt,
            bribe_wei=bribe,
            max_eth_owed_wei=max_eth,
            min_reth_out_wei=min_reth,
            deadline=dl,
            univ4_sqrt_price_limit_x96=v4_sqrt,
            min_net_eth_after_bribe_wei=min_net,
        )
        assert cd_bytes_in == cd_hex_in
        raw = bytes.fromhex(cd_bytes_in.removeprefix("0x"))
        assert len(raw) == 164
        assert raw[:4] == _ATOMIC_TWOHOP_PACKED_SELECTOR
        dec_cfg, dec_w0, dec_w1, dec_w2, dec_w3 = abi_decode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"], raw[4:]
        )
        assert (bytes(dec_cfg), int(dec_w0), int(dec_w1), int(dec_w2), int(dec_w3)) == (
            pool_cfg_bytes,
            w0,
            w1,
            w2,
            w3,
        )

        # Parity against minimal ABI AND compiled Solidity artifact ABI when present.
        abi_cd = contract.functions.executeAtomicBurnWstethTwoHopPacked(
            pool_cfg_bytes, w0, w1, w2, w3
        )._encode_transaction_data()
        abi_cd_hex = ("0x" + abi_cd.hex()) if isinstance(abi_cd, bytes) else str(abi_cd)
        assert cd_bytes_in.lower() == abi_cd_hex.lower()

        if compiled_contract is not None:
            comp_cd = compiled_contract.functions.executeAtomicBurnWstethTwoHopPacked(
                pool_cfg_bytes, w0, w1, w2, w3
            )._encode_transaction_data()
            comp_cd_hex = ("0x" + comp_cd.hex()) if isinstance(comp_cd, bytes) else str(comp_cd)
            assert cd_bytes_in.lower() == comp_cd_hex.lower()

    valid: dict[str, Any] = {
        "ekubo_pool_config": pool_cfg_bytes,
        "intermediate_token": WSTETH_ADDRESS,
        "univ4_fee": DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        "univ4_tick_spacing": DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        "ekubo_skip_ahead": 0,
        "reth_out_wei": _PROBE_SIZE_WEI,
        "ekubo_sqrt_ratio_limit": default_sqrt,
        "bribe_wei": _BRIBE_WEI,
        "max_eth_owed_wei": 2 * _PROBE_SIZE_WEI,
        "min_reth_out_wei": _PROBE_SIZE_WEI,
        "deadline": _TIMESTAMP_S + 600,
        "univ4_sqrt_price_limit_x96": min_sqrt_v4 + 1,
        "min_net_eth_after_bribe_wei": 1,
    }
    higher_than_reth = f"0x{(int(ROCKET_TOKEN_RETH_ADDRESS, 16) + 1):040x}"
    for field, bad_val in (
        ("intermediate_token", "0x0000000000000000000000000000000000000000"),
        ("intermediate_token", ROCKET_TOKEN_RETH_ADDRESS),
        ("intermediate_token", higher_than_reth),
        ("univ4_fee", -1),
        ("univ4_fee", 1_000_001),
        ("univ4_tick_spacing", 0),
        ("univ4_tick_spacing", -1),
        ("univ4_tick_spacing", 32_768),
        ("ekubo_skip_ahead", -1),
        ("ekubo_skip_ahead", 1 << 31),
        ("reth_out_wei", 0),
        ("reth_out_wei", -1),
        ("reth_out_wei", 1 << 96),
        ("ekubo_sqrt_ratio_limit", 0),
        ("ekubo_sqrt_ratio_limit", 1 << 96),
        ("bribe_wei", -1),
        ("bribe_wei", 1 << 64),
        ("max_eth_owed_wei", 0),
        ("max_eth_owed_wei", 1 << 96),
        ("min_reth_out_wei", 0),
        ("min_reth_out_wei", 1 << 96),
        ("deadline", -1),
        ("deadline", 1 << 64),
        ("univ4_sqrt_price_limit_x96", min_sqrt_v4),
        ("univ4_sqrt_price_limit_x96", max_sqrt_v4),
        ("min_net_eth_after_bribe_wei", -1),
        ("min_net_eth_after_bribe_wei", 1 << 64),
        ("ekubo_pool_config", b"\x00" * 32),
        ("ekubo_pool_config", b"\x01" + b"\x00" * 31),
        ("ekubo_pool_config", b"\x00" * 31),
        ("univ4_hooks", "0x000000000000000000000000000000000000bEEF"),
    ):
        with pytest.raises(ValueError):
            encode_atomic_wsteth_two_hop_packed_calldata(**{**valid, field: bad_val})

    for field, bad_type in (
        ("intermediate_token", 123),
        ("univ4_fee", True),
        ("univ4_tick_spacing", 1.0),
        ("reth_out_wei", True),
        ("bribe_wei", 1.5),
        ("ekubo_skip_ahead", "0"),
        ("ekubo_pool_config", 123),
        ("univ4_hooks", 0),
        ("minipools", "0x000000000000000000000000000000000000bEEF"),
    ):
        with pytest.raises(TypeError):
            encode_atomic_wsteth_two_hop_packed_calldata(**{**valid, field: bad_type})

    mp1 = "0x000000000000000000000000000000000000bEEF"
    mp2 = "0x000000000000000000000000000000000000cAFE"
    cd1 = encode_atomic_wsteth_two_hop_packed_calldata(**valid, minipools=(mp1,))
    raw1 = bytes.fromhex(cd1.removeprefix("0x"))
    assert len(raw1) == 196
    assert raw1[:4] == _ATOMIC_TWOHOP_PACKED1_SELECTOR
    w0_v, w1_v, w2_v, w3_v = pack_atomic_wsteth_two_hop_words(
        intermediate_token=valid["intermediate_token"],
        univ4_fee=valid["univ4_fee"],
        univ4_tick_spacing=valid["univ4_tick_spacing"],
        ekubo_skip_ahead=valid["ekubo_skip_ahead"],
        reth_out_wei=valid["reth_out_wei"],
        ekubo_sqrt_ratio_limit=valid["ekubo_sqrt_ratio_limit"],
        bribe_wei=valid["bribe_wei"],
        max_eth_owed_wei=valid["max_eth_owed_wei"],
        min_reth_out_wei=valid["min_reth_out_wei"],
        deadline=valid["deadline"],
        univ4_sqrt_price_limit_x96=valid["univ4_sqrt_price_limit_x96"],
        min_net_eth_after_bribe_wei=valid["min_net_eth_after_bribe_wei"],
    )
    dec_cfg1, dec_mp1, dec_w0_1, dec_w1_1, dec_w2_1, dec_w3_1 = abi_decode(
        ["bytes32", "address", "uint256", "uint256", "uint256", "uint256"], raw1[4:]
    )
    assert (
        bytes(dec_cfg1),
        normalize_address(str(dec_mp1)),
        int(dec_w0_1),
        int(dec_w1_1),
        int(dec_w2_1),
        int(dec_w3_1),
    ) == (pool_cfg_bytes, normalize_address(mp1), w0_v, w1_v, w2_v, w3_v)
    abi_cd1 = contract.functions.executeAtomicBurnWstethTwoHopPacked1(
        pool_cfg_bytes,
        Web3.to_checksum_address(normalize_address(mp1)),
        w0_v,
        w1_v,
        w2_v,
        w3_v,
    )._encode_transaction_data()
    abi_cd1_hex = ("0x" + abi_cd1.hex()) if isinstance(abi_cd1, bytes) else str(abi_cd1)
    assert cd1.lower() == abi_cd1_hex.lower()
    if compiled_contract is not None and any(
        entry.get("name") == "executeAtomicBurnWstethTwoHopPacked1"
        for entry in compiled_contract.abi
        if isinstance(entry, dict)
    ):
        comp_cd1 = compiled_contract.functions.executeAtomicBurnWstethTwoHopPacked1(
            pool_cfg_bytes,
            Web3.to_checksum_address(normalize_address(mp1)),
            w0_v,
            w1_v,
            w2_v,
            w3_v,
        )._encode_transaction_data()
        comp_cd1_hex = ("0x" + comp_cd1.hex()) if isinstance(comp_cd1, bytes) else str(comp_cd1)
        assert cd1.lower() == comp_cd1_hex.lower()

    with pytest.raises(ValueError, match="at most 1 minipool"):
        encode_atomic_wsteth_two_hop_packed_calldata(**valid, minipools=(mp1, mp2))
    with pytest.raises(ValueError, match="zero address"):
        encode_atomic_wsteth_two_hop_packed_calldata(**valid, minipools=("0x" + "00" * 20,))


@pytest.mark.skipif(
    not _has_local_anvil_and_3path_artifacts(),
    reason="requires local `anvil` binary and compiled Inventory + Atomic executors + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_osaka_anvil_packed_atomic_sentinel_zero_e2e() -> None:
    """Compiled Osaka Anvil E2E comparing struct vs 100B packed Ekubo and sentinel=1 vs 0."""
    artifacts_dir = _resolve_compiled_artifacts_dir()
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "osaka",
            "--chain-id",
            "1",
            "--base-fee",
            "100000000",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        reth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_compiled_call(
            w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD)
        )

        mock_ekubo = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_compiled_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            "0x0000000000000000000000000000000000000000",
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18)
        )
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        aave_donor_cs = Web3.to_checksum_address(NON_DEX_RETH_DONOR_CANDIDATES[0])
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(aave_donor_cs, 10 * 10**18))
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        base_snap = w3.provider.make_request(RPCEndpoint("evm_snapshot"), [])["result"]

        # Run 1: struct atomic Ekubo (356B) + packed inventory with sentinel=1
        rep_struct = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
            atomic_call_style="struct",
            inventory_sentinel_wei=1,
        )
        assert rep_struct["all_invariants_passed"] is True
        struct_twohop_gas = int(
            rep_struct["scenarios"]["regime_low_base_fee"]["execution"]["gas_used"]
        )
        struct_ekubo_gas = int(
            rep_struct["scenarios"]["regime_normal_base_fee"]["execution"]["gas_used"]
        )
        s1_inv_gas = int(rep_struct["summary"]["executed_inventory_gas_used"])

        # Revert to identical parent snapshot and run 164B packed two-hop + 100B packed Ekubo
        # + 68B packed inventory sentinel=0!
        w3.provider.make_request(RPCEndpoint("evm_revert"), [base_snap])
        rep_packed = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_PROBE_SIZE_WEI,  # Exact drain to 0 wei under sentinel=0!
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
            atomic_call_style="packed",
            inventory_sentinel_wei=0,
        )
        assert rep_packed["all_scenarios_passed"] is True
        assert rep_packed["all_invariants_passed"] is True
        assert rep_packed["fork_provenance"]["atomic_call_style"] == "packed"
        assert rep_packed["fork_provenance"]["inventory_min_dust_sentinel_wei"] == 0

        twohop_packed_exec = rep_packed["scenarios"]["regime_low_base_fee"]["execution"]
        assert twohop_packed_exec["path"] == "executeAtomicBurnWstethTwoHopPacked"
        assert twohop_packed_exec["calldata_bytes"] == 164
        assert twohop_packed_exec["status"] == 1
        assert twohop_packed_exec["zero_wei_residuals"] is True
        assert twohop_packed_exec["wsteth_conservation_verified"] is True
        assert twohop_packed_exec["intent_calldata_parity"] is True
        packed_twohop_gas = int(twohop_packed_exec["gas_used"])
        assert packed_twohop_gas < struct_twohop_gas

        ekubo_packed_exec = rep_packed["scenarios"]["regime_normal_base_fee"]["execution"]
        assert ekubo_packed_exec["path"] == "executeAtomicBurnEkuboPacked"
        assert ekubo_packed_exec["calldata_bytes"] == 100
        assert ekubo_packed_exec["status"] == 1
        assert ekubo_packed_exec["zero_wei_residuals"] is True
        packed_ekubo_gas = int(ekubo_packed_exec["gas_used"])
        assert packed_ekubo_gas < struct_ekubo_gas

        inv_s0_exec = rep_packed["scenarios"]["regime_high_base_fee_inventory"]["execution"]
        assert inv_s0_exec["path"] == "executeInventoryBurnPacked"
        assert inv_s0_exec["calldata_bytes"] == 68
        assert inv_s0_exec["min_dust_sentinel_wei"] == 0
        assert inv_s0_exec["remaining_reth_balance_wei"] == 0
        assert inv_s0_exec["dust_sentinel_preserved"] is True
        assert inv_s0_exec["zero_wei_residuals"] is True
        s0_inv_gas = int(rep_packed["summary"]["executed_inventory_gas_used"])
        assert s0_inv_gas < s1_inv_gas
        _assert_no_floats(rep_packed)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_drill_packed_encoders_delegate_to_canonical_pbs_bundle_primitives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drill packed word/calldata helpers delegate bit-for-bit to fastpath.pbs_bundle."""
    direct_pool_cfg = "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
    twohop_pool_cfg = "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
    default_sqrt = int("0x00000000400065a8177fae27", 16)
    minipool = "0x000000000000000000000000000000000000bEEF"
    dl = _TIMESTAMP_S + 600

    # 1. Bit-for-bit parity across all 3 executors (68B/100B inventory, 100B Ekubo, 164B 2-hop).
    inv_intent_0d = pbs_bundle.InventoryBurnPackedIntent(
        deadline=dl,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
    )
    inv_intent_1d = pbs_bundle.InventoryBurnPackedIntent(
        deadline=dl,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
        minipool=minipool,
    )
    assert pack_inventory_burn_words(
        deadline=dl,
        reth_burn_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
    ) == pbs_bundle.pack_inventory_burn_words(inv_intent_0d)
    assert (
        encode_inventory_burn_packed_calldata(
            deadline=dl,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=_ETH_REDEEMED_WEI,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
        )
        == "0x" + pbs_bundle.encode_inventory_burn_packed_calldata(inv_intent_0d).hex()
    )
    assert (
        encode_inventory_burn_packed_calldata(
            deadline=dl,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=_ETH_REDEEMED_WEI,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
            minipools=(minipool,),
        )
        == "0x" + pbs_bundle.encode_inventory_burn_packed_calldata(inv_intent_1d).hex()
    )

    ekubo_intent = pbs_bundle.AtomicEkuboBurnPackedIntent(
        pool_config=direct_pool_cfg,
        abs_swap_amount_wei=_PROBE_SIZE_WEI,
        sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        min_net_eth_after_bribe_wei=1,
        skip_ahead=3,
    )
    assert pack_atomic_ekubo_words(
        abs_swap_amount_wei=_PROBE_SIZE_WEI,
        sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        min_net_eth_after_bribe_wei=1,
        skip_ahead=3,
    ) == pbs_bundle.pack_atomic_ekubo_burn_words(ekubo_intent)
    assert (
        encode_atomic_ekubo_packed_calldata(
            pool_config=direct_pool_cfg,
            abs_swap_amount_wei=_PROBE_SIZE_WEI,
            sqrt_ratio_limit=default_sqrt,
            bribe_wei=_BRIBE_WEI,
            min_reth_out_wei=_PROBE_SIZE_WEI,
            deadline=dl,
            min_net_eth_after_bribe_wei=1,
            skip_ahead=3,
        )
        == "0x" + pbs_bundle.encode_atomic_ekubo_burn_packed_calldata(ekubo_intent).hex()
    )

    twohop_intent = pbs_bundle.AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=twohop_pool_cfg,
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        ekubo_skip_ahead=5,
        reth_out_wei=_PROBE_SIZE_WEI,
        ekubo_sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        univ4_sqrt_price_limit_x96=4295128740,
        min_net_eth_after_bribe_wei=1,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
    )
    assert pack_atomic_wsteth_two_hop_words(
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        ekubo_skip_ahead=5,
        reth_out_wei=_PROBE_SIZE_WEI,
        ekubo_sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        univ4_sqrt_price_limit_x96=4295128740,
        min_net_eth_after_bribe_wei=1,
    ) == pbs_bundle.pack_atomic_wsteth_two_hop_words(twohop_intent)
    assert (
        encode_atomic_wsteth_two_hop_packed_calldata(
            ekubo_pool_config=twohop_pool_cfg,
            intermediate_token=WSTETH_ADDRESS,
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            ekubo_skip_ahead=5,
            reth_out_wei=_PROBE_SIZE_WEI,
            ekubo_sqrt_ratio_limit=default_sqrt,
            bribe_wei=_BRIBE_WEI,
            max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
            min_reth_out_wei=_PROBE_SIZE_WEI,
            deadline=dl,
            univ4_sqrt_price_limit_x96=4295128740,
            min_net_eth_after_bribe_wei=1,
        )
        == "0x" + pbs_bundle.encode_atomic_wsteth_two_hop_packed_calldata(twohop_intent).hex()
    )

    # 2. Prove live delegation (calls pass through canonical pbs_bundle functions, no duplication).
    delegation_hits: list[str] = []

    def _spy(name: str, orig: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            delegation_hits.append(name)
            return orig(*args, **kwargs)

        return _wrapped

    monkeypatch.setattr(
        drill_mod,
        "_pbs_pack_inventory_burn_words",
        _spy("inv_words", pbs_bundle.pack_inventory_burn_words),
    )
    monkeypatch.setattr(
        drill_mod,
        "_pbs_encode_inventory_burn_packed_calldata",
        _spy("inv_cd", pbs_bundle.encode_inventory_burn_packed_calldata),
    )
    monkeypatch.setattr(
        drill_mod,
        "_pbs_pack_atomic_ekubo_burn_words",
        _spy("ekubo_words", pbs_bundle.pack_atomic_ekubo_burn_words),
    )
    monkeypatch.setattr(
        drill_mod,
        "_pbs_encode_atomic_ekubo_burn_packed_calldata",
        _spy("ekubo_cd", pbs_bundle.encode_atomic_ekubo_burn_packed_calldata),
    )
    monkeypatch.setattr(
        drill_mod,
        "_pbs_pack_atomic_wsteth_two_hop_words",
        _spy("twohop_words", pbs_bundle.pack_atomic_wsteth_two_hop_words),
    )
    monkeypatch.setattr(
        drill_mod,
        "_pbs_encode_atomic_twohop_packed_calldata",
        _spy("twohop_cd", pbs_bundle.encode_atomic_wsteth_two_hop_packed_calldata),
    )

    pack_inventory_burn_words(
        deadline=dl,
        reth_burn_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=1,
    )
    encode_inventory_burn_packed_calldata(
        deadline=dl,
        reth_burn_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=1,
    )
    pack_atomic_ekubo_words(
        abs_swap_amount_wei=_PROBE_SIZE_WEI,
        sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        min_net_eth_after_bribe_wei=1,
    )
    encode_atomic_ekubo_packed_calldata(
        pool_config=direct_pool_cfg,
        abs_swap_amount_wei=_PROBE_SIZE_WEI,
        sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        min_net_eth_after_bribe_wei=1,
    )
    pack_atomic_wsteth_two_hop_words(
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        reth_out_wei=_PROBE_SIZE_WEI,
        ekubo_sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        univ4_sqrt_price_limit_x96=4295128740,
        min_net_eth_after_bribe_wei=1,
    )
    encode_atomic_wsteth_two_hop_packed_calldata(
        ekubo_pool_config=twohop_pool_cfg,
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        reth_out_wei=_PROBE_SIZE_WEI,
        ekubo_sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        univ4_sqrt_price_limit_x96=4295128740,
        min_net_eth_after_bribe_wei=1,
    )
    assert delegation_hits == [
        "inv_words",
        "inv_cd",
        "ekubo_words",
        "ekubo_cd",
        "twohop_words",
        "twohop_cd",
    ]


def test_run_dynamic_pbs_drill_on_w3_packed_1d_and_2d_paths_mocked_and_abi_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mocked 1d atomic+inventory (132B/196B/100B) & 2d inventory (132B) drill path selection."""
    w43_dir = tmp_path / "w43_artifacts"
    _write_fake_artifacts(
        w43_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_set_sentinel=True,
    )
    mp0 = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    mp1 = "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2"

    # 1. All three 1d packed paths simultaneously (Ekubo 132B, 2-hop 196B, Inventory 100B).
    mock_1d = _MockThreePathWeb3(
        inv_access_list_supported=True,
        ekubo_gas_used=205_111,
        twohop_gas_used=281_222,
        inv_gas_used=161_333,
    )
    rep_1d = run_dynamic_pbs_drill_on_w3(
        mock_1d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w43_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0,),
        use_access_list=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
    )
    assert rep_1d["all_scenarios_passed"] is True
    assert rep_1d["all_invariants_passed"] is True
    assert rep_1d["fork_provenance"]["inventory_call_style"] == "packed"
    assert rep_1d["fork_provenance"]["atomic_call_style"] == "packed"

    ek_1d_exec = rep_1d["scenarios"]["regime_normal_base_fee"]["execution"]
    assert ek_1d_exec["path"] == "executeAtomicBurnEkuboPacked1"
    assert ek_1d_exec["calldata_bytes"] == 132
    assert mock_1d.last_atomic_ekubo_selector == _ATOMIC_EKUBO_PACKED1_SELECTOR
    assert mock_1d.last_atomic_ekubo_calldata_bytes == 132
    assert mock_1d.last_atomic_ekubo_packed_minipool == normalize_address(mp0)

    th_1d_exec = rep_1d["scenarios"]["regime_low_base_fee"]["execution"]
    assert th_1d_exec["path"] == "executeAtomicBurnWstethTwoHopPacked1"
    assert th_1d_exec["calldata_bytes"] == 196
    assert th_1d_exec["intent_calldata_parity"] is True
    assert mock_1d.last_atomic_twohop_selector == _ATOMIC_TWOHOP_PACKED1_SELECTOR
    assert mock_1d.last_atomic_twohop_calldata_bytes == 196
    assert mock_1d.last_atomic_twohop_packed_minipool == normalize_address(mp0)

    inv_1d_exec = rep_1d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_1d_exec["path"] == "executeInventoryBurnPacked1"
    assert inv_1d_exec["calldata_bytes"] == 100
    assert mock_1d.last_inv_selector == _INVENTORY_PACKED1_SELECTOR
    assert mock_1d.last_inv_calldata_bytes == 100
    assert mock_1d.last_inv_packed_minipools == (normalize_address(mp0),)
    _assert_no_floats(rep_1d)

    # 2. Inventory 2d packed (132B) with default struct atomic (supports 2 minipools cleanly).
    mock_2d = _MockThreePathWeb3(inv_access_list_supported=True, inv_gas_used=180_444)
    rep_2d = run_dynamic_pbs_drill_on_w3(
        mock_2d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w43_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0, mp1),
        use_access_list=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="struct",
    )
    assert rep_2d["all_scenarios_passed"] is True
    assert rep_2d["all_invariants_passed"] is True
    assert rep_2d["fork_provenance"]["inventory_call_style"] == "packed"
    assert "atomic_call_style" not in rep_2d["fork_provenance"]
    inv_2d_exec = rep_2d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_2d_exec["path"] == "executeInventoryBurnPacked2"
    assert inv_2d_exec["calldata_bytes"] == 132
    assert inv_2d_exec["zero_wei_residuals"] is True
    assert mock_2d.last_inv_selector == _INVENTORY_PACKED2_SELECTOR
    assert mock_2d.last_inv_calldata_bytes == 132
    assert mock_2d.last_inv_packed_minipools == (normalize_address(mp0), normalize_address(mp1))
    assert normalize_address(mp0) in mock_2d.inv_approved_minipools
    assert normalize_address(mp1) in mock_2d.inv_approved_minipools
    _assert_no_floats(rep_2d)

    # 3. Shadow-only (execute_inventory_onchain=False) 2d inventory reports 132B metadata.
    rep_shadow_2d = run_dynamic_pbs_drill_on_w3(
        _MockThreePathWeb3(),  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w43_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0, mp1),
        execute_inventory_onchain=False,
        inventory_call_style="packed",
    )
    assert rep_shadow_2d["all_invariants_passed"] is True
    shadow_2d_exec = rep_shadow_2d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert shadow_2d_exec["executed_on_fork"] is False
    assert shadow_2d_exec["path"] == "executeInventoryBurnPacked2"
    assert shadow_2d_exec["calldata_bytes"] == 132

    # 4. Fail-closed ABI divergence checks for Packed2 (inv) and Packed1 (Ekubo / 2-hop).
    orig_encode = drill_mod._encode_calldata

    for target_fn, err_pattern, call_kwargs in (
        (
            "executeInventoryBurnPacked2",
            "encode_inventory_burn_packed_calldata diverged from Solidity ABI",
            {
                "minipools": (mp0, mp1),
                "execute_inventory_onchain": True,
                "inventory_call_style": "packed",
            },
        ),
        (
            "executeAtomicBurnEkuboPacked1",
            "encode_atomic_ekubo_packed_calldata diverged from Solidity ABI",
            {
                "minipools": (mp0,),
                "atomic_call_style": "packed",
            },
        ),
        (
            "executeAtomicBurnWstethTwoHopPacked1",
            "encode_atomic_wsteth_two_hop_packed_calldata diverged from Solidity ABI",
            {
                "minipools": (mp0,),
                "atomic_call_style": "packed",
            },
        ),
    ):

        def _tamper(fn: Any, _target: str = target_fn) -> str:
            res = orig_encode(fn)
            if getattr(fn, "_fn_name", "") == _target:
                return "0x" + ("ee" * 132)
            return str(res)

        monkeypatch.setattr(drill_mod, "_encode_calldata", _tamper)
        with pytest.raises(RuntimeError, match=err_pattern):
            run_dynamic_pbs_drill_on_w3(
                _MockThreePathWeb3(),  # type: ignore[arg-type]
                anvil_backend="local",
                fork_url="https://eth.drpc.org",
                hardfork="osaka",
                artifacts_dir=w43_dir,
                probe_size_reth_wei=_PROBE_SIZE_WEI,
                bribe_wei=_BRIBE_WEI,
                inventory_reth_wei=_INVENTORY_RETH_WEI,
                **call_kwargs,
            )

    monkeypatch.setattr(drill_mod, "_encode_calldata", orig_encode)

    # 5. Delegation bit-for-bit parity for 2d inventory + 1d Ekubo + 1d 2-hop encoders.
    direct_pool_cfg = "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
    twohop_pool_cfg = "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
    default_sqrt = int("0x00000000400065a8177fae27", 16)
    dl = _TIMESTAMP_S + 600
    inv_2d_intent = pbs_bundle.InventoryBurnPackedIntent(
        deadline=dl,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_ETH_REDEEMED_WEI,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
        minipools=(mp0, mp1),
    )
    assert (
        encode_inventory_burn_packed_calldata(
            deadline=dl,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=_ETH_REDEEMED_WEI,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
            minipools=(mp0, mp1),
        )
        == "0x" + pbs_bundle.encode_inventory_burn_packed_calldata(inv_2d_intent).hex()
    )
    ek_1d_intent = pbs_bundle.AtomicEkuboBurnPackedIntent(
        pool_config=direct_pool_cfg,
        abs_swap_amount_wei=_PROBE_SIZE_WEI,
        sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        min_net_eth_after_bribe_wei=1,
        minipools=(mp0,),
    )
    assert (
        encode_atomic_ekubo_packed_calldata(
            pool_config=direct_pool_cfg,
            abs_swap_amount_wei=_PROBE_SIZE_WEI,
            sqrt_ratio_limit=default_sqrt,
            bribe_wei=_BRIBE_WEI,
            min_reth_out_wei=_PROBE_SIZE_WEI,
            deadline=dl,
            min_net_eth_after_bribe_wei=1,
            minipools=(mp0,),
        )
        == "0x" + pbs_bundle.encode_atomic_ekubo_burn_packed_calldata(ek_1d_intent).hex()
    )
    th_1d_intent = pbs_bundle.AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=twohop_pool_cfg,
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        reth_out_wei=_PROBE_SIZE_WEI,
        ekubo_sqrt_ratio_limit=default_sqrt,
        bribe_wei=_BRIBE_WEI,
        max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
        min_reth_out_wei=_PROBE_SIZE_WEI,
        deadline=dl,
        univ4_sqrt_price_limit_x96=4295128740,
        min_net_eth_after_bribe_wei=1,
        minipools=(mp1,),
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
    )
    assert (
        encode_atomic_wsteth_two_hop_packed_calldata(
            ekubo_pool_config=twohop_pool_cfg,
            intermediate_token=WSTETH_ADDRESS,
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            reth_out_wei=_PROBE_SIZE_WEI,
            ekubo_sqrt_ratio_limit=default_sqrt,
            bribe_wei=_BRIBE_WEI,
            max_eth_owed_wei=2 * _PROBE_SIZE_WEI,
            min_reth_out_wei=_PROBE_SIZE_WEI,
            deadline=dl,
            univ4_sqrt_price_limit_x96=4295128740,
            min_net_eth_after_bribe_wei=1,
            minipools=(mp1,),
        )
        == "0x" + pbs_bundle.encode_atomic_wsteth_two_hop_packed_calldata(th_1d_intent).hex()
    )


def test_cli_parser_and_main_fund_minipools_and_benchmark_gas_increment_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI defaults and main() wiring for minipool funding and gas-increment benchmark flags."""
    out_file = tmp_path / "drill.json"
    parser = build_arg_parser()

    default_args = parser.parse_args(["--out", str(out_file)])
    assert default_args.fund_minipools_wei == 0
    assert default_args.benchmark_minipool_gas_increment is False

    mp0 = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    mp1 = "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2"
    opt_args = parser.parse_args(
        [
            "--out",
            str(out_file),
            "--minipools",
            f"{mp0},{mp1}",
            "--fund-minipools-wei",
            "500000000000000000",
            "--benchmark-minipool-gas-increment",
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "packed",
            "--atomic-call-style",
            "packed",
        ]
    )
    assert opt_args.fund_minipools_wei == 500_000_000_000_000_000
    assert opt_args.benchmark_minipool_gas_increment is True

    captured: dict[str, Any] = {}

    def _fake_run(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "summary": {"selected_executor_modes": ["atomic_wsteth_two_hop"]},
            "report_sha256": "a" * 64,
        }

    monkeypatch.setattr(drill_mod, "run_reth_dynamic_pbs_drill", _fake_run)
    rc = main(
        [
            "--out",
            str(out_file),
            "--minipools",
            f"{mp0},{mp1}",
            "--fund-minipools-wei",
            "500000000000000000",
            "--benchmark-minipool-gas-increment",
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "packed",
            "--atomic-call-style",
            "packed",
        ]
    )
    assert rc == 0
    assert captured["fund_minipools_wei"] == 500_000_000_000_000_000
    assert captured["benchmark_minipool_gas_increment"] is True
    assert captured["minipools"] == (normalize_address(mp0), normalize_address(mp1))


def test_validate_dynamic_drill_params_fund_minipools_and_benchmark_fail_closed() -> None:
    """Fail-closed validation for fund_minipools_wei and benchmark_minipool_gas_increment."""
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 0,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _INVENTORY_RETH_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    mp2 = "0x000000000000000000000000000000000000dEAD"

    # Reject negative and > 100 ETH fund_minipools_wei.
    for bad_fund in (-1, -(10**18), 100_000_000_000_000_000_001, 10**25):
        with pytest.raises(ValueError, match="fund_minipools_wei"):
            validate_dynamic_drill_params(**{**base_kwargs, "fund_minipools_wei": bad_fund})

    # Reject float, bool, str, None for fund_minipools_wei.
    for bad_fund_type in (True, False, 1.0, 0.0, "1000", None):
        with pytest.raises(TypeError, match="fund_minipools_wei"):
            validate_dynamic_drill_params(
                **{**base_kwargs, "fund_minipools_wei": bad_fund_type}  # type: ignore[arg-type]
            )

    # Reject non-bool for benchmark_minipool_gas_increment.
    for bad_flag in (1, 0, "true", None, 1.0):
        with pytest.raises(TypeError, match="benchmark_minipool_gas_increment"):
            validate_dynamic_drill_params(
                **{
                    **base_kwargs,
                    "benchmark_minipool_gas_increment": bad_flag,  # type: ignore[arg-type]
                }
            )

    # Accept exact boundary values 0 and 100 ETH.
    ok_zero = validate_dynamic_drill_params(**{**base_kwargs, "fund_minipools_wei": 0})
    assert ok_zero["fund_minipools_wei"] == 0
    assert ok_zero["benchmark_minipool_gas_increment"] is False
    ok_max = validate_dynamic_drill_params(
        **{**base_kwargs, "fund_minipools_wei": 100_000_000_000_000_000_000}
    )
    assert ok_max["fund_minipools_wei"] == 100_000_000_000_000_000_000

    # Reject benchmark_minipool_gas_increment with 0 minipools, >2 minipools, duplicates, zero addr.
    with pytest.raises(ValueError, match="requires 1 or 2 unique non-zero minipools"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "atomic_call_style": "packed",
                "minipools": (),
            }
        )
    with pytest.raises(ValueError, match="requires 1 or 2 unique non-zero minipools"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "execute_inventory_onchain": True,
                "inventory_call_style": "packed",
                "minipools": (mp0, mp1, mp2),
            }
        )
    with pytest.raises(ValueError, match="must not contain duplicates"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "atomic_call_style": "packed",
                "minipools": (mp0, mp0.lower()),
            }
        )
    with pytest.raises(ValueError, match="zero address"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "atomic_call_style": "packed",
                "minipools": ("0x" + "00" * 20,),
            }
        )

    # Reject benchmark_minipool_gas_increment if no packed execution path is enabled.
    with pytest.raises(ValueError, match="benchmark_minipool_gas_increment requires either"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "minipools": (mp0,),
            }
        )
    with pytest.raises(ValueError, match="benchmark_minipool_gas_increment requires either"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "benchmark_minipool_gas_increment": True,
                "execute_inventory_onchain": True,
                "inventory_call_style": "exact",
                "atomic_call_style": "struct",
                "minipools": (mp0,),
            }
        )

    # Accept 1 or 2 unique minipools with packed inventory + packed atomic simultaneously.
    ok_bench_2d = validate_dynamic_drill_params(
        **{
            **base_kwargs,
            "execute_inventory_onchain": True,
            "inventory_call_style": "packed",
            "atomic_call_style": "packed",
            "minipools": (mp0, mp1),
            "fund_minipools_wei": 500_000_000_000_000_000,
            "benchmark_minipool_gas_increment": True,
        }
    )
    assert ok_bench_2d["benchmark_minipool_gas_increment"] is True
    assert ok_bench_2d["fund_minipools_wei"] == 500_000_000_000_000_000
    assert ok_bench_2d["minipools"] == (normalize_address(mp0), normalize_address(mp1))

    # Backward compatibility: without benchmark flag, atomic packed still rejects 2 minipools.
    with pytest.raises(ValueError, match="at most 1 minipool"):
        validate_dynamic_drill_params(
            **{
                **base_kwargs,
                "atomic_call_style": "packed",
                "minipools": (mp0, mp1),
                "benchmark_minipool_gas_increment": False,
            }
        )


def test_verify_and_fund_minipools_rejects_eoa_and_decode_revert_reason() -> None:
    """EOA minipools fail closed; contract minipools record sha256/deltas; revert decoding."""
    mp0 = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    eoa = "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2"
    mock_w3 = _MockThreePathWeb3(eoa_addresses=(eoa,))
    mock_w3.eth_balances[normalize_address(mp0)] = 250_000_000_000_000_000

    # EOA (empty bytecode) fails closed before any funding mutation.
    with pytest.raises(RuntimeError, match="empty runtime bytecode \\(EOA\\)"):
        verify_and_fund_minipools_on_w3(
            mock_w3,  # type: ignore[arg-type]
            checksum_minipools=(Web3.to_checksum_address(eoa),),
            fund_minipools_wei=500_000_000_000_000_000,
        )

    # Contract minipool succeeds and adds fund_minipools_wei to existing balance.
    recs = verify_and_fund_minipools_on_w3(
        mock_w3,  # type: ignore[arg-type]
        checksum_minipools=(Web3.to_checksum_address(mp0),),
        fund_minipools_wei=500_000_000_000_000_000,
    )
    assert len(recs) == 1
    assert recs[0]["address"] == normalize_address(mp0)
    assert recs[0]["code_bytes"] == 5
    assert recs[0]["code_sha256"] == sha256_hex(b"\x60\x80\x60\x40\x52")
    assert recs[0]["pre_funding_balance_wei"] == 250_000_000_000_000_000
    assert recs[0]["funded_delta_wei"] == 500_000_000_000_000_000
    assert recs[0]["post_funding_balance_wei"] == 750_000_000_000_000_000
    assert mock_w3.eth_balances[normalize_address(mp0)] == 750_000_000_000_000_000

    # Revert decoding covers Error(string), Panic(uint256), known custom errors, and unknown errors.
    rp_msg = "Cannot distribute balance of a minipool with less than 8 ETH unless called by node"
    err_hex = "0x08c379a0" + abi_encode(["string"], [rp_msg]).hex()
    assert decode_revert_reason(err_hex) == f"Error({rp_msg!r})"

    panic_hex = "0x4e487b71" + abi_encode(["uint256"], [0x11]).hex()
    assert decode_revert_reason(panic_hex) == "Panic(0x11)"

    unapproved_sel = keccak(b"UnapprovedMinipool(address)")[:4]
    unapproved_hex = "0x" + (unapproved_sel + abi_encode(["address"], [mp0])).hex()
    assert decode_revert_reason(unapproved_hex).startswith("UnapprovedMinipool(")

    unknown_sel = keccak(b"CustomAtomicMinipoolFailure(uint256)")[:4]
    unknown_hex = "0x" + (unknown_sel + abi_encode(["uint256"], [777])).hex()
    decoded_unknown = decode_revert_reason(unknown_hex)
    assert f"CustomError(selector=0x{unknown_sel.hex()}" in decoded_unknown

    assert (
        decode_revert_reason("", {"error": {"message": "execution reverted: custom"}})
        == "RpcError('execution reverted: custom')"
    )
    assert decode_revert_reason("") == "EmptyRevert()"


def test_run_dynamic_pbs_drill_on_w3_minipool_gas_benchmark_mocked_1d_2d_and_guards(
    tmp_path: Path,
) -> None:
    """Mocked 0d/1d/2d benchmark, allowlist coverage, EOA/revert guards, and schema isolation."""
    w44_dir = tmp_path / "w44_artifacts"
    _write_fake_artifacts(
        w44_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_set_sentinel=True,
    )
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    fund_wei = 500_000_000_000_000_000

    # 1. Default off: no minipool_gas_benchmark or minipools_provenance keys added.
    rep_off = run_dynamic_pbs_drill_on_w3(
        _MockThreePathWeb3(),  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w44_dir,
        fund_reth_collateral_wei=0,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
    )
    assert rep_off["all_invariants_passed"] is True
    assert rep_off["real_state_only"] is True
    assert "minipool_gas_benchmark" not in rep_off
    assert "minipools_provenance" not in rep_off["fork_provenance"]
    assert "synthetic_minipool_funding_wei" not in rep_off["fork_provenance"]

    # 2. 1-minipool benchmark: Inventory 0d/1d (two_d=None) + Atomic Ekubo/TwoHop 0d/1d.
    mock_1d = _MockThreePathWeb3(
        inv_gas_used=102_000,
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=18_500,
        minipool_distribute_on_burn=True,
    )
    rep_1d = run_dynamic_pbs_drill_on_w3(
        mock_1d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w44_dir,
        fund_reth_collateral_wei=0,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0,),
        fund_minipools_wei=fund_wei,
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
    )
    assert rep_1d["all_invariants_passed"] is True
    assert rep_1d["real_state_only"] is False
    assert normalize_address(mp0) in mock_1d.atomic_approved_minipools
    assert normalize_address(mp0) in mock_1d.inv_approved_minipools
    bench_1d = rep_1d["minipool_gas_benchmark"]
    assert bench_1d["enabled"] is True
    assert bench_1d["passed"] is True
    assert bench_1d["shadow_only"] is True
    assert bench_1d["execution_eligible"] is False
    assert bench_1d["release_permitted"] is False
    assert bench_1d["promotion_evaluated"] is False
    assert bench_1d["counts_toward_direct_5bps_gate"] is False
    assert bench_1d["inventory"]["zero_d_gas"] == 102_000
    assert bench_1d["inventory"]["one_d_gas"] == 120_500
    assert bench_1d["inventory"]["two_d_gas"] is None
    assert bench_1d["inventory"]["empirical_1d_increment_gas"] == 18_500
    assert bench_1d["inventory"]["empirical_2d_increment_gas"] is None
    assert bench_1d["inventory"]["per_minipool_avg_2d_gas"] is None
    assert bench_1d["inventory"]["two_d"] is None
    assert bench_1d["inventory"]["zero_d"]["reth_collateral_delta_wei"] == 0
    assert bench_1d["inventory"]["one_d"]["reth_collateral_delta_wei"] == fund_wei

    # 3. 2-minipool benchmark: Inventory 0d/1d/2d + Atomic Ekubo 0d/1d + Atomic TwoHop 0d/1d.
    mock_2d = _MockThreePathWeb3(
        inv_gas_used=102_000,
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=18_500,
        minipool_distribute_on_burn=True,
    )
    rep_2d = run_dynamic_pbs_drill_on_w3(
        mock_2d,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w44_dir,
        fund_reth_collateral_wei=0,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0, mp1),
        fund_minipools_wei=fund_wei,
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
    )
    assert rep_2d["all_invariants_passed"] is True
    assert rep_2d["real_state_only"] is False
    for mp in (mp0, mp1):
        assert normalize_address(mp) in mock_2d.atomic_approved_minipools
        assert normalize_address(mp) in mock_2d.inv_approved_minipools
    bench_2d = rep_2d["minipool_gas_benchmark"]
    assert bench_2d["passed"] is True
    assert bench_2d["minipool_count"] == 2
    assert bench_2d["inventory"]["zero_d"]["calldata_bytes"] == 68
    assert bench_2d["inventory"]["one_d"]["calldata_bytes"] == 100
    assert bench_2d["inventory"]["two_d"]["calldata_bytes"] == 132
    assert bench_2d["inventory"]["zero_d"]["path"] == "executeInventoryBurnPacked"
    assert bench_2d["inventory"]["one_d"]["path"] == "executeInventoryBurnPacked1"
    assert bench_2d["inventory"]["two_d"]["path"] == "executeInventoryBurnPacked2"
    assert bench_2d["inventory"]["empirical_1d_increment_gas"] == 18_500
    assert bench_2d["inventory"]["empirical_2d_increment_gas"] == 37_000
    assert bench_2d["inventory"]["per_minipool_avg_2d_gas"] == 18_500
    assert bench_2d["inventory"]["two_d"]["reth_collateral_delta_wei"] == 2 * fund_wei

    assert bench_2d["atomic_ekubo"]["benchmarked"] is True
    assert bench_2d["atomic_ekubo"]["zero_d"]["calldata_bytes"] == 100
    assert bench_2d["atomic_ekubo"]["one_d"]["calldata_bytes"] == 132
    assert bench_2d["atomic_ekubo"]["empirical_1d_increment_gas"] == 18_500
    assert bench_2d["atomic_ekubo"]["one_d"]["reth_collateral_delta_wei"] == fund_wei

    assert bench_2d["atomic_wsteth_two_hop"]["benchmarked"] is True
    assert bench_2d["atomic_wsteth_two_hop"]["zero_d"]["calldata_bytes"] == 164
    assert bench_2d["atomic_wsteth_two_hop"]["one_d"]["calldata_bytes"] == 196
    assert bench_2d["atomic_wsteth_two_hop"]["empirical_1d_increment_gas"] == 18_500
    assert bench_2d["atomic_wsteth_two_hop"]["one_d"]["reth_collateral_delta_wei"] == fund_wei
    assert bench_2d["atomic_wsteth_two_hop"]["one_d"]["wsteth_conservation_verified"] is True

    _assert_no_floats(rep_2d)
    serialized = canonical_json(rep_2d).decode("utf-8").lower()
    for raw_hex in mock_2d.sent_raw_txs:
        assert raw_hex.lower() not in serialized
    body = {k: v for k, v in rep_2d.items() if k != "report_sha256"}
    assert rep_2d["report_sha256"] == sha256_hex(canonical_json(body))

    # 4. EOA minipool rejected fail-closed inside run_dynamic_pbs_drill_on_w3.
    with pytest.raises(RuntimeError, match="empty runtime bytecode \\(EOA\\)"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(eoa_addresses=(mp0,)),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w44_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            minipools=(mp0,),
            fund_minipools_wei=fund_wei,
            benchmark_minipool_gas_increment=True,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
        )

    # 5. Reverting minipool fails closed with exact decoded Error(string) reason.
    rp_revert_bytes = bytes.fromhex("08c379a0") + abi_encode(
        ["string"], ["Cannot distribute balance yet"]
    )
    with pytest.raises(RuntimeError, match="Cannot distribute balance yet"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(
                minipool_gas_increment=18_500,
                minipool_distribute_on_burn=True,
                reverting_minipools={mp1: rp_revert_bytes},
            ),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w44_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            minipools=(mp0, mp1),
            fund_minipools_wei=fund_wei,
            benchmark_minipool_gas_increment=True,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
            atomic_call_style="packed",
        )

    # 6. Unprofitable single atomic route is recorded skipped cleanly while remaining paths pass.
    mock_unprof = _MockThreePathWeb3(
        direct_eth_in_wei=_ETH_REDEEMED_WEI + 10**15,
        inv_gas_used=102_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=18_500,
        minipool_distribute_on_burn=True,
    )
    rep_unprof = run_dynamic_pbs_drill_on_w3(
        mock_unprof,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w44_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0,),
        fund_minipools_wei=fund_wei,
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
    )
    bench_unprof = rep_unprof["minipool_gas_benchmark"]
    assert bench_unprof["passed"] is True
    assert bench_unprof["atomic_ekubo"]["benchmarked"] is False
    assert bench_unprof["atomic_ekubo"]["skipped_reason"] == "live_quote_not_profitable"
    assert bench_unprof["atomic_wsteth_two_hop"]["benchmarked"] is True
    assert bench_unprof["atomic_wsteth_two_hop"]["passed"] is True
    assert bench_unprof["inventory"]["benchmarked"] is True
    assert bench_unprof["inventory"]["passed"] is True


@pytest.mark.skipif(
    not _has_local_anvil_and_3path_artifacts(),
    reason="requires local `anvil` binary and compiled Inventory + Atomic executors + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_osaka_anvil_0d_1d_2d_minipool_gas_benchmark_e2e() -> (
    None
):
    """Compiled Osaka Anvil E2E benchmarking 0d vs 1d vs 2d packed entrypoints on 2 minipools."""
    artifacts_dir = _resolve_compiled_artifacts_dir()
    minipool_artifact = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json"
    )
    reverting_mp_artifact = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/RevertingAtomicMinipoolMock.json"
    )
    assert minipool_artifact.is_file()
    assert reverting_mp_artifact.is_file()

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "osaka",
            "--chain-id",
            "1",
            "--base-fee",
            "100000000",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        reth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_compiled_call(
            w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD)
        )

        mock_ekubo = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_compiled_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            "0x0000000000000000000000000000000000000000",
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18)
        )
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_compiled_call(
            w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18)
        )
        _send_compiled_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        aave_donor_cs = Web3.to_checksum_address(NON_DEX_RETH_DONOR_CANDIDATES[0])
        _send_compiled_call(w3, deployer, mock_reth.functions.mint(aave_donor_cs, 10 * 10**18))
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        # Deploy 2 compiled MockAtomicRocketMinipool contracts with 0 ETH initial balance
        # and rewardBalance = 0.5 ETH so --fund-minipools-wei supplies the ETH distributed to rETH.
        fund_mp_wei = 500_000_000_000_000_000
        mp0 = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            reth_cs,
        )
        mp1 = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            reth_cs,
        )
        _send_compiled_call(w3, deployer, mp0.functions.setRewardBalance(fund_mp_wei))
        _send_compiled_call(w3, deployer, mp1.functions.setRewardBalance(fund_mp_wei))
        assert int(w3.eth.get_balance(mp0.address)) == 0
        assert int(w3.eth.get_balance(mp1.address)) == 0

        reverting_mp = _deploy_compiled_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/RevertingAtomicMinipoolMock.json",
        )
        base_snap = w3.provider.make_request(RPCEndpoint("evm_snapshot"), [])["result"]

        # 1. Full compiled Osaka Anvil 0d vs 1d vs 2d benchmark across all 3 packed executors.
        report = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            minipools=(mp0.address, mp1.address),
            fund_minipools_wei=fund_mp_wei,
            benchmark_minipool_gas_increment=True,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
            atomic_call_style="packed",
            inventory_sentinel_wei=1,
        )
        assert report["all_scenarios_passed"] is True
        assert report["all_invariants_passed"] is True
        assert report["real_state_only"] is False
        assert report["fork_provenance"]["synthetic_minipool_funding_wei"] == fund_mp_wei
        mp_prov = report["fork_provenance"]["minipools_provenance"]
        assert len(mp_prov) == 2
        for rec, expected_mp in zip(mp_prov, (mp0.address, mp1.address), strict=True):
            assert rec["address"] == normalize_address(expected_mp)
            assert len(rec["code_sha256"]) == 64
            assert rec["code_bytes"] > 0
            assert rec["pre_funding_balance_wei"] == 0
            assert rec["funded_delta_wei"] == fund_mp_wei
            assert rec["post_funding_balance_wei"] == fund_mp_wei

        bench = report["minipool_gas_benchmark"]
        assert bench["enabled"] is True
        assert bench["passed"] is True
        assert bench["shadow_only"] is True
        assert bench["execution_eligible"] is False
        assert bench["release_permitted"] is False
        assert bench["promotion_evaluated"] is False
        assert bench["counts_toward_direct_5bps_gate"] is False
        assert bench["minipool_count"] == 2
        assert bench["fund_minipools_wei"] == fund_mp_wei

        inv_b = bench["inventory"]
        assert inv_b["benchmarked"] is True
        assert inv_b["passed"] is True
        assert inv_b["zero_d"]["path"] == "executeInventoryBurnPacked"
        assert inv_b["zero_d"]["calldata_bytes"] == 68
        assert inv_b["zero_d"]["status"] == 1
        assert inv_b["zero_d"]["zero_wei_residuals"] is True
        assert inv_b["zero_d"]["dust_sentinel_preserved"] is True
        assert inv_b["zero_d"]["reth_collateral_delta_wei"] == 0
        assert inv_b["one_d"]["path"] == "executeInventoryBurnPacked1"
        assert inv_b["one_d"]["calldata_bytes"] == 100
        assert inv_b["one_d"]["status"] == 1
        assert inv_b["one_d"]["zero_wei_residuals"] is True
        assert inv_b["one_d"]["dust_sentinel_preserved"] is True
        assert inv_b["one_d"]["reth_collateral_delta_wei"] == fund_mp_wei
        assert inv_b["two_d"]["path"] == "executeInventoryBurnPacked2"
        assert inv_b["two_d"]["calldata_bytes"] == 132
        assert inv_b["two_d"]["status"] == 1
        assert inv_b["two_d"]["zero_wei_residuals"] is True
        assert inv_b["two_d"]["dust_sentinel_preserved"] is True
        assert inv_b["two_d"]["reth_collateral_delta_wei"] == 2 * fund_mp_wei
        assert inv_b["empirical_1d_increment_gas"] == inv_b["one_d_gas"] - inv_b["zero_d_gas"]
        assert inv_b["empirical_1d_increment_gas"] > 0
        assert inv_b["empirical_2d_increment_gas"] == inv_b["two_d_gas"] - inv_b["zero_d_gas"]
        assert inv_b["empirical_2d_increment_gas"] > inv_b["empirical_1d_increment_gas"]
        assert inv_b["per_minipool_avg_2d_gas"] == inv_b["empirical_2d_increment_gas"] // 2
        assert inv_b["per_minipool_avg_2d_gas"] > 0

        ek_b = bench["atomic_ekubo"]
        assert ek_b["benchmarked"] is True
        assert ek_b["passed"] is True
        assert ek_b["zero_d"]["path"] == "executeAtomicBurnEkuboPacked"
        assert ek_b["zero_d"]["calldata_bytes"] == 100
        assert ek_b["zero_d"]["status"] == 1
        assert ek_b["zero_d"]["zero_wei_residuals"] is True
        assert ek_b["zero_d"]["reth_collateral_delta_wei"] == 0
        assert ek_b["one_d"]["path"] == "executeAtomicBurnEkuboPacked1"
        assert ek_b["one_d"]["calldata_bytes"] == 132
        assert ek_b["one_d"]["status"] == 1
        assert ek_b["one_d"]["zero_wei_residuals"] is True
        assert ek_b["one_d"]["reth_collateral_delta_wei"] == fund_mp_wei
        assert ek_b["empirical_1d_increment_gas"] == ek_b["one_d_gas"] - ek_b["zero_d_gas"]
        assert ek_b["empirical_1d_increment_gas"] > 0

        th_b = bench["atomic_wsteth_two_hop"]
        assert th_b["benchmarked"] is True
        assert th_b["passed"] is True
        assert th_b["zero_d"]["path"] == "executeAtomicBurnWstethTwoHopPacked"
        assert th_b["zero_d"]["calldata_bytes"] == 164
        assert th_b["zero_d"]["status"] == 1
        assert th_b["zero_d"]["zero_wei_residuals"] is True
        assert th_b["zero_d"]["wsteth_conservation_verified"] is True
        assert th_b["zero_d"]["reth_collateral_delta_wei"] == 0
        assert th_b["one_d"]["path"] == "executeAtomicBurnWstethTwoHopPacked1"
        assert th_b["one_d"]["calldata_bytes"] == 196
        assert th_b["one_d"]["status"] == 1
        assert th_b["one_d"]["zero_wei_residuals"] is True
        assert th_b["one_d"]["wsteth_conservation_verified"] is True
        assert th_b["one_d"]["reth_collateral_delta_wei"] == fund_mp_wei
        assert th_b["empirical_1d_increment_gas"] == th_b["one_d_gas"] - th_b["zero_d_gas"]
        assert th_b["empirical_1d_increment_gas"] > 0

        # Verify pure integer report (zero floats) and exact report_sha256 seal integrity.
        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))

        # 2. Revert to base snapshot and verify EOA minipool fails closed on real Osaka Anvil.
        w3.provider.make_request(RPCEndpoint("evm_revert"), [base_snap])
        base_snap = w3.provider.make_request(RPCEndpoint("evm_snapshot"), [])["result"]
        eoa_acct = Account.create()
        with pytest.raises(RuntimeError, match="empty runtime bytecode \\(EOA\\)"):
            run_dynamic_pbs_drill_on_w3(
                w3,
                anvil_backend="local",
                fork_url=rpc_url,
                hardfork="osaka",
                artifacts_dir=artifacts_dir,
                reth_address=reth_cs,
                ekubo_core_address=mock_ekubo.address,
                univ4_pool_manager_address=v4_manager.address,
                wsteth_address=wsteth_cs,
                fund_reth_collateral_wei=200_000_000_000_000_000,
                probe_size_reth_wei=_PROBE_SIZE_WEI,
                bribe_wei=_BRIBE_WEI,
                inventory_reth_wei=_INVENTORY_RETH_WEI,
                minipools=(eoa_acct.address,),
                fund_minipools_wei=fund_mp_wei,
                benchmark_minipool_gas_increment=True,
                execute_inventory_onchain=True,
                inventory_call_style="packed",
            )

        # 3. Revert to base snapshot and verify compiled RevertingAtomicMinipoolMock fails closed
        #    with decoded CustomAtomicMinipoolFailure(777) selector.
        w3.provider.make_request(RPCEndpoint("evm_revert"), [base_snap])
        expected_custom_sel = "0x" + keccak(b"CustomAtomicMinipoolFailure(uint256)")[:4].hex()
        with pytest.raises(RuntimeError, match=expected_custom_sel):
            run_dynamic_pbs_drill_on_w3(
                w3,
                anvil_backend="local",
                fork_url=rpc_url,
                hardfork="osaka",
                artifacts_dir=artifacts_dir,
                reth_address=reth_cs,
                ekubo_core_address=mock_ekubo.address,
                univ4_pool_manager_address=v4_manager.address,
                wsteth_address=wsteth_cs,
                fund_reth_collateral_wei=200_000_000_000_000_000,
                probe_size_reth_wei=_PROBE_SIZE_WEI,
                bribe_wei=_BRIBE_WEI,
                inventory_reth_wei=_INVENTORY_RETH_WEI,
                minipools=(reverting_mp.address,),
                fund_minipools_wei=fund_mp_wei,
                benchmark_minipool_gas_increment=True,
                execute_inventory_onchain=True,
                inventory_call_style="packed",
                atomic_call_style="packed",
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 9. Wave 46 raw_fallback (33B/53B/73B) + canonical EXTCODEHASH unit & mock-Web3 E2E tests
# ---------------------------------------------------------------------------


def test_cli_wave46_raw_fallback_and_canonical_codehash_flags_and_main_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI parses Wave 46 raw_fallback & canonical minipool codehash flags."""
    parser = build_arg_parser()
    out_file = tmp_path / "drill_w46.json"

    # Defaults stay 100% unchanged for backward compatibility.
    args_default = parser.parse_args(["--out", str(out_file)])
    assert args_default.inventory_call_style == "exact"
    assert args_default.inventory_allow_canonical_minipool_codehash is False

    args_w46 = parser.parse_args(
        [
            "--inventory-call-style",
            "raw_fallback",
            "--inventory-allow-canonical-minipool-codehash",
            "--out",
            str(out_file),
        ]
    )
    assert args_w46.inventory_call_style == "raw_fallback"
    assert args_w46.inventory_allow_canonical_minipool_codehash is True

    captured: dict[str, Any] = {}

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "summary": {
                "selected_executor_modes": ["atomic_wsteth_two_hop", "atomic_ekubo", "inventory"]
            },
            "report_sha256": "0" * 64,
        }

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill.run_reth_dynamic_pbs_drill", _fake_runner
    )
    rc = main(
        [
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "raw_fallback",
            "--inventory-allow-canonical-minipool-codehash",
            "--benchmark-minipool-gas-increment",
            "--minipools",
            "0x000000000000000000000000000000000000bEEF",
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    assert captured["execute_inventory_onchain"] is True
    assert captured["inventory_call_style"] == "raw_fallback"
    assert captured["inventory_allow_canonical_minipool_codehash"] is True
    assert captured["benchmark_minipool_gas_increment"] is True


def test_validate_dynamic_drill_params_raw_fallback_and_canonical_codehash_fail_closed() -> None:
    """validate_dynamic_drill_params enforces uint80/2-mp/strict-bool bounds for Wave 46 flags."""
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 200_000_000_000_000_000,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _INVENTORY_RETH_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }
    mp1 = "0x0000000000000000000000000000000000000001"
    mp2 = "0x0000000000000000000000000000000000000002"
    mp3 = "0x0000000000000000000000000000000000000003"

    # Valid raw_fallback for 0d / 1d / 2d and benchmark mode.
    for valid_mps in ((), (mp1,), (mp1, mp2)):
        res = validate_dynamic_drill_params(
            **base_kwargs,
            minipools=valid_mps,
            inventory_call_style="raw_fallback",
            inventory_allow_canonical_minipool_codehash=True,
        )
        assert res["inventory_call_style"] == "raw_fallback"
        assert res["inventory_allow_canonical_minipool_codehash"] is True

    res_bench = validate_dynamic_drill_params(
        **base_kwargs,
        minipools=(mp1, mp2),
        execute_inventory_onchain=True,
        inventory_call_style="raw_fallback",
        inventory_allow_canonical_minipool_codehash=True,
        benchmark_minipool_gas_increment=True,
    )
    assert res_bench["benchmark_minipool_gas_increment"] is True
    assert res_bench["inventory_call_style"] == "raw_fallback"
    assert res_bench["inventory_allow_canonical_minipool_codehash"] is True

    # Non-bool inventory_allow_canonical_minipool_codehash rejected fail-closed.
    for bad_flag in (1, 0, "true", None):
        with pytest.raises(TypeError, match="inventory_allow_canonical_minipool_codehash"):
            validate_dynamic_drill_params(
                **base_kwargs,
                inventory_allow_canonical_minipool_codehash=bad_flag,  # type: ignore[arg-type]
            )

    # raw_fallback rejects >2 minipools, duplicate minipools, and probe_size >= 2**80.
    for onchain in (False, True):
        with pytest.raises(ValueError, match="supports at most 2 minipools"):
            validate_dynamic_drill_params(
                **base_kwargs,
                minipools=(mp1, mp2, mp3),
                execute_inventory_onchain=onchain,
                inventory_call_style="raw_fallback",
            )
        with pytest.raises(ValueError, match="duplicates"):
            validate_dynamic_drill_params(
                **base_kwargs,
                minipools=(
                    "0x000000000000000000000000000000000000bEEF",
                    "0x000000000000000000000000000000000000beef",
                ),
                execute_inventory_onchain=onchain,
                inventory_call_style="raw_fallback",
            )

    with pytest.raises(ValueError, match=r"probe_size_reth_wei < 2\*\*80"):
        validate_dynamic_drill_params(
            **{**base_kwargs, "probe_size_reth_wei": 1 << 80},
            inventory_call_style="raw_fallback",
        )

    # Benchmark with raw_fallback still requires execute_inventory_onchain=True if atomic is struct.
    with pytest.raises(ValueError, match="benchmark_minipool_gas_increment requires either"):
        validate_dynamic_drill_params(
            **base_kwargs,
            minipools=(mp1,),
            execute_inventory_onchain=False,
            inventory_call_style="raw_fallback",
            atomic_call_style="struct",
            benchmark_minipool_gas_increment=True,
        )


def test_run_dynamic_pbs_drill_on_w3_raw_fallback_0d_1d_2d_and_canonical_codehash_e2e(
    tmp_path: Path,
) -> None:
    """Mock-Web3 E2E for raw_fallback 0d/1d/2d, canonical EXTCODEHASH zero-SLOAD path, & guards."""
    w46_dir = tmp_path / "w46_artifacts"
    _write_fake_artifacts(
        w46_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_set_sentinel=True,
        include_fallback_abi=True,
        include_canonical_codehash_abi=True,
    )
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    non_canonical_mp = "0x000000000000000000000000000000000000dEaD"
    fund_wei = 500_000_000_000_000_000

    # 1. Shadow-only raw_fallback (0d = 33B) without deploying inventory contract.
    rep_shadow = run_dynamic_pbs_drill_on_w3(
        _MockThreePathWeb3(),  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w46_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        execute_inventory_onchain=False,
        inventory_call_style="raw_fallback",
    )
    assert rep_shadow["all_invariants_passed"] is True
    assert rep_shadow["fork_provenance"]["inventory_call_style"] == "raw_fallback"
    assert "inventory_allow_canonical_minipool_codehash" not in rep_shadow["fork_provenance"]
    shadow_exec = rep_shadow["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert shadow_exec["executed_on_fork"] is False
    assert shadow_exec["path"] == "fallback_raw_0d"
    assert shadow_exec["calldata_bytes"] == INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES

    # 2. Full on-chain raw_fallback 0d / 1d / 2d benchmark + canonical EXTCODEHASH zero-SLOAD mode!
    mock_w46 = _MockThreePathWeb3(
        inv_gas_used=141_500,
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=42_000,
        minipool_distribute_on_burn=True,
        canonical_codehash_minipools=(mp0, mp1),
    )
    rep_w46 = run_dynamic_pbs_drill_on_w3(
        mock_w46,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w46_dir,
        fund_reth_collateral_wei=0,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0, mp1),
        fund_minipools_wei=fund_wei,
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="raw_fallback",
        inventory_allow_canonical_minipool_codehash=True,
        use_access_list=True,
    )
    assert rep_w46["all_scenarios_passed"] is True
    assert rep_w46["all_invariants_passed"] is True
    assert rep_w46["shadow_only"] is True
    assert rep_w46["execution_eligible"] is False
    assert rep_w46["release_permitted"] is False
    assert rep_w46["promotion_evaluated"] is False
    assert rep_w46["counts_toward_direct_5bps_gate"] is False

    # Prove canonical EXTCODEHASH setup: enabled, allowlist stays enforced, 0 approvedMinipools!
    assert mock_w46.inv_allow_canonical_codehash is True
    assert mock_w46.inv_allowlist_enforced is True
    assert mock_w46.inv_approved_minipools == set()
    assert "setAllowCanonicalMinipoolCodehash:True" in mock_w46.inv_setup_calls
    assert not any(c.startswith("setApprovedMinipool:") for c in mock_w46.inv_setup_calls)
    assert mock_w46.last_inv_selector is None
    assert mock_w46.last_inv_raw_fallback_mode == 2
    assert mock_w46.last_inv_calldata_bytes == INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES

    # Provenance & main inventory scenario metadata.
    assert rep_w46["fork_provenance"]["inventory_call_style"] == "raw_fallback"
    assert rep_w46["fork_provenance"]["inventory_allow_canonical_minipool_codehash"] is True
    inv_main = rep_w46["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert inv_main["path"] == "fallback_raw_2d"
    assert inv_main["calldata_bytes"] == 73
    assert inv_main["status"] == 1
    assert inv_main["zero_wei_residuals"] is True
    assert inv_main["dust_sentinel_preserved"] is True
    assert inv_main["access_list_entries"] == 1

    # Benchmark 0d / 1d / 2d keeps exact BatchGasProfile / backtest schema!
    bench = rep_w46["minipool_gas_benchmark"]
    assert bench["enabled"] is True
    assert bench["passed"] is True
    assert bench["inventory_allow_canonical_minipool_codehash"] is True
    inv_b = bench["inventory"]
    assert inv_b["zero_d_gas"] == 141_500
    assert inv_b["one_d_gas"] == 183_500
    assert inv_b["two_d_gas"] == 225_500
    assert inv_b["empirical_1d_increment_gas"] == 42_000
    assert inv_b["empirical_2d_increment_gas"] == 84_000
    assert inv_b["per_minipool_avg_2d_gas"] == 42_000
    assert inv_b["marginal_2nd_minipool_gas"] == 42_000
    assert inv_b["zero_d"]["path"] == "fallback_raw_0d"
    assert inv_b["zero_d"]["calldata_bytes"] == 33
    assert inv_b["zero_d"]["reth_collateral_delta_wei"] == 0
    assert inv_b["one_d"]["path"] == "fallback_raw_1d"
    assert inv_b["one_d"]["calldata_bytes"] == 53
    assert inv_b["one_d"]["reth_collateral_delta_wei"] == fund_wei
    assert inv_b["two_d"]["path"] == "fallback_raw_2d"
    assert inv_b["two_d"]["calldata_bytes"] == 73
    assert inv_b["two_d"]["reth_collateral_delta_wei"] == 2 * fund_wei

    # Zero floats, zero raw tx leak, valid report_sha256, and seamless BatchGasProfile ingestion!
    _assert_no_floats(rep_w46)
    serialized = canonical_json(rep_w46).decode("utf-8").lower()
    for raw_hex in mock_w46.sent_raw_txs:
        assert raw_hex.lower() not in serialized
        assert raw_hex.removeprefix("0x").lower() not in serialized
    body = {k: v for k, v in rep_w46.items() if k != "report_sha256"}
    assert rep_w46["report_sha256"] == sha256_hex(canonical_json(body))

    profile = BatchGasProfile.from_pbs_drill_report(rep_w46)
    profile2, marginal_gas = gas_profile_from_pbs_drill_report(rep_w46)
    assert profile == profile2
    assert profile.inventory_0d_gas == 141_500
    assert marginal_gas == 42_000

    # 3. Raw fallback 0d and 1d on-chain without access list (use_access_list=False) + default
    #    allowlist path (canonical codehash disabled).
    mock_1d_no_al = _MockThreePathWeb3(inv_gas_used=140_100, minipool_gas_increment=44_000)
    rep_1d = run_dynamic_pbs_drill_on_w3(
        mock_1d_no_al,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w46_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(mp0,),
        execute_inventory_onchain=True,
        inventory_call_style="raw_fallback",
        inventory_allow_canonical_minipool_codehash=False,
        use_access_list=False,
    )
    assert rep_1d["all_invariants_passed"] is True
    assert "inventory_allow_canonical_minipool_codehash" not in rep_1d["fork_provenance"]
    assert normalize_address(mp0) in mock_1d_no_al.inv_approved_minipools
    assert mock_1d_no_al.inv_allow_canonical_codehash is False
    exec_1d = rep_1d["scenarios"]["regime_high_base_fee_inventory"]["execution"]
    assert exec_1d["path"] == "fallback_raw_1d"
    assert exec_1d["calldata_bytes"] == 53
    assert exec_1d["access_list_entries"] == 0

    # 4. Non-canonical minipool fails closed with decoded UnapprovedMinipool when canonical mode
    #    is enabled (proving zero accidental setApprovedMinipool fallback!).
    mock_non_canon = _MockThreePathWeb3(
        inv_gas_used=141_500,
        minipool_gas_increment=42_000,
        canonical_codehash_minipools=(mp0,),
    )
    with pytest.raises(RuntimeError, match="UnapprovedMinipool"):
        run_dynamic_pbs_drill_on_w3(
            mock_non_canon,  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w46_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            minipools=(non_canonical_mp,),
            benchmark_minipool_gas_increment=True,
            execute_inventory_onchain=True,
            inventory_call_style="raw_fallback",
            inventory_allow_canonical_minipool_codehash=True,
        )

    # 5. Outdated artifacts missing fallback() or setAllowCanonicalMinipoolCodehash fail closed!
    legacy_dir = tmp_path / "legacy_artifacts"
    _write_fake_artifacts(
        legacy_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_fallback_abi=False,
        include_canonical_codehash_abi=False,
    )
    with pytest.raises(RuntimeError, match=r"missing fallback\(\)"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=legacy_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            execute_inventory_onchain=True,
            inventory_call_style="raw_fallback",
        )
    with pytest.raises(RuntimeError, match="missing setAllowCanonicalMinipoolCodehash"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=legacy_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            execute_inventory_onchain=True,
            inventory_call_style="packed",
            inventory_allow_canonical_minipool_codehash=True,
        )

    # 6. Verify deploy_and_configure_inventory_executor rejects non-bool canonical flag.
    owner = Account.create()
    op = Account.create()
    with pytest.raises(TypeError, match="inventory_allow_canonical_minipool_codehash"):
        deploy_and_configure_inventory_executor(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            owner=owner,
            operator_cs=op.address,
            guardian_cs=Account.create().address,
            treasury_cs=Account.create().address,
            revenue_sink_cs=Account.create().address,
            reth_cs=ROCKET_TOKEN_RETH_ADDRESS,
            artifacts_dir=w46_dir,
            checksum_minipools=(),
            target_bribe_cap_wei=DEFAULT_MAX_BRIBE_WEI,
            inventory_allow_canonical_minipool_codehash="yes",  # type: ignore[arg-type]
        )

    # 7. Cross-check encoder output matches raw_fallback 0d/1d/2d wire lengths directly.
    assert (
        len(
            bytes.fromhex(
                encode_inventory_burn_raw_fallback_calldata(
                    deadline=_TIMESTAMP_S + 600,
                    reth_burn_wei=_PROBE_SIZE_WEI,
                    min_eth_out_wei=_ETH_REDEEMED_WEI,
                    bribe_wei=_BRIBE_WEI,
                    min_net_eth_after_bribe_wei=_ETH_REDEEMED_WEI - _BRIBE_WEI,
                )[2:]
            )
        )
        == 33
    )


# ---------------------------------------------------------------------------
# 10. Wave 47 4-way canonical Rocket Pool EXTCODEHASH & atomic canonical mode tests
# ---------------------------------------------------------------------------

_SATURN1_MEGAPOOL_IMPL_ADDRESS = "0x1b389d76a04d01026c5f5b0a125d4ccf26f9cd51"
_SATURN1_MEGAPOOL_PROXY_BYTECODE = (
    bytes.fromhex("36 3d 3d 37 3d 3d 3d 36 3d 73")
    + bytes.fromhex(_SATURN1_MEGAPOOL_IMPL_ADDRESS[2:])
    + bytes.fromhex("5a f4 3d 82 80 3e 90 3d 91 60 2b 57 fd 5b f3")
)


def test_cli_wave47_atomic_canonical_codehash_flag_and_main_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI parses --atomic-allow-canonical-minipool-codehash (default False) & wires main()."""
    parser = build_arg_parser()
    out_file = tmp_path / "drill_w47.json"

    args_default = parser.parse_args(["--out", str(out_file)])
    assert args_default.atomic_allow_canonical_minipool_codehash is False
    assert args_default.inventory_allow_canonical_minipool_codehash is False

    args_atomic_only = parser.parse_args(
        [
            "--atomic-call-style",
            "packed",
            "--atomic-allow-canonical-minipool-codehash",
            "--out",
            str(out_file),
        ]
    )
    assert args_atomic_only.atomic_call_style == "packed"
    assert args_atomic_only.atomic_allow_canonical_minipool_codehash is True
    assert args_atomic_only.inventory_allow_canonical_minipool_codehash is False

    captured: dict[str, Any] = {}

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "schema": DRILL_SCHEMA,
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "summary": {
                "selected_executor_modes": ["atomic_wsteth_two_hop", "atomic_ekubo", "inventory"]
            },
            "report_sha256": "0" * 64,
        }

    monkeypatch.setattr(
        "scripts.run_reth_dynamic_pbs_drill.run_reth_dynamic_pbs_drill", _fake_runner
    )
    rc = main(
        [
            "--execute-inventory-onchain",
            "--inventory-call-style",
            "raw_fallback",
            "--inventory-allow-canonical-minipool-codehash",
            "--atomic-call-style",
            "packed",
            "--atomic-allow-canonical-minipool-codehash",
            "--benchmark-minipool-gas-increment",
            "--minipools",
            "0x000000000000000000000000000000000000bEEF",
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    assert captured["atomic_call_style"] == "packed"
    assert captured["atomic_allow_canonical_minipool_codehash"] is True
    assert captured["inventory_allow_canonical_minipool_codehash"] is True
    assert captured["benchmark_minipool_gas_increment"] is True


def test_validate_dynamic_drill_params_atomic_canonical_codehash_fail_closed() -> None:
    """validate_dynamic_drill_params enforces strict bool for atomic canonical codehash flag."""
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "fund_reth_collateral_wei": 200_000_000_000_000_000,
        "probe_size_reth_wei": _PROBE_SIZE_WEI,
        "bribe_wei": _BRIBE_WEI,
        "inventory_reth_wei": _INVENTORY_RETH_WEI,
        "inventory_refill_cost_bps": 5,
        "low_base_fee_wei": 10_000_000,
        "normal_base_fee_wei": 100_000_000,
        "high_base_fee_wei": 2_000_000_000,
        "auto_bracket_crossover": True,
    }
    res_default = validate_dynamic_drill_params(**base_kwargs)
    assert res_default["atomic_allow_canonical_minipool_codehash"] is False

    res_enabled = validate_dynamic_drill_params(
        **base_kwargs,
        atomic_call_style="packed",
        atomic_allow_canonical_minipool_codehash=True,
    )
    assert res_enabled["atomic_allow_canonical_minipool_codehash"] is True
    assert res_enabled["inventory_allow_canonical_minipool_codehash"] is False

    for bad_flag in (1, 0, "true", None, 1.0):
        with pytest.raises(TypeError, match="atomic_allow_canonical_minipool_codehash"):
            validate_dynamic_drill_params(
                **base_kwargs,
                atomic_allow_canonical_minipool_codehash=bad_flag,  # type: ignore[arg-type]
            )


def test_deploy_atomic_executor_on_w3_canonical_codehash_and_fail_closed_abi(
    tmp_path: Path,
) -> None:
    """deploy_atomic_executor_on_w3 enforces ABI, readbacks, and skips setApprovedMinipool."""
    owner = Account.create()
    op = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue = Account.create()
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"

    common_kwargs: dict[str, Any] = {
        "owner": owner,
        "operator_cs": op.address,
        "guardian_cs": guardian.address,
        "treasury_cs": treasury.address,
        "revenue_sink_cs": revenue.address,
        "reth_cs": Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
        "ekubo_cs": Web3.to_checksum_address(EKUBO_CORE_ADDRESS),
        "univ4_cs": Web3.to_checksum_address(UNIV4_POOL_MANAGER_ADDRESS),
        "wsteth_cs": Web3.to_checksum_address(WSTETH_ADDRESS),
        "checksum_minipools": (Web3.to_checksum_address(mp0), Web3.to_checksum_address(mp1)),
        "target_bribe_cap_wei": DEFAULT_MAX_BRIBE_WEI,
    }

    w47_dir = tmp_path / "w47_artifacts"
    _write_fake_artifacts(
        w47_dir,
        include_inventory=False,
        include_atomic_packed_abi=True,
        include_atomic_canonical_codehash_abi=True,
    )

    # 1. Strict bool rejection.
    with pytest.raises(TypeError, match="atomic_allow_canonical_minipool_codehash"):
        deploy_atomic_executor_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            artifacts_dir=w47_dir,
            atomic_allow_canonical_minipool_codehash="yes",  # type: ignore[arg-type]
            **common_kwargs,
        )

    # 2. Legacy artifact missing setAllowCanonicalMinipoolCodehash fails closed.
    legacy_dir = tmp_path / "legacy_atomic_artifacts"
    _write_fake_artifacts(
        legacy_dir,
        include_inventory=False,
        include_atomic_packed_abi=True,
        include_atomic_allowlist_abi=True,
        include_atomic_canonical_codehash_abi=False,
    )
    with pytest.raises(RuntimeError, match="missing setAllowCanonicalMinipoolCodehash"):
        deploy_atomic_executor_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            artifacts_dir=legacy_dir,
            atomic_allow_canonical_minipool_codehash=True,
            **common_kwargs,
        )

    # 3. Canonical mode enabled with allowlist initially False -> calls BOTH
    #    setAllowCanonicalMinipoolCodehash(True) and setEnforceMinipoolAllowlist(True),
    #    and skips setApprovedMinipool completely!
    mock_enforced_false = _MockThreePathWeb3(atomic_allowlist_enforced=False)
    deploy_atomic_executor_on_w3(
        mock_enforced_false,  # type: ignore[arg-type]
        artifacts_dir=w47_dir,
        atomic_allow_canonical_minipool_codehash=True,
        **common_kwargs,
    )
    assert mock_enforced_false.atomic_allow_canonical_codehash is True
    assert mock_enforced_false.atomic_allowlist_enforced is True
    assert mock_enforced_false.atomic_approved_minipools == set()
    assert "setAllowCanonicalMinipoolCodehash:True" in mock_enforced_false.atomic_setup_calls
    assert "setEnforceMinipoolAllowlist:True" in mock_enforced_false.atomic_setup_calls
    assert not any(
        c.startswith("setApprovedMinipool:") for c in mock_enforced_false.atomic_setup_calls
    )

    # 4. Canonical mode enabled with allowlist already True (real constructor default) -> calls
    #    setAllowCanonicalMinipoolCodehash(True), avoids redundant setEnforceMinipoolAllowlist(True)
    #    NoStateChange revert, and skips setApprovedMinipool!
    mock_enforced_true = _MockThreePathWeb3(atomic_allowlist_enforced=True)
    deploy_atomic_executor_on_w3(
        mock_enforced_true,  # type: ignore[arg-type]
        artifacts_dir=w47_dir,
        atomic_allow_canonical_minipool_codehash=True,
        **common_kwargs,
    )
    assert mock_enforced_true.atomic_allow_canonical_codehash is True
    assert mock_enforced_true.atomic_allowlist_enforced is True
    assert mock_enforced_true.atomic_approved_minipools == set()
    assert "setAllowCanonicalMinipoolCodehash:True" in mock_enforced_true.atomic_setup_calls
    assert "setEnforceMinipoolAllowlist:True" not in mock_enforced_true.atomic_setup_calls
    assert not any(
        c.startswith("setApprovedMinipool:") for c in mock_enforced_true.atomic_setup_calls
    )

    # 5. Readback returning False after setAllowCanonicalMinipoolCodehash(True) fails closed.
    mock_bad_readback = _MockThreePathWeb3(atomic_canonical_readback_false=True)
    with pytest.raises(RuntimeError, match="allowCanonicalMinipoolCodehash readback was False"):
        deploy_atomic_executor_on_w3(
            mock_bad_readback,  # type: ignore[arg-type]
            artifacts_dir=w47_dir,
            atomic_allow_canonical_minipool_codehash=True,
            **common_kwargs,
        )

    # 6. Default False keeps explicit setApprovedMinipool writes and does not enable canonical bit.
    mock_default = _MockThreePathWeb3(atomic_allowlist_enforced=True)
    deploy_atomic_executor_on_w3(
        mock_default,  # type: ignore[arg-type]
        artifacts_dir=w47_dir,
        atomic_allow_canonical_minipool_codehash=False,
        **common_kwargs,
    )
    assert mock_default.atomic_allow_canonical_codehash is False
    assert mock_default.atomic_approved_minipools == {
        normalize_address(mp0),
        normalize_address(mp1),
    }
    assert not any(
        c.startswith("setAllowCanonicalMinipoolCodehash:") for c in mock_default.atomic_setup_calls
    )


def test_verify_and_fund_minipools_accepts_megapool_and_node_distributor_provenance() -> None:
    """verify_and_fund_minipools_on_w3 accepts Saturn-1 Megapools & records canonical metadata."""
    megapool_addr = "0x000000000000000000000000000000000000bEEF"
    custom_addr = "0x000000000000000000000000000000000000cAFE"
    custom_code = b"\x60\x80\x60\x40\x52\x00"
    fund_wei = 250_000_000_000_000_000

    mock_w3 = _MockThreePathWeb3(
        code_by_address={
            megapool_addr: _SATURN1_MEGAPOOL_PROXY_BYTECODE,
            custom_addr: custom_code,
        }
    )
    recs = verify_and_fund_minipools_on_w3(
        mock_w3,  # type: ignore[arg-type]
        checksum_minipools=(
            Web3.to_checksum_address(megapool_addr),
            Web3.to_checksum_address(custom_addr),
        ),
        fund_minipools_wei=fund_wei,
    )
    assert len(recs) == 2

    mp_rec = recs[0]
    assert mp_rec["address"] == normalize_address(megapool_addr)
    assert mp_rec["code_bytes"] == 45
    assert mp_rec["code_sha256"] == sha256_hex(_SATURN1_MEGAPOOL_PROXY_BYTECODE)
    assert mp_rec["code_keccak256"] == ROCKET_MEGAPOOL_CODEHASH
    assert mp_rec["code_keccak256"] in CANONICAL_ROCKET_INFLOW_CODEHASHES
    assert mp_rec["code_keccak256"] in CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES
    assert mp_rec["is_canonical_rocket_inflow"] is True
    assert mp_rec["uses_distribute_noarg"] is True
    assert mp_rec["canonical_inflow_kind"] == "megapool"
    assert mp_rec["funded_delta_wei"] == fund_wei

    custom_rec = recs[1]
    assert custom_rec["address"] == normalize_address(custom_addr)
    assert custom_rec["code_bytes"] == len(custom_code)
    assert custom_rec["code_sha256"] == sha256_hex(custom_code)
    assert custom_rec["code_keccak256"] == "0x" + keccak(custom_code).hex()
    assert custom_rec["is_canonical_rocket_inflow"] is False
    assert custom_rec["uses_distribute_noarg"] is False
    assert custom_rec["canonical_inflow_kind"] is None

    # Verify helper classifies all 4 canonical Rocket Pool codehashes cleanly.
    assert _classify_canonical_rocket_inflow_codehash(ROCKET_MINIPOOL_V3_CODEHASH) == "minipool_v3"
    assert (
        _classify_canonical_rocket_inflow_codehash(ROCKET_MINIPOOL_LEGACY_CODEHASH)
        == "minipool_legacy"
    )
    assert _classify_canonical_rocket_inflow_codehash(ROCKET_MEGAPOOL_CODEHASH) == "megapool"
    assert (
        _classify_canonical_rocket_inflow_codehash(ROCKET_NODE_DISTRIBUTOR_CODEHASH)
        == "node_distributor"
    )
    assert _classify_canonical_rocket_inflow_codehash("0x" + "11" * 32) is None


def test_run_dynamic_pbs_drill_on_w3_atomic_canonical_codehash_e2e_and_backtest_compat(
    tmp_path: Path,
) -> None:
    """Mock-Web3 E2E for Wave 47 --atomic-allow-canonical-minipool-codehash & schema compat."""
    w47_dir = tmp_path / "w47_full_artifacts"
    _write_fake_artifacts(
        w47_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_set_sentinel=True,
        include_fallback_abi=True,
        include_canonical_codehash_abi=True,
        include_atomic_canonical_codehash_abi=True,
    )
    megapool_mp0 = "0x000000000000000000000000000000000000bEEF"
    minipool_mp1 = "0x000000000000000000000000000000000000cAFE"
    non_canonical_mp = "0x000000000000000000000000000000000000dEaD"
    fund_wei = 500_000_000_000_000_000

    # 1. Both atomic + inventory canonical EXTCODEHASH enabled on 0d/1d/2d benchmark.
    mock_both = _MockThreePathWeb3(
        inv_gas_used=141_500,
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=40_000,
        minipool_distribute_on_burn=True,
        canonical_codehash_minipools=(megapool_mp0, minipool_mp1),
        code_by_address={megapool_mp0: _SATURN1_MEGAPOOL_PROXY_BYTECODE},
    )
    rep_both = run_dynamic_pbs_drill_on_w3(
        mock_both,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w47_dir,
        fund_reth_collateral_wei=0,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(megapool_mp0, minipool_mp1),
        fund_minipools_wei=fund_wei,
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="raw_fallback",
        atomic_call_style="packed",
        inventory_allow_canonical_minipool_codehash=True,
        atomic_allow_canonical_minipool_codehash=True,
        use_access_list=True,
    )
    assert rep_both["all_scenarios_passed"] is True
    assert rep_both["all_invariants_passed"] is True
    assert rep_both["shadow_only"] is True
    assert rep_both["execution_eligible"] is False
    assert rep_both["release_permitted"] is False
    assert rep_both["promotion_evaluated"] is False
    assert rep_both["counts_toward_direct_5bps_gate"] is False

    # Prove zero-SLOAD canonical EXTCODEHASH setup on BOTH atomic and inventory executors!
    assert mock_both.atomic_allow_canonical_codehash is True
    assert mock_both.atomic_allowlist_enforced is True
    assert mock_both.atomic_approved_minipools == set()
    assert "setAllowCanonicalMinipoolCodehash:True" in mock_both.atomic_setup_calls
    assert not any(c.startswith("setApprovedMinipool:") for c in mock_both.atomic_setup_calls)
    assert mock_both.inv_allow_canonical_codehash is True
    assert mock_both.inv_allowlist_enforced is True
    assert mock_both.inv_approved_minipools == set()
    assert "setAllowCanonicalMinipoolCodehash:True" in mock_both.inv_setup_calls
    assert not any(c.startswith("setApprovedMinipool:") for c in mock_both.inv_setup_calls)

    # Provenance & benchmark metadata.
    assert rep_both["fork_provenance"]["atomic_allow_canonical_minipool_codehash"] is True
    assert rep_both["fork_provenance"]["inventory_allow_canonical_minipool_codehash"] is True
    mp_prov = rep_both["fork_provenance"]["minipools_provenance"]
    assert mp_prov[0]["code_keccak256"] == ROCKET_MEGAPOOL_CODEHASH
    assert mp_prov[0]["canonical_inflow_kind"] == "megapool"
    assert mp_prov[0]["uses_distribute_noarg"] is True

    bench = rep_both["minipool_gas_benchmark"]
    assert bench["enabled"] is True
    assert bench["passed"] is True
    assert bench["atomic_allow_canonical_minipool_codehash"] is True
    assert bench["inventory_allow_canonical_minipool_codehash"] is True

    ek_b = bench["atomic_ekubo"]
    assert ek_b["benchmarked"] is True
    assert ek_b["passed"] is True
    assert ek_b["zero_d_gas"] == 195_000
    assert ek_b["one_d_gas"] == 235_000
    assert ek_b["empirical_1d_increment_gas"] == 40_000
    assert ek_b["one_d"]["path"] == "executeAtomicBurnEkuboPacked1"
    assert ek_b["one_d"]["calldata_bytes"] == 132
    assert ek_b["one_d"]["reth_collateral_delta_wei"] == fund_wei

    th_b = bench["atomic_wsteth_two_hop"]
    assert th_b["benchmarked"] is True
    assert th_b["passed"] is True
    assert th_b["zero_d_gas"] == 268_000
    assert th_b["one_d_gas"] == 308_000
    assert th_b["empirical_1d_increment_gas"] == 40_000
    assert th_b["one_d"]["path"] == "executeAtomicBurnWstethTwoHopPacked1"
    assert th_b["one_d"]["calldata_bytes"] == 196
    assert th_b["one_d"]["reth_collateral_delta_wei"] == fund_wei

    # Zero floats, zero raw tx leak, valid report_sha256 seal, AND seamless ingestion by BOTH
    # BatchGasProfile.from_pbs_drill_report AND backtest_reth_inflow_events!
    _assert_no_floats(rep_both)
    serialized = canonical_json(rep_both).decode("utf-8").lower()
    for raw_hex in mock_both.sent_raw_txs:
        assert raw_hex.lower() not in serialized
        assert raw_hex.removeprefix("0x").lower() not in serialized
    body = {k: v for k, v in rep_both.items() if k != "report_sha256"}
    assert rep_both["report_sha256"] == sha256_hex(canonical_json(body))

    profile = BatchGasProfile.from_pbs_drill_report(rep_both)
    profile2, marginal_gas = gas_profile_from_pbs_drill_report(rep_both)
    assert profile == profile2
    assert profile.inventory_0d_gas == 141_500
    assert profile.ekubo_0d_gas == 195_000
    assert profile.wsteth_0d_gas == 268_000
    assert marginal_gas == 40_000

    bench_0d, emp_1d, mp_add_inc = _extract_verified_minipool_gas_benchmark(bench)
    assert bench_0d["inventory"] == 141_500
    assert bench_0d["atomic_ekubo"] == 195_000
    assert bench_0d["atomic_wsteth_two_hop"] == 268_000
    assert emp_1d == 40_000
    assert mp_add_inc == 40_000

    # 2. Atomic-only canonical mode omits inventory flag and uses explicit inventory allowlist.
    mock_atomic_only = _MockThreePathWeb3(
        inv_gas_used=141_500,
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=40_000,
        minipool_distribute_on_burn=True,
        canonical_codehash_minipools=(megapool_mp0,),
    )
    rep_atomic_only = run_dynamic_pbs_drill_on_w3(
        mock_atomic_only,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w47_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(megapool_mp0,),
        benchmark_minipool_gas_increment=True,
        execute_inventory_onchain=True,
        inventory_call_style="packed",
        atomic_call_style="packed",
        inventory_allow_canonical_minipool_codehash=False,
        atomic_allow_canonical_minipool_codehash=True,
    )
    assert rep_atomic_only["all_invariants_passed"] is True
    assert rep_atomic_only["fork_provenance"]["atomic_allow_canonical_minipool_codehash"] is True
    assert "inventory_allow_canonical_minipool_codehash" not in rep_atomic_only["fork_provenance"]
    assert (
        rep_atomic_only["minipool_gas_benchmark"]["atomic_allow_canonical_minipool_codehash"]
        is True
    )
    assert (
        "inventory_allow_canonical_minipool_codehash"
        not in rep_atomic_only["minipool_gas_benchmark"]
    )
    assert mock_atomic_only.atomic_approved_minipools == set()
    assert normalize_address(megapool_mp0) in mock_atomic_only.inv_approved_minipools

    # 3. Default False omits atomic_allow_canonical_minipool_codehash and populates allowlist.
    mock_default = _MockThreePathWeb3(
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=40_000,
        minipool_distribute_on_burn=True,
    )
    rep_default = run_dynamic_pbs_drill_on_w3(
        mock_default,  # type: ignore[arg-type]
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        hardfork="osaka",
        artifacts_dir=w47_dir,
        probe_size_reth_wei=_PROBE_SIZE_WEI,
        bribe_wei=_BRIBE_WEI,
        inventory_reth_wei=_INVENTORY_RETH_WEI,
        minipools=(megapool_mp0,),
        benchmark_minipool_gas_increment=True,
        atomic_call_style="packed",
        atomic_allow_canonical_minipool_codehash=False,
    )
    assert rep_default["all_invariants_passed"] is True
    assert "atomic_allow_canonical_minipool_codehash" not in rep_default["fork_provenance"]
    assert "atomic_allow_canonical_minipool_codehash" not in rep_default["minipool_gas_benchmark"]
    assert normalize_address(megapool_mp0) in mock_default.atomic_approved_minipools

    # 4. Non-canonical minipool fails closed with decoded UnapprovedMinipool on atomic 1d!
    mock_non_canon = _MockThreePathWeb3(
        ekubo_gas_used=195_000,
        twohop_gas_used=268_000,
        minipool_gas_increment=40_000,
        canonical_codehash_minipools=(megapool_mp0,),
    )
    with pytest.raises(RuntimeError, match="UnapprovedMinipool"):
        run_dynamic_pbs_drill_on_w3(
            mock_non_canon,  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=w47_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            minipools=(non_canonical_mp,),
            benchmark_minipool_gas_increment=True,
            atomic_call_style="packed",
            atomic_allow_canonical_minipool_codehash=True,
        )

    # 5. Legacy atomic artifact missing setAllowCanonicalMinipoolCodehash fails closed early!
    legacy_dir = tmp_path / "legacy_atomic_drill_artifacts"
    _write_fake_artifacts(
        legacy_dir,
        include_inventory=True,
        include_packed_abi=True,
        include_atomic_packed_abi=True,
        include_atomic_canonical_codehash_abi=False,
    )
    with pytest.raises(RuntimeError, match="missing setAllowCanonicalMinipoolCodehash"):
        run_dynamic_pbs_drill_on_w3(
            _MockThreePathWeb3(),  # type: ignore[arg-type]
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            hardfork="osaka",
            artifacts_dir=legacy_dir,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_INVENTORY_RETH_WEI,
            atomic_call_style="packed",
            atomic_allow_canonical_minipool_codehash=True,
        )
