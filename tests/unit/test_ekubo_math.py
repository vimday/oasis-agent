"""Offline pure-integer unit tests for Ekubo EVM PoolState decoding and ETH/rETH pricing."""

import itertools
import math
from fractions import Fraction

import pytest
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_POOLS,
    EKUBO_SLOAD_SELECTOR,
    INT32_MAX,
    INT32_MIN,
    MANTISSA_MASK,
    Q64,
    Q128,
    Q256,
    UINT96_MAX,
    UINT128_MAX,
    WAD,
    EkuboPoolState,
    decode_ekubo_pool_state,
    ekubo_effective_cost_wad,
    ekubo_single_tick_eth_in_for_reth_out,
    ekubo_spot_eth_per_reth_wad,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
    encode_ekubo_sload_calldata,
)

# Real Ethereum Mainnet tx 0x582d7584... Ekubo ETH/rETH pool anchor state:
# sqrt_ratio_raw = 0x7b6b618e9cdf50d1826d63ac (bits=1, shift=34), tick=-148523,
# liquidity=3149251304998771085901.
ANCHOR_SQRT_RATIO_RAW = 38_196_471_971_014_548_047_673_516_972
ANCHOR_TICK = -148_523
ANCHOR_LIQUIDITY = 3_149_251_304_998_771_085_901
ANCHOR_FIXED_X128 = (ANCHOR_SQRT_RATIO_RAW & MANTISSA_MASK) << 34
ANCHOR_SPOT_WAD = 1_160_119_122_352_928_298
ANCHOR_EFFECTIVE_COST_WAD = 1_160_699_472_088_972_784


def _ceil_div(numerator: int, denominator: int) -> int:
    return -((-numerator) // denominator)


def test_canonical_ekubo_constants_and_sload_calldata() -> None:
    assert EKUBO_CORE == "0x00000000000014aa86c5d3c41765bb24e11bd701"
    assert EKUBO_ETH_RETH_VENUE == "ekubo_eth_reth_964a1828"
    assert EKUBO_ETH_RETH_FEE_U64 == 0x0020C49BA5E353F7
    assert EKUBO_ETH_RETH_FEE_U64 == 9_223_372_036_854_775
    assert keccak(b"sload()")[:4] == bytes.fromhex("380eb4e0")
    assert bytes.fromhex("380eb4e0") == EKUBO_SLOAD_SELECTOR
    assert EKUBO_POOLS == ((EKUBO_ETH_RETH_VENUE, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64),)

    # Prove EKUBO_ETH_RETH_POOL_ID == keccak256(abi.encode(address(0), rETH, poolConfig)).
    pool_config = (EKUBO_ETH_RETH_FEE_U64 << 32 | 0x800003E8).to_bytes(32, "big")
    derived_pool_id = (
        "0x"
        + keccak(
            abi_encode(
                ["address", "address", "bytes32"],
                ["0x" + "00" * 20, RETH_TOKEN, pool_config],
            )
        ).hex()
    )
    assert derived_pool_id == EKUBO_ETH_RETH_POOL_ID

    # ExposedStorage.sload() selector (0x380eb4e0) + pool_id (36 bytes total).
    calldata = encode_ekubo_sload_calldata(EKUBO_ETH_RETH_POOL_ID)
    assert len(calldata) == 36
    assert calldata[:4] == bytes.fromhex("380eb4e0")
    assert calldata[4:] == bytes.fromhex(EKUBO_ETH_RETH_POOL_ID[2:])
    # Case-insensitive pool_id normalization.
    assert encode_ekubo_sload_calldata("0x" + EKUBO_ETH_RETH_POOL_ID[2:].upper()) == calldata

    with pytest.raises(ValueError, match="pool_id"):
        encode_ekubo_sload_calldata("0x1234")
    with pytest.raises(ValueError, match="pool_id"):
        encode_ekubo_sload_calldata(EKUBO_ETH_RETH_POOL_ID[2:])


def test_mainnet_tx_582d7584_anchor_decode_and_pricing() -> None:
    """Anchor PoolState unpacking and ETH/rETH WAD pricing directly to mainnet tx 0x582d7584."""
    assert ANCHOR_SQRT_RATIO_RAW == 0x7B6B_618E_9CDF_50D1_826D_63AC
    assert (ANCHOR_SQRT_RATIO_RAW >> 94) == 1

    raw_word = encode_ekubo_pool_state_word(ANCHOR_SQRT_RATIO_RAW, ANCHOR_TICK, ANCHOR_LIQUIDITY)
    assert len(raw_word) == 32
    expected_word_int = (
        (ANCHOR_SQRT_RATIO_RAW << 160) | ((ANCHOR_TICK & 0xFFFFFFFF) << 128) | ANCHOR_LIQUIDITY
    )
    assert int.from_bytes(raw_word, "big") == expected_word_int

    state = decode_ekubo_pool_state(raw_word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)
    assert isinstance(state, EkuboPoolState)
    assert state.pool_id == EKUBO_ETH_RETH_POOL_ID
    assert state.sqrt_ratio_raw == ANCHOR_SQRT_RATIO_RAW
    assert state.fixed_sqrt_ratio_x128 == ANCHOR_FIXED_X128
    assert state.tick == ANCHOR_TICK
    assert state.liquidity == ANCHOR_LIQUIDITY
    assert state.fee_u64 == EKUBO_ETH_RETH_FEE_U64

    # Exact Fraction verification of ceiled spot and fee-inclusive effective cost.
    exact_spot = Fraction(Q256 * WAD, ANCHOR_FIXED_X128 * ANCHOR_FIXED_X128)
    exact_cost = exact_spot * Fraction(Q64, Q64 - EKUBO_ETH_RETH_FEE_U64)
    assert state.spot_eth_per_reth_wad == math.ceil(exact_spot) == ANCHOR_SPOT_WAD
    assert state.effective_cost_wad == math.ceil(exact_cost) == ANCHOR_EFFECTIVE_COST_WAD

    # Verify Ekubo tick consistency: token1/token0 = 1.000001^tick -> ETH/rETH = 1.000001^(-tick).
    # For tick = -148523, 1.000001**148522 < ETH/rETH <= 1.000001**148523.
    eth_per_reth_lower = Fraction(1_000_001, 1_000_000) ** (-ANCHOR_TICK - 1)
    eth_per_reth_upper = Fraction(1_000_001, 1_000_000) ** (-ANCHOR_TICK)
    actual_eth_per_reth = Fraction(Q256, ANCHOR_FIXED_X128 * ANCHOR_FIXED_X128)
    assert eth_per_reth_lower < actual_eth_per_reth <= eth_per_reth_upper

    # Within 0.1 bps of mainnet tx 0x582d7584's realized 1.160692 ETH/rETH fill rate!
    realized_wad = 1_160_692_000_000_000_000
    diff_bps = abs(state.effective_cost_wad - realized_wad) * 10_000 // realized_wad
    assert diff_bps == 0

    as_dict = state.to_dict()
    assert as_dict == {
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "sqrt_ratio_raw": str(ANCHOR_SQRT_RATIO_RAW),
        "fixed_sqrt_ratio_x128": str(ANCHOR_FIXED_X128),
        "tick": ANCHOR_TICK,
        "liquidity": str(ANCHOR_LIQUIDITY),
        "fee_u64": str(EKUBO_ETH_RETH_FEE_U64),
        "spot_eth_per_reth_wad": str(ANCHOR_SPOT_WAD),
        "effective_cost_wad": str(ANCHOR_EFFECTIVE_COST_WAD),
    }
    assert all(not isinstance(val, float) for val in as_dict.values())


def test_ekubo_to_fixed_x128_all_exponent_bands_and_validation() -> None:
    mantissa = 0x123456789ABCDEF0123456
    for bits, expected_shift in ((0, 2), (1, 34), (2, 66), (3, 98)):
        raw = (bits << 94) | mantissa
        assert ekubo_to_fixed_x128(raw) == mantissa << expected_shift

    # Max uint96 fits cleanly inside uint192 (< 2**192).
    max_fixed = ekubo_to_fixed_x128(UINT96_MAX)
    assert max_fixed == MANTISSA_MASK << 98
    assert max_fixed < (1 << 192)

    # Zero, zero-mantissa with nonzero exponent, overflow, and non-int inputs fail closed.
    for bad_raw in (0, -1, 1 << 94, 2 << 94, 3 << 94, UINT96_MAX + 1):
        with pytest.raises(ValueError):
            ekubo_to_fixed_x128(bad_raw)
    for bad_type in (True, False, 1.5, "123", None):
        with pytest.raises(TypeError):
            ekubo_to_fixed_x128(bad_type)  # type: ignore[arg-type]


def test_decode_ekubo_pool_state_tick_boundaries_and_fail_closed() -> None:
    for tick in (0, 1, -1, 88_722_883, -88_722_883, INT32_MAX, INT32_MIN):
        for liq in (0, 1, ANCHOR_LIQUIDITY, UINT128_MAX):
            word = encode_ekubo_pool_state_word(ANCHOR_SQRT_RATIO_RAW, tick, liq)
            decoded = decode_ekubo_pool_state(word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)
            assert decoded.tick == tick
            assert decoded.liquidity == liq

    # Bytearray accepted identically to bytes.
    valid_word = encode_ekubo_pool_state_word(ANCHOR_SQRT_RATIO_RAW, -1, 42)
    assert decode_ekubo_pool_state(
        bytearray(valid_word), EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64
    ) == decode_ekubo_pool_state(valid_word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)

    # Wrong byte lengths rejected.
    for bad_bytes in (b"", b"\x01" * 31, b"\x01" * 33, b"\x01" * 64):
        with pytest.raises(ValueError, match="32 bytes"):
            decode_ekubo_pool_state(bad_bytes, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)

    # Non-bytes rejected.
    with pytest.raises(TypeError, match="bytes"):
        decode_ekubo_pool_state("0x" + "00" * 32, EKUBO_ETH_RETH_POOL_ID, 0)  # type: ignore[arg-type]

    # Uninitialized (sqrt_ratio_raw == 0) rejected even if tick/liquidity nonzero.
    with pytest.raises(ValueError, match="sqrt_ratio_raw"):
        decode_ekubo_pool_state(bytes(32), EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)
    zero_sqrt_word = encode_ekubo_pool_state_word(0, -100, 10**18)
    with pytest.raises(ValueError, match="sqrt_ratio_raw"):
        decode_ekubo_pool_state(zero_sqrt_word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)

    # Zero-mantissa with nonzero exponent rejected.
    zero_mant_word = encode_ekubo_pool_state_word(1 << 94, 0, 10**18)
    with pytest.raises(ValueError, match="mantissa"):
        decode_ekubo_pool_state(zero_mant_word, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64)

    # Invalid fee_u64 rejected.
    for bad_fee in (-1, Q64, Q64 + 1):
        with pytest.raises(ValueError, match="fee_u64"):
            decode_ekubo_pool_state(valid_word, EKUBO_ETH_RETH_POOL_ID, bad_fee)
        with pytest.raises(ValueError, match="fee_u64"):
            ekubo_effective_cost_wad(ANCHOR_SQRT_RATIO_RAW, bad_fee)
    with pytest.raises(TypeError, match="fee_u64"):
        ekubo_effective_cost_wad(ANCHOR_SQRT_RATIO_RAW, 0.0005)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="fee_u64"):
        ekubo_effective_cost_wad(ANCHOR_SQRT_RATIO_RAW, True)  # type: ignore[arg-type]

    # Zero fee implies effective_cost_wad == spot_eth_per_reth_wad.
    assert ekubo_effective_cost_wad(ANCHOR_SQRT_RATIO_RAW, 0) == ekubo_spot_eth_per_reth_wad(
        ANCHOR_SQRT_RATIO_RAW
    )

    # Direct EkuboPoolState rejects inconsistent derived fields.
    with pytest.raises(ValueError, match="spot_eth_per_reth_wad"):
        EkuboPoolState(
            pool_id=EKUBO_ETH_RETH_POOL_ID,
            sqrt_ratio_raw=ANCHOR_SQRT_RATIO_RAW,
            fixed_sqrt_ratio_x128=ANCHOR_FIXED_X128,
            tick=ANCHOR_TICK,
            liquidity=ANCHOR_LIQUIDITY,
            fee_u64=EKUBO_ETH_RETH_FEE_U64,
            spot_eth_per_reth_wad=ANCHOR_SPOT_WAD + 1,
            effective_cost_wad=ANCHOR_EFFECTIVE_COST_WAD,
        )


def test_ekubo_single_tick_eth_in_for_reth_out_exactness_convexity_and_exhaustion() -> None:
    # Zero output requires zero ETH input (even when liquidity == 0).
    assert (
        ekubo_single_tick_eth_in_for_reth_out(
            ANCHOR_SQRT_RATIO_RAW, ANCHOR_LIQUIDITY, EKUBO_ETH_RETH_FEE_U64, 0
        )
        == 0
    )
    assert ekubo_single_tick_eth_in_for_reth_out(ANCHOR_SQRT_RATIO_RAW, 0, 0, 0) == 0

    # Zero liquidity with positive output returns None.
    assert (
        ekubo_single_tick_eth_in_for_reth_out(ANCHOR_SQRT_RATIO_RAW, 0, EKUBO_ETH_RETH_FEE_U64, 1)
        is None
    )

    # Exact step-by-step Fraction comparison and convex price impact across sizes.
    sizes = (10**16, 10**17, 10**18, 10 * 10**18, 100 * 10**18)
    avg_rates: list[Fraction] = []
    for out_wei in sizes:
        eth_in = ekubo_single_tick_eth_in_for_reth_out(
            ANCHOR_SQRT_RATIO_RAW,
            ANCHOR_LIQUIDITY,
            EKUBO_ETH_RETH_FEE_U64,
            out_wei,
        )
        assert eth_in is not None and eth_in > 0

        delta_sqrt = _ceil_div(out_wei * Q128, ANCHOR_LIQUIDITY)
        next_fixed = ANCHOR_FIXED_X128 - delta_sqrt
        expected_net = math.ceil(
            Fraction(ANCHOR_LIQUIDITY * Q128 * delta_sqrt, ANCHOR_FIXED_X128 * next_fixed)
        )
        expected_gross = math.ceil(Fraction(expected_net * Q64, Q64 - EKUBO_ETH_RETH_FEE_U64))
        assert eth_in == expected_gross

        # Tightest-possible fee ceiling: gross - computeFee(gross) >= net, gross-1 falls short.
        after_fee = eth_in - _ceil_div(eth_in * EKUBO_ETH_RETH_FEE_U64, Q64)
        assert after_fee >= expected_net
        prev_after_fee = (eth_in - 1) - _ceil_div((eth_in - 1) * EKUBO_ETH_RETH_FEE_U64, Q64)
        assert prev_after_fee < expected_net

        # Zero-fee quote equals net ETH exactly.
        assert (
            ekubo_single_tick_eth_in_for_reth_out(
                ANCHOR_SQRT_RATIO_RAW, ANCHOR_LIQUIDITY, 0, out_wei
            )
            == expected_net
        )
        avg_rates.append(Fraction(eth_in * WAD, out_wei))

    # Strict convexity: average ETH/rETH cost rises monotonically with output size and exceeds
    # zero-impact effective_cost_wad on non-trivial swaps.
    assert avg_rates[0] > Fraction(ANCHOR_EFFECTIVE_COST_WAD, 1)
    for earlier, later in itertools.pairwise(avg_rates):
        assert later > earlier

    # Liquidity exhaustion boundary: virtual token1 reserve is floor(L * P0 / 2**128).
    max_virtual_reth = (ANCHOR_LIQUIDITY * ANCHOR_FIXED_X128) // Q128
    # Exhausting virtual reserve makes next_fixed_x128 <= 0 -> returns None.
    assert (
        ekubo_single_tick_eth_in_for_reth_out(
            ANCHOR_SQRT_RATIO_RAW,
            ANCHOR_LIQUIDITY,
            EKUBO_ETH_RETH_FEE_U64,
            max_virtual_reth + 1,
        )
        is None
    )
    # Just below exhaustion still produces a valid positive integer quote.
    near_max_quote = ekubo_single_tick_eth_in_for_reth_out(
        ANCHOR_SQRT_RATIO_RAW,
        ANCHOR_LIQUIDITY,
        EKUBO_ETH_RETH_FEE_U64,
        max_virtual_reth - 1,
    )
    assert near_max_quote is not None and near_max_quote > 0

    # Strict validation rejects negative amounts, bools, floats, and out-of-range liquidity.
    with pytest.raises(ValueError, match="reth_out_wei"):
        ekubo_single_tick_eth_in_for_reth_out(ANCHOR_SQRT_RATIO_RAW, ANCHOR_LIQUIDITY, 0, -1)
    with pytest.raises(ValueError, match="liquidity"):
        ekubo_single_tick_eth_in_for_reth_out(ANCHOR_SQRT_RATIO_RAW, UINT128_MAX + 1, 0, 10**18)
    with pytest.raises(TypeError, match="reth_out_wei"):
        ekubo_single_tick_eth_in_for_reth_out(
            ANCHOR_SQRT_RATIO_RAW,
            ANCHOR_LIQUIDITY,
            0,
            True,  # type: ignore[arg-type]
        )
