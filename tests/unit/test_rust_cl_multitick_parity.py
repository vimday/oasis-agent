"""Differential 0-wei, 0-bps parity and fail-closed tests for Rust multi-tick CL split router."""

import ctypes
import json
import statistics
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.cl_depth_quote import (
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    MultiVenueSplitPlan,
    TickLiquidityDelta,
    VenueSplitLeg,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    UINT128_MAX,
    encode_ekubo_pool_state_word,
)

# Real Ethereum Mainnet block 26,698,188 (pricing block 26,698,187) 5-venue snapshot.
BLOCK_26698188_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26698188_BASE_FEE_WEI = 77_582_936
BLOCK_26698188_EKUBO_SQRT_RAW = 38_151_067_440_037_256_166_171_754_664
BLOCK_26698188_EKUBO_FIXED_X128 = 315_147_980_928_863_361_557_753_503_771_493_662_720

# Real Ethereum Mainnet block 26,694,373 (pricing block 26,694,372) 5-venue snapshot.
BLOCK_26694373_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694373_EKUBO_SQRT_RAW = 38_151_038_918_317_983_575_705_441_693
BLOCK_26694373_EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if getattr(instance._cdll, "oasis_optimize_cl_split_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_optimize_cl_split_json export")
    return instance


def _block_26698188_pools() -> list[dict[str, Any]]:
    """Return the exact 5-venue pool snapshots at Ethereum Mainnet block 26,698,188."""
    return [
        {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": 1_556,
            "sqrt_price_x96": 85_637_899_232_427_994_812_340_728_318,
            "liquidity": 32_424_063_113_306_559_001_106,
            "usable": True,
        },
        {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": 1_531,
            "sqrt_price_x96": 85_531_887_928_628_282_335_259_110_219,
            "liquidity": 37_547_080_933_288_728_225,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_c1acf514",
            "orientation": "eth_reth",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "tick": -1_323,
            "sqrt_price_x96": 74_158_673_277_967_533_755_567_048_507,
            "liquidity": 3_644_117_579_514_972_831_030,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_e8cd99d0",
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": -1_533,
            "sqrt_price_x96": 73_384_767_977_960_210_892_943_286_471,
            "liquidity": 31_192_864_407_995_508_831,
            "usable": True,
        },
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -153_467,
            "sqrt_ratio_raw": BLOCK_26698188_EKUBO_SQRT_RAW,
            "fixed_sqrt_ratio_x128": BLOCK_26698188_EKUBO_FIXED_X128,
            "liquidity": 3_312_280_389_726_018_400_965,
            "usable": True,
        },
    ]


def _block_26694373_pools() -> list[dict[str, Any]]:
    """Return the exact 5-venue pool snapshots at Ethereum Mainnet block 26,694,373."""
    return [
        {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": 1_556,
            "sqrt_price_x96": 85_637_899_232_427_994_812_340_728_318,
            "liquidity": 32_424_063_113_306_559_001_106,
            "usable": True,
        },
        {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": 1_530,
            "sqrt_price_x96": 85_529_003_553_096_462_658_773_784_012,
            "liquidity": 37_547_080_933_288_728_225,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_c1acf514",
            "orientation": "eth_reth",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "tick": -1_321,
            "sqrt_price_x96": 74_167_827_843_546_299_488_755_410_891,
            "liquidity": 3_644_117_579_514_972_831_030,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_e8cd99d0",
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": -1_521,
            "sqrt_price_x96": 73_426_683_810_339_818_845_197_973_707,
            "liquidity": 31_192_864_407_995_508_831,
            "usable": True,
        },
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -153_471,
            "sqrt_ratio_raw": BLOCK_26694373_EKUBO_SQRT_RAW,
            "fixed_sqrt_ratio_x128": BLOCK_26694373_EKUBO_FIXED_X128,
            "liquidity": 3_366_815_367_523_331_029_232,
            "usable": True,
        },
    ]


def _assert_no_floats(obj: object) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked into CL split payload: {obj!r}")
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_floats(item)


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


def _deltas_to_json(
    deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]],
) -> dict[str, list[dict[str, Any]]]:
    return {
        venue: [delta.to_dict() for delta in entries] for venue, entries in deltas_by_venue.items()
    }


def _call_raw_cl_split_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._optimize_cl_split_fn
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


def test_mainnet_block_26698188_zero_wei_parity_and_exact_savings(bridge: FastpathBridge) -> None:
    """0-wei, 0-bps parity on live mainnet block 26,698,188 (0.1/1/2/5/20 rETH 5-venue ladder)."""
    pools = _block_26698188_pools()
    py_ladder = build_multivenue_split_ladder(
        pools,
        BLOCK_26698188_EXCHANGE_RATE_WAD,
        BLOCK_26698188_BASE_FEE_WEI,
        probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    )

    # Omitting probe_sizes_reth_wei exercises Rust's default 5-size ladder!
    rust_resp = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26698188_EXCHANGE_RATE_WAD,
            "base_fee_wei": BLOCK_26698188_BASE_FEE_WEI,
            "pools": pools,
        }
    )
    _assert_no_floats(rust_resp)
    assert rust_resp["exchange_rate_wad"] == BLOCK_26698188_EXCHANGE_RATE_WAD
    assert rust_resp["base_fee_wei"] == BLOCK_26698188_BASE_FEE_WEI
    assert rust_resp["execution_eligible"] is False
    assert rust_resp["release_permitted"] is False
    assert len(rust_resp["ladder"]) == 5

    for rust_plan, py_plan in zip(rust_resp["ladder"], py_ladder, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)

    # Confirm exact Wave 12 mainnet block 26,698,188 anchor assertions:
    p_01, p_1, p_2, p_5, p_20 = rust_resp["ladder"]

    # 0.1 rETH & 1.0 rETH stay single-venue optimal (do not waste extra leg gas).
    assert p_01["is_split"] is False
    assert p_01["legs"][0]["venue"] == "univ4_eth_reth_c1acf514"
    assert p_01["spread_bps"] == 110
    assert p_1["is_split"] is False
    assert p_1["legs"][0]["venue"] == "univ4_eth_reth_c1acf514"
    assert p_1["spread_bps"] == 108

    # 2.0 rETH: exact 2-leg split (univ4_c1acf514 + ekubo_964a1828) saving +9,123,289,213,506 wei.
    assert p_2["is_split"] is True
    assert len(p_2["legs"]) == 2
    assert [leg["venue"] for leg in p_2["legs"]] == [
        "univ4_eth_reth_c1acf514",
        EKUBO_ETH_RETH_VENUE,
    ]
    assert p_2["savings_vs_best_single_wei"] == 9_123_289_213_506
    assert p_2["spread_bps"] == 105

    # 5.0 rETH: exact 3-leg split saving +1,373,810,844,820,164 wei after 2 extra leg gases.
    assert p_5["is_split"] is True
    assert len(p_5["legs"]) == 3
    assert [leg["venue"] for leg in p_5["legs"]] == [
        "univ4_eth_reth_c1acf514",
        EKUBO_ETH_RETH_VENUE,
        "univ3_500",
    ]
    assert p_5["savings_vs_best_single_wei"] == 1_373_810_844_820_164
    assert p_5["total_all_in_cost_wei"] == 5_833_586_608_595_746_628
    assert p_5["spread_bps"] == 98

    # 20.0 rETH: exact 3-leg rescue (no single venue can fill 20 rETH inside active tick).
    assert p_20["feasible"] is True
    assert p_20["is_split"] is True
    assert p_20["best_single_venue"] is None
    assert p_20["best_single_all_in_cost_wei"] is None
    assert p_20["reasons"] == ["split_rescued_unfillable_single_venue"]
    assert len(p_20["legs"]) == 3
    assert [leg["venue"] for leg in p_20["legs"]] == [
        "univ4_eth_reth_c1acf514",
        "univ3_100",
        EKUBO_ETH_RETH_VENUE,
    ]
    assert p_20["total_all_in_cost_wei"] == 23_419_091_140_032_830_466
    assert p_20["spread_bps"] == 62

    # Permutation invariance: reversed pool list yields bit-for-bit identical ladder!
    rust_rev = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26698188_EXCHANGE_RATE_WAD,
            "base_fee_wei": BLOCK_26698188_BASE_FEE_WEI,
            "pools": list(reversed(pools)),
            "probe_sizes_reth_wei": list(DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI),
        }
    )
    assert rust_rev == rust_resp

    # Raw C-ABI JSON matches Python's `to_dict()` schema bit-for-bit!
    def _encode_raw_val(v: object) -> object:
        if isinstance(v, int) and not isinstance(v, bool) and v >= 2**63:
            return str(v)
        return v

    raw_payload = json.dumps(
        {
            "exchange_rate_wad": str(BLOCK_26698188_EXCHANGE_RATE_WAD),
            "base_fee_wei": str(BLOCK_26698188_BASE_FEE_WEI),
            "pools": [{k: _encode_raw_val(v) for k, v in pool.items()} for pool in pools],
            "probe_sizes_reth_wei": [str(s) for s in DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    raw_resp = _call_raw_cl_split_c_abi(bridge, raw_payload)
    assert raw_resp["ok"] is True
    assert raw_resp["result"]["execution_eligible"] is False
    assert raw_resp["result"]["release_permitted"] is False
    assert raw_resp["result"]["ladder"] == [plan.to_dict() for plan in py_ladder]


def test_mainnet_block_26694373_low_and_high_gas_collapse_parity(bridge: FastpathBridge) -> None:
    """0-wei parity on block 26,694,373 at 0.1 Gwei (splits win) and 50 Gwei (collapses)."""
    pools = _block_26694373_pools()
    low_gas = 100_000_000  # 0.1 Gwei
    high_gas = 50_000_000_000  # 50 Gwei -> 1 extra leg costs 0.00275 ETH

    for base_fee_wei in (low_gas, high_gas):
        py_ladder = build_multivenue_split_ladder(
            pools,
            BLOCK_26694373_EXCHANGE_RATE_WAD,
            base_fee_wei,
            probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
        )
        rust_resp = bridge.optimize_cl_split(
            {
                "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
                "base_fee_wei": base_fee_wei,
                "pools": pools,
                "probe_sizes_reth_wei": list(DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI),
            }
        )
        _assert_no_floats(rust_resp)
        for rust_plan, py_plan in zip(rust_resp["ladder"], py_ladder, strict=True):
            _assert_plan_exact_parity(rust_plan, py_plan)

        by_size = {p["total_reth_out_wei"]: p for p in rust_resp["ladder"]}
        if base_fee_wei == low_gas:
            assert by_size[5 * 10**18]["is_split"] is True
            assert by_size[5 * 10**18]["savings_vs_best_single_wei"] > 0
            assert by_size[20 * 10**18]["feasible"] is True
            assert by_size[20 * 10**18]["is_split"] is True
            assert by_size[20 * 10**18]["best_single_venue"] is None
        else:
            # At 50 Gwei, extra leg gas (0.00275 ETH) exceeds swap savings on 2 rETH and 5 rETH,
            # so both collapse cleanly back to single-venue optimal!
            for sz in (10**17, 10**18, 2 * 10**18, 5 * 10**18):
                assert by_size[sz]["feasible"] is True
                assert by_size[sz]["is_split"] is False
                assert len(by_size[sz]["legs"]) == 1
                assert by_size[sz]["total_extra_gas_wei"] == 0
                assert by_size[sz]["reasons"] == ["single_venue_optimal"]
            # 20 rETH still rescues unfillable single-venue!
            assert by_size[20 * 10**18]["feasible"] is True
            assert by_size[20 * 10**18]["is_split"] is True
            assert by_size[20 * 10**18]["best_single_venue"] is None

    # Shortlist branch (> 64 combinations): 9 synthetic pools with max_legs=3 (C(9,3) = 84 > 64).
    base_sqrt = uniswap_tick_to_sqrt_price_x96(-1_521) + 10**24
    nine_pools = [
        {
            "venue": f"univ4_eth_reth_pool_{i:02d}",
            "orientation": "eth_reth",
            "tick_spacing": 200,
            "fee_pips": 500 + i * 25,
            "tick": -1_521,
            "sqrt_price_x96": base_sqrt,
            "liquidity": (1 + i) * 10**21,
            "usable": True,
        }
        for i in range(9)
    ]
    py_shortlist = build_multivenue_split_ladder(
        nine_pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(2 * 10**18, 5 * 10**18),
        max_legs=3,
    )
    rust_shortlist = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": nine_pools,
            "probe_sizes_reth_wei": [2 * 10**18, 5 * 10**18],
            "max_legs": 3,
        }
    )
    for rust_plan, py_plan in zip(rust_shortlist["ladder"], py_shortlist, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)


def test_multitick_traversal_downward_upward_gap_and_25_reth_unlock_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei parity across eth_reth downward, reth_weth upward, zero-liq gaps, and 25 rETH."""
    pools = _block_26694373_pools()
    ekubo = next(p for p in pools if p["venue"] == EKUBO_ETH_RETH_VENUE)
    v3_100 = next(p for p in pools if p["venue"] == "univ3_100")
    ekubo_liq = ekubo["liquidity"]
    v3_liq = v3_100["liquidity"]
    low_gas = 100_000_000

    # 1. eth_reth downward multi-tick crossing on Ekubo (2 ticks crossed + varying liquidity_net).
    ekubo_deltas = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, ekubo_liq - (ekubo_liq // 2) + ekubo_liq),
            TickLiquidityDelta(-155_000, -ekubo_liq),
            TickLiquidityDelta(-154_000, ekubo_liq // 2),
        )
    }
    ekubo_sizes = [5 * 10**17, 15 * 10**17, 3 * 10**18, 6 * 10**18]
    py_down = build_multivenue_split_ladder(
        [ekubo],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=ekubo_sizes,
        tick_deltas_by_venue=ekubo_deltas,
    )
    rust_down = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": [ekubo],
            "probe_sizes_reth_wei": ekubo_sizes,
            "tick_deltas_by_venue": _deltas_to_json(ekubo_deltas),
        }
    )
    for rust_plan, py_plan in zip(rust_down["ladder"], py_down, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)
    assert rust_down["ladder"][2]["feasible"] is True
    assert rust_down["ladder"][2]["legs"][0]["ticks_crossed"] == 2
    assert rust_down["ladder"][3]["feasible"] is False

    # 2. reth_weth upward multi-tick crossing on UniV3-100 (2 ticks crossed).
    v3_deltas = {
        "univ3_100": (
            TickLiquidityDelta(1_557, v3_liq // 2),
            TickLiquidityDelta(1_558, -(v3_liq // 2)),
            TickLiquidityDelta(1_559, -v3_liq),
        )
    }
    v3_sizes = [10**18, 3 * 10**18, 5 * 10**18, 8 * 10**18]
    py_up = build_multivenue_split_ladder(
        [v3_100],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=v3_sizes,
        tick_deltas_by_venue=v3_deltas,
    )
    rust_up = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": [v3_100],
            "probe_sizes_reth_wei": v3_sizes,
            "tick_deltas_by_venue": _deltas_to_json(v3_deltas),
        }
    )
    for rust_plan, py_plan in zip(rust_up["ladder"], py_up, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)
    assert rust_up["ladder"][2]["feasible"] is True
    assert rust_up["ladder"][2]["legs"][0]["ticks_crossed"] == 2

    # 3. Zero-liquidity gap traversal (both mid-walk gap L->0->L and starting with L=0!).
    gap_deltas = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, ekubo_liq),
            TickLiquidityDelta(-155_000, -ekubo_liq),
            TickLiquidityDelta(-154_000, ekubo_liq),
        )
    }
    py_gap = build_multivenue_split_ladder(
        [ekubo],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(15 * 10**17,),
        tick_deltas_by_venue=gap_deltas,
    )
    rust_gap = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": [ekubo],
            "probe_sizes_reth_wei": [15 * 10**17],
            "tick_deltas_by_venue": _deltas_to_json(gap_deltas),
        }
    )
    _assert_plan_exact_parity(rust_gap["ladder"][0], py_gap[0])
    assert rust_gap["ladder"][0]["feasible"] is True
    assert rust_gap["ladder"][0]["legs"][0]["ticks_crossed"] == 2

    zero_start_ekubo = ekubo | {"liquidity": 0}
    zero_start_deltas = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-155_000, ekubo_liq),
            TickLiquidityDelta(-154_000, -ekubo_liq),
        )
    }
    py_zstart = build_multivenue_split_ladder(
        [zero_start_ekubo],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(5 * 10**17,),
        tick_deltas_by_venue=zero_start_deltas,
    )
    rust_zstart = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": [zero_start_ekubo],
            "probe_sizes_reth_wei": [5 * 10**17],
            "tick_deltas_by_venue": _deltas_to_json(zero_start_deltas),
        }
    )
    _assert_plan_exact_parity(rust_zstart["ladder"][0], py_zstart[0])
    assert rust_zstart["ladder"][0]["feasible"] is True
    assert rust_zstart["ladder"][0]["legs"][0]["ticks_crossed"] == 1

    # 4. 25 rETH multi-tick unlock across all 5 block 26,694,373 pools!
    unlock_deltas = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, ekubo_liq),
            TickLiquidityDelta(-155_000, 0),
            TickLiquidityDelta(-154_000, 0),
        ),
        "univ3_100": (
            TickLiquidityDelta(1_557, 0),
            TickLiquidityDelta(1_558, 0),
            TickLiquidityDelta(1_559, -v3_liq),
        ),
    }
    # Without tick_deltas -> infeasible!
    py_no_unlock = build_multivenue_split_ladder(
        pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(25 * 10**18,),
    )
    rust_no_unlock = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": pools,
            "probe_sizes_reth_wei": [25 * 10**18],
        }
    )
    _assert_plan_exact_parity(rust_no_unlock["ladder"][0], py_no_unlock[0])
    assert rust_no_unlock["ladder"][0]["feasible"] is False

    # With tick_deltas -> 25 rETH unlocked with 0-wei exact parity!
    py_unlock = build_multivenue_split_ladder(
        pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(25 * 10**18,),
        tick_deltas_by_venue=unlock_deltas,
        max_tick_steps=64,
    )
    rust_unlock = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": pools,
            "probe_sizes_reth_wei": [25 * 10**18],
            "tick_deltas_by_venue": _deltas_to_json(unlock_deltas),
            "max_tick_steps": 64,
        }
    )
    _assert_plan_exact_parity(rust_unlock["ladder"][0], py_unlock[0])
    assert rust_unlock["ladder"][0]["feasible"] is True
    assert rust_unlock["ladder"][0]["is_split"] is True
    assert any(leg["ticks_crossed"] > 0 for leg in rust_unlock["ladder"][0]["legs"])

    # Also test raw 32-byte ekubo_state_word_hex decode with multi-tick split routing.
    raw_ekubo_word = encode_ekubo_pool_state_word(
        BLOCK_26694373_EKUBO_SQRT_RAW,
        ekubo["tick"],
        ekubo_liq,
    )
    pools_with_raw_word = [
        *pools[:4],
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "usable": True,
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "ekubo_state_word_hex": "0x" + raw_ekubo_word.hex(),
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
        },
    ]
    rust_raw_word = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": pools_with_raw_word,
            "probe_sizes_reth_wei": [25 * 10**18],
            "tick_deltas_by_venue": _deltas_to_json(unlock_deltas),
        }
    )
    _assert_plan_exact_parity(rust_raw_word["ladder"][0], py_unlock[0])

    # max_tick_steps=1 cap parity.
    py_capped = build_multivenue_split_ladder(
        [ekubo],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        low_gas,
        probe_sizes_reth_wei=(15 * 10**17, 3 * 10**18),
        tick_deltas_by_venue=ekubo_deltas,
        max_tick_steps=1,
    )
    rust_capped = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "base_fee_wei": low_gas,
            "pools": [ekubo],
            "probe_sizes_reth_wei": [15 * 10**17, 3 * 10**18],
            "tick_deltas_by_venue": _deltas_to_json(ekubo_deltas),
            "max_tick_steps": 1,
        }
    )
    for rust_plan, py_plan in zip(rust_capped["ladder"], py_capped, strict=True):
        _assert_plan_exact_parity(rust_plan, py_plan)


def test_hostile_negative_controls_fail_closed(bridge: FastpathBridge) -> None:
    """Reject floats, unknown fields, negative/overflow liq, unsorted/dup/bad-spacing ticks."""
    pools = _block_26694373_pools()
    ekubo = pools[4]
    v3_100 = pools[0]
    v4_e8 = pools[3]
    valid_req: dict[str, Any] = {
        "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
        "base_fee_wei": 100_000_000,
        "pools": pools,
        "probe_sizes_reth_wei": [10**17],
        "incremental_leg_gas": DEFAULT_INCREMENTAL_LEG_GAS,
    }

    # 1. Empty / unusable pools return infeasible no_liquid_dex_pool (matching Python).
    unusable = [p | {"usable": False} for p in pools]
    py_empty = build_multivenue_split_ladder(
        unusable, BLOCK_26694373_EXCHANGE_RATE_WAD, 100_000_000, probe_sizes_reth_wei=(10**17,)
    )
    rust_empty = bridge.optimize_cl_split({**valid_req, "pools": unusable})
    _assert_plan_exact_parity(rust_empty["ladder"][0], py_empty[0])
    assert rust_empty["ladder"][0]["feasible"] is False
    assert rust_empty["ladder"][0]["reasons"] == ["no_liquid_dex_pool"]

    # 2. Bridge sanitizer rejects floats, bools in integer fields, Decimal, and non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.optimize_cl_split({**valid_req, "exchange_rate_wad": 1.178})
    with pytest.raises(TypeError, match="float"):
        bridge.optimize_cl_split({**valid_req, "base_fee_wei": 0.1})
    with pytest.raises(TypeError, match="float"):
        bridge.optimize_cl_split({**valid_req, "probe_sizes_reth_wei": [10**17 * 1.0]})
    with pytest.raises(TypeError, match="float"):
        bridge.optimize_cl_split(
            {
                **valid_req,
                "tick_deltas_by_venue": {
                    EKUBO_ETH_RETH_VENUE: [{"tick": -154_000, "liquidity_net": 1.5}]
                },
            }
        )
    with pytest.raises(TypeError, match="boolean"):
        bridge.optimize_cl_split({**valid_req, "max_legs": True})
    with pytest.raises(TypeError):
        bridge.optimize_cl_split({**valid_req, "base_fee_wei": Decimal(100)})
    with pytest.raises(TypeError, match="mapping"):
        bridge.optimize_cl_split(["not", "a", "mapping"])  # type: ignore[arg-type]

    # 3. Rust kernel rejects hostile inputs fail-closed with FastpathCallError.
    rust_reject_cases: list[dict[str, Any]] = [
        # Unknown fields (top-level, pool, and tick delta)
        {**valid_req, "unknown_top_level": 1},
        {**valid_req, "pools": [pools[0] | {"unknown_pool_field": 1}]},
        {
            **valid_req,
            "tick_deltas_by_venue": {
                EKUBO_ETH_RETH_VENUE: [{"tick": -154_000, "liquidity_net": "0", "rogue": 1}]
            },
        },
        # Invalid top-level numeric bounds
        {**valid_req, "exchange_rate_wad": 0},
        {**valid_req, "exchange_rate_wad": -1},
        {**valid_req, "base_fee_wei": -1},
        {**valid_req, "incremental_leg_gas": -1},
        {**valid_req, "max_legs": 0},
        {**valid_req, "grid_chunks": 1},
        {**valid_req, "probe_sizes_reth_wei": []},
        {**valid_req, "probe_sizes_reth_wei": [0]},
        {**valid_req, "probe_sizes_reth_wei": [-5]},
        # Non-canonical decimal strings
        {**valid_req, "base_fee_wei": "01"},
        {**valid_req, "base_fee_wei": "-0"},
        {**valid_req, "base_fee_wei": "1e9"},
        # Duplicate usable venue
        {**valid_req, "pools": [pools[0], pools[0]]},
        # Negative liquidity after crossing downward (eth_reth: L - liquidity_net < 0)
        {
            **valid_req,
            "pools": [ekubo],
            "probe_sizes_reth_wei": [2 * 10**18],
            "tick_deltas_by_venue": {
                EKUBO_ETH_RETH_VENUE: [
                    {"tick": -154_000, "liquidity_net": str(ekubo["liquidity"] + 1)}
                ]
            },
        },
        # Negative liquidity after crossing upward (reth_weth: L + liquidity_net < 0)
        {
            **valid_req,
            "pools": [v3_100],
            "probe_sizes_reth_wei": [3 * 10**18],
            "tick_deltas_by_venue": {
                "univ3_100": [{"tick": 1_557, "liquidity_net": str(-(v3_100["liquidity"] + 1))}]
            },
        },
        # Overflowing uint128 / i128 liquidity_net
        {
            **valid_req,
            "pools": [v3_100],
            "probe_sizes_reth_wei": [3 * 10**18],
            "tick_deltas_by_venue": {
                "univ3_100": [{"tick": 1_557, "liquidity_net": str(UINT128_MAX)}]
            },
        },
        {
            **valid_req,
            "pools": [v3_100 | {"liquidity": (1 << 127) + 10}],
            "probe_sizes_reth_wei": [10**35],
            "tick_deltas_by_venue": {
                "univ3_100": [{"tick": 1_557, "liquidity_net": str((1 << 127) - 1)}]
            },
        },
        # Unsorted ticks
        {
            **valid_req,
            "pools": [ekubo],
            "tick_deltas_by_venue": {
                EKUBO_ETH_RETH_VENUE: [
                    {"tick": -154_000, "liquidity_net": "0"},
                    {"tick": -155_000, "liquidity_net": "0"},
                ]
            },
        },
        # Duplicate ticks
        {
            **valid_req,
            "pools": [v3_100],
            "tick_deltas_by_venue": {
                "univ3_100": [
                    {"tick": 1_557, "liquidity_net": "0"},
                    {"tick": 1_557, "liquidity_net": "0"},
                ]
            },
        },
        # Bad tick spacing (v4_e8 has tick_spacing = 10)
        {
            **valid_req,
            "pools": [v4_e8],
            "tick_deltas_by_venue": {
                "univ4_eth_reth_e8cd99d0": [{"tick": -1_525, "liquidity_net": "0"}]
            },
        },
        # Protocol tick bounds violated
        {
            **valid_req,
            "pools": [v3_100],
            "tick_deltas_by_venue": {
                "univ3_100": [{"tick": UNISWAP_MAX_TICK + 1, "liquidity_net": "0"}]
            },
        },
        {
            **valid_req,
            "pools": [v3_100],
            "tick_deltas_by_venue": {
                "univ3_100": [{"tick": UNISWAP_MIN_TICK - 1, "liquidity_net": "0"}]
            },
        },
        {
            **valid_req,
            "pools": [ekubo],
            "tick_deltas_by_venue": {
                EKUBO_ETH_RETH_VENUE: [{"tick": EKUBO_MAX_TICK + 1, "liquidity_net": "0"}]
            },
        },
        {
            **valid_req,
            "pools": [ekubo],
            "tick_deltas_by_venue": {
                EKUBO_ETH_RETH_VENUE: [{"tick": EKUBO_MIN_TICK - 1, "liquidity_net": "0"}]
            },
        },
    ]
    for bad_payload in rust_reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.optimize_cl_split(bad_payload)

    # 4. Direct raw C-ABI checks (bypassing Python sanitizer) confirm Rust rejects floats/null/bool.
    raw_bad_inputs: list[bytes | None] = [
        None,
        b"",
        b"{not json",
        b'{"exchange_rate_wad":1.5,"base_fee_wei":"1","pools":[]}',
        b'{"exchange_rate_wad":"1","base_fee_wei":true,"pools":[]}',
        b'{"exchange_rate_wad":"1","base_fee_wei":-1,"pools":[]}',
        b'{"exchange_rate_wad":"1","base_fee_wei":"1","pools":[],"extra":1}',
    ]
    for raw_in in raw_bad_inputs:
        resp = _call_raw_cl_split_c_abi(bridge, raw_in)
        assert resp["ok"] is False, f"expected raw C-ABI rejection for {raw_in!r}, got {resp}"

    # 5. Missing optional FFI symbol degrades cleanly with FastpathCallError.
    saved_fn = bridge._optimize_cl_split_fn
    try:
        bridge._optimize_cl_split_fn = None
        with pytest.raises(FastpathCallError, match="oasis_optimize_cl_split_json"):
            bridge.optimize_cl_split(valid_req)
    finally:
        bridge._optimize_cl_split_fn = saved_fn


def test_multitick_split_latency_sanity(bridge: FastpathBridge) -> None:
    """Confirm end-to-end ctypes + Rust 5-venue 5-size split ladder is fast and deterministic."""
    payload: dict[str, Any] = {
        "exchange_rate_wad": BLOCK_26698188_EXCHANGE_RATE_WAD,
        "base_fee_wei": BLOCK_26698188_BASE_FEE_WEI,
        "pools": _block_26698188_pools(),
        "probe_sizes_reth_wei": list(DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI),
    }
    for _ in range(10):
        res = bridge.optimize_cl_split(payload)
        assert res["execution_eligible"] is False
        assert res["release_permitted"] is False

    samples_ns: list[int] = []
    for _ in range(50):
        t0 = time.perf_counter_ns()
        res = bridge.optimize_cl_split(payload)
        t1 = time.perf_counter_ns()
        samples_ns.append(t1 - t0)
        assert res["ladder"][3]["savings_vs_best_single_wei"] == 1_373_810_844_820_164

    median_us = statistics.median(samples_ns) / 1_000.0
    assert median_us < 20_000.0, f"unexpectedly slow median latency: {median_us:.1f} us"


def test_block_26701700_24tick_protocol_fee_five_and_seven_size_parity_and_latency(
    bridge: FastpathBridge,
) -> None:
    """0-wei / 0-bps parity and release p50 latency check on block 26,701,700 24-tick ladders.

    Verifies both 5-size (0.1/1/2/5/20 rETH) and 7-size (0.1/1/2/5/10/20/50 rETH) ladders
    with live UniV4 `protocol_fee` (`4,097,000` on `c1acf514` and `512,125` on `e8cd99d0`)
    against pure-Python `build_multivenue_split_ladder` and measures end-to-end Rust FFI p50.
    """
    if getattr(bridge._cdll, "oasis_optimize_cl_split_ladder_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_optimize_cl_split_ladder_json export")

    exchange_rate_wad = 1_178_421_092_960_049_621
    base_fee_wei = 180_903_106
    extra_leg_gas = 48_500
    pools_pf: list[dict[str, Any]] = [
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
        {
            "venue": "univ4_eth_reth_c1acf514",
            "orientation": "eth_reth",
            "protocol": "univ4",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "protocol_fee": 4_097_000,
            "tick": -1_369,
            "sqrt_price_x96": 73_988_455_748_230_334_615_423_663_893,
            "liquidity": 3_644_117_579_514_972_831_030,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_e8cd99d0",
            "orientation": "eth_reth",
            "protocol": "univ4",
            "tick_spacing": 10,
            "fee_pips": 500,
            "protocol_fee": 512_125,
            "tick": -1_563,
            "sqrt_price_x96": 73_273_101_186_649_378_996_118_074_412,
            "liquidity": 12_664_809_691_715_895_223,
            "usable": True,
        },
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "protocol": "ekubo",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -158_175,
            "sqrt_ratio_raw": 38_107_944_355_029_531_064_202_071_734,
            "fixed_sqrt_ratio_x128": 314_407_131_969_620_132_676_481_290_300_135_833_600,
            "liquidity": 2_998_579_885_061_731_080_014,
            "usable": True,
        },
    ]
    tick_deltas: dict[str, tuple[TickLiquidityDelta, ...]] = {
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
        "univ4_eth_reth_c1acf514": (TickLiquidityDelta(-1_435, 3_644_117_579_514_972_831_030),),
        "univ4_eth_reth_e8cd99d0": (
            TickLiquidityDelta(-3_570, 12_090_889_806_664_868_265),
            TickLiquidityDelta(-1_830, 410_327_087_092_509_836),
            TickLiquidityDelta(-1_660, 163_592_797_958_517_122),
        ),
    }
    tick_deltas_json = _deltas_to_json(tick_deltas)
    seven_sizes: tuple[int, ...] = (
        10**17,
        10**18,
        2 * 10**18,
        5 * 10**18,
        10 * 10**18,
        20 * 10**18,
        50 * 10**18,
    )

    for label, probe_sizes, max_p50_us in (
        ("5-size", DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI, 20_000),
        ("7-size", seven_sizes, 30_000),
    ):
        py_ladder = build_multivenue_split_ladder(
            pools_pf,
            exchange_rate_wad,
            base_fee_wei,
            probe_sizes_reth_wei=probe_sizes,
            incremental_leg_gas=extra_leg_gas,
            tick_deltas_by_venue=tick_deltas,
        )
        req: dict[str, Any] = {
            "exchange_rate_wad": exchange_rate_wad,
            "base_fee_wei": base_fee_wei,
            "pools": pools_pf,
            "probe_sizes_reth_wei": list(probe_sizes),
            "incremental_leg_gas": extra_leg_gas,
            "tick_deltas_by_venue": tick_deltas_json,
        }
        rust_resp = bridge.optimize_cl_split_ladder(req)
        _assert_no_floats(rust_resp)
        assert rust_resp["execution_eligible"] is False
        assert rust_resp["release_permitted"] is False
        assert len(rust_resp["ladder"]) == len(py_ladder)
        for rust_plan, py_plan in zip(rust_resp["ladder"], py_ladder, strict=True):
            _assert_plan_exact_parity(rust_plan, py_plan)

        # Warm up and measure pure-integer release p50 latency in microseconds.
        for _ in range(5):
            bridge.optimize_cl_split_ladder(req)
        samples_ns: list[int] = []
        for _ in range(31):
            t0 = time.perf_counter_ns()
            res = bridge.optimize_cl_split_ladder(req)
            t1 = time.perf_counter_ns()
            samples_ns.append(t1 - t0)
            assert res["ladder"][-1]["feasible"] is True
        ordered_ns = sorted(samples_ns)
        p50_us = ordered_ns[len(ordered_ns) // 2] // 1_000
        min_us = ordered_ns[0] // 1_000
        print(f"block_26701700_24tick_pf_{label}: p50={p50_us} us, min={min_us} us")
        assert p50_us < max_p50_us, (
            f"unexpectedly slow {label} 24-tick ladder p50: {p50_us} us (limit {max_p50_us} us)"
        )
