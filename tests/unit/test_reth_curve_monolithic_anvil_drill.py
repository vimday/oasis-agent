"""Unit, tamper-matrix, mocked-Osaka-Anvil E2E, HTTP loopback E2E & CLI tests."""

import ast
import copy
import json
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent import commands
from oasis_agent.fastpath import reth_curve_adapter_spec as spec_mod
from oasis_agent.fastpath import reth_curve_monolithic_anvil_drill as mod
from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath import reth_fluid_wsteth_probe as fluid_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_disjoint as disjoint_mod
from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.reth_dual_deep_whale import seal_wsteth_pools_snapshot
from oasis_agent.fastpath.reth_saturn_unlock_calendar import strict_json_loads
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    compute_probe_report_sha256,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import run_reth_curve_monolithic_anvil_drill as cli

WAD = 10**18
GWEI = 10**9

FORK_BLOCK = 26_762_135
FORK_BLOCK_HASH = "0x55ab209ed049e3ff95b982f0f302563b5a69615160ca145bb734abb00fe1384f"
FORK_PARENT_HASH = "0x" + "22" * 32
FORK_TIMESTAMP = 1_798_900_000
FORK_DEADLINE = FORK_TIMESTAMP + mod.DEFAULT_DEADLINE_OFFSET_S
FORK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_178_984_000_000_000_000  # 1.178984 ETH / rETH
STETH_PER_TOKEN_WAD = 1_253_553_000_000_000_000  # ~1.253553 ETH / wstETH
CURVE_WSTETH_RESERVE_WEI = 24_820_000_000_000_000_000
CURVE_RETH_RESERVE_WEI = 46_050_000_000_000_000_000
RETH_COLLATERAL_BEFORE_WEI = 6_858_880_683
RETH_TOPUP_WEI = 1_000 * WAD
DEPLOYED_EXECUTOR = "0x2000000000000000000000000000000000000099"
DEFAULT_DEPLOY_GAS = 4_812_345

# Deterministic realistic monolithic Curve outputs (all positive natural spread on 1..40 ETH,
# negative spread on 56 ETH because Curve reserve is 46.05 rETH -> 39.67 rETH * 1.178984 < 56 ETH).
CURVE_RETH_OUT_BY_SIZE_ETH: dict[int, int] = {
    1: 868_061_000_000_000_000,
    5: 4_333_877_000_000_000_000,
    10: 8_661_488_000_000_000_000,
    24: 20_741_808_000_000_000_000,
    28: 24_133_489_000_000_000_000,
    40: 34_180_000_000_000_000_000,
    56: 39_672_088_000_000_000_000,
}

# Realistic compiled Foundry artifact fixture (runtime 23,120 B <= 24,576 B; margin 1,456 B).
SAMPLE_RUNTIME_BYTES = b"\x60\x80\x60\x40" + (b"\x5b" * 23_116)
SAMPLE_CREATION_BYTES = b"\x60\x80\x60\x40" + (b"\x00" * 24_096)


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _reseal(report: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _u256_hex(val: int) -> str:
    return "0x" + val.to_bytes(32, "big").hex()


def _addr_hex(addr: str) -> str:
    return "0x" + (b"\x00" * 12 + bytes.fromhex(addr[2:])).hex()


def _eth_value_for_reth(reth_wei: int, rate_wad: int = RETH_RATE_WAD) -> int:
    return (reth_wei * rate_wad) // WAD


def _make_foundry_artifact_doc(
    *,
    runtime_bytes: bytes = SAMPLE_RUNTIME_BYTES,
    creation_bytes: bytes = SAMPLE_CREATION_BYTES,
) -> dict[str, Any]:
    return {
        "abi": [],
        "bytecode": {"object": "0x" + creation_bytes.hex()},
        "deployedBytecode": {"object": "0x" + runtime_bytes.hex()},
        "methodIdentifiers": {
            "setOperator(address,bool)": mod.SEL_SET_OPERATOR.hex(),
            "setMaxBribeWei(uint256)": mod.SEL_SET_MAX_BRIBE_WEI.hex(),
            "setApprovedCurvePool(address,address,uint8,uint8)": (
                mod.SEL_SET_APPROVED_CURVE_POOL.hex()
            ),
        },
    }


def _make_artifact_snapshot(
    *,
    deploy_gas_used: int = DEFAULT_DEPLOY_GAS,
    runtime_bytes: bytes = SAMPLE_RUNTIME_BYTES,
    creation_bytes: bytes = SAMPLE_CREATION_BYTES,
) -> mod.ExecutorArtifactSnapshot:
    return mod.snapshot_from_foundry_artifact(
        _make_foundry_artifact_doc(runtime_bytes=runtime_bytes, creation_bytes=creation_bytes),
        deploy_gas_used=deploy_gas_used,
    )


def _write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


def _make_curve_venues_report(
    *,
    block_number: int = FORK_BLOCK,
    block_hash: str = FORK_BLOCK_HASH,
    parent_hash: str = FORK_PARENT_HASH,
    steth_per_token_wad: int = STETH_PER_TOKEN_WAD,
    reth_rate_wad: int = RETH_RATE_WAD,
) -> dict[str, Any]:
    quotes_map: dict[int, int | None] = {
        1: CURVE_RETH_OUT_BY_SIZE_ETH[1],
        5: CURVE_RETH_OUT_BY_SIZE_ETH[5],
        10: CURVE_RETH_OUT_BY_SIZE_ETH[10],
        24: CURVE_RETH_OUT_BY_SIZE_ETH[24],
        28: CURVE_RETH_OUT_BY_SIZE_ETH[28],
        56: CURVE_RETH_OUT_BY_SIZE_ETH[56],
    }
    defaults: dict[str, tuple[int, int, int, Mapping[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: 4_200_000_000_000_000_000},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {1: 847_500_000_000_000_000, 5: 4_215_000_000_000_000_000},
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {1: 847_600_000_000_000_000, 5: 4_232_000_000_000_000_000},
        ),
        "curve_wsteth_reth_crypto": (
            CURVE_WSTETH_RESERVE_WEI,
            CURVE_RETH_RESERVE_WEI,
            6_890_000,
            quotes_map,
        ),
    }

    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        bal0, bal1, fee_raw, qmap = defaults[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in curve_mod.DEFAULT_SIZE_LADDER_ETH:
            in_wei = (
                size_eth * WAD
                if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH
                else curve_mod.compute_wsteth_input_wei(size_eth, steth_per_token_wad)
            )
            out_wei = qmap.get(size_eth)
            if out_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            else:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": True,
                    "reth_out_wei": str(out_wei),
                    "quote_unavailable_reason": None,
                }
        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(bal0),
            "balance1_wei": str(bal1),
            "fee_raw": str(fee_raw),
            "quotes_by_size_eth": quotes_dict,
        }

    snapshot = {
        "chain_id": mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": FORK_TIMESTAMP,
        "base_fee_wei": str(FORK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(reth_rate_wad),
        "steth_per_token_wad": str(steth_per_token_wad),
        "size_ladder_eth": list(curve_mod.DEFAULT_SIZE_LADDER_ETH),
        "pools": pools,
    }
    report = curve_mod.build_reth_curve_venues_probe_report(snapshot=snapshot)
    assert curve_mod.verify_reth_curve_venues_probe_report(report)
    return report


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


_DISJOINT_EVAL_CACHE: dict[str, dict[str, Any]] = {}


def _make_verified_disjoint_eval_report(
    *,
    block_number: int = FORK_BLOCK,
    block_hash: str = FORK_BLOCK_HASH,
    base_fees_wei: Sequence[int] | None = None,
    surge_deposits_eth_wei: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Build a genuine verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` report."""
    use_cache = (
        block_number == FORK_BLOCK
        and block_hash == FORK_BLOCK_HASH
        and base_fees_wei is None
        and surge_deposits_eth_wei is None
    )
    if use_cache and "default" in _DISJOINT_EVAL_CACHE:
        return copy.deepcopy(_DISJOINT_EVAL_CACHE["default"])
    ek_tick = -153_471
    raw_sqrt = _encode_ekubo_raw_mid(ek_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ek_tick // 1_000) * 1_000
    ek_liq = 22_000 * WAD
    l1 = (ek_liq * 3) // 4
    l2 = ek_liq // 2
    l3 = ek_liq // 4
    cl_probe: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": block_number,
            "block_hash": block_hash,
            "base_fee_wei": str(FORK_BASE_FEE_WEI),
        },
        "exchange_rate_wad": str(RETH_RATE_WAD),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1165900000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ek_liq),
                "orientation": "eth_reth",
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "spot_rate_wad": "1165300000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ek_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {
            EKUBO_ETH_RETH_VENUE: [
                {"tick": active_lower - 3_000, "liquidity_net": str(l3)},
                {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
                {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
                {"tick": active_lower, "liquidity_net": str(ek_liq - l1)},
            ]
        },
    }
    cl_probe["report_sha256"] = compute_probe_report_sha256(cl_probe)

    ws_ek_tick = -216_750
    ws_ek_raw = _encode_ekubo_raw_mid(ws_ek_tick)
    ws_ek_fixed = ekubo_to_fixed_x128(ws_ek_raw)
    ws_ek_liq = 400_000 * WAD
    ws_ek_lower = (ws_ek_tick // 100) * 100
    ek_ticks = [
        {
            "tick": ws_ek_lower - idx * 100,
            "liquidity_net": ws_ek_liq if idx == 11 else 0,
            "initialized": True,
        }
        for idx in range(12)
    ]
    v4_liq = 15_000 * WAD
    v4_tick = 595
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    wsteth_pools = seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool={
            "pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
            "venue": q2.EKUBO_ETH_WSTETH_VENUE,
            "protocol": "ekubo",
            "address": EKUBO_CORE,
            "orientation": "eth_wsteth",
            "token0": ZERO_ADDRESS,
            "token1": WSTETH_TOKEN,
            "pool_config": q2.EKUBO_ETH_WSTETH_POOL_CONFIG,
            "tick_spacing": q2.EKUBO_ETH_WSTETH_TICK_SPACING,
            "fee_u64": q2.EKUBO_ETH_WSTETH_FEE_U64,
            "sqrt_ratio_raw": str(ws_ek_raw),
            "fixed_sqrt_ratio_x128": str(ws_ek_fixed),
            "tick": ws_ek_tick,
            "liquidity": str(ws_ek_liq),
            "usable": True,
            "status": "ok",
        },
        univ4_wsteth_reth_pool={
            "pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
            "protocol": "univ4",
            "address": UNIV4_POOL_MANAGER,
            "orientation": "wsteth_reth",
            "currency0": WSTETH_TOKEN,
            "currency1": RETH_TOKEN,
            "hooks": ZERO_ADDRESS,
            "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "protocol_fee": 0,
            "swap_fee_pips": calculate_univ4_swap_fee(
                q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, 0, zero_for_one=True
            ),
            "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            "sqrt_price_x96": str(
                (sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2
            ),
            "tick": v4_tick,
            "liquidity": str(v4_liq),
            "usable": True,
            "status": "ok",
        },
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=[
            TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
            TickLiquidityDelta(tick=v4_tick - 10, liquidity_net=v4_l1 - v4_l2),
            TickLiquidityDelta(tick=v4_tick - 120, liquidity_net=v4_l2),
        ],
        block_number=block_number,
        block_hash=block_hash,
    )

    curve_venues = _make_curve_venues_report(block_number=block_number, block_hash=block_hash)

    withdrawable_t0 = 5_740_140_000_000_000_000_000
    borrowable_t0 = 4_199_660_000_000_000_000_000
    fluid_words = b"".join(
        [
            b"\x00" * 12 + bytes.fromhex(fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS[2:]),
            b"\x00" * 12 + bytes.fromhex(fluid_mod.WSTETH_ADDRESS[2:]),
            b"\x00" * 12 + bytes.fromhex(fluid_mod.ETH_SENTINEL_ADDRESS[2:]),
            (100).to_bytes(32, "big"),
            (STETH_PER_TOKEN_WAD * 10**9).to_bytes(32, "big"),
            (8_120_000_000_000_000).to_bytes(32, "big"),
            (4_950_000_000_000_000).to_bytes(32, "big"),
            (65_000_000_000_000_000).to_bytes(32, "big"),
            (81_480_000_000_000_000).to_bytes(32, "big"),
            (3_400_000_000_000_000).to_bytes(32, "big"),
            (4_210_000_000_000_000).to_bytes(32, "big"),
            (5_110_000_000_000_000).to_bytes(32, "big"),
            (3_890_000_000_000_000).to_bytes(32, "big"),
            (42_000_000_000_000_000).to_bytes(32, "big"),
            (52_650_000_000_000_000).to_bytes(32, "big"),
            withdrawable_t0.to_bytes(32, "big"),
            (withdrawable_t0 * 2).to_bytes(32, "big"),
            (3_600).to_bytes(32, "big"),
            (3_270_860_000_000_000_000_000).to_bytes(32, "big"),
            (6_541_720_000_000_000_000_000).to_bytes(32, "big"),
            (3_600).to_bytes(32, "big"),
            borrowable_t0.to_bytes(32, "big"),
            (borrowable_t0 * 2).to_bytes(32, "big"),
            (3_600).to_bytes(32, "big"),
            (3_107_310_000_000_000_000_000).to_bytes(32, "big"),
            (6_214_620_000_000_000_000_000).to_bytes(32, "big"),
            (3_600).to_bytes(32, "big"),
        ]
    )
    decoded_fluid = fluid_mod.decode_fluid_pool_reserves_adjusted(fluid_words)
    base_1eth = (WAD * WAD // STETH_PER_TOKEN_WAD) * 9_999 // 10_000
    fluid_quotes = {}
    for sz in fluid_mod.DEFAULT_SIZE_LADDER_ETH:
        impact_ppm = sz // 4
        out_wei = (sz * base_1eth * (10_000_000 - impact_ppm)) // 10_000_000
        fluid_quotes[str(sz)] = {
            "input_amount_wei": str(sz * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str(out_wei),
            "quote_unavailable_reason": None,
            "revert_selector": fluid_mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }
    fluid_probe = fluid_mod.build_reth_fluid_wsteth_probe_report(
        snapshot={
            "chain_id": mod.CHAIN_ID,
            "block_number": block_number,
            "block_hash": block_hash,
            "parent_hash": FORK_PARENT_HASH,
            "block_timestamp": FORK_TIMESTAMP,
            "base_fee_wei": str(FORK_BASE_FEE_WEI),
            "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
            "size_ladder_eth": list(fluid_mod.DEFAULT_SIZE_LADDER_ETH),
            "fluid_pool": decoded_fluid,
            "quotes_by_size_eth": fluid_quotes,
        }
    )
    assert fluid_mod.verify_reth_fluid_wsteth_probe_report(fluid_probe)

    eval_kwargs: dict[str, Any] = {
        "cl_probe": cl_probe,
        "wsteth_pools": wsteth_pools,
        "curve_venues": curve_venues,
        "fluid_probe": fluid_probe,
        "split_grid_steps": 12,
    }
    if base_fees_wei is not None:
        eval_kwargs["base_fees_wei"] = base_fees_wei
    if surge_deposits_eth_wei is not None:
        eval_kwargs["surge_deposits_eth_wei"] = surge_deposits_eth_wei
    eval_report = disjoint_mod.evaluate_reth_tri_deep_fluid_disjoint(**eval_kwargs)
    assert disjoint_mod.verify_reth_tri_deep_fluid_disjoint_report(eval_report)
    if use_cache:
        assert eval_report["summary"]["total_cells"] == 30
        _DISJOINT_EVAL_CACHE["default"] = copy.deepcopy(eval_report)
    return eval_report


def _make_observations(
    *,
    sizes_eth: Sequence[int] = mod.DEFAULT_MONOLITHIC_DRILL_SIZES_ETH,
    gas_base: int = 432_000,
    gas_step: int = 1_400,
    bribe_wei: int = mod.DEFAULT_DRILL_COINBASE_BRIBE_WEI,
    drift_wei_by_size: Mapping[int, int] | None = None,
    burn_drift_wei_by_size: Mapping[int, int] | None = None,
    failed_sizes: Mapping[int, str] | None = None,
    post_allowance_by_size: Mapping[int, int] | None = None,
    post_wsteth_by_size: Mapping[int, int] | None = None,
    post_reth_by_size: Mapping[int, int] | None = None,
) -> list[mod.MonolithicSizeDrillObservation]:
    out: list[mod.MonolithicSizeDrillObservation] = []
    for idx, size_eth in enumerate(sizes_eth):
        if failed_sizes and size_eth in failed_sizes:
            diag_dy = CURVE_RETH_OUT_BY_SIZE_ETH.get(size_eth)
            diag_eth = None if diag_dy is None else _eth_value_for_reth(diag_dy)
            out.append(
                mod.MonolithicSizeDrillObservation(
                    size_eth=size_eth,
                    executed=False,
                    natural_spread_positive=False,
                    deadline=FORK_DEADLINE,
                    coinbase_bribe_wei=0,
                    curve_get_dy_reth_wei=diag_dy,
                    reth_get_eth_value_wei=diag_eth,
                    revert_reason=failed_sizes[size_eth],
                )
            )
            continue
        actual_wsteth = mod.compute_wsteth_input_wei(size_eth, STETH_PER_TOKEN_WAD)
        get_dy = CURVE_RETH_OUT_BY_SIZE_ETH[size_eth]
        drift = 0 if drift_wei_by_size is None else drift_wei_by_size.get(size_eth, 0)
        reth_burned = get_dy + drift
        eth_val = _eth_value_for_reth(reth_burned)
        b_drift = 0 if burn_drift_wei_by_size is None else burn_drift_wei_by_size.get(size_eth, 0)
        eth_redeemed = eth_val + b_drift
        eth_owed = size_eth * WAD
        gross_profit = eth_redeemed - eth_owed
        assert gross_profit > 0
        chosen_bribe = (
            bribe_wei
            if (bribe_wei > 0 and gross_profit > mod.DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI)
            else 0
        )
        eth_profit = gross_profit - chosen_bribe
        out.append(
            mod.MonolithicSizeDrillObservation(
                size_eth=size_eth,
                executed=True,
                natural_spread_positive=True,
                deadline=FORK_DEADLINE,
                coinbase_bribe_wei=chosen_bribe,
                monolithic_tx_gas_used=gas_base + idx * gas_step,
                actual_wsteth_out_wei=actual_wsteth,
                curve_get_dy_reth_wei=get_dy,
                reth_burned_wei=reth_burned,
                reth_get_eth_value_wei=eth_val,
                evm_eth_redeemed_wei=eth_redeemed,
                eth_profit_wei=eth_profit,
                executor_eth_delta_wei=eth_profit,
                coinbase_eth_delta_wei=chosen_bribe,
                tokens_burned_event_count=1,
                post_tx_wsteth_allowance_wei=(
                    0 if post_allowance_by_size is None else post_allowance_by_size.get(size_eth, 0)
                ),
                post_tx_executor_wsteth_balance_wei=(
                    0 if post_wsteth_by_size is None else post_wsteth_by_size.get(size_eth, 0)
                ),
                post_tx_executor_reth_balance_wei=(
                    0 if post_reth_by_size is None else post_reth_by_size.get(size_eth, 0)
                ),
            )
        )
    return out


def _make_report(
    *,
    capture_mode: str = mod.CAPTURE_MODE_OFFLINE_FIXTURE,
    anvil_backend: str = mod.ANVIL_BACKEND_OFFLINE,
    fork_url_redacted: str | None = None,
    offline_fixture_file_sha256: str | None = "a" * 64,
    artifact_file_sha256: str | None = "b" * 64,
    observations: Sequence[mod.MonolithicSizeDrillObservation] | None = None,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
    reth_topup_added_wei: int = RETH_TOPUP_WEI,
) -> dict[str, Any]:
    obs = _make_observations() if observations is None else observations
    return mod.build_reth_curve_monolithic_anvil_drill_report(
        capture_mode=capture_mode,
        anvil_backend=anvil_backend,
        hardfork=mod.DEFAULT_HARDFORK,
        chain_id=mod.CHAIN_ID,
        fork_block_number=FORK_BLOCK,
        fork_block_hash=FORK_BLOCK_HASH,
        fork_parent_hash=FORK_PARENT_HASH,
        fork_block_timestamp=FORK_TIMESTAMP,
        fork_base_fee_wei=FORK_BASE_FEE_WEI,
        deployed_executor_address=DEPLOYED_EXECUTOR,
        executor_artifact=_make_artifact_snapshot(),
        coin0_address=mod.WSTETH_ADDRESS,
        coin1_address=mod.RETH_ADDRESS,
        curve_wsteth_reserve_wei=CURVE_WSTETH_RESERVE_WEI,
        curve_reth_reserve_wei=CURVE_RETH_RESERVE_WEI,
        steth_per_token_wad=STETH_PER_TOKEN_WAD,
        reth_exchange_rate_wad=RETH_RATE_WAD,
        reth_collateral_before_topup_wei=RETH_COLLATERAL_BEFORE_WEI,
        reth_collateral_topup_added_wei=reth_topup_added_wei,
        observations=obs,
        fork_url_redacted=fork_url_redacted,
        offline_fixture_file_sha256=offline_fixture_file_sha256,
        artifact_file_sha256=artifact_file_sha256,
        curve_venues_report=curve_venues_report,
        curve_venues_file_sha256=curve_venues_file_sha256,
        existing_disjoint_eval_report=existing_disjoint_eval_report,
        existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
    )


def _make_raw_fixture_doc(
    *,
    observations: Sequence[mod.MonolithicSizeDrillObservation] | None = None,
) -> dict[str, Any]:
    obs = _make_observations() if observations is None else observations
    art = _make_artifact_snapshot().to_dict()
    rows: list[dict[str, Any]] = [
        {
            "size_eth": item.size_eth,
            "executed": item.executed,
            "natural_spread_positive": item.natural_spread_positive,
            "deadline": item.deadline,
            "coinbase_bribe_wei": str(item.coinbase_bribe_wei),
            "min_profit_wei": str(item.min_profit_wei),
            "min_wsteth_out_wei": str(item.min_wsteth_out_wei),
            "min_reth_out_wei": str(item.min_reth_out_wei),
            "reth_burn_wei": str(item.reth_burn_wei),
            "monolithic_tx_gas_used": item.monolithic_tx_gas_used,
            "actual_wsteth_out_wei": (
                None if item.actual_wsteth_out_wei is None else str(item.actual_wsteth_out_wei)
            ),
            "curve_get_dy_reth_wei": (
                None if item.curve_get_dy_reth_wei is None else str(item.curve_get_dy_reth_wei)
            ),
            "reth_burned_wei": (
                None if item.reth_burned_wei is None else str(item.reth_burned_wei)
            ),
            "reth_get_eth_value_wei": (
                None if item.reth_get_eth_value_wei is None else str(item.reth_get_eth_value_wei)
            ),
            "evm_eth_redeemed_wei": (
                None if item.evm_eth_redeemed_wei is None else str(item.evm_eth_redeemed_wei)
            ),
            "eth_profit_wei": (None if item.eth_profit_wei is None else str(item.eth_profit_wei)),
            "executor_eth_delta_wei": (
                None if item.executor_eth_delta_wei is None else str(item.executor_eth_delta_wei)
            ),
            "coinbase_eth_delta_wei": (
                None if item.coinbase_eth_delta_wei is None else str(item.coinbase_eth_delta_wei)
            ),
            "tokens_burned_event_count": item.tokens_burned_event_count,
            "post_tx_wsteth_allowance_wei": (
                None
                if item.post_tx_wsteth_allowance_wei is None
                else str(item.post_tx_wsteth_allowance_wei)
            ),
            "post_tx_executor_wsteth_balance_wei": (
                None
                if item.post_tx_executor_wsteth_balance_wei is None
                else str(item.post_tx_executor_wsteth_balance_wei)
            ),
            "post_tx_executor_reth_balance_wei": (
                None
                if item.post_tx_executor_reth_balance_wei is None
                else str(item.post_tx_executor_reth_balance_wei)
            ),
            "revert_reason": item.revert_reason,
        }
        for item in obs
    ]
    return {
        "schema": cli.OFFLINE_FIXTURE_SCHEMA,
        "fork": {
            "hardfork": mod.DEFAULT_HARDFORK,
            "chain_id": mod.CHAIN_ID,
            "fork_block_number": FORK_BLOCK,
            "fork_block_hash": FORK_BLOCK_HASH,
            "fork_parent_hash": FORK_PARENT_HASH,
            "fork_block_timestamp": FORK_TIMESTAMP,
            "fork_base_fee_wei": str(FORK_BASE_FEE_WEI),
            "deployed_executor_address": DEPLOYED_EXECUTOR,
            "artifact_file_sha256": "b" * 64,
        },
        "executor_artifact": art,
        "protocol_state": {
            "coin0_address": mod.WSTETH_ADDRESS,
            "coin1_address": mod.RETH_ADDRESS,
            "curve_wsteth_reserve_wei": str(CURVE_WSTETH_RESERVE_WEI),
            "curve_reth_reserve_wei": str(CURVE_RETH_RESERVE_WEI),
            "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
            "reth_exchange_rate_wad": str(RETH_RATE_WAD),
            "reth_collateral_before_topup_wei": str(RETH_COLLATERAL_BEFORE_WEI),
            "reth_collateral_topup_added_wei": str(RETH_TOPUP_WEI),
        },
        "observations": rows,
    }


# ---------------------------------------------------------------------------
# Stateful mocked Osaka Anvil JSON-RPC simulator
# ---------------------------------------------------------------------------


class _FakeMonolithicOsakaAnvil:
    """Deterministic stateful local Osaka Anvil RPC simulator for E2E monolithic drills."""

    def __init__(
        self,
        *,
        chain_id: int = mod.CHAIN_ID,
        fork_block_number: int = FORK_BLOCK,
        fork_block_hash: str = FORK_BLOCK_HASH,
        coin0: str = mod.WSTETH_ADDRESS,
        coin1: str = mod.RETH_ADDRESS,
        owner_has_code: bool = False,
        base_gas_used: int = 434_000,
        gas_step: int = 1_200,
        leak_allowance: bool = False,
        leak_wsteth_residual: bool = False,
    ) -> None:
        self.chain_id = chain_id
        self.fork_block_number = fork_block_number
        self.fork_block_hash = fork_block_hash
        self.coin0 = coin0
        self.coin1 = coin1
        self.owner_has_code = owner_has_code
        self.base_gas_used = base_gas_used
        self.gas_step = gas_step
        self.leak_allowance = leak_allowance
        self.leak_wsteth_residual = leak_wsteth_residual

        self.impersonated: set[str] = set()
        self.impersonate_calls = 0
        self.stop_impersonate_calls = 0
        self.tx_counter = 0
        self.snap_counter = 0
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}

        # Mutable chain state snapshotted by evm_snapshot/evm_revert.
        self.state: dict[str, Any] = {
            "coinbase": "0x0000000000000000000000000000000000000000",
            "eth_balances": {mod.RETH_ADDRESS: RETH_COLLATERAL_BEFORE_WEI},
            "code": {},
            "deployed_executor": None,
            "owner": None,
            "operators": {},
            "max_bribe_wei": 50_000_000_000_000_000,
            "approved_ekubo": {},
            "approved_curve": {},
            "curve_mutated": False,
            "wsteth_allowances": {},
            "wsteth_balances": {},
            "reth_balances": {},
        }
        if self.owner_has_code:
            self.state["code"][mod.DEFAULT_FORK_OWNER_ADDRESS] = "0x6000"

    def _quote_curve_dy(self, dx_wsteth: int) -> int:
        # Simulate that mutating Curve reserves changes post-tx get_dy!
        # This proves our drill reverts to clean pre-tx snapshot BEFORE calling Curve.get_dy!
        for size_eth, reth_out in CURVE_RETH_OUT_BY_SIZE_ETH.items():
            if dx_wsteth == mod.compute_wsteth_input_wei(size_eth, STETH_PER_TOKEN_WAD):
                if self.state["curve_mutated"]:
                    return reth_out - 50_000_000_000_000_000  # shifted reserves if not reverted!
                return reth_out
        base = (dx_wsteth * STETH_PER_TOKEN_WAD) // RETH_RATE_WAD
        return base - (50_000_000_000_000_000 if self.state["curve_mutated"] else 0)

    def _simulate_monolithic(
        self, sender: str, calldata: bytes, *, mutate: bool
    ) -> tuple[int, int, int, int, int, int]:
        if len(calldata) != mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES:
            raise cli.LoopbackAnvilRpcError("eth_call", "InvalidPackedParams()")
        if calldata[:4] != mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR:
            raise cli.LoopbackAnvilRpcError("eth_call", "InvalidPackedParams()")
        intent = spec_mod.decode_packed_ekubo_wsteth_curve_calldata(calldata)
        if not self.state["operators"].get(sender, False) and sender != self.state["owner"]:
            raise cli.LoopbackAnvilRpcError("eth_call", "UnauthorizedOperator")
        if intent.coinbase_bribe_wei > self.state["max_bribe_wei"]:
            raise cli.LoopbackAnvilRpcError("eth_call", "BribeExceedsCap")
        ek_pool_id = mod.derive_ekubo_twohop_pool_id(mod.WSTETH_ADDRESS, intent.ekubo_pool_config)
        if not self.state["approved_ekubo"].get(ek_pool_id, False):
            raise cli.LoopbackAnvilRpcError("eth_call", "UnapprovedEkuboTwoHopPool")
        if self.state["approved_curve"].get(intent.curve_pool_address) != mod.WSTETH_ADDRESS:
            raise cli.LoopbackAnvilRpcError("eth_call", "UnapprovedCurvePool")

        size_eth = intent.eth_flash_in_wei // WAD
        actual_wsteth_out = mod.compute_wsteth_input_wei(size_eth, STETH_PER_TOKEN_WAD)
        reth_received = self._quote_curve_dy(actual_wsteth_out)
        burn_amount = min(reth_received, intent.reth_burn_wei)
        eth_redeemed = _eth_value_for_reth(burn_amount)
        eth_owed = intent.eth_flash_in_wei

        if eth_redeemed < eth_owed:
            raise cli.LoopbackAnvilRpcError(
                "eth_call",
                "execution reverted: InsufficientBurnProceeds",
                data=mod.ERR_SEL_INSUFFICIENT_BURN_PROCEEDS_HEX,
            )
        gross_profit = eth_redeemed - eth_owed
        if gross_profit < intent.coinbase_bribe_wei + intent.min_profit_wei:
            raise cli.LoopbackAnvilRpcError(
                "eth_call",
                "execution reverted: InsufficientNetEthAfterBribe",
                data=mod.ERR_SEL_INSUFFICIENT_NET_ETH_AFTER_BRIBE_HEX,
            )
        reth_contract_eth = self.state["eth_balances"].get(mod.RETH_ADDRESS, 0)
        if reth_contract_eth < eth_redeemed:
            raise cli.LoopbackAnvilRpcError("eth_call", "Insufficient ETH in RocketTokenRETH")

        eth_profit = gross_profit - intent.coinbase_bribe_wei
        if mutate:
            exec_addr = self.state["deployed_executor"]
            cb_addr = self.state["coinbase"]
            self.state["eth_balances"][mod.RETH_ADDRESS] = reth_contract_eth - eth_redeemed
            self.state["eth_balances"][exec_addr] = (
                self.state["eth_balances"].get(exec_addr, 0) + eth_profit
            )
            self.state["eth_balances"][cb_addr] = (
                self.state["eth_balances"].get(cb_addr, 0) + intent.coinbase_bribe_wei
            )
            self.state["curve_mutated"] = True
            self.state["wsteth_allowances"][(exec_addr, mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS)] = (
                12345 if self.leak_allowance else 0
            )
            self.state["wsteth_balances"][exec_addr] = 77 if self.leak_wsteth_residual else 0
            self.state["reth_balances"][exec_addr] = 0
        return (
            burn_amount,
            eth_profit,
            actual_wsteth_out,
            eth_redeemed,
            eth_owed,
            intent.coinbase_bribe_wei,
        )

    def handle(self, method: str, params: Sequence[Any]) -> Any:
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_getBlockByNumber":
            return {
                "number": hex(self.fork_block_number),
                "hash": self.fork_block_hash,
                "parentHash": FORK_PARENT_HASH,
                "timestamp": hex(FORK_TIMESTAMP),
                "baseFeePerGas": hex(FORK_BASE_FEE_WEI),
                "miner": self.state["coinbase"],
            }
        if method == "eth_getCode":
            addr = str(params[0]).lower()
            return self.state["code"].get(addr, "0x")
        if method == "eth_getBalance":
            addr = str(params[0]).lower()
            return hex(self.state["eth_balances"].get(addr, 0))
        if method == "anvil_setCoinbase":
            self.state["coinbase"] = str(params[0]).lower()
            return None
        if method == "anvil_setBalance":
            addr = str(params[0]).lower()
            self.state["eth_balances"][addr] = int(str(params[1]), 16)
            return None
        if method == "anvil_impersonateAccount":
            self.impersonated.add(str(params[0]).lower())
            self.impersonate_calls += 1
            return None
        if method == "anvil_stopImpersonatingAccount":
            self.impersonated.discard(str(params[0]).lower())
            self.stop_impersonate_calls += 1
            return None
        if method == "evm_snapshot":
            self.snap_counter += 1
            sid = hex(self.snap_counter)
            self.snapshots[sid] = copy.deepcopy(self.state)
            return sid
        if method == "evm_revert":
            sid = str(params[0])
            if sid not in self.snapshots:
                return False
            self.state = copy.deepcopy(self.snapshots[sid])
            return True
        if method == "eth_call":
            call_obj = params[0]
            to = str(call_obj["to"]).lower()
            sender = str(call_obj.get("from", mod.ZERO_ADDRESS)).lower()
            data = bytes.fromhex(str(call_obj["data"])[2:])
            sel = data[:4]
            if to == mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS:
                if sel == mod.encode_curve_coins_calldata(0)[:4]:
                    idx = int.from_bytes(data[4:36], "big")
                    return _addr_hex(self.coin0 if idx == 0 else self.coin1)
                if sel == mod.encode_curve_balances_calldata(0)[:4]:
                    idx = int.from_bytes(data[4:36], "big")
                    return _u256_hex(
                        CURVE_WSTETH_RESERVE_WEI if idx == 0 else CURVE_RETH_RESERVE_WEI
                    )
                if sel == mod.encode_curve_get_dy_calldata(0, 1, 1)[:4]:
                    _, _, dx = abi_decode(["uint256", "uint256", "uint256"], data[4:])
                    return _u256_hex(self._quote_curve_dy(int(dx)))
            if to == mod.WSTETH_ADDRESS:
                if sel == mod.encode_steth_per_token_calldata()[:4]:
                    return _u256_hex(STETH_PER_TOKEN_WAD)
                if sel == mod.SEL_ERC20_ALLOWANCE:
                    owner_a, spender_a = abi_decode(["address", "address"], data[4:])
                    val = self.state["wsteth_allowances"].get(
                        (str(owner_a).lower(), str(spender_a).lower()), 0
                    )
                    return _u256_hex(val)
                if sel == mod.encode_erc20_balance_of_calldata(mod.ZERO_ADDRESS)[:4]:
                    (acct,) = abi_decode(["address"], data[4:])
                    return _u256_hex(self.state["wsteth_balances"].get(str(acct).lower(), 0))
            if to == mod.RETH_ADDRESS:
                if sel == mod.encode_reth_get_exchange_rate_calldata()[:4]:
                    return _u256_hex(RETH_RATE_WAD)
                if sel == mod.encode_reth_get_eth_value_calldata(1)[:4]:
                    (amt,) = abi_decode(["uint256"], data[4:])
                    return _u256_hex(_eth_value_for_reth(int(amt)))
                if sel == mod.encode_erc20_balance_of_calldata(mod.ZERO_ADDRESS)[:4]:
                    (acct,) = abi_decode(["address"], data[4:])
                    return _u256_hex(self.state["reth_balances"].get(str(acct).lower(), 0))
            if to == self.state["deployed_executor"]:
                if sel == mod.SEL_IS_OPERATOR:
                    (op,) = abi_decode(["address"], data[4:])
                    return _u256_hex(1 if self.state["operators"].get(str(op).lower()) else 0)
                if sel == mod.SEL_MAX_BRIBE_WEI:
                    return _u256_hex(self.state["max_bribe_wei"])
                if sel == mod.SEL_APPROVED_EKUBO_TWOHOP_POOLS:
                    (pid,) = abi_decode(["bytes32"], data[4:])
                    return _u256_hex(1 if self.state["approved_ekubo"].get("0x" + pid.hex()) else 0)
                if sel == mod.SEL_APPROVED_CURVE_POOLS:
                    (cp,) = abi_decode(["address"], data[4:])
                    tok = self.state["approved_curve"].get(str(cp).lower(), mod.ZERO_ADDRESS)
                    return _addr_hex(tok)
                if sel == mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR:
                    reth_b, eth_p, _, _, _, _ = self._simulate_monolithic(
                        sender, data, mutate=False
                    )
                    return "0x" + abi_encode(["uint256", "uint256"], [reth_b, eth_p]).hex()
            raise cli.LoopbackAnvilRpcError("eth_call", f"unhandled call to={to} sel=0x{sel.hex()}")

        if method == "eth_sendTransaction":
            tx = params[0]
            sender = str(tx["from"]).lower()
            if sender not in self.impersonated:
                raise cli.LoopbackAnvilRpcError("eth_sendTransaction", f"{sender} not impersonated")
            self.tx_counter += 1
            tx_hash = f"0x{self.tx_counter:064x}"
            data = bytes.fromhex(str(tx["data"])[2:])
            to_raw = tx.get("to")
            if to_raw is None:
                # Contract deployment!
                self.state["deployed_executor"] = DEPLOYED_EXECUTOR
                self.state["owner"] = sender
                self.state["code"][DEPLOYED_EXECUTOR] = "0x" + SAMPLE_RUNTIME_BYTES.hex()
                self.receipts[tx_hash] = {
                    "status": "0x1",
                    "contractAddress": DEPLOYED_EXECUTOR,
                    "gasUsed": hex(DEFAULT_DEPLOY_GAS),
                    "logs": [],
                }
                return tx_hash
            to = str(to_raw).lower()
            sel = data[:4]
            if to == self.state["deployed_executor"]:
                if sel == mod.SEL_SET_OPERATOR:
                    op, allowed = abi_decode(["address", "bool"], data[4:])
                    self.state["operators"][str(op).lower()] = bool(allowed)
                    self.receipts[tx_hash] = {"status": "0x1", "gasUsed": hex(48_000), "logs": []}
                    return tx_hash
                if sel == mod.SEL_SET_MAX_BRIBE_WEI:
                    (val,) = abi_decode(["uint256"], data[4:])
                    self.state["max_bribe_wei"] = int(val)
                    self.receipts[tx_hash] = {"status": "0x1", "gasUsed": hex(32_000), "logs": []}
                    return tx_hash
                if sel == mod.SEL_SET_APPROVED_EKUBO_TWOHOP_POOL:
                    tok, cfg, allowed = abi_decode(["address", "bytes32", "bool"], data[4:])
                    pid = mod.derive_ekubo_twohop_pool_id(str(tok), "0x" + cfg.hex())
                    self.state["approved_ekubo"][pid] = bool(allowed)
                    self.receipts[tx_hash] = {"status": "0x1", "gasUsed": hex(51_000), "logs": []}
                    return tx_hash
                if sel == mod.SEL_SET_APPROVED_CURVE_POOL:
                    cp, tok, i_idx, j_idx = abi_decode(
                        ["address", "address", "uint8", "uint8"], data[4:]
                    )
                    assert (int(i_idx), int(j_idx)) == (0, 1)
                    self.state["approved_curve"][str(cp).lower()] = str(tok).lower()
                    self.receipts[tx_hash] = {"status": "0x1", "gasUsed": hex(54_000), "logs": []}
                    return tx_hash
                if sel == mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR:
                    reth_b, _, wsteth_out, eth_red, _, _ = self._simulate_monolithic(
                        sender, data, mutate=True
                    )
                    gas_used = self.base_gas_used + (self.tx_counter % 6) * self.gas_step
                    logs = [
                        {
                            "address": mod.WSTETH_ADDRESS,
                            "topics": [
                                mod.TOPIC_ERC20_TRANSFER,
                                _addr_hex(DEPLOYED_EXECUTOR),
                                _addr_hex(mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS),
                            ],
                            "data": _u256_hex(wsteth_out),
                        },
                        {
                            "address": mod.RETH_ADDRESS,
                            "topics": [
                                mod.TOPIC_TOKENS_BURNED,
                                _addr_hex(DEPLOYED_EXECUTOR),
                            ],
                            "data": "0x"
                            + abi_encode(
                                ["uint256", "uint256", "uint256"],
                                [reth_b, eth_red, FORK_TIMESTAMP],
                            ).hex(),
                        },
                    ]
                    self.receipts[tx_hash] = {
                        "status": "0x1",
                        "gasUsed": hex(gas_used),
                        "logs": logs,
                    }
                    return tx_hash
            raise cli.LoopbackAnvilRpcError("eth_sendTransaction", f"unhandled tx to={to}")

        if method == "eth_getTransactionReceipt":
            return self.receipts.get(str(params[0]))
        raise cli.LoopbackAnvilRpcError(method, f"unknown method {method}")


# ---------------------------------------------------------------------------
# 1. Selectors, ABI Codecs, Artifact Snapshot & Log Extraction Tests
# ---------------------------------------------------------------------------


def test_dynamic_selectors_and_pool_id_derivation() -> None:
    assert keccak(b"setOperator(address,bool)")[:4] == mod.SEL_SET_OPERATOR
    assert keccak(b"setMaxBribeWei(uint256)")[:4] == mod.SEL_SET_MAX_BRIBE_WEI
    assert (
        keccak(b"setApprovedEkuboTwoHopPool(address,bytes32,bool)")[:4]
        == mod.SEL_SET_APPROVED_EKUBO_TWOHOP_POOL
    )
    assert (
        keccak(b"setApprovedCurvePool(address,address,uint8,uint8)")[:4]
        == mod.SEL_SET_APPROVED_CURVE_POOL
    )
    assert keccak(b"isOperator(address)")[:4] == mod.SEL_IS_OPERATOR
    assert keccak(b"maxBribeWei()")[:4] == mod.SEL_MAX_BRIBE_WEI
    assert keccak(b"approvedEkuboTwoHopPools(bytes32)")[:4] == mod.SEL_APPROVED_EKUBO_TWOHOP_POOLS
    assert keccak(b"approvedCurvePools(address)")[:4] == mod.SEL_APPROVED_CURVE_POOLS
    assert keccak(b"allowance(address,address)")[:4] == mod.SEL_ERC20_ALLOWANCE
    assert mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX == "0xbb890557"

    pid = mod.derive_ekubo_twohop_pool_id(mod.WSTETH_ADDRESS, mod.EKUBO_ETH_WSTETH_POOL_CONFIG)
    expected = (
        "0x"
        + keccak(
            abi_encode(
                ["address", "address", "bytes32"],
                [
                    mod.ZERO_ADDRESS,
                    mod.WSTETH_ADDRESS,
                    bytes.fromhex(mod.EKUBO_ETH_WSTETH_POOL_CONFIG[2:]),
                ],
            )
        ).hex()
    )
    assert pid == expected


def test_abi_encoders_decoders_and_constructor_initcode_bounds() -> None:
    deploy = mod.encode_executor_deployment_data(SAMPLE_CREATION_BYTES)
    assert len(deploy) == len(SAMPLE_CREATION_BYTES) + 7 * 32
    assert deploy[: len(SAMPLE_CREATION_BYTES)] == SAMPLE_CREATION_BYTES

    # EIP-3860 overflow refused when creation + 224 B constructor args > 49,152 B.
    with pytest.raises(ValueError, match="EIP-3860"):
        mod.encode_executor_deployment_data(b"\x00" * (mod.EIP3860_INITCODE_LIMIT_BYTES - 100))

    assert len(mod.encode_set_operator_calldata(mod.DEFAULT_FORK_OPERATOR_ADDRESS, True)) == 68
    assert len(mod.encode_set_max_bribe_wei_calldata(mod.DEFAULT_EXECUTOR_MAX_BRIBE_WEI)) == 36
    assert (
        len(
            mod.encode_set_approved_ekubo_twohop_pool_calldata(
                mod.WSTETH_ADDRESS, mod.EKUBO_ETH_WSTETH_POOL_CONFIG, True
            )
        )
        == 100
    )
    assert (
        len(
            mod.encode_set_approved_curve_pool_calldata(
                mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS, mod.WSTETH_ADDRESS, 0, 1
            )
        )
        == 132
    )
    assert mod.decode_bool_return((1).to_bytes(32, "big")) is True
    assert mod.decode_bool_return((0).to_bytes(32, "big")) is False
    with pytest.raises(ValueError, match="0 or 1"):
        mod.decode_bool_return((2).to_bytes(32, "big"))

    raw_tuple = abi_encode(["uint256", "uint256"], [12345, 67890])
    assert mod.decode_monolithic_return_tuple(raw_tuple) == (12345, 67890)
    with pytest.raises(ValueError, match="64 bytes"):
        mod.decode_monolithic_return_tuple(b"\x00" * 32)


def test_receipt_log_extractors_and_malformed_rejections() -> None:
    logs = [
        {
            "address": mod.WSTETH_ADDRESS,
            "topics": [
                mod.TOPIC_ERC20_TRANSFER,
                _addr_hex(DEPLOYED_EXECUTOR),
                _addr_hex(mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS),
            ],
            "data": _u256_hex(797_732_000_000_000_000),
        },
        {
            "address": mod.RETH_ADDRESS,
            "topics": [mod.TOPIC_TOKENS_BURNED, _addr_hex(DEPLOYED_EXECUTOR)],
            "data": "0x"
            + abi_encode(
                ["uint256", "uint256", "uint256"],
                [868_061_000_000_000_000, 1_023_430_000_000_000_000, FORK_TIMESTAMP],
            ).hex(),
        },
    ]
    assert (
        mod.extract_erc20_transfer_amount(
            logs,
            token_address=mod.WSTETH_ADDRESS,
            from_address=DEPLOYED_EXECUTOR,
            to_address=mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        )
        == 797_732_000_000_000_000
    )
    burns = mod.extract_tokens_burned_events(logs, burner_address=DEPLOYED_EXECUTOR)
    assert burns == [(868_061_000_000_000_000, 1_023_430_000_000_000_000, FORK_TIMESTAMP)]

    bad_burn = [
        {
            "address": mod.RETH_ADDRESS,
            "topics": [mod.TOPIC_TOKENS_BURNED, _addr_hex(DEPLOYED_EXECUTOR)],
            "data": "0x" + "00" * 32,
        }
    ]
    with pytest.raises(ValueError, match="96 bytes"):
        mod.extract_tokens_burned_events(bad_burn, burner_address=DEPLOYED_EXECUTOR)


def test_executor_artifact_snapshot_enforces_eip170_and_eip3860() -> None:
    snap = _make_artifact_snapshot()
    d = snap.to_dict()
    assert d["runtime_bytecode_bytes"] == len(SAMPLE_RUNTIME_BYTES)
    assert d["remaining_eip170_margin_bytes"] == mod.EIP170_LIMIT_BYTES - len(SAMPLE_RUNTIME_BYTES)
    assert d["within_eip170_limit"] is True
    assert d["within_eip3860_limit"] is True

    with pytest.raises(ValueError, match="EIP-170"):
        _make_artifact_snapshot(runtime_bytes=b"\x00" * (mod.EIP170_LIMIT_BYTES + 1))
    with pytest.raises(ValueError, match="EIP-3860"):
        _make_artifact_snapshot(creation_bytes=b"\x00" * (mod.EIP3860_INITCODE_LIMIT_BYTES + 1))


# ---------------------------------------------------------------------------
# 2. Gas Calibration, Verdicts, Parity & Report Verification Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("peak_gas", "expected_rec", "expected_verdict"),
    [
        (431_200, 440_000, mod.GAS_VERDICT_BEATS_470K),
        (460_000, 465_000, mod.GAS_VERDICT_BEATS_470K),
        (465_000, 470_000, mod.GAS_VERDICT_WITHIN_470K_TO_495K),
        (485_001, 495_000, mod.GAS_VERDICT_WITHIN_470K_TO_495K),
        (490_000, 495_000, mod.GAS_VERDICT_WITHIN_470K_TO_495K),
        (490_001, 500_000, mod.GAS_VERDICT_EXCEEDS_495K),
    ],
)
def test_recommended_monolithic_gas_and_verdict_boundaries(
    peak_gas: int,
    expected_rec: int,
    expected_verdict: str,
) -> None:
    rec = mod.compute_recommended_monolithic_tx_base_gas(peak_gas)
    assert rec == expected_rec
    assert mod.classify_monolithic_gas_verdict(rec) == expected_verdict


def test_report_build_verify_and_markdown_all_six_sizes_with_references() -> None:
    cv = _make_curve_venues_report()
    disjoint = _make_verified_disjoint_eval_report()
    report = _make_report(
        curve_venues_report=cv,
        curve_venues_file_sha256="c" * 64,
        existing_disjoint_eval_report=disjoint,
        existing_disjoint_eval_file_sha256="d" * 64,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True

    # Verify permanently locked non-authority & fork funding flags.
    assert report["schema"] == mod.MONOLITHIC_DRILL_SCHEMA
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["local_fork_only"] is True
    assert report["rpc_cost_usd_micros"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["provenance"]["real_state_only"] is False
    assert report["provenance"]["synthetic_fork_funding"] is True
    assert report["provenance"]["synthetic_reth_topup_applied"] is True
    assert report["provenance"]["synthetic_price_subsidy_applied"] is False

    summary = report["summary"]
    assert summary["executed_size_count"] == 6
    assert summary["all_sizes_executed"] is True
    assert summary["all_exact_0wei_curve_parity"] is True
    assert summary["all_within_1bps_curve_parity"] is True
    assert summary["all_burn_eth_parity_0wei"] is True
    assert summary["all_executor_profit_match_0wei"] is True
    assert summary["all_coinbase_bribe_match_0wei"] is True
    assert summary["all_zero_allowance_and_residual_verified"] is True
    assert summary["all_single_tokens_burned_event"] is True
    assert summary["gas_verdict"] == mod.GAS_VERDICT_BEATS_470K
    assert summary["gas_savings_vs_standalone_495k"] > 0
    assert summary["all_offline_lower_bound_conservative"] is True

    md = mod.render_reth_curve_monolithic_anvil_drill_markdown(report)
    assert mod.MONOLITHIC_DRILL_SCHEMA in md
    assert report["report_sha256"] in md
    assert summary["gas_verdict"] in md
    assert "Disjoint-Eval Ranking Stability Check" in md


def test_zero_allowance_and_residual_balance_invariants_flagged() -> None:
    obs = _make_observations(
        post_allowance_by_size={1: 100},
        post_wsteth_by_size={5: 1},
        post_reth_by_size={10: 2},
    )
    report = _make_report(observations=obs)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert report["size_drills"][0]["zero_allowance_and_residual_verified"] is False
    assert report["size_drills"][1]["zero_allowance_and_residual_verified"] is False
    assert report["size_drills"][2]["zero_allowance_and_residual_verified"] is False
    assert report["size_drills"][3]["zero_allowance_and_residual_verified"] is True
    assert report["summary"]["all_zero_allowance_and_residual_verified"] is False


def test_partial_execution_handles_curve_depth_exhaustion_gracefully() -> None:
    obs = _make_observations(
        sizes_eth=(1, 5, 10, 24, 28, 56),
        failed_sizes={56: mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED},
    )
    report = _make_report(observations=obs)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert report["summary"]["executed_size_count"] == 5
    assert report["summary"]["failed_size_count"] == 1
    assert report["summary"]["all_sizes_executed"] is False
    assert report["summary"]["all_natural_spread_positive"] is False
    row56 = report["size_drills"][-1]
    assert row56["executed"] is False
    assert row56["revert_reason"] == mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED
    assert row56["monolithic_tx_gas_used"] is None
    assert row56["curve_get_dy_reth_wei"] == str(CURVE_RETH_OUT_BY_SIZE_ETH[56])
    md = mod.render_reth_curve_monolithic_anvil_drill_markdown(report)
    assert mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED in md


def test_zero_executed_sizes_rejected() -> None:
    obs = _make_observations(
        sizes_eth=(1, 5),
        failed_sizes={
            1: mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED,
            5: mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED,
        },
    )
    with pytest.raises(ValueError, match="at least one monolithic drill size"):
        _make_report(observations=obs)


def test_curve_parity_1bps_vs_gt_1bps_and_markdown_refuses_tampered() -> None:
    # +10 wei drift on 1 ETH (~0.868 rETH) -> 1 bps ceiling -> within_1bps=True, exact_0wei=False.
    obs_1bps = _make_observations(drift_wei_by_size={1: 10})
    r1 = _make_report(observations=obs_1bps)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(r1) is True
    assert r1["size_drills"][0]["exact_0wei_curve_parity"] is False
    assert r1["size_drills"][0]["within_1bps_curve_parity"] is True
    assert r1["summary"]["all_exact_0wei_curve_parity"] is False
    assert r1["summary"]["all_within_1bps_curve_parity"] is True

    # +1_000_000_000_000_000 wei (~11.5 bps) -> within_1bps=False.
    obs_big = _make_observations(drift_wei_by_size={1: 1_000_000_000_000_000})
    r2 = _make_report(observations=obs_big)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(r2) is True
    assert r2["size_drills"][0]["within_1bps_curve_parity"] is False
    assert r2["summary"]["all_within_1bps_curve_parity"] is False

    bad = copy.deepcopy(r1)
    bad["summary"]["gas_verdict"] = mod.GAS_VERDICT_EXCEEDS_495K
    with pytest.raises(ValueError, match="unverified"):
        mod.render_reth_curve_monolithic_anvil_drill_markdown(bad)


# ---------------------------------------------------------------------------
# 3. 0-RPC Calibrated Gas Backfill Sensitivity Engine & Cell-Flip Tests
# ---------------------------------------------------------------------------


def test_gas_backfill_sensitivity_matrix_exact_pure_integer_math() -> None:
    res = mod.compute_calibrated_gas_backfill_sensitivity(
        recommended_monolithic_tx_base_gas=445_000,
    )
    _assert_no_floats(res)
    assert res["total_matrix_cells"] == 36
    assert res["sizes_eth"] == [16, 28, 40, 56, 80, 112]
    assert res["base_fees_gwei_hundredths"] == [5, 10, 25, 50, 100, 200]
    assert res["gas_delta_monolithic_vs_470k"] == -25_000
    assert res["gas_savings_monolithic_vs_495k"] == 50_000

    # Check exact cell: 16 ETH @ 2.00 Gwei (200 hundredths = 2_000_000_000 wei).
    cell_16_2g = next(
        c for c in res["matrix"] if c["size_eth"] == 16 and c["base_fee_gwei_hundredths"] == 200
    )
    assert cell_16_2g["base_fee_wei"] == str(2 * GWEI)
    assert cell_16_2g["cost_470k_wei"] == str(470_000 * 2 * GWEI)
    assert cell_16_2g["cost_495k_wei"] == str(495_000 * 2 * GWEI)
    assert cell_16_2g["cost_monolithic_wei"] == str(445_000 * 2 * GWEI)
    assert cell_16_2g["savings_monolithic_vs_470k_wei"] == str(25_000 * 2 * GWEI)
    assert cell_16_2g["savings_monolithic_vs_495k_wei"] == str(50_000 * 2 * GWEI)
    # 50_000 * 2e9 / 16e18 * 1_000_000 = 1e14 * 1e6 // 16e18 = 6 (0.06 bps)
    assert cell_16_2g["savings_vs_495k_bps_x100"] == 6
    assert cell_16_2g["abs_delta_vs_495k_bps_ceil"] == 1
    assert res["max_abs_delta_vs_495k_wei"] == str(50_000 * 2 * GWEI)


def test_gas_backfill_disjoint_eval_zero_flips_and_forced_flip_detection() -> None:
    disjoint = _make_verified_disjoint_eval_report()
    # Realistic monolithic calibration (445k vs 470k) -> 0/30 cells flip!
    res_zero = mod.compute_calibrated_gas_backfill_sensitivity(
        recommended_monolithic_tx_base_gas=445_000,
        existing_disjoint_eval_report=disjoint,
        existing_disjoint_eval_file_sha256="e" * 64,
    )
    df0 = res_zero["disjoint_eval_backfill"]
    assert df0 is not None
    assert df0["total_cells"] == 30
    assert df0["any_ranking_flipped_count"] == 0
    assert df0["zero_cells_flipped"] is True
    assert df0["flipped_cells"] == []
    assert df0["architecture_verdict_unchanged"] is True

    # High-base-fee verified disjoint eval: extreme gas hike forces Candidate C cells to flip!
    disjoint_high_bf = _make_verified_disjoint_eval_report(
        surge_deposits_eth_wei=(16 * WAD, 40 * WAD),
        base_fees_wei=(250_000_000, 50_000_000_000, 100_000_000_000),
    )
    res_flip = mod.compute_calibrated_gas_backfill_sensitivity(
        recommended_monolithic_tx_base_gas=15_000_000,
        existing_disjoint_eval_report=disjoint_high_bf,
    )
    df1 = res_flip["disjoint_eval_backfill"]
    assert df1 is not None
    assert df1["total_cells"] == 6
    assert df1["any_ranking_flipped_count"] > 0
    assert df1["zero_cells_flipped"] is False
    assert len(df1["flipped_cells"]) == df1["any_ranking_flipped_count"]

    # Seal a full monolithic drill report carrying non-empty flipped_cells and verify fail-closed!
    high_gas_obs = _make_observations(gas_base=14_990_000, gas_step=0)
    flip_report = _make_report(
        observations=high_gas_obs,
        existing_disjoint_eval_report=disjoint_high_bf,
    )
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(flip_report) is True
    assert flip_report["summary"]["gas_verdict"] == mod.GAS_VERDICT_EXCEEDS_495K
    assert (
        flip_report["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["zero_cells_flipped"]
        is False
    )

    # Tamper flipped_cells internal consistency -> resealed report MUST fail verification!
    bad_flip = copy.deepcopy(flip_report)
    bad_flip["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["flipped_cells"][0][
        "best_strategy_flipped"
    ] = not bad_flip["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["flipped_cells"][0][
        "best_strategy_flipped"
    ]
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(_reseal(bad_flip)) is False

    # Tampered disjoint eval report rejected fail-closed.
    bad_disjoint = copy.deepcopy(disjoint)
    bad_disjoint["execution_eligible"] = True
    with pytest.raises(ValueError, match="verify_reth_tri_deep_fluid_disjoint_report"):
        mod.compute_calibrated_gas_backfill_sensitivity(
            recommended_monolithic_tx_base_gas=445_000,
            existing_disjoint_eval_report=bad_disjoint,
        )


def test_no_reth_topup_discloses_synthetic_reth_topup_applied_false() -> None:
    report = _make_report(reth_topup_added_wei=0)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert report["provenance"]["synthetic_reth_topup_applied"] is False
    assert (
        report["protocol_state"]["reth_collateral_after_topup_wei"]
        == report["protocol_state"]["reth_collateral_before_topup_wei"]
    )


def test_all_three_gas_verdicts_in_full_reports_and_markdown() -> None:
    r_beats = _make_report(observations=_make_observations(gas_base=430_000, gas_step=1_000))
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(r_beats) is True
    assert r_beats["summary"]["gas_verdict"] == mod.GAS_VERDICT_BEATS_470K
    assert r_beats["summary"]["gas_savings_vs_standalone_495k"] > 0

    r_within = _make_report(observations=_make_observations(gas_base=472_000, gas_step=1_000))
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(r_within) is True
    assert r_within["summary"]["gas_verdict"] == mod.GAS_VERDICT_WITHIN_470K_TO_495K
    assert (
        mod.GAS_VERDICT_WITHIN_470K_TO_495K
        in mod.render_reth_curve_monolithic_anvil_drill_markdown(r_within)
    )

    r_exceeds = _make_report(observations=_make_observations(gas_base=495_000, gas_step=1_000))
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(r_exceeds) is True
    assert r_exceeds["summary"]["gas_verdict"] == mod.GAS_VERDICT_EXCEEDS_495K
    assert r_exceeds["summary"]["gas_savings_vs_standalone_495k"] < 0
    assert mod.GAS_VERDICT_EXCEEDS_495K in mod.render_reth_curve_monolithic_anvil_drill_markdown(
        r_exceeds
    )


def test_view_calldata_encoders_and_size_csv_parser_validation() -> None:
    assert len(mod.encode_is_operator_calldata(mod.DEFAULT_FORK_OPERATOR_ADDRESS)) == 36
    assert mod.encode_max_bribe_wei_calldata() == mod.SEL_MAX_BRIBE_WEI
    pid = mod.derive_ekubo_twohop_pool_id()
    assert len(mod.encode_approved_ekubo_twohop_pools_calldata(pid)) == 36
    assert len(mod.encode_approved_curve_pools_calldata(mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS)) == 36
    assert (
        len(
            mod.encode_erc20_allowance_calldata(
                DEPLOYED_EXECUTOR, mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS
            )
        )
        == 68
    )

    assert mod.parse_drill_sizes_eth_csv("1,5,10,24,28,40") == (1, 5, 10, 24, 28, 40)
    for bad_csv in ("", "5,5", "10,5", "0,5", "abc", "1,2.5"):
        with pytest.raises(ValueError):
            mod.parse_drill_sizes_eth_csv(bad_csv)


def test_executor_artifact_snapshot_rejects_bad_contract_and_unverified_setup() -> None:
    art = _make_artifact_snapshot()
    with pytest.raises(ValueError, match="contract_name"):
        mod.ExecutorArtifactSnapshot(
            runtime_bytecode_bytes=art.runtime_bytecode_bytes,
            creation_bytecode_bytes=art.creation_bytecode_bytes,
            runtime_bytecode_keccak256=art.runtime_bytecode_keccak256,
            runtime_bytecode_sha256=art.runtime_bytecode_sha256,
            creation_bytecode_keccak256=art.creation_bytecode_keccak256,
            creation_bytecode_sha256=art.creation_bytecode_sha256,
            deploy_gas_used=art.deploy_gas_used,
            owner_setup_verified=True,
            contract_name="WrongContract",
        )
    with pytest.raises(ValueError, match="owner_setup_verified"):
        mod.ExecutorArtifactSnapshot(
            runtime_bytecode_bytes=art.runtime_bytecode_bytes,
            creation_bytecode_bytes=art.creation_bytecode_bytes,
            runtime_bytecode_keccak256=art.runtime_bytecode_keccak256,
            runtime_bytecode_sha256=art.runtime_bytecode_sha256,
            creation_bytecode_keccak256=art.creation_bytecode_keccak256,
            creation_bytecode_sha256=art.creation_bytecode_sha256,
            deploy_gas_used=art.deploy_gas_used,
            owner_setup_verified=False,
        )


def test_same_block_curve_venues_hash_mismatch_and_bad_offline_schema_refused(
    tmp_path: Path,
) -> None:
    art_measured = spec_mod.measure_executor_bytecode_from_artifact(_make_foundry_artifact_doc())
    cv_other_hash = _make_curve_venues_report(block_number=FORK_BLOCK, block_hash="0x" + "ee" * 32)
    with pytest.raises(RuntimeError, match="same-block hash drift"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            curve_venues_report=cv_other_hash,
            rpc_call=_FakeMonolithicOsakaAnvil().handle,
        )

    bad_fixture = _write_json(tmp_path.joinpath("bad_fix.json"), {"schema": "wrong.v1"})
    out_p = tmp_path.joinpath("never_written.json")
    assert cli.main(["--offline-fixture-json", str(bad_fixture), "--output-json", str(out_p)]) == 2
    assert not out_p.exists()


def test_cli_refuses_tampered_curve_venues_and_invalid_sizes_csv(tmp_path: Path) -> None:
    fixture_path = _write_json(tmp_path.joinpath("fixture.json"), _make_raw_fixture_doc())
    bad_cv = _make_curve_venues_report()
    bad_cv["execution_eligible"] = True
    bad_cv_path = _write_json(tmp_path.joinpath("bad_cv.json"), bad_cv)
    out_p = tmp_path.joinpath("never.json")
    assert (
        cli.main(
            [
                "--offline-fixture-json",
                str(fixture_path),
                "--curve-venues-json",
                str(bad_cv_path),
                "--output-json",
                str(out_p),
            ]
        )
        == 2
    )
    assert not out_p.exists()

    art_path = _write_json(tmp_path.joinpath("art.json"), _make_foundry_artifact_doc())
    assert (
        cli.main(
            [
                "--live-osaka-fork",
                "--artifact-json",
                str(art_path),
                "--fork-block-number",
                str(FORK_BLOCK),
                "--sizes-eth",
                "10,5",
                "--output-json",
                str(out_p),
            ]
        )
        == 2
    )
    assert not out_p.exists()


# ---------------------------------------------------------------------------
# 4. 43-Case Resealed Tamper Matrix
# ---------------------------------------------------------------------------


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None]]]:
    def _t_schema(r: dict[str, Any]) -> None:
        r["schema"] = "oasis.wrong.v1"

    def _t_disclaimer(r: dict[str, Any]) -> None:
        r["disclaimer"] = "tampered"

    def _t_shadow_false(r: dict[str, Any]) -> None:
        r["shadow_only"] = False

    def _t_obs_false(r: dict[str, Any]) -> None:
        r["observation_only"] = False

    def _t_local_fork_false(r: dict[str, Any]) -> None:
        r["local_fork_only"] = False

    def _t_rpc_cost(r: dict[str, Any]) -> None:
        r["rpc_cost_usd_micros"] = 1

    def _t_exec_eligible(r: dict[str, Any]) -> None:
        r["execution_eligible"] = True

    def _t_release_perm(r: dict[str, Any]) -> None:
        r["release_permitted"] = True

    def _t_promo_eval(r: dict[str, Any]) -> None:
        r["promotion_evaluated"] = True

    def _t_5bps_gate(r: dict[str, Any]) -> None:
        r["counts_toward_direct_5bps_gate"] = True

    def _t_extra_key(r: dict[str, Any]) -> None:
        r["injected"] = 1

    def _t_float_inject(r: dict[str, Any]) -> None:
        r["provenance"]["fork_block_number"] = 26762135.0

    def _t_real_state_true(r: dict[str, Any]) -> None:
        r["provenance"]["real_state_only"] = True

    def _t_synth_funding_false(r: dict[str, Any]) -> None:
        r["provenance"]["synthetic_fork_funding"] = False

    def _t_impersonation_false(r: dict[str, Any]) -> None:
        r["provenance"]["impersonation_loopback_only"] = False

    def _t_price_subsidy_true(r: dict[str, Any]) -> None:
        r["provenance"]["synthetic_price_subsidy_applied"] = True

    def _t_topup_flag_mismatch(r: dict[str, Any]) -> None:
        r["provenance"]["synthetic_reth_topup_applied"] = False

    def _t_topup_sum_mismatch(r: dict[str, Any]) -> None:
        r["protocol_state"]["reth_collateral_after_topup_wei"] = "999"

    def _t_chain_id(r: dict[str, Any]) -> None:
        r["provenance"]["chain_id"] = 8453

    def _t_zero_block_hash(r: dict[str, Any]) -> None:
        r["provenance"]["fork_block_hash"] = mod.ZERO_HASH32

    def _t_utc_mismatch(r: dict[str, Any]) -> None:
        r["provenance"]["fork_block_utc"] = "2026-01-01T00:00:00Z"

    def _t_offline_backend_local(r: dict[str, Any]) -> None:
        r["provenance"]["anvil_backend"] = mod.ANVIL_BACKEND_LOCAL

    def _t_offline_fork_url_set(r: dict[str, Any]) -> None:
        r["provenance"]["fork_url_redacted"] = "https://ethereum-rpc.publicnode.com"

    def _t_dup_role_addrs(r: dict[str, Any]) -> None:
        r["provenance"]["fork_owner_address"] = r["provenance"]["fork_operator_address"]

    def _t_role_protocol_collision(r: dict[str, Any]) -> None:
        r["provenance"]["fork_operator_address"] = mod.RETH_ADDRESS

    def _t_packed_selector(r: dict[str, Any]) -> None:
        r["provenance"]["packed_selector_hex"] = "0xdeadbeef"

    def _t_art_margin(r: dict[str, Any]) -> None:
        r["executor_artifact"]["remaining_eip170_margin_bytes"] += 1

    def _t_art_over_eip170(r: dict[str, Any]) -> None:
        r["executor_artifact"]["runtime_bytecode_bytes"] = mod.EIP170_LIMIT_BYTES + 1
        r["executor_artifact"]["remaining_eip170_margin_bytes"] = -1

    def _t_art_setup_false(r: dict[str, Any]) -> None:
        r["executor_artifact"]["owner_setup_verified"] = False

    def _t_binding_sha(r: dict[str, Any]) -> None:
        r["provenance"]["drill_binding_sha256"] = "0" * 64

    def _t_row_calldata_zeros(r: dict[str, Any]) -> None:
        r["size_drills"][0]["calldata_zero_bytes"] += 1

    def _t_row_gas_savings(r: dict[str, Any]) -> None:
        r["size_drills"][0]["gas_savings_vs_standalone_495k"] += 1

    def _t_row_eth_owed_drift(r: dict[str, Any]) -> None:
        val = int(r["size_drills"][0]["eth_owed_wei"], 10)
        r["size_drills"][0]["eth_owed_wei"] = str(val - 1)

    def _t_row_curve_drift(r: dict[str, Any]) -> None:
        r["size_drills"][0]["reth_vs_get_dy_drift_wei"] = "1"

    def _t_row_burn_parity(r: dict[str, Any]) -> None:
        r["size_drills"][0]["burn_eth_parity_0wei"] = False

    def _t_row_zero_allow_flag(r: dict[str, Any]) -> None:
        r["size_drills"][0]["zero_allowance_and_residual_verified"] = False

    def _t_row_offline_lb_flag(r: dict[str, Any]) -> None:
        r["size_drills"][0]["offline_lower_bound_conservative"] = False

    def _t_summary_rec_gas(r: dict[str, Any]) -> None:
        r["summary"]["recommended_monolithic_tx_base_gas"] -= 5_000

    def _t_summary_verdict(r: dict[str, Any]) -> None:
        r["summary"]["gas_verdict"] = mod.GAS_VERDICT_EXCEEDS_495K

    def _t_matrix_cell_wei(r: dict[str, Any]) -> None:
        v = int(r["gas_backfill_sensitivity"]["matrix"][0]["cost_monolithic_wei"], 10)
        r["gas_backfill_sensitivity"]["matrix"][0]["cost_monolithic_wei"] = str(v + 1)

    def _t_disjoint_zero_flipped(r: dict[str, Any]) -> None:
        r["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["zero_cells_flipped"] = False

    def _t_disjoint_delta_gas(r: dict[str, Any]) -> None:
        r["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["curve_gas_delta_vs_eval"] += 1

    def _t_curve_ref_same_block(r: dict[str, Any]) -> None:
        r["curve_venues_reference"]["same_block_as_fork"] = False

    return [
        ("schema", _t_schema),
        ("disclaimer", _t_disclaimer),
        ("shadow_false", _t_shadow_false),
        ("obs_false", _t_obs_false),
        ("local_fork_false", _t_local_fork_false),
        ("rpc_cost", _t_rpc_cost),
        ("exec_eligible", _t_exec_eligible),
        ("release_perm", _t_release_perm),
        ("promo_eval", _t_promo_eval),
        ("5bps_gate", _t_5bps_gate),
        ("extra_key", _t_extra_key),
        ("float_inject", _t_float_inject),
        ("real_state_true", _t_real_state_true),
        ("synth_funding_false", _t_synth_funding_false),
        ("impersonation_false", _t_impersonation_false),
        ("price_subsidy_true", _t_price_subsidy_true),
        ("topup_flag_mismatch", _t_topup_flag_mismatch),
        ("topup_sum_mismatch", _t_topup_sum_mismatch),
        ("chain_id", _t_chain_id),
        ("zero_block_hash", _t_zero_block_hash),
        ("utc_mismatch", _t_utc_mismatch),
        ("offline_backend_local", _t_offline_backend_local),
        ("offline_fork_url_set", _t_offline_fork_url_set),
        ("dup_role_addrs", _t_dup_role_addrs),
        ("role_protocol_collision", _t_role_protocol_collision),
        ("packed_selector", _t_packed_selector),
        ("art_margin", _t_art_margin),
        ("art_over_eip170", _t_art_over_eip170),
        ("art_setup_false", _t_art_setup_false),
        ("binding_sha", _t_binding_sha),
        ("row_calldata_zeros", _t_row_calldata_zeros),
        ("row_gas_savings", _t_row_gas_savings),
        ("row_eth_owed_drift", _t_row_eth_owed_drift),
        ("row_curve_drift", _t_row_curve_drift),
        ("row_burn_parity", _t_row_burn_parity),
        ("row_zero_allow_flag", _t_row_zero_allow_flag),
        ("row_offline_lb_flag", _t_row_offline_lb_flag),
        ("summary_rec_gas", _t_summary_rec_gas),
        ("summary_verdict", _t_summary_verdict),
        ("matrix_cell_wei", _t_matrix_cell_wei),
        ("disjoint_zero_flipped", _t_disjoint_zero_flipped),
        ("disjoint_delta_gas", _t_disjoint_delta_gas),
        ("curve_ref_same_block", _t_curve_ref_same_block),
    ]


@pytest.fixture(scope="module")
def _base_verified_report() -> dict[str, Any]:
    return _make_report(
        curve_venues_report=_make_curve_venues_report(),
        curve_venues_file_sha256="c" * 64,
        existing_disjoint_eval_report=_make_verified_disjoint_eval_report(),
        existing_disjoint_eval_file_sha256="d" * 64,
    )


@pytest.mark.parametrize(
    ("name", "mutator"), _tamper_cases(), ids=lambda x: x if isinstance(x, str) else ""
)
def test_resealed_tamper_matrix_rejected_fail_closed(
    _base_verified_report: dict[str, Any],
    name: str,
    mutator: Callable[[dict[str, Any]], None],
) -> None:
    tampered = copy.deepcopy(_base_verified_report)
    mutator(tampered)
    # Reseal report_sha256 (unless float injected which breaks canonical_json/float check).
    if name != "float_inject":
        tampered = _reseal(tampered)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(tampered) is False


def test_unresealed_sha256_tamper_rejected(_base_verified_report: dict[str, Any]) -> None:
    bad = copy.deepcopy(_base_verified_report)
    bad["report_sha256"] = "0" * 64
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(bad) is False


# ---------------------------------------------------------------------------
# 5. Mocked Stateful Loopback Anvil E2E & Real HTTP Loopback Server E2E
# ---------------------------------------------------------------------------


def test_mocked_stateful_loopback_anvil_e2e_six_sizes() -> None:
    fake = _FakeMonolithicOsakaAnvil()
    art_measured = spec_mod.measure_executor_bytecode_from_artifact(_make_foundry_artifact_doc())
    cv = _make_curve_venues_report()
    disjoint = _make_verified_disjoint_eval_report()

    report = cli.run_monolithic_drill_on_rpc(
        local_rpc_url="http://127.0.0.1:18545",
        anvil_backend="local",
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        artifact_measured=art_measured,
        creation_bytecode=SAMPLE_CREATION_BYTES,
        artifact_file_sha256="b" * 64,
        expected_fork_block_number=FORK_BLOCK,
        expected_fork_block_hash=FORK_BLOCK_HASH,
        curve_venues_report=cv,
        curve_venues_file_sha256="c" * 64,
        existing_disjoint_eval_report=disjoint,
        existing_disjoint_eval_file_sha256="d" * 64,
        rpc_call=fake.handle,
        sleep_fn=lambda _: None,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert fake.impersonate_calls == fake.stop_impersonate_calls
    assert not fake.impersonated

    summary = report["summary"]
    assert summary["executed_size_count"] == 6
    assert summary["all_sizes_executed"] is True
    # Proves evm_revert restored pre-tx Curve reserves before Curve.get_dy!
    assert summary["all_exact_0wei_curve_parity"] is True
    assert summary["all_burn_eth_parity_0wei"] is True
    assert summary["all_executor_profit_match_0wei"] is True
    assert summary["all_coinbase_bribe_match_0wei"] is True
    assert summary["all_zero_allowance_and_residual_verified"] is True
    assert summary["all_single_tokens_burned_event"] is True
    assert (
        report["gas_backfill_sensitivity"]["disjoint_eval_backfill"]["zero_cells_flipped"] is True
    )


def test_mocked_anvil_e2e_handles_56eth_negative_spread_gracefully() -> None:
    fake = _FakeMonolithicOsakaAnvil()
    art_measured = spec_mod.measure_executor_bytecode_from_artifact(_make_foundry_artifact_doc())
    report = cli.run_monolithic_drill_on_rpc(
        local_rpc_url="http://127.0.0.1:18545",
        anvil_backend="local",
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        artifact_measured=art_measured,
        creation_bytecode=SAMPLE_CREATION_BYTES,
        sizes_eth=(1, 5, 10, 24, 28, 56),
        rpc_call=fake.handle,
        sleep_fn=lambda _: None,
    )
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert report["summary"]["executed_size_count"] == 5
    assert report["summary"]["failed_size_count"] == 1
    assert report["size_drills"][-1]["executed"] is False
    assert report["size_drills"][-1]["revert_reason"] == mod.REVERT_REASON_CURVE_DEPTH_EXHAUSTED
    assert report["size_drills"][-1]["curve_get_dy_reth_wei"] == str(CURVE_RETH_OUT_BY_SIZE_ETH[56])


def test_mocked_anvil_e2e_catches_leaked_allowance_and_residual() -> None:
    fake = _FakeMonolithicOsakaAnvil(leak_allowance=True, leak_wsteth_residual=True)
    art_measured = spec_mod.measure_executor_bytecode_from_artifact(_make_foundry_artifact_doc())
    report = cli.run_monolithic_drill_on_rpc(
        local_rpc_url="http://127.0.0.1:18545",
        anvil_backend="local",
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        artifact_measured=art_measured,
        creation_bytecode=SAMPLE_CREATION_BYTES,
        sizes_eth=(1, 5),
        rpc_call=fake.handle,
        sleep_fn=lambda _: None,
    )
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
    assert report["summary"]["all_zero_allowance_and_residual_verified"] is False
    assert report["size_drills"][0]["post_tx_wsteth_allowance_wei"] == "12345"
    assert report["size_drills"][0]["post_tx_executor_wsteth_balance_wei"] == "77"


def test_real_local_http_loopback_server_e2e() -> None:
    fake = _FakeMonolithicOsakaAnvil()

    class _RpcHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            req = json.loads(raw.decode("utf-8"))
            req_id = req["id"]
            try:
                result = fake.handle(req["method"], req.get("params", []))
                resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
            except cli.LoopbackAnvilRpcError as exc:
                err_obj: dict[str, Any] = {"code": exc.code or -32000, "message": exc.rpc_message}
                if exc.rpc_data is not None:
                    err_obj["data"] = exc.rpc_data
                resp = {"jsonrpc": "2.0", "id": req_id, "error": err_obj}
            body = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _RpcHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        art_measured = spec_mod.measure_executor_bytecode_from_artifact(
            _make_foundry_artifact_doc()
        )
        report = cli.run_monolithic_drill_on_rpc(
            local_rpc_url=f"http://127.0.0.1:{port}",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            sizes_eth=(1, 5, 10),
            expected_fork_block_number=FORK_BLOCK,
            expected_fork_block_hash=FORK_BLOCK_HASH,
            rpc_call=None,
            sleep_fn=lambda _: None,
        )
        assert mod.verify_reth_curve_monolithic_anvil_drill_report(report) is True
        assert report["summary"]["all_sizes_executed"] is True
        assert report["summary"]["all_exact_0wei_curve_parity"] is True
        assert report["summary"]["all_zero_allowance_and_residual_verified"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_live_anvil_refusals_non_loopback_chain_block_coins_and_eoa() -> None:
    art_measured = spec_mod.measure_executor_bytecode_from_artifact(_make_foundry_artifact_doc())

    # 1. Non-loopback RPC URLs refused.
    for bad_url in (
        "https://127.0.0.1:8545",
        "http://10.0.0.1:8545",
        "http://alice@127.0.0.1:8545",
        "http://127.0.0.1:8545?foo=bar",
        "http://ethereum-rpc.publicnode.com:8545",
    ):
        with pytest.raises(ValueError, match="loopback"):
            cli.run_monolithic_drill_on_rpc(
                local_rpc_url=bad_url,
                anvil_backend="local",
                fork_url_redacted="https://ethereum-rpc.publicnode.com",
                artifact_measured=art_measured,
                creation_bytecode=SAMPLE_CREATION_BYTES,
                rpc_call=_FakeMonolithicOsakaAnvil().handle,
            )

    # 2. Wrong chainId != 1 refused.
    with pytest.raises(RuntimeError, match="chain_id"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            rpc_call=_FakeMonolithicOsakaAnvil(chain_id=8453).handle,
        )

    # 3. Block number & block hash mismatches refused.
    with pytest.raises(RuntimeError, match="block number mismatch"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            expected_fork_block_number=FORK_BLOCK + 1,
            rpc_call=_FakeMonolithicOsakaAnvil().handle,
        )
    with pytest.raises(RuntimeError, match="block hash mismatch"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            expected_fork_block_hash="0x" + "ff" * 32,
            rpc_call=_FakeMonolithicOsakaAnvil().handle,
        )

    # 4. Wrong Curve coins(0)/coins(1) refused.
    with pytest.raises(RuntimeError, match="coin identity mismatch"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            rpc_call=_FakeMonolithicOsakaAnvil(coin0=mod.RETH_ADDRESS).handle,
        )

    # 5. Non-EOA role address refused.
    with pytest.raises(RuntimeError, match="zero-code EOA"):
        cli.run_monolithic_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            artifact_measured=art_measured,
            creation_bytecode=SAMPLE_CREATION_BYTES,
            rpc_call=_FakeMonolithicOsakaAnvil(owner_has_code=True).handle,
        )


def test_anvil_backend_resolution_commands_and_stop_anvil_in_finally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        cli.resolve_live_osaka_anvil_backend(
            "auto", which_fn=lambda b: "/bin/x" if b == "anvil" else None
        )
        == "local"
    )
    assert (
        cli.resolve_live_osaka_anvil_backend(
            "auto", which_fn=lambda b: "/bin/x" if b == "docker" else None
        )
        == "docker"
    )
    assert (
        cli.resolve_live_osaka_anvil_backend(
            "host", which_fn=lambda b: "/bin/x" if b == "anvil" else None
        )
        == "local"
    )
    assert (
        cli.resolve_live_osaka_anvil_backend(
            "docker", which_fn=lambda b: "/bin/x" if b == "docker" else None
        )
        == "docker"
    )
    with pytest.raises(RuntimeError, match="neither"):
        cli.resolve_live_osaka_anvil_backend("auto", which_fn=lambda _: None)

    local_cmd, local_name = cli.build_osaka_anvil_command(
        backend="local",
        port=18545,
        fork_url="https://ethereum-rpc.publicnode.com",
        fork_block_number=FORK_BLOCK,
        hardfork="osaka",
    )
    assert local_name is None
    assert commands._permitted("anvil", tuple(local_cmd[1:])) is True

    docker_cmd, docker_name = cli.build_osaka_anvil_command(
        backend="docker",
        port=18545,
        fork_url="https://ethereum-rpc.publicnode.com",
        fork_block_number=FORK_BLOCK,
        hardfork="osaka",
    )
    assert docker_name is not None
    assert re.fullmatch(
        r"oasis-(?:inv-bench|drill|pbs-drill|(?:atomic-)?reth-fork)-[0-9a-f]{12}",
        docker_name,
    )
    assert commands._permitted("docker", tuple(docker_cmd[1:])) is True

    # Verify stop_anvil runs in finally even when Anvil exits early!
    art_path = _write_json(tmp_path.joinpath("artifact.json"), _make_foundry_artifact_doc())
    stopped: list[tuple[Any, str | None]] = []

    class _DeadChild:
        returncode = 1

        def __init__(self, cmd: Sequence[str]) -> None:
            self.cmd = list(cmd)

        def poll(self) -> int:
            return 1

    monkeypatch.setattr(commands, "Child", _DeadChild)
    monkeypatch.setattr(commands, "stop_anvil", lambda p, c: stopped.append((p, c)))

    with pytest.raises(RuntimeError, match="exited early"):
        cli.run_live_osaka_fork_drill(
            artifact_json=art_path,
            fork_block_number=FORK_BLOCK,
            anvil_mode="host",
            which_fn=lambda b: "/usr/bin/anvil" if b == "anvil" else None,
            sleep_fn=lambda _: None,
        )
    assert len(stopped) == 1


def test_fork_url_validation_and_redaction() -> None:
    assert cli.validate_fork_url("https://ethereum-rpc.publicnode.com") == (
        "https://ethereum-rpc.publicnode.com"
    )
    assert cli.redact_fork_url("https://eth-mainnet.example.com/v2/secret-key") == (
        "https://eth-mainnet.example.com/<redacted>"
    )
    for bad in (
        "",
        "http://ethereum-rpc.publicnode.com",
        "https://alice@ethereum-rpc.publicnode.com",
        "https://ethereum-rpc.publicnode.com?apikey=123",
    ):
        with pytest.raises(ValueError):
            cli.validate_fork_url(bad)


# ---------------------------------------------------------------------------
# 6. CLI E2E, Offline Replay, Symlink/Overwrite/Aliasing & AST Gates
# ---------------------------------------------------------------------------


def test_cli_offline_fixture_and_sealed_replay_e2e(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture_path = _write_json(tmp_path.joinpath("fixture.json"), _make_raw_fixture_doc())
    cv_path = _write_json(tmp_path.joinpath("cv.json"), _make_curve_venues_report())
    disjoint_path = _write_json(
        tmp_path.joinpath("disjoint.json"), _make_verified_disjoint_eval_report()
    )
    out_json = tmp_path.joinpath("drill_out.json")
    out_md = tmp_path.joinpath("drill_out.md")

    rc = cli.main(
        [
            "--offline-fixture-json",
            str(fixture_path),
            "--curve-venues-json",
            str(cv_path),
            "--existing-disjoint-eval-json",
            str(disjoint_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["schema"] == mod.MONOLITHIC_DRILL_SCHEMA
    assert stdout_doc["local_fork_only"] is True
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["disjoint_eval_zero_cells_flipped"] is True

    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(written) is True
    assert out_md.is_file()
    assert mod.GAS_VERDICT_BEATS_470K in out_md.read_text(encoding="utf-8")

    # Deterministic re-replay of already-sealed report with same references -> exact summary parity!
    out_json2 = tmp_path.joinpath("drill_replayed.json")
    rc2 = cli.main(
        [
            "--offline-fixture-json",
            str(out_json),
            "--curve-venues-json",
            str(cv_path),
            "--existing-disjoint-eval-json",
            str(disjoint_path),
            "--output-json",
            str(out_json2),
        ]
    )
    assert rc2 == 0
    replayed = strict_json_loads(out_json2.read_bytes())
    assert isinstance(replayed, dict)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(replayed) is True
    assert replayed["summary"] == written["summary"]

    # Re-replay without optional curve_venues_json cleanly drops offline lower-bound fields.
    out_json3 = tmp_path.joinpath("drill_replayed_no_cv.json")
    rc3 = cli.main(["--offline-fixture-json", str(out_json), "--output-json", str(out_json3)])
    assert rc3 == 0
    replayed_no_cv = strict_json_loads(out_json3.read_bytes())
    assert isinstance(replayed_no_cv, dict)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(replayed_no_cv) is True
    assert replayed_no_cv["curve_venues_reference"] is None
    assert replayed_no_cv["summary"]["offline_lower_bound_compared_count"] == 0


def test_cli_live_osaka_fork_wiring_with_mocked_runner(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    art_path = _write_json(tmp_path.joinpath("exec.json"), _make_foundry_artifact_doc())
    cv_path = _write_json(tmp_path.joinpath("cv.json"), _make_curve_venues_report())
    out_json = tmp_path.joinpath("live.json")
    out_md = tmp_path.joinpath("live.md")

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return _make_report(
            capture_mode=mod.CAPTURE_MODE_LIVE_OSAKA_FORK,
            anvil_backend=mod.ANVIL_BACKEND_LOCAL,
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            offline_fixture_file_sha256=None,
            curve_venues_report=kwargs["curve_venues_report"],
            curve_venues_file_sha256=kwargs["curve_venues_file_sha256"],
        )

    rc = cli.main(
        [
            "--live-osaka-fork",
            "--artifact-json",
            str(art_path),
            "--curve-venues-json",
            str(cv_path),
            "--sizes-eth",
            "1,5,10,24,28,40",
            "--anvil-mode",
            "host",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        live_runner=_fake_runner,
    )
    assert rc == 0
    assert captured["artifact_json"] == art_path
    assert captured["sizes_eth"] == (1, 5, 10, 24, 28, 40)
    assert captured["anvil_mode"] == "host"
    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert mod.verify_reth_curve_monolithic_anvil_drill_report(written) is True
    assert out_md.is_file()


def test_cli_refuses_overwrite_symlink_aliasing_and_bad_inputs(tmp_path: Path) -> None:
    fixture_path = _write_json(tmp_path.joinpath("fixture.json"), _make_raw_fixture_doc())

    # 1. Existing output file refused.
    existing = tmp_path.joinpath("existing.json")
    existing.write_text("keep", encoding="utf-8")
    assert (
        cli.main(["--offline-fixture-json", str(fixture_path), "--output-json", str(existing)]) == 2
    )
    assert existing.read_text(encoding="utf-8") == "keep"

    # 2. Symlink target refused.
    sym_target = tmp_path.joinpath("real.json")
    sym_out = tmp_path.joinpath("sym_out.json")
    os.symlink(sym_target, sym_out)
    assert (
        cli.main(["--offline-fixture-json", str(fixture_path), "--output-json", str(sym_out)]) == 2
    )
    assert not sym_target.exists()

    # 3. Symlink parent directory refused.
    real_dir = tmp_path.joinpath("real_dir")
    real_dir.mkdir()
    sym_dir = tmp_path.joinpath("sym_dir")
    os.symlink(real_dir, sym_dir)
    assert (
        cli.main(
            [
                "--offline-fixture-json",
                str(fixture_path),
                "--output-json",
                str(sym_dir.joinpath("out.json")),
            ]
        )
        == 2
    )
    assert not real_dir.joinpath("out.json").exists()

    # 4. --output-json == --output-md aliasing refused.
    same_path = tmp_path.joinpath("same.json")
    assert (
        cli.main(
            [
                "--offline-fixture-json",
                str(fixture_path),
                "--output-json",
                str(same_path),
                "--output-md",
                str(same_path),
            ]
        )
        == 2
    )
    assert not same_path.exists()

    # 5. --output-json aliasing input fixture refused.
    assert (
        cli.main(["--offline-fixture-json", str(fixture_path), "--output-json", str(fixture_path)])
        == 2
    )

    # 6. Tampered --existing-disjoint-eval-json refused without writing output.
    bad_disjoint = _make_verified_disjoint_eval_report()
    bad_disjoint["release_permitted"] = True
    bad_disjoint_path = _write_json(tmp_path.joinpath("bad_disjoint.json"), bad_disjoint)
    never_out = tmp_path.joinpath("never.json")
    assert (
        cli.main(
            [
                "--offline-fixture-json",
                str(fixture_path),
                "--existing-disjoint-eval-json",
                str(bad_disjoint_path),
                "--output-json",
                str(never_out),
            ]
        )
        == 2
    )
    assert not never_out.exists()

    # 7. Over-EIP-170 artifact rejected by load_verified_executor_artifact.
    bad_art = _write_json(
        tmp_path.joinpath("oversize.json"),
        _make_foundry_artifact_doc(runtime_bytes=b"\x00" * (mod.EIP170_LIMIT_BYTES + 1)),
    )
    with pytest.raises(ValueError, match="EIP-170"):
        cli.load_verified_executor_artifact(bad_art)


def test_ast_code_standards_zero_future_assert_float_div_and_secrets() -> None:
    """Enforce Python 3.15 standards, 0-float, 0-assert, 0-div, and network isolation via AST."""
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath(
        "src", "oasis_agent", "fastpath", "reth_curve_monolithic_anvil_drill.py"
    )
    cli_path = root.joinpath("scripts", "run_reth_curve_monolithic_anvil_drill.py")
    test_path = Path(__file__).resolve()

    banned_src_net = frozenset({"httpx", "requests", "urllib", "socket", "web3", "aiohttp"})
    banned_everywhere = frozenset({"subprocess", "eth_account"})

    # 1. Zero future imports in all 3 new files.
    for path in (src_path, cli_path, test_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"

    # 2. Zero assert, zero float literals/calls, zero true-div (/), zero subprocess/keys in src+cli.
    for path in (src_path, cli_path):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"banned assert in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), (
                f"banned true-division '/' in {path}:{node.lineno}"
            )
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"banned float literal in {path}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"banned float() call in {path}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in banned_everywhere, f"banned import {top} in {path}"
                    if path == src_path:
                        assert top not in banned_src_net, f"banned net import {top} in {path}"
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in banned_everywhere, f"banned import {top} in {path}"
                if path == src_path:
                    assert top not in banned_src_net, f"banned net import {top} in {path}"
        assert "dotenv" not in source.lower()
        assert "private_key" not in source.lower()
