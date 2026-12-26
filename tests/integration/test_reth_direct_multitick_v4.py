"""Differential test of multi-tick direct ETH/rETH quotes against locked v4-core PoolManager."""

import json
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from eth_abi.abi import encode

from oasis_agent.fastpath.cl_depth_quote import calculate_univ4_swap_fee
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.reth_direct_multitick import (
    MULTITICK_BOUNDARY_STATUS,
    build_multitick_pool_ladder,
    evaluate_frozen_multitick_curve,
    multitick_ladder_plan,
    quote_pool_multitick_exact_out,
)
from oasis_agent.uniswap_v4.liquidity_math import amount1_delta, sqrt_price_at_tick
from tests.unit.test_reth_direct_quotes import _pools

_ROOT = Path(__file__).resolve().parents[2]
_CORE = _ROOT / "contracts/node_modules/@uniswap/v4-core"
_FIXTURE = _ROOT / "tests/fixtures/RethDirectMultiTickQuote.t.sol"
_SCENARIO_ABI = (
    "(uint24,int24,uint24,uint160,int24,uint128,"
    "(int24,int24,int256)[],(int24,int128)[],(uint256,uint256,uint160,int24,bool)[])[]"
)


def _derive_pool_positions(
    *,
    pool_template: dict[str, Any],
    tick: int,
    sqrt_price_x96: int,
    protocol_fee: int,
    positions: list[tuple[int, int, int]],
    truncate_verified_ticks: int | None = None,
) -> tuple[
    dict[str, Any],
    list[TickLiquidityDelta],
    list[tuple[int, int]],
    int,
]:
    """Compute exact PoolManager active liquidity and descending initialized tick deltas."""
    lp = pool_template["lp_fee_pips"]
    spacing = pool_template["tick_spacing"]
    swap_fee = calculate_univ4_swap_fee(lp, protocol_fee, zero_for_one=True)

    active_liquidity = 0
    net_by_tick: dict[int, int] = defaultdict(int)
    for tick_lower, tick_upper, liq in positions:
        if tick_lower <= tick < tick_upper:
            active_liquidity += liq
        net_by_tick[tick_lower] += liq
        net_by_tick[tick_upper] -= liq

    active_lower = (tick // spacing) * spacing
    all_tick_checks = sorted(net_by_tick.items())
    downward_ticks = [
        TickLiquidityDelta(tick=t, liquidity_net=net)
        for t, net in sorted(net_by_tick.items(), reverse=True)
        if t <= active_lower
    ]
    if truncate_verified_ticks is not None:
        downward_ticks = downward_ticks[:truncate_verified_ticks]

    pool_state = dict(
        pool_template,
        liquidity=active_liquidity,
        tick=tick,
        sqrt_price_x96=sqrt_price_x96,
        protocol_fee=protocol_fee,
        swap_fee_pips=swap_fee,
    )
    return pool_state, downward_ticks, all_tick_checks, active_liquidity


def _build_scenario_vectors(
    pool_state: dict[str, Any],
    verified_ticks: list[TickLiquidityDelta],
    requested_sizes: list[int],
    *,
    include_partial_plus_one: bool,
) -> tuple[list[tuple[int, int, int, int, bool]], int]:
    """Build ladder, verify 0-wei curve agreement, and return encoded Solidity swap vectors."""
    pool_id = pool_state["pool_id"]
    max_ticks = max(8, len(verified_ticks))
    # Build a multi-tick ladder with extreme upper rung to force exact depth-limit bisection.
    plan = multitick_ladder_plan(1, (1, (1 << 126)), max_ticks_per_pool=max_ticks)
    ladder = build_multitick_pool_ladder([pool_state], {pool_id: verified_ticks}, plan)
    curve = ladder["curves"][pool_id]
    assert curve is not None
    depth_limit = curve["multi_tick_depth_limit"]
    assert depth_limit is not None
    limit_wei = int(depth_limit["reth_out_wei"])
    assert int(depth_limit["next_reth_out_wei"]) == limit_wei + 1
    assert depth_limit["next_status"] == MULTITICK_BOUNDARY_STATUS

    # Confirm exact +1 wei rejection in Python direct quote AND frozen curve evaluator.
    boundary_quote = quote_pool_multitick_exact_out(
        pool_state, verified_ticks, limit_wei + 1, max_ticks=max_ticks
    )
    assert boundary_quote["status"] == MULTITICK_BOUNDARY_STATUS
    assert boundary_quote["eth_in_wei"] is None

    # Deduplicate and sort quoted sizes, always testing exact limit - 1 and exact limit.
    quoted_sizes = sorted(
        {
            *(sz for sz in requested_sizes if 1 <= sz <= limit_wei),
            max(1, limit_wei - 1),
            limit_wei,
        }
    )
    vectors: list[tuple[int, int, int, int, bool]] = []
    for size in quoted_sizes:
        quote = quote_pool_multitick_exact_out(
            pool_state, verified_ticks, size, max_ticks=max_ticks
        )
        assert quote["status"] == "quoted", f"expected quoted for {size}, got {quote}"
        eth_in = quote["eth_in_wei"]
        assert type(eth_in) is int
        if size > 1:
            curve_cost = evaluate_frozen_multitick_curve(pool_id, curve, size)
            assert curve_cost == eth_in, "frozen curve must match direct quote to 0 wei"
        vectors.append(
            (
                size,
                eth_in,
                int(quote["final_sqrt_price"]),
                int(quote["final_tick"]),
                False,
            )
        )

    if include_partial_plus_one:
        vectors.append((limit_wei + 1, 0, 0, 0, True))

    return vectors, limit_wei


def _build_all_scenarios() -> tuple[list[tuple[Any, ...]], int]:
    templates = {p["pool_id"]: p for p in _pools()[2:4]}
    e8_template = templates[UNIV4_E8CD99D0_POOL_ID]
    c1_template = templates[UNIV4_C1ACF514_POOL_ID]

    scenarios: list[tuple[Any, ...]] = []
    total_exact_vectors = 0

    # (a) 0xe8cd99d0 thin active tick (~0.002516 rETH, L=12,664,809,691,715,895,223,
    #     fee=500, tickSpacing=10, protocolFee=125 pips zeroForOne / 875 pips oneForZero)
    #     backed by 3 deeper initialized ticks unlocking 0.005, 0.05, 0.5, 2.0 rETH (2-4 crossings).
    e8_active_liq = 12_664_809_691_715_895_223
    e8_tick = -1_526
    e8_low_sqrt = sqrt_price_at_tick(-1_530)
    # Choose exact sqrt_price_x96 inside [-1526, -1525) giving ~0.0025158 rETH active capacity.
    e8_sqrt = e8_low_sqrt + ((2_515_809_146_609_446 << 96) // e8_active_liq)
    assert sqrt_price_at_tick(e8_tick) <= e8_sqrt < sqrt_price_at_tick(e8_tick + 1)
    e8_proto = 125 | (875 << 12)
    e8_positions = [
        (-1_530, -1_510, e8_active_liq),
        (-1_540, -1_530, 220_000_000_000_000_000_000),
        (-1_560, -1_540, 1_200_000_000_000_000_000_000),
        (-1_600, -1_560, 1_800_000_000_000_000_000_000),
    ]
    e8_pool, e8_ticks, e8_checks, e8_init_liq = _derive_pool_positions(
        pool_template=e8_template,
        tick=e8_tick,
        sqrt_price_x96=e8_sqrt,
        protocol_fee=e8_proto,
        positions=e8_positions,
    )
    cap_e8_0 = amount1_delta(sqrt_price_at_tick(-1_530), e8_sqrt, e8_active_liq, round_up=False)
    cap_e8_1 = amount1_delta(
        sqrt_price_at_tick(-1_540),
        sqrt_price_at_tick(-1_530),
        220_000_000_000_000_000_000,
        round_up=False,
    )
    e8_sizes = [
        1,
        10**15,
        cap_e8_0 - 1,
        cap_e8_0,
        cap_e8_0 + 1,
        5 * 10**15,  # 0.005 rETH (1 crossing)
        5 * 10**16,  # 0.05 rETH (1 crossing)
        cap_e8_0 + cap_e8_1,
        cap_e8_0 + cap_e8_1 + 1,
        5 * 10**17,  # 0.5 rETH (2 crossings)
        10**18,  # 1.0 rETH (2 crossings)
        2 * 10**18,  # 2.0 rETH (3 crossings)
        4 * 10**18,  # 4.0 rETH (3 crossings)
    ]
    e8_vectors, e8_limit = _build_scenario_vectors(
        e8_pool, e8_ticks, e8_sizes, include_partial_plus_one=True
    )
    assert e8_limit > 4 * 10**18
    # Confirm 2.0 rETH genuinely crosses 3 ticks and exact limit crosses 4 ticks.
    assert quote_pool_multitick_exact_out(e8_pool, e8_ticks, 2 * 10**18)["ticks_crossed"] == 3
    assert quote_pool_multitick_exact_out(e8_pool, e8_ticks, e8_limit)["ticks_crossed"] == 4
    total_exact_vectors += sum(1 for v in e8_vectors if not v[4])
    scenarios.append(
        (
            500,
            10,
            e8_proto,
            e8_sqrt,
            e8_tick,
            e8_init_liq,
            e8_positions,
            e8_checks,
            e8_vectors,
        )
    )

    # (b) 0xc1acf514 (fee=20500, tickSpacing=205, protocolFee=1000 pips zeroForOne / 250 oneForZero)
    #     crossing 2-3 ticks WITH A ZERO-LIQUIDITY GAP TICK [-1640, -1435] IN BETWEEN!
    c1_tick = -1_321
    c1_sqrt = (sqrt_price_at_tick(c1_tick) + sqrt_price_at_tick(c1_tick + 1)) // 2
    c1_proto = 1_000 | (250 << 12)
    c1_l0 = 600_000_000_000_000_000_000
    c1_l1 = 900_000_000_000_000_000_000
    c1_l2 = 500_000_000_000_000_000_000
    c1_positions = [
        (-1_435, -1_025, c1_l0),
        # Zero-liquidity gap on [-1640, -1435] (L = 0!)
        (-1_845, -1_640, c1_l1),
        (-2_255, -1_845, c1_l2),
    ]
    c1_pool, c1_ticks, c1_checks, c1_init_liq = _derive_pool_positions(
        pool_template=c1_template,
        tick=c1_tick,
        sqrt_price_x96=c1_sqrt,
        protocol_fee=c1_proto,
        positions=c1_positions,
    )
    cap_c1_0 = amount1_delta(sqrt_price_at_tick(-1_435), c1_sqrt, c1_l0, round_up=False)
    cap_c1_1 = amount1_delta(
        sqrt_price_at_tick(-1_845), sqrt_price_at_tick(-1_640), c1_l1, round_up=False
    )
    c1_sizes = [
        10**17,
        10**18,
        cap_c1_0 - 1,
        cap_c1_0,
        cap_c1_0 + 1,  # Crosses -1435, jumps zero-liquidity gap [-1640, -1435], crosses -1640!
        5 * 10**18,
        cap_c1_0 + cap_c1_1,
        cap_c1_0 + cap_c1_1 + 1,
        15 * 10**18,
    ]
    c1_vectors, c1_limit = _build_scenario_vectors(
        c1_pool, c1_ticks, c1_sizes, include_partial_plus_one=True
    )
    # Crossing the gap at cap_c1_0 + 1 must cross BOTH -1435 and -1640 (2 ticks crossed).
    assert quote_pool_multitick_exact_out(c1_pool, c1_ticks, cap_c1_0 + 1)["ticks_crossed"] == 2
    assert quote_pool_multitick_exact_out(c1_pool, c1_ticks, 15 * 10**18)["ticks_crossed"] == 3
    assert c1_limit > 15 * 10**18
    total_exact_vectors += sum(1 for v in c1_vectors if not v[4])
    scenarios.append(
        (
            20_500,
            205,
            c1_proto,
            c1_sqrt,
            c1_tick,
            c1_init_liq,
            c1_positions,
            c1_checks,
            c1_vectors,
        )
    )

    # (c) Truncated verified ticks on 0xe8cd99d0: PoolManager has 4 deeper ranges down to -1600,
    #     but Python ONLY receives the top 2 verified ticks (-1530, -1540). Proves Python matches
    #     PoolManager to 0 wei through exact verified limit_2 and NEVER extrapolates to limit_2 + 1!
    e8_trunc_pool, e8_trunc_ticks, e8_trunc_checks, e8_trunc_liq = _derive_pool_positions(
        pool_template=e8_template,
        tick=e8_tick,
        sqrt_price_x96=e8_sqrt,
        protocol_fee=e8_proto,
        positions=e8_positions,
        truncate_verified_ticks=2,
    )
    assert [t.tick for t in e8_trunc_ticks] == [-1_530, -1_540]
    trunc_vectors, trunc_limit = _build_scenario_vectors(
        e8_trunc_pool,
        e8_trunc_ticks,
        [10**15, cap_e8_0, cap_e8_0 + 1, 5 * 10**16],
        include_partial_plus_one=False,
    )
    assert trunc_limit == cap_e8_0 + cap_e8_1
    total_exact_vectors += len(trunc_vectors)
    scenarios.append(
        (
            500,
            10,
            e8_proto,
            e8_sqrt,
            e8_tick,
            e8_trunc_liq,
            e8_positions,
            e8_trunc_checks,
            trunc_vectors,
        )
    )

    # (d) Cross-256-tick bitmap word boundary on 0xe8cd99d0 (tickSpacing=10):
    #     Active tick -1521 is in word -1 (word boundary -2560), while first initialized tick
    #     below it is -2600 in word -2! Proves 0-wei match on Pool.swap word-boundary rounding!
    wb_tick = -1_521
    wb_sqrt = (sqrt_price_at_tick(wb_tick) + sqrt_price_at_tick(wb_tick + 1)) // 2
    wb_proto = 500 | (100 << 12)
    wb_positions = [
        (-2_600, -1_500, 35_000_000_000_000_000_000),
        (-2_700, -2_600, 90_000_000_000_000_000_000),
    ]
    wb_pool, wb_ticks, wb_checks, wb_init_liq = _derive_pool_positions(
        pool_template=e8_template,
        tick=wb_tick,
        sqrt_price_x96=wb_sqrt,
        protocol_fee=wb_proto,
        positions=wb_positions,
    )
    cap_wb_word = amount1_delta(
        sqrt_price_at_tick(-2_560), wb_sqrt, 35_000_000_000_000_000_000, round_up=False
    )
    wb_sizes = [
        10**16,
        cap_wb_word - 1,
        cap_wb_word,
        cap_wb_word + 1,  # Crosses uninitialized word boundary -2560!
        2 * 10**18,  # Crosses -2560 AND initialized -2600!
    ]
    wb_vectors, _ = _build_scenario_vectors(
        wb_pool, wb_ticks, wb_sizes, include_partial_plus_one=True
    )
    # Crossing only uninitialized word boundary -2560 must have ticks_crossed == 0!
    assert quote_pool_multitick_exact_out(wb_pool, wb_ticks, cap_wb_word + 1)["ticks_crossed"] == 0
    assert quote_pool_multitick_exact_out(wb_pool, wb_ticks, 2 * 10**18)["ticks_crossed"] == 1
    total_exact_vectors += sum(1 for v in wb_vectors if not v[4])
    scenarios.append(
        (
            500,
            10,
            wb_proto,
            wb_sqrt,
            wb_tick,
            wb_init_liq,
            wb_positions,
            wb_checks,
            wb_vectors,
        )
    )

    # (e) High-liquidity L > Q96 multi-tick rounding stress test on 0xe8cd99d0:
    #     Verifies cap - 1 rounding down all the way to target price matches PoolManager to 0 wei.
    hi_tick = -1_521
    hi_sqrt = sqrt_price_at_tick(hi_tick) + 777
    hi_proto = 333 | (777 << 12)
    hi_l0 = (1 << 98) + 123_456_789
    hi_l1 = (1 << 97) + 987_654_321
    hi_positions = [
        (-1_530, -1_520, hi_l0),
        (-1_540, -1_530, hi_l1),
    ]
    hi_pool, hi_ticks, hi_checks, hi_init_liq = _derive_pool_positions(
        pool_template=e8_template,
        tick=hi_tick,
        sqrt_price_x96=hi_sqrt,
        protocol_fee=hi_proto,
        positions=hi_positions,
    )
    cap_hi_0 = amount1_delta(sqrt_price_at_tick(-1_530), hi_sqrt, hi_l0, round_up=False)
    hi_sizes = [
        1,
        2,
        10**6,
        cap_hi_0 - 2,
        cap_hi_0 - 1,
        cap_hi_0,
        cap_hi_0 + 1,
        cap_hi_0 + 10**12,
    ]
    hi_vectors, _ = _build_scenario_vectors(
        hi_pool, hi_ticks, hi_sizes, include_partial_plus_one=True
    )
    total_exact_vectors += sum(1 for v in hi_vectors if not v[4])
    scenarios.append(
        (
            500,
            10,
            hi_proto,
            hi_sqrt,
            hi_tick,
            hi_init_liq,
            hi_positions,
            hi_checks,
            hi_vectors,
        )
    )

    # (f) Starting EXACTLY on an initialized tick boundary (sqrt_price_x96 == sqrt(-1530)):
    #     Pool.swap executes a 0-delta crossing at -1530 immediately before stepping downward.
    eq_tick = -1_530
    eq_sqrt = sqrt_price_at_tick(eq_tick)
    eq_proto = 75 | (225 << 12)
    eq_positions = [
        (-1_530, -1_500, 150_000_000_000_000_000_000),
        (-1_550, -1_530, 800_000_000_000_000_000_000),
        (-1_580, -1_550, 1_400_000_000_000_000_000_000),
    ]
    eq_pool, eq_ticks, eq_checks, eq_init_liq = _derive_pool_positions(
        pool_template=e8_template,
        tick=eq_tick,
        sqrt_price_x96=eq_sqrt,
        protocol_fee=eq_proto,
        positions=eq_positions,
    )
    eq_sizes = [1, 10**16, 10**17, 5 * 10**17, 10**18, 2 * 10**18]
    eq_vectors, _ = _build_scenario_vectors(
        eq_pool, eq_ticks, eq_sizes, include_partial_plus_one=True
    )
    # Even 1 wei crosses the initialized boundary tick -1530 immediately.
    assert quote_pool_multitick_exact_out(eq_pool, eq_ticks, 1)["ticks_crossed"] == 1
    total_exact_vectors += sum(1 for v in eq_vectors if not v[4])
    scenarios.append(
        (
            500,
            10,
            eq_proto,
            eq_sqrt,
            eq_tick,
            eq_init_liq,
            eq_positions,
            eq_checks,
            eq_vectors,
        )
    )

    # (g) Starting inside a zero-liquidity active tick (L = 0) backed by deeper ticks below:
    #     Pool.swap skips the empty active region at 0 cost and fills from deeper positions.
    z_tick = -1_321
    z_sqrt = (sqrt_price_at_tick(z_tick) + sqrt_price_at_tick(z_tick + 1)) // 2
    z_proto = 999 | (1 << 12)
    z_positions = [
        (-1_845, -1_640, 750_000_000_000_000_000_000),
        (-2_255, -1_845, 650_000_000_000_000_000_000),
    ]
    z_pool, z_ticks, z_checks, z_init_liq = _derive_pool_positions(
        pool_template=c1_template,
        tick=z_tick,
        sqrt_price_x96=z_sqrt,
        protocol_fee=z_proto,
        positions=z_positions,
    )
    assert z_init_liq == 0
    z_sizes = [1, 10**17, 10**18, 5 * 10**18, 10 * 10**18]
    z_vectors, _ = _build_scenario_vectors(z_pool, z_ticks, z_sizes, include_partial_plus_one=True)
    assert quote_pool_multitick_exact_out(z_pool, z_ticks, 1)["ticks_crossed"] == 1
    total_exact_vectors += sum(1 for v in z_vectors if not v[4])
    scenarios.append(
        (
            20_500,
            205,
            z_proto,
            z_sqrt,
            z_tick,
            z_init_liq,
            z_positions,
            z_checks,
            z_vectors,
        )
    )

    return scenarios, total_exact_vectors


def _prepare_forge_project(tmp_path: Path, cases_bytes: bytes) -> None:
    assert json.loads((_CORE / "package.json").read_bytes())["version"] == "1.0.2"
    shutil.copytree(
        _CORE / "src",
        tmp_path / "src",
        ignore=shutil.ignore_patterns("test"),
    )
    solmate_auth = tmp_path / "lib/solmate/src/auth"
    solmate_auth.mkdir(parents=True)
    shutil.copyfile(_CORE / "lib/solmate/src/auth/Owned.sol", solmate_auth / "Owned.sol")
    (tmp_path / "test").mkdir()
    shutil.copyfile(_FIXTURE, tmp_path / "test" / _FIXTURE.name)
    (tmp_path / "cases.bin").write_bytes(cases_bytes)
    (tmp_path / "foundry.toml").write_text(
        '[profile.default]\nsrc="src"\ntest="test"\nsolc_version="0.8.26"\n'
        'evm_version="cancun"\noptimizer=true\noptimizer_runs=200\n'
        'remappings=["solmate/=lib/solmate/"]\n'
        'fs_permissions=[{access="read",path="./cases.bin"}]\n'
    )


def _run_forge(project_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "forge",
            "test",
            "--offline",
            "--color",
            "never",
            "--match-contract",
            "RethDirectMultiTickQuoteTest",
        ],
        cwd=project_dir,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_multitick_exact_output_matches_v4_pool_manager_zero_wei(tmp_path: Path) -> None:
    """Prove 0-wei exact match on all multi-tick PoolManager swaps and +1 wei negative control."""
    scenarios, total_exact_vectors = _build_all_scenarios()
    assert len(scenarios) == 7
    assert total_exact_vectors >= 60

    _prepare_forge_project(tmp_path, encode([_SCENARIO_ABI], [scenarios]))
    result = _run_forge(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[PASS] test_MultiTickDirectQuotesMatchPoolManager()" in result.stdout

    # Negative control: perturbing one multi-tick vector's expected ETH input by +1 wei MUST fail.
    tampered = list(scenarios)
    first = list(tampered[0])
    bad_vectors = list(first[8])
    v0 = bad_vectors[5]
    bad_vectors[5] = (v0[0], v0[1] + 1, v0[2], v0[3], v0[4])
    first[8] = bad_vectors
    tampered[0] = tuple(first)
    (tmp_path / "cases.bin").write_bytes(encode([_SCENARIO_ABI], [tampered]))

    neg = _run_forge(tmp_path)
    assert neg.returncode != 0, "1-wei perturbation MUST be rejected by PoolManager oracle"
    assert "SwapVectorMismatch(0, 5, 21)" in (neg.stdout + neg.stderr)
