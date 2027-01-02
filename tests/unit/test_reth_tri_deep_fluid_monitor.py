"""Deterministic unit tests for Wave 65 Track 1 Multi-Block Tri-Deep Fluid Monitor."""

import ast
import copy
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath import reth_fluid_wsteth_probe as fluid_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_disjoint as eval_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_monitor as mon_mod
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
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import analyze_reth_tri_deep_fluid_disjoint as eval_cli
from scripts import run_reth_tri_deep_fluid_monitor as mon_cli

WAD = 10**18
GWEI = 10**9

BLOCK_W64 = 26_761_807
BLOCK_HEAD = 26_762_020
BLOCK_TIMESTAMP = 1_798_855_000
BLOCK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH/rETH
STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH/wstETH
FLUID_CENTER_PRICE_1E27 = STETH_PER_TOKEN_WAD * 10**9

LIVE_WITHDRAWABLE_WSTETH_WEI = 5_740_140_000_000_000_000_000
LIVE_WITHDRAWABLE_ETH_WEI = 3_270_860_000_000_000_000_000
LIVE_BORROWABLE_WSTETH_WEI = 4_199_660_000_000_000_000_000
LIVE_BORROWABLE_ETH_WEI = 3_107_310_000_000_000_000_000

FAST_SURGES = (56 * WAD, 112 * WAD)
FAST_BASE_FEES = (BLOCK_BASE_FEE_WEI,)


def _block_hash(tag: int) -> str:
    return f"0x{tag:064x}"


def _parent_hash(tag: int) -> str:
    return f"0x{(tag + 10_000):064x}"


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _addr_word(addr: str) -> bytes:
    return b"\x00" * 12 + bytes.fromhex(addr[2:])


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    block_number: int,
    block_hash: str,
    exchange_rate_wad: int = RETH_RATE_WAD,
    ekubo_liquidity: int = 22_000 * WAD,
    ekubo_tick: int = -153_471,
) -> dict[str, Any]:
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000
    l1 = (ekubo_liquidity * 3) // 4
    l2 = ekubo_liquidity // 2
    l3 = ekubo_liquidity // 4
    ekubo_deltas = [
        {"tick": active_lower - 3_000, "liquidity_net": str(l3)},
        {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
        {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
        {"tick": active_lower, "liquidity_net": str(ekubo_liquidity - l1)},
    ]
    doc: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": block_number,
            "block_hash": block_hash,
            "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1165900000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ekubo_liquidity),
                "orientation": "eth_reth",
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "spot_rate_wad": "1165300000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ekubo_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ekubo_deltas},
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    block_number: int,
    block_hash: str,
    ek_liq: int = 400_000 * WAD,
    ek_tick: int = -216_750,
    ek_lower_tick_spans: int = 12,
    v4_liq: int = 15_000 * WAD,
    v4_tick: int = 595,
) -> dict[str, Any]:
    ek_raw = _encode_ekubo_raw_mid(ek_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_active_lower = (ek_tick // 100) * 100
    ek_state: dict[str, Any] = {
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
        "sqrt_ratio_raw": str(ek_raw),
        "fixed_sqrt_ratio_x128": str(ek_fixed),
        "tick": ek_tick,
        "liquidity": str(ek_liq),
        "usable": True,
        "status": "ok",
    }
    ek_ticks: list[dict[str, Any]] = []
    for span_idx in range(ek_lower_tick_spans):
        t_val = ek_active_lower - span_idx * 100
        is_last = span_idx == ek_lower_tick_spans - 1
        ek_ticks.append(
            {
                "tick": t_val,
                "liquidity_net": ek_liq if is_last else 0,
                "initialized": True,
            }
        )

    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, 0, zero_for_one=True
    )
    v4_primary: dict[str, Any] = {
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
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": str((sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2),
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    v4_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
        TickLiquidityDelta(tick=v4_tick - 10, liquidity_net=v4_l1 - v4_l2),
        TickLiquidityDelta(tick=v4_tick - 120, liquidity_net=v4_l2),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pool=v4_primary,
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=v4_ticks,
        block_number=block_number,
        block_hash=block_hash,
    )


def _make_raw_curve_snapshot(
    *,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    crypto_reth_reserve_wei: int = 47_340_000_000_000_000_000,
    crypto_quotes: dict[int, int | None] | None = None,
) -> dict[str, Any]:
    size_ladder = curve_mod.DEFAULT_SIZE_LADDER_ETH
    used_crypto_quotes: dict[int, int | None] = (
        {
            1: 866_000_000_000_000_000,
            5: 4_326_000_000_000_000_000,
            10: 8_645_000_000_000_000_000,
            24: 20_710_000_000_000_000_000,
            28: 24_080_000_000_000_000_000,
            56: None,
        }
        if crypto_quotes is None
        else crypto_quotes
    )
    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {1: 847_500_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {1: 847_600_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_wsteth_reth_crypto": (
            24_820_000_000_000_000_000,
            crypto_reth_reserve_wei,
            6_890_000,
            used_crypto_quotes,
        ),
    }
    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        b0, b1, fee_r, qmap = defaults_by_key[spec.pool_key]
        qd: dict[str, dict[str, Any]] = {}
        for sz in size_ladder:
            in_w = (
                sz * WAD
                if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH
                else curve_mod.compute_wsteth_input_wei(sz, STETH_PER_TOKEN_WAD)
            )
            out_w = qmap.get(sz)
            qd[str(sz)] = (
                {
                    "input_amount_wei": str(in_w),
                    "quotable": True,
                    "reth_out_wei": str(out_w),
                    "quote_unavailable_reason": None,
                }
                if out_w is not None
                else {
                    "input_amount_wei": str(in_w),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            )
        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(b0),
            "balance1_wei": str(b1),
            "fee_raw": str(fee_r),
            "quotes_by_size_eth": qd,
        }
    return {
        "chain_id": curve_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(RETH_RATE_WAD),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
        "size_ladder_eth": list(size_ladder),
        "pools": pools,
    }


def _build_fluid_resolver_27_words(
    *,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
) -> bytes:
    words: list[bytes] = [
        _addr_word(fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS),
        _addr_word(fluid_mod.WSTETH_ADDRESS),
        _addr_word(fluid_mod.ETH_SENTINEL_ADDRESS),
        _u256_word(100),
        _u256_word(FLUID_CENTER_PRICE_1E27),
        _u256_word(8_120_000_000_000_000),
        _u256_word(4_950_000_000_000_000),
        _u256_word(65_000_000_000_000_000),
        _u256_word(81_480_000_000_000_000),
        _u256_word(3_400_000_000_000_000),
        _u256_word(4_210_000_000_000_000),
        _u256_word(5_110_000_000_000_000),
        _u256_word(3_890_000_000_000_000),
        _u256_word(42_000_000_000_000_000),
        _u256_word(52_650_000_000_000_000),
        _u256_word(withdrawable_token0_avail),
        _u256_word(withdrawable_token0_avail * 2),
        _u256_word(3_600),
        _u256_word(LIVE_WITHDRAWABLE_ETH_WEI),
        _u256_word(LIVE_WITHDRAWABLE_ETH_WEI * 2),
        _u256_word(3_600),
        _u256_word(borrowable_token0_avail),
        _u256_word(borrowable_token0_avail * 2),
        _u256_word(3_600),
        _u256_word(LIVE_BORROWABLE_ETH_WEI),
        _u256_word(LIVE_BORROWABLE_ETH_WEI * 2),
        _u256_word(3_600),
    ]
    return b"".join(words)


def _make_raw_fluid_snapshot(
    *,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
    rate_scale_bps: int = 9_999,
) -> dict[str, Any]:
    decoded = fluid_mod.decode_fluid_pool_reserves_adjusted(
        _build_fluid_resolver_27_words(
            withdrawable_token0_avail=withdrawable_token0_avail,
            borrowable_token0_avail=borrowable_token0_avail,
        )
    )
    base_1eth = (WAD * WAD // STETH_PER_TOKEN_WAD) * rate_scale_bps // 10_000
    quotes: dict[str, dict[str, Any]] = {}
    for sz in fluid_mod.DEFAULT_SIZE_LADDER_ETH:
        out_w = (sz * base_1eth * (10_000_000 - sz // 4)) // 10_000_000
        quotes[str(sz)] = {
            "input_amount_wei": str(sz * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str(out_w),
            "quote_unavailable_reason": None,
            "revert_selector": fluid_mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }
    return {
        "chain_id": fluid_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
        "size_ladder_eth": list(fluid_mod.DEFAULT_SIZE_LADDER_ETH),
        "fluid_pool": decoded,
        "quotes_by_size_eth": quotes,
    }


def _make_eval_report(
    *,
    block_number: int,
    block_hash: str | None = None,
    same_block: bool = True,
    cross_block_drift: int = 3,
    capture_mode: str = eval_mod.CAPTURE_MODE_OFFLINE,
    ek_liq: int = 400_000 * WAD,
    ek_lower_tick_spans: int = 12,
    fluid_withdrawable_wsteth_wei: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    fluid_borrowable_wsteth_wei: int = LIVE_BORROWABLE_WSTETH_WEI,
    fluid_rate_scale_bps: int = 9_999,
    curve_reth_reserve_wei: int = 47_340_000_000_000_000_000,
    min_net_gain_wei_threshold: int = eval_mod.DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    min_fluid_gain_over_c_wei: int = eval_mod.DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI,
    eip170_executor_remaining_bytes: int = eval_mod.EIP170_EXECUTOR_REMAINING_BYTES,
    surge_deposits_eth_wei: tuple[int, ...] = FAST_SURGES,
    base_fees_wei: tuple[int, ...] = FAST_BASE_FEES,
) -> dict[str, Any]:
    """Generate a genuine verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` report."""
    b_hash = _block_hash(block_number) if block_hash is None else block_hash
    p_hash = _parent_hash(block_number)
    cl = _make_cl_probe(block_number=block_number, block_hash=b_hash)
    ws = _make_wsteth_pools_snapshot(
        block_number=block_number,
        block_hash=b_hash,
        ek_liq=ek_liq,
        ek_lower_tick_spans=ek_lower_tick_spans,
    )
    cv_blk = block_number if same_block else block_number + cross_block_drift
    cv_hash = b_hash if same_block else _block_hash(cv_blk + 500_000)
    cv_parent = p_hash if same_block else _parent_hash(cv_blk + 500_000)
    cv_snap = _make_raw_curve_snapshot(
        block_number=cv_blk,
        block_hash=cv_hash,
        parent_hash=cv_parent,
        crypto_reth_reserve_wei=curve_reth_reserve_wei,
    )
    cv = curve_mod.build_reth_curve_venues_probe_report(
        snapshot=cv_snap,
        capture_mode=curve_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
        optional_cl_probe=cl,
        optional_wsteth_pools=ws,
    )
    fl_blk = block_number if same_block else block_number + cross_block_drift + 1
    fl_hash = b_hash if same_block else _block_hash(fl_blk + 700_000)
    fl_parent = p_hash if same_block else _parent_hash(fl_blk + 700_000)
    fl_snap = _make_raw_fluid_snapshot(
        block_number=fl_blk,
        block_hash=fl_hash,
        parent_hash=fl_parent,
        withdrawable_token0_avail=fluid_withdrawable_wsteth_wei,
        borrowable_token0_avail=fluid_borrowable_wsteth_wei,
        rate_scale_bps=fluid_rate_scale_bps,
    )
    fl = fluid_mod.build_reth_fluid_wsteth_probe_report(
        snapshot=fl_snap,
        optional_wsteth_pools=ws,
        capture_mode=fluid_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
    )

    is_live = capture_mode == eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK
    report = eval_mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        capture_mode=capture_mode,
        rpc_requests_used=(14 if is_live else 0),
        rpc_url_redacted=("https://ethereum-rpc.publicnode.com" if is_live else None),
        pinned_block_number=(block_number if is_live else None),
        pinned_block_hash=(b_hash if is_live else None),
        surge_deposits_eth_wei=surge_deposits_eth_wei,
        base_fees_wei=base_fees_wei,
        split_grid_steps=16,
        min_net_gain_wei_threshold=min_net_gain_wei_threshold,
        min_fluid_gain_over_c_wei=min_fluid_gain_over_c_wei,
        eip170_executor_remaining_bytes=eip170_executor_remaining_bytes,
    )
    assert eval_mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    return report


def _make_companion_eval(
    block_number: int,
    *,
    same_block: bool = True,
    capture_mode: str = eval_mod.CAPTURE_MODE_OFFLINE,
    ek_liq: int = 45_000 * WAD,
    ek_lower_tick_spans: int = 4,
    eip170_executor_remaining_bytes: int = eval_mod.EIP170_EXECUTOR_REMAINING_BYTES,
) -> dict[str, Any]:
    """Shallow Ekubo ETH/wstETH hitting tick cap -> Fluid Companion-Tx3 justified."""
    rep = _make_eval_report(
        block_number=block_number,
        same_block=same_block,
        capture_mode=capture_mode,
        ek_liq=ek_liq,
        ek_lower_tick_spans=ek_lower_tick_spans,
        eip170_executor_remaining_bytes=eip170_executor_remaining_bytes,
    )
    expected_v = (
        eval_mod.ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED
        if eip170_executor_remaining_bytes >= 3_124
        else eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    assert rep["summary"]["eip170_architecture_verdict"] == expected_v
    assert rep["capacity_diagnostics"]["ekubo_eth_wsteth_hit_tick_cap"] is True
    return rep


def _make_monolithic_curve_eval(
    block_number: int,
    *,
    same_block: bool = True,
    capture_mode: str = eval_mod.CAPTURE_MODE_OFFLINE,
    ek_liq: int = 400_000 * WAD,
    ek_lower_tick_spans: int = 12,
    fluid_withdrawable_wsteth_wei: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    curve_reth_reserve_wei: int = 47_340_000_000_000_000_000,
) -> dict[str, Any]:
    """Deep Ekubo ETH/wstETH (Wave 64 style) -> monolithic_curve_only_without_fluid."""
    rep = _make_eval_report(
        block_number=block_number,
        same_block=same_block,
        capture_mode=capture_mode,
        ek_liq=ek_liq,
        ek_lower_tick_spans=ek_lower_tick_spans,
        fluid_withdrawable_wsteth_wei=fluid_withdrawable_wsteth_wei,
        fluid_rate_scale_bps=9_850,
        curve_reth_reserve_wei=curve_reth_reserve_wei,
    )
    assert (
        rep["summary"]["eip170_architecture_verdict"]
        == eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
    )
    assert rep["capacity_diagnostics"]["ekubo_eth_wsteth_hit_tick_cap"] is False
    return rep


def _make_keep_incumbent_eval(
    block_number: int,
    *,
    same_block: bool = True,
    capture_mode: str = eval_mod.CAPTURE_MODE_OFFLINE,
) -> dict[str, Any]:
    """High gain threshold -> keep_dual_deep_2tx_only."""
    rep = _make_eval_report(
        block_number=block_number,
        same_block=same_block,
        capture_mode=capture_mode,
        min_net_gain_wei_threshold=10 * WAD,
    )
    assert (
        rep["summary"]["eip170_architecture_verdict"]
        == eval_mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )
    return rep


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    return mon_mod.seal_reth_tri_deep_fluid_monitor_report(doc)


def _mock_header_response(
    *,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    rpc_id: int = 1,
) -> tuple[int, bytes]:
    return 200, canonical_json(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "number": hex(block_number),
                "hash": block_hash,
                "parentHash": parent_hash,
                "timestamp": hex(BLOCK_TIMESTAMP),
                "baseFeePerGas": hex(BLOCK_BASE_FEE_WEI),
            },
        }
    )


def _install_multiblock_live_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    block_configs: dict[int, dict[str, Any]],
    recorded_stages: list[tuple[str, int]],
) -> None:
    """Mock all 4 same-block capture stages per block while routing RPCs through master budget."""

    def _fake_cl(out_path: Path, **kwargs: Any) -> dict[str, Any]:
        blk = int(kwargs["block"])
        recorded_stages.append(("cl", blk))
        post_fn = kwargs["http_post"]
        for _ in range(4):
            post_fn(kwargs["rpc_url"], b'{"mock":"cl"}')
        cfg = block_configs[blk]
        doc = _make_cl_probe(block_number=blk, block_hash=cfg["cl_hash"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(canonical_json(doc))
        return doc

    def _fake_ws(**kwargs: Any) -> dict[str, Any]:
        blk = int(kwargs["block"])
        recorded_stages.append(("ws", blk))
        post_fn = kwargs["http_post"]
        for _ in range(4):
            post_fn(kwargs["rpc_url"], b'{"mock":"ws"}')
        cfg = block_configs[blk]
        return _make_wsteth_pools_snapshot(
            block_number=blk,
            block_hash=cfg["ws_hash"],
            ek_liq=cfg["ek_liq"],
            ek_lower_tick_spans=cfg["ek_spans"],
        )

    def _fake_curve(**kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        blk = int(kwargs["block_number"])
        recorded_stages.append(("curve", blk))
        post_fn = kwargs["http_post"]
        for _ in range(3):
            post_fn(kwargs["rpc_url"], b'{"mock":"curve"}')
        cfg = block_configs[blk]
        snap = _make_raw_curve_snapshot(
            block_number=blk,
            block_hash=cfg["curve_hash"],
            parent_hash=cfg["parent_hash"],
        )
        ev = [
            {
                "id": 1,
                "stage": "header",
                "method": "eth_getBlockByNumber",
                "status_code": 200,
                "request_sha256": sha256_hex(f"c1-{blk}".encode()),
                "response_sha256": sha256_hex(f"r1-{blk}".encode()),
            },
            {
                "id": 2,
                "stage": "multicall3_batch1_rates_and_pools",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(f"c2-{blk}".encode()),
                "response_sha256": sha256_hex(f"r2-{blk}".encode()),
            },
            {
                "id": 3,
                "stage": "multicall3_batch2_get_dy_ladder",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(f"c3-{blk}".encode()),
                "response_sha256": sha256_hex(f"r3-{blk}".encode()),
            },
        ]
        return snap, ev, "https://ethereum-rpc.publicnode.com"

    def _fake_fluid(**kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        blk = int(kwargs["block_number"])
        recorded_stages.append(("fluid", blk))
        post_fn = kwargs["http_post"]
        for _ in range(2):
            post_fn(kwargs["rpc_url"], b'{"mock":"fluid"}')
        cfg = block_configs[blk]
        snap = _make_raw_fluid_snapshot(
            block_number=blk,
            block_hash=cfg["fluid_hash"],
            parent_hash=cfg["parent_hash"],
            rate_scale_bps=int(cfg.get("fluid_rate_scale_bps", 9_999)),
        )
        ev = [
            {
                "id": 1,
                "stage": "header",
                "method": "eth_getBlockByNumber",
                "status_code": 200,
                "request_sha256": sha256_hex(f"f1-{blk}".encode()),
                "response_sha256": sha256_hex(f"fr1-{blk}".encode()),
            },
            {
                "id": 2,
                "stage": "multicall3_single_batch_fluid_wsteth",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(f"f2-{blk}".encode()),
                "response_sha256": sha256_hex(f"fr2-{blk}".encode()),
            },
        ]
        return snap, ev, "https://ethereum-rpc.publicnode.com"

    monkeypatch.setattr(eval_cli, "run_tick_bitmap_probe", _fake_cl)
    monkeypatch.setattr(eval_cli, "probe_wsteth_pools_snapshot", _fake_ws)
    monkeypatch.setattr(eval_cli, "probe_live_curve_venues_snapshot", _fake_curve)
    monkeypatch.setattr(eval_cli, "probe_live_fluid_wsteth_snapshot", _fake_fluid)


# ---------------------------------------------------------------------------
# Group 1: Pure-Integer Statistics & Recommendation Decision Engine
# ---------------------------------------------------------------------------


def test_integer_lower_median_odd_even_and_signed() -> None:
    assert mon_mod.integer_lower_median([42]) == 42
    # Even length -> strictly LOWER median (s[0], NOT average and NOT upper).
    assert mon_mod.integer_lower_median([100, 10]) == 10
    assert mon_mod.integer_lower_median([30, 10, 20]) == 20
    assert mon_mod.integer_lower_median([40, 10, 30, 20]) == 20
    assert mon_mod.integer_lower_median([-50, -10, 0, 100]) == -10
    assert mon_mod.integer_lower_median([5, 1, 4, 2, 3]) == 3


def test_integer_lower_median_and_rate_bps_reject_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        mon_mod.integer_lower_median([])
    with pytest.raises(ValueError, match="strict int"):
        mon_mod.integer_lower_median([1, True])
    with pytest.raises(ValueError, match="strict int"):
        mon_mod.integer_lower_median([1, 2.5])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="non-empty"):
        mon_mod.compute_int_min_median_max([])
    assert mon_mod.compute_rate_bps(0, 3) == 0
    assert mon_mod.compute_rate_bps(1, 3) == 3_333
    assert mon_mod.compute_rate_bps(2, 3) == 6_666
    assert mon_mod.compute_rate_bps(3, 3) == 10_000
    with pytest.raises(ValueError, match="total"):
        mon_mod.compute_rate_bps(0, 0)
    with pytest.raises(ValueError, match="count"):
        mon_mod.compute_rate_bps(4, 3)


def test_rolling_recommendation_all_four_branches_and_boundaries() -> None:
    # 1. Insufficient same-block samples (< 3 default).
    assert (
        mon_mod.compute_rolling_architecture_recommendation(
            same_block_sample_count=2,
            same_block_companion_verdict_rate_bps=10_000,
            same_block_monolithic_curve_only_rate_bps=0,
            same_block_ekubo_hit_tick_cap_rate_bps=10_000,
        )
        == mon_mod.REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW
    )
    # 2a. Prioritize Companion-Tx3 by companion majority (>= 5000 bps).
    assert (
        mon_mod.compute_rolling_architecture_recommendation(
            same_block_sample_count=4,
            same_block_companion_verdict_rate_bps=5_000,
            same_block_monolithic_curve_only_rate_bps=5_000,
            same_block_ekubo_hit_tick_cap_rate_bps=0,
        )
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    # 2b. Prioritize Companion-Tx3 by Ekubo tick-cap cliff (>= 3000 bps even at 0 companion rate).
    assert (
        mon_mod.compute_rolling_architecture_recommendation(
            same_block_sample_count=3,
            same_block_companion_verdict_rate_bps=0,
            same_block_monolithic_curve_only_rate_bps=10_000,
            same_block_ekubo_hit_tick_cap_rate_bps=3_000,
        )
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    # 3. Prioritize monolithic curve-only when curve + companion >= 5000 and below companion/cliff.
    assert (
        mon_mod.compute_rolling_architecture_recommendation(
            same_block_sample_count=4,
            same_block_companion_verdict_rate_bps=2_500,
            same_block_monolithic_curve_only_rate_bps=2_500,
            same_block_ekubo_hit_tick_cap_rate_bps=2_999,
        )
        == mon_mod.REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    )
    # 4. Hold dual-deep 2-tx incumbent otherwise.
    assert (
        mon_mod.compute_rolling_architecture_recommendation(
            same_block_sample_count=3,
            same_block_companion_verdict_rate_bps=0,
            same_block_monolithic_curve_only_rate_bps=3_333,
            same_block_ekubo_hit_tick_cap_rate_bps=0,
        )
        == mon_mod.REC_HOLD_DUAL_DEEP_2TX_INCUMBENT
    )


# ---------------------------------------------------------------------------
# Group 2: Multi-Block Composition, Ordering, Deduplication & Regimes
# ---------------------------------------------------------------------------


def test_offline_three_block_chronological_sort_and_exact_distributions() -> None:
    r_high = _make_monolithic_curve_eval(
        26_761_850,
        ek_liq=420_000 * WAD,
        fluid_withdrawable_wsteth_wei=6_000 * WAD,
        curve_reth_reserve_wei=50 * WAD,
    )
    r_low = _make_companion_eval(26_761_807)
    r_mid = _make_monolithic_curve_eval(
        26_761_825,
        ek_liq=380_000 * WAD,
        fluid_withdrawable_wsteth_wei=5_500 * WAD,
        curve_reth_reserve_wei=45 * WAD,
    )

    # Pass intentionally out-of-order: [high, low, mid] -> sorted [low, mid, high].
    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r_high, r_low, r_mid])
    _assert_no_floats(monitor)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True

    assert monitor["schema"] == mon_mod.TRI_DEEP_FLUID_MONITOR_SCHEMA
    assert monitor["shadow_only"] is True
    assert monitor["observation_only"] is True
    assert monitor["rpc_cost_usd_micros"] == 0
    assert monitor["execution_eligible"] is False
    assert monitor["release_permitted"] is False
    assert monitor["promotion_evaluated"] is False
    assert monitor["counts_toward_direct_5bps_gate"] is False

    blocks = [row["block_number"] for row in monitor["per_block_samples"]]
    assert blocks == [26_761_807, 26_761_825, 26_761_850]

    win = monitor["window_summary"]
    assert win["sample_count"] == 3
    assert win["same_block_sample_count"] == 3
    assert win["cross_block_sample_count"] == 0
    assert win["same_block_rate_bps"] == 10_000
    assert win["first_block_number"] == 26_761_807
    assert win["last_block_number"] == 26_761_850
    assert win["block_span"] == 43
    assert win["strictly_increasing_blocks"] is True
    assert win["max_observed_block_drift"] == 0

    # 1 of 3 samples hit Ekubo tick cap (3333 bps >= 3000 bps cliff threshold) -> Companion-Tx3!
    dist = monitor["depth_and_regime_distributions"]
    assert dist["ekubo_hit_tick_cap_count"] == 1
    assert dist["ekubo_hit_tick_cap_rate_bps"] == 3_333
    assert int(dist["ekubo_eth_wsteth_capacity_min_wsteth_wei"], 10) < int(
        dist["ekubo_eth_wsteth_capacity_median_wsteth_wei"], 10
    )
    assert int(dist["ekubo_eth_wsteth_capacity_median_wsteth_wei"], 10) <= int(
        dist["ekubo_eth_wsteth_capacity_max_wsteth_wei"], 10
    )
    assert dist["curve_reth_reserve_min_wei"] == str(45 * WAD)
    assert dist["curve_reth_reserve_median_wei"] == str(47_340_000_000_000_000_000)
    assert dist["curve_reth_reserve_max_wei"] == str(50 * WAD)
    assert dist["fluid_available_min_wsteth_wei"] == str(5_500 * WAD + LIVE_BORROWABLE_WSTETH_WEI)
    assert dist["fluid_available_max_wsteth_wei"] == str(6_000 * WAD + LIVE_BORROWABLE_WSTETH_WEI)

    dec = monitor["rolling_architecture_decision"]
    assert (
        dec["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    assert dec["triggered_by_companion_majority"] is False
    assert dec["triggered_by_ekubo_tick_cap_cliff"] is True
    assert dec["triggered_by_monolithic_curve_majority"] is False


def test_recommendation_insufficient_samples_when_cross_block_present() -> None:
    # 2 same-block + 1 cross-block = 3 total, but only 2 same-block (< 3 default!).
    r1 = _make_companion_eval(26_761_801, same_block=True)
    r2 = _make_companion_eval(26_761_802, same_block=True)
    r3 = _make_companion_eval(26_761_803, same_block=False)

    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r1, r2, r3])
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    assert monitor["window_summary"]["sample_count"] == 3
    assert monitor["window_summary"]["same_block_sample_count"] == 2
    assert monitor["window_summary"]["cross_block_sample_count"] == 1
    assert monitor["window_summary"]["same_block_rate_bps"] == 6_666
    assert monitor["safety_invariants"]["all_same_block_all_four"] is False
    assert (
        monitor["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW
    )


def test_cross_block_drifted_samples_excluded_from_rolling_recommendation() -> None:
    # 3 same-block monolithic curve-only + 2 cross-block companion tick-cap samples.
    sb1 = _make_monolithic_curve_eval(26_761_810, same_block=True)
    sb2 = _make_monolithic_curve_eval(26_761_820, same_block=True)
    sb3 = _make_monolithic_curve_eval(26_761_830, same_block=True)
    cb1 = _make_companion_eval(26_761_117, same_block=False)
    cb2 = _make_companion_eval(26_761_120, same_block=False)

    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([sb1, sb2, sb3, cb1, cb2])
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    assert monitor["verdict_breakdown"]["all_samples"]["ekubo_hit_tick_cap_rate_bps"] == 4_000
    assert monitor["verdict_breakdown"]["same_block_only"]["ekubo_hit_tick_cap_rate_bps"] == 0
    assert (
        monitor["verdict_breakdown"]["same_block_only"][
            "monolithic_curve_only_without_fluid_rate_bps"
        ]
        == 10_000
    )
    dec = monitor["rolling_architecture_decision"]
    assert dec["cross_block_samples_excluded_from_recommendation"] == 2
    assert (
        dec["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    )
    assert dec["triggered_by_monolithic_curve_majority"] is True


def test_recommendation_hold_dual_deep_2tx_incumbent_across_three_blocks() -> None:
    r1 = _make_keep_incumbent_eval(26_761_901)
    r2 = _make_keep_incumbent_eval(26_761_902)
    r3 = _make_monolithic_curve_eval(26_761_903)

    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r1, r2, r3])
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    vb = monitor["verdict_breakdown"]["same_block_only"]
    assert vb["keep_dual_deep_2tx_only_count"] == 2
    assert vb["keep_dual_deep_2tx_only_rate_bps"] == 6_666
    assert vb["monolithic_curve_only_without_fluid_count"] == 1
    assert vb["monolithic_curve_only_without_fluid_rate_bps"] == 3_333
    assert (
        monitor["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_HOLD_DUAL_DEEP_2TX_INCUMBENT
    )


def test_all_four_eip170_verdicts_tracked_in_verdict_breakdown() -> None:
    r_keep = _make_keep_incumbent_eval(26_761_910)
    r_mono = _make_monolithic_curve_eval(26_761_911)
    r_comp = _make_companion_eval(26_761_912)
    r_exp = _make_companion_eval(26_761_913, eip170_executor_remaining_bytes=4_096)

    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
        [r_keep, r_mono, r_comp, r_exp]
    )
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    vb = monitor["verdict_breakdown"]["all_samples"]
    assert vb["sample_count"] == 4
    assert vb["keep_dual_deep_2tx_only_count"] == 1
    assert vb["keep_dual_deep_2tx_only_rate_bps"] == 2_500
    assert vb["monolithic_curve_only_without_fluid_count"] == 1
    assert vb["monolithic_curve_only_without_fluid_rate_bps"] == 2_500
    assert vb["evaluate_companion_tx3_fluid_curve_executor_count"] == 1
    assert vb["evaluate_companion_tx3_fluid_curve_executor_rate_bps"] == 2_500
    assert vb["evaluate_monolithic_if_margin_expanded_count"] == 1
    assert vb["evaluate_monolithic_if_margin_expanded_rate_bps"] == 2_500
    # 2/4 blocks hit tick cap (5000 bps >= 3000) -> Companion-Tx3!
    assert (
        monitor["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )


def test_offline_allows_distinct_block_hashes_at_same_height_but_live_rejects() -> None:
    r_a = _make_eval_report(block_number=26_761_950, block_hash=_block_hash(1))
    r_b = _make_eval_report(block_number=26_761_950, block_hash=_block_hash(2))
    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r_b, r_a])
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    assert monitor["window_summary"]["strictly_increasing_blocks"] is False
    assert [s["block_hash"] for s in monitor["per_block_samples"]] == [
        _block_hash(1),
        _block_hash(2),
    ]

    # In live_multi_block mode, duplicate block_number is strictly rejected even with diff hash.
    r_la = _make_eval_report(
        block_number=26_761_950,
        block_hash=_block_hash(1),
        capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK,
    )
    r_lb = _make_eval_report(
        block_number=26_761_950,
        block_hash=_block_hash(2),
        capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK,
    )
    with pytest.raises(ValueError, match="duplicate live-sampled block_number"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
            [r_la, r_lb],
            monitor_capture_mode=mon_mod.MONITOR_CAPTURE_MODE_LIVE,
            monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            head_query_requests_used=1,
        )


def test_aggregator_rejects_duplicates_tampered_and_bad_bounds() -> None:
    r1 = _make_monolithic_curve_eval(26_761_960)
    # Empty rejected.
    with pytest.raises(ValueError, match="eval_reports count"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([])
    # > 64 rejected.
    with pytest.raises(ValueError, match="eval_reports count"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r1] * 65)
    # Duplicate report_sha256 rejected.
    with pytest.raises(ValueError, match="duplicate report_sha256"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r1, copy.deepcopy(r1)])
    # Duplicate (cl_probe_block_number, cl_probe_block_hash) with different report_sha256 rejected.
    r1_diff_grid = _make_eval_report(
        block_number=26_761_960,
        surge_deposits_eth_wei=(112 * WAD,),
    )
    assert r1_diff_grid["report_sha256"] != r1["report_sha256"]
    with pytest.raises(ValueError, match="duplicate \\(cl_probe_block_number"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([r1, r1_diff_grid])
    # Tampered eval report rejected fail-closed.
    bad = copy.deepcopy(r1)
    bad["rpc_cost_usd_micros"] = 1
    with pytest.raises(ValueError, match="failed fail-closed verification"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports([bad])
    # Live source with offline eval report rejected.
    with pytest.raises(ValueError, match="capture_mode='live_same_block'"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
            [r1],
            monitor_capture_mode=mon_mod.MONITOR_CAPTURE_MODE_LIVE,
            monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            head_query_requests_used=1,
        )
    # Offline mode with RPC URL rejected.
    with pytest.raises(ValueError, match="monitor_rpc_url_redacted must be None"):
        mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
            [r1],
            monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        )


def test_mixed_mode_composition_with_offsets_and_file_hashes() -> None:
    r_offline = _make_monolithic_curve_eval(BLOCK_W64)
    r_live_1 = _make_companion_eval(
        BLOCK_HEAD - 20, capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK
    )
    r_live_2 = _make_monolithic_curve_eval(
        BLOCK_HEAD, capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK
    )
    fshas = [sha256_hex(b"f0"), sha256_hex(b"f1"), sha256_hex(b"f2")]
    monitor = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
        [r_live_2, r_offline, r_live_1],
        eval_file_sha256s=[fshas[2], fshas[0], fshas[1]],
        sample_sources=[
            mon_mod.SAMPLE_SOURCE_LIVE,
            mon_mod.SAMPLE_SOURCE_OFFLINE,
            mon_mod.SAMPLE_SOURCE_LIVE,
        ],
        monitor_capture_mode=mon_mod.MONITOR_CAPTURE_MODE_MIXED,
        monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        head_query_requests_used=1,
        live_sample_offsets=[0, 20],
        live_head_block_number=BLOCK_HEAD,
    )
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(monitor) is True
    assert monitor["provenance"]["monitor_capture_mode"] == mon_mod.MONITOR_CAPTURE_MODE_MIXED
    assert monitor["provenance"]["existing_eval_count"] == 1
    assert monitor["provenance"]["live_captured_eval_count"] == 2
    assert monitor["provenance"]["head_query_requests_used"] == 1
    assert monitor["provenance"]["live_capture_requests_used"] == 28
    assert monitor["provenance"]["total_monitor_rpc_requests_used"] == 29
    assert monitor["parameters"]["live_sample_offsets"] == [20, 0]
    assert monitor["parameters"]["live_head_block_number"] == BLOCK_HEAD
    assert monitor["provenance"]["source_eval_file_sha256s"] == fshas


# ---------------------------------------------------------------------------
# Group 3: 40-Case Fail-Closed Tamper Matrix (Raw + Re-Sealed)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def _baseline_mixed_monitor() -> dict[str, Any]:
    r0 = _make_monolithic_curve_eval(BLOCK_W64)
    r1 = _make_companion_eval(BLOCK_HEAD - 20, capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK)
    r2 = _make_monolithic_curve_eval(BLOCK_HEAD, capture_mode=eval_mod.CAPTURE_MODE_LIVE_SAME_BLOCK)
    rep = mon_mod.aggregate_reth_tri_deep_fluid_disjoint_reports(
        [r0, r1, r2],
        eval_file_sha256s=[sha256_hex(b"a"), sha256_hex(b"b"), sha256_hex(b"c")],
        sample_sources=[
            mon_mod.SAMPLE_SOURCE_OFFLINE,
            mon_mod.SAMPLE_SOURCE_LIVE,
            mon_mod.SAMPLE_SOURCE_LIVE,
        ],
        monitor_capture_mode=mon_mod.MONITOR_CAPTURE_MODE_MIXED,
        monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        head_query_requests_used=1,
        live_sample_offsets=[20, 0],
        live_head_block_number=BLOCK_HEAD,
    )
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(rep) is True
    return rep


def _apply_tamper(doc: dict[str, Any], case: str) -> dict[str, Any]:
    d = copy.deepcopy(doc)
    if case == "raw_unresealed_window_span":
        d["window_summary"]["block_span"] += 1
        return d  # Deliberately NOT re-sealed.

    if case == "wrong_schema":
        d["schema"] = "oasis.reth-tri-deep-fluid-disjoint-monitor.v2"
    elif case == "wrong_disclaimer":
        d["disclaimer"] = "tampered disclaimer"
    elif case == "nonzero_rpc_cost_usd_micros":
        d["rpc_cost_usd_micros"] = 1
    elif case == "bool_rpc_cost_usd_micros":
        d["rpc_cost_usd_micros"] = False
    elif case == "shadow_only_false":
        d["shadow_only"] = False
    elif case == "observation_only_false":
        d["observation_only"] = False
    elif case == "execution_eligible_true":
        d["execution_eligible"] = True
    elif case == "release_permitted_true":
        d["release_permitted"] = True
    elif case == "promotion_evaluated_true":
        d["promotion_evaluated"] = True
    elif case == "counts_toward_direct_5bps_gate_true":
        d["counts_toward_direct_5bps_gate"] = True
    elif case == "nested_window_execution_eligible_true":
        d["window_summary"]["execution_eligible"] = True
    elif case == "nested_window_shadow_only_false":
        d["window_summary"]["shadow_only"] = False
    elif case == "extra_top_level_key":
        d["extra_key"] = 1
    elif case == "missing_top_level_key":
        del d["safety_invariants"]
    elif case == "wrong_chain_id":
        d["provenance"]["chain_id"] = 8453
    elif case == "tampered_monitor_binding_sha256":
        d["provenance"]["monitor_binding_sha256"] = "0" * 64
    elif case == "tampered_source_evals_digest_sha256":
        d["provenance"]["source_evals_digest_sha256"] = "f" * 64
    elif case == "tampered_median_formula":
        d["provenance"]["median_formula"] = "average"
    elif case == "tampered_rate_bps_formula":
        d["provenance"]["rate_bps_formula"] = "ceil"
    elif case == "wrong_capture_mode":
        d["provenance"]["monitor_capture_mode"] = mon_mod.MONITOR_CAPTURE_MODE_OFFLINE
    elif case == "http_rpc_url":
        d["provenance"]["monitor_rpc_url_redacted"] = "http://ethereum-rpc.publicnode.com"
    elif case == "rpc_url_with_query":
        d["provenance"]["monitor_rpc_url_redacted"] = "https://ethereum-rpc.publicnode.com?k=1"
    elif case == "tampered_total_monitor_rpcs":
        d["provenance"]["total_monitor_rpc_requests_used"] += 1
    elif case == "tampered_live_offsets_order":
        d["parameters"]["live_sample_offsets"] = [0, 20]
    elif case == "tampered_live_head_block":
        d["parameters"]["live_head_block_number"] += 1
    elif case == "live_offsets_without_head":
        d["parameters"]["live_head_block_number"] = None
    elif case == "unsorted_per_block_samples":
        d["per_block_samples"] = list(reversed(d["per_block_samples"]))
    elif case == "duplicate_sample_report_sha":
        d["per_block_samples"][2]["report_sha256"] = d["per_block_samples"][0]["report_sha256"]
    elif case == "duplicate_sample_block_binding":
        d["per_block_samples"][1]["block_number"] = d["per_block_samples"][0]["block_number"]
        d["per_block_samples"][1]["block_hash"] = d["per_block_samples"][0]["block_hash"]
    elif case == "sample_same_block_true_with_drift":
        d["per_block_samples"][0]["max_block_drift"] = 2
    elif case == "live_sample_with_cross_block_drift":
        d["per_block_samples"][1]["same_block_all_four"] = False
        d["per_block_samples"][1]["max_block_drift"] = 1
    elif case == "sample_zero_block_hash":
        d["per_block_samples"][0]["block_hash"] = "0x" + "0" * 64
    elif case == "sample_beats_c_cells_gt_total":
        d["per_block_samples"][1]["candidate_d_beats_c_cells"] = (
            d["per_block_samples"][1]["total_cells"] + 1
        )
    elif case == "sample_beats_c_cells_conflicts_sign":
        d["per_block_samples"][1]["candidate_d_beats_c_cells"] = 0
    elif case == "sample_invalid_verdict":
        d["per_block_samples"][0]["eip170_architecture_verdict"] = "bogus_verdict"
    elif case == "tampered_ekubo_median":
        d["depth_and_regime_distributions"]["ekubo_eth_wsteth_capacity_median_wsteth_wei"] = "1"
    elif case == "tampered_tick_cap_rate_bps":
        d["depth_and_regime_distributions"]["ekubo_hit_tick_cap_rate_bps"] = 9_999
    elif case == "tampered_verdict_breakdown_count":
        d["verdict_breakdown"]["all_samples"]["keep_dual_deep_2tx_only_count"] = 99
    elif case == "tampered_rolling_recommendation":
        d["rolling_architecture_decision"]["rolling_architecture_recommendation"] = (
            mon_mod.REC_HOLD_DUAL_DEEP_2TX_INCUMBENT
        )
    elif case == "tampered_triggered_flag":
        d["rolling_architecture_decision"]["triggered_by_ekubo_tick_cap_cliff"] = False
    elif case == "tampered_window_block_span":
        d["window_summary"]["block_span"] = 0
    elif case == "tampered_safety_invariant":
        d["safety_invariants"]["all_inputs_verified"] = False
    elif case == "tampered_source_file_sha_mismatch":
        d["provenance"]["source_eval_file_sha256s"][0] = "a" * 64
    elif case == "tampered_same_block_verdict_rate":
        d["verdict_breakdown"]["same_block_only"][
            "evaluate_companion_tx3_fluid_curve_executor_rate_bps"
        ] = 1_234
    else:
        raise AssertionError(f"unknown tamper case: {case}")
    return _reseal(d)


TAMPER_CASES: tuple[str, ...] = (
    "raw_unresealed_window_span",
    "wrong_schema",
    "wrong_disclaimer",
    "nonzero_rpc_cost_usd_micros",
    "bool_rpc_cost_usd_micros",
    "shadow_only_false",
    "observation_only_false",
    "execution_eligible_true",
    "release_permitted_true",
    "promotion_evaluated_true",
    "counts_toward_direct_5bps_gate_true",
    "nested_window_execution_eligible_true",
    "nested_window_shadow_only_false",
    "extra_top_level_key",
    "missing_top_level_key",
    "wrong_chain_id",
    "tampered_monitor_binding_sha256",
    "tampered_source_evals_digest_sha256",
    "tampered_median_formula",
    "tampered_rate_bps_formula",
    "wrong_capture_mode",
    "http_rpc_url",
    "rpc_url_with_query",
    "tampered_total_monitor_rpcs",
    "tampered_live_offsets_order",
    "tampered_live_head_block",
    "live_offsets_without_head",
    "unsorted_per_block_samples",
    "duplicate_sample_report_sha",
    "duplicate_sample_block_binding",
    "sample_same_block_true_with_drift",
    "live_sample_with_cross_block_drift",
    "sample_zero_block_hash",
    "sample_beats_c_cells_gt_total",
    "sample_beats_c_cells_conflicts_sign",
    "sample_invalid_verdict",
    "tampered_ekubo_median",
    "tampered_tick_cap_rate_bps",
    "tampered_verdict_breakdown_count",
    "tampered_rolling_recommendation",
    "tampered_triggered_flag",
    "tampered_window_block_span",
    "tampered_safety_invariant",
    "tampered_source_file_sha_mismatch",
    "tampered_same_block_verdict_rate",
)


@pytest.mark.parametrize("tamper_case", TAMPER_CASES)
def test_verifier_rejects_tamper_matrix(
    _baseline_mixed_monitor: dict[str, Any], tamper_case: str
) -> None:
    tampered = _apply_tamper(_baseline_mixed_monitor, tamper_case)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(tampered) is False


def test_verifier_rejects_non_mapping_and_float_injection(
    _baseline_mixed_monitor: dict[str, Any],
) -> None:
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report("not a mapping") is False
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(None) is False
    with_float = copy.deepcopy(_baseline_mixed_monitor)
    with_float["window_summary"]["block_span"] = 1.5
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(with_float) is False
    with pytest.raises(ValueError, match="floats"):
        mon_mod.seal_reth_tri_deep_fluid_monitor_report(with_float)


# ---------------------------------------------------------------------------
# Group 4: Zero-Float Markdown Renderer
# ---------------------------------------------------------------------------


def test_markdown_renderer_valid_and_refuses_tampered(
    _baseline_mixed_monitor: dict[str, Any],
) -> None:
    md = mon_mod.render_reth_tri_deep_fluid_monitor_markdown(_baseline_mixed_monitor)
    assert mon_mod.TRI_DEEP_FLUID_MONITOR_SCHEMA in md
    assert "prioritize_companion_tx3_fluid_curve_executor" in md
    assert "monolithic_curve_only_without_fluid" in md
    assert "evaluate_companion_tx3_fluid_curve_executor" in md
    assert "keep_dual_deep_2tx_only" in md
    assert "evaluate_monolithic_if_margin_expanded" in md
    assert "26,761,807" in md
    assert "26,762,000" in md
    assert "26,762,020" in md
    assert "Live Sampling Metadata" in md

    tampered = copy.deepcopy(_baseline_mixed_monitor)
    tampered["execution_eligible"] = True
    with pytest.raises(ValueError, match="unverified"):
        mon_mod.render_reth_tri_deep_fluid_monitor_markdown(tampered)


# ---------------------------------------------------------------------------
# Group 5: CLI Offline, Live --live-sample-offsets & Mixed E2E + Refusals
# ---------------------------------------------------------------------------


def test_cli_offline_three_block_composition_and_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p1 = tmp_path / "b1.json"
    p2 = tmp_path / "b2.json"
    p3 = tmp_path / "b3.json"
    p1.write_bytes(canonical_json(_make_monolithic_curve_eval(26_761_807)) + b"\n")
    p2.write_bytes(canonical_json(_make_monolithic_curve_eval(26_761_827)) + b"\n")
    p3.write_bytes(canonical_json(_make_monolithic_curve_eval(26_761_847)) + b"\n")

    out_json = tmp_path / "monitor.json"
    out_md = tmp_path / "monitor.md"

    rc = mon_cli.main(
        [
            "--existing-eval-json",
            str(p3),
            "--existing-eval-json",
            str(p1),
            "--existing-eval-json",
            str(p2),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    assert out_json.is_file()
    assert out_md.is_file()

    parsed = strict_json_loads(out_json.read_bytes())
    assert isinstance(parsed, dict)
    _assert_no_floats(parsed)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(parsed) is True
    assert parsed["provenance"]["monitor_capture_mode"] == mon_mod.MONITOR_CAPTURE_MODE_OFFLINE
    assert parsed["provenance"]["total_monitor_rpc_requests_used"] == 0
    assert [r["block_number"] for r in parsed["per_block_samples"]] == [
        26_761_807,
        26_761_827,
        26_761_847,
    ]
    assert (
        parsed["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    )

    stdout_doc = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["report_sha256"] == parsed["report_sha256"]
    assert stdout_doc["execution_eligible"] is False


def test_cli_live_sample_offsets_e2e_1_plus_14k_budget_and_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = BLOCK_HEAD - 20
    b2 = BLOCK_HEAD
    block_configs = {
        b1: {
            "cl_hash": _block_hash(b1),
            "ws_hash": _block_hash(b1),
            "curve_hash": _block_hash(b1),
            "fluid_hash": _block_hash(b1),
            "parent_hash": _parent_hash(b1),
            "ek_liq": 45_000 * WAD,
            "ek_spans": 4,
        },
        b2: {
            "cl_hash": _block_hash(b2),
            "ws_hash": _block_hash(b2),
            "curve_hash": _block_hash(b2),
            "fluid_hash": _block_hash(b2),
            "parent_hash": _parent_hash(b2),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
            "fluid_rate_scale_bps": 9_850,
        },
    }
    recorded_stages: list[tuple[str, int]] = []
    _install_multiblock_live_mocks(
        monkeypatch, block_configs=block_configs, recorded_stages=recorded_stages
    )

    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    http_calls: list[bytes] = []

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        http_calls.append(body)
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        if b"eth_getBlockByNumber" in body:
            req = strict_json_loads(body)
            assert isinstance(req, dict)
            blk_hex = req["params"][0]
            blk_num = int(blk_hex, 16)
            return _mock_header_response(
                block_number=blk_num,
                block_hash=_block_hash(blk_num),
                parent_hash=_parent_hash(blk_num),
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    ledger = tmp_path / "live_ledger.sqlite3"
    ev_dir = tmp_path / "live_evidence"
    out_json = tmp_path / "live_monitor.json"
    out_md = tmp_path / "live_monitor.md"

    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(ev_dir),
            "--surge-deposits-eth",
            "56,112",
            "--base-fees-gwei",
            "0.25",
            "--split-grid-steps",
            "16",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    # Exact 1 + 14 * 2 = 29 RPC calls on original SQLite ledger.
    assert len(http_calls) == 29
    assert recorded_stages == [
        ("cl", b1),
        ("ws", b1),
        ("curve", b1),
        ("fluid", b1),
        ("cl", b2),
        ("ws", b2),
        ("curve", b2),
        ("fluid", b2),
    ]
    policy = BudgetPolicy(mon_cli.SOURCE_ALIAS, 29, mon_cli.DEFAULT_MIN_INTERVAL_MS)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[mon_cli.SOURCE_ALIAS] == 29

    # Sealed per-block eval JSONs and 4-snapshot dirs exist exclusively in --evidence-dir.
    for blk in (b1, b2):
        assert (ev_dir / f"block_{blk}_eval.json").is_file()
        for snap_name in (
            "cl_probe.json",
            "wsteth_pools.json",
            "curve_venues.json",
            "fluid_probe.json",
        ):
            assert (ev_dir / f"block_{blk}" / snap_name).is_file()

    parsed = strict_json_loads(out_json.read_bytes())
    assert isinstance(parsed, dict)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(parsed) is True
    assert parsed["provenance"]["monitor_capture_mode"] == mon_mod.MONITOR_CAPTURE_MODE_LIVE
    assert parsed["provenance"]["head_query_requests_used"] == 1
    assert parsed["provenance"]["live_capture_requests_used"] == 28
    assert parsed["provenance"]["total_monitor_rpc_requests_used"] == 29
    assert parsed["window_summary"]["same_block_sample_count"] == 2
    assert parsed["window_summary"]["max_observed_block_drift"] == 0
    assert (
        parsed["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW
    )


def test_cli_mixed_wave64_existing_plus_live_offsets_yields_3block_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing_path = tmp_path / "wave64_26761807.json"
    existing_path.write_bytes(canonical_json(_make_monolithic_curve_eval(BLOCK_W64)) + b"\n")
    b1 = BLOCK_HEAD - 20
    b2 = BLOCK_HEAD
    block_configs = {
        b1: {
            "cl_hash": _block_hash(b1),
            "ws_hash": _block_hash(b1),
            "curve_hash": _block_hash(b1),
            "fluid_hash": _block_hash(b1),
            "parent_hash": _parent_hash(b1),
            "ek_liq": 45_000 * WAD,
            "ek_spans": 4,
        },
        b2: {
            "cl_hash": _block_hash(b2),
            "ws_hash": _block_hash(b2),
            "curve_hash": _block_hash(b2),
            "fluid_hash": _block_hash(b2),
            "parent_hash": _parent_hash(b2),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
            "fluid_rate_scale_bps": 9_850,
        },
    }
    recorded: list[tuple[str, int]] = []
    _install_multiblock_live_mocks(
        monkeypatch, block_configs=block_configs, recorded_stages=recorded
    )
    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        if b"eth_getBlockByNumber" in body:
            req = strict_json_loads(body)
            assert isinstance(req, dict)
            blk_num = int(req["params"][0], 16)
            return _mock_header_response(
                block_number=blk_num,
                block_hash=_block_hash(blk_num),
                parent_hash=_parent_hash(blk_num),
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    out_json = tmp_path / "mixed_3block.json"
    rc = mon_cli.main(
        [
            "--existing-eval-json",
            str(existing_path),
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(tmp_path / "mixed_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "mixed_ev"),
            "--surge-deposits-eth",
            "56,112",
            "--base-fees-gwei",
            "0.25",
            "--split-grid-steps",
            "16",
            "--output-json",
            str(out_json),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    parsed = strict_json_loads(out_json.read_bytes())
    assert isinstance(parsed, dict)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(parsed) is True
    assert parsed["provenance"]["monitor_capture_mode"] == mon_mod.MONITOR_CAPTURE_MODE_MIXED
    assert [r["block_number"] for r in parsed["per_block_samples"]] == [BLOCK_W64, b1, b2]
    assert parsed["window_summary"]["same_block_sample_count"] == 3
    assert (
        parsed["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )


def test_cli_live_preflight_refuses_insufficient_budget_zero_io(tmp_path: Path) -> None:
    # K = 2 requires worst-case 1 + 14*2 = 29; spend 1 of 29 -> 28 left < 29!
    ledger = tmp_path / "tight_ledger.sqlite3"
    policy = BudgetPolicy(mon_cli.SOURCE_ALIAS, 29, 100)
    with RpcBudget(ledger, (policy,)) as budget:
        assert budget.reserve_now(mon_cli.SOURCE_ALIAS, clock=lambda: 1_000_000) == 0

    called = [0]

    def _never_called(_url: str, _body: bytes) -> tuple[int, bytes]:
        called[0] += 1
        return 200, b"{}"

    out_json = tmp_path / "out.json"
    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--max-requests",
            "29",
            "--min-interval-ms",
            "100",
            "--output-json",
            str(out_json),
        ],
        http_post=_never_called,
        clock=lambda: 2_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert called[0] == 0
    assert not out_json.exists()


def test_cli_live_http_429_on_head_stops_one_shot_and_never_refunds(tmp_path: Path) -> None:
    ledger = tmp_path / "rl_head.sqlite3"
    calls = [0]

    def _http_429(_url: str, _body: bytes) -> tuple[int, bytes]:
        calls[0] += 1
        return 429, b"rate limited"

    out_json = tmp_path / "out.json"
    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--output-json",
            str(out_json),
        ],
        http_post=_http_429,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert calls[0] == 1  # Zero retries!
    assert not out_json.exists()
    policy = BudgetPolicy(mon_cli.SOURCE_ALIAS, 29, mon_cli.DEFAULT_MIN_INTERVAL_MS)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[mon_cli.SOURCE_ALIAS] == 1


def test_cli_live_reorg_drift_during_block_capture_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = BLOCK_HEAD - 20
    b2 = BLOCK_HEAD
    block_configs = {
        b1: {
            "cl_hash": _block_hash(b1),
            "ws_hash": _block_hash(b1),
            "curve_hash": _block_hash(b1),
            "fluid_hash": "0x" + "ff" * 32,  # Simulated reorg hash mismatch on Fluid!
            "parent_hash": _parent_hash(b1),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
        },
        b2: {
            "cl_hash": _block_hash(b2),
            "ws_hash": _block_hash(b2),
            "curve_hash": _block_hash(b2),
            "fluid_hash": _block_hash(b2),
            "parent_hash": _parent_hash(b2),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
            "fluid_rate_scale_bps": 9_850,
        },
    }
    recorded: list[tuple[str, int]] = []
    _install_multiblock_live_mocks(
        monkeypatch, block_configs=block_configs, recorded_stages=recorded
    )
    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        if b"eth_getBlockByNumber" in body:
            req = strict_json_loads(body)
            assert isinstance(req, dict)
            blk_num = int(req["params"][0], 16)
            return _mock_header_response(
                block_number=blk_num,
                block_hash=_block_hash(blk_num),
                parent_hash=_parent_hash(blk_num),
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    out_json = tmp_path / "reorg_out.json"
    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(tmp_path / "reorg_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "reorg_ev"),
            "--output-json",
            str(out_json),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert not out_json.exists()
    # Second block was never attempted after block 1 failed closed!
    assert all(blk == b1 for _, blk in recorded)


def test_cli_live_refuses_duplicate_block_with_existing_eval_before_14rpc_capture(
    tmp_path: Path,
) -> None:
    existing_path = tmp_path / "existing.json"
    existing_path.write_bytes(canonical_json(_make_monolithic_curve_eval(BLOCK_HEAD)) + b"\n")
    calls = [0]

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        calls[0] += 1
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        raise AssertionError("should never reach 14-RPC block capture on duplicate block")

    out_json = tmp_path / "dup_live.json"
    rc = mon_cli.main(
        [
            "--existing-eval-json",
            str(existing_path),
            "--live-sample-offsets",
            "0",
            "--ledger-path",
            str(tmp_path / "dup_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "dup_ev"),
            "--output-json",
            str(out_json),
        ],
        http_post=_http_post,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 2
    assert calls[0] == 1  # Only eth_blockNumber ran; zero 14-RPC captures wasted.
    assert not out_json.exists()


def test_cli_rejects_tampered_existing_before_any_live_rpc(tmp_path: Path) -> None:
    bad_path = tmp_path / "bad.json"
    bad_doc = _make_monolithic_curve_eval(BLOCK_W64)
    bad_doc["execution_eligible"] = True
    bad_path.write_bytes(canonical_json(bad_doc) + b"\n")

    called = [0]

    def _never_called(_url: str, _body: bytes) -> tuple[int, bytes]:
        called[0] += 1
        return 200, b"{}"

    rc = mon_cli.main(
        [
            "--existing-eval-json",
            str(bad_path),
            "--live-sample-offsets",
            "0",
            "--ledger-path",
            str(tmp_path / "l.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--output-json",
            str(tmp_path / "out.json"),
        ],
        http_post=_never_called,
    )
    assert rc == 2
    assert called[0] == 0


def test_cli_argument_validation_and_symlink_overwrite_refusals(tmp_path: Path) -> None:
    valid_path = tmp_path / "valid.json"
    valid_path.write_bytes(canonical_json(_make_monolithic_curve_eval(BLOCK_W64)) + b"\n")

    # Missing both --existing-eval-json and --live-sample-offsets.
    assert mon_cli.main(["--output-json", str(tmp_path / "o1.json")]) == 2

    # Duplicate live offsets rejected.
    assert (
        mon_cli.main(
            [
                "--live-sample-offsets",
                "20,20",
                "--ledger-path",
                str(tmp_path / "l.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "ev"),
                "--output-json",
                str(tmp_path / "o2.json"),
            ]
        )
        == 2
    )

    # Non-HTTPS URL rejected.
    assert (
        mon_cli.main(
            [
                "--live-sample-offsets",
                "0",
                "--rpc-url",
                "http://ethereum-rpc.publicnode.com",
                "--ledger-path",
                str(tmp_path / "l.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "ev"),
                "--output-json",
                str(tmp_path / "o3.json"),
            ]
        )
        == 2
    )

    # Live-only flags rejected in offline mode.
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(valid_path),
                "--ledger-path",
                str(tmp_path / "l.sqlite3"),
                "--output-json",
                str(tmp_path / "o4.json"),
            ]
        )
        == 2
    )

    # Existing output overwrite refused.
    existing_out = tmp_path / "exists.json"
    existing_out.write_text("{}", encoding="utf-8")
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(valid_path),
                "--output-json",
                str(existing_out),
            ]
        )
        == 2
    )

    # Symlink output refused.
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "nonexistent_target.json")
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(valid_path),
                "--output-json",
                str(sym_out),
            ]
        )
        == 2
    )

    # Symlink input refused.
    sym_in = tmp_path / "sym_in.json"
    sym_in.symlink_to(valid_path)
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(sym_in),
                "--output-json",
                str(tmp_path / "o5.json"),
            ]
        )
        == 2
    )

    # Symlink ancestor directory refused.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(valid_path),
                "--output-json",
                str(sym_dir / "nested.json"),
            ]
        )
        == 2
    )

    # Output JSON aliasing output MD refused.
    same_path = tmp_path / "same_out.json"
    assert (
        mon_cli.main(
            [
                "--existing-eval-json",
                str(valid_path),
                "--output-json",
                str(same_path),
                "--output-md",
                str(same_path),
            ]
        )
        == 2
    )

    # Symlink --evidence-dir refused.
    sym_ev = tmp_path / "sym_ev"
    sym_ev.symlink_to(real_dir)
    assert (
        mon_cli.main(
            [
                "--live-sample-offsets",
                "0",
                "--ledger-path",
                str(tmp_path / "l2.sqlite3"),
                "--evidence-dir",
                str(sym_ev),
                "--output-json",
                str(tmp_path / "o6.json"),
            ]
        )
        == 2
    )


def test_cli_live_refuses_existing_per_block_evidence_overwrite(tmp_path: Path) -> None:
    ev_dir = tmp_path / "ev_collision"
    ev_dir.mkdir()
    (ev_dir / f"block_{BLOCK_HEAD}_eval.json").write_text("{}", encoding="utf-8")

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        raise AssertionError("must refuse overwrite before 14-RPC capture")

    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--ledger-path",
            str(tmp_path / "l_col.sqlite3"),
            "--evidence-dir",
            str(ev_dir),
            "--output-json",
            str(tmp_path / "col_out.json"),
        ],
        http_post=_http_post,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 2


def test_cli_live_http_429_mid_capture_stops_one_shot_and_preserves_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = BLOCK_HEAD - 20
    b2 = BLOCK_HEAD
    block_configs = {
        b1: {
            "cl_hash": _block_hash(b1),
            "ws_hash": _block_hash(b1),
            "curve_hash": _block_hash(b1),
            "fluid_hash": _block_hash(b1),
            "parent_hash": _parent_hash(b1),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
            "fluid_rate_scale_bps": 9_850,
        },
        b2: {
            "cl_hash": _block_hash(b2),
            "ws_hash": _block_hash(b2),
            "curve_hash": _block_hash(b2),
            "fluid_hash": _block_hash(b2),
            "parent_hash": _parent_hash(b2),
            "ek_liq": 400_000 * WAD,
            "ek_spans": 12,
            "fluid_rate_scale_bps": 9_850,
        },
    }
    recorded: list[tuple[str, int]] = []
    _install_multiblock_live_mocks(
        monkeypatch, block_configs=block_configs, recorded_stages=recorded
    )
    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    calls = [0]

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        calls[0] += 1
        if b"eth_blockNumber" in body:
            return 200, canonical_json({"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK_HEAD)})
        if b"eth_getBlockByNumber" in body:
            req = strict_json_loads(body)
            assert isinstance(req, dict)
            blk_num = int(req["params"][0], 16)
            if blk_num == b2:
                return 429, b"rate limited on block 2"
            return _mock_header_response(
                block_number=blk_num,
                block_hash=_block_hash(blk_num),
                parent_hash=_parent_hash(blk_num),
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    ledger = tmp_path / "mid429_ledger.sqlite3"
    ev_dir = tmp_path / "mid429_ev"
    out_json = tmp_path / "mid429_out.json"
    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(ev_dir),
            "--surge-deposits-eth",
            "56,112",
            "--base-fees-gwei",
            "0.25",
            "--split-grid-steps",
            "16",
            "--output-json",
            str(out_json),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert not out_json.exists()
    # 1 head + 14 block1 + 1 failed pin on block2 = 16 calls charged, zero retries!
    assert calls[0] == 16
    policy = BudgetPolicy(mon_cli.SOURCE_ALIAS, 29, mon_cli.DEFAULT_MIN_INTERVAL_MS)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[mon_cli.SOURCE_ALIAS] == 16
    assert (ev_dir / f"block_{b1}_eval.json").is_file()
    assert not (ev_dir / f"block_{b2}_eval.json").exists()


@pytest.mark.parametrize(
    ("status_code", "raw_body"),
    [
        (500, b"internal server error"),
        (200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"boom"}}'),
        (200, b"not-json"),
        (200, b'{"jsonrpc":"2.0","id":1,"result":"0x0"}'),
        (200, b'{"jsonrpc":"2.0","id":1,"result":"not-hex"}'),
    ],
)
def test_cli_live_head_query_faults_fail_closed_without_retry(
    tmp_path: Path, status_code: int, raw_body: bytes
) -> None:
    calls = [0]

    def _bad_post(_url: str, _body: bytes) -> tuple[int, bytes]:
        calls[0] += 1
        return status_code, raw_body

    rc = mon_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--ledger-path",
            str(tmp_path / "fault.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--output-json",
            str(tmp_path / "out.json"),
        ],
        http_post=_bad_post,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert calls[0] == 1


# ---------------------------------------------------------------------------
# Group 6: AST Code-Standard & Safety Hygiene Gates
# ---------------------------------------------------------------------------


def test_ast_zero_future_imports_across_all_three_new_files() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = (
        root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_monitor.py",
        root / "scripts" / "run_reth_tri_deep_fluid_monitor.py",
        root / "tests" / "unit" / "test_reth_tri_deep_fluid_monitor.py",
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"


def test_ast_zero_floats_zero_asserts_zero_truediv_in_src_and_scripts() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = (
        root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_monitor.py",
        root / "scripts" / "run_reth_tri_deep_fluid_monitor.py",
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert found in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), f"true division '/' found in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal in {path}:{node.lineno}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                raise AssertionError(f"float() call in {path}:{node.lineno}")
            if isinstance(node, ast.FunctionDef) and node.name != "_contains_float":
                for child in ast.walk(node):
                    if isinstance(child, ast.Name) and child.id == "float":
                        raise AssertionError(
                            f"float referenced outside _contains_float in {path}:{child.lineno}"
                        )


def test_ast_no_scripts_import_in_src_and_no_signing_or_env_reads() -> None:
    root = Path(__file__).resolve().parents[2]
    src_path = root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_monitor.py"
    cli_path = root / "scripts" / "run_reth_tri_deep_fluid_monitor.py"

    src_tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    for node in ast.walk(src_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("scripts"), f"src imports scripts in {src_path}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("scripts"), f"src imports scripts in {src_path}"

    banned_modules = {"eth_account", "dotenv", "web3"}
    for path in (src_path, cli_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned_modules
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_modules
