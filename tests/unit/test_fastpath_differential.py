import json
import os
import random
import subprocess
import time
from pathlib import Path

import pytest

from oasis_agent.fastpath import (
    CycleCandidate,
    CycleScanReport,
    CycleSizingResidual,
    FastpathBridge,
    FastpathCallError,
    FastpathPoolGraph,
    FastpathUnavailableError,
    PoolKind,
    PoolNode,
    TickLiquidity,
    quote_pool,
    scan_cycles,
)
from oasis_agent.fastpath.v2_sizing import V2Leg, V2Pool, V2Route
from oasis_agent.uniswap_v4 import liquidity_math

REPO_ROOT = Path(__file__).resolve().parents[2]


def _addr(byte_hex: str) -> str:
    return "0x" + byte_hex * 20


def _ensure_release_cdylib() -> Path:
    crates_dir = REPO_ROOT / "crates"
    lib_name = "liboasis_core.dylib" if os.uname().sysname == "Darwin" else "liboasis_core.so"
    release_lib = crates_dir / "target" / "release" / lib_name
    rust_sources = [
        crates_dir / "Cargo.toml",
        crates_dir / "oasis-core" / "Cargo.toml",
        *(crates_dir / "oasis-core" / "src").rglob("*.rs"),
    ]
    latest_src_mtime = max(p.stat().st_mtime for p in rust_sources)
    if not release_lib.is_file() or release_lib.stat().st_mtime < latest_src_mtime:
        subprocess.run(
            [
                "cargo",
                "build",
                "--locked",
                "--manifest-path",
                str(crates_dir / "Cargo.toml"),
                "--release",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
    return release_lib


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    lib_path = _ensure_release_cdylib()
    return FastpathBridge(lib_path=lib_path)


def test_bridge_missing_library_raises_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing_oasis_core.dylib"
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(missing))
    with pytest.raises(FastpathUnavailableError):
        FastpathBridge()


def test_bitmap_pool_requires_native_support(bridge: FastpathBridge, monkeypatch) -> None:
    pool = PoolNode(
        chain_id=8453,
        pool_id="0x" + "12" * 32,
        kind=PoolKind.V4,
        token0=_addr("aa"),
        token1=_addr("bb"),
        decimals0=18,
        decimals1=18,
        fee_pips=3000,
        sqrt_price_x96=liquidity_math.sqrt_price_at_tick(254),
        tick=254,
        liquidity=10_000,
        ticks=(TickLiquidity(257, -10_000),),
        v4_tick_spacing=1,
    )
    result = quote_pool(pool, pool.token1, 5, bridge=bridge)
    assert (result.amount_out, result.fee_paid) == (0, 2)
    monkeypatch.setattr(bridge, "_v4_bitmap_steps_confirmed", False)
    monkeypatch.setattr(bridge, "eval_json", lambda _: {"capabilities": []})
    with pytest.raises(FastpathCallError, match="lacks V4 bitmap-step support"):
        quote_pool(pool, pool.token1, 5, bridge=bridge)


def _slipstream_6b0f53cb(spacing: int | None) -> PoolNode:
    """Pool state read at Base block 63,623,336 by hash; the pool returned 54,827,597."""
    return PoolNode(
        chain_id=8453,
        pool_id="0x6b0f53cbd9272d8117e9535fe25371dedf39a1be",
        kind=PoolKind.SLIPSTREAM,
        token0="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        token1="0xbf927b841994731c573bdf09ceb0c6b0aa887cdd",
        decimals0=6,
        decimals1=18,
        fee_pips=100,
        sqrt_price_x96=246214535973932938982488545979411657,
        tick=299002,
        liquidity=433206523933537961,
        ticks=(
            TickLiquidity(298496, 433206523933537961),
            TickLiquidity(298622, 853851706735116590),
            TickLiquidity(298625, -853851706735116590),
            TickLiquidity(299169, -9252873619951),
            TickLiquidity(299264, -433197271059918010),
        ),
        bitmap_tick_spacing=spacing,
    )


def test_slipstream_bitmap_steps_match_retained_pool_output(
    bridge: FastpathBridge, monkeypatch
) -> None:
    token_in, amount = "0xbf927b841994731c573bdf09ceb0c6b0aa887cdd", 529763106401382252587
    stepped = _slipstream_6b0f53cb(1)
    assert stepped.to_wire()["bitmap_tick_spacing"] == 1
    assert "bitmap_tick_spacing" not in _slipstream_6b0f53cb(None).to_wire()
    assert quote_pool(stepped, token_in, amount, bridge=bridge).amount_out == 54827597
    listed = quote_pool(_slipstream_6b0f53cb(None), token_in, amount, bridge=bridge)
    assert listed.amount_out == 54827598
    monkeypatch.setattr(bridge, "_legacy_bitmap_steps_confirmed", False)
    monkeypatch.setattr(bridge, "eval_json", lambda _: {"capabilities": ["v4_bitmap_steps"]})
    with pytest.raises(FastpathCallError, match="lacks legacy bitmap-step support"):
        quote_pool(stepped, token_in, amount, bridge=bridge)


@pytest.mark.parametrize(
    ("kind", "spacing"),
    [(PoolKind.V4, 1), (PoolKind.V2, 1), (PoolKind.SLIPSTREAM, 0), (PoolKind.V3, 32768)],
)
def test_bitmap_tick_spacing_requires_legacy_cl_pool(kind: PoolKind, spacing: int) -> None:
    with pytest.raises(ValueError, match="bitmap tick spacing"):
        PoolNode(
            chain_id=8453,
            pool_id="0x" + "12" * 20,
            kind=kind,
            token0=_addr("aa"),
            token1=_addr("bb"),
            decimals0=18,
            decimals1=18,
            fee_pips=100,
            bitmap_tick_spacing=spacing,
        )


def test_differential_tick_and_liquidity_math_bit_exact(bridge: FastpathBridge) -> None:
    ping = bridge.ping()
    assert ping["service"] == "oasis-core"

    boundary_ticks = [-887_272, -443_636, -1, 0, 1, 443_636, 887_272]
    rng = random.Random(20261118)
    random_ticks = [
        rng.randint(liquidity_math.MIN_TICK, liquidity_math.MAX_TICK) for _ in range(200)
    ]

    for tick in boundary_ticks + random_ticks:
        expected_sqrt = liquidity_math.sqrt_price_at_tick(tick)
        actual_sqrt = bridge.sqrt_price_at_tick(tick)
        assert actual_sqrt == expected_sqrt, f"tick={tick} mismatch"

    for tick in (liquidity_math.MIN_TICK - 1, liquidity_math.MAX_TICK + 1):
        with pytest.raises(FastpathCallError):
            bridge.sqrt_price_at_tick(tick)

    for idx in range(200):
        tick_a = rng.randint(liquidity_math.MIN_TICK, liquidity_math.MAX_TICK)
        tick_b = rng.randint(liquidity_math.MIN_TICK, liquidity_math.MAX_TICK)
        sqrt_a = liquidity_math.sqrt_price_at_tick(tick_a)
        sqrt_b = liquidity_math.sqrt_price_at_tick(tick_b)
        liq = rng.randint(1, (1 << 110) - 1) if idx % 10 != 0 else 0

        for round_up in (False, True):
            exp0 = liquidity_math.amount0_delta(sqrt_a, sqrt_b, liq, round_up=round_up)
            exp1 = liquidity_math.amount1_delta(sqrt_a, sqrt_b, liq, round_up=round_up)
            act0, act1 = bridge.amount_deltas(sqrt_a, sqrt_b, liq, round_up=round_up)
            assert act0 == exp0, f"amount0 mismatch case={idx} round_up={round_up}"
            assert act1 == exp1, f"amount1 mismatch case={idx} round_up={round_up}"

            lo, hi = sorted((sqrt_a, sqrt_b))
            if lo < hi:
                mid_tick = rng.randint(liquidity_math.MIN_TICK, liquidity_math.MAX_TICK)
                mid_sqrt = liquidity_math.sqrt_price_at_tick(mid_tick)
                exp_pair = liquidity_math.amounts_for_liquidity(
                    mid_sqrt, lo, hi, liq, round_up=round_up
                )
                act_pair = bridge.amounts_for_liquidity(mid_sqrt, lo, hi, liq, round_up=round_up)
                assert act_pair == exp_pair


def _base_four_pool_universe(bridge: FastpathBridge) -> tuple[list[PoolNode], str]:
    weth = _addr("11")
    usdc = _addr("22")
    usdt = _addr("33")

    tick_v3 = -196_258
    tick_ss = -195_770
    sqrt_v3 = bridge.sqrt_price_at_tick(tick_v3)
    sqrt_ss = bridge.sqrt_price_at_tick(tick_ss)

    pools = [
        # Pool 1: V3 WETH/USDC (~3000 USDC/WETH)
        PoolNode(
            chain_id=8453,
            pool_id=_addr("a1"),
            kind=PoolKind.V3,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_v3,
            tick=tick_v3,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_800, liquidity_net=10_000_000_000_000_000),
                TickLiquidity(tick=-195_800, liquidity_net=-10_000_000_000_000_000),
            ),
            block_number=21_000_000,
            timestamp_ms=1_760_000_000_000,
        ),
        # Pool 2: AerodromeStable USDC/USDT (slightly imbalanced in favor of USDC->USDT)
        PoolNode(
            chain_id=8453,
            pool_id=_addr("a2"),
            kind=PoolKind.AERODROME_STABLE,
            token0=usdc,
            token1=usdt,
            decimals0=6,
            decimals1=6,
            fee_pips=100,
            reserve0=5_000_000_000_000,
            reserve1=5_050_000_000_000,
            block_number=21_000_000,
            timestamp_ms=1_760_000_000_000,
        ),
        # Pool 3: Slipstream WETH/USDC (~3150 USDC/WETH)
        PoolNode(
            chain_id=8453,
            pool_id=_addr("a3"),
            kind=PoolKind.SLIPSTREAM,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_ss,
            tick=tick_ss,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_500, liquidity_net=5_000_000_000_000_000),
                TickLiquidity(tick=-195_200, liquidity_net=-5_000_000_000_000_000),
            ),
            block_number=21_000_000,
            timestamp_ms=1_760_000_000_000,
        ),
        # Pool 4: V2 WETH/USDT (3250 USDT/WETH)
        PoolNode(
            chain_id=8453,
            pool_id=_addr("a4"),
            kind=PoolKind.V2,
            token0=weth,
            token1=usdt,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * 10**18,
            reserve1=325_000 * 10**6,
            block_number=21_000_000,
            timestamp_ms=1_760_000_000_000,
        ),
    ]
    return pools, weth


def test_single_pool_quotes_and_cl_exhaustion(bridge: FastpathBridge) -> None:
    pools, weth = _base_four_pool_universe(bridge)
    v2_pool = pools[3]
    amount_in = 10**18
    q = quote_pool(v2_pool, weth, amount_in, bridge=bridge)
    assert v2_pool.reserve0 is not None
    assert v2_pool.reserve1 is not None
    num = amount_in * (1_000_000 - v2_pool.fee_pips) * v2_pool.reserve1
    den = v2_pool.reserve0 * 1_000_000 + amount_in * (1_000_000 - v2_pool.fee_pips)
    assert q.amount_out == num // den

    # Exhausting CL liquidity beyond all ticks fails closed
    exhausted_v4 = PoolNode(
        chain_id=8453,
        pool_id=_addr("a9"),
        kind=PoolKind.V4,
        token0=_addr("11"),
        token1=_addr("22"),
        decimals0=18,
        decimals1=6,
        fee_pips=500,
        sqrt_price_x96=bridge.sqrt_price_at_tick(0),
        tick=0,
        liquidity=10**12,
        ticks=(TickLiquidity(tick=60, liquidity_net=-(10**12)),),
    )
    with pytest.raises(FastpathCallError, match="insufficient pool liquidity"):
        quote_pool(exhausted_v4, _addr("22"), 10**18, bridge=bridge)


def test_four_pool_base_cycle_scan_and_rejection(bridge: FastpathBridge) -> None:
    pools, weth = _base_four_pool_universe(bridge)
    graph = FastpathPoolGraph(bridge=bridge)
    for pool in pools:
        graph.upsert_pool(pool)

    gas_l2 = 2 * 10**14  # 0.0002 WETH
    gas_l1 = 5 * 10**13  # 0.00005 WETH
    min_profit = 10**14  # 0.0001 WETH

    report = graph.scan_cycles(
        [weth],
        max_hops=3,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=gas_l2,
        l1_fee_in_base=gas_l1,
        min_net_profit=min_profit,
    )

    assert report.cycles_evaluated == 6
    assert len(report.candidates) >= 1
    assert report.sizing_residuals
    for residual in report.sizing_residuals:
        assert residual.chain_id == 8453
        assert residual.base_token == weth
        assert 10**16 <= residual.min_amount_in <= residual.max_amount_in <= 5 * 10**18
        assert residual.net_profit_upper >= min_profit
        assert set(residual.pool_ids) <= {pool.pool_id for pool in pools}

    best = report.candidates[0]
    assert best.chain_id == 8453
    assert best.base_token == weth
    assert best.net_profit >= min_profit
    assert best.amount_out - best.optimal_amount_in - gas_l2 - gas_l1 == best.net_profit
    assert best.hops[0].amount_in == best.optimal_amount_in
    assert best.hops[-1].amount_out == best.amount_out
    for prev_hop, next_hop in zip(best.hops[:-1], best.hops[1:], strict=True):
        assert prev_hop.token_out == next_hop.token_in
        assert prev_hop.amount_out == next_hop.amount_in

    # Confirm optimal_amount_in beats or equals local +/- 1% perturbations
    for pct in (99, 101):
        perturbed_in = (best.optimal_amount_in * pct) // 100
        if perturbed_in >= 10**16:
            cur_amt = perturbed_in
            for hop in best.hops:
                q = graph.quote_pool(best.chain_id, hop.pool_id, hop.token_in, cur_amt)
                cur_amt = q.amount_out
            perturbed_net = cur_amt - perturbed_in - gas_l2 - gas_l1
            assert best.net_profit >= perturbed_net

    # Negative-EV rejection when L1 + L2 gas exceeds gross edge
    rejected = scan_cycles(
        pools,
        [weth],
        max_hops=3,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=2 * 10**18,
        l1_fee_in_base=10**18,
        min_net_profit=1,
        bridge=bridge,
    )
    assert rejected.candidates == ()


def test_ffi_scan_microbenchmark(bridge: FastpathBridge) -> None:
    pools, weth = _base_four_pool_universe(bridge)
    t0 = time.perf_counter_ns()
    last_report = None
    for _ in range(25):
        last_report = scan_cycles(
            pools,
            [weth],
            max_hops=3,
            min_amount_in=10**16,
            max_amount_in=5 * 10**18,
            gas_cost_in_base=2 * 10**14,
            l1_fee_in_base=5 * 10**13,
            min_net_profit=10**14,
            bridge=bridge,
        )
    wall_ns = time.perf_counter_ns() - t0
    assert last_report is not None
    assert last_report.cycles_evaluated == 6
    assert len(last_report.candidates) >= 1
    assert last_report.elapsed_ns > 0
    assert wall_ns > 0


def test_oasis_fastpath_cli_benchmark_and_scan(tmp_path: Path, bridge: FastpathBridge) -> None:
    bin_path = REPO_ROOT / "crates" / "target" / "release" / "oasis-fastpath"
    assert bin_path.is_file()

    bench = subprocess.run(
        [str(bin_path), "benchmark", "--iterations", "10", "--hops", "3"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    bench_json = json.loads(bench.stdout)
    assert bench_json["iterations"] == 10
    assert bench_json["cycles_evaluated_per_scan"] == 6
    assert bench_json["candidates_found"] >= 1
    assert int(bench_json["top_net_profit"]) > 0
    assert bench_json["ns_per_scan"] > 0

    pools, weth = _base_four_pool_universe(bridge)
    scan_input = tmp_path / "scan_input.json"
    scan_input.write_text(
        json.dumps(
            {
                "pools": [p.to_wire() for p in pools],
                "base_tokens": [weth],
                "max_hops": 3,
                "min_amount_in": str(10**16),
                "max_amount_in": str(5 * 10**18),
                "gas_cost_in_base": str(2 * 10**14),
                "l1_fee_in_base": str(5 * 10**13),
                "min_net_profit": str(10**14),
            }
        )
    )
    scan_proc = subprocess.run(
        [str(bin_path), "scan", "--input", str(scan_input)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    scan_json = json.loads(scan_proc.stdout)
    assert scan_json["cycles_evaluated"] == 6
    assert len(scan_json["candidates"]) >= 1
    assert int(scan_json["candidates"][0]["net_profit"]) >= 10**14


def test_scan_cycles_per_hop_gas_deduplication_and_changed_pools_incremental(
    bridge: FastpathBridge,
) -> None:
    weth = _addr("11")
    usdc = _addr("22")
    aero = _addr("44")
    base_pools, _ = _base_four_pool_universe(bridge)
    # Add two 18-decimal AERO pools so both `weth` and `aero` bases share multi-hop cycles.
    aero_pools = [
        *base_pools,
        PoolNode(
            chain_id=8453,
            pool_id="0x" + "a5" * 32,
            kind=PoolKind.V4,
            token0=usdc,
            token1=aero,
            decimals0=6,
            decimals1=18,
            fee_pips=500,
            sqrt_price_x96=bridge.sqrt_price_at_tick(283_255),
            tick=283_255,
            liquidity=10**21,
        ),
        PoolNode(
            chain_id=8453,
            pool_id=_addr("a6"),
            kind=PoolKind.V2,
            token0=weth,
            token1=aero,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            reserve0=50 * 10**18,
            reserve1=290_000 * 10**18,
        ),
    ]
    graph = FastpathPoolGraph(bridge=bridge)
    for pool in aero_pools:
        graph.upsert_pool(pool)

    # 1. Per-hop & pool-kind gas model scales `gas_cost_in_base` with hop count and kind.
    base_gas = 10**14
    v2_hop_gas = 2 * 10**14
    cl_hop_gas = 4 * 10**14
    scaled = graph.scan_cycles(
        [weth],
        max_hops=4,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=base_gas,
        l1_fee_in_base=5 * 10**13,
        min_net_profit=10**14,
        per_hop_gas_cost_in_base=v2_hop_gas,
        v2_hop_gas_cost_in_base=v2_hop_gas,
        cl_hop_gas_cost_in_base=cl_hop_gas,
    )
    assert len(scaled.candidates) >= 1
    for cand in scaled.candidates:
        expected_gas = base_gas + sum(
            v2_hop_gas if h.kind in (PoolKind.V2, PoolKind.AERODROME_STABLE) else cl_hop_gas
            for h in cand.hops
        )
        assert cand.gas_cost_in_base == expected_gas
        assert (
            cand.amount_out - cand.optimal_amount_in - cand.gas_cost_in_base - cand.l1_fee_in_base
            == cand.net_profit
        )

    # 2. Multi-base deduplication drops duplicate rotated cycles across WETH and AERO.
    raw = graph.scan_cycles(
        [weth, aero],
        max_hops=4,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=2 * 10**14,
        l1_fee_in_base=5 * 10**13,
        min_net_profit=10**14,
    )
    dedup = graph.scan_cycles(
        [weth, aero],
        max_hops=4,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=2 * 10**14,
        l1_fee_in_base=5 * 10**13,
        min_net_profit=10**14,
        deduplicate_cycles=True,
    )
    assert dedup.cycles_evaluated < raw.cycles_evaluated
    assert len(dedup.candidates) < len(raw.candidates)

    def _canon_rot(cand: CycleCandidate) -> tuple[tuple[str, str, str], ...]:
        directed = tuple((h.pool_id, h.token_in, h.token_out) for h in cand.hops)
        return min(directed[i:] + directed[:i] for i in range(len(directed)))

    rotations = [_canon_rot(c) for c in dedup.candidates]
    assert len(rotations) == len(set(rotations))

    # 3. Incremental changed_pools filter matches full scan on affected routes cleanly.
    changed_id = _addr("a6")
    expected_affected = tuple(
        c for c in raw.candidates if any(h.pool_id == changed_id for h in c.hops)
    )
    assert len(expected_affected) >= 1
    assert len(expected_affected) < len(raw.candidates)

    incremental = graph.scan_cycles(
        [weth, aero],
        max_hops=4,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=2 * 10**14,
        l1_fee_in_base=5 * 10**13,
        min_net_profit=10**14,
        changed_pools=[changed_id.upper()],
    )
    assert incremental.candidates == expected_affected
    assert incremental.cycles_evaluated < raw.cycles_evaluated

    empty_inc = graph.scan_cycles(
        [weth, aero],
        max_hops=4,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        changed_pools=[],
    )
    assert empty_inc.cycles_evaluated == 0
    assert empty_inc.candidates == ()


# --- Cycle sizing solver: threshold under-reporting -------------------------------
#
# These tests prove the offline correctness property that a prune may never hide an amount
# whose true net exceeds what the native solver reported. Every bound is an integer upper
# bound over base units; nothing here reaches the network, an RPC, or a signer.

_SIZING_TOKEN_A = _addr("11")
_SIZING_TOKEN_B = _addr("22")
_SIZING_TOKEN_C = _addr("33")
_SIZING_TOKEN_D = _addr("44")
_SIZING_DECIMALS = {
    _SIZING_TOKEN_A: 18,
    _SIZING_TOKEN_B: 6,
    _SIZING_TOKEN_C: 8,
    _SIZING_TOKEN_D: 18,
}
_SIZING_POOL_IDS = tuple("0x" + f"{index:02x}" * 20 for index in range(1, 8))
_SIZING_CL_TICK = 80_068
_SIZING_CL_LIQUIDITY = 10**23
# Interior optimum of the two-hop A/B cycle inside the 250-wide enumeration window.
_SIZING_OPTIMAL_IN = 665_983_468_895_888_296


def _sizing_v2_pool(
    pool_id: str, token0: str, token1: str, reserve0: int, reserve1: int, fee_pips: int
) -> PoolNode:
    return PoolNode(
        chain_id=8453,
        pool_id=pool_id,
        kind=PoolKind.V2,
        token0=token0,
        token1=token1,
        decimals0=_SIZING_DECIMALS[token0],
        decimals1=_SIZING_DECIMALS[token1],
        fee_pips=fee_pips,
        reserve0=reserve0,
        reserve1=reserve1,
    )


def _sizing_mixed_graph(bridge: FastpathBridge) -> list[PoolNode]:
    """Seven pools over four tokens: mixed decimals, per-leg truncation, one CL tick."""
    a, b, c, d = _SIZING_TOKEN_A, _SIZING_TOKEN_B, _SIZING_TOKEN_C, _SIZING_TOKEN_D
    ids = _SIZING_POOL_IDS
    return [
        _sizing_v2_pool(ids[0], a, b, 100 * 10**18, 300_000 * 10**6, 3000),
        _sizing_v2_pool(ids[1], a, b, 100 * 10**18, 310_000 * 10**6, 3000),
        _sizing_v2_pool(ids[2], b, c, 300_000 * 10**6, 300_000 * 10**8, 3000),
        _sizing_v2_pool(ids[3], a, c, 100 * 10**18, 300_000 * 10**8, 3000),
        PoolNode(
            chain_id=8453,
            pool_id=ids[4],
            kind=PoolKind.V3,
            token0=a,
            token1=d,
            decimals0=18,
            decimals1=18,
            fee_pips=500,
            sqrt_price_x96=bridge.sqrt_price_at_tick(_SIZING_CL_TICK),
            tick=_SIZING_CL_TICK,
            liquidity=_SIZING_CL_LIQUIDITY,
            ticks=(
                TickLiquidity(tick=_SIZING_CL_TICK - 1, liquidity_net=_SIZING_CL_LIQUIDITY // 2),
            ),
        ),
        _sizing_v2_pool(ids[5], c, d, 300_000 * 10**8, 300_000 * 10**18, 3000),
        _sizing_v2_pool(ids[6], a, d, 100 * 10**18, 300_000 * 10**18, 3000),
    ]


def _directed_cycles(
    pools: list[PoolNode], base_token: str, max_hops: int
) -> list[tuple[tuple[str, str], ...]]:
    """Mirror the native enumeration: simple directed cycles that return to `base_token`."""
    by_token: dict[str, list[PoolNode]] = {}
    for pool in pools:
        by_token.setdefault(pool.token0.lower(), []).append(pool)
        by_token.setdefault(pool.token1.lower(), []).append(pool)
    anchor = base_token.lower()
    cycles: list[tuple[tuple[str, str], ...]] = []

    def walk(
        current: str,
        visited: frozenset[str],
        used: frozenset[str],
        hops: tuple[tuple[str, str], ...],
    ) -> None:
        for pool in by_token.get(current, ()):
            if pool.pool_id in used:
                continue
            token_out = (pool.token1 if current == pool.token0.lower() else pool.token0).lower()
            hop = (pool.pool_id, current)
            if token_out == anchor:
                if len(hops) + 1 >= 2:
                    cycles.append((*hops, hop))
                continue
            if len(hops) + 1 >= max_hops or token_out in visited:
                continue
            walk(token_out, visited | {token_out}, used | {pool.pool_id}, (*hops, hop))

    walk(anchor, frozenset({anchor}), frozenset(), ())
    return cycles


def _cycle_outputs(
    pools_by_id: dict[str, PoolNode],
    hops: tuple[tuple[str, str], ...],
    min_amount_in: int,
    max_amount_in: int,
    bridge: FastpathBridge,
) -> dict[int, int]:
    """Brute-force every integer amount through the native per-leg integer truncation."""
    outputs: dict[int, int] = {}
    for amount in range(min_amount_in, max_amount_in + 1):
        current = amount
        for pool_id, token_in in hops:
            try:
                current = quote_pool(
                    pools_by_id[pool_id.lower()], token_in, current, bridge=bridge
                ).amount_out
            except FastpathCallError:
                current = 0
            if current == 0:
                break
        if current > 0:
            outputs[amount] = current
    return outputs


def _index_scan(
    report: CycleScanReport,
) -> tuple[
    dict[tuple[str, tuple[str, ...]], CycleCandidate],
    dict[tuple[str, tuple[str, ...]], list[CycleSizingResidual]],
]:
    """Group native candidates and residuals by (base token, ordered pool ids)."""
    candidates = {
        (candidate.base_token.lower(), tuple(hop.pool_id for hop in candidate.hops)): candidate
        for candidate in report.candidates
    }
    residuals: dict[tuple[str, tuple[str, ...]], list[CycleSizingResidual]] = {}
    for residual in report.sizing_residuals or ():
        key = (residual.base_token.lower(), tuple(residual.pool_ids))
        residuals.setdefault(key, []).append(residual)
    return candidates, residuals


def _v2_route_reference(
    pools_by_id: dict[str, PoolNode], hops: tuple[tuple[str, str], ...]
) -> V2Route:
    """Build the Python ground-truth route for an all-V2 cycle."""
    legs = []
    for pool_id, token_in in hops:
        pool = pools_by_id[pool_id.lower()]
        assert pool.kind is PoolKind.V2
        assert pool.reserve0 is not None and pool.reserve1 is not None
        legs.append(
            V2Leg(
                V2Pool(
                    pool.pool_id,
                    pool.token0,
                    pool.token1,
                    pool.reserve0,
                    pool.reserve1,
                    1_000_000 - pool.fee_pips,
                    1_000_000,
                ),
                token_in,
            )
        )
    return V2Route(tuple(legs))


def test_two_pool_counterexample_matches_python_reference_through_native_scan(
    bridge: FastpathBridge,
) -> None:
    """The pinned two-pool counterexample must keep and exclude the route exactly as V2Route."""
    first, second = _SIZING_POOL_IDS[0], _SIZING_POOL_IDS[1]
    a, b = _SIZING_TOKEN_A, _SIZING_TOKEN_B
    route = V2Route(
        (
            V2Leg(V2Pool(first, a, b, 615, 1497, 997, 1000), a),
            V2Leg(V2Pool(second, a, b, 1730, 1521, 997, 1000), b),
        )
    )
    bounds = route.all_input_bounds(total_cost_in_anchor=134)
    assert (bounds.gross_upper, bounds.net_upper) == (135, 1)
    reference = route.size(1, 250, total_cost_in_anchor=134)
    assert reference.complete and reference.best is not None
    assert reference.best_net == reference.net_upper == 1
    assert reference.best.gross_profit == 135
    assert reference.best.amount_in in (204, 207)

    pools = [
        PoolNode(
            chain_id=8453,
            pool_id=first,
            kind=PoolKind.V2,
            token0=a,
            token1=b,
            decimals0=6,
            decimals1=8,
            fee_pips=3000,
            reserve0=615,
            reserve1=1497,
        ),
        PoolNode(
            chain_id=8453,
            pool_id=second,
            kind=PoolKind.V2,
            token0=a,
            token1=b,
            decimals0=6,
            decimals1=8,
            fee_pips=3000,
            reserve0=1730,
            reserve1=1521,
        ),
    ]
    pools_by_id = {pool.pool_id.lower(): pool for pool in pools}
    outputs = _cycle_outputs(pools_by_id, ((first, a), (second, b)), 1, 250, bridge)
    true_nets = {amount: out - amount - 134 for amount, out in outputs.items()}
    true_max = max(true_nets.values())
    optimal_amounts = {amount for amount, net in true_nets.items() if net == true_max}
    assert true_max == reference.best_net == 1
    assert reference.best.amount_in in optimal_amounts

    def scan(min_net_profit: int, gas_cost_in_base: int):
        return scan_cycles(
            pools,
            [a],
            max_hops=2,
            min_amount_in=1,
            max_amount_in=250,
            gas_cost_in_base=gas_cost_in_base,
            l1_fee_in_base=0,
            min_net_profit=min_net_profit,
            bridge=bridge,
        )

    kept = scan(1, 134)
    assert kept.cycles_evaluated == 2
    # The 250-wide range fits the native exact-enumeration span, so no precision gap remains.
    assert kept.sizing_residuals == ()
    assert len(kept.candidates) == 1
    candidate = kept.candidates[0]
    assert candidate.base_token == a
    assert [hop.pool_id for hop in candidate.hops] == [first, second]
    assert candidate.net_profit == true_max == 1
    assert candidate.optimal_amount_in in optimal_amounts
    assert candidate.hops[0].amount_in == candidate.optimal_amount_in
    assert candidate.hops[-1].amount_out == candidate.amount_out
    assert candidate.amount_out - candidate.optimal_amount_in - 134 == candidate.net_profit

    # The proven upper bound is 1, so a threshold of 2 must exclude the route with no gap.
    excluded = scan(2, 134)
    assert excluded.candidates == ()
    assert excluded.sizing_residuals == ()
    assert reference.net_upper is not None and reference.net_upper < 2

    loss = route.size(1, 250, total_cost_in_anchor=136)
    assert loss.best_net == -1
    blocked = scan(1, 136)
    assert blocked.candidates == ()
    assert blocked.sizing_residuals == ()


def test_small_graph_native_sizing_matches_python_reference_and_brute_force(
    bridge: FastpathBridge,
) -> None:
    """Native sizing must equal V2Route sizing and brute force over every integer amount."""
    pools = _sizing_mixed_graph(bridge)
    pools_by_id = {pool.pool_id.lower(): pool for pool in pools}
    min_amount_in = _SIZING_OPTIMAL_IN - 125
    max_amount_in = _SIZING_OPTIMAL_IN + 125
    gas, l1, min_net_profit = 10**14, 10**13, 1
    total_cost = gas + l1
    report = scan_cycles(
        pools,
        [_SIZING_TOKEN_A],
        max_hops=4,
        min_amount_in=min_amount_in,
        max_amount_in=max_amount_in,
        gas_cost_in_base=gas,
        l1_fee_in_base=l1,
        min_net_profit=min_net_profit,
        bridge=bridge,
    )
    cycles = _directed_cycles(pools, _SIZING_TOKEN_A, 4)
    assert report.cycles_evaluated == len(cycles) == 20
    assert {len(cycle) for cycle in cycles} == {2, 3, 4}
    # The window fits the native exact-enumeration span, so no precision gap may remain.
    assert report.sizing_residuals == ()
    assert {len(candidate.hops) for candidate in report.candidates} == {2, 3, 4}

    cl_pool = pools_by_id[_SIZING_POOL_IDS[4].lower()]
    assert cl_pool.ticks
    unticked = PoolNode(
        chain_id=8453,
        pool_id=cl_pool.pool_id,
        kind=cl_pool.kind,
        token0=cl_pool.token0,
        token1=cl_pool.token1,
        decimals0=cl_pool.decimals0,
        decimals1=cl_pool.decimals1,
        fee_pips=cl_pool.fee_pips,
        sqrt_price_x96=cl_pool.sqrt_price_x96,
        tick=cl_pool.tick,
        liquidity=cl_pool.liquidity,
    )
    # Every searched amount walks past the initialized tick, so the CL leg is tick-crossing.
    assert all(
        quote_pool(cl_pool, _SIZING_TOKEN_A, amount, bridge=bridge).amount_out
        != quote_pool(unticked, _SIZING_TOKEN_A, amount, bridge=bridge).amount_out
        for amount in range(min_amount_in, max_amount_in + 1)
    )

    candidates, _ = _index_scan(report)
    cl_candidates = 0
    v2_reference_checked = 0
    for hops in cycles:
        key = (_SIZING_TOKEN_A.lower(), tuple(pool_id for pool_id, _ in hops))
        outputs = _cycle_outputs(pools_by_id, hops, min_amount_in, max_amount_in, bridge)
        assert outputs
        nets = {amount: out - amount - total_cost for amount, out in outputs.items()}
        true_max = max(nets.values())
        candidate = candidates.get(key)
        if candidate is None:
            assert true_max < min_net_profit
            continue
        optimal_amounts = {amount for amount, net in nets.items() if net == true_max}
        assert candidate.net_profit == true_max
        assert candidate.optimal_amount_in in optimal_amounts
        if any(pool_id == _SIZING_POOL_IDS[4] for pool_id, _ in hops):
            cl_candidates += 1
        if all(pools_by_id[pool_id.lower()].kind is PoolKind.V2 for pool_id, _ in hops):
            v2_reference_checked += 1
            reference = _v2_route_reference(pools_by_id, hops).size(
                min_amount_in, max_amount_in, total_cost_in_anchor=total_cost
            )
            assert reference.complete and reference.best is not None
            assert reference.best_net == true_max == candidate.net_profit
            assert reference.best.amount_in in optimal_amounts
    assert cl_candidates >= 1
    assert v2_reference_checked >= 1


def test_native_residuals_cover_every_amount_beating_the_reported_best(
    bridge: FastpathBridge,
) -> None:
    """No prune may hide an amount above the reported best; a residual must bound it."""
    thin_first, thin_second = _SIZING_POOL_IDS[0], _SIZING_POOL_IDS[1]
    thin_pools = [
        PoolNode(
            chain_id=8453,
            pool_id=thin_first,
            kind=PoolKind.V2,
            token0=_SIZING_TOKEN_A,
            token1=_SIZING_TOKEN_B,
            decimals0=18,
            decimals1=18,
            fee_pips=100,
            reserve0=7396,
            reserve1=542,
        ),
        PoolNode(
            chain_id=8453,
            pool_id=thin_second,
            kind=PoolKind.V2,
            token0=_SIZING_TOKEN_A,
            token1=_SIZING_TOKEN_B,
            decimals0=18,
            decimals1=18,
            fee_pips=100,
            reserve0=7230,
            reserve1=257,
        ),
    ]
    graphs = {
        "thin": (thin_pools, _SIZING_TOKEN_A, 2, 1, 700),
        "mixed": (
            _sizing_mixed_graph(bridge),
            _SIZING_TOKEN_A,
            4,
            _SIZING_OPTIMAL_IN - 750,
            _SIZING_OPTIMAL_IN + 750,
        ),
    }
    brute: dict[str, dict[tuple[tuple[str, str], ...], dict[int, int]]] = {}
    for name, (pools, base, max_hops, lo, hi) in graphs.items():
        pools_by_id = {pool.pool_id.lower(): pool for pool in pools}
        brute[name] = {
            hops: _cycle_outputs(pools_by_id, hops, lo, hi, bridge)
            for hops in _directed_cycles(pools, base, max_hops)
        }
    cases = [
        ("thin", 126, 0, 1),
        ("mixed", 0, 0, 1),
        ("mixed", 0, 0, 10**15),
        ("mixed", 10**15, 10**14, 1),
    ]
    beaten = 0
    for name, gas, l1, min_net_profit in cases:
        pools, base, max_hops, lo, hi = graphs[name]
        total_cost = gas + l1
        report = scan_cycles(
            pools,
            [base],
            max_hops=max_hops,
            min_amount_in=lo,
            max_amount_in=hi,
            gas_cost_in_base=gas,
            l1_fee_in_base=l1,
            min_net_profit=min_net_profit,
            bridge=bridge,
        )
        # A budgeted search must publish its precision gap, never drop it silently.
        assert report.sizing_residuals
        candidates, residuals = _index_scan(report)
        for hops, outputs in brute[name].items():
            key = (base.lower(), tuple(pool_id for pool_id, _ in hops))
            if not outputs:
                continue
            nets = {amount: out - amount - total_cost for amount, out in outputs.items()}
            candidate = candidates.get(key)
            threshold = candidate.net_profit + 1 if candidate else min_net_profit
            route_residuals = residuals.get(key, [])
            for amount, net in nets.items():
                if net < threshold:
                    continue
                beaten += 1
                covering = [
                    residual
                    for residual in route_residuals
                    if residual.min_amount_in <= amount <= residual.max_amount_in
                ]
                assert len(covering) == 1, (name, key, amount, net, threshold, route_residuals)
                assert covering[0].net_profit_upper >= net, (name, key, amount, net)
    assert beaten > 0, "fixture no longer exercises an amount above the reported best"


def test_budget_exhaustion_reports_a_non_empty_residual_gap(bridge: FastpathBridge) -> None:
    """When the refinement budget runs out, the reported gap must cover what was left."""
    first, second = _SIZING_POOL_IDS[0], _SIZING_POOL_IDS[1]
    pools = [
        PoolNode(
            chain_id=8453,
            pool_id=first,
            kind=PoolKind.V2,
            token0=_SIZING_TOKEN_A,
            token1=_SIZING_TOKEN_B,
            decimals0=18,
            decimals1=18,
            fee_pips=100,
            reserve0=7396,
            reserve1=542,
        ),
        PoolNode(
            chain_id=8453,
            pool_id=second,
            kind=PoolKind.V2,
            token0=_SIZING_TOKEN_A,
            token1=_SIZING_TOKEN_B,
            decimals0=18,
            decimals1=18,
            fee_pips=100,
            reserve0=7230,
            reserve1=257,
        ),
    ]
    pools_by_id = {pool.pool_id.lower(): pool for pool in pools}
    min_amount_in, max_amount_in, total_cost = 1, 700, 126
    report = scan_cycles(
        pools,
        [_SIZING_TOKEN_A],
        max_hops=2,
        min_amount_in=min_amount_in,
        max_amount_in=max_amount_in,
        gas_cost_in_base=total_cost,
        l1_fee_in_base=0,
        min_net_profit=1,
        bridge=bridge,
    )
    hops = ((first, _SIZING_TOKEN_A), (second, _SIZING_TOKEN_B))
    outputs = _cycle_outputs(pools_by_id, hops, min_amount_in, max_amount_in, bridge)
    nets = {amount: out - amount - total_cost for amount, out in outputs.items()}
    true_max = max(nets.values())
    candidates, residuals = _index_scan(report)
    key = (_SIZING_TOKEN_A.lower(), (first, second))
    candidate = candidates[key]
    assert candidate.net_profit < true_max, "fixture no longer exhausts the refinement budget"
    route_residuals = residuals[key]
    assert route_residuals, "budget exhaustion must publish a non-empty precision gap"
    for amount, net in nets.items():
        if net <= candidate.net_profit:
            continue
        covering = [
            residual
            for residual in route_residuals
            if residual.min_amount_in <= amount <= residual.max_amount_in
        ]
        assert len(covering) == 1, (amount, net, route_residuals)
        assert covering[0].net_profit_upper >= net, (amount, net, covering[0])
    assert max(residual.net_profit_upper for residual in route_residuals) >= true_max
    # The reverse direction never reaches the threshold, so it must not publish a gap.
    assert (_SIZING_TOKEN_A.lower(), (second, first)) not in candidates
    assert (_SIZING_TOKEN_A.lower(), (second, first)) not in residuals
