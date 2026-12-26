"""Offline direct quotes over the shadow monitor's synthetic Multicall3 fixture."""

from typing import Any

import pytest

from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, encode_ekubo_pool_state_word
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size, valid_direct_swap_state
from scripts import reconstruct_reth_burn_executable_quotes as fills
from scripts.run_reth_burn_live_shadow import parse_multicall_state
from tests.unit import test_reconstruct_reth_burn_executable_quotes as logs
from tests.unit.test_reth_shadow_monitor import (
    _block_26694373_multicall_kwargs,
    _build_multicall_returns,
)


def _pools(**overrides: Any) -> list[dict[str, Any]]:
    args = _block_26694373_multicall_kwargs() | overrides
    results = _build_multicall_returns(26_694_372, **args)
    return list(parse_multicall_state(26_694_372, results)["pools"])


def test_direct_quotes_ignore_v3_and_preserve_exact_output_and_canonical_order() -> None:
    pools = _pools()
    rows = direct_quotes_for_size(pools[::-1], 10**15)
    assert rows == [
        {
            "pool_id": pools[index]["pool_id"],
            "venue": pools[index]["venue"],
            "reth_out_wei": "1000000000000000",
            "eth_in_wei": cost,
            "status": "quoted",
        }
        for index, cost in (
            (4, "1166456434618705"),
            (2, "1164994122918846"),
            (3, "1164886368671262"),
        )
    ]
    assert pools == _pools()


def test_v4_zero_for_one_fee_and_rounded_price_step() -> None:
    # Different reverse protocol fee. For 1 wei out with L = 16 * Q96, the rounded
    # price step is 1, so amount0Delta rounds to 19 wei. The fee adds another wei.
    packed = (125 << 12) | 1000
    pools = _pools(v4_protocol_fee=packed, v4_liq=1 << 100)
    assert direct_quotes_for_size(pools, 1)[1]["eth_in_wei"] == "20"
    pools = _pools(v4_protocol_fee=packed)
    assert direct_quotes_for_size(pools, 10**15)[1]["eth_in_wei"] == "1166160879081684"


def test_c1_matches_recorded_block_26701700_evm_vector() -> None:
    # Reuse the C1 EVM comparison from test_cl_depth_quote in a synthetic response.
    pools = _pools(
        v4_sqrt=73_988_455_748_230_334_615_423_663_893,
        v4_tick=-1_369,
        v4_protocol_fee=4_097_000,
        v4_liq=3_644_117_579_514_972_831_030,
    )
    row = direct_quotes_for_size(pools, 5_084_749_900_694_520_684)[1]
    assert row["eth_in_wei"] == "5967336322398841549"


@pytest.mark.parametrize(
    ("index", "capacity"),
    # Ekubo guard subtracts 93 wei from the raw model capacity of 826044464622190757.
    [(0, 826_044_464_622_190_664), (1, 19_542_311_022_307_142_213), (2, 13_056_920_320_108_662)],
)
def test_no_quote_at_or_beyond_unproven_tick_boundary(index: int, capacity: int) -> None:
    pools = _pools()
    assert direct_quotes_for_size(pools, capacity - 1)[index]["status"] == "quoted"
    for size in (capacity, capacity + 1):
        result = direct_quotes_for_size(pools, size)[index]
        assert result["status"] == "active_tick_boundary"
        assert result["eth_in_wei"] is None


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (2, {"venue": "wrong"}),
        (2, {"pool_id": "0x" + "00" * 32}),
        (2, {"address": "0x" + "00" * 20}),
        (2, {"orientation": "reth_eth"}),
        (2, {"tick_spacing": 205.0}),
        (2, {"usable": 1}),
        (2, {"status": "uninitialized"}),
        (2, {"fee_pips": 500, "lp_fee_pips": 500, "swap_fee_pips": 500}),
        (2, {"protocol_fee": None}),
        (2, {"protocol_fee": False}),
        (2, {"protocol_fee": 1001 << 12}),
        (2, {"protocol_fee": 1 << 24}),
        (2, {"swap_fee_pips": 20_501}),
        (2, {"liquidity": 1 << 128}),
        (2, {"liquidity": True}),
        (2, {"liquidity": 0}),
        (2, {"tick": -1320}),
        (2, {"tick": -(1 << 23) - 1}),
        (2, {"sqrt_price_x96": 1 << 160}),
        (4, {"fee_u64": 0}),
        (4, {"tick": -153_472}),
        (4, {"tick": 1 << 31}),
        (4, {"sqrt_ratio_raw": 1 << 96}),
        (4, {"sqrt_ratio_raw": 1 << 94}),
        (4, {"fixed_sqrt_ratio_x128": 1 << 192}),
        (4, {"fixed_sqrt_ratio_x128": 1 << 128}),
    ],
)
def test_malformed_pool_cannot_supply_quote_or_suppress_peers(
    index: int, changes: dict[str, Any]
) -> None:
    pools = _pools()
    pools[index].update(changes)
    rows = direct_quotes_for_size(pools, 1)
    assert sum(row["status"] == "quoted" for row in rows) == 2
    assert rows[1 if index == 2 else 0]["eth_in_wei"] is None


def test_missing_duplicate_and_unusable_pools_are_visible() -> None:
    pools = _pools(v4_ok=False)
    rows = direct_quotes_for_size([*pools[:-1], pools[3]], 1)
    assert [row["status"] for row in rows] == ["missing_pool", "pool_unusable", "duplicate_pool"]
    assert all(row["eth_in_wei"] is None for row in rows)


@pytest.mark.parametrize("invalid", [0, -1, 1 << 256, True, "1", 1.0])
def test_reject_invalid_requested_amount(invalid: Any) -> None:
    with pytest.raises(ValueError):
        direct_quotes_for_size(_pools(), invalid)


def test_large_positive_uint256_preserved_as_unquotable() -> None:
    rows = direct_quotes_for_size(_pools(), 1 << 127)
    assert all(row["status"] == "amount_out_of_range" for row in rows)
    assert all(row["reth_out_wei"] == str(1 << 127) for row in rows)


def test_ekubo_event_requires_matching_header_and_consistent_post_state() -> None:
    pool_id = EKUBO_ETH_RETH_POOL_ID
    log = logs._ekubo_log(logs.BOT_EKUBO, pool_id, 116, -100)
    decoded = fills.decode_ekubo_swap_log(log, 0)
    assert decoded is not None
    swap = fills._serialize_ekubo_swap(decoded)
    head = bytes.fromhex(log["data"][2:])[:84]
    price, tick, liquidity = 38_151_038_918_317_983_575_705_441_693, -153_471, 10**21
    word = encode_ekubo_pool_state_word(price, tick, liquidity)
    assert valid_direct_swap_state(pool_id, swap, head + word)
    for bad in (
        head,
        head + word + b"\x00",
        bytes(84) + word,
        head + bytes(32),
        head + encode_ekubo_pool_state_word(price, tick, 0),
        head + encode_ekubo_pool_state_word(price, tick + 1, liquidity),
        head + encode_ekubo_pool_state_word(price, 1 << 29, liquidity),
        head + encode_ekubo_pool_state_word(1 << 94, tick, liquidity),
    ):
        assert not valid_direct_swap_state(pool_id, swap, bad)
    assert not valid_direct_swap_state(pool_id, swap | {"delta0": "117"}, head + word)


@pytest.mark.parametrize(("index", "lp", "maximum"), [(2, 20_500, 21_480), (3, 500, 1500)])
def test_v4_event_binds_state_words_and_only_reachable_fees(
    index: int, lp: int, maximum: int
) -> None:
    pool = _pools()[index]
    pool_id = pool["pool_id"]
    for fee in (lp - 1, lp, lp + 1, maximum, maximum + 1):
        log = logs._univ4_log(
            pool_id,
            logs.BOT_V4,
            -116,
            100,
            sqrt_price=pool["sqrt_price_x96"],
            tick=pool["tick"],
            fee_pips=fee,
        )
        decoded = fills.decode_univ4_swap_log(log, 0)
        assert decoded is not None
        swap = fills._serialize_univ4_swap(decoded)
        data = bytes.fromhex(log["data"][2:])
        assert valid_direct_swap_state(pool_id, swap, data) is (lp <= fee <= maximum)
        assert not valid_direct_swap_state(pool_id, swap, data[:-1])
        assert not valid_direct_swap_state(pool_id, swap | {"tick": pool["tick"] + 1}, data)
        assert not valid_direct_swap_state(pool_id, swap | {"fee_pips": float(fee)}, data)
        assert not valid_direct_swap_state(pool_id, swap, data[:96] + bytes(32) + data[128:])
        assert not valid_direct_swap_state(EKUBO_ETH_RETH_POOL_ID, swap, data)
