"""Deterministic zero-RPC unit tests for Wave 50 disjoint dual-deep-pool whale analyzer & CLI."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import FastpathBridge, FastpathCallError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import (
    TickLiquidityDelta,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_VENUE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_dual_deep_whale import (
    ALL_STRATEGIES,
    CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
    CURVE_SOURCE_OSAKA_DRILL_ANCHORED,
    CURVE_SOURCE_QUOTE_TABLE,
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_SEQUENTIAL_2TX_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    OSAKA_WHALE_DRILL_SCHEMA,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    REPORT_SCHEMA,
    STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WINNER_NONE_PROFITABLE,
    WSTETH_FORWARD_REPLAY_SCHEMA,
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    analyze_dual_deep_whale_splits,
    build_osaka_anchored_wsteth_oracle,
    build_rust_dual_deep_2tx_request,
    evaluate_dual_deep_whale_splits_rust,
    parse_osaka_whale_drill,
    parse_surge_deposits_eth,
    parse_wsteth_forward_source,
    parse_wsteth_pools_snapshot,
    render_dual_deep_whale_markdown,
    seal_dual_deep_whale_report,
    seal_wsteth_pools_snapshot,
    seal_wsteth_quote_table,
    select_single_vs_dual_deep_2tx_plan,
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA,
    compute_probe_report_sha256,
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    WSTETH_FORWARD_SHADOW_SCHEMA,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import analyze_reth_dual_deep_whale as cli

WAD = 10**18
GWEI = 10**9
WAVE49_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
WAVE49_BLOCK_NUMBER = 26_747_144
WAVE49_BLOCK_HASH = "0x" + "ce" * 32
EKUBO_DIRECT_POOL_ID = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    exchange_rate_wad: int = WAVE49_EXCHANGE_RATE_WAD,
    ekubo_liquidity: int = 24_000 * WAD,
    ekubo_tick: int = -145_500,
    ekubo_tick_deltas: list[dict[str, Any]] | None = None,
    include_ekubo: bool = True,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` fixture with realistic Ekubo depth.

    Default ``ekubo_tick = -145_500`` corresponds to spot ~``1.1566 ETH/rETH`` (~1.9% below
    ``1.178845`` protocol exchange rate, matching Wave 49 Proof 2's ``+0.474 ETH`` 24-ETH profit).
    """
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000

    if ekubo_tick_deltas is None:
        # 50+ rETH of declining multi-tick liquidity across adjacent 1000-tick steps:
        # deep enough to fill all 20.36 rETH on a 24 ETH whale exit, while marginal price
        # climbs steeply past ~35-50 rETH so dual-deep splitting overtakes on large surges!
        l1 = (ekubo_liquidity * 3) // 4
        l2 = ekubo_liquidity // 2
        l3 = ekubo_liquidity // 4
        l4 = ekubo_liquidity // 8
        ekubo_tick_deltas = [
            {"tick": active_lower - 4_000, "liquidity_net": str(l4)},
            {"tick": active_lower - 3_000, "liquidity_net": str(l3 - l4)},
            {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
            {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
            {"tick": active_lower, "liquidity_net": str(ekubo_liquidity - l1)},
        ]

    pools: list[dict[str, Any]] = [
        {
            "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "effective_cost_wad": "1170225758251795544",
            "fee_pips": 100,
            "liquidity": "207231076146990996711",
            "orientation": "reth_weth",
            "spot_rate_wad": "1170108735675970363",
            "sqrt_price_x96": "85702342881059841580779280873",
            "status": "ok",
            "tick": 1571,
            "tick_spacing": 1,
            "usable": True,
            "venue": "univ3_100",
        }
    ]
    deltas_by_venue: dict[str, list[dict[str, Any]]] = {
        "univ3_100": [{"tick": 1572, "liquidity_net": "-207230842049758324360"}]
    }
    if include_ekubo:
        pools.append(
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1157200000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ekubo_liquidity),
                "orientation": "eth_reth",
                "pool_id": EKUBO_DIRECT_POOL_ID,
                "spot_rate_wad": "1156600000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ekubo_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        )
        deltas_by_venue[EKUBO_ETH_RETH_VENUE] = ekubo_tick_deltas

    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": WAVE49_BLOCK_NUMBER,
            "block_hash": WAVE49_BLOCK_HASH,
            "base_fee_wei": str(200_000_000),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": pools,
        "tick_deltas_by_venue": deltas_by_venue,
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_osaka_whale_drill(
    *,
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS,
    wsteth_0d_gas: int = DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    anchor_reth_burned_wei: int = 20_362_686_000_000_000_000,
    anchor_eth_redeemed_wei: int = 24_004_459_450_665_000_000,
    ekubo_eth_owed_wei: int = 23_530_327_000_000_000_000,
    wsteth_eth_owed_wei: int = 23_549_619_000_000_000_000,
    exchange_rate_wad: int = WAVE49_EXCHANGE_RATE_WAD,
) -> dict[str, Any]:
    """Build a Wave 49 Proof 2 calibrated sealed ``oasis.reth-whale-exit-osaka-drill.v1``."""
    ek_gross = anchor_eth_redeemed_wei - ekubo_eth_owed_wei
    ws_gross = anchor_eth_redeemed_wei - wsteth_eth_owed_wei
    exec_bf = 200_000_000
    body: dict[str, Any] = {
        "schema": OSAKA_WHALE_DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T02:00:00Z",
        "disclaimer": "Synthetic Osaka Anvil fork fixture.",
        "shadow_only": True,
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "synthetic_whale_exit_deposit_wei": str(anchor_eth_redeemed_wei),
        "fork_provenance": {
            "chain_id": 1,
            "hardfork": "osaka",
            "fork_block_number": WAVE49_BLOCK_NUMBER,
            "fork_block_hash": WAVE49_BLOCK_HASH,
            "exchange_rate_wad": str(exchange_rate_wad),
        },
        "strategies": {
            "atomic_ekubo_single_0d": {
                "strategy": "atomic_ekubo_single_0d",
                "kind": "atomic",
                "executed_on_fork": True,
                "passed": True,
                "status": 1,
                "zero_wei_residuals": True,
                "gas_used": ekubo_0d_gas,
                "reth_burned_wei": str(anchor_reth_burned_wei),
                "eth_owed_wei": str(ekubo_eth_owed_wei),
                "eth_redeemed_wei": str(anchor_eth_redeemed_wei),
                "gross_profit_wei": str(ek_gross),
                "tx_gas_fee_wei": str(ekubo_0d_gas * exec_bf),
                "net_profit_at_execution_wei": str(ek_gross - ekubo_0d_gas * exec_bf),
            },
            "atomic_wsteth_two_hop_0d": {
                "strategy": "atomic_wsteth_two_hop_0d",
                "kind": "atomic",
                "executed_on_fork": True,
                "passed": True,
                "status": 1,
                "zero_wei_residuals": True,
                "gas_used": wsteth_0d_gas,
                "reth_burned_wei": str(anchor_reth_burned_wei),
                "eth_owed_wei": str(wsteth_eth_owed_wei),
                "eth_redeemed_wei": str(anchor_eth_redeemed_wei),
                "gross_profit_wei": str(ws_gross),
                "tx_gas_fee_wei": str(wsteth_0d_gas * exec_bf),
                "net_profit_at_execution_wei": str(ws_gross - wsteth_0d_gas * exec_bf),
                "venue_legs": {
                    "univ4_pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                },
                "two_hop_conservation": {
                    "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                    "univ4_wsteth_in_wei": str(19_100_000_000_000_000_000),
                },
            },
        },
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _make_wsteth_pools_snapshot(
    *,
    multi_v4: bool = False,
    ekubo_tick: int = -216_750,
    ekubo_liq: int = 80_000 * WAD,
    v4_liq: int = 120_000 * WAD,
    v4_tick: int = 654,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-pools-snapshot.v1`` with deep multi-tick liquidity."""
    ek_raw = _encode_ekubo_raw_mid(ekubo_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_active_lower = (ekubo_tick // 100) * 100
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
        "tick": ekubo_tick,
        "liquidity": str(ekubo_liq),
        "usable": True,
        "status": "ok",
    }
    ek_l1 = (ekubo_liq * 3) // 2
    ek_l2 = ekubo_liq * 2
    ek_ticks = [
        {"tick": ek_active_lower, "liquidity_net": ekubo_liq - ek_l1, "initialized": True},
        {"tick": ek_active_lower - 100, "liquidity_net": ek_l1 - ek_l2, "initialized": True},
        {"tick": ek_active_lower - 200, "liquidity_net": 0, "initialized": False},
        {"tick": ek_active_lower - 300, "liquidity_net": 0, "initialized": False},
        {"tick": ek_active_lower - 400, "liquidity_net": ek_l2, "initialized": True},
    ]

    primary_proto = 102_425
    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, primary_proto, zero_for_one=True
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
        "protocol_fee": primary_proto,
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": (
            "81864668802076715727670314381"
            if v4_tick == 654
            else str((sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2)
        ),
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    v4_l3 = (v4_liq * 2) // 5
    v4_primary_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
        TickLiquidityDelta(tick=v4_tick - 4, liquidity_net=v4_l1 - v4_l2),
        TickLiquidityDelta(tick=v4_tick - 14, liquidity_net=v4_l2 - v4_l3),
        TickLiquidityDelta(tick=v4_tick - 54, liquidity_net=v4_l3),
    ]

    if not multi_v4:
        return seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_primary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_primary_ticks,
            block_number=WAVE49_BLOCK_NUMBER,
            block_hash=WAVE49_BLOCK_HASH,
        )

    secondary_proto = 1_638_800
    secondary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, secondary_proto, zero_for_one=True
    )
    v4_secondary: dict[str, Any] = {
        "pool_id": q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": secondary_proto,
        "swap_fee_pips": secondary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": "81878401383083203901138180977",
        "tick": 658,
        "liquidity": str(8_000 * WAD),
        "usable": True,
        "status": "ok",
    }
    v4_secondary_ticks = [
        TickLiquidityDelta(tick=650, liquidity_net=8_000 * WAD),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: v4_secondary_ticks,
        },
        block_number=WAVE49_BLOCK_NUMBER,
        block_hash=WAVE49_BLOCK_HASH,
    )


def _make_wsteth_forward_replay(points: list[tuple[int, int, int]]) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-forward-replay.v1`` fixture."""
    comparisons = [
        {
            "tx_hash": f"0x{idx:064x}",
            "block_number": WAVE49_BLOCK_NUMBER + idx,
            "route_class": ROUTE_CLASS_WSTETH_TWO_HOP,
            "leg1_pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
            "leg2_pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "reth_out_wei": str(reth_out),
            "quoted_leg1_eth_in_wei": str(eth_in),
            "quoted_leg2_wsteth_in_wei": str(wsteth_in),
            "realized_leg1_eth_in_wei": str(eth_in),
            "realized_leg2_wsteth_in_wei": str(wsteth_in),
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
        for idx, (reth_out, eth_in, wsteth_in) in enumerate(points, 1)
    ]
    body: dict[str, Any] = {
        "schema": WSTETH_FORWARD_REPLAY_SCHEMA,
        "chain_id": 1,
        "requests_used": 0,
        "two_hop_validation": {
            "total_two_hop_fills": len(comparisons),
            "comparisons": comparisons,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _make_wsteth_forward_shadow_from_pools(pools_doc: dict[str, Any]) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-forward-shadow.v1`` wrapping a verified two-hop ladder."""
    ek_raw = pools_doc["ekubo_eth_wsteth_pool"]
    ek_pool = {
        **ek_raw,
        "sqrt_ratio_raw": int(ek_raw["sqrt_ratio_raw"]),
        "fixed_sqrt_ratio_x128": int(ek_raw["fixed_sqrt_ratio_x128"]),
        "liquidity": int(ek_raw["liquidity"]),
    }
    v4_raw = pools_doc["univ4_wsteth_reth_pool"]
    v4_pool = {
        **v4_raw,
        "sqrt_price_x96": int(v4_raw["sqrt_price_x96"]),
        "liquidity": int(v4_raw["liquidity"]),
    }
    ek_ticks = [
        {
            "tick": t["tick"],
            "liquidity_net": int(t["liquidity_net"]),
            "initialized": t["initialized"],
        }
        for t in pools_doc["ekubo_eth_wsteth_ticks"]
    ]
    v4_ticks = [
        TickLiquidityDelta(tick=t["tick"], liquidity_net=int(t["liquidity_net"]))
        for t in pools_doc["univ4_wsteth_reth_ticks"]
    ]
    # Secondary pool state needed by build_wsteth_two_hop_ladder.
    sec_proto = 1_638_800
    sec_v4 = {
        "pool_id": q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": sec_proto,
        "swap_fee_pips": calculate_univ4_swap_fee(
            q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, sec_proto, zero_for_one=True
        ),
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": 81_878_401_383_083_203_901_138_180_977,
        "tick": 658,
        "liquidity": 6_000 * WAD,
        "usable": True,
        "status": "ok",
    }
    plan = q2.wsteth_two_hop_ladder_plan(
        WAD, (WAD, 5 * WAD, 20 * WAD, 50 * WAD), max_ticks_per_pool=16
    )
    ladder = q2.build_wsteth_two_hop_ladder(
        ek_pool,
        [v4_pool, sec_v4],
        plan,
        ekubo_ticks=ek_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                TickLiquidityDelta(tick=650, liquidity_net=6_000 * WAD)
            ],
        },
    )
    body: dict[str, Any] = {
        "schema": WSTETH_FORWARD_SHADOW_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "fault": None,
        "blocks": [{"block_number": WAVE49_BLOCK_NUMBER, "ladder": ladder}],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# 1. Pure-integer parsing, Osaka anchor math & input fail-closed validation
# ---------------------------------------------------------------------------


def test_parse_surge_deposits_eth_strict_pure_int() -> None:
    parsed = parse_surge_deposits_eth("24,48,72,96,109,120")
    assert parsed == (24 * WAD, 48 * WAD, 72 * WAD, 96 * WAD, 109 * WAD, 120 * WAD)
    assert all(type(x) is int for x in parsed)

    frac = parse_surge_deposits_eth("24.004459450665,109.5")
    assert frac == (24_004_459_450_665_000_000, 109_500_000_000_000_000_000)

    for bad in ("", "0", "24,0", "-24", "24,24", "1e18", "abc"):
        with pytest.raises(ValueError):
            parse_surge_deposits_eth(bad)


def test_osaka_anchor_constant_product_exact_at_anchor_and_strictly_convex() -> None:
    drill = _make_osaka_whale_drill()
    parsed = parse_osaka_whale_drill(drill)
    assert parsed.ekubo_0d_gas == DEFAULT_EKUBO_0D_GAS
    assert parsed.wsteth_two_hop_0d_gas == DEFAULT_WSTETH_TWO_HOP_0D_GAS

    oracle = build_osaka_anchored_wsteth_oracle(parsed, anchor_impact_bps=50)
    assert oracle.curve_source == CURVE_SOURCE_OSAKA_DRILL_ANCHORED
    assert oracle.osaka_anchor is not None
    cal = oracle.osaka_anchor

    # Exact 0-wei identity at measured Osaka anchor size.
    at_anchor = oracle.quote_exact_out(cal.anchor_reth_burned_wei)
    assert at_anchor is not None
    assert at_anchor.eth_in_wei == cal.anchor_eth_spent_wei

    # Strictly increasing and strictly convex across larger surges.
    q1 = cal.quote_eth_in_wei(10 * WAD)
    q2_val = cal.quote_eth_in_wei(20 * WAD)
    q3 = cal.quote_eth_in_wei(30 * WAD)
    assert q1 is not None and q2_val is not None and q3 is not None
    assert q1 < q2_val < q3
    assert (q3 - q2_val) > (q2_val - q1)

    # Fails closed at and beyond virtual reserve boundary.
    assert cal.quote_eth_in_wei(cal.virtual_reth_reserve_wei) is None
    assert cal.quote_eth_in_wei(cal.virtual_reth_reserve_wei + 1) is None


def test_input_validation_rejects_missing_or_conflicting_or_corrupt_sources() -> None:
    probe = _make_cl_probe()
    drill = _make_osaka_whale_drill()
    pools = _make_wsteth_pools_snapshot()
    table = seal_wsteth_quote_table(
        [{"reth_out_wei": str(10 * WAD), "eth_in_wei": str(11_600_000_000_000_000_000)}]
    )

    with pytest.raises(ValueError, match="at least one wstETH liquidity source"):
        analyze_dual_deep_whale_splits(cl_probe=probe)

    with pytest.raises(ValueError, match="at most one of wsteth_forward or wsteth_pools"):
        analyze_dual_deep_whale_splits(cl_probe=probe, wsteth_forward=table, wsteth_pools=pools)

    with pytest.raises(ValueError, match="split_grid_steps"):
        analyze_dual_deep_whale_splits(cl_probe=probe, osaka_whale_drill=drill, split_grid_steps=3)

    with pytest.raises(ValueError, match="split_grid_steps"):
        analyze_dual_deep_whale_splits(
            cl_probe=probe, osaka_whale_drill=drill, split_grid_steps=101
        )

    probe_no_ekubo = _make_cl_probe(include_ekubo=False)
    with pytest.raises(ValueError, match=EKUBO_ETH_RETH_VENUE):
        analyze_dual_deep_whale_splits(cl_probe=probe_no_ekubo, osaka_whale_drill=drill)

    bad_drill = copy.deepcopy(drill)
    bad_drill["strategies"]["atomic_ekubo_single_0d"]["gas_used"] = 225_951
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        parse_osaka_whale_drill(bad_drill, verify_report_sha256=True)

    bad_pools = copy.deepcopy(pools)
    bad_pools["execution_eligible"] = True
    with pytest.raises(ValueError, match="unlocked authority"):
        parse_wsteth_pools_snapshot(bad_pools, verify_report_sha256=False)


# ---------------------------------------------------------------------------
# 2. Core economic crossover & 1-tx vs 2-tx counterfactual proofs
# ---------------------------------------------------------------------------


def test_osaka_anchored_crossover_and_2tx_vs_1tx_recommendation_answer() -> None:
    """Prove Q1 (exact dual-deep crossover surge) & Q2 (2-tx today vs counterfactual 1-tx)."""
    probe = _make_cl_probe(ekubo_liquidity=24_000 * WAD, ekubo_tick=-145_500)
    drill = _make_osaka_whale_drill()

    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        verify_input_sha256=True,
    )
    _assert_no_floats(report)
    assert verify_dual_deep_whale_report(report) is True
    assert report["schema"] == REPORT_SCHEMA
    assert report["shadow_only"] is True
    assert report["rpc_cost_usd_micros"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["wsteth_curve_source"] == CURVE_SOURCE_OSAKA_DRILL_ANCHORED
    assert prov["osaka_whale_drill_report_sha256"] == drill["report_sha256"]
    assert prov["gas_calibration_source"]["ekubo_0d_gas"] == "osaka_whale_drill_calibrated"
    assert prov["gas_calibration_source"]["wsteth_two_hop_0d_gas"] == "osaka_whale_drill_calibrated"

    params = report["parameters"]
    assert params["ekubo_0d_gas"] == DEFAULT_EKUBO_0D_GAS
    assert params["wsteth_two_hop_0d_gas"] == DEFAULT_WSTETH_TWO_HOP_0D_GAS
    assert params["sequential_2tx_gas"] == DEFAULT_SEQUENTIAL_2TX_GAS
    assert params["atomic_1tx_counterfactual_gas"] == DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS

    # Verify dual-deep vs single-venue economics at 24 ETH and crossover at larger surges.
    surges_by_eth = {
        int(s["surge_deposit_eth_wei"], 10) // WAD: s for s in report["per_surge_results"]
    }
    assert set(surges_by_eth) == {24, 48, 72, 96, 109, 120}

    # On 24 ETH, Ekubo Direct fills all 20.36 rETH and beats wstETH Two-Hop; on 72..120 ETH,
    # Ekubo hits steep multi-tick impact / depth ceiling so dual-deep split strictly dominates!
    r24_low_bf = surges_by_eth[24]["regimes"][0]
    assert r24_low_bf["strategies"][STRATEGY_EKUBO_DIRECT_ONLY]["profitable"] is True
    assert r24_low_bf["strategies"][STRATEGY_WSTETH_TWO_HOP_ONLY]["profitable"] is True

    r109_high_bf = surges_by_eth[109]["regimes"][-1]
    assert r109_high_bf["winner_deployable_today"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert (
        r109_high_bf["winner_with_counterfactual_1tx"]
        == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    )
    assert int(r109_high_bf["dual_2tx_gain_vs_best_single_wei"], 10) > 0
    s2_109 = r109_high_bf["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
    s1_109 = r109_high_bf["strategies"][STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL]
    assert s2_109["deployable_today"] is True
    assert s2_109["counterfactual_only"] is False
    assert s1_109["deployable_today"] is False
    assert s1_109["counterfactual_only"] is True
    assert 0 < s2_109["ekubo_share_bps"] < 10_000
    assert s2_109["ekubo_share_bps"] + s2_109["wsteth_share_bps"] == 10_000

    # Exact 1-tx gas savings at 2.0 Gwei: (560_445 - 395_000) * 2e9 = 330_890_000_000_000 wei.
    expected_2gwei_savings = (
        DEFAULT_SEQUENTIAL_2TX_GAS - DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
    ) * (2 * GWEI)
    assert int(r109_high_bf["atomic_1tx_vs_2tx_gas_savings_wei"], 10) == expected_2gwei_savings

    summary = report["summary"]
    assert summary["dual_2tx_wins_count"] > 0
    assert summary["dual_1tx_wins_count"] >= summary["dual_2tx_wins_count"]
    assert int(summary["max_dual_2tx_gain_vs_single_wei"], 10) > 0
    assert int(summary["max_atomic_1tx_gas_savings_wei"], 10) == expected_2gwei_savings
    # Every base fee reports an exact crossover surge <= 109 ETH.
    for bf_str, cross_wei in summary["first_crossover_surge_eth_wei_by_base_fee"].items():
        assert bf_str.isdigit()
        assert cross_wei is not None
        assert int(cross_wei, 10) <= 109 * WAD

    # At 0.05..2.0 Gwei (<= 0.000331 ETH gas savings) and 0 winner flips, threshold (0.001 ETH)
    # is NOT crossed => recommend_new_1tx_contract_entrypoint is False!
    if summary["counterfactual_1tx_winner_flip_count"] == 0:
        assert summary["recommend_new_1tx_contract_entrypoint"] is False

    # High base fee (10 Gwei) pushes 1-tx gas savings to 0.00165445 ETH >= 0.001 ETH -> True!
    high_bf_report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        base_fees_wei=(10 * GWEI,),
    )
    assert verify_dual_deep_whale_report(high_bf_report) is True
    assert high_bf_report["summary"]["recommend_new_1tx_contract_entrypoint"] is True
    assert int(high_bf_report["summary"]["max_atomic_1tx_gas_savings_wei"], 10) == (
        (DEFAULT_SEQUENTIAL_2TX_GAS - DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS) * 10 * GWEI
    )


def test_ekubo_wins_24eth_and_dual_deep_overtakes_at_larger_surge() -> None:
    """Verify explicit transition: Ekubo wins 24 ETH, dual-deep overtakes at >= 48/72 ETH."""
    # Deep top-tick Ekubo (~1.1566 ETH/rETH) easily fills all 20.36 rETH cheaply on a 24 ETH exit
    # (beating wstETH two-hop anchored ~80 bps wider), then hits depth/impact ceiling past ~30 rETH
    # so 72..109 ETH surges MUST split across the disjoint wstETH two-hop pool!
    ek_tick = -145_500
    active_lower = (ek_tick // 1_000) * 1_000
    ek_liq = 60_000 * WAD
    deltas = [
        {"tick": active_lower - 2_000, "liquidity_net": str(10_000 * WAD)},
        {"tick": active_lower - 1_000, "liquidity_net": str(10_000 * WAD)},
        {"tick": active_lower, "liquidity_net": str(40_000 * WAD)},
    ]
    probe = _make_cl_probe(ekubo_liquidity=ek_liq, ekubo_tick=ek_tick, ekubo_tick_deltas=deltas)
    # Anchor wstETH ~+0.25 ETH more expensive at 20.36 rETH so Ekubo cleanly wins 24 ETH alone,
    # while wstETH remains solidly profitable (~+0.20 ETH) to absorb 48..109 ETH overflow!
    drill = _make_osaka_whale_drill(wsteth_eth_owed_wei=23_800_000_000_000_000_000)

    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(24 * WAD, 48 * WAD, 72 * WAD, 109 * WAD),
        base_fees_wei=(200_000_000, 2 * GWEI),
    )
    assert verify_dual_deep_whale_report(report) is True

    by_eth = {int(s["surge_deposit_eth_wei"], 10) // WAD: s for s in report["per_surge_results"]}
    # At 24 ETH, Ekubo Direct strictly beats both wstETH Two-Hop and Dual 2-tx!
    for reg in by_eth[24]["regimes"]:
        assert reg["winner_deployable_today"] == STRATEGY_EKUBO_DIRECT_ONLY
        assert int(reg["dual_2tx_gain_vs_best_single_wei"], 10) < 0

    # At 72 and 109 ETH, Dual 2-tx strictly overtakes single venues!
    for reg in by_eth[109]["regimes"]:
        assert reg["winner_deployable_today"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        assert int(reg["dual_2tx_gain_vs_best_single_wei"], 10) > 0

    # First crossover is strictly > 24 ETH!
    for cross_wei in report["summary"]["first_crossover_surge_eth_wei_by_base_fee"].values():
        assert cross_wei is not None
        assert int(cross_wei, 10) > 24 * WAD


def test_counterfactual_1tx_flips_borderline_winner_and_recommends_entrypoint() -> None:
    """When 2-tx gas pushes dual slightly below best single but 1-tx beats single, flip triggers."""
    probe = _make_cl_probe(ekubo_liquidity=24_000 * WAD, ekubo_tick=-145_500)
    # Build an exact quote table where at 24 ETH dual gross gain vs single is tiny (+0.0012 ETH),
    # so at high base_fee (5 Gwei), 2-tx extra gas (334,495 * 5 Gwei = 0.00167 ETH) makes single
    # beat 2-tx, while counterfactual 1-tx (169,050 * 5 Gwei = 0.000845 ETH) flips winner!
    book = parse_probe_orderbook(probe)
    ek_pool = next(p for p in book.pools if p["venue"] == EKUBO_ETH_RETH_VENUE)
    ek_deltas = book.tick_deltas_by_venue[EKUBO_ETH_RETH_VENUE]

    max_b_24 = (24 * WAD * WAD) // WAVE49_EXCHANGE_RATE_WAD
    q_half = max_b_24 // 2
    ek_full = quote_pool_multitick_exact_out(ek_pool, max_b_24, tick_deltas=ek_deltas)
    ek_half = quote_pool_multitick_exact_out(ek_pool, q_half, tick_deltas=ek_deltas)
    assert ek_full is not None and ek_full.fully_filled
    assert ek_half is not None and ek_half.fully_filled
    # Pick wstETH cost at (max_b_24 - q_half) so dual gross beats Ekubo full by exactly 0.0012 ETH.
    q_ws = max_b_24 - q_half
    target_ws_eth = ek_full.eth_in_wei - ek_half.eth_in_wei - 1_200_000_000_000_000
    table = seal_wsteth_quote_table([{"reth_out_wei": str(q_ws), "eth_in_wei": str(target_ws_eth)}])

    # Extra gas vs Ekubo:
    #   2-tx extra = 334,495 gas * 5 Gwei = 0.001672475 ETH (> 0.0012 ETH -> Ekubo wins deployable!)
    #   1-tx extra = 169,050 gas * 5 Gwei = 0.000845250 ETH (< 0.0012 ETH -> 1-tx wins CF!)
    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_forward=table,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(5 * GWEI,),
        recommend_1tx_savings_threshold_wei=10 * WAD,  # huge threshold so ONLY winner-flip triggers
    )
    assert verify_dual_deep_whale_report(report) is True
    reg = report["per_surge_results"][0]["regimes"][0]
    assert reg["winner_deployable_today"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert reg["winner_with_counterfactual_1tx"] == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    assert reg["counterfactual_1tx_flips_winner"] is True
    assert report["summary"]["counterfactual_1tx_winner_flip_count"] == 1
    assert report["summary"]["recommend_new_1tx_contract_entrypoint"] is True


# ---------------------------------------------------------------------------
# 3. Explicit multi-tick wstETH pools, forward shadow, ladder, quote table & replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("multi_v4", [False, True])
def test_explicit_wsteth_pools_snapshot_matches_canonical_quoters_0_wei(multi_v4: bool) -> None:
    probe = _make_cl_probe()
    pools_doc = _make_wsteth_pools_snapshot(multi_v4=multi_v4)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=225_950, wsteth_0d_gas=334_495)

    # Combine explicit pools with Osaka drill: explicit pools provide exact multi-tick curve
    # while Osaka drill auto-calibrates exact gas!
    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools_doc,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(24 * WAD, 72 * WAD, 120 * WAD),
        base_fees_wei=(50_000_000, 1 * GWEI),
    )
    _assert_no_floats(report)
    assert verify_dual_deep_whale_report(report) is True
    assert report["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert report["provenance"]["wsteth_source_schema"] == WSTETH_POOLS_SNAPSHOT_SCHEMA
    assert report["provenance"]["osaka_anchor_calibration"] is None
    assert report["parameters"]["osaka_anchor_impact_bps"] is None
    assert report["parameters"]["ekubo_0d_gas"] == 225_950
    assert report["parameters"]["wsteth_two_hop_0d_gas"] == 334_495

    # Cross-check 0-wei exactness of both legs against canonical quoters directly!
    book = parse_probe_orderbook(probe)
    ek_pool = next(p for p in book.pools if p["venue"] == EKUBO_ETH_RETH_VENUE)
    ek_deltas = book.tick_deltas_by_venue[EKUBO_ETH_RETH_VENUE]
    ws_oracle = parse_wsteth_pools_snapshot(pools_doc)

    for surge in report["per_surge_results"]:
        d2 = surge["regimes"][0]["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        if d2["feasible"]:
            q_e = int(d2["ekubo_reth_burned_wei"], 10)
            q_w = int(d2["wsteth_reth_burned_wei"], 10)
            direct_ek = quote_pool_multitick_exact_out(ek_pool, q_e, tick_deltas=ek_deltas)
            direct_ws = ws_oracle.quote_exact_out(q_w)
            assert direct_ek is not None and direct_ek.fully_filled
            assert direct_ws is not None
            assert int(d2["ekubo_eth_in_wei"], 10) == direct_ek.eth_in_wei
            assert int(d2["wsteth_eth_in_wei"], 10) == direct_ws.eth_in_wei


def test_wsteth_forward_shadow_and_ladder_and_replay_sources() -> None:
    probe = _make_cl_probe()
    pools_doc = _make_wsteth_pools_snapshot(multi_v4=False)
    shadow_doc = _make_wsteth_forward_shadow_from_pools(pools_doc)
    ladder_doc = shadow_doc["blocks"][0]["ladder"]

    # 1. oasis.reth-wsteth-forward-shadow.v1
    rep_shadow = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_forward=shadow_doc,
        surge_deposits_eth_wei=(24 * WAD, 72 * WAD),
        base_fees_wei=(200_000_000,),
    )
    assert verify_dual_deep_whale_report(rep_shadow) is True
    assert rep_shadow["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert rep_shadow["provenance"]["wsteth_source_schema"] == WSTETH_FORWARD_SHADOW_SCHEMA

    # 2. reth_wsteth_two_hop_ladder.v1
    rep_ladder = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_forward=ladder_doc,
        surge_deposits_eth_wei=(24 * WAD, 72 * WAD),
        base_fees_wei=(200_000_000,),
    )
    assert verify_dual_deep_whale_report(rep_ladder) is True
    assert rep_ladder["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert rep_ladder["provenance"]["wsteth_source_schema"] == q2.WSTETH_TWO_HOP_LADDER_SCHEMA

    # 3. oasis.reth-wsteth-forward-replay.v1 (including duplicate size conservative max selection!)
    replay_doc = _make_wsteth_forward_replay(
        [
            (10 * WAD, 11_550_000_000_000_000_000, 9_350_000_000_000_000_000),
            (10 * WAD, 11_580_000_000_000_000_000, 9_360_000_000_000_000_000),  # conservative wins
            (30 * WAD, 34_800_000_000_000_000_000, 28_100_000_000_000_000_000),
            (60 * WAD, 69_900_000_000_000_000_000, 56_400_000_000_000_000_000),
        ]
    )
    replay_oracle = parse_wsteth_forward_source(replay_doc)
    assert replay_oracle.curve_source == CURVE_SOURCE_QUOTE_TABLE
    pt10 = replay_oracle.quote_exact_out(10 * WAD)
    assert pt10 is not None and pt10.eth_in_wei == 11_580_000_000_000_000_000
    assert replay_oracle.quote_exact_out(15 * WAD) is None  # zero interpolation!

    rep_replay = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_forward=replay_doc,
        surge_deposits_eth_wei=(24 * WAD, 96 * WAD),
        base_fees_wei=(200_000_000,),
    )
    assert verify_dual_deep_whale_report(rep_replay) is True
    assert rep_replay["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_QUOTE_TABLE
    assert rep_replay["provenance"]["wsteth_source_schema"] == WSTETH_FORWARD_REPLAY_SCHEMA

    # Fail-closed on non-monotonic replay points or empty comparisons.
    non_mono_replay = _make_wsteth_forward_replay(
        [
            (10 * WAD, 12 * WAD, 9 * WAD),
            (20 * WAD, 11 * WAD, 8 * WAD),
        ]
    )
    with pytest.raises(ValueError, match="non-monotonic"):
        parse_wsteth_forward_source(non_mono_replay)

    empty_replay = _make_wsteth_forward_replay([])
    with pytest.raises(ValueError, match="non-empty"):
        parse_wsteth_forward_source(empty_replay)


# ---------------------------------------------------------------------------
# 4. Monotonicity, determinism, zero-profit regime & fail-closed tamper matrix
# ---------------------------------------------------------------------------


def test_determinism_monotonicity_and_unprofitable_regime() -> None:
    probe = _make_cl_probe()
    drill = _make_osaka_whale_drill()

    rep_a = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(24 * WAD, 72 * WAD),
        base_fees_wei=(50_000_000, 500_000_000, 2 * GWEI),
    )
    rep_b = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(72 * WAD, 24 * WAD),  # unsorted input normalizes deterministically
        base_fees_wei=(2 * GWEI, 50_000_000, 500_000_000),
    )
    assert rep_a == rep_b
    assert rep_a["report_sha256"] == rep_b["report_sha256"]

    # Base-fee monotonicity: gas_cost non-decreasing, net_profit non-increasing, gross_profit fixed.
    for surge in rep_a["per_surge_results"]:
        regs = surge["regimes"]
        for strat_name in ALL_STRATEGIES:
            gross_vals = [int(r["strategies"][strat_name]["gross_profit_wei"], 10) for r in regs]
            gas_vals = [int(r["strategies"][strat_name]["gas_cost_wei"], 10) for r in regs]
            net_vals = [int(r["strategies"][strat_name]["net_profit_wei"], 10) for r in regs]
            assert len(set(gross_vals)) == 1
            assert gas_vals == sorted(gas_vals)
            assert net_vals == sorted(net_vals, reverse=True)

    # Extreme base fee renders every strategy unprofitable -> none_profitable & 0 bribe.
    unprof = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(50_000 * GWEI,),
    )
    assert verify_dual_deep_whale_report(unprof) is True
    reg = unprof["per_surge_results"][0]["regimes"][0]
    assert reg["winner_deployable_today"] == WINNER_NONE_PROFITABLE
    assert reg["winner_with_counterfactual_1tx"] == WINNER_NONE_PROFITABLE
    assert reg["winner_deployable_today_policy_max_bribe_wei"] == "0"
    assert unprof["summary"]["max_atomic_1tx_gas_savings_wei"] == "0"
    assert unprof["summary"]["recommend_new_1tx_contract_entrypoint"] is False


def test_verify_dual_deep_whale_report_fail_closed_tamper_matrix() -> None:
    probe = _make_cl_probe()
    drill = _make_osaka_whale_drill()
    base = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(24 * WAD, 96 * WAD),
        base_fees_wei=(200_000_000, 2 * GWEI),
    )
    assert verify_dual_deep_whale_report(base) is True

    def _reseal(mutated: dict[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in mutated.items() if k != "report_sha256"}
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}

    # 1. Non-mapping and corrupted digest without resealing.
    assert verify_dual_deep_whale_report("not-a-dict") is False
    bad_digest = copy.deepcopy(base)
    bad_digest["report_sha256"] = "0" * 64
    assert verify_dual_deep_whale_report(bad_digest) is False

    # 2. Tamper mutations resealed with valid SHA-256 (proving structural + accounting checks!).
    mutations: list[dict[str, Any]] = []

    # 2a. Authority & shadow flags.
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        m = copy.deepcopy(base)
        m[flag] = True
        mutations.append(_reseal(m))

    m_shadow = copy.deepcopy(base)
    m_shadow["shadow_only"] = False
    mutations.append(_reseal(m_shadow))

    m_rpc = copy.deepcopy(base)
    m_rpc["rpc_cost_usd_micros"] = 1
    mutations.append(_reseal(m_rpc))

    # 2b. Nested authority unlock inside summary.
    m_nested_auth = copy.deepcopy(base)
    m_nested_auth["summary"]["execution_eligible"] = True
    mutations.append(_reseal(m_nested_auth))

    # 2c. Extra unexpected key.
    m_extra = copy.deepcopy(base)
    m_extra["unexpected_key"] = "tamper"
    mutations.append(_reseal(m_extra))

    # 2d. Float injection (cannot canonical_json cleanly? float still rejected pre-digest!).
    m_float = copy.deepcopy(base)
    m_float["rpc_cost_usd_micros"] = 0.0
    assert verify_dual_deep_whale_report(m_float) is False

    # 2e. Flip counterfactual_only on 1-tx strategy.
    m_cf = copy.deepcopy(base)
    m_cf["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    ]["counterfactual_only"] = False
    mutations.append(_reseal(m_cf))

    # 2f. Break share bps sum conservation.
    m_bps = copy.deepcopy(base)
    s2 = m_bps["per_surge_results"][1]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    s2["ekubo_share_bps"] = int(s2["ekubo_share_bps"]) + 1
    mutations.append(_reseal(m_bps))

    # 2g. Diverge 1-tx vs 2-tx allocation gross profit.
    m_div = copy.deepcopy(base)
    s1 = m_div["per_surge_results"][1]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    ]
    s1["gross_profit_wei"] = str(int(s1["gross_profit_wei"], 10) + 1)
    s1["net_profit_wei"] = str(int(s1["net_profit_wei"], 10) + 1)
    mutations.append(_reseal(m_div))

    # 2h. Tamper winner_deployable_today.
    m_win = copy.deepcopy(base)
    m_win["per_surge_results"][1]["regimes"][0]["winner_deployable_today"] = (
        STRATEGY_EKUBO_DIRECT_ONLY
    )
    mutations.append(_reseal(m_win))

    # 2i. Tamper summary recommendation flag.
    m_rec = copy.deepcopy(base)
    m_rec["summary"]["recommend_new_1tx_contract_entrypoint"] = not m_rec["summary"][
        "recommend_new_1tx_contract_entrypoint"
    ]
    mutations.append(_reseal(m_rec))

    # 2j. Tamper Osaka anchor calibration virtual reserve formula.
    m_anc = copy.deepcopy(base)
    m_anc["provenance"]["osaka_anchor_calibration"]["virtual_reth_reserve_wei"] = str(
        int(m_anc["provenance"]["osaka_anchor_calibration"]["virtual_reth_reserve_wei"], 10) + 1
    )
    mutations.append(_reseal(m_anc))

    # 2k. Tamper shared_pool_count != 0.
    m_shared = copy.deepcopy(base)
    m_shared["evaluation_scope"]["shared_pool_count"] = 1
    mutations.append(_reseal(m_shared))

    for idx, tampered in enumerate(mutations):
        assert verify_dual_deep_whale_report(tampered) is False, f"mutation {idx} was not rejected"
        with pytest.raises(ValueError, match="unverified or tampered"):
            render_dual_deep_whale_markdown(tampered)

    # Also verify seal_dual_deep_whale_report rejects floats & unlocked authority.
    with pytest.raises(ValueError, match="floats"):
        seal_dual_deep_whale_report({"x": 1.5})
    with pytest.raises(ValueError, match="unlocked authority"):
        seal_dual_deep_whale_report({"execution_eligible": True})


# ---------------------------------------------------------------------------
# 5. CLI end-to-end, Markdown rendering & symlink/overwrite fail-closed tests
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_bytes(canonical_json(payload) + b"\n")


def test_cli_end_to_end_osaka_drill_and_explicit_pools_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_path = tmp_path / "cl_probe.json"
    drill_path = tmp_path / "osaka_drill.json"
    pools_path = tmp_path / "wsteth_pools.json"
    replay_path = tmp_path / "wsteth_replay.json"

    _write_json(probe_path, _make_cl_probe())
    _write_json(drill_path, _make_osaka_whale_drill())
    _write_json(pools_path, _make_wsteth_pools_snapshot())
    _write_json(
        replay_path,
        _make_wsteth_forward_replay(
            [
                (10 * WAD, 11_550_000_000_000_000_000, 9_350_000_000_000_000_000),
                (40 * WAD, 46_400_000_000_000_000_000, 37_500_000_000_000_000_000),
            ]
        ),
    )

    # Run 1: CL probe + Osaka drill alone (writes JSON + Markdown).
    out_json_1 = tmp_path / "out_osaka.json"
    out_md_1 = tmp_path / "out_osaka.md"
    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(out_json_1),
            "--output-md",
            str(out_md_1),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == REPORT_SCHEMA
    assert stdout_doc["shadow_only"] is True
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["release_permitted"] is False
    assert stdout_doc["promotion_evaluated"] is False
    assert stdout_doc["counts_toward_direct_5bps_gate"] is False

    written = json.loads(out_json_1.read_text(encoding="utf-8"))
    _assert_no_floats(written)
    assert verify_dual_deep_whale_report(written) is True
    assert written["report_sha256"] == stdout_doc["report_sha256"]
    assert written["provenance"]["cl_probe_file_sha256"] is not None
    assert written["provenance"]["osaka_whale_drill_file_sha256"] is not None
    assert (out_json_1.stat().st_mode & 0o777) == 0o644

    md_text = out_md_1.read_text(encoding="utf-8")
    assert REPORT_SCHEMA in md_text
    assert "Disjoint Pool Capacity Diagnostics" in md_text
    assert "Crossover & 1-tx Contract Entrypoint Decision" in md_text
    assert "Surge x Base-Fee Net Profit & Routing Matrix" in md_text
    assert "counterfactual_only" in md_text
    assert (out_md_1.stat().st_mode & 0o777) == 0o644

    # Run 2: CL probe + explicit multi-tick pools + Osaka drill (combined mode).
    out_json_2 = tmp_path / "out_pools.json"
    rc2 = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--wsteth-pools-json",
            str(pools_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--surge-deposits-eth",
            "24,72,120",
            "--base-fees-gwei",
            "0.05,2.0",
            "--output-json",
            str(out_json_2),
        ]
    )
    assert rc2 == 0
    capsys.readouterr()
    written2 = json.loads(out_json_2.read_text(encoding="utf-8"))
    assert verify_dual_deep_whale_report(written2) is True
    assert written2["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT

    # Run 3: CL probe + wstETH forward replay JSON.
    out_json_3 = tmp_path / "out_replay.json"
    rc3 = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--wsteth-forward-json",
            str(replay_path),
            "--surge-deposits-eth",
            "24,96",
            "--output-json",
            str(out_json_3),
        ]
    )
    assert rc3 == 0
    capsys.readouterr()
    written3 = json.loads(out_json_3.read_text(encoding="utf-8"))
    assert verify_dual_deep_whale_report(written3) is True
    assert written3["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_QUOTE_TABLE


def test_cli_refuses_overwrites_symlinks_floats_and_missing_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_path = tmp_path / "cl_probe.json"
    drill_path = tmp_path / "osaka_drill.json"
    _write_json(probe_path, _make_cl_probe())
    _write_json(drill_path, _make_osaka_whale_drill())

    # Missing all wstETH sources -> exit 2.
    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--output-json",
            str(tmp_path / "missing_ws.json"),
        ]
    )
    assert rc == 2
    assert "at least one of" in capsys.readouterr().err

    # Existing output JSON -> refuse overwrite (exit 2).
    existing = tmp_path / "existing.json"
    existing.write_text("keep-me", encoding="utf-8")
    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(existing),
        ]
    )
    assert rc == 2
    assert existing.read_text(encoding="utf-8") == "keep-me"
    capsys.readouterr()

    # Identical --output-json and --output-md -> exit 2.
    same_path = tmp_path / "same.out"
    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(same_path),
            "--output-md",
            str(same_path),
        ]
    )
    assert rc == 2
    capsys.readouterr()

    # Symlink output and symlink input -> exit 2.
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "real_target.json")
    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(sym_out),
        ]
    )
    assert rc == 2
    capsys.readouterr()

    sym_in = tmp_path / "sym_probe.json"
    sym_in.symlink_to(probe_path)
    rc = cli.main(
        [
            "--cl-probe-json",
            str(sym_in),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(tmp_path / "out_sym_in.json"),
        ]
    )
    assert rc == 2
    capsys.readouterr()

    # Float in JSON input -> rejected strictly (exit 2).
    float_probe = tmp_path / "float_probe.json"
    float_probe.write_text('{"schema": "oasis.reth-cl-tick-bitmap-probe.v1", "x": 1.25}\n')
    rc = cli.main(
        [
            "--cl-probe-json",
            str(float_probe),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--output-json",
            str(tmp_path / "out_float.json"),
        ]
    )
    assert rc == 2
    capsys.readouterr()


def test_disjoint_optimizer_dominates_brute_force_coarse_grid() -> None:
    """Optimizer must achieve >= gross profit of every (q_e, q_w) point on the discrete grid."""
    probe = _make_cl_probe(ekubo_liquidity=24_000 * WAD, ekubo_tick=-145_500)
    drill = _make_osaka_whale_drill()
    grid_steps = 20
    surge_eth = 72 * WAD
    max_burn = (surge_eth * WAD) // WAVE49_EXCHANGE_RATE_WAD

    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        surge_deposits_eth_wei=(surge_eth,),
        base_fees_wei=(200_000_000,),
        split_grid_steps=grid_steps,
    )
    assert verify_dual_deep_whale_report(report) is True
    dual = report["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert dual["feasible"] is True
    opt_gross = int(dual["gross_profit_wei"], 10)

    # Independently brute-force every (k_e, k_w) on the step grid via canonical quoters.
    book = parse_probe_orderbook(probe)
    ek_pool = next(p for p in book.pools if p["venue"] == EKUBO_ETH_RETH_VENUE)
    ek_deltas = book.tick_deltas_by_venue[EKUBO_ETH_RETH_VENUE]
    ws_oracle = build_osaka_anchored_wsteth_oracle(parse_osaka_whale_drill(drill))
    step = max_burn // grid_steps

    brute_best = None
    for k_e in range(1, grid_steps):
        q_e = k_e * step
        eq = quote_pool_multitick_exact_out(ek_pool, q_e, tick_deltas=ek_deltas)
        if eq is None or not eq.fully_filled:
            continue
        for k_w in range(1, grid_steps - k_e + 1):
            q_w = k_w * step
            if q_e + q_w > max_burn:
                break
            wq = ws_oracle.quote_exact_out(q_w)
            if wq is None:
                continue
            redeemed = ((q_e + q_w) * WAVE49_EXCHANGE_RATE_WAD) // WAD
            gross = redeemed - eq.eth_in_wei - wq.eth_in_wei
            if brute_best is None or gross > brute_best:
                brute_best = gross

    assert brute_best is not None
    assert opt_gross >= brute_best


def test_gas_and_exchange_rate_overrides_and_non_saving_counterfactual() -> None:
    """Explicit overrides supersede drill calibration; non-saving 1-tx never recommends."""
    probe = _make_cl_probe()
    drill = _make_osaka_whale_drill()
    custom_rate = 1_190_000_000_000_000_000

    report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        osaka_whale_drill=drill,
        exchange_rate_wad_override=custom_rate,
        surge_deposits_eth_wei=(48 * WAD, 96 * WAD),
        base_fees_wei=(1 * GWEI,),
        ekubo_0d_gas_override=210_000,
        wsteth_two_hop_0d_gas_override=310_000,
        sequential_2tx_gas_override=500_000,
        atomic_1tx_counterfactual_gas=500_000,  # zero savings vs 2-tx -> never recommend!
    )
    assert verify_dual_deep_whale_report(report) is True
    prov = report["provenance"]
    assert prov["exchange_rate_overridden"] is True
    assert prov["effective_exchange_rate_wad"] == str(custom_rate)
    assert prov["cl_probe_exchange_rate_wad"] == str(WAVE49_EXCHANGE_RATE_WAD)
    assert prov["gas_calibration_source"] == {
        "ekubo_0d_gas": "explicit_override",
        "wsteth_two_hop_0d_gas": "explicit_override",
        "sequential_2tx_gas": "explicit_override",
        "atomic_1tx_counterfactual_gas": "counterfactual_explicit_override",
    }
    assert report["summary"]["max_atomic_1tx_gas_savings_wei"] == "0"
    assert report["summary"]["recommend_new_1tx_contract_entrypoint"] is False


def test_min_dual_leg_floor_constants_zero_compat_and_rust_python_0wei_parity() -> None:
    """Default 0 is bit-identical; positive floor matches Rust == Python to 0 wei on 4 combos."""
    assert DEFAULT_MIN_DUAL_LEG_RETH_WEI == 0
    assert RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI == 10**17
    assert MAX_MIN_DUAL_LEG_RETH_WEI == 100 * WAD

    bridge = FastpathBridge()
    assert bridge._eval_reth_dual_deep_2tx_fn is not None

    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    surges = (24 * WAD, 72 * WAD, 109 * WAD)
    fees = (50_000_000, 200_000_000, 1_000_000_000)

    # 1. Default omitted vs explicit 0: byte-for-byte identical JSON, SHA-256, and Markdown.
    py_omitted = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=surges,
        base_fees_wei=fees,
    )
    py_zero = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=surges,
        base_fees_wei=fees,
        min_dual_leg_reth_wei=0,
    )
    assert "min_dual_leg_reth_wei" not in py_omitted["parameters"]
    assert canonical_json(py_omitted) == canonical_json(py_zero)
    assert py_omitted["report_sha256"] == py_zero["report_sha256"]
    md_default = render_dual_deep_whale_markdown(py_omitted)
    assert md_default == render_dual_deep_whale_markdown(py_zero)
    assert "Min Dual-Leg Floor" not in md_default

    # 2. All 4 combinations of (tick_gas == 0 vs 3305) x (min_dual_leg == 0 vs 0.1 rETH):
    #    exact 0-wei Rust == Python parity, valid verification, and Markdown rendering.
    for ek_tg, ws_tg in ((0, 0), (3_305, 3_305)):
        for floor_wei in (0, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI):
            rust_eval = evaluate_dual_deep_whale_splits_rust(
                bridge,
                cl_probe=probe,
                wsteth_pools=pools,
                surge_deposits_eth_wei=surges,
                base_fees_wei=fees,
                ekubo_per_crossed_tick_gas=ek_tg,
                wsteth_per_crossed_tick_gas=ws_tg,
                min_dual_leg_reth_wei=floor_wei,
                verify_python_parity=True,
            )
            py_rep = analyze_dual_deep_whale_splits(
                cl_probe=probe,
                wsteth_pools=pools,
                surge_deposits_eth_wei=surges,
                base_fees_wei=fees,
                ekubo_per_crossed_tick_gas=ek_tg,
                wsteth_per_crossed_tick_gas=ws_tg,
                min_dual_leg_reth_wei=floor_wei,
            )
            _assert_no_floats(rust_eval)
            _assert_no_floats(py_rep)
            assert verify_dual_deep_whale_report(py_rep) is True
            if floor_wei == 0:
                assert "min_dual_leg_reth_wei" not in rust_eval["parameters"]
                assert "min_dual_leg_reth_wei" not in py_rep["parameters"]
            else:
                assert rust_eval["parameters"]["min_dual_leg_reth_wei"] == str(floor_wei)
                assert py_rep["parameters"]["min_dual_leg_reth_wei"] == str(floor_wei)
                md_floor = render_dual_deep_whale_markdown(py_rep)
                assert "Min Dual-Leg Floor" in md_floor
                assert "0.1000 rETH" in md_floor
                for surge_rec in rust_eval["per_surge_results"]:
                    for reg in surge_rec["regimes"]:
                        d2 = reg["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
                        if d2["feasible"]:
                            assert int(d2["ekubo_reth_burned_wei"], 10) >= floor_wei
                            assert int(d2["wsteth_reth_burned_wei"], 10) >= floor_wei

    # 3. Edge cases: max_burnable < 2*floor, exact max_burnable == 2*floor (surplus == 0),
    #    and venue_fillable < floor all match Rust == Python to 0 wei.
    exact_two_floor_dep = (
        (2 * RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI) * WAVE49_EXCHANGE_RATE_WAD
    ) // WAD + 1
    assert (
        exact_two_floor_dep * WAD
    ) // WAVE49_EXCHANGE_RATE_WAD == 2 * RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    edge_eval = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(WAD // 5, exact_two_floor_dep),
        base_fees_wei=(50_000_000,),
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        verify_python_parity=True,
    )
    small_s2 = edge_eval["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert small_s2["feasible"] is False
    assert small_s2["profitable"] is False
    assert small_s2["infeasible_reason"] == "max_burnable_below_min_dual_leg_floor"
    assert small_s2["ekubo_reth_burned_wei"] == "0"
    assert small_s2["wsteth_reth_burned_wei"] == "0"
    assert (
        edge_eval["per_surge_results"][0]["regimes"][0]["winner_deployable_today"]
        == STRATEGY_EKUBO_DIRECT_ONLY
    )

    exact_s2 = edge_eval["per_surge_results"][1]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert exact_s2["feasible"] is True
    assert exact_s2["ekubo_reth_burned_wei"] == str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI)
    assert exact_s2["wsteth_reth_burned_wei"] == str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI)

    # 4. Discrete quote-table path respects min_dual_leg_reth_wei cleanly.
    qtable = _make_wsteth_forward_replay(
        [
            (5 * 10**16, 57 * 10**15, 47 * 10**15),  # 0.05 rETH (< 0.1 floor!)
            (2 * WAD, 2_310_000_000_000_000_000, 1_900_000_000_000_000_000),
        ]
    )
    disc_rep = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_forward=qtable,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(200_000_000,),
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    )
    assert verify_dual_deep_whale_report(disc_rep) is True
    disc_d2 = disc_rep["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert disc_d2["feasible"] is True
    assert int(disc_d2["wsteth_reth_burned_wei"], 10) == 2 * WAD
    assert int(disc_d2["ekubo_reth_burned_wei"], 10) >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI


def test_min_dual_leg_floor_wave58_7eth_dust_leg_regression_and_tamper_matrix() -> None:
    """Reproduce Wave 58 7 ETH / 0.0765 Gwei dust-leg edge case and verify fail-closed checks."""
    bridge = FastpathBridge()
    assert bridge._eval_reth_dual_deep_2tx_fn is not None

    probe_7 = _make_cl_probe(ekubo_liquidity=60_000 * WAD, ekubo_tick=-145_500)
    pools_dust = _make_wsteth_pools_snapshot(multi_v4=False, v4_tick=720, v4_liq=120 * WAD)
    pools_shallow = _make_wsteth_pools_snapshot(multi_v4=False, v4_tick=740, v4_liq=30 * WAD)

    # 1a. Dust leg with feasible >=0.1 rETH depth: floor=0 picks degenerate dual_2tx (<0.1 rETH),
    #     whereas floor=0.1 rETH cleanly picks ekubo_direct_only (both static and +3,305 tick gas).
    for ek_tg, ws_tg in ((0, 0), (3_305, 3_305)):
        plan_0 = select_single_vs_dual_deep_2tx_plan(
            bridge,
            cl_probe=probe_7,
            wsteth_pools=pools_dust,
            surge_deposit_eth_wei=7 * WAD,
            base_fee_wei=76_500_000,
            ekubo_per_crossed_tick_gas=ek_tg,
            wsteth_per_crossed_tick_gas=ws_tg,
            min_dual_leg_reth_wei=0,
            verify_python_parity=True,
        )
        assert plan_0["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        assert plan_0["wsteth_reth_wei"] < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
        assert plan_0["ekubo_share_bps"] > 9_900

        plan_floor = select_single_vs_dual_deep_2tx_plan(
            bridge,
            cl_probe=probe_7,
            wsteth_pools=pools_dust,
            surge_deposit_eth_wei=7 * WAD,
            base_fee_wei=76_500_000,
            ekubo_per_crossed_tick_gas=ek_tg,
            wsteth_per_crossed_tick_gas=ws_tg,
            min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
            verify_python_parity=True,
        )
        assert plan_floor["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
        assert plan_floor["tx_count"] == 1
        assert plan_floor["dual_2tx_feasible"] is True
        assert plan_floor["dual_2tx_wsteth_reth_wei"] >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
        assert plan_floor["dual_2tx_gain_vs_incumbent_wei"] < 0

    # 1b. Shallow wstETH venue (< 0.1 rETH fillable): floor=0 picks dust dual_2tx,
    #     floor=0.1 rETH marks dual infeasible (venue_fillable_depth_below_min_dual_leg_floor).
    plan_sh_0 = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe_7,
        wsteth_pools=pools_shallow,
        surge_deposit_eth_wei=7 * WAD,
        base_fee_wei=76_500_000,
        min_dual_leg_reth_wei=0,
        verify_python_parity=True,
    )
    assert plan_sh_0["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert plan_sh_0["wsteth_reth_wei"] < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI

    eval_sh_floor = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe_7,
        wsteth_pools=pools_shallow,
        surge_deposits_eth_wei=(7 * WAD,),
        base_fees_wei=(76_500_000,),
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        verify_python_parity=True,
    )
    sh_reg = eval_sh_floor["per_surge_results"][0]["regimes"][0]
    assert sh_reg["winner_deployable_today"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert sh_reg["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["feasible"] is False
    assert (
        sh_reg["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["infeasible_reason"]
        == "venue_fillable_depth_below_min_dual_leg_floor"
    )

    # 2. Fail-closed validation across Python entrypoints & FastpathBridge.
    for bad_val in (-1, MAX_MIN_DUAL_LEG_RETH_WEI + 1, True, 1.5, "100"):
        with pytest.raises((TypeError, ValueError)):
            analyze_dual_deep_whale_splits(
                cl_probe=probe_7,
                wsteth_pools=pools_dust,
                surge_deposits_eth_wei=(7 * WAD,),
                base_fees_wei=(76_500_000,),
                min_dual_leg_reth_wei=bad_val,  # type: ignore[arg-type]
            )
        with pytest.raises((TypeError, ValueError)):
            build_rust_dual_deep_2tx_request(
                cl_probe=probe_7,
                wsteth_pools=pools_dust,
                surge_deposits_eth_wei=(7 * WAD,),
                base_fees_wei=(76_500_000,),
                min_dual_leg_reth_wei=bad_val,  # type: ignore[arg-type]
            )
    base_wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe_7,
        wsteth_pools=pools_dust,
        surge_deposits_eth_wei=(7 * WAD,),
        base_fees_wei=(76_500_000,),
    )
    for bad_wire_val in (
        -1,
        MAX_MIN_DUAL_LEG_RETH_WEI + 1,
        str(MAX_MIN_DUAL_LEG_RETH_WEI + 1),
        True,
        1.5,
        "01",
    ):
        bad_req = {**base_wire, "min_dual_leg_reth_wei": bad_wire_val}
        with pytest.raises((FastpathCallError, TypeError, ValueError)):
            bridge.evaluate_reth_dual_deep_2tx(bad_req)

    # 3. Fail-closed report verifier tamper matrix for min_dual_leg_reth_wei.
    clean_floor = analyze_dual_deep_whale_splits(
        cl_probe=_make_cl_probe(),
        wsteth_pools=_make_wsteth_pools_snapshot(multi_v4=True),
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(200_000_000,),
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    )
    assert verify_dual_deep_whale_report(clean_floor) is True

    def _reseal_whale(doc: dict[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}

    for bad_param in ("0", "-1", str(MAX_MIN_DUAL_LEG_RETH_WEI + 1), 10**17, True, 100.0):
        mut = copy.deepcopy(clean_floor)
        mut["parameters"]["min_dual_leg_reth_wei"] = bad_param
        assert verify_dual_deep_whale_report(_reseal_whale(mut)) is False

    # Partial tick-gas + min_dual_leg rejected.
    mut_partial = copy.deepcopy(clean_floor)
    del mut_partial["parameters"]["wsteth_per_crossed_tick_gas"]
    assert verify_dual_deep_whale_report(_reseal_whale(mut_partial)) is False

    # Forged floor higher than realized dual_2tx leg rejected even when resealed.
    mut_violate = copy.deepcopy(clean_floor)
    d2_ek = int(
        mut_violate["per_surge_results"][0]["regimes"][0]["strategies"][
            STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        ]["ekubo_reth_burned_wei"],
        10,
    )
    mut_violate["parameters"]["min_dual_leg_reth_wei"] = str(d2_ek + 1)
    assert verify_dual_deep_whale_report(_reseal_whale(mut_violate)) is False
