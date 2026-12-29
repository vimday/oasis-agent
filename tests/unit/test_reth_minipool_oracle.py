"""Unit and offline CLI tests for the parent-block EIP-4895 minipool burn-quantity oracle."""

import json
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
)
from oasis_agent.fastpath.reth_minipool_oracle import (
    BPS_DENOMINATOR,
    CALCULATE_USER_SHARE_SELECTOR,
    GET_MINIPOOL_EXISTS_SELECTOR,
    GWEI,
    INT128_POSITIVE_LIMIT,
    LEB8_5PCT_FEE_USER_SHARE_RATIO,
    LEB8_14PCT_FEE_USER_SHARE_RATIO,
    MAX_HAIRCUT_BPS,
    MAX_WITHDRAWALS_PER_BLOCK,
    MIN_HAIRCUT_BPS,
    MINIPOOL_ORACLE_SCHEMA,
    MULTICALL3_ADDRESS,
    ROCKET_MINIPOOL_MANAGER,
    ROCKET_STORAGE,
    UINT256_MAX,
    WAD,
    build_minipool_multicall_specs,
    decode_minipool_multicall_results,
    encode_calculate_user_share_calldata,
    encode_get_minipool_exists_calldata,
    evaluate_minipool_oracle_rows,
    extract_block_withdrawals_wei,
    minipool_multicall_subcalls,
    parse_haircut_bps_candidates,
    predict_parent_block_burn_quantities,
    validate_haircut_bps_candidates,
)
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import backtest_reth_minipool_oracle as cli
from scripts import run_reth_burn_live_shadow as shadow


def _addr(value: int) -> str:
    return f"0x{value:040x}"


def _hash32(value: int) -> str:
    return f"0x{value:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _addr_topic(address: str) -> str:
    return "0x" + ("0" * 24) + address[2:].lower()


# Chain-verified real mainnet minipool (LEB8 14% node fee: 0x43008b51...8275e9).
REAL_MINIPOOL_14PCT = _addr(382_514_517_950_795_463_996_740_856_406_192_665_965_583_562_217)
REAL_MINIPOOL_14PCT_WITHDRAWAL_GWEI = 10_547_871
REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI = REAL_MINIPOOL_14PCT_WITHDRAWAL_GWEI * GWEI
REAL_MINIPOOL_14PCT_USER_SHARE_WEI = 6_803_376_795_000_000

# Real Wave 24 Ekubo direct-pool fill 0xaef55f5c... (child block 26,722,816; parent 26,722,815).
REAL_AEF55F5C_TX = _hash32(
    (0xAEF55F5C95000D0F << 192)
    | (0xE823865A93BD3211 << 128)
    | (0x8D38904D5CEA16A4 << 64)
    | 0xDD00D740869661E7
)
REAL_AEF55F5C_PARENT_COLLATERAL_WEI = 80_743_828_204_849
REAL_AEF55F5C_PARENT_RATE_WAD = 1_178_627_113_708_307_255
REAL_AEF55F5C_RETH_BURNED_WEI = 38_413_411_535_439_835
REAL_AEF55F5C_ETH_REDEEMED_WEI = 45_275_088_365_704_848
REAL_AEF55F5C_MINIPOOLS: tuple[tuple[str, int, int], ...] = (
    (_addr(0x1001), 10_598_458 * GWEI, 7_551_401_325_000_000),
    (_addr(0x1002), 10_592_461 * GWEI, 7_547_128_462_500_000),
    (_addr(0x1003), 10_586_373 * GWEI, 7_542_790_762_500_000),
    (_addr(0x1004), 10_564_047 * GWEI, 7_526_883_487_500_000),
    (_addr(0x1005), 10_545_662 * GWEI, 7_513_784_175_000_000),
    (_addr(0x1006), 10_543_658 * GWEI, 7_512_356_325_000_000),
)


# --------------------------------------------------------------------------- constants & formulas


def test_mainnet_constants_and_abi_selectors() -> None:
    expected_storage = _addr(168_762_196_250_183_967_684_706_693_926_898_323_884_720_847_430)
    expected_manager = _addr(1_309_043_672_199_151_211_593_283_092_584_651_513_028_252_325_420)
    assert expected_storage == ROCKET_STORAGE
    assert ROCKET_STORAGE.startswith("0x1d8f8f00") and ROCKET_STORAGE.endswith("0ee0fa46")
    assert expected_manager == ROCKET_MINIPOOL_MANAGER
    assert ROCKET_MINIPOOL_MANAGER.startswith("0xe54b8c64")
    assert ROCKET_MINIPOOL_MANAGER.endswith("6b824d62c")
    assert MULTICALL3_ADDRESS.startswith("0xca11bde0") and MULTICALL3_ADDRESS.endswith("3976ca11")
    assert keccak(b"getMinipoolExists(address)")[:4] == GET_MINIPOOL_EXISTS_SELECTOR
    assert keccak(b"calculateUserShare(uint256)")[:4] == CALCULATE_USER_SHARE_SELECTOR
    assert len(GET_MINIPOOL_EXISTS_SELECTOR) == 4
    assert len(CALCULATE_USER_SHARE_SELECTOR) == 4

    exists_cd = encode_get_minipool_exists_calldata(REAL_MINIPOOL_14PCT.upper().replace("0X", "0x"))
    assert len(exists_cd) == 36
    assert exists_cd == GET_MINIPOOL_EXISTS_SELECTOR + abi_encode(
        ["address"], [REAL_MINIPOOL_14PCT]
    )

    share_cd = encode_calculate_user_share_calldata(REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI)
    assert len(share_cd) == 36
    assert share_cd == CALCULATE_USER_SHARE_SELECTOR + abi_encode(
        ["uint256"], [REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI]
    )


def test_real_rocket_pool_leb8_integer_formulas_and_0xaef55f5c_exact_hit() -> None:
    # Real LEB8 14% fee minipool 0x43008b51...: 10547871000000000 -> 6803376795000000
    assert REAL_MINIPOOL_14PCT.startswith("0x43008b51")
    assert REAL_MINIPOOL_14PCT.endswith("6a8275e9")
    assert REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI == 10_547_871_000_000_000
    assert (
        REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI * LEB8_14PCT_FEE_USER_SHARE_RATIO.numerator
    ) % LEB8_14PCT_FEE_USER_SHARE_RATIO.denominator == 0
    computed_14pct = (
        REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI * LEB8_14PCT_FEE_USER_SHARE_RATIO.numerator
    ) // LEB8_14PCT_FEE_USER_SHARE_RATIO.denominator
    assert computed_14pct == REAL_MINIPOOL_14PCT_USER_SHARE_WEI == 6_803_376_795_000_000

    # Real LEB8 5% fee minipools funding Ekubo fill 0xaef55f5c
    shares: list[int] = []
    for _addr_mp, w_wei, expected_share in REAL_AEF55F5C_MINIPOOLS:
        assert (
            w_wei * LEB8_5PCT_FEE_USER_SHARE_RATIO.numerator
        ) % LEB8_5PCT_FEE_USER_SHARE_RATIO.denominator == 0
        computed_5pct = (
            w_wei * LEB8_5PCT_FEE_USER_SHARE_RATIO.numerator
        ) // LEB8_5PCT_FEE_USER_SHARE_RATIO.denominator
        assert computed_5pct == expected_share
        shares.append(computed_5pct)

    pred = predict_parent_block_burn_quantities(
        parent_collateral_wei=REAL_AEF55F5C_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=REAL_AEF55F5C_PARENT_RATE_WAD,
        minipool_user_shares_wei=shares,
    )
    assert pred["schema"] == MINIPOOL_ORACLE_SCHEMA
    assert pred["total_eth_wei"] == 45_275_088_365_704_849
    assert (
        pred["predicted_reth_floor_wei"] == REAL_AEF55F5C_RETH_BURNED_WEI == 38_413_411_535_439_835
    )
    assert pred["predicted_reth_upper_wei"] == 38_413_411_535_439_836
    assert pred["predicted_deposits_only_floor_wei"] == 38_344_904_857_402_534
    assert pred["candidate_sizes_wei"] == (
        38_344_904_857_402_534,
        38_413_411_535_439_835,
        38_413_411_535_439_836,
    )
    assert REAL_AEF55F5C_RETH_BURNED_WEI in pred["candidate_sizes_wei"]
    assert pred["counts_toward_direct_5bps_gate"] is False
    assert pred["execution_eligible"] is False
    assert pred["release_permitted"] is False
    assert pred["promotion_evaluated"] is False
    body = {k: v for k, v in pred.items() if k != "prediction_sha256"}
    assert pred["prediction_sha256"] == sha256_hex(canonical_json(body))


def test_predict_zero_eth_and_int128_filtering_and_rejections() -> None:
    # Even when exchange rate < WAD (making upper >= 1), total_eth_wei == 0 must yield ().
    zero_pred = predict_parent_block_burn_quantities(
        parent_collateral_wei=0,
        parent_exchange_rate_wad=WAD // 2,
        minipool_user_shares_wei=(),
    )
    assert zero_pred["total_eth_wei"] == 0
    assert zero_pred["predicted_reth_floor_wei"] == 0
    assert zero_pred["predicted_reth_upper_wei"] == 1
    assert zero_pred["candidate_sizes_wei"] == ()

    # Candidates >= 2**127 are excluded from candidate_sizes_wei while staying valid uint256.
    huge_eth = INT128_POSITIVE_LIMIT * 2
    huge_pred = predict_parent_block_burn_quantities(
        parent_collateral_wei=huge_eth,
        parent_exchange_rate_wad=WAD,
        minipool_user_shares_wei=[10**18],
    )
    assert huge_pred["predicted_reth_floor_wei"] > INT128_POSITIVE_LIMIT
    assert huge_pred["candidate_sizes_wei"] == (10**18,)

    # Fail closed on invalid inputs and uint256 overflow.
    with pytest.raises(ValueError):
        predict_parent_block_burn_quantities(
            parent_collateral_wei=-1,
            parent_exchange_rate_wad=WAD,
            minipool_user_shares_wei=(),
        )
    with pytest.raises(ValueError):
        predict_parent_block_burn_quantities(
            parent_collateral_wei=0,
            parent_exchange_rate_wad=0,
            minipool_user_shares_wei=(),
        )
    with pytest.raises(ValueError):
        predict_parent_block_burn_quantities(
            parent_collateral_wei=True,
            parent_exchange_rate_wad=WAD,
            minipool_user_shares_wei=(),
        )
    with pytest.raises(ValueError):
        predict_parent_block_burn_quantities(
            parent_collateral_wei=UINT256_MAX,
            parent_exchange_rate_wad=1,
            minipool_user_shares_wei=(),
        )
    with pytest.raises(ValueError):
        predict_parent_block_burn_quantities(
            parent_collateral_wei=UINT256_MAX,
            parent_exchange_rate_wad=WAD,
            minipool_user_shares_wei=[1],
        )


# --------------------------------------------------------------------------- withdrawal extraction


def test_extract_block_withdrawals_wei_aggregates_sorts_and_skips_zero() -> None:
    addr_a = _addr(0xAAAA)
    addr_b = _addr(0xBBBB)
    header = {
        "withdrawals": [
            {
                "index": "0x10",
                "validatorIndex": "0x1",
                "address": addr_b.upper().replace("0X", "0x"),
                "amount": "0x2",
            },
            {"index": "0x11", "validatorIndex": "0x2", "address": addr_a, "amount": "0x0"},
            {"index": "0x12", "validatorIndex": "0x3", "address": addr_a, "amount": "0x5"},
            {"index": "0x13", "validatorIndex": "0x4", "address": addr_b, "amount": "0x3"},
        ]
    }
    assert extract_block_withdrawals_wei(header) == (
        (addr_a, 5 * GWEI),
        (addr_b, 5 * GWEI),
    )
    assert extract_block_withdrawals_wei({"withdrawals": []}) == ()

    # Boundary: exactly 16 withdrawals accepted.
    max_header = {
        "withdrawals": [
            {
                "index": hex(i),
                "validatorIndex": hex(i + 100),
                "address": _addr(i + 1),
                "amount": "0x1",
            }
            for i in range(MAX_WITHDRAWALS_PER_BLOCK)
        ]
    }
    assert len(extract_block_withdrawals_wei(max_header)) == MAX_WITHDRAWALS_PER_BLOCK


@pytest.mark.parametrize(
    "bad_header",
    [
        "not-a-mapping",
        {},
        {"withdrawals": None},
        {"withdrawals": "0x"},
        {
            "withdrawals": [
                {"address": _addr(i + 1), "amount": "0x1"}
                for i in range(MAX_WITHDRAWALS_PER_BLOCK + 1)
            ]
        },
        {"withdrawals": [{"address": _addr(1)}]},
        {"withdrawals": [{"amount": "0x1"}]},
        {"withdrawals": [{"address": "0x1234", "amount": "0x1"}]},
        {"withdrawals": [{"address": _addr(1), "amount": "0x00"}]},
        {"withdrawals": [{"address": _addr(1), "amount": "0x01"}]},
        {"withdrawals": [{"address": _addr(1), "amount": "-0x1"}]},
        {"withdrawals": [{"address": _addr(1), "amount": 100}]},
        {"withdrawals": [{"address": _addr(1), "amount": "0x10000000000000000"}]},
        {"withdrawals": [{"address": _addr(1), "amount": "0x1", "index": "0x01"}]},
        {"withdrawals": [{"address": _addr(1), "amount": "0x1", "validatorIndex": 5}]},
        {
            "withdrawals": [
                {"index": "0x7", "address": _addr(1), "amount": "0x1"},
                {"index": "0x7", "address": _addr(2), "amount": "0x2"},
            ]
        },
    ],
)
def test_extract_block_withdrawals_wei_rejects_malformed(bad_header: Any) -> None:
    with pytest.raises(ValueError):
        extract_block_withdrawals_wei(bad_header)


# --------------------------------------------------------------------------- multicall codec


def test_multicall_encode_decode_roundtrip_and_sorting() -> None:
    non_mp = _addr(0x0001)
    mp_a = REAL_MINIPOOL_14PCT
    mp_b = _addr((1 << 159) | 0x9999)
    # Intentionally unsorted input (mp_b > mp_a) to prove decode sorts output ascending.
    withdrawals = (
        (mp_b, 10_598_458 * GWEI),
        (non_mp, 50_000_000 * GWEI),
        (mp_a, REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI),
    )
    specs = build_minipool_multicall_specs(withdrawals)
    assert len(specs) == 6
    for i, (addr, w_wei) in enumerate(withdrawals):
        exists_spec = specs[2 * i]
        share_spec = specs[2 * i + 1]
        assert exists_spec["target"] == ROCKET_MINIPOOL_MANAGER
        assert exists_spec["allowFailure"] is False
        assert exists_spec["callData"] == encode_get_minipool_exists_calldata(addr)
        assert share_spec["target"] == addr
        assert share_spec["allowFailure"] is True
        assert share_spec["callData"] == encode_calculate_user_share_calldata(w_wei)

    # Pack directly into Multicall3.aggregate3 alongside existing calls (0 extra RPCs).
    subcalls = minipool_multicall_subcalls(withdrawals)
    encoded_batch = shadow.encode_aggregate3(subcalls)
    assert encoded_batch.startswith("0x" + shadow.SEL_AGGREGATE3.hex())

    share_b = 7_551_401_325_000_000
    raw_results: list[tuple[bool, bytes]] = [
        (True, _word(1)),
        (True, _word(share_b)),
        (True, _word(0)),
        (False, b""),  # non-minipool EOA/contract reverts cleanly
        (True, _word(1)),
        (True, _word(REAL_MINIPOOL_14PCT_USER_SHARE_WEI)),
    ]
    encoded_return = "0x" + abi_encode(["(bool,bytes)[]"], [raw_results]).hex()
    decoded_raw = shadow.decode_aggregate3_raw(encoded_return, len(subcalls))
    decoded = decode_minipool_multicall_results(withdrawals, decoded_raw)
    assert decoded["withdrawals_checked"] == 3
    assert decoded["minipool_count"] == 2
    assert decoded["share_source"] == "onchain_multicall_verified"
    assert decoded["minipools"] == [
        {
            "address": mp_a,
            "withdrawal_wei": REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI,
            "user_share_wei": REAL_MINIPOOL_14PCT_USER_SHARE_WEI,
        },
        {
            "address": mp_b,
            "withdrawal_wei": 10_598_458 * GWEI,
            "user_share_wei": share_b,
        },
    ]
    assert decoded["total_minipool_user_share_wei"] == (
        REAL_MINIPOOL_14PCT_USER_SHARE_WEI + share_b
    )

    # Boundary: empty withdrawals and 0 / full user shares are allowed.
    assert build_minipool_multicall_specs(()) == []
    empty_dec = decode_minipool_multicall_results((), ())
    assert empty_dec["minipools"] == []
    assert empty_dec["total_minipool_user_share_wei"] == 0

    boundary_w = ((_addr(0x10), 100), (_addr(0x20), 200))
    boundary_dec = decode_minipool_multicall_results(
        boundary_w,
        [(True, _word(1)), (True, _word(0)), (True, _word(1)), (True, _word(200))],
    )
    assert boundary_dec["total_minipool_user_share_wei"] == 200


@pytest.mark.parametrize(
    ("withdrawals", "raw_results"),
    [
        # Wrong length
        (((_addr(0x1), 100),), [(True, _word(0))]),
        # getMinipoolExists reverted
        (((_addr(0x1), 100),), [(False, b""), (True, _word(0))]),
        # getMinipoolExists wrong byte length
        (((_addr(0x1), 100),), [(True, b"\x01"), (True, _word(0))]),
        # getMinipoolExists non-canonical bool (2)
        (((_addr(0x1), 100),), [(True, _word(2)), (True, _word(50))]),
        # getMinipoolExists non-canonical bool (high bit set)
        (((_addr(0x1), 100),), [(True, _word((1 << 255) | 1)), (True, _word(50))]),
        # Verified minipool calculateUserShare reverted
        (((_addr(0x1), 100),), [(True, _word(1)), (False, b"")]),
        # Verified minipool calculateUserShare wrong byte length
        (((_addr(0x1), 100),), [(True, _word(1)), (True, b"\x00" * 31)]),
        # Verified minipool calculateUserShare > withdrawal_wei (overflow!)
        (((_addr(0x1), 100),), [(True, _word(1)), (True, _word(101))]),
        # Non-bool success flag
        (((_addr(0x1), 100),), [(1, _word(0)), (True, _word(0))]),
    ],
)
def test_decode_minipool_multicall_results_fails_closed(
    withdrawals: tuple[tuple[str, int], ...],
    raw_results: list[tuple[bool, bytes]],
) -> None:
    with pytest.raises(ValueError):
        decode_minipool_multicall_results(withdrawals, raw_results)


# --------------------------------------------------------------------------- row evaluator


def test_evaluate_minipool_oracle_rows_hits_fractions_and_static_comparison() -> None:
    empty = evaluate_minipool_oracle_rows([])
    assert empty["transactions"] == 0
    assert empty["floor"]["exact_hit_rate_bps"] is None
    assert empty["floor"]["median_nearest_quantity_gap"] is None
    assert empty["counts_toward_direct_5bps_gate"] is False
    assert empty["execution_eligible"] is False
    assert empty["release_permitted"] is False
    assert empty["promotion_evaluated"] is False

    # 1. Missing parent row (block 100)
    # 2. Exact floor hit on real 0xaef55f5c (block 101)
    # 3. Shared parent balance (second burn in block 101)
    # 4. Exact deposits-only floor hit (block 102; floor is +1 wei -> within_1_wei=True)
    # 5. Exact upper hit (block 103; C=11, R=1.3e18 -> floor=8, upper=9, burned=9)
    # 6. 1-wei miss below floor (block 104; burned = floor - 1)
    shares_aef = [share for _, _, share in REAL_AEF55F5C_MINIPOOLS]
    rows: list[dict[str, Any]] = [
        {
            "tx_hash": _hash32(1),
            "block_number": 100,
            "tx_index": 0,
            "tx_reth_burned_wei": str(5 * 10**15),  # hits standard_19 & natural_32
            "parent_collateral_wei": None,
            "parent_exchange_rate_wad": None,
            "parent_minipool_user_shares_wei": None,
        },
        {
            "tx_hash": REAL_AEF55F5C_TX,
            "block_number": 101,
            "tx_index": 6,
            "tx_reth_burned_wei": REAL_AEF55F5C_RETH_BURNED_WEI,
            "parent_collateral_wei": REAL_AEF55F5C_PARENT_COLLATERAL_WEI,
            "parent_exchange_rate_wad": REAL_AEF55F5C_PARENT_RATE_WAD,
            "parent_minipool_user_shares_wei": shares_aef,
        },
        {
            "tx_hash": _hash32(2),
            "block_number": 101,
            "tx_index": 9,
            "tx_reth_burned_wei": str(6 * 10**15),  # hits natural_32 only
            "parent_collateral_wei": str(REAL_AEF55F5C_PARENT_COLLATERAL_WEI),
            "parent_exchange_rate_wad": str(REAL_AEF55F5C_PARENT_RATE_WAD),
            "parent_minipool_user_shares_wei": [str(s) for s in shares_aef],
        },
        {
            "tx_hash": _hash32(3),
            "block_number": 102,
            "tx_index": 1,
            "tx_reth_burned_wei": 6_377_646_606_864_258,
            "parent_collateral_wei": 1,
            "parent_exchange_rate_wad": 1_178_627_113_708_307_255,
            "parent_minipool_user_shares_wei": [7_516_867_212_500_000],
        },
        {
            "tx_hash": _hash32(4),
            "block_number": 103,
            "tx_index": 0,
            "tx_reth_burned_wei": 9,
            "parent_collateral_wei": 5,
            "parent_exchange_rate_wad": 13 * 10**17,
            "parent_minipool_user_shares_wei": [6],
        },
        {
            "tx_hash": _hash32(5),
            "block_number": 104,
            "tx_index": 0,
            "tx_reth_burned_wei": 999,
            "parent_collateral_wei": 1_000,
            "parent_exchange_rate_wad": WAD,
            "parent_minipool_user_shares_wei": [],
        },
    ]

    ev = evaluate_minipool_oracle_rows(rows, static_sizes_wei=(9, 999))
    assert ev["transactions"] == 6
    assert ev["compared_parent_transactions"] == 4
    assert ev["missing_parent_transactions"] == 1
    assert ev["shared_balance_transactions"] == 1
    assert ev["floor"]["exact_hits"] == 1
    assert ev["upper"]["exact_hits"] == 1
    assert ev["deposits_only_floor"]["exact_hits"] == 1
    assert ev["any_candidate"]["exact_hits"] == 3
    assert ev["any_candidate"]["exact_hit_rate_bps"] == 7_500
    assert ev["any_candidate"]["within_1_wei_hits"] == 4
    assert ev["any_candidate"]["within_1_wei_rate_bps"] == 10_000
    # 4 compared gaps for any_candidate: [0, 0, 0, 1/999] -> exact median = 0/1
    assert ev["any_candidate"]["median_nearest_quantity_gap"] == {"numerator": 0, "denominator": 1}
    assert ev["standard_19"]["exact_hits"] == 1
    assert ev["natural_32"]["exact_hits"] == 2
    assert ev["static"]["exact_hits"] == 2
    # Check exact Fraction median for floor across 4 compared rows:
    # row1 (aef55f5c): 0; row3 (dep_only): 1/6377646606864258; row4: 1/9; row5: 1/999
    expected_floor_median = (Fraction(1, 6_377_646_606_864_258) + Fraction(1, 999)) / 2
    assert ev["floor"]["median_nearest_quantity_gap"] == {
        "numerator": expected_floor_median.numerator,
        "denominator": expected_floor_median.denominator,
    }


def test_evaluate_minipool_oracle_rows_rejects_invalid_ordering_and_conflicts() -> None:
    base = {
        "tx_hash": _hash32(10),
        "block_number": 200,
        "tx_index": 2,
        "tx_reth_burned_wei": 100,
        "parent_collateral_wei": 50,
        "parent_exchange_rate_wad": WAD,
        "parent_minipool_user_shares_wei": [50],
    }
    # Duplicate tx_hash
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows([base, base | {"block_number": 201}])
    # Out-of-order blocks
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows([base, base | {"tx_hash": _hash32(11), "block_number": 199}])
    # Non-increasing tx_index in same block
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows([base, base | {"tx_hash": _hash32(11), "tx_index": 2}])
    # Conflicting parent state in same block
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows(
            [base, base | {"tx_hash": _hash32(11), "tx_index": 3, "parent_collateral_wei": 51}]
        )
    # Partial parent fields
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows([base | {"parent_collateral_wei": None}])
    # Float amount rejected
    with pytest.raises(ValueError):
        evaluate_minipool_oracle_rows([base | {"tx_reth_burned_wei": 1.5}])
    # Zero parent ETH with per-row static_sizes_wei scores cleanly with empty candidates
    zero_ev = evaluate_minipool_oracle_rows(
        [
            {
                "tx_hash": _hash32(12),
                "block_number": 205,
                "tx_reth_burned_wei": 500,
                "parent_collateral_wei": 0,
                "parent_exchange_rate_wad": WAD,
                "parent_minipool_user_shares_wei": [],
                "static_sizes_wei": (100, 500),
            }
        ]
    )
    assert zero_ev["comparisons"][0]["candidate_sizes_wei"] == []
    assert zero_ev["comparisons"][0]["any_candidate"]["nearest_reth_wei"] is None
    assert zero_ev["comparisons"][0]["any_candidate"]["exact"] is False
    assert zero_ev["static"]["exact_hits"] == 1


# --------------------------------------------------------------------------- CLI E2E + security


def _write_rpc_pair(
    root: Path,
    entries: list[dict[str, Any]],
    method: str,
    params: list[Any],
    result: Any,
    *,
    status_code: int = 200,
) -> int:
    ident = len(entries) + 1
    req_rel = f"rpc/{ident:03d}-{method}.request"
    resp_rel = f"rpc/{ident:03d}-{method}.response"
    req_bytes = canonical_json({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
    resp_bytes = canonical_json({"jsonrpc": "2.0", "id": ident, "result": result})
    (root / req_rel).write_bytes(req_bytes)
    (root / resp_rel).write_bytes(resp_bytes)
    entries.append(
        {
            "id": ident,
            "method": method,
            "status_code": status_code,
            "request_path": req_rel,
            "response_path": resp_rel,
            "request_sha256": sha256_hex(req_bytes),
            "response_sha256": sha256_hex(resp_bytes),
        }
    )
    return ident


def _burn_log_entry(
    *,
    block_number: int,
    block_hash: str,
    tx_hash: str,
    tx_index: int,
    log_index: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    timestamp: int,
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_topic(burner)],
        "data": "0x" + (_word(reth_wei) + _word(eth_wei) + _word(timestamp)).hex(),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _deposit_log_entry(
    *,
    block_number: int,
    block_hash: str,
    tx_hash: str,
    tx_index: int,
    log_index: int,
    sender: str,
    amount_wei: int,
    timestamp: int,
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [ETHER_DEPOSITED_TOPIC0, _addr_topic(sender)],
        "data": "0x" + (_word(amount_wei) + _word(timestamp)).hex(),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _build_synthetic_shadow_session(
    session_dir: Path,
    *,
    include_minipool_multicall: bool,
    corrupt_minipool_share_result: tuple[bool, bytes] | None = None,
    partial_minipool_subcalls: bool = False,
) -> Path:
    """Build a verified 3-block shadow session with both 57/80 (0xaef55f5c) and 129/200 burns."""
    (session_dir / "rpc").mkdir(parents=True)
    entries: list[dict[str, Any]] = []
    _write_rpc_pair(session_dir, entries, "eth_chainId", [], "0x1")

    non_mp_addr = _addr(0x0000_0000_0000_DEAD)
    burner = _addr(0xBEEF)
    rate_wad = REAL_AEF55F5C_PARENT_RATE_WAD
    col_b1 = REAL_AEF55F5C_PARENT_COLLATERAL_WEI
    col_b2 = 1_000_000_000_000_000  # 0.001 ETH
    burn_b3_eth = col_b2 + REAL_MINIPOOL_14PCT_USER_SHARE_WEI
    burn_b3_reth = (burn_b3_eth * WAD) // rate_wad

    tx_b2 = REAL_AEF55F5C_TX
    tx_b3 = _hash32(0x3333)

    b1_hash = _hash32(0xB1)
    b2_hash = _hash32(0xB2)
    b3_hash = _hash32(0xB3)
    b0_hash = _hash32(0xB0)

    # Block 26722815 (parent of 0xaef55f5c): 6 LEB8 5% minipools + 1 non-minipool withdrawal
    w_b1 = [
        {
            "index": hex(100 + i),
            "validatorIndex": hex(200 + i),
            "address": addr,
            "amount": hex(w_wei // GWEI),
        }
        for i, (addr, w_wei, _) in enumerate(REAL_AEF55F5C_MINIPOOLS)
    ] + [
        {
            "index": "0x200",
            "validatorIndex": "0x300",
            "address": non_mp_addr,
            "amount": hex(25_000_000),
        }
    ]
    # Block 26722816 (parent of block 3): real 14% minipool 0x43008b51...
    w_b2 = [
        {
            "index": "0x301",
            "validatorIndex": "0x401",
            "address": REAL_MINIPOOL_14PCT,
            "amount": hex(REAL_MINIPOOL_14PCT_WITHDRAWAL_GWEI),
        }
    ]
    # Block 26722817: no withdrawals
    w_b3: list[dict[str, str]] = []

    mp_shares_b1 = {addr: share for addr, _, share in REAL_AEF55F5C_MINIPOOLS}
    mp_shares_b2 = {REAL_MINIPOOL_14PCT: REAL_MINIPOOL_14PCT_USER_SHARE_WEI}

    block_specs = [
        (26_722_815, b1_hash, b0_hash, 1_700_000_000, col_b1, w_b1, mp_shares_b1, None),
        (
            26_722_816,
            b2_hash,
            b1_hash,
            1_700_000_012,
            col_b2,
            w_b2,
            mp_shares_b2,
            (
                tx_b2,
                6,
                REAL_AEF55F5C_RETH_BURNED_WEI,
                REAL_AEF55F5C_ETH_REDEEMED_WEI,
                REAL_AEF55F5C_MINIPOOLS,
            ),
        ),
        (
            26_722_817,
            b3_hash,
            b2_hash,
            1_700_000_024,
            0,
            w_b3,
            {},
            (
                tx_b3,
                2,
                burn_b3_reth,
                burn_b3_eth,
                (
                    (
                        REAL_MINIPOOL_14PCT,
                        REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI,
                        REAL_MINIPOOL_14PCT_USER_SHARE_WEI,
                    ),
                ),
            ),
        ),
    ]

    report_blocks: list[dict[str, Any]] = []
    total_burns = 0
    for (
        block_num,
        block_hash,
        parent_hash,
        ts,
        collateral,
        withdrawals,
        mp_map,
        burn_spec,
    ) in block_specs:
        header = {
            "number": hex(block_num),
            "hash": block_hash,
            "parentHash": parent_hash,
            "timestamp": hex(ts),
            "baseFeePerGas": hex(100_000_000),
            "transactions": [burn_spec[0]] if burn_spec is not None else [],
            "withdrawals": withdrawals,
        }
        header_id = _write_rpc_pair(
            session_dir, entries, "eth_getBlockByNumber", ["latest", False], header
        )

        # Build Multicall3 state subcalls (core 3 + optional minipool subcalls).
        subcalls: list[tuple[str, bool, bytes]] = [
            (MULTICALL3_ADDRESS, False, shadow.SEL_GET_BLOCK_NUMBER),
            (RETH_TOKEN, False, shadow.SEL_GET_EXCHANGE_RATE),
            (RETH_TOKEN, False, shadow.SEL_GET_TOTAL_COLLATERAL),
        ]
        results: list[tuple[bool, bytes]] = [
            (True, _word(block_num)),
            (True, _word(rate_wad)),
            (True, _word(collateral)),
        ]
        extracted_w = extract_block_withdrawals_wei(header)
        if include_minipool_multicall and extracted_w:
            mp_subcalls = list(minipool_multicall_subcalls(extracted_w))
            if partial_minipool_subcalls and block_num == 26_722_815:
                mp_subcalls = mp_subcalls[:2]
                subcalls.extend(mp_subcalls)
                results.extend([(True, _word(1)), (True, _word(1))])
            else:
                subcalls.extend(mp_subcalls)
                for w_addr, _w_wei in extracted_w:
                    if w_addr in mp_map:
                        results.append((True, _word(1)))
                        if (
                            corrupt_minipool_share_result is not None
                            and block_num == 26_722_816
                            and w_addr == REAL_MINIPOOL_14PCT
                        ):
                            results.append(corrupt_minipool_share_result)
                        else:
                            results.append((True, _word(mp_map[w_addr])))
                    else:
                        results.append((True, _word(0)))
                        results.append((False, b""))

        state_id = _write_rpc_pair(
            session_dir,
            entries,
            "eth_call",
            [
                {"to": MULTICALL3_ADDRESS, "data": shadow.encode_aggregate3(subcalls)},
                {"blockHash": block_hash, "requireCanonical": True},
            ],
            "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex(),
        )

        burn_logs: list[dict[str, Any]] = []
        burn_comparisons: list[dict[str, Any]] = []
        if burn_spec is not None:
            tx_h, tx_i, reth_b, eth_b, dep_specs = burn_spec
            burn_log_idx = len(dep_specs) + 1
            b_log = _burn_log_entry(
                block_number=block_num,
                block_hash=block_hash,
                tx_hash=tx_h,
                tx_index=tx_i,
                log_index=burn_log_idx,
                burner=burner,
                reth_wei=reth_b,
                eth_wei=eth_b,
                timestamp=ts,
            )
            burn_logs.append(b_log)
            burn_comparisons.append(
                {
                    "block_number": block_num,
                    "tx_hash": tx_h,
                    "tx_index": tx_i,
                    "log_index": burn_log_idx,
                    "actual_burner": burner,
                    "reth_wei": str(reth_b),
                    "eth_wei": str(eth_b),
                }
            )
            total_burns += 1

        logs_id = _write_rpc_pair(
            session_dir,
            entries,
            "eth_getLogs",
            [
                {
                    "address": RETH_TOKEN,
                    "topics": [TOKENS_BURNED_TOPIC0],
                    "blockHash": block_hash,
                }
            ],
            burn_logs,
        )

        if burn_spec is not None:
            tx_h, tx_i, _reth_b, _eth_b, dep_specs = burn_spec
            rcpt_logs = [
                _deposit_log_entry(
                    block_number=block_num,
                    block_hash=block_hash,
                    tx_hash=tx_h,
                    tx_index=tx_i,
                    log_index=i,
                    sender=sender,
                    amount_wei=share_wei,
                    timestamp=ts,
                )
                for i, (sender, _w_wei, share_wei) in enumerate(dep_specs)
            ] + burn_logs
            receipt = {
                "transactionHash": tx_h,
                "transactionIndex": hex(tx_i),
                "blockNumber": hex(block_num),
                "blockHash": block_hash,
                "status": "0x1",
                "logs": rcpt_logs,
            }
            _write_rpc_pair(
                session_dir,
                entries,
                "eth_getTransactionReceipt",
                [tx_h],
                receipt,
            )

        report_blocks.append(
            {
                "block_number": block_num,
                "block_hash": block_hash,
                "timestamp": ts,
                "base_fee_wei": "100000000",
                "exchange_rate_wad": str(rate_wad),
                "reth_total_collateral_wei": str(collateral),
                "observed_burns_count": len(burn_comparisons),
                "burn_comparisons": burn_comparisons,
                "direct_quote_capture": {
                    "header_evidence_id": header_id,
                    "state_evidence_id": state_id,
                    "logs_evidence_id": logs_id,
                },
                "execution_eligible": False,
                "release_permitted": False,
            }
        )

    report = build_shadow_report(
        {
            "chain_id": 1,
            "source": "https://eth.drpc.org",
            "source_alias": "drpc",
            "started_at": "2026-12-28T00:00:00Z",
            "retrieved_at": "2026-12-28T00:01:00Z",
            "requests_used": len(entries),
            "request_cap": 100,
            "fault": None,
            "stop_reason": "completed",
            "config": {"capture_burn_receipts": True},
            "summary": {
                "blocks_observed": len(report_blocks),
                "burns_observed": total_burns,
            },
            "blocks": report_blocks,
            "evidence": entries,
        }
    )
    shadow_path = session_dir / "shadow_report.json"
    shadow_path.write_bytes(canonical_json(report))
    return shadow_path


def test_cli_onchain_multicall_verified_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shadow_path = _build_synthetic_shadow_session(
        tmp_path / "onchain_session",
        include_minipool_multicall=True,
    )
    out_path = tmp_path / "onchain_backtest.json"
    code = cli.main(["--shadow", str(shadow_path), "--out", str(out_path)])
    assert code == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["schema"] == "oasis.reth-minipool-oracle-backtest.v1"
    assert stdout_summary["share_source"] == "onchain_multicall_verified"
    assert stdout_summary["strictly_causal_onchain_verified"] is True
    assert stdout_summary["floor_exact_hits"] == 2
    assert stdout_summary["any_candidate_exact_hits"] == 2
    assert stdout_summary["standard_19_exact_hits"] == 0
    assert stdout_summary["natural_32_exact_hits"] == 0
    assert stdout_summary["requests_used"] == 0

    report = json.loads(out_path.read_bytes())
    assert report["schema"] == "oasis.reth-minipool-oracle-backtest.v1"
    assert report["share_source"] == "onchain_multicall_verified"
    assert report["strictly_causal_onchain_verified"] is True
    assert report["requests_used"] == 0
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))
    assert report["evaluation"]["floor"]["exact_hits"] == 2
    assert report["evaluation"]["comparisons"][0]["tx_hash"] == REAL_AEF55F5C_TX
    assert report["evaluation"]["comparisons"][0]["floor"]["exact"] is True
    assert report["evaluation"]["comparisons"][0]["share_source"] == "onchain_multicall_verified"


def test_cli_offline_protocol_formula_diagnostic_end_to_end(tmp_path: Path) -> None:
    shadow_path = _build_synthetic_shadow_session(
        tmp_path / "legacy_session",
        include_minipool_multicall=False,
    )
    out_path = tmp_path / "legacy_backtest.json"
    code = cli.main(["--shadow", str(shadow_path), "--out", str(out_path)])
    assert code == 0

    report = json.loads(out_path.read_bytes())
    assert report["share_source"] == "offline_protocol_formula_diagnostic"
    assert report["strictly_causal_onchain_verified"] is False
    assert report["parent_withdrawal_deposit_coverage"]["matched_by_ratio"] == {
        "129/200": 1,
        "57/80": 6,
    }
    assert report["parent_withdrawal_deposit_coverage"]["matched_parent_withdrawal_deposits"] == 7
    assert report["evaluation"]["floor"]["exact_hits"] == 2
    assert report["evaluation"]["any_candidate"]["exact_hits"] == 2
    assert report["evaluation"]["standard_19"]["exact_hits"] == 0
    assert report["evaluation"]["natural_32"]["exact_hits"] == 0


def test_cli_refuses_overwrite_and_symlinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shadow_path = _build_synthetic_shadow_session(
        tmp_path / "session",
        include_minipool_multicall=True,
    )

    # 1. Existing regular file at --out refused without modifying it.
    existing = tmp_path / "existing.json"
    existing.write_text("keep-me")
    assert cli.main(["--shadow", str(shadow_path), "--out", str(existing)]) == 2
    assert existing.read_text() == "keep-me"
    assert "refused:" in capsys.readouterr().err

    # 2. Dangling symlink at --out refused.
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "never_created.json")
    assert cli.main(["--shadow", str(shadow_path), "--out", str(dangling)]) == 2
    assert not (tmp_path / "never_created.json").exists()

    # 3. Symlinked --out parent directory refused.
    real_dir = tmp_path / "real_out_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_out_dir"
    link_dir.symlink_to(real_dir)
    assert cli.main(["--shadow", str(shadow_path), "--out", str(link_dir / "out.json")]) == 2
    assert not (real_dir / "out.json").exists()

    # 4. Symlinked --shadow refused.
    shadow_link = tmp_path / "shadow_link.json"
    shadow_link.symlink_to(shadow_path)
    assert cli.main(["--shadow", str(shadow_link), "--out", str(tmp_path / "out_s.json")]) == 2
    assert not (tmp_path / "out_s.json").exists()


def test_cli_refuses_tampered_rpc_unaccounted_files_and_bad_multicall(tmp_path: Path) -> None:
    # 1. Tampered RPC response byte fails digest verification.
    s1 = _build_synthetic_shadow_session(tmp_path / "tamper_rpc", include_minipool_multicall=False)
    target_resp = s1.parent / "rpc" / "002-eth_getBlockByNumber.response"
    target_resp.write_bytes(target_resp.read_bytes() + b" ")
    assert cli.main(["--shadow", str(s1), "--out", str(tmp_path / "o1.json")]) == 2
    assert not (tmp_path / "o1.json").exists()

    # 2. Extra unaccounted file inside rpc/ fails closed.
    s2 = _build_synthetic_shadow_session(tmp_path / "extra_rpc", include_minipool_multicall=False)
    (s2.parent / "rpc" / "999-extra.response").write_bytes(b"{}")
    assert cli.main(["--shadow", str(s2), "--out", str(tmp_path / "o2.json")]) == 2

    # 3. Tampered shadow_report.json (modified collateral even if unsealed, or resealed vs RPC).
    s3 = _build_synthetic_shadow_session(tmp_path / "tamper_rep", include_minipool_multicall=False)
    rep = json.loads(s3.read_bytes())
    altered = deepcopy(rep)
    altered["blocks"][0]["reth_total_collateral_wei"] = "1"
    s3.write_bytes(canonical_json(build_shadow_report(altered)))
    assert cli.main(["--shadow", str(s3), "--out", str(tmp_path / "o3.json")]) == 2

    # 4. Verified minipool calculateUserShare revert in retained Multicall3 fails closed
    #    (never silently falls back to offline diagnostic!).
    s4 = _build_synthetic_shadow_session(
        tmp_path / "bad_share_revert",
        include_minipool_multicall=True,
        corrupt_minipool_share_result=(False, b""),
    )
    assert cli.main(["--shadow", str(s4), "--out", str(tmp_path / "o4.json")]) == 2

    # 5. Verified minipool calculateUserShare returning > withdrawal_wei fails closed.
    s5 = _build_synthetic_shadow_session(
        tmp_path / "bad_share_overflow",
        include_minipool_multicall=True,
        corrupt_minipool_share_result=(True, _word(REAL_MINIPOOL_14PCT_WITHDRAWAL_WEI + 1)),
    )
    assert cli.main(["--shadow", str(s5), "--out", str(tmp_path / "o5.json")]) == 2

    # 6. Partial/mismatched minipool Multicall3 subcalls fail closed.
    s6 = _build_synthetic_shadow_session(
        tmp_path / "partial_mc",
        include_minipool_multicall=True,
        partial_minipool_subcalls=True,
    )
    assert cli.main(["--shadow", str(s6), "--out", str(tmp_path / "o6.json")]) == 2

    # 7. Burn logs filter tampered to query wrong blockHash fails closed.
    s7 = _build_synthetic_shadow_session(
        tmp_path / "bad_logs_filter", include_minipool_multicall=True
    )
    rep7 = json.loads(s7.read_bytes())
    logs_id_b2 = rep7["blocks"][1]["direct_quote_capture"]["logs_evidence_id"]
    logs_ev = rep7["evidence"][logs_id_b2 - 1]
    req_path = s7.parent / logs_ev["request_path"]
    bad_req = json.loads(req_path.read_bytes())
    bad_req["params"][0]["blockHash"] = _hash32(0xDEAD)
    bad_req_bytes = canonical_json(bad_req)
    req_path.write_bytes(bad_req_bytes)
    logs_ev["request_sha256"] = sha256_hex(bad_req_bytes)
    s7.write_bytes(canonical_json(build_shadow_report(rep7)))
    assert cli.main(["--shadow", str(s7), "--out", str(tmp_path / "o7.json")]) == 2


# --------------------------------------------------------------------------- haircuts & tolerance


# Real Wave 28 mainnet 120-blk capture (blocks 26,732,897 and 26,732,898).
WAVE28_B897_TX = _hash32(0x349746D2_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000)
WAVE28_B897_PARENT_COLLATERAL_WEI = 1
WAVE28_B897_RATE_WAD = 1_178_695_060_636_081_627
WAVE28_B897_MINIPOOL_SHARE_WEI = 4_621_100_437_500_000
WAVE28_B897_ACTUAL_BURN_WEI = 3_916_601_828_075_558
WAVE28_B897_PRED_DEP_FLOOR_WEI = 3_920_522_442_001_434
WAVE28_B897_PRED_FLOOR_WEI = 3_920_522_442_001_435

WAVE28_B898_TX = _hash32(0xC3A095D6_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000_0000)
WAVE28_B898_PARENT_COLLATERAL_WEI = 4_621_208_269_094
WAVE28_B898_RATE_WAD = 1_178_695_060_636_081_627
WAVE28_B898_MINIPOOL_SHARE_WEI = 4_616_930_175_000_000
WAVE28_B898_ACTUAL_BURN_WEI = 3_916_983_996_922_061
WAVE28_B898_PRED_DEP_FLOOR_WEI = 3_916_984_408_595_449


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def test_haircut_default_empty_is_byte_identical_to_wave27_28() -> None:
    shares = [share for _, _, share in REAL_AEF55F5C_MINIPOOLS]
    pred_default = predict_parent_block_burn_quantities(
        parent_collateral_wei=REAL_AEF55F5C_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=REAL_AEF55F5C_PARENT_RATE_WAD,
        minipool_user_shares_wei=shares,
    )
    pred_explicit_empty = predict_parent_block_burn_quantities(
        parent_collateral_wei=REAL_AEF55F5C_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=REAL_AEF55F5C_PARENT_RATE_WAD,
        minipool_user_shares_wei=shares,
        haircut_bps_candidates=(),
    )
    assert pred_default == pred_explicit_empty
    assert "haircut_bps_candidates" not in pred_default
    assert "haircut_candidates_wei" not in pred_default

    # Reconstruct exact Wave 27/28 canonical body independently to prove byte-identical sha256.
    wave27_body = {
        "schema": MINIPOOL_ORACLE_SCHEMA,
        "parent_collateral_wei": REAL_AEF55F5C_PARENT_COLLATERAL_WEI,
        "parent_exchange_rate_wad": REAL_AEF55F5C_PARENT_RATE_WAD,
        "minipool_count": len(shares),
        "total_minipool_user_share_wei": sum(shares),
        "total_eth_wei": REAL_AEF55F5C_PARENT_COLLATERAL_WEI + sum(shares),
        "predicted_reth_floor_wei": 38_413_411_535_439_835,
        "predicted_reth_upper_wei": 38_413_411_535_439_836,
        "predicted_deposits_only_floor_wei": 38_344_904_857_402_534,
        "candidate_sizes_wei": (
            38_344_904_857_402_534,
            38_413_411_535_439_835,
            38_413_411_535_439_836,
        ),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    assert pred_default["prediction_sha256"] == sha256_hex(canonical_json(wave27_body))
    _assert_no_floats(pred_default)


def test_haircut_validation_and_cli_parsing_fail_closed() -> None:
    assert validate_haircut_bps_candidates(()) == ()
    assert validate_haircut_bps_candidates([MIN_HAIRCUT_BPS, MAX_HAIRCUT_BPS]) == (1, 500)
    assert validate_haircut_bps_candidates((25, 10)) == (10, 25)
    assert parse_haircut_bps_candidates("") == ()
    assert parse_haircut_bps_candidates("10") == (10,)
    assert parse_haircut_bps_candidates("25,10") == (10, 25)
    assert parse_haircut_bps_candidates("1,500") == (1, 500)

    bad_sequences: list[Any] = [
        (0,),
        (-1,),
        (501,),
        (True,),
        (False,),
        (10.0,),
        ("10",),
        (10, 10),
        (25, 10, 25),
        "10",
        b"10",
        10,
        None,
    ]
    for bad in bad_sequences:
        with pytest.raises(ValueError):
            validate_haircut_bps_candidates(bad)
        with pytest.raises(ValueError):
            predict_parent_block_burn_quantities(
                parent_collateral_wei=1,
                parent_exchange_rate_wad=WAD,
                minipool_user_shares_wei=[10**16],
                haircut_bps_candidates=bad,
            )

    bad_cli_strings: list[Any] = [
        "0",
        "-10",
        "501",
        "10,10",
        "10, 25",
        " 10",
        "10,",
        ",10",
        "010",
        "10.0",
        "abc",
        " ",
        10,
        None,
    ]
    for bad_raw in bad_cli_strings:
        with pytest.raises(ValueError):
            parse_haircut_bps_candidates(bad_raw)


def test_wave28_mainnet_haircut_candidates_and_tolerance_bands() -> None:
    pred_no_hc = predict_parent_block_burn_quantities(
        parent_collateral_wei=WAVE28_B897_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=WAVE28_B897_RATE_WAD,
        minipool_user_shares_wei=[WAVE28_B897_MINIPOOL_SHARE_WEI],
    )
    assert pred_no_hc["predicted_reth_floor_wei"] == WAVE28_B897_PRED_FLOOR_WEI
    assert pred_no_hc["predicted_deposits_only_floor_wei"] == WAVE28_B897_PRED_DEP_FLOOR_WEI

    pred_hc_10 = predict_parent_block_burn_quantities(
        parent_collateral_wei=WAVE28_B897_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=WAVE28_B897_RATE_WAD,
        minipool_user_shares_wei=[WAVE28_B897_MINIPOOL_SHARE_WEI],
        haircut_bps_candidates=(10,),
    )
    expected_floor_hc = (WAVE28_B897_PRED_FLOOR_WEI * (BPS_DENOMINATOR - 10)) // BPS_DENOMINATOR
    expected_dep_hc = (
        pred_no_hc["predicted_deposits_only_floor_wei"] * (BPS_DENOMINATOR - 10)
    ) // BPS_DENOMINATOR
    assert pred_hc_10["haircut_bps_candidates"] == [10]
    assert pred_hc_10["haircut_candidates_wei"] == sorted({expected_floor_hc, expected_dep_hc})
    assert expected_floor_hc in pred_hc_10["candidate_sizes_wei"]
    assert expected_dep_hc in pred_hc_10["candidate_sizes_wei"]
    assert pred_hc_10["prediction_sha256"] != pred_no_hc["prediction_sha256"]
    body_hc = {k: v for k, v in pred_hc_10.items() if k != "prediction_sha256"}
    assert pred_hc_10["prediction_sha256"] == sha256_hex(canonical_json(body_hc))

    # Order normalization produces identical prediction_sha256.
    p_ab = predict_parent_block_burn_quantities(
        parent_collateral_wei=WAVE28_B897_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=WAVE28_B897_RATE_WAD,
        minipool_user_shares_wei=[WAVE28_B897_MINIPOOL_SHARE_WEI],
        haircut_bps_candidates=(10, 25),
    )
    p_ba = predict_parent_block_burn_quantities(
        parent_collateral_wei=WAVE28_B897_PARENT_COLLATERAL_WEI,
        parent_exchange_rate_wad=WAVE28_B897_RATE_WAD,
        minipool_user_shares_wei=[WAVE28_B897_MINIPOOL_SHARE_WEI],
        haircut_bps_candidates=(25, 10),
    )
    assert p_ab == p_ba
    assert p_ab["haircut_bps_candidates"] == [10, 25]

    # Zero-ETH with haircut retains metadata cleanly with empty candidate lists.
    zero_hc = predict_parent_block_burn_quantities(
        parent_collateral_wei=0,
        parent_exchange_rate_wad=WAD,
        minipool_user_shares_wei=(),
        haircut_bps_candidates=(10,),
    )
    assert zero_hc["haircut_bps_candidates"] == [10]
    assert zero_hc["haircut_candidates_wei"] == []
    assert zero_hc["candidate_sizes_wei"] == ()

    # Evaluate both real Wave 28 blocks (26,732,897 and 26,732,898).
    wave28_rows: list[dict[str, Any]] = [
        {
            "tx_hash": WAVE28_B897_TX,
            "block_number": 26_732_897,
            "tx_index": 1,
            "tx_reth_burned_wei": WAVE28_B897_ACTUAL_BURN_WEI,
            "parent_collateral_wei": WAVE28_B897_PARENT_COLLATERAL_WEI,
            "parent_exchange_rate_wad": WAVE28_B897_RATE_WAD,
            "parent_minipool_user_shares_wei": [WAVE28_B897_MINIPOOL_SHARE_WEI],
        },
        {
            "tx_hash": WAVE28_B898_TX,
            "block_number": 26_732_898,
            "tx_index": 2,
            "tx_reth_burned_wei": WAVE28_B898_ACTUAL_BURN_WEI,
            "parent_collateral_wei": WAVE28_B898_PARENT_COLLATERAL_WEI,
            "parent_exchange_rate_wad": WAVE28_B898_RATE_WAD,
            "parent_minipool_user_shares_wei": [WAVE28_B898_MINIPOOL_SHARE_WEI],
        },
    ]

    # Without haircuts: block 897 is ~10.01 bps (within 15 bps, not within 1 bps);
    # block 898 is 0.00105 bps (within 1 bps and within 15 bps).
    ev_base = evaluate_minipool_oracle_rows(wave28_rows)
    assert "haircut_bps_candidates" not in ev_base
    assert ev_base["comparisons"][0]["any_candidate"]["within_1_bps"] is False
    assert ev_base["comparisons"][0]["any_candidate"]["within_15_bps"] is True
    assert ev_base["comparisons"][1]["any_candidate"]["within_1_bps"] is True
    assert ev_base["comparisons"][1]["any_candidate"]["within_15_bps"] is True
    assert (
        int(ev_base["comparisons"][1]["deposits_only_floor"]["nearest_reth_wei"])
        == WAVE28_B898_PRED_DEP_FLOOR_WEI
    )
    assert ev_base["any_candidate"]["within_1_bps_hits"] == 1
    assert ev_base["any_candidate"]["within_1_bps_rate_bps"] == 5_000
    assert ev_base["any_candidate"]["within_15_bps_hits"] == 2
    assert ev_base["any_candidate"]["within_15_bps_rate_bps"] == 10_000
    assert ev_base["standard_19"]["within_1_bps_hits"] == 0
    assert ev_base["standard_19"]["within_15_bps_hits"] == 0
    assert ev_base["natural_32"]["within_1_bps_hits"] == 0
    assert ev_base["natural_32"]["within_15_bps_hits"] == 0
    assert ev_base["comparison_vs_static"]["oracle_any_candidate_within_1_bps_hits"] == 1
    assert ev_base["comparison_vs_static"]["oracle_any_candidate_within_1_bps_rate_bps"] == 5_000
    assert ev_base["comparison_vs_static"]["oracle_any_candidate_within_15_bps_hits"] == 2
    assert ev_base["comparison_vs_static"]["oracle_any_candidate_within_15_bps_rate_bps"] == 10_000
    assert ev_base["comparison_vs_static"]["within_1_bps_lift_vs_standard_19_bps"] == 5_000
    assert ev_base["comparison_vs_static"]["within_1_bps_lift_vs_natural_32_bps"] == 5_000
    assert ev_base["comparison_vs_static"]["within_15_bps_lift_vs_standard_19_bps"] == 10_000
    assert ev_base["comparison_vs_static"]["within_15_bps_lift_vs_natural_32_bps"] == 10_000
    _assert_no_floats(ev_base)

    # With 10 bps safety haircut: 2/2 (10,000 bps) within 1 bps AND within 15 bps!
    ev_hc = evaluate_minipool_oracle_rows(wave28_rows, haircut_bps_candidates=(10,))
    assert ev_hc["haircut_bps_candidates"] == [10]
    assert ev_hc["comparisons"][0]["any_candidate"]["within_1_bps"] is True
    assert ev_hc["comparisons"][0]["any_candidate"]["within_15_bps"] is True
    assert ev_hc["comparisons"][1]["any_candidate"]["within_1_bps"] is True
    assert ev_hc["comparisons"][1]["any_candidate"]["within_15_bps"] is True
    assert ev_hc["any_candidate"]["within_1_bps_hits"] == 2
    assert ev_hc["any_candidate"]["within_1_bps_rate_bps"] == 10_000
    assert ev_hc["any_candidate"]["within_15_bps_hits"] == 2
    assert ev_hc["any_candidate"]["within_15_bps_rate_bps"] == 10_000
    assert ev_hc["comparison_vs_static"]["oracle_any_candidate_within_1_bps_hits"] == 2
    assert ev_hc["comparison_vs_static"]["oracle_any_candidate_within_1_bps_rate_bps"] == 10_000
    assert ev_hc["comparison_vs_static"]["within_1_bps_lift_vs_standard_19_bps"] == 10_000
    assert ev_hc["comparison_vs_static"]["within_1_bps_lift_vs_natural_32_bps"] == 10_000
    assert ev_hc["counts_toward_direct_5bps_gate"] is False
    assert ev_hc["execution_eligible"] is False
    assert ev_hc["release_permitted"] is False
    assert ev_hc["promotion_evaluated"] is False
    _assert_no_floats(ev_hc)


def test_tolerance_exact_integer_boundaries() -> None:
    # Actual = 10_000 wei, rate = WAD, parent_collateral = predicted size:
    # abs_diff=1 -> exact 1 bps (within_1_bps=True, within_15_bps=True)
    # abs_diff=2 -> 2 bps (within_1_bps=False, within_15_bps=True)
    # abs_diff=15 -> exact 15 bps (within_1_bps=False, within_15_bps=True)
    # abs_diff=16 -> 16 bps (within_1_bps=False, within_15_bps=False)
    rows = [
        {
            "tx_hash": _hash32(900 + idx),
            "block_number": 500 + idx,
            "tx_index": 0,
            "tx_reth_burned_wei": 10_000,
            "parent_collateral_wei": 10_000 + diff,
            "parent_exchange_rate_wad": WAD,
            "parent_minipool_user_shares_wei": [],
        }
        for idx, diff in enumerate((1, 2, 15, 16))
    ]
    ev = evaluate_minipool_oracle_rows(rows)
    flags_1 = [c["any_candidate"]["within_1_bps"] for c in ev["comparisons"]]
    flags_15 = [c["any_candidate"]["within_15_bps"] for c in ev["comparisons"]]
    assert flags_1 == [True, False, False, False]
    assert flags_15 == [True, True, True, False]
    assert ev["any_candidate"]["within_1_bps_hits"] == 1
    assert ev["any_candidate"]["within_1_bps_rate_bps"] == 2_500
    assert ev["any_candidate"]["within_15_bps_hits"] == 3
    assert ev["any_candidate"]["within_15_bps_rate_bps"] == 7_500
    _assert_no_floats(ev)


def _build_wave28_haircut_shadow_session(session_dir: Path) -> Path:
    """Build a verified 3-block shadow session matching real Wave 28 blocks 26,732,896..898."""
    (session_dir / "rpc").mkdir(parents=True)
    entries: list[dict[str, Any]] = []
    _write_rpc_pair(session_dir, entries, "eth_chainId", [], "0x1")

    mp_896 = _addr(0x7001)
    mp_897 = _addr(0x7002)
    burner = _addr(0xBEEF)
    rate_wad = WAVE28_B897_RATE_WAD

    w_896_gwei = 7_000_000  # 7e15 wei >= 4_621_100_437_500_000
    w_897_gwei = 7_000_000  # 7e15 wei >= 4_616_930_175_000_000
    eth_897 = (WAVE28_B897_ACTUAL_BURN_WEI * rate_wad) // WAD
    eth_898 = (WAVE28_B898_ACTUAL_BURN_WEI * rate_wad) // WAD

    specs = [
        (
            26_732_896,
            _hash32(0x896),
            _hash32(0x895),
            1_700_000_000,
            WAVE28_B897_PARENT_COLLATERAL_WEI,
            [
                {
                    "index": "0x1",
                    "validatorIndex": "0x1",
                    "address": mp_896,
                    "amount": hex(w_896_gwei),
                }
            ],
            {mp_896: WAVE28_B897_MINIPOOL_SHARE_WEI},
            None,
        ),
        (
            26_732_897,
            _hash32(0x897),
            _hash32(0x896),
            1_700_000_012,
            WAVE28_B898_PARENT_COLLATERAL_WEI,
            [
                {
                    "index": "0x2",
                    "validatorIndex": "0x2",
                    "address": mp_897,
                    "amount": hex(w_897_gwei),
                }
            ],
            {mp_897: WAVE28_B898_MINIPOOL_SHARE_WEI},
            (
                WAVE28_B897_TX,
                1,
                WAVE28_B897_ACTUAL_BURN_WEI,
                eth_897,
                mp_896,
                WAVE28_B897_MINIPOOL_SHARE_WEI,
            ),
        ),
        (
            26_732_898,
            _hash32(0x898),
            _hash32(0x897),
            1_700_000_024,
            0,
            [],
            {},
            (
                WAVE28_B898_TX,
                2,
                WAVE28_B898_ACTUAL_BURN_WEI,
                eth_898,
                mp_897,
                WAVE28_B898_MINIPOOL_SHARE_WEI,
            ),
        ),
    ]

    report_blocks: list[dict[str, Any]] = []
    total_burns = 0
    for block_num, block_hash, parent_hash, ts, collateral, withdrawals, mp_map, burn_spec in specs:
        header = {
            "number": hex(block_num),
            "hash": block_hash,
            "parentHash": parent_hash,
            "timestamp": hex(ts),
            "baseFeePerGas": hex(100_000_000),
            "transactions": [burn_spec[0]] if burn_spec is not None else [],
            "withdrawals": withdrawals,
        }
        header_id = _write_rpc_pair(
            session_dir, entries, "eth_getBlockByNumber", ["latest", False], header
        )
        subcalls: list[tuple[str, bool, bytes]] = [
            (MULTICALL3_ADDRESS, False, shadow.SEL_GET_BLOCK_NUMBER),
            (RETH_TOKEN, False, shadow.SEL_GET_EXCHANGE_RATE),
            (RETH_TOKEN, False, shadow.SEL_GET_TOTAL_COLLATERAL),
        ]
        results: list[tuple[bool, bytes]] = [
            (True, _word(block_num)),
            (True, _word(rate_wad)),
            (True, _word(collateral)),
        ]
        extracted_w = extract_block_withdrawals_wei(header)
        if extracted_w:
            subcalls.extend(minipool_multicall_subcalls(extracted_w))
            for w_addr, _ in extracted_w:
                results.append((True, _word(1)))
                results.append((True, _word(mp_map[w_addr])))
        state_id = _write_rpc_pair(
            session_dir,
            entries,
            "eth_call",
            [
                {"to": MULTICALL3_ADDRESS, "data": shadow.encode_aggregate3(subcalls)},
                {"blockHash": block_hash, "requireCanonical": True},
            ],
            "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex(),
        )
        burn_logs: list[dict[str, Any]] = []
        burn_comparisons: list[dict[str, Any]] = []
        if burn_spec is not None:
            tx_h, tx_i, reth_b, eth_b, dep_sender, dep_share = burn_spec
            b_log = _burn_log_entry(
                block_number=block_num,
                block_hash=block_hash,
                tx_hash=tx_h,
                tx_index=tx_i,
                log_index=2,
                burner=burner,
                reth_wei=reth_b,
                eth_wei=eth_b,
                timestamp=ts,
            )
            burn_logs.append(b_log)
            burn_comparisons.append(
                {
                    "block_number": block_num,
                    "tx_hash": tx_h,
                    "tx_index": tx_i,
                    "log_index": 2,
                    "actual_burner": burner,
                    "reth_wei": str(reth_b),
                    "eth_wei": str(eth_b),
                }
            )
            total_burns += 1
        logs_id = _write_rpc_pair(
            session_dir,
            entries,
            "eth_getLogs",
            [
                {
                    "address": RETH_TOKEN,
                    "topics": [TOKENS_BURNED_TOPIC0],
                    "blockHash": block_hash,
                }
            ],
            burn_logs,
        )
        if burn_spec is not None:
            tx_h, tx_i, _reth_b, _eth_b, dep_sender, dep_share = burn_spec
            rcpt = {
                "transactionHash": tx_h,
                "transactionIndex": hex(tx_i),
                "blockNumber": hex(block_num),
                "blockHash": block_hash,
                "status": "0x1",
                "logs": [
                    _deposit_log_entry(
                        block_number=block_num,
                        block_hash=block_hash,
                        tx_hash=tx_h,
                        tx_index=tx_i,
                        log_index=0,
                        sender=dep_sender,
                        amount_wei=dep_share,
                        timestamp=ts,
                    ),
                    *burn_logs,
                ],
            }
            _write_rpc_pair(session_dir, entries, "eth_getTransactionReceipt", [tx_h], rcpt)
        report_blocks.append(
            {
                "block_number": block_num,
                "block_hash": block_hash,
                "timestamp": ts,
                "base_fee_wei": "100000000",
                "exchange_rate_wad": str(rate_wad),
                "reth_total_collateral_wei": str(collateral),
                "observed_burns_count": len(burn_comparisons),
                "burn_comparisons": burn_comparisons,
                "direct_quote_capture": {
                    "header_evidence_id": header_id,
                    "state_evidence_id": state_id,
                    "logs_evidence_id": logs_id,
                },
                "execution_eligible": False,
                "release_permitted": False,
            }
        )

    report = build_shadow_report(
        {
            "chain_id": 1,
            "source": "https://eth.drpc.org",
            "source_alias": "drpc",
            "started_at": "2026-12-28T00:00:00Z",
            "retrieved_at": "2026-12-28T00:01:00Z",
            "requests_used": len(entries),
            "request_cap": 100,
            "fault": None,
            "stop_reason": "completed",
            "config": {"capture_burn_receipts": True},
            "summary": {"blocks_observed": len(report_blocks), "burns_observed": total_burns},
            "blocks": report_blocks,
            "evidence": entries,
        }
    )
    shadow_path = session_dir / "shadow_report.json"
    shadow_path.write_bytes(canonical_json(report))
    return shadow_path


def test_cli_haircut_bps_flag_and_rejections(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shadow_path = _build_wave28_haircut_shadow_session(tmp_path / "wave28_session")

    out_base = tmp_path / "base.json"
    assert cli.main(["--shadow", str(shadow_path), "--out", str(out_base)]) == 0
    stdout_base = json.loads(capsys.readouterr().out)
    assert "haircut_bps_candidates" not in stdout_base
    assert stdout_base["within_1_bps_hits"] == 1
    assert stdout_base["within_15_bps_hits"] == 2
    rep_base = json.loads(out_base.read_bytes())
    assert "haircut_bps_candidates" not in rep_base
    assert rep_base["evaluation"]["any_candidate"]["within_1_bps_hits"] == 1
    assert rep_base["evaluation"]["any_candidate"]["within_15_bps_hits"] == 2
    _assert_no_floats(rep_base)

    out_hc = tmp_path / "hc10_25.json"
    assert (
        cli.main(
            [
                "--shadow",
                str(shadow_path),
                "--haircut-bps",
                "25,10",
                "--out",
                str(out_hc),
            ]
        )
        == 0
    )
    stdout_hc = json.loads(capsys.readouterr().out)
    assert stdout_hc["haircut_bps_candidates"] == [10, 25]
    assert stdout_hc["within_1_bps_hits"] == 2
    assert stdout_hc["within_15_bps_hits"] == 2
    assert stdout_hc["requests_used"] == 0
    rep_hc = json.loads(out_hc.read_bytes())
    assert rep_hc["haircut_bps_candidates"] == [10, 25]
    assert rep_hc["evaluation"]["haircut_bps_candidates"] == [10, 25]
    assert rep_hc["evaluation"]["any_candidate"]["within_1_bps_hits"] == 2
    assert rep_hc["evaluation"]["any_candidate"]["within_1_bps_rate_bps"] == 10_000
    assert rep_hc["evaluation"]["any_candidate"]["within_15_bps_hits"] == 2
    assert rep_hc["evaluation"]["any_candidate"]["within_15_bps_rate_bps"] == 10_000
    assert rep_hc["counts_toward_direct_5bps_gate"] is False
    assert rep_hc["execution_eligible"] is False
    assert rep_hc["release_permitted"] is False
    assert rep_hc["promotion_evaluated"] is False
    body = {k: v for k, v in rep_hc.items() if k != "report_sha256"}
    assert rep_hc["report_sha256"] == sha256_hex(canonical_json(body))
    _assert_no_floats(rep_hc)

    # Invalid --haircut-bps values fail closed with exit code 2 without creating --out.
    for idx, bad_flag in enumerate(("0", "501", "10,10", "abc", "-5")):
        bad_out = tmp_path / f"bad_{idx}.json"
        assert (
            cli.main(
                [
                    "--shadow",
                    str(shadow_path),
                    "--haircut-bps",
                    bad_flag,
                    "--out",
                    str(bad_out),
                ]
            )
            == 2
        )
        assert not bad_out.exists()
