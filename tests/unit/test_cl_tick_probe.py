"""Offline pure-integer unit tests for live adjacent multi-tick probe codecs and verification."""

from typing import Any

import pytest
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.cl_depth_quote import (
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
)
from oasis_agent.fastpath.cl_multitick_router import (
    TickLiquidityDelta,
    optimize_multivenue_split_exact_out,
)
from oasis_agent.fastpath.cl_tick_probe import (
    DEFAULT_ADJACENT_TICK_STEPS,
    DEFAULT_INITIAL_ANCHOR_TICKS,
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    EKUBO_TICKS_OFFSET,
    INT24_MAX,
    INT24_MIN,
    INT128_MAX,
    INT128_MIN,
    MAX_ADJACENT_TICK_STEPS,
    MIN_ADJACENT_TICK_STEPS,
    UNIV3_100_ADDRESS,
    UNIV3_500_ADDRESS,
    UNIV3_TICKS_SELECTOR,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_GET_TICK_LIQUIDITY_SELECTOR,
    UNIV4_STATE_VIEW,
    AdjacentTickProbePlan,
    DecodedTickLiquidity,
    build_adjacent_tick_probe_plan,
    compute_ekubo_tick_info_slot,
    decode_adjacent_tick_probe_results,
    decode_ekubo_multi_sload_return,
    decode_ekubo_tick_info_word,
    decode_univ3_ticks_return,
    decode_univ4_get_tick_liquidity_return,
    encode_ekubo_multi_sload_calldata,
    encode_ekubo_tick_info_word,
    encode_univ3_ticks_calldata,
    encode_univ4_get_tick_liquidity_calldata,
    extract_anchor_ticks_from_pools,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    INT32_MAX,
    INT32_MIN,
    UINT128_MAX,
    encode_ekubo_sload_calldata,
)
from scripts.run_reth_burn_live_shadow import (
    UNIV3_POOLS,
    UNIV4_POOLS,
)
from scripts.run_reth_burn_live_shadow import (
    UNIV4_STATE_VIEW as RUNNER_UNIV4_STATE_VIEW,
)

BLOCK_26694373_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694373_EKUBO_SQRT_RAW = 38_151_038_918_317_983_575_705_441_693
BLOCK_26694373_EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056


def _pack_univ3_ticks_return(
    liquidity_gross: int,
    liquidity_net: int,
    *,
    initialized: bool | None = None,
) -> bytes:
    init_flag = (liquidity_gross > 0) if initialized is None else initialized
    return abi_encode(
        ["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"],
        [liquidity_gross, liquidity_net, 0, 0, 0, 0, 0, init_flag],
    )


def _pack_univ4_tick_liquidity_return(liquidity_gross: int, liquidity_net: int) -> bytes:
    return abi_encode(["uint128", "int128"], [liquidity_gross, liquidity_net])


def _block_26694373_live_pools() -> list[dict[str, Any]]:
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
            "status": "ok",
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
            "status": "ok",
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
            "status": "ok",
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
            "status": "ok",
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
            "status": "ok",
        },
    ]


def test_canonical_selectors_constants_and_runner_alignment() -> None:
    assert UNIV3_TICKS_SELECTOR == keccak(b"ticks(int24)")[:4] == bytes.fromhex("f30dba93")
    assert (
        UNIV4_GET_TICK_LIQUIDITY_SELECTOR
        == keccak(b"getTickLiquidity(bytes32,int24)")[:4]
        == bytes.fromhex("caedab54")
    )
    assert EKUBO_SLOAD_SELECTOR == keccak(b"sload()")[:4] == bytes.fromhex("380eb4e0")
    assert EKUBO_TICKS_OFFSET == 0x435A5EB89A296820174331CF5A3902D9FCA683928D56726D8E7ACD6EFB28C568
    assert UNIV4_STATE_VIEW == RUNNER_UNIV4_STATE_VIEW
    assert UNIV3_POOLS[0][1] == UNIV3_100_ADDRESS
    assert UNIV3_POOLS[1][1] == UNIV3_500_ADDRESS
    assert UNIV4_POOLS[0][1] == UNIV4_C1ACF514_POOL_ID
    assert UNIV4_POOLS[1][1] == UNIV4_E8CD99D0_POOL_ID
    assert DEFAULT_ADJACENT_TICK_STEPS == 3
    assert MIN_ADJACENT_TICK_STEPS == 1
    assert MAX_ADJACENT_TICK_STEPS == 8


def test_univ3_ticks_calldata_and_return_codec_and_fail_closed() -> None:
    for tick in (INT24_MIN, UNISWAP_MIN_TICK, -1_530, -1, 0, 1, 1_557, UNISWAP_MAX_TICK, INT24_MAX):
        calldata = encode_univ3_ticks_calldata(tick)
        assert len(calldata) == 36
        assert calldata == UNIV3_TICKS_SELECTOR + abi_encode(["int24"], [tick])

    # Uninitialized all-zero 256-byte return.
    empty = decode_univ3_ticks_return(bytes(256))
    assert empty == DecodedTickLiquidity(liquidity_gross=0, liquidity_net=0, initialized=False)

    # Initialized positive, negative, zero-net, and boundary int128/uint128 values.
    for gross, net in (
        (10**20, 5 * 10**19),
        (10**20, -(10**20)),
        (10**20, 0),
        (UINT128_MAX, INT128_MAX),
        (UINT128_MAX, INT128_MIN),
    ):
        decoded = decode_univ3_ticks_return(_pack_univ3_ticks_return(gross, net))
        assert decoded == DecodedTickLiquidity(
            liquidity_gross=gross, liquidity_net=net, initialized=True
        )

    # Fail-closed rejections on malformed inputs and hostile return bytes.
    with pytest.raises(TypeError):
        encode_univ3_ticks_calldata(True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        encode_univ3_ticks_calldata(1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        encode_univ3_ticks_calldata(INT24_MIN - 1)
    with pytest.raises(ValueError):
        encode_univ3_ticks_calldata(INT24_MAX + 1)
    with pytest.raises(ValueError, match="256 bytes"):
        decode_univ3_ticks_return(bytes(64))
    with pytest.raises(ValueError, match="uint128"):
        bad_gross = (1 << 128).to_bytes(32, "big") + bytes(224)
        decode_univ3_ticks_return(bad_gross)
    with pytest.raises(ValueError, match="int128"):
        bad_net = (10**18).to_bytes(32, "big") + (1 << 127).to_bytes(32, "big") + bytes(192)
        decode_univ3_ticks_return(bad_net)
    with pytest.raises(ValueError, match="initialized"):
        decode_univ3_ticks_return(_pack_univ3_ticks_return(100, 50, initialized=False))
    with pytest.raises(ValueError, match="liquidity_gross > 0"):
        decode_univ3_ticks_return(_pack_univ3_ticks_return(0, 0, initialized=True))
    with pytest.raises(ValueError, match="exceeds"):
        decode_univ3_ticks_return(_pack_univ3_ticks_return(100, -101, initialized=True))
    with pytest.raises(ValueError, match="uint1"):
        bad_bool = bytes(224) + (2).to_bytes(32, "big")
        decode_univ3_ticks_return(bad_bool)


def test_univ4_get_tick_liquidity_calldata_and_return_codec_and_fail_closed() -> None:
    pid_bytes = bytes.fromhex(UNIV4_C1ACF514_POOL_ID[2:])
    for tick in (INT24_MIN, -1_845, -1_435, -1, 0, 1, 205, INT24_MAX):
        calldata = encode_univ4_get_tick_liquidity_calldata(UNIV4_C1ACF514_POOL_ID, tick)
        assert len(calldata) == 68
        assert calldata == UNIV4_GET_TICK_LIQUIDITY_SELECTOR + abi_encode(
            ["bytes32", "int24"], [pid_bytes, tick]
        )

    assert decode_univ4_get_tick_liquidity_return(bytes(64)) == DecodedTickLiquidity(
        liquidity_gross=0, liquidity_net=0, initialized=False
    )
    for gross, net in (
        (3_644_117_579_514_972_831_030, 3_644_117_579_514_972_831_030),
        (5 * 10**21, -2 * 10**21),
        (UINT128_MAX, INT128_MIN),
        (UINT128_MAX, INT128_MAX),
    ):
        decoded = decode_univ4_get_tick_liquidity_return(
            _pack_univ4_tick_liquidity_return(gross, net)
        )
        assert decoded == DecodedTickLiquidity(
            liquidity_gross=gross, liquidity_net=net, initialized=True
        )

    with pytest.raises(ValueError, match="32-byte"):
        encode_univ4_get_tick_liquidity_calldata("0x1234", -1435)
    with pytest.raises(ValueError, match="64 bytes"):
        decode_univ4_get_tick_liquidity_return(bytes(32))
    with pytest.raises(ValueError, match="nonzero liquidityNet"):
        decode_univ4_get_tick_liquidity_return(_pack_univ4_tick_liquidity_return(0, -1))
    with pytest.raises(ValueError, match="exceeds"):
        decode_univ4_get_tick_liquidity_return(_pack_univ4_tick_liquidity_return(50, 51))
    with pytest.raises(ValueError, match="int128"):
        bad_v4_net = (100).to_bytes(32, "big") + (1 << 200).to_bytes(32, "big")
        decode_univ4_get_tick_liquidity_return(bad_v4_net)


def test_ekubo_slot_computation_tick_info_bit_layout_and_multi_sload() -> None:
    # Exact CoreStorageLayout.poolTicksSlot(poolId, tick) verification including negative wrap.
    mask256 = (1 << 256) - 1
    mod256 = 1 << 256
    for pid, tick in (
        (EKUBO_ETH_RETH_POOL_ID, -154_000),
        (EKUBO_ETH_RETH_POOL_ID, -155_000),
        (EKUBO_ETH_RETH_POOL_ID, -1),
        (EKUBO_ETH_RETH_POOL_ID, 0),
        (EKUBO_ETH_RETH_POOL_ID, 1_000),
        ("0x" + "ff" * 32, 1),
        ("0x" + "00" * 32, INT32_MIN),
        ("0x" + "00" * 32, INT32_MAX),
    ):
        expected = (int(pid, 16) + ((tick & mask256) + EKUBO_TICKS_OFFSET)) % mod256
        assert compute_ekubo_tick_info_slot(pid, tick) == expected

    # Single-slot multi_sload matches single encode_ekubo_sload_calldata bit-for-bit.
    assert encode_ekubo_multi_sload_calldata([EKUBO_ETH_RETH_POOL_ID]) == (
        encode_ekubo_sload_calldata(EKUBO_ETH_RETH_POOL_ID)
    )

    # Multi-slot batching for K = 3 accepts int, bytes, and 0x hex string uniformly.
    slot0 = compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, -154_000)
    slot1 = compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, -155_000)
    slot2 = compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, -156_000)
    calldata = encode_ekubo_multi_sload_calldata(
        [slot0, slot1.to_bytes(32, "big"), f"0x{slot2:064x}"]
    )
    assert len(calldata) == 4 + 32 * 3 == 100
    assert calldata[:4] == EKUBO_SLOAD_SELECTOR
    assert int.from_bytes(calldata[4:36], "big") == slot0
    assert int.from_bytes(calldata[36:68], "big") == slot1
    assert int.from_bytes(calldata[68:100], "big") == slot2

    # CRITICAL tickInfo.sol bit layout:
    #   upper 128 bits [255..128] = unsigned gross liquidity
    #   lower 128 bits [127..0]   = signed int128 liquidityDelta (= Uniswap liquidityNet)
    w_zero = encode_ekubo_tick_info_word(0, 0)
    assert w_zero == bytes(32)
    assert decode_ekubo_tick_info_word(w_zero) == DecodedTickLiquidity(0, 0, False)

    w_pos = encode_ekubo_tick_info_word(3_000_000, 1_250_000)
    assert int.from_bytes(w_pos[:16], "big") == 3_000_000
    assert int.from_bytes(w_pos[16:], "big", signed=True) == 1_250_000
    assert decode_ekubo_tick_info_word(w_pos) == DecodedTickLiquidity(3_000_000, 1_250_000, True)

    w_neg = encode_ekubo_tick_info_word(3_000_000, -1_250_000)
    assert int.from_bytes(w_neg[:16], "big") == 3_000_000
    assert int.from_bytes(w_neg[16:], "big", signed=True) == -1_250_000
    assert decode_ekubo_tick_info_word(w_neg) == DecodedTickLiquidity(3_000_000, -1_250_000, True)

    w_min = encode_ekubo_tick_info_word(UINT128_MAX, INT128_MIN)
    assert decode_ekubo_tick_info_word(w_min) == DecodedTickLiquidity(UINT128_MAX, INT128_MIN, True)

    words = decode_ekubo_multi_sload_return(w_pos + w_neg + w_zero, 3)
    assert words == (w_pos, w_neg, w_zero)

    # Hostile fail-closed checks.
    with pytest.raises(ValueError, match="nonzero liquidity_delta"):
        bad_uninit = (0 << 128 | 1).to_bytes(32, "big")
        decode_ekubo_tick_info_word(bad_uninit)
    with pytest.raises(ValueError, match="exceeds"):
        bad_delta = ((100 << 128) | ((-101) & UINT128_MAX)).to_bytes(32, "big")
        decode_ekubo_tick_info_word(bad_delta)
    with pytest.raises(ValueError, match="32 bytes"):
        decode_ekubo_tick_info_word(bytes(31))
    with pytest.raises(ValueError, match="96 bytes"):
        decode_ekubo_multi_sload_return(bytes(64), 3)
    with pytest.raises(ValueError, match="non-empty"):
        encode_ekubo_multi_sload_calldata([])
    with pytest.raises(TypeError):
        encode_ekubo_multi_sload_calldata([True])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, INT32_MAX + 1)


def test_build_adjacent_tick_probe_plan_layout_bounds_and_validation() -> None:
    plan = build_adjacent_tick_probe_plan(None, steps_per_venue=3)
    assert isinstance(plan, AdjacentTickProbePlan)
    assert plan.execution_eligible is False
    assert plan.release_permitted is False
    assert plan.steps_per_venue == 3
    # 4 venues * 3 subcalls + 1 batched Ekubo multi-sload subcall = 13 subcalls.
    assert len(plan.subcalls) == 13
    assert all(allow_failure is True for _, allow_failure, _ in plan.subcalls)

    by_venue = {spec.venue: spec for spec in plan.venue_specs}
    assert by_venue["univ3_100"].probed_ticks == (1_557, 1_558, 1_559)
    assert by_venue["univ3_100"].subcall_count == 3
    assert by_venue["univ3_500"].probed_ticks == (1_540, 1_550, 1_560)
    assert by_venue["univ3_500"].subcall_count == 3
    assert by_venue["univ4_eth_reth_c1acf514"].probed_ticks == (-1_435, -1_640, -1_845)
    assert by_venue["univ4_eth_reth_c1acf514"].subcall_count == 3
    assert by_venue["univ4_eth_reth_e8cd99d0"].probed_ticks == (-1_530, -1_540, -1_550)
    assert by_venue["univ4_eth_reth_e8cd99d0"].subcall_count == 3
    assert by_venue[EKUBO_ETH_RETH_VENUE].probed_ticks == (-154_000, -155_000, -156_000)
    assert by_venue[EKUBO_ETH_RETH_VENUE].subcall_count == 1
    ekubo_subcall = plan.subcalls[by_venue[EKUBO_ETH_RETH_VENUE].subcall_start]
    assert ekubo_subcall[0] == EKUBO_CORE
    assert len(ekubo_subcall[2]) == 4 + 32 * 3

    # Verify every allowed steps_per_venue in 1..8.
    for k in range(MIN_ADJACENT_TICK_STEPS, MAX_ADJACENT_TICK_STEPS + 1):
        pk = build_adjacent_tick_probe_plan(DEFAULT_INITIAL_ANCHOR_TICKS, steps_per_venue=k)
        assert len(pk.subcalls) == 4 * k + 1

    # Boundary clipping near protocol max/min ticks never emits out-of-range ticks.
    edge_plan = build_adjacent_tick_probe_plan(
        {
            "univ3_100": UNISWAP_MAX_TICK - 1,
            "univ4_eth_reth_e8cd99d0": UNISWAP_MIN_TICK + 1,
            EKUBO_ETH_RETH_VENUE: EKUBO_MIN_TICK + 500,
        },
        steps_per_venue=4,
    )
    edge_by_venue = {spec.venue: spec for spec in edge_plan.venue_specs}
    assert edge_by_venue["univ3_100"].probed_ticks == (UNISWAP_MAX_TICK,)
    assert all(
        UNISWAP_MIN_TICK <= t <= UNISWAP_MAX_TICK
        for t in edge_by_venue["univ4_eth_reth_e8cd99d0"].probed_ticks
    )
    assert all(
        EKUBO_MIN_TICK <= t <= EKUBO_MAX_TICK
        for t in edge_by_venue[EKUBO_ETH_RETH_VENUE].probed_ticks
    )

    with pytest.raises(ValueError):
        build_adjacent_tick_probe_plan(steps_per_venue=0)
    with pytest.raises(ValueError):
        build_adjacent_tick_probe_plan(steps_per_venue=9)
    with pytest.raises(TypeError):
        build_adjacent_tick_probe_plan(steps_per_venue=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_adjacent_tick_probe_plan({"univ3_100": UNISWAP_MAX_TICK + 1})


def _make_subcall_results_for_plan(
    plan: AdjacentTickProbePlan,
    tick_table: dict[str, dict[int, tuple[int, int]]],
    *,
    fail_ticks: dict[str, set[int]] | None = None,
    corrupt_ticks: dict[str, dict[int, bytes]] | None = None,
) -> list[tuple[bool, bytes]]:
    failed = fail_ticks or {}
    corrupt = corrupt_ticks or {}
    results: list[tuple[bool, bytes]] = []
    for spec in plan.venue_specs:
        v_table = tick_table.get(spec.venue, {})
        v_fail = failed.get(spec.venue, set())
        v_corrupt = corrupt.get(spec.venue, {})
        if spec.protocol == "univ3":
            for tick in spec.probed_ticks:
                if tick in v_fail:
                    results.append((False, b""))
                elif tick in v_corrupt:
                    results.append((True, v_corrupt[tick]))
                else:
                    gross, net = v_table.get(tick, (0, 0))
                    results.append((True, _pack_univ3_ticks_return(gross, net)))
        elif spec.protocol == "univ4":
            for tick in spec.probed_ticks:
                if tick in v_fail:
                    results.append((False, b""))
                elif tick in v_corrupt:
                    results.append((True, v_corrupt[tick]))
                else:
                    gross, net = v_table.get(tick, (0, 0))
                    results.append((True, _pack_univ4_tick_liquidity_return(gross, net)))
        else:
            if spec.venue in failed and not v_fail:
                results.append((False, b""))
            else:
                words: list[bytes] = []
                for tick in spec.probed_ticks:
                    if tick in v_corrupt:
                        words.append(v_corrupt[tick])
                    else:
                        gross, net = v_table.get(tick, (0, 0))
                        words.append(encode_ekubo_tick_info_word(gross, net))
                results.append((True, b"".join(words)))
    return results


def test_decode_adjacent_tick_probe_results_live_alignment_drift_and_25_reth_unlock() -> None:
    live_pools = _block_26694373_live_pools()
    anchors = extract_anchor_ticks_from_pools(live_pools)
    assert anchors == dict(DEFAULT_INITIAL_ANCHOR_TICKS)

    plan = build_adjacent_tick_probe_plan(anchors, steps_per_venue=3)
    v3_100_liq = live_pools[0]["liquidity"]
    ekubo_liq = live_pools[4]["liquidity"]

    tick_table: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {
            1_557: (0, 0),
            1_558: (10**20, 5 * 10**19),
            1_559: (v3_100_liq + 5 * 10**19, -(v3_100_liq + 5 * 10**19)),
        },
        "univ3_500": {1_540: (0, 0), 1_550: (0, 0), 1_560: (0, 0)},
        "univ4_eth_reth_c1acf514": {
            -1_435: (live_pools[2]["liquidity"], live_pools[2]["liquidity"]),
            -1_640: (0, 0),
            -1_845: (0, 0),
        },
        "univ4_eth_reth_e8cd99d0": {-1_530: (0, 0), -1_540: (0, 0), -1_550: (0, 0)},
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (0, 0),
            -155_000: (ekubo_liq, -ekubo_liq),  # deeper LP entering downward: L -> 2 * ekubo_liq
            -156_000: (2 * ekubo_liq, 2 * ekubo_liq),  # closes all L below -156_000
        },
    }
    subcall_results = _make_subcall_results_for_plan(plan, tick_table)
    decoded = decode_adjacent_tick_probe_results(plan, subcall_results, live_pools)

    # All 5 venues decoded with strictly ascending ticks!
    assert len(decoded) == 5
    assert decoded["univ3_100"] == (
        TickLiquidityDelta(1_557, 0),
        TickLiquidityDelta(1_558, 5 * 10**19),
        TickLiquidityDelta(1_559, -(v3_100_liq + 5 * 10**19)),
    )
    assert decoded[EKUBO_ETH_RETH_VENUE] == (
        TickLiquidityDelta(-156_000, 2 * ekubo_liq),
        TickLiquidityDelta(-155_000, -ekubo_liq),
        TickLiquidityDelta(-154_000, 0),
    )

    # Feeding decoded live tick deltas straight into split router unlocks 25 rETH!
    plan_no_ticks = optimize_multivenue_split_exact_out(
        live_pools, 25 * 10**18, BLOCK_26694373_EXCHANGE_RATE_WAD, base_fee_wei=100_000_000
    )
    assert plan_no_ticks.feasible is False

    plan_with_ticks = optimize_multivenue_split_exact_out(
        live_pools,
        25 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=100_000_000,
        tick_deltas_by_venue=decoded,
    )
    assert plan_with_ticks.feasible is True
    assert any(leg.ticks_crossed > 0 for leg in plan_with_ticks.legs)
    assert sum(leg.reth_out_wei for leg in plan_with_ticks.legs) == 25 * 10**18

    # 2. Small in-direction drift within probed window trims stale behind-price tick cleanly!
    drifted_pools = [dict(p) for p in live_pools]
    drifted_pools[0]["tick"] = 1_557  # univ3_100 moved up 1 tick -> live_bound = 1558
    drifted_pools[4]["tick"] = -154_200  # ekubo moved down 1 spacing -> live_bound = -155_000
    drifted = decode_adjacent_tick_probe_results(plan, subcall_results, drifted_pools)
    assert [d.tick for d in drifted["univ3_100"]] == [1_558, 1_559]
    assert [d.tick for d in drifted[EKUBO_ETH_RETH_VENUE]] == [-156_000, -155_000]

    # 3. Huge jump outside probed window OR reverse 1-tick drift fails closed for jumped venues
    #    ONLY, leaving healthy venues intact!
    jumped_pools = [dict(p) for p in live_pools]
    jumped_pools[0]["tick"] = 1_555  # reverse drift: live_bound=1556 NOT probed -> fail closed!
    jumped_pools[2]["tick"] = -2_500  # huge downward jump outside [-1845, -1435] -> fail closed!
    jumped_pools[4]["tick"] = -152_500  # upward jump: live_bound=-153_000 NOT probed -> fail closed
    jumped = decode_adjacent_tick_probe_results(plan, subcall_results, jumped_pools)
    assert "univ3_100" not in jumped
    assert "univ4_eth_reth_c1acf514" not in jumped
    assert EKUBO_ETH_RETH_VENUE not in jumped
    assert "univ3_500" in jumped
    assert "univ4_eth_reth_e8cd99d0" in jumped


def test_decode_adjacent_tick_probe_results_partial_failure_and_hostile_liquidity() -> None:
    live_pools = _block_26694373_live_pools()
    plan = build_adjacent_tick_probe_plan(
        extract_anchor_ticks_from_pools(live_pools), steps_per_venue=3
    )
    ekubo_liq = live_pools[4]["liquidity"]

    # Middle tick fails on univ3_100 (1558 fails) -> MUST truncate to [1557] ONLY (never skip 1558).
    # First tick fails on univ3_500 (1540 fails) -> venue omitted completely.
    # Corrupt middle word on Ekubo (-155_000 has gross=0, delta=1) -> truncates to [-154_000] ONLY.
    # Hostile liquidity_net on univ4_e8cd99d0 drives L_next < 0 -> entire venue fails closed!
    e8_liq = live_pools[3]["liquidity"]
    tick_table: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {1_557: (0, 0), 1_558: (0, 0), 1_559: (0, 0)},
        "univ3_500": {1_540: (0, 0), 1_550: (0, 0), 1_560: (0, 0)},
        "univ4_eth_reth_c1acf514": {-1_435: (0, 0), -1_640: (0, 0), -1_845: (0, 0)},
        "univ4_eth_reth_e8cd99d0": {
            -1_530: (e8_liq + 1, e8_liq + 1),  # eth_reth downward: L - (L + 1) = -1 < 0 -> hostile!
        },
        EKUBO_ETH_RETH_VENUE: {-154_000: (ekubo_liq, 0), -156_000: (ekubo_liq, ekubo_liq)},
    }
    results = _make_subcall_results_for_plan(
        plan,
        tick_table,
        fail_ticks={"univ3_100": {1_558}, "univ3_500": {1_540}},
        corrupt_ticks={
            EKUBO_ETH_RETH_VENUE: {-155_000: (1).to_bytes(32, "big")},
        },
    )
    decoded = decode_adjacent_tick_probe_results(plan, results, live_pools)
    assert decoded["univ3_100"] == (TickLiquidityDelta(1_557, 0),)
    assert "univ3_500" not in decoded
    assert "univ4_eth_reth_e8cd99d0" not in decoded
    assert decoded[EKUBO_ETH_RETH_VENUE] == (TickLiquidityDelta(-154_000, 0),)
    assert len(decoded["univ4_eth_reth_c1acf514"]) == 3

    # Wrong subcall result count raises ValueError fail-closed.
    with pytest.raises(ValueError, match="subcall_results length"):
        decode_adjacent_tick_probe_results(plan, results[:-1], live_pools)
