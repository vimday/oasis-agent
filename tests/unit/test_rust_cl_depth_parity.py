"""Differential 0-wei, 0-bps parity and fail-closed tests for the Rust CL depth kernel."""

import ctypes
import json
import statistics
import time
from decimal import Decimal
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.cl_depth_quote import (
    BPS_SCALE,
    DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    ClDepthQuote,
    VenueSelectionForSize,
    build_venue_size_ladder,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    decode_ekubo_pool_state,
    encode_ekubo_pool_state_word,
)

# Real Ethereum Mainnet block 26,694,373 (pricing block 26,694,372) 5-venue snapshot.
BLOCK_26694373_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694373_EKUBO_SQRT_RAW = 38_151_038_918_317_983_575_705_441_693
BLOCK_26694373_EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056

# Real Ethereum Mainnet block 26,694,908 (pricing block 26,694,907) 5-venue snapshot.
BLOCK_26694908_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694908_EKUBO_SQRT_RAW = 38_151_686_209_790_832_824_717_172_436
BLOCK_26694908_EKUBO_FIXED_X128 = 315_158_611_312_284_824_467_679_616_817_082_400_768

# Real Ethereum Mainnet tx 0x582d7584... Ekubo ETH/rETH anchor state.
TX_582D7584_EKUBO_SQRT_RAW = 38_196_471_971_014_548_047_673_516_972
TX_582D7584_EKUBO_TICK = -148_523
TX_582D7584_EKUBO_LIQ = 3_149_251_304_998_771_085_901
TX_582D7584_EFFECTIVE_COST_WAD = 1_160_699_472_088_972_784


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if getattr(instance._cdll, "oasis_evaluate_cl_depth_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_evaluate_cl_depth_json export")
    return instance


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


def _block_26694908_pools() -> list[dict[str, Any]]:
    """Return the exact 5-venue pool snapshots at Ethereum Mainnet block 26,694,908."""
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
            "sqrt_price_x96": 85_531_777_325_901_365_400_830_224_998,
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
            "tick": -153_400,
            "sqrt_ratio_raw": BLOCK_26694908_EKUBO_SQRT_RAW,
            "fixed_sqrt_ratio_x128": BLOCK_26694908_EKUBO_FIXED_X128,
            "liquidity": 3_315_962_938_489_810_670_498,
            "usable": True,
        },
    ]


def _assert_no_floats(obj: object) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked into CL depth payload: {obj!r}")
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_floats(item)


def _assert_quote_exact_parity(rust_q: dict[str, Any], py_q: ClDepthQuote) -> None:
    assert rust_q["venue"] == py_q.venue
    assert rust_q["orientation"] == py_q.orientation
    assert rust_q["protocol"] == py_q.protocol
    assert rust_q["reth_out_wei"] == py_q.reth_out_wei
    assert rust_q["tick"] == py_q.tick
    assert rust_q["tick_spacing"] == py_q.tick_spacing
    assert rust_q["active_tick_bound"] == py_q.active_tick_bound
    assert rust_q["liquidity"] == py_q.liquidity
    assert rust_q["max_in_tick_reth_wei"] == py_q.max_in_tick_reth_wei
    assert rust_q["executable_in_active_tick"] is py_q.executable_in_active_tick
    assert rust_q["crosses_active_tick"] is py_q.crosses_active_tick
    assert rust_q["active_tick_fill_bps"] == py_q.active_tick_fill_bps
    assert rust_q["marginal_effective_cost_wad"] == py_q.marginal_effective_cost_wad
    assert rust_q["eth_in_no_fee_wei"] == py_q.eth_in_no_fee_wei
    assert rust_q["eth_in_wei"] == py_q.eth_in_wei
    assert rust_q["effective_cost_wad"] == py_q.effective_cost_wad
    assert rust_q["price_impact_bps"] == py_q.price_impact_bps
    assert rust_q["spread_bps"] == py_q.spread_bps
    assert rust_q["sqrt_price_next"] == py_q.sqrt_price_next
    assert rust_q["execution_eligible"] is False
    assert rust_q["release_permitted"] is False


def _assert_selection_exact_parity(
    rust_sel: dict[str, Any],
    py_sel: VenueSelectionForSize,
) -> None:
    assert rust_sel["reth_out_wei"] == py_sel.reth_out_wei
    assert rust_sel["exchange_rate_wad"] == py_sel.exchange_rate_wad
    assert rust_sel["selected_venue"] == py_sel.selected_venue
    assert rust_sel["effective_cost_wad"] == py_sel.effective_cost_wad
    assert rust_sel["spread_bps"] == py_sel.spread_bps
    assert rust_sel["liquidity"] == py_sel.liquidity
    assert rust_sel["all_venues_cross_tick"] is py_sel.all_venues_cross_tick
    assert rust_sel["executable_venues_count"] == py_sel.executable_venues_count
    assert rust_sel["usable_venues_count"] == py_sel.usable_venues_count
    assert rust_sel["marginal_best_venue"] == py_sel.marginal_best_venue
    assert rust_sel["marginal_best_effective_cost_wad"] == py_sel.marginal_best_effective_cost_wad
    assert rust_sel["depth_overrode_marginal"] is py_sel.depth_overrode_marginal
    assert rust_sel["execution_eligible"] is False
    assert rust_sel["release_permitted"] is False
    if py_sel.selected_quote is None:
        assert rust_sel["selected_quote"] is None
    else:
        assert rust_sel["selected_quote"] is not None
        _assert_quote_exact_parity(rust_sel["selected_quote"], py_sel.selected_quote)
    assert len(rust_sel["quotes"]) == len(py_sel.quotes)
    for rust_q, py_q in zip(rust_sel["quotes"], py_sel.quotes, strict=True):
        _assert_quote_exact_parity(rust_q, py_q)


def _call_raw_cl_depth_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._eval_cl_depth_fn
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


def test_mainnet_block_26694373_five_venue_zero_wei_parity_and_boundaries(
    bridge: FastpathBridge,
) -> None:
    """0-wei, 0-bps parity on mainnet block 26,694,373 across 8 sizes incl. exact tick boundary."""
    pools = _block_26694373_pools()
    probe_sizes = [
        10**15,
        10**16,
        13_056_920_320_108_662,  # exact e8cd99d0 max_in_tick_reth_wei
        13_056_920_320_108_663,  # exact e8cd99d0 max_in_tick_reth_wei + 1
        10**17,
        10**18,
        5 * 10**18,
        20 * 10**18,
    ]
    py_ladder = build_venue_size_ladder(
        pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=probe_sizes,
    )
    rust_resp = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": pools,
            "probe_sizes_reth_wei": probe_sizes,
        }
    )
    _assert_no_floats(rust_resp)
    assert rust_resp["exchange_rate_wad"] == BLOCK_26694373_EXCHANGE_RATE_WAD
    assert rust_resp["execution_eligible"] is False
    assert rust_resp["release_permitted"] is False
    assert len(rust_resp["ladder"]) == len(py_ladder)

    for rust_sel, py_sel in zip(rust_resp["ladder"], py_ladder, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)

    # Confirm exact e8cd99d0 single-tick boundary: fits at max_in_tick, fails closed at +1 wei.
    by_size = {entry["reth_out_wei"]: entry for entry in rust_resp["ladder"]}
    at_bound = by_size[13_056_920_320_108_662]
    over_bound = by_size[13_056_920_320_108_663]
    q_e8_fit = next(q for q in at_bound["quotes"] if q["venue"] == "univ4_eth_reth_e8cd99d0")
    q_e8_over = next(q for q in over_bound["quotes"] if q["venue"] == "univ4_eth_reth_e8cd99d0")
    assert q_e8_fit["max_in_tick_reth_wei"] == 13_056_920_320_108_662
    assert q_e8_fit["executable_in_active_tick"] is True
    assert q_e8_fit["active_tick_fill_bps"] == BPS_SCALE
    assert at_bound["executable_venues_count"] == 5
    assert q_e8_over["executable_in_active_tick"] is False
    assert q_e8_over["crosses_active_tick"] is True
    assert q_e8_over["eth_in_wei"] is None
    assert q_e8_over["effective_cost_wad"] is None
    assert over_bound["executable_venues_count"] == 4

    # Also test exact Ekubo and UniV3-100 single-tick boundaries (max_in_tick and max_in_tick + 1).
    ekubo_cap = next(
        q["max_in_tick_reth_wei"] for q in at_bound["quotes"] if q["venue"] == EKUBO_ETH_RETH_VENUE
    )
    v3_100_cap = next(
        q["max_in_tick_reth_wei"] for q in at_bound["quotes"] if q["venue"] == "univ3_100"
    )
    boundary_sizes = [ekubo_cap, ekubo_cap + 1, v3_100_cap, v3_100_cap + 1]
    py_bounds = build_venue_size_ladder(
        pools, BLOCK_26694373_EXCHANGE_RATE_WAD, probe_sizes_reth_wei=boundary_sizes
    )
    rust_bounds = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": pools,
            "probe_sizes_reth_wei": boundary_sizes,
        }
    )
    for rust_sel, py_sel in zip(rust_bounds["ladder"], py_bounds, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)

    # Raw C-ABI JSON matches Python's `to_dict()` schema bit-for-bit!
    def _encode_raw_pool_value(v: object) -> object:
        if isinstance(v, int) and not isinstance(v, bool) and v >= 2**63:
            return str(v)
        return v

    raw_payload = json.dumps(
        {
            "exchange_rate_wad": str(BLOCK_26694373_EXCHANGE_RATE_WAD),
            "pools": [{k: _encode_raw_pool_value(v) for k, v in pool.items()} for pool in pools],
            "probe_sizes_reth_wei": [str(s) for s in probe_sizes],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    raw_resp = _call_raw_cl_depth_c_abi(bridge, raw_payload)
    assert raw_resp["ok"] is True
    assert raw_resp["result"]["execution_eligible"] is False
    assert raw_resp["result"]["release_permitted"] is False
    assert raw_resp["result"]["ladder"] == [entry.to_dict() for entry in py_ladder]


def test_mainnet_block_26694908_five_venue_standard_ladder_parity(bridge: FastpathBridge) -> None:
    """0-wei, 0-bps parity on mainnet block 26,694,908 across the standard 4-size ladder."""
    pools = _block_26694908_pools()
    py_ladder = build_venue_size_ladder(
        pools,
        BLOCK_26694908_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    )
    # Omitting probe_sizes_reth_wei exercises Rust's default 4-size ladder!
    rust_resp = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694908_EXCHANGE_RATE_WAD,
            "pools": pools,
        }
    )
    _assert_no_floats(rust_resp)
    assert len(rust_resp["ladder"]) == 4
    for rust_sel, py_sel in zip(rust_resp["ladder"], py_ladder, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)

    # Confirm exact Wave 11 Aleph live shadow metrics on block 26,694,908.
    expected_summary = [
        (10**16, "univ4_eth_reth_c1acf514", 1_164_997_196_460_896_900, 113, 5),
        (10**17, "univ4_eth_reth_c1acf514", 1_165_027_932_773_401_910, 113, 3),
        (10**18, "univ4_eth_reth_c1acf514", 1_165_335_385_123_323_091, 110, 2),
        (5 * 10**18, "univ4_eth_reth_c1acf514", 1_166_703_805_633_971_242, 98, 1),
    ]
    for entry, (size, venue, eff_cost, spread_bps, exec_count) in zip(
        rust_resp["ladder"], expected_summary, strict=True
    ):
        assert entry["reth_out_wei"] == size
        assert entry["selected_venue"] == venue
        assert entry["effective_cost_wad"] == eff_cost
        assert entry["spread_bps"] == spread_bps
        assert entry["executable_venues_count"] == exec_count
        assert entry["depth_overrode_marginal"] is True


def test_mainnet_tx_582d7584_ekubo_anchor_raw_word_decode_parity(bridge: FastpathBridge) -> None:
    """Verify Rust raw 32-byte Ekubo PoolState word decoding on mainnet tx 0x582d7584."""
    raw_word = encode_ekubo_pool_state_word(
        TX_582D7584_EKUBO_SQRT_RAW,
        TX_582D7584_EKUBO_TICK,
        TX_582D7584_EKUBO_LIQ,
    )
    py_state = decode_ekubo_pool_state(raw_word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)
    assert py_state.tick == TX_582D7584_EKUBO_TICK
    assert py_state.effective_cost_wad == TX_582D7584_EFFECTIVE_COST_WAD

    py_pool = {
        "venue": EKUBO_ETH_RETH_VENUE,
        "orientation": "eth_reth",
        "tick_spacing": 1_000,
        "fee_u64": EKUBO_ETH_RETH_FEE_U64,
        "tick": py_state.tick,
        "fixed_sqrt_ratio_x128": py_state.fixed_sqrt_ratio_x128,
        "liquidity": py_state.liquidity,
        "usable": True,
    }
    # Pass ONLY the raw 32-byte sload() storage word hex + fee_u64 to Rust!
    rust_pool = {
        "venue": EKUBO_ETH_RETH_VENUE,
        "usable": True,
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "ekubo_state_word_hex": "0x" + raw_word.hex(),
        "fee_u64": EKUBO_ETH_RETH_FEE_U64,
    }
    probe_sizes = [10**16, 10**17, 10**18, 2 * 10**18]
    py_ladder = build_venue_size_ladder(
        [py_pool],
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=probe_sizes,
    )
    rust_resp = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": [rust_pool],
            "probe_sizes_reth_wei": probe_sizes,
        }
    )
    for rust_sel, py_sel in zip(rust_resp["ladder"], py_ladder, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)
        quote = rust_sel["quotes"][0]
        assert quote["tick"] == TX_582D7584_EKUBO_TICK
        assert quote["liquidity"] == TX_582D7584_EKUBO_LIQ
        assert quote["marginal_effective_cost_wad"] == TX_582D7584_EFFECTIVE_COST_WAD


def test_mega_burn_all_venues_cross_tick_tie_break_and_negative_spread_parity(
    bridge: FastpathBridge,
) -> None:
    """Verify 50 rETH all-cross fallback, tie-break rules, and negative-spread rounding."""
    pools = _block_26694373_pools()
    mega_size = 50 * 10**18  # 50 rETH exceeds every single venue's active tick
    py_mega = build_venue_size_ladder(
        pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=[mega_size],
    )
    rust_mega = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": pools,
            "probe_sizes_reth_wei": [mega_size],
        }
    )
    _assert_selection_exact_parity(rust_mega["ladder"][0], py_mega[0])
    entry = rust_mega["ladder"][0]
    assert entry["all_venues_cross_tick"] is True
    assert entry["executable_venues_count"] == 0
    assert entry["usable_venues_count"] == 5
    assert entry["selected_venue"] == "univ4_eth_reth_c1acf514"
    assert entry["effective_cost_wad"] is None
    assert entry["spread_bps"] is None
    assert entry["depth_overrode_marginal"] is True
    assert entry["execution_eligible"] is False
    assert entry["release_permitted"] is False

    # Negative spread (exchange_rate_wad below DEX cost) rounds conservatively toward -infinity.
    low_rate = 1_100_000_000_000_000_000
    py_neg = build_venue_size_ladder(pools, low_rate, probe_sizes_reth_wei=[10**16, 10**17])
    rust_neg = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": low_rate,
            "pools": pools,
            "probe_sizes_reth_wei": [10**16, 10**17],
        }
    )
    for rust_sel, py_sel in zip(rust_neg["ladder"], py_neg, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)
        assert rust_sel["spread_bps"] is not None and rust_sel["spread_bps"] < 0

    # Without 2.05%-fee c1acf514: full 4-venue progression e8cd99d0 -> Ekubo -> UniV3-100 -> cross.
    four_pools = [p for p in pools if p["venue"] != "univ4_eth_reth_c1acf514"]
    py_four = build_venue_size_ladder(
        four_pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    )
    rust_four = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": four_pools,
            "probe_sizes_reth_wei": list(DEFAULT_LADDER_PROBE_SIZES_RETH_WEI),
        }
    )
    for rust_sel, py_sel in zip(rust_four["ladder"], py_four, strict=True):
        _assert_selection_exact_parity(rust_sel, py_sel)
    assert [e["selected_venue"] for e in rust_four["ladder"]] == [
        "univ4_eth_reth_e8cd99d0",
        EKUBO_ETH_RETH_VENUE,
        "univ3_100",
        "univ3_100",
    ]
    assert rust_four["ladder"][3]["all_venues_cross_tick"] is True
    assert rust_four["ladder"][3]["effective_cost_wad"] is None

    # Identical effective_cost_wad tie-breaks by highest max_in_tick_reth_wei, then venue name.
    base_sqrt = uniswap_tick_to_sqrt_price_x96(-1_521) + 10**24
    tie_pools = [
        {
            "venue": "a_shallow",
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": -1_521,
            "sqrt_price_x96": base_sqrt,
            "liquidity": 10**23,
            "usable": True,
        },
        {
            "venue": "z_deep",
            "orientation": "eth_reth",
            "tick_spacing": 200,
            "fee_pips": 500,
            "tick": -1_521,
            "sqrt_price_x96": base_sqrt,
            "liquidity": 10**23,
            "usable": True,
        },
    ]
    py_tie = build_venue_size_ladder(tie_pools, 1_178 * 10**15, probe_sizes_reth_wei=[10**15])
    rust_tie = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": 1_178 * 10**15,
            "pools": tie_pools,
            "probe_sizes_reth_wei": [10**15],
        }
    )
    _assert_selection_exact_parity(rust_tie["ladder"][0], py_tie[0])
    assert rust_tie["ladder"][0]["selected_venue"] == "z_deep"


def test_negative_controls_fail_closed(bridge: FastpathBridge) -> None:
    """Reject floats, negatives, unknown JSON fields, zero liq, OOB ticks, and malformed hex."""
    valid_pools = _block_26694373_pools()
    valid_req: dict[str, Any] = {
        "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
        "pools": valid_pools,
        "probe_sizes_reth_wei": [10**16],
    }

    # 1. Zero-liquidity / unusable pools fail closed with empty selection (matching Python).
    zero_liq_pools = [
        valid_pools[0] | {"liquidity": 0},
        valid_pools[1] | {"usable": False},
    ]
    py_empty = build_venue_size_ladder(
        zero_liq_pools, BLOCK_26694373_EXCHANGE_RATE_WAD, probe_sizes_reth_wei=[10**16]
    )
    rust_empty = bridge.evaluate_cl_depth(
        {
            "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
            "pools": zero_liq_pools,
            "probe_sizes_reth_wei": [10**16],
        }
    )
    _assert_selection_exact_parity(rust_empty["ladder"][0], py_empty[0])
    assert rust_empty["ladder"][0]["selected_venue"] is None
    assert rust_empty["ladder"][0]["usable_venues_count"] == 0
    assert rust_empty["ladder"][0]["effective_cost_wad"] is None

    # 2. Python bridge rejects floats, bools in integer fields, Decimal, and non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_cl_depth({**valid_req, "exchange_rate_wad": 1.178})
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_cl_depth({**valid_req, "probe_sizes_reth_wei": [10**16 * 1.0]})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_cl_depth({**valid_req, "pools": [valid_pools[0] | {"fee_pips": True}]})
    with pytest.raises(TypeError):
        bridge.evaluate_cl_depth({**valid_req, "exchange_rate_wad": Decimal(10**18)})
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_cl_depth(["not", "a", "mapping"])  # type: ignore[arg-type]

    # 3. Rust kernel rejects negatives, unknown fields, out-of-range ticks, malformed hex, etc.
    raw_ekubo_word = encode_ekubo_pool_state_word(
        TX_582D7584_EKUBO_SQRT_RAW, TX_582D7584_EKUBO_TICK, TX_582D7584_EKUBO_LIQ
    )
    zero_mantissa_word = encode_ekubo_pool_state_word(1 << 94, 0, 10**18)

    rust_reject_cases: list[dict[str, Any]] = [
        # Negative values on unsigned fields
        {**valid_req, "exchange_rate_wad": -1},
        {**valid_req, "probe_sizes_reth_wei": [-1]},
        {**valid_req, "probe_sizes_reth_wei": [0]},
        {**valid_req, "probe_sizes_reth_wei": []},
        {**valid_req, "exchange_rate_wad": 0},
        {**valid_req, "pools": [valid_pools[0] | {"liquidity": -1}]},
        {**valid_req, "pools": [valid_pools[0] | {"fee_pips": -5}]},
        {**valid_req, "pools": [valid_pools[0] | {"fee_pips": 1_000_000}]},
        {**valid_req, "pools": [valid_pools[0] | {"tick_spacing": 0}]},
        {**valid_req, "pools": [valid_pools[0] | {"tick_spacing": -10}]},
        # Non-canonical decimal strings
        {**valid_req, "exchange_rate_wad": "01"},
        {**valid_req, "exchange_rate_wad": "1.5"},
        {**valid_req, "exchange_rate_wad": "1e18"},
        {**valid_req, "exchange_rate_wad": "0x10"},
        # Unknown JSON fields (top-level and nested pool)
        {**valid_req, "unknown_top_level": 1},
        {**valid_req, "pools": [valid_pools[0] | {"unknown_pool_field": 1}]},
        # Out-of-range ticks (Uniswap & Ekubo)
        {**valid_req, "pools": [valid_pools[0] | {"tick": UNISWAP_MIN_TICK - 1}]},
        {**valid_req, "pools": [valid_pools[0] | {"tick": UNISWAP_MAX_TICK + 1}]},
        {**valid_req, "pools": [valid_pools[4] | {"tick": EKUBO_MIN_TICK - 1}]},
        {**valid_req, "pools": [valid_pools[4] | {"tick": EKUBO_MAX_TICK + 1}]},
        # Malformed hex on ekubo_state_word_hex and pool_id
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "ekubo_state_word_hex": "1234",
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "ekubo_state_word_hex": "0x" + "zz" * 32,
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "ekubo_state_word_hex": "0x" + "00" * 31,
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        # Uninitialized Ekubo word (sqrt_ratio_raw == 0) and zero-mantissa word
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "ekubo_state_word_hex": "0x" + "00" * 32,
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "ekubo_state_word_hex": "0x" + zero_mantissa_word.hex(),
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        # Inconsistent explicit tick vs ekubo_state_word_hex
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": True,
                    "tick": TX_582D7584_EKUBO_TICK + 1,
                    "ekubo_state_word_hex": "0x" + raw_ekubo_word.hex(),
                    "fee_u64": EKUBO_ETH_RETH_FEE_U64,
                }
            ],
        },
        # Malformed pool_id hex (even if pool is unusable!)
        {
            **valid_req,
            "pools": [
                {
                    "venue": EKUBO_ETH_RETH_VENUE,
                    "usable": False,
                    "pool_id": "0xdeadbeef",
                }
            ],
        },
    ]
    for bad_payload in rust_reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.evaluate_cl_depth(bad_payload)

    # 4. Direct raw C-ABI checks (bypassing Python sanitizer) confirm Rust rejects floats/null/bool.
    raw_bad_inputs: list[bytes | None] = [
        None,
        b"",
        b"{not json",
        b'{"exchange_rate_wad":1.5,"pools":[],"probe_sizes_reth_wei":["1"]}',
        b'{"exchange_rate_wad":true,"pools":[],"probe_sizes_reth_wei":["1"]}',
        b'{"exchange_rate_wad":-1,"pools":[],"probe_sizes_reth_wei":["1"]}',
        b'{"exchange_rate_wad":"1","pools":[],"probe_sizes_reth_wei":["1"],"extra":1}',
    ]
    for raw_in in raw_bad_inputs:
        resp = _call_raw_cl_depth_c_abi(bridge, raw_in)
        assert resp["ok"] is False, f"expected raw C-ABI rejection for {raw_in!r}, got {resp}"

    # 5. Missing optional FFI symbol degrades cleanly with FastpathCallError.
    saved_fn = bridge._eval_cl_depth_fn
    try:
        bridge._eval_cl_depth_fn = None
        with pytest.raises(FastpathCallError, match="oasis_evaluate_cl_depth_json"):
            bridge.evaluate_cl_depth(valid_req)
    finally:
        bridge._eval_cl_depth_fn = saved_fn


def test_microsecond_latency_sanity(bridge: FastpathBridge) -> None:
    """Confirm end-to-end ctypes + Rust 5-venue 4-size CL depth ladder runs in microseconds."""
    payload: dict[str, Any] = {
        "exchange_rate_wad": BLOCK_26694373_EXCHANGE_RATE_WAD,
        "pools": _block_26694373_pools(),
        "probe_sizes_reth_wei": list(DEFAULT_LADDER_PROBE_SIZES_RETH_WEI),
    }
    for _ in range(50):
        res = bridge.evaluate_cl_depth(payload)
        assert res["execution_eligible"] is False
        assert res["release_permitted"] is False

    samples_ns: list[int] = []
    for _ in range(500):
        t0 = time.perf_counter_ns()
        res = bridge.evaluate_cl_depth(payload)
        t1 = time.perf_counter_ns()
        samples_ns.append(t1 - t0)
        assert res["ladder"][0]["selected_venue"] == "univ4_eth_reth_c1acf514"

    median_us = statistics.median(samples_ns) / 1_000.0
    p95_us = sorted(samples_ns)[int(len(samples_ns) * 0.95)] / 1_000.0
    assert median_us < 5_000.0, f"unexpectedly slow median latency: {median_us:.1f} us"
    assert p95_us < 20_000.0, f"unexpectedly slow p95 latency: {p95_us:.1f} us"
