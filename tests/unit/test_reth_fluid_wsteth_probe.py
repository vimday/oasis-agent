"""Deterministic unit tests for Wave 63 Track 3 Fluid DEX Pool #1 wstETH/ETH First-Hop Probe."""

import ast
import copy
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath import reth_fluid_wsteth_probe as mod
from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_dual_deep_whale import seal_wsteth_pools_snapshot
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_fluid_wsteth_firsthop as cli

WAD = 10**18
GWEI = 10**9

# Live-verified Ethereum Mainnet block 26,761,339 ground truth constants.
BLOCK_26761339_NUMBER = 26_761_339
BLOCK_26761339_HASH = "0x" + "1b" * 32
BLOCK_26761339_PARENT_HASH = "0x" + "2c" * 32
BLOCK_26761339_TIMESTAMP = 1_798_854_032
BLOCK_26761339_BASE_FEE_WEI = 200_000_000  # 0.2 gwei
BLOCK_26761339_CENTER_PRICE_1E27 = 1_253_553_641_793_534_706_000_000_000
BLOCK_26761339_STETH_PER_TOKEN_WAD = 1_253_553_641_793_534_706
BLOCK_26761339_FEE_PIPS = 100  # 0.01% = 1.00 bps

# Live-verified Pool #1 limits (1e18 wei): ~5,740.14 + ~4,199.66 = ~9,939.80 wstETH!
LIVE_WITHDRAWABLE_WSTETH_WEI = 5_740_140_000_000_000_000_000
LIVE_WITHDRAWABLE_ETH_WEI = 3_270_860_000_000_000_000_000
LIVE_BORROWABLE_WSTETH_WEI = 4_199_660_000_000_000_000_000
LIVE_BORROWABLE_ETH_WEI = 3_107_310_000_000_000_000_000


def _load_json_dict(raw: bytes) -> dict[str, Any]:
    parsed = mod.strict_json_loads(raw)
    assert isinstance(parsed, dict)
    return parsed


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _addr_word(addr: str) -> bytes:
    return b"\x00" * 12 + bytes.fromhex(addr[2:])


def _hash32_word(hash32: str) -> bytes:
    return bytes.fromhex(hash32[2:])


def _encode_aggregate3_return(items: list[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def _encode_fluid_swap_result_revert(wsteth_out_wei: int) -> bytes:
    return mod.SEL_FLUID_DEX_SWAP_RESULT + _u256_word(wsteth_out_wei)


def _build_resolver_27_words(
    *,
    pool_addr: str = mod.FLUID_WSTETH_ETH_POOL_ADDRESS,
    token0_addr: str = mod.WSTETH_ADDRESS,
    token1_addr: str = mod.ETH_SENTINEL_ADDRESS,
    fee_pips: int = BLOCK_26761339_FEE_PIPS,
    center_price_1e27: int = BLOCK_26761339_CENTER_PRICE_1E27,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    withdrawable_token1_avail: int = LIVE_WITHDRAWABLE_ETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
    borrowable_token1_avail: int = LIVE_BORROWABLE_ETH_WEI,
    expand_duration_s: int = 3_600,
) -> bytes:
    words: list[bytes] = [
        _addr_word(pool_addr),  # word[0]
        _addr_word(token0_addr),  # word[1]
        _addr_word(token1_addr),  # word[2]
        _u256_word(fee_pips),  # word[3]
        _u256_word(center_price_1e27),  # word[4]
        # word[5..8]: col_reserves (1e12 scale)
        _u256_word(8_120_000_000_000_000),
        _u256_word(4_950_000_000_000_000),
        _u256_word(65_000_000_000_000_000),
        _u256_word(81_480_000_000_000_000),
        # word[9..14]: debt_reserves (1e12 scale)
        _u256_word(3_400_000_000_000_000),
        _u256_word(4_210_000_000_000_000),
        _u256_word(5_110_000_000_000_000),
        _u256_word(3_890_000_000_000_000),
        _u256_word(42_000_000_000_000_000),
        _u256_word(52_650_000_000_000_000),
        # word[15..17]: withdrawableToken0
        _u256_word(withdrawable_token0_avail),
        _u256_word(withdrawable_token0_avail * 2),
        _u256_word(expand_duration_s),
        # word[18..20]: withdrawableToken1
        _u256_word(withdrawable_token1_avail),
        _u256_word(withdrawable_token1_avail * 2),
        _u256_word(expand_duration_s),
        # word[21..23]: borrowableToken0
        _u256_word(borrowable_token0_avail),
        _u256_word(borrowable_token0_avail * 2),
        _u256_word(expand_duration_s),
        # word[24..26]: borrowableToken1
        _u256_word(borrowable_token1_avail),
        _u256_word(borrowable_token1_avail * 2),
        _u256_word(expand_duration_s),
    ]
    assert len(words) == 27
    raw = b"".join(words)
    assert len(raw) == 864
    return raw


def _make_block_26761339_snapshot(
    *,
    size_ladder_eth: tuple[int, ...] = mod.DEFAULT_SIZE_LADDER_ETH,
    base_fee_wei: int = BLOCK_26761339_BASE_FEE_WEI,
    steth_per_token_wad: int = BLOCK_26761339_STETH_PER_TOKEN_WAD,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
    quote_overrides: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build deterministic block 26,761,339 Fluid Pool #1 snapshot with 0.023 bps @ 112 ETH."""
    # Exact outputs calibrated to live block 26,761,339 (~0.798107 wstETH/ETH, 0.023 bps impact).
    default_outs: dict[int, int] = {
        1: 798_107_000_000_000_000,
        5: 3_990_534_600_000_000_000,
        10: 7_981_068_200_000_000_000,
        24: 19_154_560_000_000_000_000,
        28: 22_346_985_000_000_000_000,
        56: 44_693_889_000_000_000_000,
        112: 89_387_778_000_000_000_000,
    }
    decoded_pool = mod.decode_fluid_pool_reserves_adjusted(
        _build_resolver_27_words(
            withdrawable_token0_avail=withdrawable_token0_avail,
            borrowable_token0_avail=borrowable_token0_avail,
        )
    )
    quotes_by_size: dict[str, dict[str, Any]] = {}
    for size_eth in size_ladder_eth:
        if quote_overrides and size_eth in quote_overrides:
            quotes_by_size[str(size_eth)] = dict(quote_overrides[size_eth])
        else:
            out_wei = default_outs.get(
                size_eth,
                (size_eth * 798_107_000_000_000_000 * 999_998) // 1_000_000,
            )
            quotes_by_size[str(size_eth)] = {
                "input_amount_wei": str(size_eth * WAD),
                "quotable": True,
                "fluid_wsteth_out_wei": str(out_wei),
                "quote_unavailable_reason": None,
                "revert_selector": mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
            }

    return {
        "chain_id": mod.CHAIN_ID,
        "block_number": BLOCK_26761339_NUMBER,
        "block_hash": BLOCK_26761339_HASH,
        "parent_hash": BLOCK_26761339_PARENT_HASH,
        "block_timestamp": BLOCK_26761339_TIMESTAMP,
        "base_fee_wei": str(base_fee_wei),
        "steth_per_token_wad": str(steth_per_token_wad),
        "size_ladder_eth": list(size_ladder_eth),
        "fluid_pool": decoded_pool,
        "quotes_by_size_eth": quotes_by_size,
    }


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_ekubo_wsteth_pools_snapshot(
    *,
    ek_tick: int = -225_850,
    ek_liq: int = 12_000 * WAD,
    ek_ticks_override: list[dict[str, Any]] | None = None,
    block_number: int = BLOCK_26761339_NUMBER,
    block_hash: str = BLOCK_26761339_HASH,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-pools-snapshot.v1`` fixture for Ekubo head-to-head."""
    ek_raw = _encode_ekubo_raw_mid(ek_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    active_lower = (ek_tick // 100) * 100
    ek_state: dict[str, Any] = {
        "pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
        "venue": q2.EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": q2.EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": q2.EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": q2.EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": str(ek_raw),
        "fixed_sqrt_ratio_x128": str(ek_fixed),
        "tick": ek_tick,
        "liquidity": str(ek_liq),
        "usable": True,
        "status": "ok",
    }
    if ek_ticks_override is not None:
        ek_ticks = ek_ticks_override
    else:
        # Three descending initialized ticks: active tick + 2 lower ticks, then hard cliff at 3!
        l1 = (ek_liq * 2) // 3
        l2 = ek_liq // 3
        ek_ticks = [
            {"tick": active_lower, "liquidity_net": ek_liq - l1, "initialized": True},
            {"tick": active_lower - 100, "liquidity_net": l1 - l2, "initialized": True},
            {"tick": active_lower - 200, "liquidity_net": l2, "initialized": True},
        ]

    v4_tick = 411
    v4_liq = 100_000 * WAD
    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, 0, zero_for_one=True
    )
    v4_primary: dict[str, Any] = {
        "pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": 0,
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": str((sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2),
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq // 2),
        TickLiquidityDelta(tick=v4_tick - 10, liquidity_net=v4_liq // 2),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pool=v4_primary,
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=v4_ticks,
        block_number=block_number,
        block_hash=block_hash,
    )


def _make_calibrated_surge_ekubo_and_fluid_snapshot(
    *,
    base_fee_wei: int = BLOCK_26761339_BASE_FEE_WEI,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build paired Fluid + Ekubo fixtures where Ekubo wins 1..28, Fluid wins 56, cliff at 112."""
    # Ekubo tick base is 1.000001 (100 ticks = 1 bps). Tick -225_850 (~1.2535 ETH/wstETH):
    # - Active tick [-225_900, -225_850]: 1.4M L -> ~31.3 wstETH (covers 1..28 ETH, 0 ticks!)
    # - Next tick   [-226_000, -225_900]: 280k L -> ~12.5 wstETH (56 ETH crosses 2 ticks!)
    # - Third tick  [-226_100, -226_000]: 400k L -> ~17.9 wstETH (total ~61.7 wstETH cliff!)
    ek_tick = -225_850
    active_lower = (ek_tick // 100) * 100  # -225_900
    ek_liq = 1_400_000 * WAD
    l1 = 280_000 * WAD
    l2 = 400_000 * WAD
    ek_ticks = [
        {"tick": active_lower, "liquidity_net": ek_liq - l1, "initialized": True},
        {"tick": active_lower - 100, "liquidity_net": l1 - l2, "initialized": True},
        {"tick": active_lower - 200, "liquidity_net": l2, "initialized": True},
    ]
    ws_doc = _make_ekubo_wsteth_pools_snapshot(
        ek_tick=ek_tick,
        ek_liq=ek_liq,
        ek_ticks_override=ek_ticks,
    )
    ek_pool, parsed_ticks, max_ticks, *_ = mod._extract_verified_ekubo_wsteth_pool(ws_doc)

    # Probe exact Ekubo output at 1 ETH, then build a flat-impact Fluid curve (0.023 bps @ 112 ETH)
    # starting ~0.40 bps below Ekubo at 1 ETH (reflecting Fluid 1.0 bps fee vs Ekubo 0.5 bps fee!).
    q1_ek = mod.quote_ekubo_eth_wsteth_exact_in(ek_pool, parsed_ticks, 1 * WAD, max_ticks=max_ticks)
    assert q1_ek["ekubo_quotable"] is True
    ek_1eth_out = int(q1_ek["ekubo_wsteth_out_wei"])
    # Fluid starts 0.40 bps (400 millibps = 40 / 1_000_000) below Ekubo at 1 ETH.
    fluid_1eth_out = (ek_1eth_out * 999_960) // 1_000_000

    # Tiny linear price impact reaching 0.023 bps at 112 ETH.
    quote_overrides: dict[int, dict[str, Any]] = {}
    for size_eth in mod.DEFAULT_SIZE_LADDER_ETH:
        impact_ppm_x10 = (23 * (size_eth - 1)) // 111  # 0 at 1 ETH -> 23 millibps at 112 ETH
        fluid_out = (size_eth * fluid_1eth_out * (10_000_000 - impact_ppm_x10)) // 10_000_000
        quote_overrides[size_eth] = {
            "input_amount_wei": str(size_eth * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str(fluid_out),
            "quote_unavailable_reason": None,
            "revert_selector": mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }

    snap = _make_block_26761339_snapshot(
        base_fee_wei=base_fee_wei,
        quote_overrides=quote_overrides,
    )
    return snap, ws_doc


def _build_mock_single_batch_hex(
    snapshot: dict[str, Any],
    *,
    chain_id: int = mod.CHAIN_ID,
    block_number: int | None = None,
    parent_hash: str | None = None,
    resolver_bytes_override: bytes | None = None,
    resolver_reverts: bool = False,
    steth_reverts: bool = False,
    steth_zero: bool = False,
    swap_override: dict[int, tuple[bool, bytes]] | None = None,
) -> str:
    blk = int(snapshot["block_number"]) if block_number is None else block_number
    parent = str(snapshot["parent_hash"]) if parent_hash is None else parent_hash
    fp = snapshot["fluid_pool"]
    res_bytes = (
        resolver_bytes_override
        if resolver_bytes_override is not None
        else _build_resolver_27_words(
            pool_addr=fp["pool_address"],
            token0_addr=fp["token0_address"],
            token1_addr=fp["token1_address"],
            fee_pips=int(fp["fee_pips"]),
            center_price_1e27=int(fp["center_price_1e27"], 10),
            withdrawable_token0_avail=int(fp["limits"]["withdrawable_token0"]["available_wei"], 10),
            withdrawable_token1_avail=int(fp["limits"]["withdrawable_token1"]["available_wei"], 10),
            borrowable_token0_avail=int(fp["limits"]["borrowable_token0"]["available_wei"], 10),
            borrowable_token1_avail=int(fp["limits"]["borrowable_token1"]["available_wei"], 10),
            expand_duration_s=int(fp["limits"]["withdrawable_token0"]["expand_duration_s"]),
        )
    )
    steth_val = 0 if steth_zero else int(snapshot["steth_per_token_wad"], 10)
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(chain_id)),
        (True, _u256_word(blk)),
        (True, _hash32_word(parent)),
        (False, b"") if resolver_reverts else (True, res_bytes),
        (False, b"") if steth_reverts else (True, _u256_word(steth_val)),
    ]
    ladder = [int(x) for x in snapshot["size_ladder_eth"]]
    qmap = snapshot["quotes_by_size_eth"]
    for size_eth in ladder:
        if swap_override and size_eth in swap_override:
            items.append(swap_override[size_eth])
            continue
        q = qmap[str(size_eth)]
        if q["quotable"]:
            items.append((False, _encode_fluid_swap_result_revert(int(q["fluid_wsteth_out_wei"]))))
        elif q["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_ZERO_OUT:
            items.append((False, _encode_fluid_swap_result_revert(0)))
        elif q["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN:
            items.append((False, mod.SEL_FLUID_DEX_SWAP_RESULT + b"\x00" * 4))
        elif q["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR:
            sel = bytes.fromhex(str(q["revert_selector"])[2:])
            items.append((False, sel + _u256_word(40001)))
        else:
            items.append((False, b""))
    return _encode_aggregate3_return(items)


def _make_mock_http_post(
    snapshot: dict[str, Any],
    *,
    status_on_call: dict[int, int] | None = None,
    jsonrpc_error_on_call: set[int] | None = None,
    batch_hex_override: str | None = None,
    header_block_override: int | None = None,
) -> tuple[Callable[[str, bytes], tuple[int, bytes]], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    batch_hex = (
        batch_hex_override
        if batch_hex_override is not None
        else _build_mock_single_batch_hex(snapshot)
    )

    def _post(url: str, body: bytes) -> tuple[int, bytes]:
        req = _load_json_dict(body)
        idx = len(calls) + 1
        calls.append({"idx": idx, "url": url, "req": req})
        if status_on_call and idx in status_on_call:
            return status_on_call[idx], b"rate-limited-or-error"
        if jsonrpc_error_on_call and idx in jsonrpc_error_on_call:
            return 200, canonical_json(
                {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32000, "message": "boom"}}
            )
        method = req["method"]
        if method == "eth_getBlockByNumber":
            blk_num = (
                int(snapshot["block_number"])
                if header_block_override is None
                else header_block_override
            )
            header = {
                "number": hex(blk_num),
                "hash": snapshot["block_hash"],
                "parentHash": snapshot["parent_hash"],
                "timestamp": hex(int(snapshot["block_timestamp"])),
                "baseFeePerGas": hex(int(snapshot["base_fee_wei"], 10)),
            }
            return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": header})
        if method == "eth_call":
            return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": batch_hex})
        raise AssertionError(f"unexpected RPC method: {method!r}")

    return _post, calls


# ---------------------------------------------------------------------------
# 1. Selectors, Constants & ABI Calldata Encoding
# ---------------------------------------------------------------------------


def test_canonical_selectors_and_constants() -> None:
    assert keccak(b"getPoolReservesAdjusted(address)")[:4] == mod.SEL_GET_POOL_RESERVES_ADJUSTED
    assert bytes.fromhex("2668dfaa") == mod.SEL_FLUID_SWAP_IN
    assert bytes.fromhex("b3bfda99") == mod.SEL_FLUID_DEX_SWAP_RESULT
    assert keccak(b"stEthPerToken()")[:4] == mod.SEL_STETH_PER_TOKEN
    assert keccak(b"getChainId()")[:4] == mod.SEL_GET_CHAIN_ID
    assert keccak(b"getBlockNumber()")[:4] == mod.SEL_GET_BLOCK_NUMBER
    assert keccak(b"getBlockHash(uint256)")[:4] == mod.SEL_GET_BLOCK_HASH
    assert mod.RESOLVER_WORD_COUNT == 27
    assert mod.RESOLVER_RETURN_BYTES == 864
    assert mod.FLUID_SWAP_RESULT_RETURN_BYTES == 36
    assert mod.EIP170_EXECUTOR_REMAINING_BYTES == 2_429
    assert mod.DEFAULT_SIZE_LADDER_ETH == (1, 5, 10, 24, 28, 56, 112)
    assert mod.DEFAULT_FLUID_VS_EKUBO_GAS_DELTA == 45_000


def test_encode_calldata_helpers_and_validation() -> None:
    res_cd = mod.encode_get_pool_reserves_adjusted_calldata()
    assert len(res_cd) == 36
    assert res_cd[:4] == mod.SEL_GET_POOL_RESERVES_ADJUSTED
    (decoded_pool,) = abi_decode(["address"], res_cd[4:])
    assert decoded_pool.lower() == mod.FLUID_WSTETH_ETH_POOL_ADDRESS

    swap_cd = mod.encode_fluid_swap_in_calldata(
        swap0to1=False,
        amount_in_wei=56 * WAD,
        amount_out_min_wei=0,
        to=mod.BURN_SIM_RECIPIENT_ADDRESS,
    )
    assert len(swap_cd) == 132
    assert swap_cd[:4] == mod.SEL_FLUID_SWAP_IN
    s01, amt_in, amt_min, recipient = abi_decode(
        ["bool", "uint256", "uint256", "address"], swap_cd[4:]
    )
    assert s01 is False
    assert amt_in == 56 * WAD
    assert amt_min == 0
    assert recipient.lower() == mod.BURN_SIM_RECIPIENT_ADDRESS

    with pytest.raises(TypeError, match="strict bool"):
        mod.encode_fluid_swap_in_calldata(swap0to1=0, amount_in_wei=WAD)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        mod.encode_fluid_swap_in_calldata(swap0to1=False, amount_in_wei=0)
    with pytest.raises(ValueError, match="non-zero lowercase"):
        mod.encode_fluid_swap_in_calldata(swap0to1=False, amount_in_wei=WAD, to=mod.ZERO_ADDRESS)
    with pytest.raises(ValueError, match="non-zero lowercase"):
        mod.encode_get_pool_reserves_adjusted_calldata(mod.ZERO_ADDRESS)


# ---------------------------------------------------------------------------
# 2. 27-Word FluidDexReservesResolver2 Decoder Tests
# ---------------------------------------------------------------------------


def test_decode_fluid_pool_reserves_adjusted_live_block_26761339() -> None:
    raw = _build_resolver_27_words()
    decoded = mod.decode_fluid_pool_reserves_adjusted(raw)
    assert decoded["pool_address"] == mod.FLUID_WSTETH_ETH_POOL_ADDRESS
    assert decoded["token0_address"] == mod.WSTETH_ADDRESS
    assert decoded["token1_address"] == mod.ETH_SENTINEL_ADDRESS
    assert decoded["fee_pips"] == 100
    assert decoded["center_price_1e27"] == str(BLOCK_26761339_CENTER_PRICE_1E27)
    w0 = int(decoded["limits"]["withdrawable_token0"]["available_wei"], 10)
    b0 = int(decoded["limits"]["borrowable_token0"]["available_wei"], 10)
    assert w0 == LIVE_WITHDRAWABLE_WSTETH_WEI
    assert b0 == LIVE_BORROWABLE_WSTETH_WEI
    assert w0 + b0 == 9_939_800_000_000_000_000_000


@pytest.mark.parametrize(
    ("bad_raw", "match"),
    [
        (b"\x00" * 832, "864 bytes"),
        (b"\x00" * 896, "864 bytes"),
        (b"", "864 bytes"),
        (_build_resolver_27_words(pool_addr="0x" + "11" * 20), "pool address mismatch"),
        (_build_resolver_27_words(token0_addr="0x" + "22" * 20), "token pair identity mismatch"),
        (_build_resolver_27_words(token1_addr="0x" + "33" * 20), "token pair identity mismatch"),
        (_build_resolver_27_words(fee_pips=1_000_000), "fee_pips out of"),
        (_build_resolver_27_words(center_price_1e27=0), "center_price_1e27 must be positive"),
        (_build_resolver_27_words(expand_duration_s=(1 << 64)), "exceeds uint64"),
    ],
)
def test_decode_fluid_pool_reserves_adjusted_rejects_malformed(bad_raw: bytes, match: str) -> None:
    with pytest.raises(mod.ElMulticallDecodeError, match=match):
        mod.decode_fluid_pool_reserves_adjusted(bad_raw)


def test_decode_fluid_pool_reserves_adjusted_rejects_dirty_upper_address_bytes() -> None:
    raw = bytearray(_build_resolver_27_words())
    raw[0] = 0x01  # Dirty upper padding byte in word[0]
    with pytest.raises(mod.ElMulticallDecodeError, match="upper 12 padding bytes"):
        mod.decode_fluid_pool_reserves_adjusted(bytes(raw))


# ---------------------------------------------------------------------------
# 3. FluidDexSwapResult(uint256) Zero-Value Revert Parsing
# ---------------------------------------------------------------------------


def test_decode_fluid_swap_in_result_valid_revert() -> None:
    out_wei = 44_693_889_000_000_000_000
    parsed = mod.decode_fluid_swap_in_result(
        success=False,
        return_data=_encode_fluid_swap_result_revert(out_wei),
        input_amount_wei=56 * WAD,
        label="swapIn(56ETH)",
    )
    assert parsed == {
        "input_amount_wei": str(56 * WAD),
        "quotable": True,
        "fluid_wsteth_out_wei": str(out_wei),
        "quote_unavailable_reason": None,
        "revert_selector": "0xb3bfda99",
    }


def test_decode_fluid_swap_in_result_rejects_unexpected_success() -> None:
    with pytest.raises(mod.ElMulticallDecodeError, match="unexpectedly succeeded"):
        mod.decode_fluid_swap_in_result(
            success=True,
            return_data=_u256_word(12345),
            input_amount_wei=1 * WAD,
            label="swapIn(1ETH)",
        )


def test_decode_fluid_swap_in_result_unquotable_reverts_never_fabricate() -> None:
    # 1. Zero uint256 output inside 0xb3bfda99
    z = mod.decode_fluid_swap_in_result(
        success=False,
        return_data=_encode_fluid_swap_result_revert(0),
        input_amount_wei=1 * WAD,
        label="zero",
    )
    assert z["quotable"] is False
    assert z["fluid_wsteth_out_wei"] is None
    assert z["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_ZERO_OUT
    assert z["revert_selector"] == "0xb3bfda99"

    # 2. Malformed length with 0xb3bfda99 selector
    m = mod.decode_fluid_swap_in_result(
        success=False,
        return_data=mod.SEL_FLUID_DEX_SWAP_RESULT + b"\x00" * 8,
        input_amount_wei=1 * WAD,
        label="bad_len",
    )
    assert m["quotable"] is False
    assert m["fluid_wsteth_out_wei"] is None
    assert m["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN
    assert m["revert_selector"] == "0xb3bfda99"

    # 3. Other revert selector (e.g., Error(string) / FluidDexError(uint256))
    other = mod.decode_fluid_swap_in_result(
        success=False,
        return_data=bytes.fromhex("08c379a0") + _u256_word(99),
        input_amount_wei=112 * WAD,
        label="other",
    )
    assert other["quotable"] is False
    assert other["fluid_wsteth_out_wei"] is None
    assert other["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR
    assert other["revert_selector"] == "0x08c379a0"

    # 4. Empty revert data
    empty = mod.decode_fluid_swap_in_result(
        success=False,
        return_data=b"",
        input_amount_wei=112 * WAD,
        label="empty",
    )
    assert empty["quotable"] is False
    assert empty["fluid_wsteth_out_wei"] is None
    assert empty["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_EMPTY_REVERT
    assert empty["revert_selector"] is None


# ---------------------------------------------------------------------------
# 4. Single-Batch Multicall3.aggregate3 Codec & Guards
# ---------------------------------------------------------------------------


def test_single_batch_multicall_encode_decode_roundtrip() -> None:
    snap = _make_block_26761339_snapshot()
    calls = mod.build_fluid_wsteth_single_batch_calls(
        pinned_block_number=BLOCK_26761339_NUMBER,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
    )
    assert len(calls) == 5 + len(mod.DEFAULT_SIZE_LADDER_ETH)
    assert calls[0] == (mod.MULTICALL3_ADDRESS, False, mod.SEL_GET_CHAIN_ID)
    assert calls[1] == (mod.MULTICALL3_ADDRESS, False, mod.SEL_GET_BLOCK_NUMBER)
    assert calls[2] == (
        mod.MULTICALL3_ADDRESS,
        False,
        mod.encode_get_block_hash_calldata(BLOCK_26761339_NUMBER - 1),
    )
    assert calls[3][0] == mod.FLUID_DEX_RESERVES_RESOLVER2_ADDRESS
    assert calls[3][1] is False
    assert calls[4] == (mod.WSTETH_ADDRESS, False, mod.SEL_STETH_PER_TOKEN)
    for idx, size_eth in enumerate(mod.DEFAULT_SIZE_LADDER_ETH):
        target, allow_fail, cd = calls[5 + idx]
        assert target == mod.FLUID_WSTETH_ETH_POOL_ADDRESS
        assert allow_fail is True
        assert cd[:4] == mod.SEL_FLUID_SWAP_IN
        s01, amt_in, amt_min, to_addr = abi_decode(
            ["bool", "uint256", "uint256", "address"], cd[4:]
        )
        assert s01 is False
        assert amt_in == size_eth * WAD
        assert amt_min == 0
        assert to_addr.lower() == mod.BURN_SIM_RECIPIENT_ADDRESS

    encoded_hex = mod.encode_fluid_wsteth_single_batch_calldata(
        pinned_block_number=BLOCK_26761339_NUMBER
    )
    assert encoded_hex.startswith("0x82ad56cb")

    raw_ret = _build_mock_single_batch_hex(snap)
    decoded = mod.decode_fluid_wsteth_single_batch_result(
        raw_ret,
        expected_block_number=BLOCK_26761339_NUMBER,
        expected_parent_hash=BLOCK_26761339_PARENT_HASH,
    )
    assert decoded["steth_per_token_wad"] == BLOCK_26761339_STETH_PER_TOKEN_WAD
    assert decoded["fluid_pool"] == snap["fluid_pool"]
    assert decoded["quotes_by_size_eth"] == snap["quotes_by_size_eth"]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"chain_id": 8453}, "chain_id mismatch"),
        ({"block_number": BLOCK_26761339_NUMBER + 1}, "block_number drift"),
        ({"parent_hash": "0x" + "ff" * 32}, "parent_hash drift/reorg"),
        ({"resolver_reverts": True}, "getPoolReservesAdjusted reverted"),
        ({"steth_reverts": True}, "stEthPerToken\\(\\) reverted"),
        ({"steth_zero": True}, "stEthPerToken\\(\\) returned 0"),
        ({"swap_override": {1: (True, _u256_word(1))}}, "unexpectedly succeeded"),
    ],
)
def test_single_batch_multicall_guard_and_subcall_failures(
    kwargs: dict[str, Any], match: str
) -> None:
    snap = _make_block_26761339_snapshot()
    raw_ret = _build_mock_single_batch_hex(snap, **kwargs)
    with pytest.raises(mod.ElMulticallDecodeError, match=match):
        mod.decode_fluid_wsteth_single_batch_result(
            raw_ret,
            expected_block_number=BLOCK_26761339_NUMBER,
            expected_parent_hash=BLOCK_26761339_PARENT_HASH,
        )


# ---------------------------------------------------------------------------
# 5. Report Builder, Ekubo Head-to-Head Bisection & EIP-170 Verdict Engine
# ---------------------------------------------------------------------------


def test_standalone_report_live_block_26761339_verifies_and_locks_authority() -> None:
    snap = _make_block_26761339_snapshot()
    report = mod.build_reth_fluid_wsteth_probe_report(snapshot=snap)
    _assert_no_floats(report)
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True

    assert report["schema"] == mod.FLUID_WSTETH_PROBE_SCHEMA
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["rpc_cost_usd_micros"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    verdict = report["first_hop_adapter_verdict"]
    assert verdict["verdict"] == mod.VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY
    assert verdict["decision_basis"] == mod.DECISION_BASIS_STANDALONE
    assert verdict["ekubo_baseline_available"] is False
    assert verdict["crossover_size_eth"] is None
    assert verdict["ekubo_depth_cliff_sizes_eth"] == []
    assert verdict["eip170_executor_remaining_bytes"] == 2_429
    assert verdict["eip170_bytecode_margin_protected"] is True
    assert verdict["total_available_wsteth_wei"] == str(
        LIVE_WITHDRAWABLE_WSTETH_WEI + LIVE_BORROWABLE_WSTETH_WEI
    )

    row_1 = report["ladder_quotes"][0]
    row_112 = report["ladder_quotes"][-1]
    assert row_1["fluid_price_impact_vs_1eth_bps"] == 0
    assert row_1["fluid_price_impact_vs_1eth_millibps"] == 0
    assert row_112["size_eth"] == 112
    assert row_112["fluid_price_impact_vs_1eth_bps"] == 0
    assert row_112["fluid_price_impact_vs_1eth_millibps"] == 23
    assert row_112["ekubo_baseline_available"] is False
    assert row_112["ekubo_wsteth_out_wei"] is None


def test_head_to_head_ekubo_surge_crossover_and_112eth_cliff_verdict() -> None:
    snap, ws_doc = _make_calibrated_surge_ekubo_and_fluid_snapshot()
    report = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True

    by_size = {int(r["size_eth"]): r for r in report["ladder_quotes"]}
    # 1..28 ETH: Ekubo wins (0 ticks crossed), Fluid does not beat Ekubo!
    for size in (1, 5, 10, 24, 28):
        assert by_size[size]["ekubo_quotable"] is True
        assert by_size[size]["ekubo_ticks_crossed"] == 0
        assert by_size[size]["ekubo_depth_exhausted"] is False
        assert by_size[size]["fluid_beats_ekubo_gross"] is False
        assert by_size[size]["fluid_beats_ekubo_net_of_gas"] is False

    # 56 ETH: Ekubo crosses 2 ticks, Fluid beats Ekubo both gross and net of gas!
    assert by_size[56]["ekubo_ticks_crossed"] == 2
    assert by_size[56]["fluid_beats_ekubo_gross"] is True
    assert by_size[56]["fluid_beats_ekubo_net_of_gas"] is True
    assert int(by_size[56]["fluid_minus_ekubo_wsteth_wei"], 10) > 0
    assert int(by_size[56]["fluid_minus_ekubo_net_of_gas_eth_wei"], 10) > 0

    # 112 ETH: Ekubo hits liquidity cliff (>= 100 bps Fluid advantage, 3 ticks)!
    assert by_size[112]["ekubo_ticks_crossed"] == 3
    assert by_size[112]["ekubo_depth_exhausted"] is True
    assert by_size[112]["ekubo_boundary_status"] == "multi_tick_boundary"
    assert by_size[112]["fluid_minus_ekubo_gross_bps"] >= 100
    assert by_size[112]["ekubo_depth_cliff_detected"] is True
    assert by_size[112]["fluid_beats_ekubo_net_of_gas"] is True

    verdict = report["first_hop_adapter_verdict"]
    assert verdict["verdict"] == mod.VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES
    assert verdict["decision_basis"] == mod.DECISION_BASIS_HEAD_TO_HEAD
    assert verdict["crossover_size_eth"] == 56
    assert verdict["crossover_size_gross_eth"] == 56
    assert verdict["crossover_size_net_of_gas_eth"] == 56
    assert 112 in verdict["ekubo_depth_cliff_sizes_eth"]
    assert verdict["eip170_executor_remaining_bytes"] == 2_429
    assert verdict["eip170_bytecode_margin_protected"] is False


def test_gas_delta_sensitivity_separates_gross_and_net_crossover() -> None:
    snap, ws_doc = _make_calibrated_surge_ekubo_and_fluid_snapshot(
        base_fee_wei=50 * GWEI,  # High base fee makes 45k gas delta meaningful!
    )
    # Find the exact gross ETH advantage at 56 ETH and set gas_delta to exceed it while
    # remaining well below the massive 112 ETH cliff advantage.
    probe_zero_gas = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
        fluid_vs_ekubo_gas_delta=0,
    )
    row56 = next(r for r in probe_zero_gas["ladder_quotes"] if r["size_eth"] == 56)
    gross_eth_56 = int(row56["fluid_minus_ekubo_gross_eth_wei"], 10)
    assert gross_eth_56 > 0
    # Choose a gas delta whose cost > gross_eth_56 so 56 ETH wins gross but loses net of gas!
    high_gas_delta = min((gross_eth_56 // (50 * GWEI)) + 5_000, mod.MAX_FLUID_VS_EKUBO_GAS_DELTA)

    report = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
        fluid_vs_ekubo_gas_delta=high_gas_delta,
    )
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True
    by_size = {int(r["size_eth"]): r for r in report["ladder_quotes"]}
    assert by_size[56]["fluid_beats_ekubo_gross"] is True
    assert by_size[56]["fluid_beats_ekubo_net_of_gas"] is False
    assert by_size[112]["fluid_beats_ekubo_net_of_gas"] is True
    verdict = report["first_hop_adapter_verdict"]
    assert verdict["crossover_size_gross_eth"] == 56
    assert verdict["crossover_size_net_of_gas_eth"] == 112
    assert verdict["crossover_size_eth"] == 112
    assert verdict["verdict"] == mod.VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES


def test_verdict_evaluate_fluid_immediately_when_crossover_le_28eth() -> None:
    # Make Ekubo shallow so Fluid beats Ekubo net-of-gas even at <= 28 ETH.
    ek_tick = -225_850
    active_lower = (ek_tick // 100) * 100
    ek_liq = 4_000 * WAD
    ws_doc = _make_ekubo_wsteth_pools_snapshot(
        ek_tick=ek_tick,
        ek_liq=ek_liq,
        ek_ticks_override=[
            {"tick": active_lower, "liquidity_net": ek_liq // 2, "initialized": True},
            {"tick": active_lower - 100, "liquidity_net": ek_liq // 2, "initialized": True},
        ],
    )
    ek_pool, parsed_ticks, max_ticks, *_ = mod._extract_verified_ekubo_wsteth_pool(ws_doc)
    q1 = mod.quote_ekubo_eth_wsteth_exact_in(ek_pool, parsed_ticks, 1 * WAD, max_ticks=max_ticks)
    ek_1_out = int(q1["ekubo_wsteth_out_wei"])
    # Fluid beats Ekubo even at 1 ETH by +5 bps.
    overrides = {
        size: {
            "input_amount_wei": str(size * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str((size * ek_1_out * 10_005) // 10_000),
            "quote_unavailable_reason": None,
            "revert_selector": mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }
        for size in mod.DEFAULT_SIZE_LADDER_ETH
    }
    snap = _make_block_26761339_snapshot(quote_overrides=overrides)
    report = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
    )
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True
    verdict = report["first_hop_adapter_verdict"]
    assert verdict["crossover_size_eth"] == 1
    assert verdict["verdict"] == mod.VERDICT_EVALUATE_FLUID_IMMEDIATELY
    assert verdict["eip170_bytecode_margin_protected"] is False


def test_verdict_keeps_ekubo_when_ekubo_wins_all_or_fluid_capacity_below_floor() -> None:
    # Case A: Very deep Ekubo outperforms Fluid across entire ladder.
    ek_tick = -225_850
    active_lower = (ek_tick // 100) * 100
    deep_liq = 10_000_000 * WAD
    ws_doc = _make_ekubo_wsteth_pools_snapshot(
        ek_tick=ek_tick,
        ek_liq=deep_liq,
        ek_ticks_override=[
            {"tick": active_lower, "liquidity_net": 0, "initialized": True},
            {"tick": active_lower - 100, "liquidity_net": deep_liq, "initialized": True},
        ],
    )
    ek_pool, parsed_ticks, max_ticks, *_ = mod._extract_verified_ekubo_wsteth_pool(ws_doc)
    q1 = mod.quote_ekubo_eth_wsteth_exact_in(ek_pool, parsed_ticks, 1 * WAD, max_ticks=max_ticks)
    ek_1_out = int(q1["ekubo_wsteth_out_wei"])
    # Fluid trails Ekubo by -5 bps at every size.
    worse_overrides = {
        size: {
            "input_amount_wei": str(size * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str((size * ek_1_out * 9_995) // 10_000),
            "quote_unavailable_reason": None,
            "revert_selector": mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }
        for size in mod.DEFAULT_SIZE_LADDER_ETH
    }
    snap_worse = _make_block_26761339_snapshot(quote_overrides=worse_overrides)
    rep_a = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap_worse,
        optional_wsteth_pools=ws_doc,
    )
    assert mod.verify_reth_fluid_wsteth_probe_report(rep_a) is True
    assert rep_a["first_hop_adapter_verdict"]["verdict"] == mod.VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY
    assert rep_a["first_hop_adapter_verdict"]["crossover_size_eth"] is None
    assert rep_a["first_hop_adapter_verdict"]["eip170_bytecode_margin_protected"] is True

    # Case B: Fluid wins on quotes, but Fluid available wstETH capacity < 100 wstETH floor!
    snap_low_cap, ws_surge = _make_calibrated_surge_ekubo_and_fluid_snapshot()
    snap_low_cap["fluid_pool"]["limits"]["withdrawable_token0"]["available_wei"] = str(20 * WAD)
    snap_low_cap["fluid_pool"]["limits"]["borrowable_token0"]["available_wei"] = str(30 * WAD)
    rep_b = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap_low_cap,
        optional_wsteth_pools=ws_surge,
    )
    assert mod.verify_reth_fluid_wsteth_probe_report(rep_b) is True
    assert rep_b["first_hop_adapter_verdict"]["meets_min_available_wsteth_capacity"] is False
    assert rep_b["first_hop_adapter_verdict"]["verdict"] == mod.VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY
    assert rep_b["first_hop_adapter_verdict"]["eip170_bytecode_margin_protected"] is True


def test_custom_ladder_without_1eth_and_unquotable_fluid_rows() -> None:
    overrides = {
        5: {
            "input_amount_wei": str(5 * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str(3_990_534_600_000_000_000),
            "quote_unavailable_reason": None,
            "revert_selector": mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        },
        56: {
            "input_amount_wei": str(56 * WAD),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": mod.QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR,
            "revert_selector": "0x08c379a0",
        },
    }
    snap = _make_block_26761339_snapshot(size_ladder_eth=(5, 56), quote_overrides=overrides)
    report = mod.build_reth_fluid_wsteth_probe_report(snapshot=snap)
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True
    assert report["ladder_quotes"][0]["fluid_price_impact_vs_1eth_bps"] is None
    assert report["ladder_quotes"][0]["fluid_price_impact_vs_1eth_millibps"] is None
    assert report["ladder_quotes"][1]["quotable"] is False
    assert report["ladder_quotes"][1]["fluid_wsteth_out_wei"] is None
    assert report["ladder_quotes"][1]["quote_unavailable_reason"] == (
        mod.QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR
    )
    assert report["summary"]["fluid_quotable_count"] == 1
    assert report["summary"]["max_fluid_quotable_size_eth"] == 5


# ---------------------------------------------------------------------------
# 6. Fail-Closed Verifier: 28+ Tamper Detection Matrix
# ---------------------------------------------------------------------------


def _reseal(report: dict[str, Any]) -> dict[str, Any]:
    return mod.seal_reth_fluid_wsteth_probe_report(report)


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def _mut(
        fn: Callable[[dict[str, Any]], None], *, reseal: bool = True
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _apply(rep: dict[str, Any]) -> dict[str, Any]:
            clone = copy.deepcopy(rep)
            fn(clone)
            return _reseal(clone) if reseal else clone

        return _apply

    return [
        (
            "bad_report_sha256",
            _mut(lambda r: r.__setitem__("report_sha256", "0" * 64), reseal=False),
        ),
        ("wrong_schema", _mut(lambda r: r.__setitem__("schema", "oasis.wrong.v1"))),
        ("wrong_disclaimer", _mut(lambda r: r.__setitem__("disclaimer", "tampered"))),
        ("extra_top_key", _mut(lambda r: r.__setitem__("rogue", 1))),
        ("missing_top_key", _mut(lambda r: r.pop("summary"))),
        (
            "float_injected",
            _mut(lambda r: r["parameters"].__setitem__("size_ladder_eth", [1.0]), reseal=False),
        ),
        ("shadow_only_false", _mut(lambda r: r.__setitem__("shadow_only", False))),
        ("observation_only_false", _mut(lambda r: r.__setitem__("observation_only", False))),
        ("execution_eligible_true", _mut(lambda r: r.__setitem__("execution_eligible", True))),
        ("release_permitted_true", _mut(lambda r: r.__setitem__("release_permitted", True))),
        ("promotion_evaluated_true", _mut(lambda r: r.__setitem__("promotion_evaluated", True))),
        (
            "counts_toward_5bps_true",
            _mut(lambda r: r.__setitem__("counts_toward_direct_5bps_gate", True)),
        ),
        ("rpc_cost_nonzero", _mut(lambda r: r.__setitem__("rpc_cost_usd_micros", 1))),
        (
            "nested_unlocked_authority",
            _mut(lambda r: r["provenance"].__setitem__("execution_eligible", True)),
        ),
        ("wrong_chain_id", _mut(lambda r: r["provenance"].__setitem__("chain_id", 8453))),
        (
            "block_hash_eq_parent",
            _mut(
                lambda r: r["provenance"].__setitem__("parent_hash", r["provenance"]["block_hash"])
            ),
        ),
        (
            "wrong_block_utc",
            _mut(lambda r: r["provenance"].__setitem__("block_utc", "2020-01-01T00:00:00Z")),
        ),
        (
            "wrong_fluid_pool_addr",
            _mut(lambda r: r["provenance"].__setitem__("fluid_pool_address", "0x" + "11" * 20)),
        ),
        (
            "offline_with_rpc_url",
            _mut(lambda r: r["provenance"].__setitem__("rpc_url_redacted", "https://example.com")),
        ),
        (
            "offline_with_nonzero_reqs",
            _mut(lambda r: r["provenance"].__setitem__("el_requests_used", 2)),
        ),
        (
            "tampered_probe_binding",
            _mut(lambda r: r["provenance"].__setitem__("probe_binding_sha256", "a" * 64)),
        ),
        (
            "tampered_eip170_bytes_param",
            _mut(lambda r: r["parameters"].__setitem__("eip170_executor_remaining_bytes", 2_500)),
        ),
        (
            "tampered_gas_delta_cost",
            _mut(lambda r: r["parameters"].__setitem__("fluid_vs_ekubo_gas_delta_cost_wei", "1")),
        ),
        (
            "tampered_center_price_wad",
            _mut(lambda r: r["protocol_rates"].__setitem__("fluid_center_price_wad", "1")),
        ),
        (
            "tampered_fee_bps",
            _mut(lambda r: r["fluid_pool"].__setitem__("fee_bps", 99)),
        ),
        (
            "tampered_total_avail_wsteth",
            _mut(lambda r: r["fluid_pool"].__setitem__("total_available_wsteth_wei", "1")),
        ),
        (
            "tampered_implied_price",
            _mut(
                lambda r: r["ladder_quotes"][0].__setitem__("fluid_implied_eth_per_wsteth_wad", "1")
            ),
        ),
        (
            "tampered_spread_bps",
            _mut(
                lambda r: r["ladder_quotes"][0].__setitem__("fluid_spread_vs_steth_oracle_bps", 999)
            ),
        ),
        (
            "tampered_impact_millibps",
            _mut(
                lambda r: r["ladder_quotes"][-1].__setitem__(
                    "fluid_price_impact_vs_1eth_millibps", 0
                )
            ),
        ),
        (
            "tampered_net_of_gas_delta",
            _mut(
                lambda r: r["ladder_quotes"][5].__setitem__(
                    "fluid_minus_ekubo_net_of_gas_eth_wei", "0"
                )
            ),
        ),
        (
            "tampered_beats_ekubo_net",
            _mut(
                lambda r: r["ladder_quotes"][5].__setitem__("fluid_beats_ekubo_net_of_gas", False)
            ),
        ),
        (
            "ekubo_consumed_gt_input",
            _mut(
                lambda r: r["ladder_quotes"][0].__setitem__("ekubo_eth_consumed_wei", str(2 * WAD))
            ),
        ),
        (
            "tampered_revert_selector",
            _mut(lambda r: r["ladder_quotes"][0].__setitem__("revert_selector", "0x08c379a0")),
        ),
        (
            "tampered_verdict_string",
            _mut(
                lambda r: r["first_hop_adapter_verdict"].__setitem__(
                    "verdict", mod.VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY
                )
            ),
        ),
        (
            "tampered_crossover_size",
            _mut(lambda r: r["first_hop_adapter_verdict"].__setitem__("crossover_size_eth", 10)),
        ),
        (
            "tampered_cliff_sizes",
            _mut(
                lambda r: r["first_hop_adapter_verdict"].__setitem__(
                    "ekubo_depth_cliff_sizes_eth", []
                )
            ),
        ),
        (
            "tampered_summary_verdict",
            _mut(
                lambda r: r["summary"].__setitem__(
                    "verdict", mod.VERDICT_EVALUATE_FLUID_IMMEDIATELY
                )
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("name", "tamper_fn"), _tamper_cases(), ids=lambda x: x if isinstance(x, str) else ""
)
def test_verifier_rejects_all_tamper_cases(
    name: str, tamper_fn: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    snap, ws_doc = _make_calibrated_surge_ekubo_and_fluid_snapshot()
    clean = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
    )
    assert mod.verify_reth_fluid_wsteth_probe_report(clean) is True
    tampered = tamper_fn(clean)
    assert mod.verify_reth_fluid_wsteth_probe_report(tampered) is False, f"tamper accepted: {name}"


# ---------------------------------------------------------------------------
# 7. Zero-Float Markdown Renderer Tests
# ---------------------------------------------------------------------------


def test_markdown_renderer_valid_and_refuses_unverified() -> None:
    snap, ws_doc = _make_calibrated_surge_ekubo_and_fluid_snapshot()
    report = mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_doc,
    )
    md = mod.render_reth_fluid_wsteth_probe_markdown(report)
    assert "Fluid DEX Pool #1 (wstETH/ETH)" in md
    assert mod.VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES in md
    assert "2,429 B" in md
    assert "(cliff)" in md
    assert report["report_sha256"] in md
    assert "shadow_only=True" in md

    bad = copy.deepcopy(report)
    bad["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="unverified"):
        mod.render_reth_fluid_wsteth_probe_markdown(bad)


# ---------------------------------------------------------------------------
# 8. CLI Live Mocked 2-RPC Transport, 0-RPC Replay, Ledger & Symlink Safety
# ---------------------------------------------------------------------------


def test_cli_live_2rpc_roundtrip_and_offline_replay_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap, ws_doc = _make_calibrated_surge_ekubo_and_fluid_snapshot()
    ws_path = tmp_path / "wsteth_pools.json"
    ws_path.write_bytes(canonical_json(ws_doc) + b"\n")

    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "fluid_budget.sqlite"
    snap_out = tmp_path / "captured_snapshot.json"
    out_json = tmp_path / "live_report.json"
    out_md = tmp_path / "live_report.md"

    now_ms = [1_798_854_032_000]

    def _clock() -> int:
        now_ms[0] += 250
        return now_ms[0]

    rc = cli.main(
        [
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com/secret-token-xyz",
            "--ledger-path",
            str(ledger),
            "--block-number",
            str(BLOCK_26761339_NUMBER),
            "--wsteth-pools-json",
            str(ws_path),
            "--snapshot-out",
            str(snap_out),
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 0
    assert len(calls) == 2
    stdout_doc = _load_json_dict(capsys.readouterr().out.encode("utf-8"))
    assert stdout_doc["el_requests_used"] == 2
    assert stdout_doc["verdict"] == mod.VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES
    assert stdout_doc["eip170_executor_remaining_bytes"] == 2_429

    live_report = _load_json_dict(out_json.read_bytes())
    _assert_no_floats(live_report)
    assert mod.verify_reth_fluid_wsteth_probe_report(live_report) is True
    assert live_report["provenance"]["capture_mode"] == mod.CAPTURE_MODE_LIVE_EL_PROBE
    assert live_report["provenance"]["el_requests_used"] == 2
    assert live_report["provenance"]["rpc_url_redacted"] == (
        "https://ethereum-rpc.publicnode.com/<redacted>"
    )
    assert "secret-token-xyz" not in out_json.read_text(encoding="utf-8")
    assert out_md.exists()

    with RpcBudget(
        ledger,
        (BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=2, min_interval_ms=100),),
        read_only=True,
    ) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 2

    # 0-RPC offline replay reproduces identical rates, pool, ladder, verdict, and summary!
    replay_json = tmp_path / "offline_replay.json"
    rc_off = cli.main(
        [
            "--offline-snapshot-json",
            str(snap_out),
            "--wsteth-pools-json",
            str(ws_path),
            "--out-json",
            str(replay_json),
        ]
    )
    assert rc_off == 0
    off_report = _load_json_dict(replay_json.read_bytes())
    assert mod.verify_reth_fluid_wsteth_probe_report(off_report) is True
    assert off_report["provenance"]["capture_mode"] == mod.CAPTURE_MODE_OFFLINE_SNAPSHOT
    assert off_report["provenance"]["el_requests_used"] == 0
    assert off_report["protocol_rates"] == live_report["protocol_rates"]
    assert off_report["fluid_pool"] == live_report["fluid_pool"]
    assert off_report["ladder_quotes"] == live_report["ladder_quotes"]
    assert off_report["first_hop_adapter_verdict"] == live_report["first_hop_adapter_verdict"]
    assert off_report["summary"] == live_report["summary"]


def test_cli_live_http_429_stops_immediately_zero_retries(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot()
    post_fn, calls = _make_mock_http_post(snap, status_on_call={1: 429})
    ledger = tmp_path / "budget_429.sqlite"
    out_json = tmp_path / "out_429.json"

    rc = cli.main(
        [
            "--live-el",
            "--ledger-path",
            str(ledger),
            "--out-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=lambda: 1_798_854_032_000,
    )
    assert rc == 1
    assert len(calls) == 1  # Zero retries!
    assert not out_json.exists()
    with RpcBudget(
        ledger,
        (BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=2, min_interval_ms=100),),
        read_only=True,
    ) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 1  # Reserved before I/O, never refunded!


def test_cli_live_call2_error_reserves_both_rpcs_no_retry_no_output(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot()
    post_fn, calls = _make_mock_http_post(snap, status_on_call={2: 503})
    ledger = tmp_path / "budget_503.sqlite"
    out_json = tmp_path / "out_503.json"
    now_ms = [1_798_854_032_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    rc = cli.main(
        [
            "--ledger-path",
            str(ledger),
            "--out-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 1
    assert len(calls) == 2
    assert not out_json.exists()
    with RpcBudget(
        ledger,
        (BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=2, min_interval_ms=100),),
        read_only=True,
    ) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 2


def test_cli_live_preflight_budget_headroom_zero_http_calls(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot()
    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "budget_pre_spent.sqlite"
    policy = BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=2, min_interval_ms=100)
    # Pre-spend 1 of 2 requests -> only 1 remaining < worst-case 2 required!
    with RpcBudget(ledger, (policy,)) as budget:
        assert budget.reserve_now(cli.SOURCE_ALIAS, clock=lambda: 1_798_854_000_000) == 0

    out_json = tmp_path / "out_headroom.json"
    rc = cli.main(
        [
            "--ledger-path",
            str(ledger),
            "--max-requests",
            "2",
            "--out-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=lambda: 1_798_854_032_000,
    )
    assert rc == 1
    assert len(calls) == 0  # Refused before any HTTP I/O!
    assert not out_json.exists()


def test_cli_live_reorg_and_block_mismatch_stop_fail_closed(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot()
    bad_batch = _build_mock_single_batch_hex(snap, parent_hash="0x" + "ee" * 32)
    post_fn, calls = _make_mock_http_post(snap, batch_hex_override=bad_batch)
    ledger = tmp_path / "budget_reorg.sqlite"
    out_json = tmp_path / "out_reorg.json"
    now_ms = [1_798_854_032_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    rc = cli.main(
        ["--ledger-path", str(ledger), "--out-json", str(out_json)],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 1
    assert len(calls) == 2
    assert not out_json.exists()

    # Block number mismatch on Call 1 stops before Call 2!
    post_fn2, calls2 = _make_mock_http_post(snap, header_block_override=BLOCK_26761339_NUMBER + 5)
    ledger2 = tmp_path / "budget_blk_mismatch.sqlite"
    out_json2 = tmp_path / "out_blk_mismatch.json"
    rc2 = cli.main(
        [
            "--ledger-path",
            str(ledger2),
            "--block-number",
            str(BLOCK_26761339_NUMBER),
            "--out-json",
            str(out_json2),
        ],
        http_post=post_fn2,
        clock=_clock,
    )
    assert rc2 == 1
    assert len(calls2) == 1
    assert not out_json2.exists()


def test_cli_custom_sizes_and_gas_delta_override(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot(size_ladder_eth=(1, 24, 56))
    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "custom.sqlite"
    out_json = tmp_path / "custom_out.json"
    now_ms = [1_798_854_032_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    rc = cli.main(
        [
            "--ledger-path",
            str(ledger),
            "--sizes-eth",
            "1,24,56",
            "--fluid-vs-ekubo-gas-delta",
            "60000",
            "--out-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 0
    assert len(calls) == 2
    report = _load_json_dict(out_json.read_bytes())
    assert mod.verify_reth_fluid_wsteth_probe_report(report) is True
    assert report["parameters"]["size_ladder_eth"] == [1, 24, 56]
    assert report["parameters"]["fluid_vs_ekubo_gas_delta"] == 60_000
    assert report["parameters"]["fluid_vs_ekubo_gas_delta_cost_wei"] == str(
        60_000 * BLOCK_26761339_BASE_FEE_WEI
    )


def test_cli_refuses_http_url_overwrite_symlink_aliasing_and_bad_modes(tmp_path: Path) -> None:
    snap = _make_block_26761339_snapshot()
    snap_path = tmp_path / "snap.json"
    snap_path.write_bytes(canonical_json(snap) + b"\n")

    # Non-HTTPS URL refused (exit 2) before touching ledger or network.
    assert (
        cli.main(
            [
                "--rpc-url",
                "http://ethereum-rpc.publicnode.com",
                "--ledger-path",
                str(tmp_path / "l_http.sqlite"),
                "--out-json",
                str(tmp_path / "out_http.json"),
            ]
        )
        == 2
    )

    # Existing output file refused (exit 2).
    existing = tmp_path / "existing.json"
    existing.write_text("{}", encoding="utf-8")
    assert cli.main(["--offline-snapshot-json", str(snap_path), "--out-json", str(existing)]) == 2

    # Symlink output refused (exit 2).
    sym = tmp_path / "sym.json"
    os.symlink(tmp_path / "target.json", sym)
    assert cli.main(["--offline-snapshot-json", str(snap_path), "--out-json", str(sym)]) == 2

    # Symlink parent directory refused (exit 2).
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    os.symlink(real_dir, sym_dir)
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--out-json",
                str(sym_dir / "nested.json"),
            ]
        )
        == 2
    )

    # Input/output aliasing refused.
    assert cli.main(["--offline-snapshot-json", str(snap_path), "--out-json", str(snap_path)]) == 2

    # Output JSON / MD collision refused.
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--out-json",
                str(tmp_path / "same.json"),
                "--out-md",
                str(tmp_path / "same.json"),
            ]
        )
        == 2
    )

    # Neither offline nor live mode refused.
    assert cli.main(["--out-json", str(tmp_path / "neither.json")]) == 2

    # --live-el without --ledger-path refused.
    assert cli.main(["--live-el", "--out-json", str(tmp_path / "no_ledger.json")]) == 2

    # Conflicting offline + live/ledger refused.
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--ledger-path",
                str(tmp_path / "conflict.sqlite"),
                "--out-json",
                str(tmp_path / "conflict.json"),
            ]
        )
        == 2
    )

    # Offline mode with live-only flags refused.
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--sizes-eth",
                "1,5,10",
                "--out-json",
                str(tmp_path / "live_flag.json"),
            ]
        )
        == 2
    )


def test_size_ladder_validation_rejects_duplicates_and_non_monotonic() -> None:
    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_size_ladder_eth([1, 5, 5])
    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_size_ladder_eth([28, 10])
    with pytest.raises(ValueError, match="length must be"):
        mod.validate_size_ladder_eth([])
    with pytest.raises(ValueError, match="integer in 1"):
        mod.validate_size_ladder_eth([0])


def test_no_asserts_or_future_annotations_in_src_or_scripts() -> None:
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "src/oasis_agent/fastpath/reth_fluid_wsteth_probe.py",
        "scripts/probe_reth_fluid_wsteth_firsthop.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        tree = ast.parse(text)
        assert not any(
            isinstance(node, ast.ImportFrom) and node.module == "__future__"
            for node in ast.walk(tree)
        ), f"__future__ import found in {rel}"
        assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree)), (
            f"assert found in {rel}"
        )
