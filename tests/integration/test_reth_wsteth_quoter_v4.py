"""Differential test of wstETH -> rETH UniV4 multi-tick quotes vs locked v4-core 1.0.2."""

import json
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from eth_abi.abi import encode

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import calculate_univ4_swap_fee
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.reth_wsteth_hop import UNIV4_POOL_MANAGER, WSTETH_TOKEN, ZERO_ADDRESS
from oasis_agent.fastpath.reth_wsteth_quoter import (
    MULTITICK_BOUNDARY_STATUS,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    quote_univ4_wsteth_reth_exact_out,
)
from oasis_agent.uniswap_v4.liquidity_math import amount1_delta, sqrt_price_at_tick

_ROOT = Path(__file__).resolve().parents[2]
_CORE = _ROOT / "contracts/node_modules/@uniswap/v4-core"
_FIXTURE = _ROOT / "tests/fixtures/RethWstethTwoHopQuote.t.sol"
_SCENARIO_ABI = (
    "(uint24,int24,uint24,uint160,int24,uint128,"
    "(int24,int24,int256)[],(int24,int128)[],(uint256,uint256,uint160,int24,bool)[])[]"
)

# Observed Ethereum Mainnet slot0 snapshots for primary (0xf24af07c) & secondary (0x5a28ed79).
_PRIMARY_SQRT = 81_864_668_802_076_715_727_670_314_381
_PRIMARY_TICK = 654
_PRIMARY_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
_PRIMARY_LIQ = 100_665_186_451_912_562_370_620

_SECONDARY_SQRT = 81_878_401_383_083_203_901_138_180_977
_SECONDARY_TICK = 658
_SECONDARY_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
_SECONDARY_LIQ = 6_439_470_205_406_877_788_495


def _v4_pool_template(*, primary: bool) -> dict[str, Any]:
    if primary:
        return {
            "pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "venue": UNIV4_WSTETH_RETH_PRIMARY_VENUE,
            "protocol": "univ4",
            "address": UNIV4_POOL_MANAGER,
            "orientation": "wsteth_reth",
            "currency0": WSTETH_TOKEN,
            "currency1": RETH_TOKEN,
            "hooks": ZERO_ADDRESS,
            "lp_fee_pips": UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "fee_pips": UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "tick_spacing": UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            "usable": True,
            "status": "ok",
        }
    return {
        "pool_id": UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "tick_spacing": UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "usable": True,
        "status": "ok",
    }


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


def _find_verified_limit_wei(
    pool_state: dict[str, Any],
    verified_ticks: list[TickLiquidityDelta],
    *,
    max_ticks: int,
) -> int:
    lo = 1
    hi = 1 << 126
    first = quote_univ4_wsteth_reth_exact_out(pool_state, verified_ticks, lo, max_ticks=max_ticks)
    assert first["status"] == "quoted"
    for _ in range(127):
        if hi - lo <= 1:
            break
        mid = (lo + hi) // 2
        res = quote_univ4_wsteth_reth_exact_out(
            pool_state, verified_ticks, mid, max_ticks=max_ticks
        )
        if res["status"] == "quoted":
            lo = mid
        elif res["status"] == MULTITICK_BOUNDARY_STATUS:
            hi = mid
        else:
            raise AssertionError(f"unexpected quote status {res['status']} during bisection")
    assert hi == lo + 1
    assert (
        quote_univ4_wsteth_reth_exact_out(pool_state, verified_ticks, hi, max_ticks=max_ticks)[
            "status"
        ]
        == MULTITICK_BOUNDARY_STATUS
    )
    return lo


def _build_scenario_vectors(
    pool_state: dict[str, Any],
    verified_ticks: list[TickLiquidityDelta],
    requested_sizes: list[int],
    *,
    include_partial_plus_one: bool,
) -> tuple[list[tuple[int, int, int, int, bool]], int]:
    max_ticks = max(8, len(verified_ticks))
    limit_wei = _find_verified_limit_wei(pool_state, verified_ticks, max_ticks=max_ticks)

    quoted_sizes = sorted(
        {
            *(sz for sz in requested_sizes if 1 <= sz <= limit_wei),
            max(1, limit_wei - 1),
            limit_wei,
        }
    )
    vectors: list[tuple[int, int, int, int, bool]] = []
    for size in quoted_sizes:
        quote = quote_univ4_wsteth_reth_exact_out(
            pool_state, verified_ticks, size, max_ticks=max_ticks
        )
        assert quote["status"] == "quoted", f"expected quoted for {size}, got {quote}"
        wsteth_in = quote["wsteth_in_wei"]
        assert type(wsteth_in) is int
        assert quote["input_unit"] == "wstETH_wei"
        assert quote["output_unit"] == "rETH_wei"
        assert quote["counts_toward_direct_5bps_gate"] is False
        assert quote["execution_eligible"] is False
        assert quote["release_permitted"] is False
        assert quote["promotion_evaluated"] is False
        vectors.append(
            (
                size,
                wsteth_in,
                int(quote["final_sqrt_price"]),
                int(quote["final_tick"]),
                False,
            )
        )

    if include_partial_plus_one:
        vectors.append((limit_wei + 1, 0, 0, 0, True))
    return vectors, limit_wei


def _build_all_scenarios() -> tuple[list[tuple[Any, ...]], int]:
    primary_tpl = _v4_pool_template(primary=True)
    secondary_tpl = _v4_pool_template(primary=False)

    scenarios: list[tuple[Any, ...]] = []
    total_exact_vectors = 0

    # (0) Live mainnet primary 0xf24af07c (lpFee=100, ts=1, protocolFee=102425 -> swapFee=125 pips,
    #     tick=654, L=100665.186e18): single-tick + multi-tick across 1..4 ticks!
    p0_positions = [
        (654, 656, _PRIMARY_LIQ),
        (653, 654, 85_000_000_000_000_000_000_000),
        (652, 653, 120_000_000_000_000_000_000_000),
        (650, 652, 60_000_000_000_000_000_000_000),
    ]
    p0_pool, p0_ticks, p0_checks, p0_init_liq = _derive_pool_positions(
        pool_template=primary_tpl,
        tick=_PRIMARY_TICK,
        sqrt_price_x96=_PRIMARY_SQRT,
        protocol_fee=_PRIMARY_PROTO,
        positions=p0_positions,
    )
    assert p0_init_liq == _PRIMARY_LIQ
    assert p0_pool["swap_fee_pips"] == 125
    cap_p0_0 = amount1_delta(sqrt_price_at_tick(654), _PRIMARY_SQRT, _PRIMARY_LIQ, round_up=False)
    cap_p0_1 = amount1_delta(
        sqrt_price_at_tick(653),
        sqrt_price_at_tick(654),
        85_000_000_000_000_000_000_000,
        round_up=False,
    )
    p0_sizes = [
        1,
        10**16,  # 0.01 rETH (single tick)
        10**17,  # 0.10 rETH (single tick)
        10**18,  # 1.00 rETH (single tick)
        cap_p0_0 - 1,
        cap_p0_0,
        cap_p0_0 + 1,  # crosses tick 654 (1 tick crossed)
        5 * 10**18,  # 5.0 rETH (1 tick crossed)
        cap_p0_0 + cap_p0_1,
        cap_p0_0 + cap_p0_1 + 1,  # crosses ticks 654 & 653 (2 ticks crossed)
        10 * 10**18,  # 10.0 rETH (2 ticks crossed)
        15 * 10**18,  # 15.0 rETH (3 ticks crossed)
    ]
    p0_vectors, p0_limit = _build_scenario_vectors(
        p0_pool, p0_ticks, p0_sizes, include_partial_plus_one=True
    )
    assert quote_univ4_wsteth_reth_exact_out(p0_pool, p0_ticks, 15 * 10**18)["ticks_crossed"] == 3
    assert quote_univ4_wsteth_reth_exact_out(p0_pool, p0_ticks, p0_limit)["ticks_crossed"] == 4
    total_exact_vectors += sum(1 for v in p0_vectors if not v[4])
    scenarios.append(
        (
            100,
            1,
            _PRIMARY_PROTO,
            _PRIMARY_SQRT,
            _PRIMARY_TICK,
            p0_init_liq,
            p0_positions,
            p0_checks,
            p0_vectors,
        )
    )

    # (1) Primary 0xf24af07c across 256-tick TickBitmap word boundary at tick 512 (word 2 -> 1)!
    #     Active tick 514 is in word 2 (word_min = 512), first initialized tick below is 505
    #     (word 1), forcing an uninitialized word-boundary step at tick 512.
    wb_tick = 514
    wb_sqrt = (sqrt_price_at_tick(wb_tick) + sqrt_price_at_tick(wb_tick + 1)) // 2
    wb_l0 = 40_000_000_000_000_000_000_000
    wb_l1 = 90_000_000_000_000_000_000_000
    wb_positions = [
        (505, 520, wb_l0),
        (500, 505, wb_l1),
    ]
    wb_pool, wb_ticks, wb_checks, wb_init_liq = _derive_pool_positions(
        pool_template=primary_tpl,
        tick=wb_tick,
        sqrt_price_x96=wb_sqrt,
        protocol_fee=_PRIMARY_PROTO,
        positions=wb_positions,
    )
    cap_wb_word = amount1_delta(sqrt_price_at_tick(512), wb_sqrt, wb_l0, round_up=False)
    cap_wb_to_505 = cap_wb_word + amount1_delta(
        sqrt_price_at_tick(505), sqrt_price_at_tick(512), wb_l0, round_up=False
    )
    wb_sizes = [
        10**17,
        cap_wb_word - 1,
        cap_wb_word,
        cap_wb_word + 1,  # crosses uninitialized word boundary 512 (ticks_crossed == 0!)
        cap_wb_to_505,
        cap_wb_to_505 + 1,  # crosses initialized tick 505 (ticks_crossed == 1!)
    ]
    wb_vectors, _ = _build_scenario_vectors(
        wb_pool, wb_ticks, wb_sizes, include_partial_plus_one=True
    )
    assert (
        quote_univ4_wsteth_reth_exact_out(wb_pool, wb_ticks, cap_wb_word + 1)["ticks_crossed"] == 0
    )
    assert (
        quote_univ4_wsteth_reth_exact_out(wb_pool, wb_ticks, cap_wb_to_505 + 1)["ticks_crossed"]
        == 1
    )
    total_exact_vectors += sum(1 for v in wb_vectors if not v[4])
    scenarios.append(
        (
            100,
            1,
            _PRIMARY_PROTO,
            wb_sqrt,
            wb_tick,
            wb_init_liq,
            wb_positions,
            wb_checks,
            wb_vectors,
        )
    )

    # (2) Live mainnet secondary 0x5a28ed79 (lpFee=2500, ts=25, protocolFee=1638800 -> swapFee=2899,
    #     tick=658, L=6439.47e18) with a ZERO-LIQUIDITY GAP TICK on [625, 650)!
    s2_l1 = 12_000_000_000_000_000_000_000
    s2_l2 = 8_000_000_000_000_000_000_000
    s2_positions = [
        (650, 675, _SECONDARY_LIQ),
        # Zero-liquidity gap on [625, 650) (L = 0!)
        (600, 625, s2_l1),
        (550, 600, s2_l2),
    ]
    s2_pool, s2_ticks, s2_checks, s2_init_liq = _derive_pool_positions(
        pool_template=secondary_tpl,
        tick=_SECONDARY_TICK,
        sqrt_price_x96=_SECONDARY_SQRT,
        protocol_fee=_SECONDARY_PROTO,
        positions=s2_positions,
    )
    assert s2_init_liq == _SECONDARY_LIQ
    assert s2_pool["swap_fee_pips"] == 2_899
    cap_s2_0 = amount1_delta(
        sqrt_price_at_tick(650), _SECONDARY_SQRT, _SECONDARY_LIQ, round_up=False
    )
    cap_s2_1 = amount1_delta(
        sqrt_price_at_tick(600), sqrt_price_at_tick(625), s2_l1, round_up=False
    )
    s2_sizes = [
        1,
        10**17,
        10**18,
        cap_s2_0 - 1,
        cap_s2_0,
        cap_s2_0 + 1,  # crosses 650, jumps zero-liquidity gap [625, 650), crosses 625!
        5 * 10**18,
        cap_s2_0 + cap_s2_1,
        cap_s2_0 + cap_s2_1 + 1,  # crosses 600 (3 ticks crossed)
        20 * 10**18,
    ]
    s2_vectors, _ = _build_scenario_vectors(
        s2_pool, s2_ticks, s2_sizes, include_partial_plus_one=True
    )
    assert quote_univ4_wsteth_reth_exact_out(s2_pool, s2_ticks, cap_s2_0 + 1)["ticks_crossed"] == 2
    assert quote_univ4_wsteth_reth_exact_out(s2_pool, s2_ticks, 20 * 10**18)["ticks_crossed"] == 3
    total_exact_vectors += sum(1 for v in s2_vectors if not v[4])
    scenarios.append(
        (
            2_500,
            25,
            _SECONDARY_PROTO,
            _SECONDARY_SQRT,
            _SECONDARY_TICK,
            s2_init_liq,
            s2_positions,
            s2_checks,
            s2_vectors,
        )
    )

    # (3) Truncated verified ticks on primary 0xf24af07c: PoolManager has 4 bands down to 650,
    #     but Python only sees top 2 verified ticks (654, 653) — 0-wei match through limit_2,
    #     fail-closed multi_tick_boundary at limit_2 + 1!
    t3_pool, t3_ticks, t3_checks, t3_init_liq = _derive_pool_positions(
        pool_template=primary_tpl,
        tick=_PRIMARY_TICK,
        sqrt_price_x96=_PRIMARY_SQRT,
        protocol_fee=_PRIMARY_PROTO,
        positions=p0_positions,
        truncate_verified_ticks=2,
    )
    assert [t.tick for t in t3_ticks] == [654, 653]
    t3_vectors, t3_limit = _build_scenario_vectors(
        t3_pool,
        t3_ticks,
        [10**16, cap_p0_0, cap_p0_0 + 1, 6 * 10**18],
        include_partial_plus_one=False,
    )
    assert t3_limit == cap_p0_0 + cap_p0_1
    total_exact_vectors += len(t3_vectors)
    scenarios.append(
        (
            100,
            1,
            _PRIMARY_PROTO,
            _PRIMARY_SQRT,
            _PRIMARY_TICK,
            t3_init_liq,
            p0_positions,
            t3_checks,
            t3_vectors,
        )
    )

    # (4) Starting EXACTLY on initialized tick boundary 654 on primary 0xf24af07c:
    #     Pool.swap executes 0-delta crossing at 654 immediately before stepping downward.
    eq_tick = 654
    eq_sqrt = sqrt_price_at_tick(eq_tick)
    eq_positions = [
        (654, 656, 50_000_000_000_000_000_000_000),
        (653, 654, 90_000_000_000_000_000_000_000),
        (652, 653, 110_000_000_000_000_000_000_000),
    ]
    eq_pool, eq_ticks, eq_checks, eq_init_liq = _derive_pool_positions(
        pool_template=primary_tpl,
        tick=eq_tick,
        sqrt_price_x96=eq_sqrt,
        protocol_fee=_PRIMARY_PROTO,
        positions=eq_positions,
    )
    eq_vectors, _ = _build_scenario_vectors(
        eq_pool,
        eq_ticks,
        [1, 10**17, 10**18, 5 * 10**18],
        include_partial_plus_one=True,
    )
    assert quote_univ4_wsteth_reth_exact_out(eq_pool, eq_ticks, 1)["ticks_crossed"] == 1
    total_exact_vectors += sum(1 for v in eq_vectors if not v[4])
    scenarios.append(
        (
            100,
            1,
            _PRIMARY_PROTO,
            eq_sqrt,
            eq_tick,
            eq_init_liq,
            eq_positions,
            eq_checks,
            eq_vectors,
        )
    )

    # (5) High-liquidity L > Q96 multi-tick rounding stress test on primary 0xf24af07c:
    #     Exercises cap - 1 rounding down all the way to p_end (final_tick = tick_lower - 1).
    hi_tick = 654
    hi_sqrt = sqrt_price_at_tick(hi_tick) + 777
    hi_l0 = (1 << 98) + 123_456_789
    hi_l1 = (1 << 97) + 987_654_321
    hi_positions = [
        (654, 655, hi_l0),
        (653, 654, hi_l1),
    ]
    hi_pool, hi_ticks, hi_checks, hi_init_liq = _derive_pool_positions(
        pool_template=primary_tpl,
        tick=hi_tick,
        sqrt_price_x96=hi_sqrt,
        protocol_fee=_PRIMARY_PROTO,
        positions=hi_positions,
    )
    cap_hi_0 = amount1_delta(sqrt_price_at_tick(654), hi_sqrt, hi_l0, round_up=False)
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
            100,
            1,
            _PRIMARY_PROTO,
            hi_sqrt,
            hi_tick,
            hi_init_liq,
            hi_positions,
            hi_checks,
            hi_vectors,
        )
    )

    # (6) Zero-liquidity active tick (L = 0) on secondary 0x5a28ed79 backed by deeper ranges:
    z_positions = [
        (600, 625, 10_000_000_000_000_000_000_000),
        (550, 600, 9_000_000_000_000_000_000_000),
    ]
    z_pool, z_ticks, z_checks, z_init_liq = _derive_pool_positions(
        pool_template=secondary_tpl,
        tick=_SECONDARY_TICK,
        sqrt_price_x96=_SECONDARY_SQRT,
        protocol_fee=_SECONDARY_PROTO,
        positions=z_positions,
    )
    assert z_init_liq == 0
    z_vectors, _ = _build_scenario_vectors(
        z_pool,
        z_ticks,
        [1, 10**17, 10**18, 10 * 10**18],
        include_partial_plus_one=True,
    )
    assert quote_univ4_wsteth_reth_exact_out(z_pool, z_ticks, 1)["ticks_crossed"] == 1
    total_exact_vectors += sum(1 for v in z_vectors if not v[4])
    scenarios.append(
        (
            2_500,
            25,
            _SECONDARY_PROTO,
            _SECONDARY_SQRT,
            _SECONDARY_TICK,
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
            "RethWstethTwoHopQuoteTest",
        ],
        cwd=project_dir,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_wsteth_reth_multitick_exact_output_matches_v4_pool_manager_zero_wei(
    tmp_path: Path,
) -> None:
    """Prove 0-wei exact match on >= 40 wstETH -> rETH PoolManager swaps and +1 wei control."""
    scenarios, total_exact_vectors = _build_all_scenarios()
    assert len(scenarios) == 7
    assert total_exact_vectors >= 55

    _prepare_forge_project(tmp_path, encode([_SCENARIO_ABI], [scenarios]))
    result = _run_forge(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[PASS] test_WstethTwoHopLeg2QuotesMatchPoolManager()" in result.stdout

    # Negative control: perturbing one multi-tick vector's expected wstETH input by +1 wei MUST
    # revert with SwapVectorMismatch(0, 6, 21).
    tampered = list(scenarios)
    first = list(tampered[0])
    bad_vectors = list(first[8])
    v_target = bad_vectors[6]
    bad_vectors[6] = (v_target[0], v_target[1] + 1, v_target[2], v_target[3], v_target[4])
    first[8] = bad_vectors
    tampered[0] = tuple(first)
    (tmp_path / "cases.bin").write_bytes(encode([_SCENARIO_ABI], [tampered]))

    neg = _run_forge(tmp_path)
    assert neg.returncode != 0, "1-wei perturbation MUST be rejected by PoolManager oracle"
    assert "SwapVectorMismatch(0, 6, 21)" in (neg.stdout + neg.stderr)
