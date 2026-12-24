"""Differential 0-tick / 0-wei / 0-bps parity tests for Rust tickBitmap scanner,
batched single-FFI CL split ladder optimizer, and Uniswap v4 protocolFee pricing.
"""

import ctypes
import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.cl_depth_quote import UNISWAP_MAX_TICK, UNISWAP_MIN_TICK
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    MultiVenueSplitPlan,
    TickLiquidityDelta,
    VenueSplitLeg,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    build_bitmap_word_plan,
    compute_tick_word_and_bit,
    extract_initialized_ticks_from_bitmaps,
    extract_tick_bitmap_discovery,
    tick_deltas_to_json,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE

# Real Ethereum Mainnet block 26,701,700 (Wave 14/15 Osaka fork & tickBitmap probe anchor).
BLOCK_26701700_EXCHANGE_RATE_WAD = 1_178_421_092_960_049_621
BLOCK_26701700_BASE_FEE_WEI = 180_903_106
BLOCK_26701700_EXTRA_LEG_GAS = 48_500
BLOCK_26701700_EKUBO_SQRT_RAW = 38_107_944_355_029_531_064_202_071_734
BLOCK_26701700_EKUBO_FIXED_X128 = 314_407_131_969_620_132_676_481_290_300_135_833_600

# Real Ethereum Mainnet block 26,701,700 UniV4 EVM swap verification anchor:
# c1acf514: slot0.lpFee = 20,500, slot0.protocolFee = 4,097,000 ((1000 << 12) | 1000) -> 21,480.
# e8cd99d0: slot0.lpFee = 500, slot0.protocolFee = 512,125 ((125 << 12) | 125) -> 625.
C1_PROTOCOL_FEE = 4_097_000
E8_PROTOCOL_FEE = 512_125
C1_RETH_OUT_WEI = 5_084_749_900_694_520_684
C1_EVM_EXACT_ETH_IN_WEI = 5_967_336_322_398_841_549

C1_VENUE = "univ4_eth_reth_c1acf514"
E8_VENUE = "univ4_eth_reth_e8cd99d0"

SEVEN_LADDER_SIZES_RETH_WEI: tuple[int, ...] = (
    10**17,  # 0.1 rETH
    10**18,  # 1.0 rETH
    2 * 10**18,  # 2.0 rETH
    5 * 10**18,  # 5.0 rETH
    10 * 10**18,  # 10.0 rETH
    20 * 10**18,  # 20.0 rETH
    50 * 10**18,  # 50.0 rETH
)


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if getattr(instance._cdll, "oasis_scan_tick_bitmaps_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_scan_tick_bitmaps_json export")
    if getattr(instance._cdll, "oasis_optimize_cl_split_ladder_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_optimize_cl_split_ladder_json export")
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


def _bits(*positions: int) -> int:
    word = 0
    for pos in positions:
        word |= 1 << pos
    return word


def _u256_bytes(val: int) -> bytes:
    return val.to_bytes(32, "big", signed=False)


def _u256_hex(val: int) -> str:
    return f"0x{val:064x}"


def _block_26701700_pools(
    *,
    with_protocol_fee: bool = False,
    precombine_protocol_fee: bool = False,
) -> list[dict[str, Any]]:
    """Return the exact 5-venue pool snapshots at Ethereum Mainnet block 26,701,700."""
    c1_fee = 21_480 if precombine_protocol_fee else 20_500
    e8_fee = 625 if precombine_protocol_fee else 500
    c1_pool: dict[str, Any] = {
        "venue": C1_VENUE,
        "orientation": "eth_reth",
        "protocol": "univ4",
        "tick_spacing": 205,
        "fee_pips": c1_fee,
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
        "fee_pips": e8_fee,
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
    """Return the exact Wave 14 block 26,701,700 24-tick verified orderbook."""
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


def _assert_leg_exact_parity(rust_leg: dict[str, Any], py_leg: VenueSplitLeg) -> None:
    assert rust_leg["venue"] == py_leg.venue
    assert rust_leg["protocol"] == py_leg.protocol
    assert rust_leg["reth_out_wei"] == py_leg.reth_out_wei
    assert rust_leg["eth_in_wei"] == py_leg.eth_in_wei
    assert rust_leg["effective_cost_wad"] == py_leg.effective_cost_wad
    assert rust_leg["marginal_gas_wei"] == py_leg.marginal_gas_wei
    assert rust_leg["ticks_crossed"] == py_leg.ticks_crossed


def _assert_plan_exact_parity(rust_plan: dict[str, Any], py_plan: MultiVenueSplitPlan) -> None:
    assert rust_plan["total_reth_out_wei"] == py_plan.total_reth_out_wei
    assert rust_plan["total_eth_in_wei"] == py_plan.total_eth_in_wei
    assert rust_plan["total_extra_gas_wei"] == py_plan.total_extra_gas_wei
    assert rust_plan["total_all_in_cost_wei"] == py_plan.total_all_in_cost_wei
    assert rust_plan["effective_cost_wad"] == py_plan.effective_cost_wad
    assert rust_plan["spread_bps"] == py_plan.spread_bps
    assert rust_plan["best_single_venue"] == py_plan.best_single_venue
    assert rust_plan["best_single_all_in_cost_wei"] == py_plan.best_single_all_in_cost_wei
    assert rust_plan["savings_vs_best_single_wei"] == py_plan.savings_vs_best_single_wei
    assert rust_plan["is_split"] is py_plan.is_split
    assert rust_plan["feasible"] is py_plan.feasible
    assert rust_plan["reasons"] == list(py_plan.reasons)
    assert rust_plan["execution_eligible"] is False
    assert rust_plan["release_permitted"] is False
    assert len(rust_plan["legs"]) == len(py_plan.legs)
    for rust_leg, py_leg in zip(rust_plan["legs"], py_plan.legs, strict=True):
        _assert_leg_exact_parity(rust_leg, py_leg)


def _call_raw_c_abi(bridge: FastpathBridge, raw_fn: Any, raw_bytes: bytes | None) -> dict[str, Any]:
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


def _words_from_ticks(ticks: Sequence[int], tick_spacing: int) -> dict[int, int]:
    words: dict[int, int] = {}
    for tick in ticks:
        word_pos, bit_pos = compute_tick_word_and_bit(tick, tick_spacing)
        words[word_pos] = words.get(word_pos, 0) | (1 << bit_pos)
    return words


# --------------------------------------------------------------------------- 1. tickBitmap parity


def test_scan_tick_bitmaps_wave14_block_26701700_zero_mismatch_parity(
    bridge: FastpathBridge,
) -> None:
    """0-tick / 0-mismatch parity between Rust scan_tick_bitmaps and Python cl_tick_bitmap
    across Wave 14 block 26,701,700 multi-word bitmaps (incl. c1acf514 -1435 cliff & 15-bit v3_100).
    """
    pools_by_venue = {p["venue"]: p for p in _block_26701700_pools()}
    plan = build_bitmap_word_plan(pools_by_venue, words_per_venue=2)

    # Construct exact Wave 14 bitmaps per venue, including behind-active bits that MUST be masked!
    v3_100_window_ticks = (
        1_572,
        1_604,
        1_609,
        1_612,
        1_616,
        1_618,
        1_619,
        1_620,
        1_650,
        1_700,
        1_750,
        1_792,
        1_800,
        1_850,
        1_900,
    )
    venue_words: dict[str, dict[int, int]] = {
        # 15 initialized bits in window + 2 behind-active bits (1556, 1571)
        "univ3_100": _words_from_ticks((1_556, 1_571, *v3_100_window_ticks), 1),
        # 4 initialized bits across words 0 & 1 + behind-active 1560
        "univ3_500": _words_from_ticks((1_560, 1_590, 1_690, 1_930, 2_870), 10),
        # Wave 14 single-bit -1435 cliff across 506 tick spacings + behind-active -1230
        C1_VENUE: _words_from_ticks((-1_230, -1_435), 205),
        # 3 initialized bits across words -1 & -2 + behind-active -1550
        E8_VENUE: _words_from_ticks((-1_550, -1_660, -1_830, -3_570), 10),
    }

    raw_results: list[tuple[bool, bytes]] = []
    for spec in plan.venue_specs:
        wmap = venue_words[spec.venue]
        raw_results.extend((True, _u256_bytes(wmap.get(wp, 0))) for wp in spec.word_positions)

    for max_ticks in (1, 8, 16):
        py_discovery = extract_tick_bitmap_discovery(
            plan, raw_results, max_ticks_per_venue=max_ticks
        )
        py_ticks = extract_initialized_ticks_from_bitmaps(
            plan, raw_results, max_ticks_per_venue=max_ticks
        )

        # Test BOTH integer U256 words and 32-byte 0x-hex words through Rust FFI!
        for use_hex in (False, True):
            rust_venues: list[dict[str, Any]] = []
            for spec in plan.venue_specs:
                wmap = venue_words[spec.venue]
                venue_req: dict[str, Any] = {
                    "venue": spec.venue,
                    "orientation": spec.orientation,
                    "tick": spec.active_tick,
                    "tick_spacing": spec.tick_spacing,
                    "words": [
                        {
                            "word_pos": wp,
                            "word": _u256_hex(wmap.get(wp, 0)) if use_hex else wmap.get(wp, 0),
                        }
                        for wp in spec.word_positions
                    ],
                }
                if spec.venue == C1_VENUE:
                    venue_req["initial_liquidity"] = 3_644_117_579_514_972_831_030
                    venue_req["tick_liquidity_deltas"] = [
                        {"tick": -1_435, "liquidity_net": 3_644_117_579_514_972_831_030}
                    ]
                elif spec.venue == E8_VENUE:
                    venue_req["initial_liquidity"] = 12_664_809_691_715_895_223
                    venue_req["tick_liquidity_deltas"] = [
                        {"tick": -1_660, "liquidity_net": 163_592_797_958_517_122},
                        {"tick": -1_830, "liquidity_net": 410_327_087_092_509_836},
                        {"tick": -3_570, "liquidity_net": 12_090_889_806_664_868_265},
                    ]
                rust_venues.append(venue_req)

            rust_resp = bridge.scan_tick_bitmaps(
                {"max_ticks_per_venue": max_ticks, "venues": rust_venues}
            )
            _assert_no_floats(rust_resp)
            assert rust_resp["execution_eligible"] is False
            assert rust_resp["release_permitted"] is False
            assert len(rust_resp["results"]) == len(plan.venue_specs)

            rust_by_venue = {item["venue"]: item for item in rust_resp["results"]}
            assert set(rust_by_venue) == set(py_ticks)
            for venue, py_item in py_discovery.items():
                r_item = rust_by_venue[venue]
                assert tuple(r_item["initialized_ticks"]) == py_ticks[venue]
                assert tuple(r_item["initialized_ticks"]) == py_item.initialized_ticks
                assert (
                    r_item["total_initialized_ticks_in_window"]
                    == py_item.total_initialized_ticks_in_window
                )
                assert r_item["window_start_tick"] == py_item.window_start_tick
                assert r_item["window_end_tick"] == py_item.window_end_tick
                assert r_item["words_scanned"] == py_item.words_decoded
                assert r_item["execution_eligible"] is False
                assert r_item["release_permitted"] is False

            # Verify Wave 14 specific counts & liquidity cliffs:
            assert rust_by_venue["univ3_100"]["total_initialized_ticks_in_window"] == 15
            assert rust_by_venue["univ3_100"]["initialized_ticks"] == list(
                v3_100_window_ticks[:max_ticks]
            )
            assert rust_by_venue[C1_VENUE]["total_initialized_ticks_in_window"] == 1
            assert rust_by_venue[C1_VENUE]["initialized_ticks"] == [-1_435]
            assert rust_by_venue[C1_VENUE]["liquidity_cliff_tick"] == -1_435
            assert rust_by_venue[C1_VENUE]["liquidity_path"] == [0]
            assert rust_by_venue[E8_VENUE]["liquidity_cliff_tick"] == -3_570
            assert rust_by_venue[E8_VENUE]["liquidity_path"] == [
                12_501_216_893_757_378_101,
                12_090_889_806_664_868_265,
                0,
            ]


def test_scan_tick_bitmaps_signed_floor_and_limb_boundary_parity(
    bridge: FastpathBridge,
) -> None:
    """0-mismatch parity across negative floor division edges and all 64-bit limb boundaries."""
    base_pools = {p["venue"]: p for p in _block_26701700_pools()}
    all_ones = (1 << 256) - 1

    # Test signed floor ticks & word boundaries on both eth_reth (down) and reth_weth (up).
    edge_cases: list[tuple[str, int, int]] = [
        (C1_VENUE, -1, all_ones),
        (C1_VENUE, -205, _bits(0, 63, 64, 127, 128, 191, 192, 255)),
        (C1_VENUE, -206, all_ones),
        (C1_VENUE, -1_354, _bits(248, 249, 250)),
        (C1_VENUE, 0, all_ones),
        (E8_VENUE, -10, _bits(0, 128, 254, 255)),
        (E8_VENUE, -2_560, all_ones),
        (E8_VENUE, -2_561, all_ones),
        ("univ3_100", 0, all_ones),
        ("univ3_100", 63, all_ones),
        ("univ3_100", 64, all_ones),
        ("univ3_100", 127, all_ones),
        ("univ3_100", 191, all_ones),
        ("univ3_100", 255, all_ones),
        ("univ3_100", 1_566, _bits(0, 30, 31, 64, 128, 255)),
        ("univ3_500", 2_559, _bits(0, 1, 63, 64, 255)),
    ]

    for venue, active_tick, word_val in edge_cases:
        pool = {**base_pools[venue], "tick": active_tick}
        plan = build_bitmap_word_plan({venue: pool}, words_per_venue=2)
        spec = plan.venue_specs[0]
        raw_results = [(True, _u256_bytes(word_val)) for _ in spec.word_positions]
        py_disc = extract_tick_bitmap_discovery(plan, raw_results, max_ticks_per_venue=16)[venue]

        rust_resp = bridge.scan_tick_bitmaps(
            {
                "max_ticks_per_venue": 16,
                "venues": [
                    {
                        "venue": venue,
                        "orientation": spec.orientation,
                        "tick": active_tick,
                        "tick_spacing": spec.tick_spacing,
                        "words": [{"word_pos": wp, "word": word_val} for wp in spec.word_positions],
                    }
                ],
            }
        )
        r_item = rust_resp["results"][0]
        assert tuple(r_item["initialized_ticks"]) == py_disc.initialized_ticks, (
            f"tick mismatch for {venue} active_tick={active_tick}"
        )
        assert (
            r_item["total_initialized_ticks_in_window"] == py_disc.total_initialized_ticks_in_window
        )
        assert r_item["window_start_tick"] == py_disc.window_start_tick
        assert r_item["window_end_tick"] == py_disc.window_end_tick


# --------------------------------------------------------------------------- 2. batched ladder


def test_optimize_cl_split_ladder_block_26701700_24tick_five_and_seven_size_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei / 0-bps parity between ONE single FFI call `optimize_cl_split_ladder` (5 & 7 sizes),
    per-size `optimize_cl_split`, and Python `build_multivenue_split_ladder` on block 26,701,700.
    """
    pools = _block_26701700_pools(with_protocol_fee=False)
    tick_deltas = _block_26701700_tick_deltas()
    tick_deltas_json = tick_deltas_to_json(tick_deltas)

    for probe_sizes in (DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI, SEVEN_LADDER_SIZES_RETH_WEI):
        py_ladder = build_multivenue_split_ladder(
            pools,
            BLOCK_26701700_EXCHANGE_RATE_WAD,
            BLOCK_26701700_BASE_FEE_WEI,
            probe_sizes_reth_wei=probe_sizes,
            incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
            tick_deltas_by_venue=tick_deltas,
        )

        # ONE single batched C-ABI call for all probe sizes!
        batched_req: dict[str, Any] = {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "base_fee_wei": BLOCK_26701700_BASE_FEE_WEI,
            "pools": pools,
            "probe_sizes_reth_wei": list(probe_sizes),
            "incremental_leg_gas": BLOCK_26701700_EXTRA_LEG_GAS,
            "tick_deltas_by_venue": tick_deltas_json,
        }
        rust_batched = bridge.optimize_cl_split_ladder(batched_req)
        _assert_no_floats(rust_batched)
        assert rust_batched["exchange_rate_wad"] == BLOCK_26701700_EXCHANGE_RATE_WAD
        assert rust_batched["base_fee_wei"] == BLOCK_26701700_BASE_FEE_WEI
        assert rust_batched["execution_eligible"] is False
        assert rust_batched["release_permitted"] is False
        assert len(rust_batched["ladder"]) == len(probe_sizes)

        # 1. Bit-for-bit 0-wei / 0-bps parity with Python build_multivenue_split_ladder!
        for rust_plan, py_plan in zip(rust_batched["ladder"], py_ladder, strict=True):
            _assert_plan_exact_parity(rust_plan, py_plan)

        # 2. Bit-for-bit 0-wei / 0-bps parity with calling optimize_cl_split per individual size!
        for idx, sz in enumerate(probe_sizes):
            single_resp = bridge.optimize_cl_split({**batched_req, "probe_sizes_reth_wei": [sz]})
            assert rust_batched["ladder"][idx] == single_resp["ladder"][0]

        # 3. Permutation invariance on reversed pool order!
        rev_resp = bridge.optimize_cl_split_ladder({**batched_req, "pools": list(reversed(pools))})
        assert rev_resp == rust_batched

        # 4. Verify mega-burn 20 rETH (and 50 rETH on 7-size) rescued via 3-leg split!
        by_size = {plan["total_reth_out_wei"]: plan for plan in rust_batched["ladder"]}
        assert by_size[20 * 10**18]["feasible"] is True
        assert by_size[20 * 10**18]["is_split"] is True
        assert len(by_size[20 * 10**18]["legs"]) == 3
        if 50 * 10**18 in by_size:
            assert by_size[50 * 10**18]["feasible"] is True
            assert by_size[50 * 10**18]["is_split"] is True
            assert len(by_size[50 * 10**18]["legs"]) == 3


# --------------------------------------------------------------------------- 3. UniV4 protocolFee


def test_univ4_protocol_fee_block_26701700_exact_zero_wei_evm_parity(
    bridge: FastpathBridge,
) -> None:
    """Exact 0-wei EVM match for Rust UniV4 protocol_fee on mainnet block 26,701,700 c1acf514.

    Verifies lp_fee=20,500 + protocol_fee=4,097,000 -> swap_fee=21,480
    and eth_in_wei == 5,967,336,322,398,841,549.
    """
    pools_with_pf = _block_26701700_pools(with_protocol_fee=True)
    pools_precombined = _block_26701700_pools(precombine_protocol_fee=True)
    c1_pf = pools_with_pf[2]
    e8_pf = pools_with_pf[3]
    e8_pre = pools_precombined[3]

    # 1. Single-tick depth FFI (evaluate_cl_depth) exact 0-wei match against real EVM!
    depth_resp = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [c1_pf],
            "probe_sizes_reth_wei": [C1_RETH_OUT_WEI],
        }
    )
    q = depth_resp["ladder"][0]["selected_quote"]
    assert q is not None
    assert q["executable_in_active_tick"] is True
    assert q["eth_in_wei"] == C1_EVM_EXACT_ETH_IN_WEI

    # 2. Both optimize_cl_split and optimize_cl_split_ladder produce exact 0-wei EVM match!
    for fn in (bridge.optimize_cl_split, bridge.optimize_cl_split_ladder):
        split_resp = fn(
            {
                "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
                "base_fee_wei": BLOCK_26701700_BASE_FEE_WEI,
                "pools": [c1_pf],
                "probe_sizes_reth_wei": [C1_RETH_OUT_WEI],
            }
        )
        assert split_resp["ladder"][0]["total_eth_in_wei"] == C1_EVM_EXACT_ETH_IN_WEI
        assert split_resp["ladder"][0]["legs"][0]["eth_in_wei"] == C1_EVM_EXACT_ETH_IN_WEI

    # 3. e8cd99d0 (lp_fee=500, protocol_fee=512,125 -> swap_fee=625) exact 0-wei parity!
    e8_depth_pf = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [e8_pf],
            "probe_sizes_reth_wei": [10**15],
        }
    )
    e8_depth_pre = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [e8_pre],
            "probe_sizes_reth_wei": [10**15],
        }
    )
    assert e8_depth_pf == e8_depth_pre

    # 4. Full 5-venue 7-size block 26,701,700 24-tick ladder with protocol_fee matches Python
    #    on pre-combined swap fees (21,480 / 625) to 0 wei / 0 bps across all 7 sizes!
    tick_deltas = _block_26701700_tick_deltas()
    py_precombined = build_multivenue_split_ladder(
        pools_precombined,
        BLOCK_26701700_EXCHANGE_RATE_WAD,
        BLOCK_26701700_BASE_FEE_WEI,
        probe_sizes_reth_wei=SEVEN_LADDER_SIZES_RETH_WEI,
        incremental_leg_gas=BLOCK_26701700_EXTRA_LEG_GAS,
        tick_deltas_by_venue=tick_deltas,
    )
    rust_pf_ladder = bridge.optimize_cl_split_ladder(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "base_fee_wei": BLOCK_26701700_BASE_FEE_WEI,
            "pools": pools_with_pf,
            "probe_sizes_reth_wei": list(SEVEN_LADDER_SIZES_RETH_WEI),
            "incremental_leg_gas": BLOCK_26701700_EXTRA_LEG_GAS,
            "tick_deltas_by_venue": tick_deltas_to_json(tick_deltas),
        }
    )
    for rust_plan, py_plan in zip(rust_pf_ladder["ladder"], py_precombined, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)

    # 5. Backward compatibility: protocol_fee=0 and protocol_fee=None equal omitted protocol_fee.
    c1_omitted = _block_26701700_pools(with_protocol_fee=False)[2]
    c1_zero = {**c1_omitted, "protocol_fee": 0}
    c1_none = {**c1_omitted, "protocol_fee": None}
    q_omit = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [c1_omitted],
            "probe_sizes_reth_wei": [C1_RETH_OUT_WEI],
        }
    )
    q_zero = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [c1_zero],
            "probe_sizes_reth_wei": [C1_RETH_OUT_WEI],
        }
    )
    q_none = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
            "pools": [c1_none],
            "probe_sizes_reth_wei": [C1_RETH_OUT_WEI],
        }
    )
    assert q_omit == q_zero == q_none
    # Confirm protocol_fee actually increased ETH input vs omitting protocol_fee!
    assert q["eth_in_wei"] > q_omit["ladder"][0]["selected_quote"]["eth_in_wei"]


# --------------------------------------------------------------------------- 4. negative controls


def test_bitmap_ladder_and_protocol_fee_hostile_inputs_fail_closed(
    bridge: FastpathBridge,
) -> None:
    """Reject floats, bools, unknown fields, OOB bits, gaps, >32 sizes, and bad protocol_fee."""
    valid_bm_req: dict[str, Any] = {
        "max_ticks_per_venue": 8,
        "venues": [
            {
                "venue": C1_VENUE,
                "orientation": "eth_reth",
                "tick": -1_369,
                "tick_spacing": 205,
                "words": [{"word_pos": -1, "word": _bits(249)}],
            }
        ],
    }
    valid_lad_req: dict[str, Any] = {
        "exchange_rate_wad": BLOCK_26701700_EXCHANGE_RATE_WAD,
        "base_fee_wei": BLOCK_26701700_BASE_FEE_WEI,
        "pools": _block_26701700_pools(with_protocol_fee=True),
        "probe_sizes_reth_wei": [10**17],
    }

    # 1. Python bridge sanitizer rejects floats, bools, Decimal, and non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.scan_tick_bitmaps({**valid_bm_req, "max_ticks_per_venue": float("8")})
    with pytest.raises(TypeError, match="boolean"):
        bridge.scan_tick_bitmaps({**valid_bm_req, "max_ticks_per_venue": True})
    with pytest.raises(TypeError):
        bridge.scan_tick_bitmaps({**valid_bm_req, "max_ticks_per_venue": Decimal(8)})
    with pytest.raises(TypeError, match="mapping"):
        bridge.scan_tick_bitmaps(["not", "a", "mapping"])  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="float"):
        bridge.optimize_cl_split_ladder({**valid_lad_req, "base_fee_wei": float("1.5")})
    with pytest.raises(TypeError, match="boolean"):
        bridge.optimize_cl_split_ladder(
            {**valid_lad_req, "pools": [valid_lad_req["pools"][2] | {"protocol_fee": True}]}
        )
    with pytest.raises(TypeError, match="mapping"):
        bridge.optimize_cl_split_ladder(["not", "a", "mapping"])  # type: ignore[arg-type]

    # 2. Rust bitmap scanner rejects hostile / malformed payloads fail-closed.
    bm_reject_cases: list[dict[str, Any]] = [
        {**valid_bm_req, "rogue_top": 1},
        {**valid_bm_req, "max_ticks_per_venue": 0},
        {**valid_bm_req, "max_ticks_per_venue": 65},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0] | {"rogue": 1}]},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0], valid_bm_req["venues"][0]]},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0] | {"venue": ""}]},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0] | {"tick": UNISWAP_MIN_TICK - 1}]},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0] | {"tick": UNISWAP_MAX_TICK + 1}]},
        {**valid_bm_req, "venues": [valid_bm_req["venues"][0] | {"tick_spacing": 0}]},
        # Non-contiguous words (gap from -1 to -3)
        {
            **valid_bm_req,
            "venues": [
                valid_bm_req["venues"][0]
                | {
                    "words": [
                        {"word_pos": -1, "word": 0},
                        {"word_pos": -3, "word": 0},
                    ]
                }
            ],
        },
        # Out-of-range set bit (3465 << 8 | 255 = 887295 > UNISWAP_MAX_TICK) even past max_ticks=1!
        {
            "max_ticks_per_venue": 1,
            "venues": [
                {
                    "venue": "univ3_100",
                    "orientation": "reth_weth",
                    "tick": 887_270,
                    "tick_spacing": 1,
                    "words": [{"word_pos": 3_465, "word": _bits(231, 232, 255)}],
                }
            ],
        },
        # Malformed hex bitmap word
        {
            **valid_bm_req,
            "venues": [valid_bm_req["venues"][0] | {"words": [{"word_pos": -1, "word": "0x1234"}]}],
        },
        # Cumulative liquidity underflow (< 0)
        {
            **valid_bm_req,
            "venues": [
                valid_bm_req["venues"][0]
                | {
                    "initial_liquidity": 100,
                    "tick_liquidity_deltas": [{"tick": -1_435, "liquidity_net": 101}],
                }
            ],
        },
        # tick_liquidity_deltas without initial_liquidity
        {
            **valid_bm_req,
            "venues": [
                valid_bm_req["venues"][0]
                | {"tick_liquidity_deltas": [{"tick": -1_435, "liquidity_net": 10}]}
            ],
        },
    ]
    for bad_bm in bm_reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.scan_tick_bitmaps(bad_bm)

    # 3. Rust batched split ladder & protocol_fee reject hostile inputs fail-closed.
    c1_pool = valid_lad_req["pools"][2]
    lad_reject_cases: list[dict[str, Any]] = [
        {**valid_lad_req, "probe_sizes_reth_wei": []},
        {**valid_lad_req, "probe_sizes_reth_wei": [10**16] * 33},  # exceeds max 32 sizes
        {**valid_lad_req, "probe_sizes_reth_wei": [0]},
        {**valid_lad_req, "probe_sizes_reth_wei": [-1]},
        {**valid_lad_req, "unknown_field": 1},
        # UniV4 directional protocol_fee > 1000
        {**valid_lad_req, "pools": [c1_pool | {"protocol_fee": 1_001}]},
        # UniV4 protocol_fee > uint24 (0x00FFFFFF)
        {**valid_lad_req, "pools": [c1_pool | {"protocol_fee": 0x0100_0000}]},
        # Negative protocol_fee
        {**valid_lad_req, "pools": [c1_pool | {"protocol_fee": -1}]},
        # Combined swap fee reaching 1,000,000 (100% fee)
        {**valid_lad_req, "pools": [c1_pool | {"fee_pips": 999_999, "protocol_fee": 4_097_000}]},
    ]
    for bad_lad in lad_reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.optimize_cl_split_ladder(bad_lad)

    # 4. Raw C-ABI null / empty / invalid JSON / float checks (bypassing Python sanitizer).
    for raw_fn in (bridge._scan_tick_bitmaps_fn, bridge._optimize_cl_split_ladder_fn):
        for raw_in in (None, b"", b"{not json", b'{"bad":1.5}'):
            resp = _call_raw_c_abi(bridge, raw_fn, raw_in)
            assert resp["ok"] is False, f"expected raw C-ABI rejection for {raw_in!r}"

    # 5. Missing optional FFI symbols degrade cleanly with FastpathCallError.
    saved_bm = bridge._scan_tick_bitmaps_fn
    saved_lad = bridge._optimize_cl_split_ladder_fn
    try:
        bridge._scan_tick_bitmaps_fn = None
        with pytest.raises(FastpathCallError, match="oasis_scan_tick_bitmaps_json"):
            bridge.scan_tick_bitmaps(valid_bm_req)
        bridge._optimize_cl_split_ladder_fn = None
        with pytest.raises(FastpathCallError, match="oasis_optimize_cl_split_ladder_json"):
            bridge.optimize_cl_split_ladder(valid_lad_req)
    finally:
        bridge._scan_tick_bitmaps_fn = saved_bm
        bridge._optimize_cl_split_ladder_fn = saved_lad
