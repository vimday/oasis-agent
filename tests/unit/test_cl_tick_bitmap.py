"""Exhaustive tests for exact Uniswap v3/v4 tickBitmap initialized-tick discovery + live probe."""

import itertools
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, WETH
from oasis_agent.fastpath.cl_depth_quote import UNISWAP_MAX_TICK, UNISWAP_MIN_TICK
from oasis_agent.fastpath.cl_multitick_router import (
    TickLiquidityDelta,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    BITMAP_VENUES,
    MAX_WORDS_PER_VENUE,
    UNIV3_TICK_BITMAP_SELECTOR,
    UNIV4_GET_TICK_BITMAP_SELECTOR,
    ExactTickLiquidityPlan,
    TickBitmapPlan,
    build_bitmap_word_plan,
    build_exact_tick_liquidity_plan,
    compute_tick_word_and_bit,
    decode_exact_tick_liquidity_plan,
    decode_exact_tick_liquidity_with_profiles,
    decode_tick_bitmap_word,
    encode_univ3_tick_bitmap_call,
    encode_univ4_get_tick_bitmap_call,
    extract_initialized_ticks_from_bitmaps,
    extract_tick_bitmap_discovery,
    tick_deltas_to_json,
    tick_from_word_and_bit,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV3_100_ADDRESS,
    UNIV3_500_ADDRESS,
    UNIV3_TICKS_SELECTOR,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_GET_TICK_LIQUIDITY_SELECTOR,
    UNIV4_STATE_VIEW,
    compute_ekubo_tick_info_slot,
    encode_ekubo_tick_info_word,
    encode_univ3_ticks_calldata,
    encode_univ4_get_tick_liquidity_calldata,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    encode_ekubo_pool_state_word,
)
from scripts import probe_reth_cl_tick_bitmaps as probe
from scripts.run_reth_burn_live_shadow import (
    MULTICALL3,
    SEL_AGGREGATE3,
    SEL_FEE,
    SEL_GET_BLOCK_NUMBER,
    SEL_GET_EXCHANGE_RATE,
    SEL_GET_TOTAL_COLLATERAL,
    SEL_LIQUIDITY,
    SEL_SLOT0,
    SEL_TOKEN0,
    SEL_TOKEN1,
    SEL_V4_GET_LIQUIDITY,
    SEL_V4_GET_SLOT0,
)

C1 = "univ4_eth_reth_c1acf514"
E8 = "univ4_eth_reth_e8cd99d0"

# Real Ethereum Mainnet block 26,694,373 5-venue snapshot (Wave 12/13 calibration anchor).
RATE_WAD = 1_178_355_175_113_986_108
BASE_FEE_WEI = 77_582_936
BLOCK_NUMBER = 26_694_373
BLOCK_HASH = "0x" + "11" * 32
PARENT_HASH = "0x" + "22" * 32
V3_100 = (1_556, 85_637_899_232_427_994_812_340_728_318, 32_424_063_113_306_559_001_106)
V3_500 = (1_530, 85_529_003_553_096_462_658_773_784_012, 37_547_080_933_288_728_225)
V4_C1 = (-1_321, 74_167_827_843_546_299_488_755_410_891, 3_644_117_579_514_972_831_030)
V4_E8 = (-1_521, 73_426_683_810_339_818_845_197_973_707, 31_192_864_407_995_508_831)
EKUBO = (-153_471, 38_151_038_918_317_983_575_705_441_693, 3_366_815_367_523_331_029_232)
EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056


def _w(value: int, *, signed: bool = False) -> bytes:
    return value.to_bytes(32, "big", signed=signed)


def _bits(*positions: int) -> int:
    word = 0
    for pos in positions:
        word |= 1 << pos
    return word


def _live_pools() -> dict[str, dict[str, Any]]:
    return {
        "univ3_100": {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": V3_100[0],
            "sqrt_price_x96": V3_100[1],
            "liquidity": V3_100[2],
            "usable": True,
        },
        "univ3_500": {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": V3_500[0],
            "sqrt_price_x96": V3_500[1],
            "liquidity": V3_500[2],
            "usable": True,
        },
        C1: {
            "venue": C1,
            "orientation": "eth_reth",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "tick": V4_C1[0],
            "sqrt_price_x96": V4_C1[1],
            "liquidity": V4_C1[2],
            "usable": True,
        },
        E8: {
            "venue": E8,
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": V4_E8[0],
            "sqrt_price_x96": V4_E8[1],
            "liquidity": V4_E8[2],
            "usable": True,
        },
        EKUBO_ETH_RETH_VENUE: {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": EKUBO[0],
            "sqrt_ratio_raw": EKUBO[1],
            "fixed_sqrt_ratio_x128": EKUBO_FIXED_X128,
            "liquidity": EKUBO[2],
            "usable": True,
        },
    }


class FakeChain:
    """Synthetic Ethereum Mainnet state answering every probe subcall by exact calldata."""

    def __init__(self) -> None:
        l100, l500, lc1, le8, lek = V3_100[2], V3_500[2], V4_C1[2], V4_E8[2], EKUBO[2]
        q = l100 // 4
        # univ3_100 (ts=1, up): ticks 1560, 1600 (word 6) and 1800 (word 7); 1550 is behind.
        # univ3_500 (ts=10, up): 1540, 2550 (word 0) and 2560 (word 1, bit 0).
        # c1acf514 (ts=205, down): Wave 13 exact cliff at -1435, liquidity resumes at -4100.
        # e8cd99d0 (ts=10, down): -1530, -2060 (word -1) and -2570 (word -2, bit 255).
        self.bitmaps: dict[tuple[str, int], int] = {
            ("univ3_100", 6): _bits(14, 24, 64),
            ("univ3_100", 7): _bits(8),
            ("univ3_500", 0): _bits(154, 255),
            ("univ3_500", 1): _bits(0),
            (C1, -1): _bits(236, 249, 250),
            (E8, -1): _bits(50, 103),
            (E8, -2): _bits(255),
        }
        self.ticks: dict[tuple[str, int], tuple[int, int]] = {
            ("univ3_100", 1550): (5, 5),
            ("univ3_100", 1560): (q, -q),
            ("univ3_100", 1600): (q, -q),
            ("univ3_100", 1800): (l100 - 2 * q, -(l100 - 2 * q)),
            ("univ3_500", 1540): (l500 // 2, l500 // 2),
            ("univ3_500", 2550): (l500 // 2, -(l500 // 2)),
            ("univ3_500", 2560): (l500, -l500),
            (C1, -1230): (7, 7),
            (C1, -1435): (lc1, lc1),
            (C1, -4100): (lc1 // 3, -(lc1 // 3)),
            (E8, -1530): (le8 // 3, le8 // 3),
            (E8, -2060): (le8 // 3, -(le8 // 3)),
            (E8, -2570): (le8, le8),
        }
        self.ekubo_ticks: dict[int, tuple[int, int]] = {
            -154_000: (lek // 2, lek // 2),
            -156_000: (lek - lek // 2, lek - lek // 2),
        }
        self.slot_to_tick = {
            compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, -154_000 - 1_000 * k): (
                -154_000 - 1_000 * k
            )
            for k in range(32)
        }
        self.last_block_hash = PARENT_HASH
        self.fail: set[tuple[str, int]] = set()

    def _v3_venue(self, target: str) -> tuple[str, int, tuple[int, int, int]]:
        if target == UNIV3_100_ADDRESS:
            return "univ3_100", 100, V3_100
        return "univ3_500", 500, V3_500

    def respond(self, target: str, calldata: bytes) -> tuple[bool, bytes]:
        target = target.lower()
        sel, args = calldata[:4], calldata[4:]
        if target == MULTICALL3:
            if sel == SEL_GET_BLOCK_NUMBER:
                return True, _w(BLOCK_NUMBER)
            if sel == probe.SEL_GET_LAST_BLOCK_HASH:
                return True, bytes.fromhex(self.last_block_hash[2:])
            if sel == probe.SEL_GET_CHAIN_ID:
                return True, _w(1)
        if target == RETH_TOKEN:
            if sel == SEL_GET_EXCHANGE_RATE:
                return True, _w(RATE_WAD)
            if sel == SEL_GET_TOTAL_COLLATERAL:
                return True, _w(10**21)
        if target in (UNIV3_100_ADDRESS, UNIV3_500_ADDRESS):
            venue, fee, (tick, sqrt_p, liq) = self._v3_venue(target)
            if sel == SEL_TOKEN0:
                return True, _w(int(RETH_TOKEN, 16))
            if sel == SEL_TOKEN1:
                return True, _w(int(WETH, 16))
            if sel == SEL_FEE:
                return True, _w(fee)
            if sel == SEL_SLOT0:
                return True, b"".join(
                    (_w(sqrt_p), _w(tick, signed=True), _w(0), _w(1), _w(1), _w(0), _w(1))
                )
            if sel == SEL_LIQUIDITY:
                return True, _w(liq)
            if sel == UNIV3_TICK_BITMAP_SELECTOR:
                word = int.from_bytes(args, "big", signed=True)
                if (venue, word) in self.fail:
                    return False, b""
                return True, _w(self.bitmaps.get((venue, word), 0))
            if sel == UNIV3_TICKS_SELECTOR:
                t = int.from_bytes(args, "big", signed=True)
                gross, net = self.ticks.get((venue, t), (0, 0))
                return True, b"".join(
                    (
                        _w(gross),
                        _w(net, signed=True),
                        _w(0),
                        _w(0),
                        _w(0),
                        _w(0),
                        _w(0),
                        _w(1 if gross else 0),
                    )
                )
        if target == UNIV4_STATE_VIEW:
            pool_id = "0x" + args[:32].hex()
            venue = C1 if pool_id == UNIV4_C1ACF514_POOL_ID else E8
            tick, sqrt_p, liq = V4_C1 if venue == C1 else V4_E8
            if sel == SEL_V4_GET_SLOT0:
                fee = 20_500 if venue == C1 else 500
                return True, b"".join((_w(sqrt_p), _w(tick, signed=True), _w(0), _w(fee)))
            if sel == SEL_V4_GET_LIQUIDITY:
                return True, _w(liq)
            if sel == UNIV4_GET_TICK_BITMAP_SELECTOR:
                word = int.from_bytes(args[32:], "big", signed=True)
                if (venue, word) in self.fail:
                    return False, b""
                return True, _w(self.bitmaps.get((venue, word), 0))
            if sel == UNIV4_GET_TICK_LIQUIDITY_SELECTOR:
                t = int.from_bytes(args[32:], "big", signed=True)
                gross, net = self.ticks.get((venue, t), (0, 0))
                return True, _w(gross) + _w(net, signed=True)
        if target == EKUBO_CORE and sel == EKUBO_SLOAD_SELECTOR:
            slots = [int.from_bytes(args[i : i + 32], "big") for i in range(0, len(args), 32)]
            if len(slots) == 1 and slots[0] == int(EKUBO_ETH_RETH_POOL_ID, 16):
                return True, encode_ekubo_pool_state_word(EKUBO[1], EKUBO[0], EKUBO[2])
            words = []
            for slot in slots:
                gross, net = self.ekubo_ticks.get(self.slot_to_tick[slot], (0, 0))
                words.append(encode_ekubo_tick_info_word(gross, net))
            return True, b"".join(words)
        return False, b""

    def results(self, subcalls: Sequence[tuple[str, bool, bytes]]) -> list[tuple[bool, bytes]]:
        return [self.respond(target, data) for target, _, data in subcalls]


def _rpc_transport(
    chain: FakeChain,
    *,
    status_for_call: Mapping[int, int] | None = None,
) -> tuple[Callable[[str, bytes], tuple[int, bytes]], list[str]]:
    methods: list[str] = []

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        request = json.loads(body)
        methods.append(request["method"])
        if status_for_call and len(methods) in status_for_call:
            return status_for_call[len(methods)], b""
        if request["method"] == "eth_getBlockByNumber":
            result: object = {
                "number": hex(BLOCK_NUMBER),
                "hash": BLOCK_HASH,
                "parentHash": PARENT_HASH,
                "timestamp": hex(1_766_000_000),
                "baseFeePerGas": hex(BASE_FEE_WEI),
            }
        else:
            assert request["method"] == "eth_call"
            assert request["params"][1] == hex(BLOCK_NUMBER)
            data = bytes.fromhex(request["params"][0]["data"][2:])
            assert data[:4] == SEL_AGGREGATE3
            (calls,) = abi_decode(["(address,bool,bytes)[]"], data[4:])
            items = [chain.respond(target, bytes(cd)) for target, _, cd in calls]
            result = "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()
        reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        return 200, json.dumps(reply).encode()

    return http_post, methods


def _assert_no_floats(obj: object) -> None:
    assert not isinstance(obj, float), f"float leaked: {obj!r}"
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_floats(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_floats(item)


def _discover(
    chain: FakeChain,
    pools: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    words: int = 2,
    max_ticks: int = 8,
) -> tuple[TickBitmapPlan, dict[str, Any]]:
    plan = build_bitmap_word_plan(_live_pools() if pools is None else pools, words_per_venue=words)
    return plan, extract_tick_bitmap_discovery(
        plan, chain.results(plan.subcalls), max_ticks_per_venue=max_ticks
    )


def _exact(
    chain: FakeChain, ticks: Mapping[str, Sequence[int]], **kwargs: Any
) -> tuple[ExactTickLiquidityPlan, list[tuple[bool, bytes]]]:
    plan = build_exact_tick_liquidity_plan(ticks, **kwargs)
    return plan, chain.results(plan.subcalls)


# --------------------------------------------------------------------------- selectors & codecs


def test_selectors_match_keccak_of_canonical_signatures() -> None:
    assert keccak(b"tickBitmap(int16)")[:4] == UNIV3_TICK_BITMAP_SELECTOR
    assert UNIV3_TICK_BITMAP_SELECTOR.hex() == "5339c296"
    assert keccak(b"getTickBitmap(bytes32,int16)")[:4] == UNIV4_GET_TICK_BITMAP_SELECTOR
    assert UNIV4_GET_TICK_BITMAP_SELECTOR.hex() == "1c7ccb4c"
    assert keccak(b"ticks(int24)")[:4] == UNIV3_TICKS_SELECTOR
    assert keccak(b"getTickLiquidity(bytes32,int24)")[:4] == UNIV4_GET_TICK_LIQUIDITY_SELECTOR
    assert keccak(b"getChainId()")[:4] == probe.SEL_GET_CHAIN_ID
    assert keccak(b"getLastBlockHash()")[:4] == probe.SEL_GET_LAST_BLOCK_HASH


def test_encode_bitmap_calls_sign_extend_int16_word() -> None:
    v3 = encode_univ3_tick_bitmap_call(-1)
    assert len(v3) == 36
    assert v3 == UNIV3_TICK_BITMAP_SELECTOR + b"\xff" * 32
    assert encode_univ3_tick_bitmap_call(6)[4:] == _w(6)
    v4 = encode_univ4_get_tick_bitmap_call(UNIV4_C1ACF514_POOL_ID, -2)
    assert len(v4) == 68
    assert v4[:4] == UNIV4_GET_TICK_BITMAP_SELECTOR
    assert v4[4:36] == bytes.fromhex(UNIV4_C1ACF514_POOL_ID[2:])
    assert int.from_bytes(v4[36:], "big", signed=True) == -2
    assert encode_univ3_tick_bitmap_call(32_767)[4:] == _w(32_767)
    assert encode_univ3_tick_bitmap_call(-32_768)[4:] == _w(-32_768, signed=True)


@pytest.mark.parametrize("bad", [32_768, -32_769, 1 << 40])
def test_encode_bitmap_call_rejects_int16_overflow(bad: int) -> None:
    with pytest.raises(ValueError, match="word_pos"):
        encode_univ3_tick_bitmap_call(bad)
    with pytest.raises(ValueError, match="word_pos"):
        encode_univ4_get_tick_bitmap_call(UNIV4_E8CD99D0_POOL_ID, bad)


@pytest.mark.parametrize("bad", [True, 1.0, "1", None])
def test_encode_bitmap_call_rejects_non_int(bad: object) -> None:
    with pytest.raises(TypeError):
        encode_univ3_tick_bitmap_call(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_id", ["0x1234", "0x" + "zz" * 32, b"\x00" * 32, None])
def test_encode_v4_bitmap_call_rejects_bad_pool_id(bad_id: object) -> None:
    with pytest.raises(ValueError, match="pool_id"):
        encode_univ4_get_tick_bitmap_call(bad_id, 0)  # type: ignore[arg-type]


def test_decode_tick_bitmap_word_exact_32_bytes() -> None:
    assert decode_tick_bitmap_word(_w(0)) == 0
    assert decode_tick_bitmap_word(b"\xff" * 32) == (1 << 256) - 1
    assert decode_tick_bitmap_word(bytearray(_w(_bits(3, 255)))) == _bits(3, 255)
    for bad_len in (0, 31, 33, 64):
        with pytest.raises(ValueError, match="exactly 32 bytes"):
            decode_tick_bitmap_word(b"\x00" * bad_len)
    with pytest.raises(TypeError):
        decode_tick_bitmap_word("0x00")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- signed arithmetic


def _solidity_compress(tick: int, spacing: int) -> int:
    """Reference: Solidity truncating division plus the TickBitmap negative-tick decrement."""
    magnitude = abs(tick) // spacing
    compressed = -magnitude if tick < 0 else magnitude
    if tick < 0 and abs(tick) % spacing != 0:
        compressed -= 1
    return compressed


@pytest.mark.parametrize(
    ("tick", "spacing", "expected"),
    [
        (-1, 1, (-1, 255)),
        (-1, 10, (-1, 255)),
        (-205, 205, (-1, 255)),
        (-206, 205, (-1, 254)),
        (-1354, 205, (-1, 249)),
        (-1321, 205, (-1, 249)),
        (-1435, 205, (-1, 249)),
        (-1543, 10, (-1, 101)),
        (-1521, 10, (-1, 103)),
        (0, 1, (0, 0)),
        (0, 205, (0, 0)),
        (1566, 1, (6, 30)),
        (1566, 10, (0, 156)),
        (1556, 1, (6, 20)),
        (2559, 10, (0, 255)),
        (2560, 10, (1, 0)),
        (-2560, 10, (-1, 0)),
        (-2561, 10, (-2, 255)),
        (UNISWAP_MAX_TICK, 1, (3465, 232)),
        (UNISWAP_MIN_TICK, 1, (-3466, 24)),
    ],
)
def test_compute_tick_word_and_bit_signed_edges(
    tick: int, spacing: int, expected: tuple[int, int]
) -> None:
    assert compute_tick_word_and_bit(tick, spacing) == expected
    compressed = _solidity_compress(tick, spacing)
    assert expected == (compressed >> 8, compressed & 0xFF)


def test_compute_tick_word_and_bit_matches_solidity_reference_exhaustively() -> None:
    for spacing in (1, 10, 60, 205, 1000):
        for tick in range(-6_000, 6_001, 7):
            word, bit = compute_tick_word_and_bit(tick, spacing)
            compressed = _solidity_compress(tick, spacing)
            assert (word, bit) == (compressed >> 8, compressed & 0xFF)
            assert (word << 8) | bit == compressed
            aligned = compressed * spacing
            if aligned >= UNISWAP_MIN_TICK:
                assert tick_from_word_and_bit(word, bit, spacing) == aligned


@pytest.mark.parametrize(
    ("tick", "spacing", "exc"),
    [
        (True, 1, TypeError),
        (1.0, 1, TypeError),
        (0, 0, ValueError),
        (0, -10, ValueError),
        (0, 32_768, ValueError),
        (UNISWAP_MAX_TICK + 1, 1, ValueError),
        (UNISWAP_MIN_TICK - 1, 1, ValueError),
        (0, False, TypeError),
    ],
)
def test_compute_tick_word_and_bit_fails_closed(tick: object, spacing: object, exc: type) -> None:
    with pytest.raises(exc):
        compute_tick_word_and_bit(tick, spacing)  # type: ignore[arg-type]


def test_tick_from_word_and_bit_rejects_out_of_range() -> None:
    assert tick_from_word_and_bit(-1, 249, 205) == -1435
    assert tick_from_word_and_bit(7, 8, 1) == 1800
    with pytest.raises(ValueError, match="out-of-range"):
        tick_from_word_and_bit(3465, 255, 1)
    with pytest.raises(ValueError):
        tick_from_word_and_bit(0, 256, 1)
    with pytest.raises(TypeError):
        tick_from_word_and_bit(0, True, 1)


# --------------------------------------------------------------------------- bitmap plan & scan


def test_build_bitmap_word_plan_directional_words() -> None:
    plan = build_bitmap_word_plan(_live_pools())
    assert plan.execution_eligible is False and plan.release_permitted is False
    specs = {spec.venue: spec for spec in plan.venue_specs}
    assert [spec.venue for spec in plan.venue_specs] == [v[0] for v in BITMAP_VENUES]
    assert EKUBO_ETH_RETH_VENUE not in specs
    assert specs["univ3_100"].word_positions == (6, 7)
    assert specs["univ3_100"].start_compressed == 1_557
    assert specs["univ3_500"].word_positions == (0, 1)
    assert specs[C1].word_positions == (-1, -2)
    assert specs[C1].start_compressed == -7
    assert specs[E8].word_positions == (-1, -2)
    assert len(plan.subcalls) == 8
    assert all(allow is True for _, allow, _ in plan.subcalls)
    assert plan.subcalls[0] == (UNIV3_100_ADDRESS, True, encode_univ3_tick_bitmap_call(6))
    assert plan.subcalls[4] == (
        UNIV4_STATE_VIEW,
        True,
        encode_univ4_get_tick_bitmap_call(UNIV4_C1ACF514_POOL_ID, -1),
    )
    wide = build_bitmap_word_plan(_live_pools(), words_per_venue=MAX_WORDS_PER_VENUE)
    assert len(wide.subcalls) == 4 * MAX_WORDS_PER_VENUE


def test_build_bitmap_word_plan_skips_unusable_and_fails_closed() -> None:
    pools = _live_pools()
    pools[E8] = {**pools[E8], "usable": False}
    del pools["univ3_500"]
    plan = build_bitmap_word_plan(pools, words_per_venue=1)
    assert [spec.venue for spec in plan.venue_specs] == ["univ3_100", C1]
    with pytest.raises(ValueError, match="tick_spacing"):
        build_bitmap_word_plan({C1: {**_live_pools()[C1], "tick_spacing": 10}})
    with pytest.raises(ValueError, match="orientation"):
        build_bitmap_word_plan({C1: {**_live_pools()[C1], "orientation": "reth_weth"}})
    with pytest.raises(TypeError):
        build_bitmap_word_plan({C1: {**_live_pools()[C1], "tick": 1.5}})
    with pytest.raises(ValueError):
        build_bitmap_word_plan({C1: {**_live_pools()[C1], "tick": UNISWAP_MAX_TICK + 1}})
    with pytest.raises(ValueError, match="words_per_venue"):
        build_bitmap_word_plan(_live_pools(), words_per_venue=0)
    with pytest.raises(TypeError):
        build_bitmap_word_plan([])  # type: ignore[arg-type]


def test_extract_multiword_scan_both_directions() -> None:
    chain = FakeChain()
    _, discovery = _discover(chain)
    # Up (reth_weth): bit 14 (tick 1550) is behind the active tick and must be masked out.
    assert discovery["univ3_100"].initialized_ticks == (1560, 1600, 1800)
    assert discovery["univ3_100"].total_initialized_ticks_in_window == 3
    assert discovery["univ3_100"].window_start_tick == 1_557
    assert discovery["univ3_500"].initialized_ticks == (1540, 2550, 2560)
    # Down (eth_reth): bit 250 (tick -1230) lies above compressed -7 and must be masked out.
    assert discovery[C1].initialized_ticks == (-1435, -4100)
    assert discovery[E8].initialized_ticks == (-1530, -2060, -2570)
    for item in discovery.values():
        assert item.complete is True and item.status == "ok"
        assert item.words_decoded == 2
    d100 = discovery["univ3_100"].to_dict()
    assert d100["window_tick_spacings_scanned"] == 2 * 256 - 21
    assert d100["window_end_tick"] == 7 * 256 + 255
    assert discovery[C1].to_dict()["window_end_tick"] == (-2 << 8) * 205
    _assert_no_floats(d100)


def test_extract_word_boundary_start_bits() -> None:
    chain = FakeChain()
    pools = _live_pools()
    pools["univ3_500"] = {**pools["univ3_500"], "tick": 2_559}  # compressed 255 -> start 256
    pools[E8] = {**pools[E8], "tick": -2_560}  # compressed -256 -> word -1 bit 0
    _, discovery = _discover(chain, pools)
    assert discovery["univ3_500"].word_positions == (1, 2)
    assert discovery["univ3_500"].initialized_ticks == (2560,)
    assert discovery[E8].word_positions == (-1, -2)
    assert discovery[E8].initialized_ticks == (-2570,)
    pools[C1] = {**pools[C1], "tick": -1}  # compressed -1 -> word -1, bit 255 included
    chain.bitmaps[(C1, -1)] = _bits(255)
    _, discovery = _discover(chain, pools)
    assert discovery[C1].initialized_ticks == (-205,)


def test_extract_respects_max_ticks_and_counts_window() -> None:
    chain = FakeChain()
    plan, discovery = _discover(chain, max_ticks=2)
    assert discovery["univ3_100"].initialized_ticks == (1560, 1600)
    assert discovery["univ3_100"].total_initialized_ticks_in_window == 3
    ticks = extract_initialized_ticks_from_bitmaps(
        plan, chain.results(plan.subcalls), max_ticks_per_venue=1
    )
    assert ticks == {"univ3_100": (1560,), "univ3_500": (1540,), C1: (-1435,), E8: (-1530,)}


def test_extract_truncates_at_failed_or_malformed_word() -> None:
    chain = FakeChain()
    chain.fail.add(("univ3_100", 7))
    chain.fail.add((C1, -1))
    plan, discovery = _discover(chain)
    assert discovery["univ3_100"].initialized_ticks == (1560, 1600)
    assert discovery["univ3_100"].complete is False
    assert discovery["univ3_100"].status == "bitmap_subcall_failed"
    assert discovery[C1].initialized_ticks == ()
    assert discovery[C1].window_end_tick is None
    results = chain.results(plan.subcalls)
    results[2] = (True, b"\x00" * 31)
    malformed = extract_tick_bitmap_discovery(plan, results)
    assert malformed["univ3_500"].status == "malformed_bitmap_word"
    assert malformed["univ3_500"].initialized_ticks == ()


def test_extract_drops_out_of_range_bit_and_rejects_bad_results() -> None:
    chain = FakeChain()
    pools = {"univ3_100": {**_live_pools()["univ3_100"], "tick": 887_270}}
    chain.bitmaps[("univ3_100", 3465)] = _bits(240, 255)
    plan, discovery = _discover(chain, pools)
    assert plan.venue_specs[0].word_positions == (3465,)
    assert discovery["univ3_100"].status == "invalid_bitmap_tick"
    assert discovery["univ3_100"].initialized_ticks == ()
    assert extract_initialized_ticks_from_bitmaps(plan, chain.results(plan.subcalls)) == {}
    full_plan = build_bitmap_word_plan(_live_pools())
    good = chain.results(full_plan.subcalls)
    with pytest.raises(ValueError, match="length"):
        extract_tick_bitmap_discovery(full_plan, good[:-1])
    with pytest.raises(TypeError):
        extract_tick_bitmap_discovery(full_plan, [(1, b"")] * len(good))  # type: ignore[list-item]
    with pytest.raises(TypeError):
        extract_tick_bitmap_discovery(full_plan, [(True, "0x")] * len(good))  # type: ignore[list-item]
    with pytest.raises(ValueError, match="max_ticks_per_venue"):
        extract_tick_bitmap_discovery(full_plan, good, max_ticks_per_venue=0)


# --------------------------------------------------------------------------- exact tick pass


def test_build_exact_plan_fetches_only_discovered_ticks() -> None:
    plan = build_exact_tick_liquidity_plan(
        {"univ3_100": (1560, 1600), C1: (-1435, -4100)},
        ekubo_tick=EKUBO[0],
        anchor_ticks_by_venue={"univ3_100": V3_100[0], C1: V4_C1[0]},
    )
    assert plan.execution_eligible is False and plan.release_permitted is False
    assert [s.venue for s in plan.venue_specs] == ["univ3_100", C1, EKUBO_ETH_RETH_VENUE]
    assert len(plan.subcalls) == 5
    assert plan.subcalls[0] == (UNIV3_100_ADDRESS, True, encode_univ3_ticks_calldata(1560))
    assert plan.subcalls[3] == (
        UNIV4_STATE_VIEW,
        True,
        encode_univ4_get_tick_liquidity_calldata(UNIV4_C1ACF514_POOL_ID, -4100),
    )
    ekubo_target, _, ekubo_data = plan.subcalls[4]
    assert ekubo_target == EKUBO_CORE
    assert len(ekubo_data) == 4 + 32 * 8
    assert plan.venue_specs[2].ticks == tuple(-154_000 - 1_000 * k for k in range(8))


@pytest.mark.parametrize(
    ("ticks", "kwargs", "exc"),
    [
        ({"univ3_100": (1600, 1560)}, {}, ValueError),  # not upward monotone
        ({C1: (-4100, -1435)}, {}, ValueError),  # not downward monotone
        ({"univ3_500": (1545,)}, {}, ValueError),  # misaligned to spacing 10
        ({"univ3_500": (1540, 1540)}, {}, ValueError),  # duplicate
        ({"bogus": (1,)}, {}, ValueError),
        ({EKUBO_ETH_RETH_VENUE: (-154_000,)}, {}, ValueError),
        ({"univ3_100": "1560"}, {}, TypeError),
        ({"univ3_100": (1560.0,)}, {}, TypeError),
        ({"univ3_100": (1500,)}, {"anchor_ticks_by_venue": {"univ3_100": 1556}}, ValueError),
        ({}, {"ekubo_steps": 0}, ValueError),
        ({}, {"ekubo_steps": 33}, ValueError),
        ({}, {"ekubo_tick": True}, TypeError),
    ],
)
def test_build_exact_plan_fails_closed(
    ticks: Mapping[str, Any], kwargs: dict[str, Any], exc: type
) -> None:
    with pytest.raises(exc):
        build_exact_tick_liquidity_plan(ticks, **kwargs)


def _full_exact(chain: FakeChain) -> tuple[ExactTickLiquidityPlan, list[tuple[bool, bytes]]]:
    _, discovery = _discover(chain)
    return _exact(
        chain,
        {v: d.initialized_ticks for v, d in discovery.items()},
        ekubo_tick=EKUBO[0],
        anchor_ticks_by_venue={v: d.active_tick for v, d in discovery.items()},
    )


def test_decode_exact_detects_wave13_c1acf514_cliff_and_orders_deltas() -> None:
    chain = FakeChain()
    plan, results = _full_exact(chain)
    decoded = decode_exact_tick_liquidity_with_profiles(plan, results, live_pools=_live_pools())
    assert decoded.execution_eligible is False and decoded.release_permitted is False
    deltas = decoded.tick_deltas_by_venue
    profiles = decoded.depth_profiles
    lc1 = V4_C1[2]
    c1 = profiles[C1]
    assert c1.liquidity_cliff_tick == -1435
    assert c1.liquidity_path == (0, lc1 // 3)
    assert deltas[C1] == (
        TickLiquidityDelta(-4100, -(lc1 // 3)),
        TickLiquidityDelta(-1435, lc1),
    )
    assert profiles["univ3_100"].liquidity_cliff_tick == 1800
    assert [d.tick for d in deltas["univ3_100"]] == [1560, 1600, 1800]
    assert profiles["univ3_500"].liquidity_cliff_tick == 2560
    assert profiles[E8].liquidity_cliff_tick == -2570
    assert [d.tick for d in deltas[E8]] == [-2570, -2060, -1530]
    ek = profiles[EKUBO_ETH_RETH_VENUE]
    assert ek.discovery == "adjacent_sload"
    assert ek.initialized_ticks == (-154_000, -156_000)
    assert ek.liquidity_cliff_tick == -156_000
    assert len(deltas[EKUBO_ETH_RETH_VENUE]) == 8
    for venue, entries in deltas.items():
        ticks = [d.tick for d in entries]
        assert ticks == sorted(ticks) and len(set(ticks)) == len(ticks), venue
        prof = profiles[venue]
        assert prof.status == "ok"
        assert prof.capacity_reth_wei is not None
        assert prof.single_tick_capacity_reth_wei is not None
        assert prof.capacity_reth_wei >= prof.single_tick_capacity_reth_wei
        _assert_no_floats(prof.to_dict())
    cap100 = profiles["univ3_100"].capacity_reth_wei
    single100 = profiles["univ3_100"].single_tick_capacity_reth_wei
    assert cap100 is not None and single100 is not None
    assert cap100 > 100 * single100
    assert decode_exact_tick_liquidity_plan(plan, results, live_pools=_live_pools()) == deltas
    # Router-ready: the split ladder consumes the deltas without raising.
    ladder = build_multivenue_split_ladder(
        list(_live_pools().values()),
        RATE_WAD,
        BASE_FEE_WEI,
        probe_sizes_reth_wei=(10**17, 5 * 10**18, 50 * 10**18),
        tick_deltas_by_venue=deltas,
    )
    assert len(ladder) == 3
    assert tick_deltas_to_json(deltas)[C1] == [
        {"tick": -4100, "liquidity_net": str(-(lc1 // 3))},
        {"tick": -1435, "liquidity_net": str(lc1)},
    ]


def test_decode_exact_drops_inconsistent_liquidity_and_uninitialized_ticks() -> None:
    chain = FakeChain()
    l100 = V3_100[2]
    chain.ticks[("univ3_100", 1600)] = (l100, -l100)  # cumulative L goes negative upward
    chain.ticks[(E8, -2060)] = (0, 0)  # bitmap bit set but pool says uninitialized
    lc1 = V4_C1[2]
    big = (1 << 127) - 1  # int128 max: two downward crossings push L past UINT128_MAX
    chain.ticks[(C1, -1435)] = (big, -big)
    chain.ticks[(C1, -4100)] = (big, -big)
    plan, results = _full_exact(chain)
    decoded = decode_exact_tick_liquidity_with_profiles(plan, results, live_pools=_live_pools())
    assert decoded.depth_profiles["univ3_100"].status == "inconsistent_liquidity"
    assert decoded.depth_profiles[E8].status == "bitmap_tick_not_initialized"
    assert decoded.depth_profiles[C1].status == "inconsistent_liquidity"
    assert lc1 > 0
    for venue in ("univ3_100", E8, C1):
        assert venue not in decoded.tick_deltas_by_venue
        assert decoded.depth_profiles[venue].tick_deltas == ()
    assert "univ3_500" in decoded.tick_deltas_by_venue


def test_decode_exact_truncates_failed_and_malformed_tick_prefix() -> None:
    chain = FakeChain()
    plan, results = _full_exact(chain)
    spec = {s.venue: s for s in plan.venue_specs}
    results[spec["univ3_100"].subcall_start + 1] = (False, b"")
    results[spec[E8].subcall_start + 2] = (True, b"\x00" * 63)
    decoded = decode_exact_tick_liquidity_with_profiles(plan, results, live_pools=_live_pools())
    p100 = decoded.depth_profiles["univ3_100"]
    assert p100.status == "tick_subcall_failed"
    assert [d.tick for d in p100.tick_deltas] == [1560]
    pe8 = decoded.depth_profiles[E8]
    assert pe8.status == "malformed_tick_return"
    assert [d.tick for d in pe8.tick_deltas] == [-2060, -1530]
    ek = spec[EKUBO_ETH_RETH_VENUE].subcall_start
    results[ek] = (True, results[ek][1][:-1])
    decoded = decode_exact_tick_liquidity_with_profiles(plan, results, live_pools=_live_pools())
    assert decoded.depth_profiles[EKUBO_ETH_RETH_VENUE].status == "malformed_tick_return"
    assert EKUBO_ETH_RETH_VENUE not in decoded.tick_deltas_by_venue


def test_decode_exact_anchor_mismatch_and_unusable_pool() -> None:
    chain = FakeChain()
    plan, results = _full_exact(chain)
    pools = _live_pools()
    pools[C1] = {**pools[C1], "tick": -1_700}  # moved to a different compressed position
    pools["univ3_500"] = {**pools["univ3_500"], "usable": False}
    pools[EKUBO_ETH_RETH_VENUE] = {**pools[EKUBO_ETH_RETH_VENUE], "tick": -170_500}
    pools[E8] = {**pools[E8], "liquidity": -1}
    decoded = decode_exact_tick_liquidity_with_profiles(plan, results, live_pools=pools)
    assert decoded.depth_profiles[C1].status == "anchor_mismatch"
    assert decoded.depth_profiles["univ3_500"].status == "pool_unusable"
    assert decoded.depth_profiles[EKUBO_ETH_RETH_VENUE].status == "anchor_mismatch"
    assert decoded.depth_profiles[E8].status == "invalid_live_state"
    assert set(decoded.tick_deltas_by_venue) == {"univ3_100"}
    with pytest.raises(ValueError, match="length"):
        decode_exact_tick_liquidity_plan(plan, results[:-1], live_pools=pools)
    with pytest.raises(TypeError):
        decode_exact_tick_liquidity_plan(plan, results, live_pools=[])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- end-to-end probe


def _fixed_now() -> datetime:
    return datetime(2026, 12, 24, 17, 0, 0, tzinfo=UTC)


class _PythonEchoKernel:
    """Fake Rust kernel recomputing the ladder from the exact JSON request (parity harness)."""

    def __init__(self, tweak_wei: int = 0) -> None:
        self.tweak_wei = tweak_wei
        self.requests: list[Mapping[str, Any]] = []

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]:
        self.requests.append(request)
        deltas = {
            venue: tuple(TickLiquidityDelta(e["tick"], int(e["liquidity_net"])) for e in entries)
            for venue, entries in request["tick_deltas_by_venue"].items()
        }
        ladder = build_multivenue_split_ladder(
            request["pools"],
            request["exchange_rate_wad"],
            request["base_fee_wei"],
            probe_sizes_reth_wei=request["probe_sizes_reth_wei"],
            incremental_leg_gas=request["incremental_leg_gas"],
            tick_deltas_by_venue=deltas,
        )
        out = [plan.to_dict() for plan in ladder]
        if self.tweak_wei and out[0]["total_eth_in_wei"] is not None:
            out[0]["total_eth_in_wei"] = str(int(out[0]["total_eth_in_wei"]) + self.tweak_wei)
        return {"ladder": out, "execution_eligible": False, "release_permitted": False}


def _run(tmp: Path, chain: FakeChain, **kwargs: Any) -> tuple[dict[str, Any], list[str]]:
    transport, methods = _rpc_transport(chain, status_for_call=kwargs.pop("status", None))
    counter = itertools.count(1_000, 1_000)
    wall_ms = itertools.count(0, 1_000)
    report = probe.run_tick_bitmap_probe(
        tmp / "report.json",
        http_post=transport,
        clock=lambda: next(wall_ms),
        now=_fixed_now,
        perf_counter_ns=lambda: next(counter),
        **kwargs,
    )
    return report, methods


def test_end_to_end_mocked_probe_four_requests_deterministic(tmp_path: Path) -> None:
    kernel = _PythonEchoKernel()
    report, methods = _run(tmp_path / "a", FakeChain(), use_rust_kernel=True, rust_kernel=kernel)
    assert methods == ["eth_getBlockByNumber", "eth_call", "eth_call", "eth_call"]
    assert report["fault"] is None
    assert report["rpc"]["requests_used"] == 4
    assert report["rpc"]["rpc_cost_usd"] == "0"
    assert len(report["rpc"]["evidence"]) == 4
    assert all(len(e["request_sha256"]) == 64 for e in report["rpc"]["evidence"])
    assert report["schema"] == "oasis.reth-cl-tick-bitmap-probe.v1"
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["chain_id"] == 1
    assert report["block"]["block_number"] == BLOCK_NUMBER
    assert report["block"]["block_hash"] == BLOCK_HASH
    assert report["block"]["base_fee_wei"] == str(BASE_FEE_WEI)
    assert report["subcall_counts"] == {
        "pass1_state": 18 + 2,
        "pass2_bitmap": 8 + 2,
        "pass3_ticks": 11 + 1 + 2,
    }
    assert report["bitmap_discovery"][C1]["initialized_ticks"] == [-1435, -4100]
    assert report["depth_profiles"][C1]["liquidity_cliff_tick"] == -1435
    assert report["tick_deltas_by_venue"][C1][1]["tick"] == -1435
    summary = {row["venue"]: row for row in report["venue_summary"]}
    assert summary["univ3_100"]["blind_adjacent_tick_spacings"] == 3
    assert summary["univ3_100"]["bitmap_tick_spacings_scanned"] == 491
    assert summary[C1]["liquidity_cliff_tick"] == -1435
    rows = report["ladder_comparison"]
    assert [row["reth_out_wei"] for row in rows] == [
        str(v) for v in (10**17, 10**18, 2 * 10**18, 5 * 10**18, 10**19, 2 * 10**19, 5 * 10**19)
    ]
    assert any(row["max_ticks_crossed"] > 0 for row in rows)
    # 0.1 rETH stays inside the active tick: bit-identical cost with or without tick deltas.
    assert rows[0]["all_in_cost_saving_wei"] == "0"
    # 1 rETH: both routes stay in-tick; the split search may land 1 wei apart (ceil rounding).
    assert abs(int(rows[1]["all_in_cost_saving_wei"])) <= 1
    # 2..20 rETH: exact bitmap-discovered depth strictly lowers the all-in cost.
    for row in rows[2:6]:
        assert int(row["all_in_cost_saving_wei"]) > 0
        assert row["all_in_cost_saving_bps"] >= 0
    # 50 rETH: unfillable inside single active ticks, rescued by verified multi-tick depth.
    assert rows[6]["feasibility_rescued"] is True
    assert rows[6]["single_tick"]["feasible"] is False
    assert rows[6]["bitmap_multitick"]["feasible"] is True
    rust = report["rust_kernel"]
    assert rust["status"] == "ok"
    assert rust["rust_ladder_mode"] == "per_size_ffi"
    assert rust["parity_ok"] is True
    assert rust["mismatches"] == []
    assert rust["max_abs_diff_wei"] == "0"
    assert rust["rust_bitmap_status"] == "unsupported"
    assert rust["rust_bitmap_parity_ok"] is None
    assert rust["rust_bitmap_mismatches"] == 0
    assert rust["rust_bitmap_scan_ns"] is None
    assert type(rust["rust_speedup_bps"]) is int
    request = kernel.requests[0]
    assert request["incremental_leg_gas"] == 48_500
    assert set(request["pools"][0]) <= set(probe.RUST_POOL_KEYS)
    _assert_no_floats(report)
    on_disk = json.loads((tmp_path / "a" / "report.json").read_text())
    assert on_disk["report_sha256"] == report["report_sha256"]
    assert (
        tmp_path / "a" / "report.evidence" / "rpc" / "001-eth_getBlockByNumber.request"
    ).is_file()

    again, _ = _run(
        tmp_path / "b", FakeChain(), use_rust_kernel=True, rust_kernel=_PythonEchoKernel()
    )
    assert again["report_sha256"] == report["report_sha256"]


def test_end_to_end_rust_parity_mismatch_and_not_requested(tmp_path: Path) -> None:
    report, _ = _run(
        tmp_path / "a", FakeChain(), use_rust_kernel=True, rust_kernel=_PythonEchoKernel(7)
    )
    assert report["rust_kernel"]["parity_ok"] is False
    assert "ladder[0].total_eth_in_wei" in report["rust_kernel"]["mismatches"]
    assert report["rust_kernel"]["max_abs_diff_wei"] == "7"
    plain, _ = _run(tmp_path / "b", FakeChain(), max_ticks_per_venue=2)
    assert plain["rust_kernel"] == {"status": "not_requested"}
    assert plain["bitmap_discovery"]["univ3_100"]["initialized_ticks"] == [1560, 1600]
    assert plain["bitmap_discovery"]["univ3_100"]["total_initialized_ticks_in_window"] == 3


def test_end_to_end_rate_limit_stops_one_shot(tmp_path: Path) -> None:
    report, methods = _run(tmp_path, FakeChain(), status={3: 429})
    assert methods == ["eth_getBlockByNumber", "eth_call", "eth_call"]
    assert report["fault"] == {
        "stage": "pass2_bitmap",
        "error_type": "RateLimited",
        "detail": "HTTP 429",
    }
    assert report["rpc"]["requests_used"] == 3
    assert "ladder_comparison" not in report
    assert report["execution_eligible"] is False


def test_end_to_end_block_binding_guard_mismatch_faults(tmp_path: Path) -> None:
    chain = FakeChain()
    chain.last_block_hash = "0x" + "33" * 32
    report, methods = _run(tmp_path, chain)
    assert len(methods) == 2
    assert report["fault"]["stage"] == "pass1_state"
    assert report["fault"]["error_type"] == "BlockHashMismatch"


def test_probe_input_validation(tmp_path: Path) -> None:
    assert probe.parse_probe_sizes("0.1,1,50") == (10**17, 10**18, 50 * 10**18)
    assert probe.parse_block_tag("latest") == "latest"
    assert probe.parse_block_tag("26694373") == hex(26_694_373)
    for bad in ("0,1", "1,1", "", "-1", "1e18"):
        with pytest.raises(ValueError):
            probe.parse_probe_sizes(bad)
    for bad_block in ("-5", "0x10", "pending", "1.5"):
        with pytest.raises(ValueError):
            probe.parse_block_tag(bad_block)
    with pytest.raises(ValueError, match="max_requests"):
        probe.run_tick_bitmap_probe(tmp_path / "r.json", max_requests=3)
    with pytest.raises(ValueError, match="https"):
        probe.run_tick_bitmap_probe(tmp_path / "r.json", rpc_url="http://eth.drpc.org")
    (tmp_path / "exists.json").write_text("{}")
    with pytest.raises(FileExistsError):
        probe.run_tick_bitmap_probe(tmp_path / "exists.json")
    args = probe.build_arg_parser().parse_args(["--out", "x.json"])
    assert args.max_requests == 10
    assert args.words_per_venue == 2
    assert args.max_ticks_per_venue == 8
    assert args.ekubo_steps == 8
    assert args.split_extra_leg_gas == 48_500
    assert args.probe_sizes == "0.1,1,2,5,10,20,50"
    assert args.block == "latest"
    assert args.rpc_url == "https://eth.drpc.org"


def test_real_rust_kernel_zero_wei_parity_on_bitmap_deltas() -> None:
    try:
        bridge = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core not built: {exc}")
    if getattr(bridge, "_optimize_cl_split_fn", None) is None:
        pytest.skip("liboasis_core lacks oasis_optimize_cl_split_json")
    chain = FakeChain()
    plan, results = _full_exact(chain)
    deltas = decode_exact_tick_liquidity_plan(plan, results, live_pools=_live_pools())
    pools = [probe._rust_pool(pool) for pool in _live_pools().values()]
    sizes = (10**17, 10**18, 5 * 10**18, 2 * 10**19)
    py_ladder = build_multivenue_split_ladder(
        list(_live_pools().values()),
        RATE_WAD,
        BASE_FEE_WEI,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    rust = bridge.optimize_cl_split(
        {
            "exchange_rate_wad": RATE_WAD,
            "base_fee_wei": BASE_FEE_WEI,
            "pools": pools,
            "probe_sizes_reth_wei": list(sizes),
            "incremental_leg_gas": 48_500,
            "tick_deltas_by_venue": tick_deltas_to_json(deltas),
        }
    )
    mismatches, max_diff = probe.compare_rust_ladder(rust["ladder"], py_ladder)
    assert mismatches == []
    assert max_diff == 0


class _BatchedAndBitmapEchoKernel(_PythonEchoKernel):
    """Mock kernel implementing batched ``optimize_cl_split_ladder`` and ``scan_tick_bitmaps``."""

    def __init__(
        self,
        *,
        tweak_wei: int = 0,
        tweak_bitmap_tick: bool = False,
        bitmap_error: Exception | None = None,
    ) -> None:
        super().__init__(tweak_wei=tweak_wei)
        self.tweak_bitmap_tick = tweak_bitmap_tick
        self.bitmap_error = bitmap_error
        self.batched_requests: list[Mapping[str, Any]] = []
        self.bitmap_requests: list[Mapping[str, Any]] = []

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]:
        self.batched_requests.append(request)
        deltas = {
            venue: tuple(TickLiquidityDelta(e["tick"], int(e["liquidity_net"])) for e in entries)
            for venue, entries in request["tick_deltas_by_venue"].items()
        }
        ladder = build_multivenue_split_ladder(
            request["pools"],
            request["exchange_rate_wad"],
            request["base_fee_wei"],
            probe_sizes_reth_wei=request["probe_sizes_reth_wei"],
            incremental_leg_gas=request["incremental_leg_gas"],
            tick_deltas_by_venue=deltas,
        )
        out = [plan.to_dict() for plan in ladder]
        if self.tweak_wei and out[0]["total_eth_in_wei"] is not None:
            out[0]["total_eth_in_wei"] = str(int(out[0]["total_eth_in_wei"]) + self.tweak_wei)
        return {"ladder": out, "execution_eligible": False, "release_permitted": False}

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]:
        self.bitmap_requests.append(request)
        if self.bitmap_error is not None:
            raise self.bitmap_error
        max_ticks = int(request["max_ticks_per_venue"])
        results: list[dict[str, Any]] = []
        for idx, v_in in enumerate(request["venues"]):
            is_down = v_in["orientation"] == "eth_reth"
            tick = int(v_in["tick"])
            spacing = int(v_in["tick_spacing"])
            start_comp = tick // spacing if is_down else (tick // spacing) + 1
            start_word = start_comp >> 8
            start_bit = start_comp & 0xFF
            window_start = max(UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, start_comp * spacing))
            all_ticks: list[int] = []
            for w_idx, w_entry in enumerate(v_in["words"]):
                w_pos = int(w_entry["word_pos"])
                w_val = int(w_entry["word"])
                masked = w_val
                if w_idx == 0:
                    if is_down:
                        masked &= (1 << (start_bit + 1)) - 1
                    else:
                        masked &= ((1 << 256) - 1) ^ ((1 << start_bit) - 1)
                bit_range = range(255, -1, -1) if is_down else range(256)
                all_ticks.extend(
                    tick_from_word_and_bit(w_pos, bit, spacing)
                    for bit in bit_range
                    if (masked >> bit) & 1
                )
            window_end: int | None = None
            if v_in["words"]:
                last_word = int(v_in["words"][-1]["word_pos"])
                edge = (last_word << 8) if is_down else ((last_word << 8) | 0xFF)
                window_end = max(UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, edge * spacing))
            emitted = list(all_ticks[:max_ticks])
            if self.tweak_bitmap_tick and idx == 0 and emitted:
                emitted[0] += spacing
            results.append(
                {
                    "venue": v_in["venue"],
                    "orientation": v_in["orientation"],
                    "tick": tick,
                    "tick_spacing": spacing,
                    "start_word_pos": start_word,
                    "start_bit_pos": start_bit,
                    "words_scanned": len(v_in["words"]),
                    "total_initialized_ticks_in_window": len(all_ticks),
                    "initialized_ticks": emitted,
                    "window_start_tick": window_start,
                    "window_end_tick": window_end,
                    "liquidity_path": None,
                    "liquidity_cliff_tick": None,
                    "execution_eligible": False,
                    "release_permitted": False,
                }
            )
        return {"results": results, "execution_eligible": False, "release_permitted": False}


def test_end_to_end_mocked_batched_ladder_and_bitmap_scan_parity(tmp_path: Path) -> None:
    kernel = _BatchedAndBitmapEchoKernel()
    report, methods = _run(tmp_path / "a", FakeChain(), use_rust_kernel=True, rust_kernel=kernel)
    assert methods == ["eth_getBlockByNumber", "eth_call", "eth_call", "eth_call"]
    assert report["fault"] is None
    assert len(kernel.batched_requests) == 1
    assert len(kernel.requests) == 0  # single-FFI batched path used, not legacy optimize_cl_split
    assert len(kernel.batched_requests[0]["probe_sizes_reth_wei"]) == 7
    assert len(kernel.bitmap_requests) == 1
    assert len(kernel.bitmap_requests[0]["venues"]) == 4

    rust = report["rust_kernel"]
    assert rust["status"] == "ok"
    assert rust["rust_ladder_mode"] == "batched_single_ffi"
    assert rust["parity_ok"] is True
    assert rust["mismatches"] == []
    assert rust["max_abs_diff_wei"] == "0"
    assert rust["rust_bitmap_status"] == "ok"
    assert rust["rust_bitmap_parity_ok"] is True
    assert rust["rust_bitmap_mismatches"] == 0
    assert rust["rust_bitmap_mismatch_details"] == []
    assert type(rust["rust_bitmap_scan_ns"]) is int and rust["rust_bitmap_scan_ns"] >= 1
    _assert_no_floats(report)

    # Deterministic report_sha256 across repeated runs.
    again, _ = _run(
        tmp_path / "b",
        FakeChain(),
        use_rust_kernel=True,
        rust_kernel=_BatchedAndBitmapEchoKernel(),
    )
    assert again["report_sha256"] == report["report_sha256"]


def test_end_to_end_rust_bitmap_scan_mismatch_error_and_truncated_word(tmp_path: Path) -> None:
    # 1. Tick mismatch in scan_tick_bitmaps fails closed overall parity_ok.
    mismatch_rep, _ = _run(
        tmp_path / "mismatch",
        FakeChain(),
        use_rust_kernel=True,
        rust_kernel=_BatchedAndBitmapEchoKernel(tweak_bitmap_tick=True),
    )
    rk_mis = mismatch_rep["rust_kernel"]
    assert rk_mis["rust_ladder_mode"] == "batched_single_ffi"
    assert rk_mis["rust_bitmap_status"] == "ok"
    assert rk_mis["rust_bitmap_parity_ok"] is False
    assert rk_mis["rust_bitmap_mismatches"] >= 1
    assert rk_mis["parity_ok"] is False

    # 2. Kernel error in scan_tick_bitmaps fails closed cleanly.
    err_rep, _ = _run(
        tmp_path / "err",
        FakeChain(),
        use_rust_kernel=True,
        rust_kernel=_BatchedAndBitmapEchoKernel(bitmap_error=FastpathCallError("boom")),
    )
    rk_err = err_rep["rust_kernel"]
    assert rk_err["rust_bitmap_status"] == "kernel_error"
    assert rk_err["rust_bitmap_parity_ok"] is False
    assert rk_err["rust_bitmap_mismatches"] == 1
    assert rk_err["parity_ok"] is False

    # 3. Partial Pass-2 word failure (word 1 fails on univ3_100) still holds 0-mismatch parity!
    chain_partial = FakeChain()
    chain_partial.fail.add(("univ3_100", 7))
    part_rep, _ = _run(
        tmp_path / "partial",
        chain_partial,
        use_rust_kernel=True,
        rust_kernel=_BatchedAndBitmapEchoKernel(),
    )
    assert part_rep["bitmap_discovery"]["univ3_100"]["status"] == "bitmap_subcall_failed"
    assert part_rep["rust_kernel"]["rust_bitmap_parity_ok"] is True
    assert part_rep["rust_kernel"]["rust_bitmap_mismatches"] == 0
    assert part_rep["rust_kernel"]["parity_ok"] is True


def test_real_rust_kernel_end_to_end_batched_ladder_and_bitmap_parity(tmp_path: Path) -> None:
    try:
        bridge = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core not built: {exc}")
    if getattr(bridge, "_optimize_cl_split_ladder_fn", None) is None:
        pytest.skip("liboasis_core lacks oasis_optimize_cl_split_ladder_json")
    if getattr(bridge, "_scan_tick_bitmaps_fn", None) is None:
        pytest.skip("liboasis_core lacks oasis_scan_tick_bitmaps_json")

    report, methods = _run(tmp_path / "real", FakeChain(), use_rust_kernel=True, rust_kernel=bridge)
    assert methods == ["eth_getBlockByNumber", "eth_call", "eth_call", "eth_call"]
    assert report["fault"] is None
    assert report["schema"] == "oasis.reth-cl-tick-bitmap-probe.v1"
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["rpc"]["rpc_cost_usd"] == "0"

    rk = report["rust_kernel"]
    assert rk["status"] == "ok"
    assert rk["rust_ladder_mode"] == "batched_single_ffi"
    assert rk["parity_ok"] is True
    assert rk["mismatches"] == []
    assert rk["max_abs_diff_wei"] == "0"
    assert rk["rust_bitmap_status"] == "ok"
    assert rk["rust_bitmap_parity_ok"] is True
    assert rk["rust_bitmap_mismatches"] == 0
    assert rk["rust_bitmap_mismatch_details"] == []
    assert type(rk["rust_bitmap_scan_ns"]) is int and rk["rust_bitmap_scan_ns"] >= 1
    _assert_no_floats(report)
