"""Deterministic unit tests for Wave 63 Track 1 Three-Deep-Pool Curve Second-Leg Evaluator."""

import ast
import copy
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath import reth_dual_deep_whale as dual_mod
from oasis_agent.fastpath import reth_tri_deep_curve_eval as mod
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
from oasis_agent.fastpath.reth_dual_deep_whale import (
    analyze_dual_deep_whale_splits,
    seal_wsteth_pools_snapshot,
)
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
from oasis_agent.models.common import canonical_json
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import analyze_reth_tri_deep_curve_eval as cli

WAD = 10**18
GWEI = 10**9

# Wave 62 Ethereum Mainnet real block numbers (sweep 26,761,117 vs Curve probe 26,761,120).
BLOCK_SWEEP = 26_761_117
BLOCK_SWEEP_HASH = "0x" + "11" * 32
BLOCK_CURVE = 26_761_120
BLOCK_CURVE_HASH = "0x" + "22" * 32
BLOCK_CURVE_PARENT_HASH = "0x" + "33" * 32
BLOCK_CURVE_TIMESTAMP = 1_798_855_000
BLOCK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH/rETH
STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH/wstETH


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
    block_number: int = BLOCK_SWEEP,
    block_hash: str = BLOCK_SWEEP_HASH,
    exchange_rate_wad: int = RETH_RATE_WAD,
    ekubo_liquidity: int = 22_000 * WAD,
    ekubo_tick: int = -153_471,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` fixture."""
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
    block_number: int = BLOCK_SWEEP,
    block_hash: str = BLOCK_SWEEP_HASH,
    ek_liq: int = 400_000 * WAD,
    ek_tick: int = -216_750,
    ek_lower_tick_spans: int = 12,
    v4_liq: int = 15_000 * WAD,
    v4_tick: int = 595,
    include_secondary_v4: bool = False,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-pools-snapshot.v1`` fixture."""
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

    primary_proto = 0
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

    if not include_secondary_v4:
        return seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_primary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_ticks,
            block_number=block_number,
            block_hash=block_hash,
        )

    sec_tick = 400
    sec_liq = v4_liq // 4
    sec_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, 0, zero_for_one=True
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
        "protocol_fee": 0,
        "swap_fee_pips": sec_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": str(
            (sqrt_price_at_tick(sec_tick) + sqrt_price_at_tick(sec_tick + 1)) // 2
        ),
        "tick": sec_tick,
        "liquidity": str(sec_liq),
        "usable": True,
        "status": "ok",
    }
    sec_ticks = [
        TickLiquidityDelta(tick=sec_tick, liquidity_net=0),
        TickLiquidityDelta(tick=sec_tick - 100, liquidity_net=sec_liq),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: sec_ticks,
        },
        block_number=block_number,
        block_hash=block_hash,
    )


def _make_curve_venues_report(
    *,
    block_number: int = BLOCK_CURVE,
    block_hash: str = BLOCK_CURVE_HASH,
    reth_rate_wad: int = RETH_RATE_WAD,
    steth_per_token_wad: int | None = STETH_PER_TOKEN_WAD,
    crypto_reth_reserve_wei: int = 47_340_000_000_000_000_000,
    crypto_quotes: dict[int, int | None] | None = None,
    cl_probe: dict[str, Any] | None = None,
    wsteth_pools: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a sealed, verified ``oasis.reth-curve-venues-probe.v1`` report."""
    size_ladder = curve_mod.DEFAULT_SIZE_LADDER_ETH
    # Realistic concave Curve CryptoSwap ladder (~+200 bps edge at 1..24 ETH, tapering at 28).
    default_crypto_quotes: dict[int, int | None] = {
        1: 866_000_000_000_000_000,
        5: 4_326_000_000_000_000_000,
        10: 8_645_000_000_000_000_000,
        24: 20_710_000_000_000_000_000,
        28: 24_080_000_000_000_000_000,
        56: None,  # > 47.34 rETH reserve -> out-of-depth revert
    }
    used_crypto_quotes = default_crypto_quotes if crypto_quotes is None else crypto_quotes

    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {
                1: 847_900_000_000_000_000,
                5: 4_200_000_000_000_000_000,
                10: None,
                24: None,
                28: None,
                56: None,
            },
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {
                1: 847_500_000_000_000_000,
                5: 4_215_000_000_000_000_000,
                10: 8_340_000_000_000_000_000,
                24: None,
                28: None,
                56: None,
            },
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {
                1: 847_600_000_000_000_000,
                5: 4_232_000_000_000_000_000,
                10: 8_445_000_000_000_000_000,
                24: 20_100_000_000_000_000_000,
                28: 23_350_000_000_000_000_000,
                56: 44_200_000_000_000_000_000,
            },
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
        bal0, bal1, fee_raw, qmap = defaults_by_key[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in size_ladder:
            if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH:
                in_wei: int | None = size_eth * WAD
            elif steth_per_token_wad is not None:
                in_wei = curve_mod.compute_wsteth_input_wei(size_eth, steth_per_token_wad)
            else:
                in_wei = None

            if in_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": None,
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_NO_STETH_RATE,
                }
                continue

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
        "chain_id": curve_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": BLOCK_CURVE_PARENT_HASH,
        "block_timestamp": BLOCK_CURVE_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(reth_rate_wad),
        "steth_per_token_wad": None if steth_per_token_wad is None else str(steth_per_token_wad),
        "size_ladder_eth": list(size_ladder),
        "pools": pools,
    }
    report = curve_mod.build_reth_curve_venues_probe_report(
        snapshot=snapshot,
        capture_mode=curve_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert curve_mod.verify_reth_curve_venues_probe_report(report)
    return report


def _make_baseline_bundle() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    cl = _make_cl_probe()
    ws = _make_wsteth_pools_snapshot()
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    return cl, ws, cv


# ---------------------------------------------------------------------------
# Group 1: Conservative Curve Ladder Interpolation & Bounds
# ---------------------------------------------------------------------------


def test_curve_ladder_exact_knots_zero_wei_roundtrip() -> None:
    cv = _make_curve_venues_report()
    ladder, _ = mod._extract_curve_ladder_oracle(
        cv,
        target_curve_pool_key=mod.DEFAULT_TARGET_CURVE_POOL_KEY,
        max_safe_reserve_utilization_bps=mod.DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    assert ladder.safe_knot_count == 5
    assert ladder.max_safe_size_eth == 28
    for knot in ladder.knots[1:]:
        assert ladder.quote_exact_out(knot.reth_out_wei) == knot.wsteth_in_wei
        assert ladder.quote_exact_in(knot.wsteth_in_wei) == knot.reth_out_wei


def test_curve_ladder_piecewise_linear_conservative_duality() -> None:
    cv = _make_curve_venues_report()
    ladder, _ = mod._extract_curve_ladder_oracle(
        cv,
        target_curve_pool_key=mod.DEFAULT_TARGET_CURVE_POOL_KEY,
        max_safe_reserve_utilization_bps=mod.DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    # Sample interior points across every piecewise-linear segment.
    prev_w = 0
    for k0, k1 in zip(ladder.knots, ladder.knots[1:], strict=False):
        for num in (1, 3, 5, 7, 9):
            r_mid = k0.reth_out_wei + ((k1.reth_out_wei - k0.reth_out_wei) * num) // 10
            if r_mid <= 0:
                continue
            w_req = ladder.quote_exact_out(r_mid)
            assert w_req is not None
            assert w_req >= prev_w
            r_back = ladder.quote_exact_in(w_req)
            assert r_back is not None
            assert r_back >= r_mid
            prev_w = w_req


def test_curve_ladder_strictly_refuses_extrapolation_and_reserve_cap() -> None:
    cv = _make_curve_venues_report()
    ladder, _ = mod._extract_curve_ladder_oracle(
        cv,
        target_curve_pool_key=mod.DEFAULT_TARGET_CURVE_POOL_KEY,
        max_safe_reserve_utilization_bps=mod.DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    assert ladder.quote_exact_out(0) is None
    assert ladder.quote_exact_in(0) is None
    assert ladder.quote_exact_out(ladder.max_safe_reth_out_wei + 1) is None
    assert ladder.quote_exact_in(ladder.max_safe_wsteth_in_wei + 1) is None

    # Tighter 45% reserve utilization cap strips the 28 ETH knot (~50.9% of 47.34 rETH).
    tight_ladder, _ = mod._extract_curve_ladder_oracle(
        cv,
        target_curve_pool_key=mod.DEFAULT_TARGET_CURVE_POOL_KEY,
        max_safe_reserve_utilization_bps=4_500,
    )
    assert tight_ladder.max_safe_size_eth == 24
    assert tight_ladder.safe_knot_count == 4
    assert tight_ladder.quote_exact_out(24_080_000_000_000_000_000) is None


def test_curve_ladder_empty_when_missing_steth_rate_fails_gracefully() -> None:
    cl = _make_cl_probe()
    ws = _make_wsteth_pools_snapshot()
    cv = _make_curve_venues_report(steth_per_token_wad=None)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    assert report["curve_ladder_model"]["safe_knot_count"] == 0
    assert report["curve_ladder_model"]["max_safe_size_eth"] is None
    assert report["eip170_verdict"]["curve_adapter_contract_verdict"] == (
        mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    )
    for surge in report["per_surge_results"]:
        for cell in surge["regimes"]:
            assert cell["strategies"][mod.STRATEGY_CANDIDATE_B]["feasible"] is False
            assert cell["strategies"][mod.STRATEGY_CANDIDATE_B]["infeasible_reason"] == (
                mod.REASON_CURVE_NO_SAFE_KNOTS
            )
            assert cell["strategies"][mod.STRATEGY_CANDIDATE_C]["feasible"] is False
            assert cell["best_strategy"] == mod.STRATEGY_INCUMBENT_A


def test_curve_ladder_rejects_non_monotonic_or_overcap_knots() -> None:
    k1 = mod.CurveLadderKnot(1, 1 * WAD, 1 * WAD, 100)
    k2_bad_r = mod.CurveLadderKnot(5, 5 * WAD, 1 * WAD, 100)
    with pytest.raises(ValueError, match="strictly increasing reth_out_wei"):
        mod.CurveLadderOracle(
            pool_key="curve_wsteth_reth_crypto",
            pool_address=curve_mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            pool_type="cryptoswap",
            get_dy_abi="uint256",
            reth_reserve_wei=100 * WAD,
            max_safe_reserve_utilization_bps=9_000,
            max_safe_size_eth=5,
            safe_knots=(k1, k2_bad_r),
        )

    k_over = mod.CurveLadderKnot(10, 10 * WAD, 95 * WAD, 9_500)
    with pytest.raises(ValueError, match="max_safe_reth_by_reserve_wei"):
        mod.CurveLadderOracle(
            pool_key="curve_wsteth_reth_crypto",
            pool_address=curve_mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            pool_type="cryptoswap",
            get_dy_abi="uint256",
            reth_reserve_wei=100 * WAD,
            max_safe_reserve_utilization_bps=9_000,
            max_safe_size_eth=10,
            safe_knots=(k_over,),
        )


def test_extract_curve_rejects_direct_pool_as_second_leg() -> None:
    cl, ws, cv = _make_baseline_bundle()
    with pytest.raises(ValueError, match="leg_role"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            target_curve_pool_key="curve_weth_reth_ng",
        )


def test_extract_curve_rejects_tampered_curve_venues_report() -> None:
    cl, ws, cv = _make_baseline_bundle()
    bad_cv = copy.deepcopy(cv)
    bad_cv["summary"]["pool_count"] = 99
    with pytest.raises(ValueError, match="verify_reth_curve_venues_probe_report"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=bad_cv,
        )


# ---------------------------------------------------------------------------
# Group 2: Shared-Pool Sequential Depletion Proof (ZERO Double-Counting!)
# ---------------------------------------------------------------------------


def test_shared_first_hop_non_double_counting_exact_math() -> None:
    """Prove tx3 pays exact post-tx2 marginal Ekubo ETH/wstETH cost (0-wei conservation)."""
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    # Realistic Ekubo ETH/wstETH liquidity so shared first-hop marginal slippage is pronounced.
    ws = _make_wsteth_pools_snapshot(
        ek_liq=400_000 * WAD, ek_lower_tick_spans=12, v4_liq=15_000 * WAD, v4_tick=595
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)

    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)

    cell = report["per_surge_results"][0]["regimes"][0]
    cand_c = cell["strategies"][mod.STRATEGY_CANDIDATE_C]
    assert cand_c["feasible"] is True
    w_v4 = int(cand_c["univ4_wsteth_in_wei"], 10)
    w_curve = int(cand_c["curve_wsteth_in_wei"], 10)
    assert w_v4 > 0
    assert w_curve > 0
    assert int(cand_c["total_wsteth_first_hop_wei"], 10) == w_v4 + w_curve

    # Re-quote Ekubo ETH/wstETH directly via canonical reth_wsteth_quoter and check 0-wei match!
    ws_verified = mod._extract_verified_wsteth_pools(ws, verify_report_sha256=True)
    q_v4 = q2.quote_ekubo_eth_wsteth_exact_out(
        ws_verified.ekubo_pool,
        ws_verified.ekubo_ticks,
        w_v4,
        max_ticks=ws_verified.max_ticks_per_pool,
    )
    q_curve = q2.quote_ekubo_eth_wsteth_exact_out(
        ws_verified.ekubo_pool,
        ws_verified.ekubo_ticks,
        w_curve,
        max_ticks=ws_verified.max_ticks_per_pool,
    )
    q_combined = q2.quote_ekubo_eth_wsteth_exact_out(
        ws_verified.ekubo_pool,
        ws_verified.ekubo_ticks,
        w_v4 + w_curve,
        max_ticks=ws_verified.max_ticks_per_pool,
    )
    assert q_v4["status"] == "quoted"
    assert q_curve["status"] == "quoted"
    assert q_combined["status"] == "quoted"

    tx2_eth = int(cand_c["tx2_eth_in_wei"], 10)
    tx3_eth = int(cand_c["tx3_eth_in_wei"], 10)
    tx3_solo = int(cand_c["tx3_standalone_eth_in_wei"], 10)
    shared_eth = int(cand_c["shared_first_hop_eth_in_wei"], 10)
    slip = int(cand_c["shared_first_hop_marginal_slippage_wei"], 10)

    assert tx2_eth == q_v4["eth_in_wei"]
    assert tx3_solo == q_curve["eth_in_wei"]
    assert shared_eth == q_combined["eth_in_wei"]
    assert tx3_eth == q_combined["eth_in_wei"] - q_v4["eth_in_wei"]
    assert shared_eth == tx2_eth + tx3_eth
    assert slip == shared_eth - (tx2_eth + tx3_solo)
    # Convexity on Ekubo ETH/wstETH proves true shared cost strictly exceeds naive independent sum!
    assert slip > 0
    assert int(cell["shared_first_hop_marginal_slippage_wei"], 10) == slip


def test_shared_first_hop_tick_cap_bottleneck_detected_at_large_surges() -> None:
    """When Ekubo ETH/wstETH hits its tick cap, depth is never double-counted and flag fires."""
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    # Tick-capped Ekubo ETH/wstETH (~22 wstETH depth before verified tick cliff).
    ws = _make_wsteth_pools_snapshot(
        ek_liq=300_000 * WAD,
        ek_lower_tick_spans=2,
        v4_liq=20_000 * WAD,
        v4_tick=595,
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)

    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(24 * WAD, 56 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)

    cap = report["capacity_diagnostics"]
    assert cap["ekubo_eth_wsteth_hit_tick_cap"] is True
    max_ek_wsteth = int(cap["ekubo_eth_wsteth_max_fillable_wsteth_wei"], 10)
    assert max_ek_wsteth > 0

    # Verify NO cell ever double-counts shared Ekubo ETH/wstETH depth beyond max_ek_wsteth.
    saw_bottleneck = False
    for surge_row in report["per_surge_results"]:
        for cell in surge_row["regimes"]:
            cand_c = cell["strategies"][mod.STRATEGY_CANDIDATE_C]
            if cand_c["feasible"]:
                assert int(cand_c["total_wsteth_first_hop_wei"], 10) <= max_ek_wsteth
            if cell["ekubo_first_hop_bottleneck_hit"] is True:
                saw_bottleneck = True
    assert saw_bottleneck is True


def test_shared_first_hop_infeasible_when_combined_min_legs_exceed_ekubo_depth() -> None:
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    # Ekubo ETH/wstETH fills ~9.1 wstETH (individually fits 8 rETH ~7.6 wstETH on UniV4 or Curve,
    # yet fails 8 + 8 = 16 rETH ~15.2 wstETH combined across tx2 + tx3!).
    ws = _make_wsteth_pools_snapshot(
        ek_liq=400_000 * WAD,
        ek_lower_tick_spans=1,
        v4_liq=40_000 * WAD,
        v4_tick=595,
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)

    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(250_000_000,),
        min_dual_leg_reth_wei=8 * WAD,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    cell = report["per_surge_results"][0]["regimes"][0]
    assert cell["strategies"][mod.STRATEGY_INCUMBENT_A]["feasible"] is True
    assert cell["strategies"][mod.STRATEGY_CANDIDATE_B]["feasible"] is True
    cand_c = cell["strategies"][mod.STRATEGY_CANDIDATE_C]
    assert cand_c["feasible"] is False
    assert cand_c["infeasible_reason"] == mod.REASON_EKUBO_FIRST_HOP_EXHAUSTED
    assert cell["ekubo_first_hop_bottleneck_hit"] is True


def test_incumbent_a_matches_reth_dual_deep_whale_zero_wei() -> None:
    """Incumbent A must match canonical ``reth_dual_deep_whale`` to exact 0 wei."""
    cl, ws, cv = _make_baseline_bundle()
    surges = (24 * WAD, 56 * WAD)
    fees = (100_000_000, 500_000_000)

    tri_rep = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=surges,
        base_fees_wei=fees,
        ekubo_per_crossed_tick_gas=15_000,
        wsteth_per_crossed_tick_gas=20_000,
        min_dual_leg_reth_wei=100_000_000_000_000_000,
    )
    dual_rep = analyze_dual_deep_whale_splits(
        cl_probe=cl,
        wsteth_pools=ws,
        surge_deposits_eth_wei=surges,
        base_fees_wei=fees,
        ekubo_per_crossed_tick_gas=15_000,
        wsteth_per_crossed_tick_gas=20_000,
        min_dual_leg_reth_wei=100_000_000_000_000_000,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(tri_rep)
    assert dual_mod.verify_dual_deep_whale_report(dual_rep)

    for tri_s, dual_s in zip(
        tri_rep["per_surge_results"], dual_rep["per_surge_results"], strict=True
    ):
        for tri_r, dual_r in zip(tri_s["regimes"], dual_s["regimes"], strict=True):
            a_tri = tri_r["strategies"][mod.STRATEGY_INCUMBENT_A]
            a_dual = dual_r["strategies"][dual_mod.STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            assert a_tri["feasible"] == a_dual["feasible"]
            assert a_tri["ekubo_direct_reth_burned_wei"] == a_dual["ekubo_reth_burned_wei"]
            assert a_tri["univ4_reth_burned_wei"] == a_dual["wsteth_reth_burned_wei"]
            assert a_tri["total_eth_in_wei"] == a_dual["total_eth_in_wei"]
            assert a_tri["gross_profit_wei"] == a_dual["gross_profit_wei"]
            assert a_tri["gas_used"] == a_dual["gas_used"]
            assert a_tri["net_profit_wei"] == a_dual["net_profit_wei"]
            assert a_tri["policy_max_bribe_wei"] == a_dual["policy_max_bribe_wei"]


def test_per_crossed_tick_gas_and_min_dual_leg_dust_floor() -> None:
    cl, ws, cv = _make_baseline_bundle()
    dust_floor = 100_000_000_000_000_000  # 0.1 rETH
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000, 1_000_000_000),
        ekubo_per_crossed_tick_gas=18_000,
        wsteth_per_crossed_tick_gas=25_000,
        min_dual_leg_reth_wei=dust_floor,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    assert report["parameters"]["min_dual_leg_reth_wei"] == str(dust_floor)
    for surge in report["per_surge_results"]:
        for cell in surge["regimes"]:
            for name, entry in cell["strategies"].items():
                if not entry["feasible"]:
                    continue
                assert int(entry["ekubo_direct_reth_burned_wei"], 10) >= dust_floor
                if name in (mod.STRATEGY_INCUMBENT_A, mod.STRATEGY_CANDIDATE_C):
                    assert int(entry["univ4_reth_burned_wei"], 10) >= dust_floor
                if name in (mod.STRATEGY_CANDIDATE_B, mod.STRATEGY_CANDIDATE_C):
                    assert int(entry["curve_reth_burned_wei"], 10) >= dust_floor


# ---------------------------------------------------------------------------
# Group 3: Cross-Block Drift & Provenance Binding
# ---------------------------------------------------------------------------


def test_cross_block_drift_wave62_26761117_vs_26761120_recorded_transparently() -> None:
    cl, ws, cv = _make_baseline_bundle()
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    prov = report["provenance"]
    assert prov["cl_probe_block_number"] == 26_761_117
    assert prov["wsteth_pools_block_number"] == 26_761_117
    assert prov["curve_venues_block_number"] == 26_761_120
    assert prov["same_block_cl_and_wsteth"] is True
    assert prov["same_block_all_three"] is False
    assert prov["block_drift_wsteth_vs_cl"] == 0
    assert prov["block_drift_curve_vs_cl"] == 3
    assert prov["block_drift_curve_vs_wsteth"] == 3
    assert prov["cross_block_caveat_required"] is True
    assert report["summary"]["same_block_all_three"] is False
    assert report["summary"]["block_drift_curve_vs_cl"] == 3


def test_same_block_all_three_zero_drift() -> None:
    cl = _make_cl_probe(block_number=BLOCK_CURVE, block_hash=BLOCK_CURVE_HASH)
    ws = _make_wsteth_pools_snapshot(block_number=BLOCK_CURVE, block_hash=BLOCK_CURVE_HASH)
    cv = _make_curve_venues_report(
        block_number=BLOCK_CURVE, block_hash=BLOCK_CURVE_HASH, cl_probe=cl, wsteth_pools=ws
    )
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    prov = report["provenance"]
    assert prov["same_block_all_three"] is True
    assert prov["block_drift_curve_vs_cl"] == 0
    assert prov["block_drift_wsteth_vs_cl"] == 0
    assert prov["block_drift_curve_vs_wsteth"] == 0
    assert prov["cross_block_caveat_required"] is False


def test_conflicting_block_hash_at_identical_block_number_fails_closed() -> None:
    cl = _make_cl_probe(block_number=BLOCK_CURVE, block_hash="0x" + "aa" * 32)
    ws = _make_wsteth_pools_snapshot(block_number=BLOCK_CURVE, block_hash="0x" + "bb" * 32)
    cv = _make_curve_venues_report(block_number=BLOCK_CURVE, block_hash="0x" + "aa" * 32)
    with pytest.raises(ValueError, match="conflicting block_hash"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
        )


def test_exchange_rate_override_and_drift_recording() -> None:
    cl = _make_cl_probe(exchange_rate_wad=RETH_RATE_WAD)
    ws = _make_wsteth_pools_snapshot()
    cv = _make_curve_venues_report(reth_rate_wad=RETH_RATE_WAD + 500_000_000_000_000)
    override_rate = RETH_RATE_WAD + 1_000_000_000_000_000
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        exchange_rate_wad_override=override_rate,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    prov = report["provenance"]
    assert prov["exchange_rate_overridden"] is True
    assert prov["effective_exchange_rate_wad"] == str(override_rate)
    assert prov["exchange_rate_drift_curve_vs_cl_wei"] == "500000000000000"


# ---------------------------------------------------------------------------
# Group 4: Objective EIP-170 Bytecode Verdict (All 4 Branches + Edge Cases)
# ---------------------------------------------------------------------------


def test_verdict_keep_ekubo_univ4_2tx_only() -> None:
    """When Curve quotes are inferior to UniV4, verdict keeps deployed 2-tx executor."""
    cl = _make_cl_probe(ekubo_liquidity=60_000 * WAD)
    ws = _make_wsteth_pools_snapshot(ek_liq=80_000 * WAD, v4_liq=120_000 * WAD)
    # Weak Curve outputs well below UniV4 spot.
    weak_quotes: dict[int, int | None] = {
        1: 830_000_000_000_000_000,
        5: 4_140_000_000_000_000_000,
        10: 8_260_000_000_000_000_000,
        24: 19_600_000_000_000_000_000,
        28: 22_700_000_000_000_000_000,
        56: None,
    }
    cv = _make_curve_venues_report(crypto_quotes=weak_quotes)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    verdict = report["eip170_verdict"]
    assert verdict["curve_adapter_contract_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    assert verdict["bytecode_margin_protected"] is True
    assert verdict["eip170_executor_remaining_bytes"] == 2_429
    assert verdict["estimated_curve_adapter_bytecode_bytes"] == 1_200
    assert verdict["projected_post_adapter_margin_bytes"] == 1_229


def test_verdict_consider_curve_2tx_swap_in_future() -> None:
    """When Curve strongly dominates shallow UniV4 at 28 ETH, 2-tx Curve swap beats 3-tx."""
    cl = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    # Shallow/expensive UniV4 so 2-tx Ekubo+Curve beats both Incumbent A and 3-tx C.
    ws = _make_wsteth_pools_snapshot(ek_liq=80_000 * WAD, v4_liq=4_000 * WAD, v4_tick=300)
    strong_quotes: dict[int, int | None] = {
        1: 870_000_000_000_000_000,
        5: 4_345_000_000_000_000_000,
        10: 8_680_000_000_000_000_000,
        24: 20_800_000_000_000_000_000,
        28: 24_200_000_000_000_000_000,
        56: None,
    }
    cv = _make_curve_venues_report(crypto_quotes=strong_quotes)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
        # 0.5 rETH dust floor penalizes weak UniV4 in 3-tx Candidate C.
        min_dual_leg_reth_wei=500_000_000_000_000_000,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    verdict = report["eip170_verdict"]
    assert verdict["curve_adapter_contract_verdict"] == (
        mod.VERDICT_CONSIDER_CURVE_2TX_SWAP_IN_FUTURE
    )
    assert int(verdict["qualifying_max_candidate_b_gain_wei"], 10) >= (
        mod.DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD
    )
    assert int(verdict["qualifying_max_candidate_b_gain_wei"], 10) >= int(
        verdict["qualifying_max_candidate_c_gain_wei"], 10
    )


def test_verdict_evaluate_curve_adapter_bytecode_budget() -> None:
    """When deep 3-tx Curve clears >= 0.005 ETH cleanly with no first-hop bottleneck."""
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    ws = _make_wsteth_pools_snapshot(
        ek_liq=400_000 * WAD, ek_lower_tick_spans=12, v4_liq=15_000 * WAD, v4_tick=595
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD, 84 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    verdict = report["eip170_verdict"]
    assert verdict["curve_adapter_contract_verdict"] == (
        mod.VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET
    )
    assert verdict["bytecode_margin_protected"] is False
    assert verdict["qualifying_any_ekubo_first_hop_bottleneck"] is False
    assert int(verdict["qualifying_max_candidate_c_gain_wei"], 10) >= (
        mod.DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD
    )


def test_verdict_consider_curve_3tx_adapter_after_fluid_firsthop_on_bottleneck() -> None:
    """When shared Ekubo ETH/wstETH bottleneck constrains 3-tx Curve, wait for Fluid first-hop."""
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    # Tick-capped Ekubo ETH/wstETH (~22 wstETH depth) with competitive UniV4 & deep Curve.
    ws = _make_wsteth_pools_snapshot(
        ek_liq=300_000 * WAD,
        ek_lower_tick_spans=2,
        v4_liq=15_000 * WAD,
        v4_tick=595,
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD, 84 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    verdict = report["eip170_verdict"]
    assert verdict["qualifying_any_ekubo_first_hop_bottleneck"] is True
    assert verdict["curve_adapter_contract_verdict"] == (
        mod.VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP
    )
    assert verdict["bytecode_margin_protected"] is True


def test_verdict_insufficient_eip170_headroom_forces_keep_only() -> None:
    cl = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    ws = _make_wsteth_pools_snapshot(ek_liq=120_000 * WAD, v4_liq=8_000 * WAD)
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(250_000_000,),
        eip170_executor_remaining_bytes=1_000,
        estimated_curve_adapter_bytecode_bytes=1_200,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    verdict = report["eip170_verdict"]
    assert verdict["projected_post_adapter_margin_bytes"] == -200
    assert verdict["curve_adapter_contract_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY


def test_verdict_reference_base_fee_fallback_and_no_qualifying_surges() -> None:
    cl, ws, cv = _make_baseline_bundle()
    # Custom fees without 0.25 Gwei -> picks highest <= 0.25 Gwei (0.20 Gwei); surges all < 28 ETH.
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(10 * WAD, 20 * WAD),
        base_fees_wei=(100_000_000, 200_000_000, 500_000_000),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    assert report["parameters"]["verdict_reference_base_fee_wei"] == "200000000"
    assert report["eip170_verdict"]["qualifying_cell_count"] == 0
    assert report["eip170_verdict"]["curve_adapter_contract_verdict"] == (
        mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    )

    # All fees > 0.25 Gwei -> picks lowest fee (1.0 Gwei).
    report_hi = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(1_000_000_000, 2_000_000_000),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report_hi)
    assert report_hi["parameters"]["verdict_reference_base_fee_wei"] == "1000000000"


# ---------------------------------------------------------------------------
# Group 5: Default Grid, Zero Floats, Non-Authority Flags & Markdown
# ---------------------------------------------------------------------------


def test_default_grid_30_cells_and_locked_non_authority_flags() -> None:
    cl, ws, cv = _make_baseline_bundle()
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    assert report["schema"] == "oasis.reth-tri-deep-curve-eval.v1"
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["rpc_cost_usd_micros"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["summary"]["surge_count"] == 5
    assert report["summary"]["base_fee_count"] == 6
    assert report["summary"]["total_cells"] == 30
    assert report["parameters"]["surge_deposits_eth_wei"] == [
        str(x * WAD) for x in (24, 28, 56, 84, 112)
    ]
    assert report["parameters"]["base_fees_wei"] == [
        "50000000",
        "100000000",
        "250000000",
        "500000000",
        "1000000000",
        "2000000000",
    ]


def test_markdown_renderer_contains_key_sections_and_rejects_tampered_report() -> None:
    cl, ws, cv = _make_baseline_bundle()
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(24 * WAD, 28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000, 1_000_000_000),
    )
    md = mod.render_reth_tri_deep_curve_eval_markdown(report)
    assert "oasis.reth-tri-deep-curve-eval.v1" in md
    assert "Block Drift (Curve vs CL):** `+3`" in md
    assert "curve_wsteth_reth_crypto" in md
    assert "Shared 1st-Hop Slippage" in md
    assert report["eip170_verdict"]["curve_adapter_contract_verdict"] in md

    bad = copy.deepcopy(report)
    bad["shadow_only"] = False
    with pytest.raises(ValueError, match="unverified"):
        mod.render_reth_tri_deep_curve_eval_markdown(bad)


def test_default_curve_gas_configurable() -> None:
    cl, ws, cv = _make_baseline_bundle()
    r_lo = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(1_000_000_000,),
        curve_wsteth_tx_base_gas=400_000,
    )
    r_hi = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(1_000_000_000,),
        curve_wsteth_tx_base_gas=600_000,
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(r_lo)
    assert mod.verify_reth_tri_deep_curve_eval_report(r_hi)
    c_lo = r_lo["per_surge_results"][0]["regimes"][0]["strategies"][mod.STRATEGY_CANDIDATE_C]
    c_hi = r_hi["per_surge_results"][0]["regimes"][0]["strategies"][mod.STRATEGY_CANDIDATE_C]
    assert c_hi["gas_used"] - c_lo["gas_used"] == 200_000
    assert int(c_lo["net_profit_wei"], 10) - int(c_hi["net_profit_wei"], 10) == 200_000 * GWEI


def test_input_validation_rejects_bad_parameters() -> None:
    cl, ws, cv = _make_baseline_bundle()
    with pytest.raises(ValueError, match="unique"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            surge_deposits_eth_wei=(28 * WAD, 28 * WAD),
        )
    with pytest.raises(ValueError, match="unique"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            base_fees_wei=(250_000_000, 250_000_000),
        )
    with pytest.raises(TypeError, match="int"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            curve_wsteth_tx_base_gas=True,
        )
    with pytest.raises(ValueError, match="sha256"):
        mod.evaluate_reth_tri_deep_curve_eval(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            cl_probe_file_sha256="not-a-sha",
        )


def test_multi_v4_pools_snapshot_supported() -> None:
    cl = _make_cl_probe()
    ws = _make_wsteth_pools_snapshot(include_secondary_v4=True)
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    report = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(report)
    assert len(report["provenance"]["univ4_wsteth_reth_pool_ids"]) == 2


# ---------------------------------------------------------------------------
# Group 6: Comprehensive 30-Case Fail-Closed Tamper Matrix
# ---------------------------------------------------------------------------


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    return mod.seal_reth_tri_deep_curve_eval_report(doc)


def _tamper_raw_digest(doc: dict[str, Any]) -> dict[str, Any]:
    doc["summary"]["incumbent_win_count"] += 1
    return doc


def _tamper_wrong_schema(doc: dict[str, Any]) -> dict[str, Any]:
    doc["schema"] = "oasis.reth-tri-deep-curve-eval.v999"
    return _reseal(doc)


def _tamper_wrong_disclaimer(doc: dict[str, Any]) -> dict[str, Any]:
    doc["disclaimer"] = "live trading ready"
    return _reseal(doc)


def _tamper_inject_float(doc: dict[str, Any]) -> dict[str, Any]:
    doc["provenance"]["block_drift_curve_vs_cl"] = 3.0
    return doc


def _tamper_rpc_cost_nonzero(doc: dict[str, Any]) -> dict[str, Any]:
    doc["rpc_cost_usd_micros"] = 1
    return _reseal(doc)


def _tamper_shadow_only_false(doc: dict[str, Any]) -> dict[str, Any]:
    doc["shadow_only"] = False
    return _reseal(doc)


def _tamper_observation_only_false(doc: dict[str, Any]) -> dict[str, Any]:
    doc["observation_only"] = False
    return _reseal(doc)


def _tamper_execution_eligible_true(doc: dict[str, Any]) -> dict[str, Any]:
    doc["execution_eligible"] = True
    return _reseal(doc)


def _tamper_release_permitted_true(doc: dict[str, Any]) -> dict[str, Any]:
    doc["release_permitted"] = True
    return _reseal(doc)


def _tamper_promotion_evaluated_true(doc: dict[str, Any]) -> dict[str, Any]:
    doc["promotion_evaluated"] = True
    return _reseal(doc)


def _tamper_counts_5bps_true(doc: dict[str, Any]) -> dict[str, Any]:
    doc["counts_toward_direct_5bps_gate"] = True
    return _reseal(doc)


def _tamper_nested_unlocked_authority(doc: dict[str, Any]) -> dict[str, Any]:
    doc["summary"]["execution_eligible"] = True
    return _reseal(doc)


def _tamper_extra_top_key(doc: dict[str, Any]) -> dict[str, Any]:
    doc["unexpected"] = 123
    return _reseal(doc)


def _tamper_missing_top_key(doc: dict[str, Any]) -> dict[str, Any]:
    del doc["eip170_verdict"]
    return _reseal(doc)


def _tamper_block_drift_masked(doc: dict[str, Any]) -> dict[str, Any]:
    doc["provenance"]["block_drift_curve_vs_cl"] = 0
    return _reseal(doc)


def _tamper_same_block_lied_true(doc: dict[str, Any]) -> dict[str, Any]:
    doc["provenance"]["same_block_all_three"] = True
    return _reseal(doc)


def _tamper_same_block_conflicting_hash(doc: dict[str, Any]) -> dict[str, Any]:
    doc["provenance"]["curve_venues_block_number"] = doc["provenance"]["cl_probe_block_number"]
    doc["provenance"]["block_drift_curve_vs_cl"] = 0
    doc["provenance"]["block_drift_curve_vs_wsteth"] = 0
    return _reseal(doc)


def _tamper_eval_binding_sha(doc: dict[str, Any]) -> dict[str, Any]:
    doc["provenance"]["eval_binding_sha256"] = "0" * 64
    return _reseal(doc)


def _tamper_projected_margin(doc: dict[str, Any]) -> dict[str, Any]:
    doc["parameters"]["projected_post_adapter_margin_bytes"] = 2_429
    return _reseal(doc)


def _tamper_curve_extrapolation_flag(doc: dict[str, Any]) -> dict[str, Any]:
    doc["curve_ladder_model"]["extrapolation_permitted"] = True
    return _reseal(doc)


def _tamper_curve_knot_over_90pct(doc: dict[str, Any]) -> dict[str, Any]:
    reserve = int(doc["curve_ladder_model"]["reth_reserve_wei"], 10)
    over = (reserve * 9_500) // 10_000
    doc["curve_ladder_model"]["knots"][-1]["reth_out_wei"] = str(over)
    doc["curve_ladder_model"]["knots"][-1]["reserve_utilization_bps"] = 9_500
    doc["curve_ladder_model"]["highest_safe_knot_reth_out_wei"] = str(over)
    return _reseal(doc)


def _tamper_strategy_extrapolates_curve(doc: dict[str, Any]) -> dict[str, Any]:
    max_safe = int(doc["curve_ladder_model"]["highest_safe_knot_reth_out_wei"], 10)
    entry = doc["per_surge_results"][-1]["regimes"][0]["strategies"][mod.STRATEGY_CANDIDATE_B]
    entry["curve_reth_burned_wei"] = str(max_safe + 1)
    return _reseal(doc)


def _tamper_curve_wsteth_in_mismatch(doc: dict[str, Any]) -> dict[str, Any]:
    entry = doc["per_surge_results"][-1]["regimes"][0]["strategies"][mod.STRATEGY_CANDIDATE_B]
    w_c = int(entry["curve_wsteth_in_wei"], 10)
    entry["curve_wsteth_in_wei"] = str(w_c - 1)
    entry["total_wsteth_first_hop_wei"] = str(w_c - 1)
    return _reseal(doc)


def _tamper_shared_slippage_zeroed(doc: dict[str, Any]) -> dict[str, Any]:
    cell = doc["per_surge_results"][-1]["regimes"][0]
    entry = cell["strategies"][mod.STRATEGY_CANDIDATE_C]
    entry["shared_first_hop_marginal_slippage_wei"] = "0"
    cell["shared_first_hop_marginal_slippage_wei"] = "0"
    return _reseal(doc)


def _tamper_shared_first_hop_sum(doc: dict[str, Any]) -> dict[str, Any]:
    entry = doc["per_surge_results"][-1]["regimes"][0]["strategies"][mod.STRATEGY_CANDIDATE_C]
    tx3 = int(entry["tx3_eth_in_wei"], 10)
    entry["tx3_eth_in_wei"] = str(tx3 - 10)
    return _reseal(doc)


def _tamper_gas_cost(doc: dict[str, Any]) -> dict[str, Any]:
    entry = doc["per_surge_results"][0]["regimes"][0]["strategies"][mod.STRATEGY_INCUMBENT_A]
    entry["gas_cost_wei"] = "0"
    return _reseal(doc)


def _tamper_best_strategy_winner(doc: dict[str, Any]) -> dict[str, Any]:
    cell = doc["per_surge_results"][0]["regimes"][0]
    cell["best_strategy"] = (
        mod.STRATEGY_CANDIDATE_B
        if cell["best_strategy"] != mod.STRATEGY_CANDIDATE_B
        else mod.STRATEGY_INCUMBENT_A
    )
    return _reseal(doc)


def _tamper_contract_verdict(doc: dict[str, Any]) -> dict[str, Any]:
    cur = doc["eip170_verdict"]["curve_adapter_contract_verdict"]
    flipped = (
        mod.VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET
        if cur != mod.VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET
        else mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    )
    doc["eip170_verdict"]["curve_adapter_contract_verdict"] = flipped
    doc["summary"]["curve_adapter_contract_verdict"] = flipped
    return _reseal(doc)


def _tamper_summary_win_count(doc: dict[str, Any]) -> dict[str, Any]:
    doc["summary"]["candidate_c_win_count"] += 1
    return _reseal(doc)


def _tamper_non_ascending_surges(doc: dict[str, Any]) -> dict[str, Any]:
    doc["parameters"]["surge_deposits_eth_wei"].reverse()
    return _reseal(doc)


_TAMPER_CASES: list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = [
    ("raw_digest_mismatch", _tamper_raw_digest),
    ("wrong_schema_resealed", _tamper_wrong_schema),
    ("wrong_disclaimer_resealed", _tamper_wrong_disclaimer),
    ("float_injected", _tamper_inject_float),
    ("rpc_cost_nonzero_resealed", _tamper_rpc_cost_nonzero),
    ("shadow_only_false_resealed", _tamper_shadow_only_false),
    ("observation_only_false_resealed", _tamper_observation_only_false),
    ("execution_eligible_true_resealed", _tamper_execution_eligible_true),
    ("release_permitted_true_resealed", _tamper_release_permitted_true),
    ("promotion_evaluated_true_resealed", _tamper_promotion_evaluated_true),
    ("counts_5bps_true_resealed", _tamper_counts_5bps_true),
    ("nested_unlocked_authority_resealed", _tamper_nested_unlocked_authority),
    ("extra_top_key_resealed", _tamper_extra_top_key),
    ("missing_top_key_resealed", _tamper_missing_top_key),
    ("block_drift_masked_resealed", _tamper_block_drift_masked),
    ("same_block_lied_true_resealed", _tamper_same_block_lied_true),
    ("same_block_conflicting_hash_resealed", _tamper_same_block_conflicting_hash),
    ("eval_binding_sha_tampered_resealed", _tamper_eval_binding_sha),
    ("projected_margin_tampered_resealed", _tamper_projected_margin),
    ("curve_extrapolation_flag_resealed", _tamper_curve_extrapolation_flag),
    ("curve_knot_over_90pct_resealed", _tamper_curve_knot_over_90pct),
    ("strategy_extrapolates_curve_resealed", _tamper_strategy_extrapolates_curve),
    ("curve_wsteth_in_mismatch_resealed", _tamper_curve_wsteth_in_mismatch),
    ("shared_slippage_zeroed_resealed", _tamper_shared_slippage_zeroed),
    ("shared_first_hop_sum_resealed", _tamper_shared_first_hop_sum),
    ("gas_cost_tampered_resealed", _tamper_gas_cost),
    ("best_strategy_winner_tampered_resealed", _tamper_best_strategy_winner),
    ("contract_verdict_tampered_resealed", _tamper_contract_verdict),
    ("summary_win_count_tampered_resealed", _tamper_summary_win_count),
    ("non_ascending_surges_resealed", _tamper_non_ascending_surges),
]


@pytest.fixture(scope="module")
def _tamper_base_report() -> dict[str, Any]:
    cl = _make_cl_probe(ekubo_liquidity=22_000 * WAD)
    ws = _make_wsteth_pools_snapshot(
        ek_liq=400_000 * WAD, ek_lower_tick_spans=12, v4_liq=15_000 * WAD, v4_tick=595
    )
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    base = mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_curve_eval_report(base)
    return base


@pytest.mark.parametrize(("case_name", "mutator"), _TAMPER_CASES, ids=[c[0] for c in _TAMPER_CASES])
def test_verify_report_rejects_tamper(
    case_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    _tamper_base_report: dict[str, Any],
) -> None:
    tampered = mutator(copy.deepcopy(_tamper_base_report))
    assert mod.verify_reth_tri_deep_curve_eval_report(tampered) is False, (
        f"tamper case {case_name!r} was not rejected"
    )


def test_compute_curve_adapter_contract_verdict_all_four_branches() -> None:
    thresh = mod.DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD
    # 1. Clean 3-tx win >= threshold without bottleneck -> evaluate bytecode budget.
    assert (
        mod.compute_curve_adapter_contract_verdict(
            qualifying_cell_count=3,
            qualifying_max_candidate_b_gain_wei=10**15,
            qualifying_max_candidate_c_gain_wei=thresh,
            qualifying_max_c_unshared_potential_wei=thresh + 10**15,
            qualifying_any_ekubo_first_hop_bottleneck=False,
            min_net_gain_wei_threshold=thresh,
            projected_post_adapter_margin_bytes=1_229,
        )
        == mod.VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET
    )
    # 2. 3-tx below threshold ONLY due to shared first-hop slippage -> wait for Fluid first-hop.
    assert (
        mod.compute_curve_adapter_contract_verdict(
            qualifying_cell_count=3,
            qualifying_max_candidate_b_gain_wei=10**15,
            qualifying_max_candidate_c_gain_wei=thresh - 10**15,
            qualifying_max_c_unshared_potential_wei=thresh + 10**15,
            qualifying_any_ekubo_first_hop_bottleneck=False,
            min_net_gain_wei_threshold=thresh,
            projected_post_adapter_margin_bytes=1_229,
        )
        == mod.VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP
    )
    # 3. 2-tx Curve beats 3-tx and clears threshold -> consider Curve 2-tx swap.
    assert (
        mod.compute_curve_adapter_contract_verdict(
            qualifying_cell_count=3,
            qualifying_max_candidate_b_gain_wei=thresh + 2 * 10**15,
            qualifying_max_candidate_c_gain_wei=thresh + 10**15,
            qualifying_max_c_unshared_potential_wei=thresh + 10**15,
            qualifying_any_ekubo_first_hop_bottleneck=False,
            min_net_gain_wei_threshold=thresh,
            projected_post_adapter_margin_bytes=1_229,
        )
        == mod.VERDICT_CONSIDER_CURVE_2TX_SWAP_IN_FUTURE
    )
    # 4. Neither clears threshold nor blocked by shared first-hop -> keep deployed 2-tx.
    assert (
        mod.compute_curve_adapter_contract_verdict(
            qualifying_cell_count=3,
            qualifying_max_candidate_b_gain_wei=10**15,
            qualifying_max_candidate_c_gain_wei=2 * 10**15,
            qualifying_max_c_unshared_potential_wei=3 * 10**15,
            qualifying_any_ekubo_first_hop_bottleneck=False,
            min_net_gain_wei_threshold=thresh,
            projected_post_adapter_margin_bytes=1_229,
        )
        == mod.VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    )


# ---------------------------------------------------------------------------
# Group 7: CLI End-to-End, Symlink/Overwrite Guards & AST Code-Standard Gates
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


def test_cli_end_to_end_json_and_markdown_atomic_outputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cl, ws, cv = _make_baseline_bundle()
    cl_path = _write_json(tmp_path.joinpath("cl_probe.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("wsteth_pools.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("curve_venues.json"), cv)
    out_json = tmp_path.joinpath("out", "tri_eval.json")
    out_md = tmp_path.joinpath("out", "tri_eval.md")

    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--surge-deposits-eth",
            "24,28,56",
            "--base-fees-gwei",
            "0.25,1.0",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    stdout_doc = strict_json_loads(captured.out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["schema"] == mod.TRI_DEEP_CURVE_EVAL_SCHEMA
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False

    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    _assert_no_floats(written)
    assert mod.verify_reth_tri_deep_curve_eval_report(written)
    assert written["provenance"]["cl_probe_file_sha256"] is not None
    assert written["provenance"]["wsteth_pools_file_sha256"] is not None
    assert written["provenance"]["curve_venues_file_sha256"] is not None
    assert (os.stat(out_json).st_mode & 0o777) == 0o644
    assert (os.stat(out_md).st_mode & 0o777) == 0o644
    assert mod.TRI_DEEP_CURVE_EVAL_SCHEMA in out_md.read_text(encoding="utf-8")


def test_cli_refuses_overwrite_existing_output_json_and_md(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cl, ws, cv = _make_baseline_bundle()
    cl_path = _write_json(tmp_path.joinpath("cl.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("ws.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("cv.json"), cv)
    existing_json = tmp_path.joinpath("existing.json")
    existing_json.write_text("sentinel-json", encoding="utf-8")

    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(existing_json),
        ]
    )
    assert rc == 2
    assert existing_json.read_text(encoding="utf-8") == "sentinel-json"
    assert "overwrite" in capsys.readouterr().err

    existing_md = tmp_path.joinpath("existing.md")
    existing_md.write_text("sentinel-md", encoding="utf-8")
    fresh_json = tmp_path.joinpath("fresh.json")
    rc2 = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(fresh_json),
            "--output-md",
            str(existing_md),
        ]
    )
    assert rc2 == 2
    assert not fresh_json.exists()
    assert existing_md.read_text(encoding="utf-8") == "sentinel-md"


def test_cli_refuses_symlink_inputs_outputs_and_parents(tmp_path: Path) -> None:
    cl, ws, cv = _make_baseline_bundle()
    cl_path = _write_json(tmp_path.joinpath("cl.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("ws.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("cv.json"), cv)

    # 1. Symlink input
    cl_link = tmp_path.joinpath("cl_link.json")
    cl_link.symlink_to(cl_path)
    out1 = tmp_path.joinpath("out1.json")
    rc1 = cli.main(
        [
            "--cl-probe-json",
            str(cl_link),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(out1),
        ]
    )
    assert rc1 == 2
    assert not out1.exists()

    # 2. Symlink output parent directory
    real_dir = tmp_path.joinpath("real_dir")
    real_dir.mkdir()
    link_dir = tmp_path.joinpath("link_dir")
    link_dir.symlink_to(real_dir)
    rc2 = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(link_dir.joinpath("out.json")),
        ]
    )
    assert rc2 == 2
    assert not real_dir.joinpath("out.json").exists()

    # 3. Dangling symlink output target
    dangling = tmp_path.joinpath("dangling_out.json")
    dangling.symlink_to(tmp_path.joinpath("nonexistent_target.json"))
    rc3 = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(dangling),
        ]
    )
    assert rc3 == 2


def test_cli_refuses_same_output_and_input_output_aliasing(tmp_path: Path) -> None:
    cl, ws, cv = _make_baseline_bundle()
    cl_path = _write_json(tmp_path.joinpath("cl.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("ws.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("cv.json"), cv)

    same_out = tmp_path.joinpath("same.out")
    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(same_out),
            "--output-md",
            str(same_out),
        ]
    )
    assert rc == 2
    assert not same_out.exists()


def test_cli_rejects_tampered_input_without_writing_outputs(tmp_path: Path) -> None:
    cl, ws, cv = _make_baseline_bundle()
    bad_cv = copy.deepcopy(cv)
    bad_cv["rpc_cost_usd_micros"] = 5
    cl_path = _write_json(tmp_path.joinpath("cl.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("ws.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("bad_cv.json"), bad_cv)
    out_json = tmp_path.joinpath("never_written.json")

    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 2
    assert not out_json.exists()


def test_cli_custom_flags_dust_floor_tick_gas_and_curve_gas(tmp_path: Path) -> None:
    cl, ws, cv = _make_baseline_bundle()
    cl_path = _write_json(tmp_path.joinpath("cl.json"), cl)
    ws_path = _write_json(tmp_path.joinpath("ws.json"), ws)
    cv_path = _write_json(tmp_path.joinpath("cv.json"), cv)
    out_json = tmp_path.joinpath("custom.json")

    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--curve-venues-json",
            str(cv_path),
            "--surge-deposits-eth",
            "28,56",
            "--base-fees-gwei",
            "0.25",
            "--curve-wsteth-tx-base-gas",
            "510000",
            "--ekubo-per-crossed-tick-gas",
            "12000",
            "--wsteth-per-crossed-tick-gas",
            "15000",
            "--min-dual-leg-reth-wei",
            "100000000000000000",
            "--min-net-gain-wei-threshold",
            "10000000000000000",
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 0
    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert mod.verify_reth_tri_deep_curve_eval_report(written)
    assert written["parameters"]["curve_wsteth_tx_base_gas"] == 510_000
    assert written["parameters"]["ekubo_per_crossed_tick_gas"] == 12_000
    assert written["parameters"]["wsteth_per_crossed_tick_gas"] == 15_000
    assert written["parameters"]["min_dual_leg_reth_wei"] == "100000000000000000"
    assert written["parameters"]["min_net_gain_wei_threshold"] == "10000000000000000"


def test_ast_code_standards_zero_future_assert_float_div_and_network() -> None:
    """Enforce Python 3.15 standards, 0-float, 0-assert, 0-div, and 0-RPC via AST."""
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath("src", "oasis_agent", "fastpath", "reth_tri_deep_curve_eval.py")
    cli_path = root.joinpath("scripts", "analyze_reth_tri_deep_curve_eval.py")
    test_path = Path(__file__).resolve()

    banned_net_modules = frozenset({"httpx", "requests", "urllib", "socket", "web3", "aiohttp"})

    # 1. Zero __future__ imports in all 3 new files (checked cleanly via AST).
    for path in (src_path, cli_path, test_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"

    # 2. Zero assert, zero float literals/calls, zero true-div (/), zero network in src & scripts.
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
                    assert top not in banned_net_modules, f"banned network import {top} in {path}"
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in banned_net_modules, f"banned network import {top} in {path}"
        assert "dotenv" not in source.lower()
        assert "private_key" not in source.lower()
