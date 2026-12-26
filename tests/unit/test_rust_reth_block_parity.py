"""Differential 0-wei / 0-bps / 0-tick parity, fail-closed, shadow-monitor integration,
and release-binary latency tests for the unified single-FFI Rust full-block rETH engine
(``oasis_evaluate_reth_block_json`` / ``FastpathBridge.evaluate_reth_block``).
"""

import ctypes
import json
import statistics
import time
from collections.abc import Sequence
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_reth_block_result,
)
from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_TRACES_SCHEMA,
    BribeModel,
    BribeQuantile,
    compute_trace_sha256,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    SIZE_BUCKET_LABELS,
    TOKENS_BURNED_TOPIC0,
    WETH,
    assign_base_fee_band,
    assign_size_bucket,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    BurnWinModel,
    decide_with_win_model,
    fit_win_model,
)
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    SplitRouteGas,
    TickLiquidityDelta,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    build_bitmap_word_plan,
    compute_tick_word_and_bit,
    extract_initialized_ticks_from_bitmaps,
    extract_tick_bitmap_discovery,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.inventory_regime import (
    WAD,
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RethBurnOpportunity,
)
from oasis_agent.fastpath.reth_shadow_monitor import (
    BlockObservation,
    RethShadowConfig,
    VirtualInventoryLedger,
    build_rust_reth_block_request,
    diff_rust_reth_block_eval,
    evaluate_live_block,
    evaluate_reth_block_python_reference,
    supports_unified_reth_block,
)

# Real Ethereum Mainnet block 26,701,700 (Wave 14/15/16 Osaka fork & tickBitmap probe anchor).
BLOCK_26701700_NUMBER = 26_701_700
BLOCK_26701700_EXCHANGE_RATE_WAD = 1_178_421_092_960_049_621
BLOCK_26701700_BASE_FEE_WEI = 180_903_106
BLOCK_26701700_EXTRA_LEG_GAS = 48_500
BLOCK_26701700_EKUBO_SQRT_RAW = 38_107_944_355_029_531_064_202_071_734
BLOCK_26701700_EKUBO_FIXED_X128 = 314_407_131_969_620_132_676_481_290_300_135_833_600

# UniV4 active protocolFee values at block 26,701,700.
C1_VENUE = "univ4_eth_reth_c1acf514"
E8_VENUE = "univ4_eth_reth_e8cd99d0"
C1_PROTOCOL_FEE = 4_097_000
E8_PROTOCOL_FEE = 512_125

# Wave 18 Osaka empirical route_gas calibration.
WAVE18_ROUTE_GAS = SplitRouteGas(
    single=215_320,
    ekubo_single=326_836,
    dual=263_820,
    tri=406_678,
)
WAVE18_GAS_PROFILE = GasProfile(
    atomic_gas=215_320,
    inventory_gas=201_968,
    replenish_swap_gas=130_000,
    dust_sentinel_saved_gas=17_100,
)

INV_ADDR = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATM_ADDR = "0x" + "a1" * 20
MINER_ADDR = "0x" + "95" * 20
MP1_ADDR = "0x" + "11" * 20
PANEL_SHA = "b" * 64


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if not supports_unified_reth_block(instance):
        pytest.skip("liboasis_core is missing oasis_evaluate_reth_block_json export")
    return instance


def _assert_no_floats(obj: object) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked into payload: {obj!r}")
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_floats(item)


def _u256_bytes(val: int) -> bytes:
    return val.to_bytes(32, "big", signed=False)


def _words_from_ticks(ticks: Sequence[int], tick_spacing: int) -> dict[int, int]:
    words: dict[int, int] = {}
    for tick in ticks:
        word_pos, bit_pos = compute_tick_word_and_bit(tick, tick_spacing)
        words[word_pos] = words.get(word_pos, 0) | (1 << bit_pos)
    return words


def _block_26701700_pools(*, with_protocol_fee: bool = True) -> list[dict[str, Any]]:
    c1_pool: dict[str, Any] = {
        "venue": C1_VENUE,
        "orientation": "eth_reth",
        "protocol": "univ4",
        "tick_spacing": 205,
        "fee_pips": 20_500,
        "tick": -1_369,
        "sqrt_price_x96": 73_988_455_748_230_334_615_423_663_893,
        "liquidity": 3_644_117_579_514_972_831_030,
        "usable": True,
    }
    e8_pool: dict[str, Any] = {
        "venue": E8_VENUE,
        "orientation": "eth_reth",
        "protocol": "univ4",
        "tick_spacing": 10,
        "fee_pips": 500,
        "tick": -1_563,
        "sqrt_price_x96": 73_273_101_186_649_378_996_118_074_412,
        "liquidity": 12_664_809_691_715_895_223,
        "usable": True,
    }
    if with_protocol_fee:
        c1_pool["protocol_fee"] = C1_PROTOCOL_FEE
        e8_pool["protocol_fee"] = E8_PROTOCOL_FEE

    return [
        {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "protocol": "univ3",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": 1_571,
            "sqrt_price_x96": 85_702_342_881_059_841_580_779_280_873,
            "liquidity": 207_231_076_146_990_996_711,
            "usable": True,
        },
        {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "protocol": "univ3",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": 1_565,
            "sqrt_price_x96": 85_676_865_908_652_619_632_824_780_235,
            "liquidity": 37_547_080_933_288_728_225,
            "usable": True,
        },
        c1_pool,
        e8_pool,
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "protocol": "ekubo",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -158_175,
            "sqrt_ratio_raw": BLOCK_26701700_EKUBO_SQRT_RAW,
            "fixed_sqrt_ratio_x128": BLOCK_26701700_EKUBO_FIXED_X128,
            "liquidity": 2_998_579_885_061_731_080_014,
            "usable": True,
        },
    ]


def _block_26701700_tick_deltas() -> dict[str, tuple[TickLiquidityDelta, ...]]:
    return {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-166_000, 0),
            TickLiquidityDelta(-165_000, 663_471_091_074_101_103_983),
            TickLiquidityDelta(-164_000, 1_231_518_171_624_183_143_352),
            TickLiquidityDelta(-163_000, 44_800_224_225_427_293_606),
            TickLiquidityDelta(-162_000, 107_122_770_778_636_906_343),
            TickLiquidityDelta(-161_000, 0),
            TickLiquidityDelta(-160_000, 0),
            TickLiquidityDelta(-159_000, 0),
        ),
        "univ3_100": (
            TickLiquidityDelta(1_572, -207_230_842_049_758_324_360),
            TickLiquidityDelta(1_604, 467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_609, -467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_612, 41_018_424_576_100_028_816_951),
            TickLiquidityDelta(1_616, 43_326_871_069_278_439_063_297),
            TickLiquidityDelta(1_618, 46_140_120_558_218_580_558_699),
            TickLiquidityDelta(1_619, 897_680_878_300_143_488_732_965),
            TickLiquidityDelta(1_620, 20_818_451_687_712_353_092_153),
        ),
        "univ3_500": (
            TickLiquidityDelta(1_590, 145_184_812_197_075_760_684),
            TickLiquidityDelta(1_690, -145_184_812_197_075_760_684),
            TickLiquidityDelta(1_930, -30_746_583_760_054_322_625),
            TickLiquidityDelta(2_870, -6_787_419_675_110_510_402),
        ),
        C1_VENUE: (TickLiquidityDelta(-1_435, 3_644_117_579_514_972_831_030),),
        E8_VENUE: (
            TickLiquidityDelta(-3_570, 12_090_889_806_664_868_265),
            TickLiquidityDelta(-1_830, 410_327_087_092_509_836),
            TickLiquidityDelta(-1_660, 163_592_797_958_517_122),
        ),
    }


def _block_26701700_bitmap_fixture(
    pools: Sequence[dict[str, Any]],
) -> tuple[Any, list[tuple[bool, bytes]]]:
    pools_by_venue = {p["venue"]: p for p in pools}
    plan = build_bitmap_word_plan(pools_by_venue, words_per_venue=2)
    venue_words: dict[str, dict[int, int]] = {
        "univ3_100": _words_from_ticks(
            (1_556, 1_571, 1_572, 1_604, 1_609, 1_612, 1_616, 1_618, 1_619, 1_620, 1_650),
            1,
        ),
        "univ3_500": _words_from_ticks((1_560, 1_590, 1_690, 1_930, 2_870), 10),
        C1_VENUE: _words_from_ticks((-1_230, -1_435), 205),
        E8_VENUE: _words_from_ticks((-1_550, -1_660, -1_830, -3_570), 10),
    }
    raw_results: list[tuple[bool, bytes]] = []
    for spec in plan.venue_specs:
        wmap = venue_words[spec.venue]
        raw_results.extend((True, _u256_bytes(wmap.get(wp, 0))) for wp in spec.word_positions)
    return plan, raw_results


def _build_win_model() -> BurnWinModel:
    """Build a realistic multi-band / multi-size BurnWinModel with cell + fallback coverage."""
    spec: list[tuple[str, int, int, int]] = [
        # 0.1-1reth across bands (inventory-heavy in low/mid bands)
        (INV_ADDR, 2 * 10**17, 30_000_000, 8),
        (ATM_ADDR, 2 * 10**17, 30_000_000, 2),
        (INV_ADDR, 2 * 10**17, 80_000_000, 7),
        (ATM_ADDR, 2 * 10**17, 80_000_000, 3),
        (INV_ADDR, 2 * 10**17, 150_000_000, 9),
        (ATM_ADDR, 2 * 10**17, 150_000_000, 3),
        (INV_ADDR, 2 * 10**17, 300_000_000, 6),
        (ATM_ADDR, 2 * 10**17, 300_000_000, 4),
        # 1-10reth (mixed inventory & atomic)
        (INV_ADDR, 2 * 10**18, 150_000_000, 5),
        (ATM_ADDR, 2 * 10**18, 150_000_000, 7),
        (INV_ADDR, 5 * 10**18, 300_000_000, 4),
        (ATM_ADDR, 5 * 10**18, 300_000_000, 8),
        # 10reth+ (atomic-dominated)
        (INV_ADDR, 20 * 10**18, 150_000_000, 2),
        (ATM_ADDR, 20 * 10**18, 150_000_000, 10),
        (INV_ADDR, 20 * 10**18, 600_000_000, 1),
        (ATM_ADDR, 20 * 10**18, 600_000_000, 9),
    ]
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    sampled: set[str] = set()
    n = 0
    for burner, reth_wei, base_fee, count in spec:
        for _ in range(count):
            n += 1
            tx_hash = "0x" + f"{n:064x}"
            burns.append(
                {
                    "block_number": 26_690_000 + n,
                    "tx_hash": tx_hash,
                    "tx_index": 0,
                    "log_index": 1,
                    "burner": burner,
                    "reth_wei": str(reth_wei),
                    "eth_wei": str(reth_wei * 1178 // 1000),
                    "base_fee_wei": str(base_fee),
                }
            )
            if burner not in sampled:
                sampled.add(burner)
                logs = [{"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}]
                if burner == ATM_ADDR:
                    logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
                receipts.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": 26_690_000 + n,
                        "status": 1,
                        "from": burner,
                        "to": "0x" + f"{0xC0DE:040x}",
                        "gas_used": 200_000,
                        "effective_gas_price_wei": str(base_fee),
                        "base_fee_wei": str(base_fee),
                        "priority_fee_wei": "0",
                        "logs": logs,
                    }
                )
    raw: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid",
        "head_block": 26_701_700,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": 26_690_000,
        "to_block": 26_701_700,
        "retrieved_at": "2026-12-26T00:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": INV_ADDR,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "not requested",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "panel_sha256": "",
    }
    raw["panel_sha256"] = compute_panel_sha256(raw)
    return fit_win_model(load_burn_panel(raw), min_trials=2)


def _build_6band_bribe_model(*, min_samples: int = 1) -> BribeModel:
    """Build a 6-band empirical BribeModel spanning all 6 base-fee bands + class/global fallback."""
    band_fees = (
        30_000_000,  # 0-0.05gwei
        80_000_000,  # 0.05-0.1gwei
        180_903_106,  # 0.1-0.2gwei
        300_000_000,  # 0.2-0.4gwei
        600_000_000,  # 0.4-0.8gwei
        1_500_000_000,  # 0.8gwei+
    )
    blocks: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    idx = 0
    for band_idx, bf in enumerate(band_fees):
        for cls_name, burner, coinbase_base, prio_per_gas in (
            ("inventory_like", INV_ADDR, 15_000_000_000_000, 10_000_000),
            ("atomic_like", ATM_ADDR, 40_000_000_000_000, 25_000_000),
        ):
            # Leave band 5 inventory_like with only 1 trace so min_samples=2 exercises fallback.
            sample_count = 1 if (band_idx == 5 and cls_name == "inventory_like") else 3
            for s in range(sample_count):
                idx += 1
                blk = 26_695_000 + idx
                bhash = "0x" + f"{blk:064x}"
                gas_used = 201_968 if cls_name == "inventory_like" else 263_820
                effective = bf + prio_per_gas * (s + 1)
                priority_paid = (effective - bf) * gas_used
                base_burned = bf * gas_used
                coinbase = coinbase_base * (band_idx + 1) * (s + 1)
                total_payment = priority_paid + coinbase
                reth_wei = 10**18
                eth_redeemed = (reth_wei * BLOCK_26701700_EXCHANGE_RATE_WAD) // WAD
                builder_bps = (total_payment * 10_000) // eth_redeemed
                coinbase_bps = (coinbase * 10_000) // total_payment
                blocks.append(
                    {
                        "block_number": blk,
                        "block_hash": bhash,
                        "miner": MINER_ADDR,
                        "base_fee_wei": str(bf),
                    }
                )
                traces.append(
                    {
                        "tx_hash": "0x" + f"{idx:064x}",
                        "block_number": blk,
                        "block_hash": bhash,
                        "tx_index": 0,
                        "miner": MINER_ADDR,
                        "burner": burner,
                        "burner_class": cls_name,
                        "receipt_class": cls_name,
                        "base_fee_band": BASE_FEE_BAND_LABELS[assign_base_fee_band(bf)],
                        "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(reth_wei)],
                        "tx_burn_count": 1,
                        "reth_burned_wei": str(reth_wei),
                        "eth_redeemed_wei": str(eth_redeemed),
                        "gas_used": gas_used,
                        "effective_gas_price_wei": str(effective),
                        "base_fee_wei": str(bf),
                        "priority_fee_paid_wei": str(priority_paid),
                        "base_fee_burned_wei": str(base_burned),
                        "coinbase_transfer_wei": str(coinbase),
                        "total_builder_payment_wei": str(total_payment),
                        "builder_payment_bps_of_eth_redeemed": builder_bps,
                        "coinbase_share_of_builder_bps": coinbase_bps,
                        "traced_minipool_calls": 1,
                        "traced_minipool_targets": [MP1_ADDR],
                        "receipt_minipool_logs": 1,
                        "burn_call_gas_used": 65_000,
                        "distribute_calls_gas_used": 85_000,
                        "venues": ["inventory_only"] if cls_name == "inventory_like" else ["univ4"],
                    }
                )
    doc: dict[str, Any] = {
        "schema": BRIBE_TRACES_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/rpc",
        "source_alias": "drpc",
        "panel_sha256": PANEL_SHA,
        "window": {
            "from_block": 26_695_000,
            "to_block": 26_695_000 + idx,
            "panel_receipts": len(traces),
            "max_traces": 48,
            "selected_traces": len(traces),
            "selected_blocks": len(blocks),
            "fetched_blocks": len(blocks),
            "fetched_traces": len(traces),
        },
        "retrieved_at": "2026-12-26T00:00:00Z",
        "requests_used": 1 + len(blocks) + len(traces),
        "request_cap": 120,
        "replayed_responses": 0,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracer_config": {"tracer": "callTracer", "tracerConfig": {"onlyTopCall": False}},
        "selected_tx_hashes": [t["tx_hash"] for t in traces],
        "blocks": blocks,
        "traces": traces,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "trace_sha256": "",
    }
    doc["trace_sha256"] = compute_trace_sha256(doc)
    return fit_bribe_model(load_bribe_traces(doc), min_samples=min_samples)


def _call_raw_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._eval_reth_block_fn
    assert raw_fn is not None
    ptr = raw_fn(raw_bytes)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    decoded = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(decoded, dict)
    _assert_no_floats(decoded)
    return decoded


# --------------------------------------------------------------------------- 1. Full 0-wei parity


def test_unified_reth_block_26701700_zero_wei_parity_protocol_fee_route_gas_bribe(
    bridge: FastpathBridge,
) -> None:
    """0-wei / 0-bps / 0-tick parity across bitmap scan + 24-tick 5-venue split ladder
    (with UniV4 protocol_fee & Wave 18 route_gas) + hierarchical win_model + 6-band bribe_model.
    """
    pools = _block_26701700_pools(with_protocol_fee=True)
    tick_deltas = _block_26701700_tick_deltas()
    bm_plan, bm_raw = _block_26701700_bitmap_fixture(pools)
    py_bm_discovery = extract_tick_bitmap_discovery(bm_plan, bm_raw, max_ticks_per_venue=8)
    py_bm_ticks = extract_initialized_ticks_from_bitmaps(bm_plan, bm_raw, max_ticks_per_venue=8)

    win_model = _build_win_model()
    bribe_model = _build_6band_bribe_model(min_samples=2)
    inv_state = InventoryState(
        reth_balance_wei=1_077_000_000_000_000_001,
        eth_balance_wei=652_000_000_000_000_000,
    )
    risk_policy = InventoryRiskPolicy(
        max_inventory_eth_wei=5 * WAD,
        max_basis_stress_bps=200,
    )
    probe_sizes = DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI

    # Sweep across ALL 6 base-fee bands, multiple quantiles, lower-bound on/off,
    # Wave 18 route_gas vs legacy incremental_leg_gas, and empirical vs static bribes!
    scenarios: list[tuple[int, SplitRouteGas | None, BribeModel | None, BribeQuantile, bool]] = [
        (BLOCK_26701700_BASE_FEE_WEI, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),
        (BLOCK_26701700_BASE_FEE_WEI, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P75, False),
        (BLOCK_26701700_BASE_FEE_WEI, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P90, True),
        (BLOCK_26701700_BASE_FEE_WEI, WAVE18_ROUTE_GAS, None, BribeQuantile.P50, True),
        (BLOCK_26701700_BASE_FEE_WEI, None, bribe_model, BribeQuantile.P25, True),
        (30_000_000, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),  # band 0
        (80_000_000, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),  # band 1
        (300_000_000, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),  # band 3
        (600_000_000, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),  # band 4
        (1_500_000_000, WAVE18_ROUTE_GAS, bribe_model, BribeQuantile.P50, True),  # band 5 fallback
    ]

    for base_fee, route_gas, bm, quantile, use_lower in scenarios:
        req = build_rust_reth_block_request(
            block_number=BLOCK_26701700_NUMBER,
            base_fee_wei=base_fee,
            protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
            pools=pools,
            probe_sizes_reth_wei=probe_sizes,
            incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
            route_gas=route_gas,
            preserve_protocol_fee=True,
            tick_deltas_by_venue=tick_deltas,
            bitmap_discovery=py_bm_discovery,
            bitmap_max_ticks_per_venue=8,
            inventory_state=inv_state,
            risk_policy=risk_policy,
            win_model=win_model,
            bribe_model=bm,
            bribe_quantile=quantile,
            gas_profile=WAVE18_GAS_PROFILE,
            minipool_count=1,
            use_lower_bound=use_lower,
            revert_cost_wei=5_000_000_000_000,
            opportunity_cost_wei=1_000_000_000_000,
        )
        rust_resp = bridge.evaluate_reth_block(req)
        _assert_no_floats(rust_resp)
        assert rust_resp["execution_eligible"] is False
        assert rust_resp["release_permitted"] is False
        assert rust_resp["schema"] == "oasis.rust-reth-block-eval.v1"

        # Independent pure-Python reference evaluation.
        py_ref = evaluate_reth_block_python_reference(
            block_number=BLOCK_26701700_NUMBER,
            base_fee_wei=base_fee,
            protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
            pools=pools,
            probe_sizes_reth_wei=probe_sizes,
            incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
            route_gas=route_gas,
            tick_deltas_by_venue=tick_deltas,
            inventory_state=inv_state,
            risk_policy=risk_policy,
            win_model=win_model,
            bribe_model=bm,
            bribe_quantile=quantile,
            gas_profile=WAVE18_GAS_PROFILE,
            minipool_count=1,
            use_lower_bound=use_lower,
            revert_cost_wei=5_000_000_000_000,
            opportunity_cost_wei=1_000_000_000_000,
        )
        mismatches, diffs = diff_rust_reth_block_eval(
            rust_resp,
            py_ref,
            bitmap_discovery=py_bm_discovery,
            bitmap_ticks=py_bm_ticks,
        )
        assert mismatches == 0, (
            f"parity mismatch for base_fee={base_fee}, route_gas={route_gas is not None}, "
            f"bribe={bm is not None}, q={quantile.value}: {diffs}"
        )

    # Confirm direct decide_with_win_model call matches size_decisions[i] on anchor scenario.
    anchor_req = build_rust_reth_block_request(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        pools=pools,
        probe_sizes_reth_wei=probe_sizes,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        route_gas=WAVE18_ROUTE_GAS,
        preserve_protocol_fee=True,
        tick_deltas_by_venue=tick_deltas,
        inventory_state=inv_state,
        risk_policy=risk_policy,
        win_model=win_model,
        bribe_model=bribe_model,
        bribe_quantile=BribeQuantile.P50,
        gas_profile=WAVE18_GAS_PROFILE,
        minipool_count=1,
    )
    anchor_rust = bridge.evaluate_reth_block(anchor_req)
    py_plans = build_multivenue_split_ladder(
        pools,
        BLOCK_26701700_EXCHANGE_RATE_WAD,
        BLOCK_26701700_BASE_FEE_WEI,
        probe_sizes_reth_wei=probe_sizes,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        route_gas=WAVE18_ROUTE_GAS,
        tick_deltas_by_venue=tick_deltas,
    )
    for rust_sd, py_plan in zip(anchor_rust["size_decisions"], py_plans, strict=True):
        assert py_plan.feasible and py_plan.total_eth_in_wei is not None
        dex_rate = -(-(py_plan.total_eth_in_wei * WAD) // py_plan.total_reth_out_wei)
        atomic_gas = WAVE18_ROUTE_GAS.units(len(py_plan.legs), py_plan.legs[0].protocol)
        opp = RethBurnOpportunity(
            chain_id=1,
            block_number=BLOCK_26701700_NUMBER,
            base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
            minipool_count=1,
            reth_burn_amount_wei=py_plan.total_reth_out_wei,
            protocol_exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
            secondary_dex_rate_wad=dex_rate,
            eth_price_usd_micros=3_000_000_000,
        )
        py_dec = decide_with_win_model(
            opp,
            inv_state,
            risk_policy,
            win_model,
            gas_profile=GasProfile(
                atomic_gas=atomic_gas,
                inventory_gas=WAVE18_GAS_PROFILE.inventory_gas,
                replenish_swap_gas=WAVE18_GAS_PROFILE.replenish_swap_gas,
                dust_sentinel_saved_gas=WAVE18_GAS_PROFILE.dust_sentinel_saved_gas,
            ),
            bribe_model=bribe_model,
            bribe_quantile=BribeQuantile.P50,
        )
        assert rust_sd["decision"]["mode"] == py_dec.mode.value
        assert rust_sd["decision"]["expected_net_profit_wei"] == py_dec.expected_net_profit_wei
        assert rust_sd["decision"]["inventory_ev_wei"] == py_dec.inventory_ev_wei
        assert rust_sd["decision"]["atomic_ev_wei"] == py_dec.atomic_ev_wei
        assert (
            rust_sd["decision"]["empirical_inventory_bribe_wei"]
            == py_dec.empirical_inventory_bribe_wei
        )
        assert (
            rust_sd["decision"]["empirical_atomic_bribe_wei"] == py_dec.empirical_atomic_bribe_wei
        )


# --------------------------------------------------------------------------- 2. Edge cases


def test_unified_reth_block_negative_spread_infeasible_and_minimal_modes(
    bridge: FastpathBridge,
) -> None:
    """Negative spreads, infeasible sizes, and omitted ev_config/bitmap_scan skip cleanly."""
    pools = _block_26701700_pools(with_protocol_fee=True)
    tick_deltas = _block_26701700_tick_deltas()
    win_model = _build_win_model()
    inv_state = InventoryState(
        reth_balance_wei=1_077_000_000_000_000_001,
        eth_balance_wei=652_000_000_000_000_000,
    )
    risk_policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD, max_basis_stress_bps=200)

    # 1. Negative spread (protocol rate 1.0 ETH/rETH < ~1.178 DEX rate) + infeasible mega size.
    low_rate = 1_000_000_000_000_000_000
    sizes = (10**17, 5_000_000 * 10**18)
    req_neg = build_rust_reth_block_request(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=low_rate,
        pools=pools,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        tick_deltas_by_venue=tick_deltas,
        inventory_state=inv_state,
        risk_policy=risk_policy,
        win_model=win_model,
        gas_profile=WAVE18_GAS_PROFILE,
    )
    rust_neg = bridge.evaluate_reth_block(req_neg)
    py_neg = evaluate_reth_block_python_reference(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=low_rate,
        pools=pools,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        tick_deltas_by_venue=tick_deltas,
        inventory_state=inv_state,
        risk_policy=risk_policy,
        win_model=win_model,
        gas_profile=WAVE18_GAS_PROFILE,
    )
    mm, diffs = diff_rust_reth_block_eval(rust_neg, py_neg)
    assert mm == 0, diffs
    assert rust_neg["best_size_reth_wei"] is None
    assert rust_neg["best_mode"] == "skip"
    assert rust_neg["best_ev_wei"] == 0
    assert rust_neg["size_decisions"][0]["spread_bps"] < 0
    assert rust_neg["size_decisions"][0]["decision"]["mode"] == ExecutionMode.REJECT.value
    assert rust_neg["size_decisions"][1]["feasible"] is False
    assert rust_neg["size_decisions"][1]["decision"] is None

    # 2. Omitted bitmap_scan and ev_config runs ladder-only cleanly with best_mode == "skip".
    req_min = build_rust_reth_block_request(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        pools=pools,
        probe_sizes_reth_wei=(10**17, 10**18),
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        tick_deltas_by_venue=tick_deltas,
    )
    rust_min = bridge.evaluate_reth_block(req_min)
    assert rust_min["bitmap_scan"] is None
    assert rust_min["best_size_reth_wei"] is None
    assert rust_min["best_mode"] == "skip"
    assert rust_min["best_ev_wei"] == 0
    assert all(entry["decision"] is None for entry in rust_min["size_decisions"])


# --------------------------------------------------------------------------- 3. Shadow monitor


def test_shadow_monitor_evaluate_live_block_unified_rust_block_parity_and_primary(
    bridge: FastpathBridge,
) -> None:
    """Shadow monitor wires use_unified_rust_block=True cleanly in both parity and primary modes."""
    pools = _block_26701700_pools(with_protocol_fee=True)
    tick_deltas = _block_26701700_tick_deltas()
    bm_plan, bm_raw = _block_26701700_bitmap_fixture(pools)
    win_model = _build_win_model()
    bribe_model = _build_6band_bribe_model(min_samples=2)
    ledger = VirtualInventoryLedger()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD, max_basis_stress_bps=200)
    obs = BlockObservation(
        chain_id=1,
        block_number=BLOCK_26701700_NUMBER,
        block_hash="0x" + "12" * 32,
        timestamp=1_766_700_000,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        reth_total_collateral_wei=0,
        best_dex_venue=None,
        best_dex_effective_cost_wad=None,
        best_dex_liquidity=0,
        pools=tuple(pools),
    )

    ev_parity = evaluate_live_block(
        obs,
        ledger,
        policy,
        win_model,
        gas_profile=WAVE18_GAS_PROFILE,
        bribe_model=bribe_model,
        bribe_quantile=BribeQuantile.P50,
        use_rust_kernel=True,
        rust_bridge=bridge,
        rust_split_mode="parity",
        rust_split_bridge=bridge,
        tick_deltas_by_venue=tick_deltas,
        route_gas=WAVE18_ROUTE_GAS,
        use_unified_rust_block=True,
        rust_block_bridge=bridge,
        bitmap_plan=bm_plan,
        bitmap_raw_results=bm_raw,
        bitmap_max_ticks_per_venue=8,
    )
    assert ev_parity.unified_rust_block_audit is not None
    assert ev_parity.unified_rust_block_audit.unified_calls == 1
    assert ev_parity.unified_rust_block_audit.parity_mismatches == 0, (
        ev_parity.unified_rust_block_audit.parity_diffs
    )
    assert ev_parity.rust_split_parity_mismatches == 0
    assert ev_parity.rust_split_batched_calls == 1
    assert ev_parity.rust_bitmap_scans == 1
    assert ev_parity.rust_bitmap_parity_mismatches == 0
    assert ev_parity.to_dict()["unified_rust_block"]["parity_mismatches"] == 0
    assert ev_parity.compact_summary_dict()["unified_rust_block_mismatches"] == 0

    ev_primary = evaluate_live_block(
        obs,
        ledger,
        policy,
        win_model,
        gas_profile=WAVE18_GAS_PROFILE,
        bribe_model=bribe_model,
        bribe_quantile=BribeQuantile.P50,
        use_rust_kernel=True,
        rust_bridge=bridge,
        rust_split_mode="primary",
        rust_split_bridge=bridge,
        tick_deltas_by_venue=tick_deltas,
        route_gas=WAVE18_ROUTE_GAS,
        use_unified_rust_block=True,
        rust_block_bridge=bridge,
        bitmap_plan=bm_plan,
        bitmap_raw_results=bm_raw,
        bitmap_max_ticks_per_venue=8,
    )
    assert ev_primary.unified_rust_block_audit is not None
    assert ev_primary.unified_rust_block_audit.unified_calls == 1
    assert ev_primary.unified_rust_block_audit.parity_mismatches == 0
    assert ev_primary.python_split_latency_ns is None
    assert ev_primary.split_routing_ladder == ev_parity.split_routing_ladder
    assert (
        ev_primary.unified_rust_block_audit.best_size_reth_wei
        == ev_parity.unified_rust_block_audit.best_size_reth_wei
    )
    assert (
        ev_primary.unified_rust_block_audit.best_ev_wei
        == ev_parity.unified_rust_block_audit.best_ev_wei
    )

    # RethShadowConfig fails closed on invalid use_unified_rust_block combinations.
    cfg_ok = RethShadowConfig.from_flags(
        use_rust_kernel=True, enable_split_routing=True, use_unified_rust_block=True
    )
    assert cfg_ok.use_unified_rust_block is True
    assert cfg_ok.to_dict()["use_unified_rust_block"] is True
    with pytest.raises(ValueError, match="use_rust_kernel"):
        RethShadowConfig(
            use_rust_kernel=False, enable_split_routing=True, use_unified_rust_block=True
        )
    with pytest.raises(ValueError, match="enable_split_routing"):
        RethShadowConfig(
            use_rust_kernel=True, enable_split_routing=False, use_unified_rust_block=True
        )


# --------------------------------------------------------------------------- 4. Fail-closed checks


def test_unified_reth_block_hostile_inputs_and_safety_flags_fail_closed(
    bridge: FastpathBridge,
) -> None:
    """Reject mismatched rates/fees, floats, bools, negatives, unknown fields, and unsafe flags."""
    pools = _block_26701700_pools(with_protocol_fee=True)
    win_model = _build_win_model()
    bribe_model = _build_6band_bribe_model(min_samples=1)
    valid_req = build_rust_reth_block_request(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        pools=pools,
        probe_sizes_reth_wei=(10**17,),
        route_gas=WAVE18_ROUTE_GAS,
        preserve_protocol_fee=True,
        inventory_state=InventoryState(reth_balance_wei=2 * WAD, eth_balance_wei=2 * WAD),
        risk_policy=InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD, max_basis_stress_bps=200),
        win_model=win_model,
        bribe_model=bribe_model,
        gas_profile=WAVE18_GAS_PROFILE,
    )

    # 1. Python bridge sanitizer rejects floats, booleans on integer fields, Decimal, non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_block({**valid_req, "base_fee_wei": float("180903106.5")})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_reth_block({**valid_req, "block_number": True})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_reth_block(
            {
                **valid_req,
                "ev_config": {**valid_req["ev_config"], "minipool_count": True},
            }
        )
    with pytest.raises(TypeError):
        bridge.evaluate_reth_block({**valid_req, "protocol_rate_wad": Decimal(WAD)})
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_reth_block(["not", "a", "mapping"])  # type: ignore[arg-type]
    # Deeply nested float, bool-in-list, and non-str key still fail closed with path diagnostics.
    bad_cells = list(valid_req["ev_config"]["win_model"]["cells"])
    bad_cells[0] = {**bad_cells[0], "wins": float("8.0")}
    with pytest.raises(TypeError, match=r"win_model\.cells\[0\]\.wins.*float"):
        bridge.evaluate_reth_block(
            {
                **valid_req,
                "ev_config": {
                    **valid_req["ev_config"],
                    "win_model": {**valid_req["ev_config"]["win_model"], "cells": bad_cells},
                },
            }
        )
    with pytest.raises(TypeError, match=r"probe_sizes_reth_wei\[0\].*boolean"):
        bridge.evaluate_reth_block(
            {**valid_req, "ladder": {**valid_req["ladder"], "probe_sizes_reth_wei": [True]}}
        )
    with pytest.raises(TypeError, match="keys must be strings"):
        bridge.evaluate_reth_block({**valid_req, 123: "bad_key"})  # type: ignore[dict-item]
    # Non-dict Mapping (MappingProxyType) and input non-mutation are preserved.
    proxy_resp = bridge.evaluate_reth_block(MappingProxyType(valid_req))
    assert proxy_resp["execution_eligible"] is False
    assert isinstance(valid_req["protocol_rate_wad"], int)

    # 2. Rust engine rejects mismatched base_fee_wei / protocol_rate_wad, negatives, unknown fields,
    #    mutually exclusive models, and relative route_gas < inventory_gas fail-closed.
    reject_cases: list[dict[str, Any]] = [
        # Mismatched base_fee_wei
        {
            **valid_req,
            "ladder": {**valid_req["ladder"], "base_fee_wei": BLOCK_26701700_BASE_FEE_WEI + 1},
        },
        # Mismatched protocol_rate_wad vs ladder.exchange_rate_wad
        {
            **valid_req,
            "ladder": {
                **valid_req["ladder"],
                "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD - 1,
            },
        },
        # Zero protocol_rate_wad
        {
            **valid_req,
            "protocol_rate_wad": 0,
            "ladder": {**valid_req["ladder"], "exchange_rate_wad": 0},
        },
        # Negative values
        {**valid_req, "base_fee_wei": -1},
        {**valid_req, "block_number": -5},
        # Unknown fields at top level & nested ev_config
        {**valid_req, "rogue_top": 1},
        {**valid_req, "ev_config": {**valid_req["ev_config"], "rogue_ev": 1}},
        # Mutually exclusive win_model & win_override
        {
            **valid_req,
            "ev_config": {
                **valid_req["ev_config"],
                "win_override": {
                    "inventory_win_ppm": 500_000,
                    "inventory_lower_ppm": 400_000,
                    "atomic_win_ppm": 500_000,
                },
            },
        },
        # Mutually exclusive bribe_model & bribe_override_wei
        {
            **valid_req,
            "ev_config": {**valid_req["ev_config"], "bribe_override_wei": 100},
        },
        # Relative route_gas (< inventory_gas) rejected when ev_config is enabled
        {
            **valid_req,
            "ladder": {
                **valid_req["ladder"],
                "route_gas": {"single": 0, "ekubo_single": 0, "dual": 48_500, "tri": 97_000},
            },
        },
    ]
    for bad_req in reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.evaluate_reth_block(bad_req)

    # 3. Raw C-ABI null / empty / malformed JSON / JSON float fail closed.
    for raw_in in (None, b"", b"{not json", b'{"block_number":1,"base_fee_wei":1.5}'):
        raw_resp = _call_raw_c_abi(bridge, raw_in)
        assert raw_resp["ok"] is False

    # 4. Response decoder enforces execution_eligible == False and release_permitted == False.
    good_raw = _call_raw_c_abi(
        bridge,
        json.dumps(
            {
                "block_number": BLOCK_26701700_NUMBER,
                "base_fee_wei": str(BLOCK_26701700_BASE_FEE_WEI),
                "protocol_rate_wad": str(BLOCK_26701700_EXCHANGE_RATE_WAD),
                "ladder": {
                    "exchange_rate_wad": str(BLOCK_26701700_EXCHANGE_RATE_WAD),
                    "base_fee_wei": str(BLOCK_26701700_BASE_FEE_WEI),
                    "pools": [],
                    "probe_sizes_reth_wei": [str(10**17)],
                },
            }
        ).encode("utf-8"),
    )["result"]
    assert _decode_reth_block_result(good_raw)["execution_eligible"] is False
    with pytest.raises(FastpathCallError, match="execution_eligible"):
        _decode_reth_block_result({**good_raw, "execution_eligible": True})
    with pytest.raises(FastpathCallError, match="release_permitted"):
        _decode_reth_block_result({**good_raw, "release_permitted": True})
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_block_result({**good_raw, "schema": "tampered.v1"})

    # 5. Missing optional symbol fails closed cleanly.
    saved = bridge._eval_reth_block_fn
    try:
        bridge._eval_reth_block_fn = None
        with pytest.raises(FastpathCallError, match="oasis_evaluate_reth_block_json"):
            bridge.evaluate_reth_block(valid_req)
    finally:
        bridge._eval_reth_block_fn = saved


# --------------------------------------------------------------------------- 5. Release latency


def test_unified_reth_block_release_latency_under_5ms(bridge: FastpathBridge) -> None:
    """Verify full-block single-FFI release latency (bitmap + 24-tick 5-venue + 6-band EV) < 5ms."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    pools = _block_26701700_pools(with_protocol_fee=True)
    tick_deltas = _block_26701700_tick_deltas()
    bm_plan, bm_raw = _block_26701700_bitmap_fixture(pools)
    py_bm_discovery = extract_tick_bitmap_discovery(bm_plan, bm_raw, max_ticks_per_venue=8)
    win_model = _build_win_model()
    bribe_model = _build_6band_bribe_model(min_samples=2)

    req = build_rust_reth_block_request(
        block_number=BLOCK_26701700_NUMBER,
        base_fee_wei=BLOCK_26701700_BASE_FEE_WEI,
        protocol_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        pools=pools,
        probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        route_gas=WAVE18_ROUTE_GAS,
        preserve_protocol_fee=True,
        tick_deltas_by_venue=tick_deltas,
        bitmap_discovery=py_bm_discovery,
        bitmap_max_ticks_per_venue=8,
        inventory_state=InventoryState(
            reth_balance_wei=1_077_000_000_000_000_001,
            eth_balance_wei=652_000_000_000_000_000,
        ),
        risk_policy=InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD, max_basis_stress_bps=200),
        win_model=win_model,
        bribe_model=bribe_model,
        bribe_quantile=BribeQuantile.P50,
        gas_profile=WAVE18_GAS_PROFILE,
        minipool_count=1,
    )

    # Warmup 10 rounds, then measure 100 full-block single-FFI calls.
    for _ in range(10):
        resp = bridge.evaluate_reth_block(req)
        assert resp["execution_eligible"] is False

    timings_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        resp = bridge.evaluate_reth_block(req)
        timings_ns.append(time.perf_counter_ns() - t0)
        assert resp["release_permitted"] is False

    timings_ns.sort()
    p50_ms = statistics.median(timings_ns) / 1_000_000.0
    p95_ms = timings_ns[94] / 1_000_000.0
    print(f"unified_reth_block_release_latency: p50={p50_ms:.3f}ms p95={p95_ms:.3f}ms")
    assert p50_ms < 5.0, f"expected release p50 < 5.0ms, got p50={p50_ms:.3f}ms p95={p95_ms:.3f}ms"
