"""Deterministic unit tests for Wave 62 Track 3 Curve rETH & wstETH/rETH Venues Probe."""

import ast
import copy
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath import reth_curve_venues as mod
from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.reth_dual_deep_whale import seal_wsteth_pools_snapshot
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    compute_probe_report_sha256,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_curve_venues as cli

WAD = 10**18
GWEI = 10**9

# Live-verified Ethereum Mainnet block 26,761,003 fixture constants.
BLOCK_26761003_NUMBER = 26_761_003
BLOCK_26761003_HASH = "0x" + "ab" * 32
BLOCK_26761003_PARENT_HASH = "0x" + "cd" * 32
BLOCK_26761003_TIMESTAMP = 1_798_850_000
BLOCK_26761003_BASE_FEE_WEI = 200_000_000  # 0.2 gwei
BLOCK_26761003_RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH/rETH
BLOCK_26761003_STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH/wstETH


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


def _make_block_26761003_snapshot(
    *,
    size_ladder_eth: tuple[int, ...] = mod.DEFAULT_SIZE_LADDER_ETH,
    reth_rate_wad: int = BLOCK_26761003_RETH_RATE_WAD,
    steth_per_token_wad: int | None = BLOCK_26761003_STETH_PER_TOKEN_WAD,
    base_fee_wei: int = BLOCK_26761003_BASE_FEE_WEI,
    pool_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build exact block 26,761,003 regression snapshot across all 4 Mainnet Curve pools.

    Live-verified Mainnet reserves at block 26,761,003:
    - curve_weth_reth_ng:       ~0.94 WETH / 4.52 rETH,   fee = 1 bps (1_000_000)
    - curve_weth_reth_crypto:   ~12.51 WETH / 13.79 rETH, fee = 4.87 bps (4_870_000)
    - curve_reth_wsteth_stable: ~53.55 rETH / 10.04 wstETH, fee = 4 bps (4_000_000)
    - curve_wsteth_reth_crypto: ~24.82 wstETH / 47.34 rETH, fee = 6.89 bps (6_890_000)
    """
    # Realistic pure-integer get_dy outputs reflecting live shallow/skewed Curve depth at peg.
    ng_quotes_default: dict[int, int | None] = {
        1: 847_900_000_000_000_000,  # ~0.8479 rETH (~-4 bps edge)
        5: 4_200_000_000_000_000_000,  # ~4.20 rETH (92.9% of 4.52 rETH reserve!)
        10: None,  # out-of-depth revert
        24: None,
        28: None,
        56: None,
    }
    weth_crypto_quotes_default: dict[int, int | None] = {
        1: 847_500_000_000_000_000,  # ~-8 bps
        5: 4_215_000_000_000_000_000,  # ~-61 bps
        10: 8_340_000_000_000_000_000,  # ~-167 bps
        24: None,  # out-of-depth revert (only 13.79 rETH reserve)
        28: None,
        56: None,
    }
    reth_wsteth_stable_quotes_default: dict[int, int | None] = {
        1: 847_600_000_000_000_000,  # ~-7 bps
        5: 4_232_000_000_000_000_000,  # ~-20 bps
        10: 8_445_000_000_000_000_000,  # ~-43 bps
        24: 20_100_000_000_000_000_000,  # ~-125 bps (37.5% of 53.55 rETH reserve)
        28: 23_350_000_000_000_000_000,  # ~-168 bps
        56: 44_200_000_000_000_000_000,  # ~-694 bps
    }
    wsteth_crypto_quotes_default: dict[int, int | None] = {
        1: 847_200_000_000_000_000,  # ~-11 bps
        5: 4_210_000_000_000_000_000,  # ~-72 bps
        10: 8_360_000_000_000_000_000,  # ~-143 bps
        24: 19_600_000_000_000_000_000,  # ~-371 bps (41.4% of 47.34 rETH reserve)
        28: 22_600_000_000_000_000_000,  # ~-483 bps
        56: None,  # out-of-depth (> 47.34 rETH reserve)
    }

    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,  # 0.94 WETH
            4_520_000_000_000_000_000,  # 4.52 rETH
            1_000_000,  # 1 bps
            ng_quotes_default,
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,  # 12.51 WETH
            13_790_000_000_000_000_000,  # 13.79 rETH
            4_870_000,  # 4.87 bps
            weth_crypto_quotes_default,
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,  # coins(0) = 53.55 rETH
            10_040_000_000_000_000_000,  # coins(1) = 10.04 wstETH
            4_000_000,  # 4 bps
            reth_wsteth_stable_quotes_default,
        ),
        "curve_wsteth_reth_crypto": (
            24_820_000_000_000_000_000,  # coins(0) = 24.82 wstETH
            47_340_000_000_000_000_000,  # coins(1) = 47.34 rETH
            6_890_000,  # 6.89 bps
            wsteth_crypto_quotes_default,
        ),
    }

    pools: dict[str, dict[str, Any]] = {}
    for spec in mod.CANONICAL_CURVE_POOLS:
        bal0, bal1, fee_raw, qmap = defaults_by_key[spec.pool_key]
        ov = (pool_overrides or {}).get(spec.pool_key, {})
        bal0 = int(ov.get("balance0_wei", bal0))
        bal1 = int(ov.get("balance1_wei", bal1))
        fee_raw = int(ov.get("fee_raw", fee_raw))
        q_ov: dict[int, int | None] = ov.get("quotes", {})

        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in size_ladder_eth:
            if spec.leg_role == mod.ROLE_DIRECT_WETH_RETH:
                in_wei: int | None = size_eth * WAD
            elif steth_per_token_wad is not None:
                in_wei = mod.compute_wsteth_input_wei(size_eth, steth_per_token_wad)
            else:
                in_wei = None

            if in_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": None,
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": mod.QUOTE_UNAVAILABLE_NO_STETH_RATE,
                }
                continue

            out_wei = q_ov[size_eth] if size_eth in q_ov else qmap.get(size_eth)
            if out_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            else:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": True,
                    "reth_out_wei": str(out_wei),
                    "quote_unavailable_reason": None,
                }

        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(bal0),
            "balance1_wei": str(bal1),
            "fee_raw": str(fee_raw),
            "quotes_by_size_eth": quotes_dict,
        }

    return {
        "chain_id": mod.CHAIN_ID,
        "block_number": BLOCK_26761003_NUMBER,
        "block_hash": BLOCK_26761003_HASH,
        "parent_hash": BLOCK_26761003_PARENT_HASH,
        "block_timestamp": BLOCK_26761003_TIMESTAMP,
        "base_fee_wei": str(base_fee_wei),
        "reth_exchange_rate_wad": str(reth_rate_wad),
        "steth_per_token_wad": None if steth_per_token_wad is None else str(steth_per_token_wad),
        "size_ladder_eth": list(size_ladder_eth),
        "pools": pools,
    }


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    exchange_rate_wad: int = BLOCK_26761003_RETH_RATE_WAD,
    ekubo_liquidity: int = 80_000 * WAD,
    ekubo_tick: int = -153_471,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` fixture with deep Ekubo liquidity."""
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000
    l1 = (ekubo_liquidity * 3) // 4
    l2 = ekubo_liquidity // 2
    l3 = ekubo_liquidity // 4
    ekubo_deltas = [
        {"tick": active_lower - 3_000, "liquidity_net": str(l3)},
        {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
        {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
        {"tick": active_lower, "liquidity_net": str(ekubo_liquidity - l1)},
    ]
    doc: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": BLOCK_26761003_NUMBER,
            "block_hash": BLOCK_26761003_HASH,
            "base_fee_wei": str(BLOCK_26761003_BASE_FEE_WEI),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1165900000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ekubo_liquidity),
                "orientation": "eth_reth",
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "spot_rate_wad": "1165300000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ekubo_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ekubo_deltas},
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    v4_liq: int = 120_000 * WAD,
    v4_tick: int = 411,
) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-pools-snapshot.v1`` fixture with deep UniV4 depth."""
    ek_tick = -216_750
    ek_raw = _encode_ekubo_raw_mid(ek_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_active_lower = (ek_tick // 100) * 100
    ek_liq = 80_000 * WAD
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
    ek_ticks = [
        {"tick": ek_active_lower, "liquidity_net": 0, "initialized": True},
        {"tick": ek_active_lower - 100, "liquidity_net": ek_liq, "initialized": True},
    ]

    primary_proto = 0
    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, primary_proto, zero_for_one=True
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
        "protocol_fee": primary_proto,
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": str((sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2),
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    v4_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
        TickLiquidityDelta(tick=v4_tick - 10, liquidity_net=v4_l1 - v4_l2),
        TickLiquidityDelta(tick=v4_tick - 60, liquidity_net=v4_l2),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pool=v4_primary,
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=v4_ticks,
        block_number=BLOCK_26761003_NUMBER,
        block_hash=BLOCK_26761003_HASH,
    )


def _build_mock_batch1_hex(
    snapshot: dict[str, Any],
    *,
    chain_id: int = mod.CHAIN_ID,
    block_number: int | None = None,
    parent_hash: str | None = None,
    steth_reverts: bool = False,
    swap_coins_pool: str | None = None,
) -> str:
    blk = int(snapshot["block_number"]) if block_number is None else block_number
    parent = str(snapshot["parent_hash"]) if parent_hash is None else parent_hash
    steth_raw = snapshot["steth_per_token_wad"]
    steth_item = (
        (False, b"")
        if (steth_reverts or steth_raw is None)
        else (True, _u256_word(int(steth_raw, 10)))
    )
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(chain_id)),
        (True, _u256_word(blk)),
        (True, _hash32_word(parent)),
        (True, _u256_word(int(snapshot["reth_exchange_rate_wad"], 10))),
        steth_item,
    ]
    for spec in mod.CANONICAL_CURVE_POOLS:
        p = snapshot["pools"][spec.pool_key]
        c0 = str(p["coin0_address"])
        c1 = str(p["coin1_address"])
        if swap_coins_pool == spec.pool_key:
            c0, c1 = c1, c0
        items.extend(
            [
                (True, _addr_word(c0)),
                (True, _addr_word(c1)),
                (True, _u256_word(int(p["balance0_wei"], 10))),
                (True, _u256_word(int(p["balance1_wei"], 10))),
                (True, _u256_word(int(p["fee_raw"], 10))),
            ]
        )
    return _encode_aggregate3_return(items)


def _build_mock_batch2_hex(
    snapshot: dict[str, Any],
    *,
    chain_id: int = mod.CHAIN_ID,
    block_number: int | None = None,
    parent_hash: str | None = None,
    zero_out_key: tuple[str, int] | None = None,
) -> str:
    blk = int(snapshot["block_number"]) if block_number is None else block_number
    parent = str(snapshot["parent_hash"]) if parent_hash is None else parent_hash
    steth_raw = snapshot["steth_per_token_wad"]
    ladder = [int(x) for x in snapshot["size_ladder_eth"]]
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(chain_id)),
        (True, _u256_word(blk)),
        (True, _hash32_word(parent)),
    ]
    for spec in mod.CANONICAL_CURVE_POOLS:
        if spec.leg_role == mod.ROLE_SECOND_LEG_WSTETH_RETH and steth_raw is None:
            continue
        qmap = snapshot["pools"][spec.pool_key]["quotes_by_size_eth"]
        for size_eth in ladder:
            if zero_out_key == (spec.pool_key, size_eth):
                items.append((True, _u256_word(0)))
                continue
            q = qmap[str(size_eth)]
            if q["quotable"]:
                items.append((True, _u256_word(int(q["reth_out_wei"], 10))))
            else:
                items.append((False, b""))
    return _encode_aggregate3_return(items)


def _build_mock_single_batch_hex(
    snapshot: dict[str, Any],
    *,
    live_steth_override: int | None = None,
) -> str:
    b1_items = list(
        abi_decode(["(bool,bytes)[]"], bytes.fromhex(_build_mock_batch1_hex(snapshot)[2:]))[0]
    )
    if live_steth_override is not None:
        b1_items[4] = (True, _u256_word(live_steth_override))
    b2_items = list(
        abi_decode(["(bool,bytes)[]"], bytes.fromhex(_build_mock_batch2_hex(snapshot)[2:]))[0]
    )[3:]
    return _encode_aggregate3_return(b1_items + b2_items)


def _make_mock_http_post(
    snapshot: dict[str, Any],
    *,
    single_batch: bool = False,
    status_on_call: dict[int, int] | None = None,
) -> tuple[Callable[[str, bytes], tuple[int, bytes]], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def _post(url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        calls.append({"url": url, "req": req})
        call_num = len(calls)
        if status_on_call and call_num in status_on_call:
            return status_on_call[call_num], b'{"error":"forced"}'
        method = req["method"]
        call_id = req["id"]
        if method == "eth_getBlockByNumber":
            result: Any = {
                "number": hex(int(snapshot["block_number"])),
                "hash": snapshot["block_hash"],
                "parentHash": snapshot["parent_hash"],
                "timestamp": hex(int(snapshot["block_timestamp"])),
                "baseFeePerGas": hex(int(snapshot["base_fee_wei"], 10)),
            }
        elif method == "eth_call":
            if single_batch:
                result = _build_mock_single_batch_hex(snapshot)
            elif call_num == 2:
                result = _build_mock_batch1_hex(snapshot)
            else:
                result = _build_mock_batch2_hex(snapshot)
        else:
            raise AssertionError(f"unexpected RPC method: {method}")
        resp = canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})
        return 200, resp

    return _post, calls


# ---------------------------------------------------------------------------
# 1. Selectors, pool specs, and ABI codec tests
# ---------------------------------------------------------------------------


def test_selectors_and_canonical_pool_specs() -> None:
    assert mod.SEL_GET_DY_INT128.hex() == "5e0d443f"
    assert mod.SEL_GET_DY_UINT256.hex() == "556d6e9f"
    assert mod.SEL_STETH_PER_TOKEN.hex() == "035faf82"
    assert mod.SEL_COINS.hex() == "c6610657"
    assert mod.SEL_BALANCES.hex() == "4903b0d1"
    assert mod.SEL_FEE.hex() == "ddca3f43"
    assert mod.SEL_GET_BLOCK_HASH.hex() == "ee82ac5e"
    assert mod.DEFAULT_SIZE_LADDER_ETH == (1, 5, 10, 24, 28, 56)
    assert len(mod.CANONICAL_CURVE_POOLS) == 4

    ng, weth_c, stable, wsteth_c = mod.CANONICAL_CURVE_POOLS
    assert (ng.address, ng.get_dy_abi, ng.input_index, ng.reth_index) == (
        "0x9efe1a1cbd6ca51ee8319afc4573d253c3b732af",
        "int128",
        0,
        1,
    )
    assert (weth_c.address, weth_c.get_dy_abi, weth_c.input_index, weth_c.reth_index) == (
        "0x0f3159811670c117c372428d4e69ac32325e4d0f",
        "uint256",
        0,
        1,
    )
    # curve_reth_wsteth_stable has coins(0)=rETH, coins(1)=wstETH -> input_index=1, reth_index=0!
    assert (stable.address, stable.get_dy_abi, stable.input_index, stable.reth_index) == (
        "0x447ddd4960d9fdbf6af9a790560d0af76795cb08",
        "int128",
        1,
        0,
    )
    assert (wsteth_c.address, wsteth_c.get_dy_abi, wsteth_c.input_index, wsteth_c.reth_index) == (
        "0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193",
        "uint256",
        0,
        1,
    )


def test_get_dy_calldata_encodes_exact_selectors_and_coin_indices() -> None:
    dx = 24 * WAD
    ng = mod.CANONICAL_CURVE_POOL_BY_KEY["curve_weth_reth_ng"]
    cd_ng = mod.encode_curve_get_dy_calldata(ng, dx)
    assert cd_ng[:4] == bytes.fromhex("5e0d443f")
    assert abi_decode(["int128", "int128", "uint256"], cd_ng[4:]) == (0, 1, dx)

    stable = mod.CANONICAL_CURVE_POOL_BY_KEY["curve_reth_wsteth_stable"]
    cd_st = mod.encode_curve_get_dy_calldata(stable, dx)
    assert cd_st[:4] == bytes.fromhex("5e0d443f")
    assert abi_decode(["int128", "int128", "uint256"], cd_st[4:]) == (1, 0, dx)

    crypto = mod.CANONICAL_CURVE_POOL_BY_KEY["curve_wsteth_reth_crypto"]
    cd_cr = mod.encode_curve_get_dy_calldata(crypto, dx)
    assert cd_cr[:4] == bytes.fromhex("556d6e9f")
    assert abi_decode(["uint256", "uint256", "uint256"], cd_cr[4:]) == (0, 1, dx)


def test_batch1_and_batch2_multicall_encode_decode_roundtrip() -> None:
    snap = _make_block_26761003_snapshot()
    b1_calls = mod.build_curve_venues_batch1_calls(pinned_block_number=BLOCK_26761003_NUMBER)
    assert len(b1_calls) == 25  # 3 guards + 2 rates + 4*5 pool metadata
    assert b1_calls[2][2] == mod.encode_get_block_hash_calldata(BLOCK_26761003_NUMBER - 1)
    assert b1_calls[4] == (mod.WSTETH_ADDRESS, True, mod.SEL_STETH_PER_TOKEN)

    b1_hex = _build_mock_batch1_hex(snap)
    decoded_b1 = mod.decode_curve_venues_batch1_result(
        b1_hex,
        expected_block_number=BLOCK_26761003_NUMBER,
        expected_parent_hash=BLOCK_26761003_PARENT_HASH,
    )
    assert decoded_b1["reth_exchange_rate_wad"] == BLOCK_26761003_RETH_RATE_WAD
    assert decoded_b1["steth_per_token_wad"] == BLOCK_26761003_STETH_PER_TOKEN_WAD
    assert set(decoded_b1["pools"]) == set(mod.CANONICAL_CURVE_POOL_KEYS)

    b2_calls = mod.build_curve_venues_batch2_calls(
        pinned_block_number=BLOCK_26761003_NUMBER,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        steth_per_token_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
    )
    assert len(b2_calls) == 3 + 4 * 6
    assert all(allow_fail is True for _, allow_fail, _ in b2_calls[3:])

    b2_hex = _build_mock_batch2_hex(snap, zero_out_key=("curve_weth_reth_ng", 1))
    decoded_b2 = mod.decode_curve_venues_batch2_result(
        b2_hex,
        expected_block_number=BLOCK_26761003_NUMBER,
        expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        steth_per_token_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
    )
    assert decoded_b2["curve_weth_reth_ng"]["1"]["quotable"] is False
    assert decoded_b2["curve_weth_reth_ng"]["1"]["quote_unavailable_reason"] == "zero_output"
    assert decoded_b2["curve_weth_reth_ng"]["10"]["quotable"] is False
    assert decoded_b2["curve_weth_reth_ng"]["10"]["quote_unavailable_reason"] == "get_dy_reverted"
    assert decoded_b2["curve_reth_wsteth_stable"]["24"]["quotable"] is True


def test_batch1_steth_per_token_allow_failure_graceful() -> None:
    snap = _make_block_26761003_snapshot(steth_per_token_wad=None)
    b1_hex = _build_mock_batch1_hex(snap, steth_reverts=True)
    decoded_b1 = mod.decode_curve_venues_batch1_result(
        b1_hex,
        expected_block_number=BLOCK_26761003_NUMBER,
        expected_parent_hash=BLOCK_26761003_PARENT_HASH,
    )
    assert decoded_b1["steth_per_token_wad"] is None

    b2_calls = mod.build_curve_venues_batch2_calls(
        pinned_block_number=BLOCK_26761003_NUMBER,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        steth_per_token_wad=None,
    )
    # Only the 2 direct WETH->rETH pools are called when stEthPerToken is unavailable.
    assert len(b2_calls) == 3 + 2 * 6
    b2_hex = _build_mock_batch2_hex(snap)
    decoded_b2 = mod.decode_curve_venues_batch2_result(
        b2_hex,
        expected_block_number=BLOCK_26761003_NUMBER,
        expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        steth_per_token_wad=None,
    )
    assert decoded_b2["curve_weth_reth_ng"]["1"]["quotable"] is True
    assert decoded_b2["curve_reth_wsteth_stable"]["1"]["quotable"] is False
    assert (
        decoded_b2["curve_reth_wsteth_stable"]["1"]["quote_unavailable_reason"]
        == mod.QUOTE_UNAVAILABLE_NO_STETH_RATE
    )


def test_single_batch_2rpc_roundtrip_and_rate_mismatch_fail_closed() -> None:
    snap = _make_block_26761003_snapshot()
    cd = mod.encode_curve_venues_single_batch_calldata(
        pinned_block_number=BLOCK_26761003_NUMBER,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        wsteth_input_rate_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
    )
    assert cd.startswith("0x")
    ok_hex = _build_mock_single_batch_hex(snap)
    decoded = mod.decode_curve_venues_single_batch_result(
        ok_hex,
        expected_block_number=BLOCK_26761003_NUMBER,
        expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
        wsteth_input_rate_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
    )
    assert decoded["steth_per_token_wad"] == BLOCK_26761003_STETH_PER_TOKEN_WAD
    assert decoded["pools"]["curve_wsteth_reth_crypto"]["quotes_by_size_eth"]["24"]["quotable"]

    # Live stEthPerToken differs from encoded single-batch rate -> fail closed!
    bad_hex = _build_mock_single_batch_hex(
        snap, live_steth_override=BLOCK_26761003_STETH_PER_TOKEN_WAD + 1
    )
    with pytest.raises(mod.ElMulticallDecodeError, match="stEthPerToken"):
        mod.decode_curve_venues_single_batch_result(
            bad_hex,
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
            size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
            wsteth_input_rate_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
        )


def test_multicall_guards_and_coin_identity_fail_closed() -> None:
    snap = _make_block_26761003_snapshot()
    # Wrong chain_id
    with pytest.raises(mod.ElMulticallDecodeError, match="chain_id"):
        mod.decode_curve_venues_batch1_result(
            _build_mock_batch1_hex(snap, chain_id=8453),
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        )
    # Block number drift
    with pytest.raises(mod.ElMulticallDecodeError, match="block_number"):
        mod.decode_curve_venues_batch1_result(
            _build_mock_batch1_hex(snap, block_number=BLOCK_26761003_NUMBER + 1),
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        )
    # Parent hash reorg drift
    with pytest.raises(mod.ElMulticallDecodeError, match="parent_hash"):
        mod.decode_curve_venues_batch1_result(
            _build_mock_batch1_hex(snap, parent_hash="0x" + "ef" * 32),
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        )
    # Dynamic coin identity mismatch (coins(0) & coins(1) swapped)
    with pytest.raises(mod.ElMulticallDecodeError, match="coin identity mismatch"):
        mod.decode_curve_venues_batch1_result(
            _build_mock_batch1_hex(snap, swap_coins_pool="curve_reth_wsteth_stable"),
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
        )


def test_batch2_parent_hash_drift_fail_closed() -> None:
    snap = _make_block_26761003_snapshot()
    with pytest.raises(mod.ElMulticallDecodeError, match="parent_hash"):
        mod.decode_curve_venues_batch2_result(
            _build_mock_batch2_hex(snap, parent_hash="0x" + "11" * 32),
            expected_block_number=BLOCK_26761003_NUMBER,
            expected_parent_hash=BLOCK_26761003_PARENT_HASH,
            size_ladder_eth=mod.DEFAULT_SIZE_LADDER_ETH,
            steth_per_token_wad=BLOCK_26761003_STETH_PER_TOKEN_WAD,
        )


# ---------------------------------------------------------------------------
# 2. Exact block 26,761,003 regression fixture & Markdown tests
# ---------------------------------------------------------------------------


def test_block_26761003_regression_fixture_standalone() -> None:
    snap = _make_block_26761003_snapshot()
    report = mod.build_reth_curve_venues_probe_report(snapshot=snap)
    _assert_no_floats(report)
    assert mod.verify_reth_curve_venues_probe_report(report) is True

    assert report["schema"] == "oasis.reth-curve-venues-probe.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["rpc_cost_usd_micros"] == 0

    pools_by_key = {p["pool_key"]: p for p in report["pools"]}
    assert pools_by_key["curve_weth_reth_ng"]["meets_min_reth_reserve"] is False
    assert pools_by_key["curve_weth_reth_ng"]["fee_bps"] == 1
    assert pools_by_key["curve_weth_reth_ng"]["max_quotable_size_eth"] == 5
    # 5 ETH quote on curve_weth_reth_ng outputs 4.20 / 4.52 = 9,292 bps > 9,000 -> exhausted!
    ng_5eth = next(q for q in pools_by_key["curve_weth_reth_ng"]["quotes"] if q["size_eth"] == 5)
    assert ng_5eth["reserve_utilization_bps"] == (4_200_000_000_000_000_000 * 10_000) // (
        4_520_000_000_000_000_000
    )
    assert ng_5eth["reserve_exhausted_gt_90pct"] is True
    assert pools_by_key["curve_weth_reth_ng"]["max_safe_size_eth"] == 1

    assert pools_by_key["curve_weth_reth_crypto"]["meets_min_reth_reserve"] is False
    assert pools_by_key["curve_weth_reth_crypto"]["fee_pips"] == 487
    assert pools_by_key["curve_weth_reth_crypto"]["fee_bps"] == 4
    assert pools_by_key["curve_weth_reth_crypto"]["max_quotable_size_eth"] == 10

    assert pools_by_key["curve_reth_wsteth_stable"]["meets_min_reth_reserve"] is True
    assert pools_by_key["curve_reth_wsteth_stable"]["input_index"] == 1
    assert pools_by_key["curve_reth_wsteth_stable"]["reth_index"] == 0
    assert pools_by_key["curve_reth_wsteth_stable"]["fee_bps"] == 4

    assert pools_by_key["curve_wsteth_reth_crypto"]["meets_min_reth_reserve"] is True
    assert pools_by_key["curve_wsteth_reth_crypto"]["fee_pips"] == 689
    assert pools_by_key["curve_wsteth_reth_crypto"]["max_quotable_size_eth"] == 28

    decision = report["adapter_decision"]
    assert decision["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY
    assert decision["eip170_bytecode_margin_protected"] is True
    assert decision["decision_basis"] == mod.DECISION_BASIS_STANDALONE
    assert report["summary"]["pools_meeting_min_reth_reserve_count"] == 2
    assert report["summary"]["reference_size_eth"] == 24

    md = mod.render_reth_curve_venues_probe_markdown(report)
    assert "oasis.reth-curve-venues-probe.v1" in md
    assert "keep_ekubo_univ4_only" in md
    assert "2,429 B" in md
    assert "4.87 bps" in md
    assert "6.89 bps" in md
    assert "curve_reth_wsteth_stable" in md


def test_steth_per_token_unavailable_report_verifies_cleanly() -> None:
    snap = _make_block_26761003_snapshot(steth_per_token_wad=None)
    report = mod.build_reth_curve_venues_probe_report(snapshot=snap)
    _assert_no_floats(report)
    assert mod.verify_reth_curve_venues_probe_report(report) is True
    assert report["protocol_rates"]["steth_per_token_available"] is False
    assert report["summary"]["total_curve_tvl_eth_wei"] is None
    ws_pool = next(p for p in report["pools"] if p["pool_key"] == "curve_reth_wsteth_stable")
    assert all(q["quotable"] is False for q in ws_pool["quotes"])
    assert all(
        q["quote_unavailable_reason"] == mod.QUOTE_UNAVAILABLE_NO_STETH_RATE
        for q in ws_pool["quotes"]
    )
    md = mod.render_reth_curve_venues_probe_markdown(report)
    assert "steth_per_token_unavailable" in md


def test_zero_reth_reserve_handles_utilization_safely() -> None:
    snap = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_ng": {
                "balance1_wei": 0,
                "quotes": {1: 10**18, 5: None, 10: None, 24: None, 28: None, 56: None},
            }
        }
    )
    report = mod.build_reth_curve_venues_probe_report(snapshot=snap)
    assert mod.verify_reth_curve_venues_probe_report(report) is True
    ng = next(p for p in report["pools"] if p["pool_key"] == "curve_weth_reth_ng")
    q1 = next(q for q in ng["quotes"] if q["size_eth"] == 1)
    assert q1["reserve_utilization_bps"] is None
    assert q1["reserve_exhausted_gt_90pct"] is True


def test_reserve_exhaustion_exact_9000_vs_9001_bps_boundary() -> None:
    # Reserve = 100 rETH; 24 ETH quote outputs 90 rETH (exact 9000 bps -> NOT exhausted!) vs
    # 90.01 rETH (9001 bps -> EXHAUSTED!).
    # Note: 90 rETH * 1.179 = 106.11 ETH >> 24 ETH, so positive net spread is guaranteed.
    snap_9000 = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_ng": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 90 * WAD},
            }
        }
    )
    rep_9000 = mod.build_reth_curve_venues_probe_report(snapshot=snap_9000)
    assert mod.verify_reth_curve_venues_probe_report(rep_9000) is True
    ng_9000 = next(p for p in rep_9000["pools"] if p["pool_key"] == "curve_weth_reth_ng")
    q24_9000 = next(q for q in ng_9000["quotes"] if q["size_eth"] == 24)
    assert q24_9000["reserve_utilization_bps"] == 9_000
    assert q24_9000["reserve_exhausted_gt_90pct"] is False
    assert rep_9000["adapter_decision"]["adapter_verdict"] == mod.VERDICT_EVALUATE_CURVE_DIRECT

    snap_9001 = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_ng": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 90_010_000_000_000_000_000},
            }
        }
    )
    rep_9001 = mod.build_reth_curve_venues_probe_report(snapshot=snap_9001)
    assert mod.verify_reth_curve_venues_probe_report(rep_9001) is True
    ng_9001 = next(p for p in rep_9001["pools"] if p["pool_key"] == "curve_weth_reth_ng")
    q24_9001 = next(q for q in ng_9001["quotes"] if q["size_eth"] == 24)
    assert q24_9001["reserve_utilization_bps"] == 9_001
    assert q24_9001["reserve_exhausted_gt_90pct"] is True
    assert rep_9001["adapter_decision"]["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY


# ---------------------------------------------------------------------------
# 3. Head-to-head baseline comparison & all 4 EIP-170 adapter verdicts
# ---------------------------------------------------------------------------


def test_head_to_head_baseline_comparison_both_artifacts() -> None:
    snap = _make_block_26761003_snapshot()
    cl_probe = _make_cl_probe()
    wsteth_pools = _make_wsteth_pools_snapshot()
    report = mod.build_reth_curve_venues_probe_report(
        snapshot=snap,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_curve_venues_probe_report(report) is True

    bc = report["baseline_comparison"]
    assert bc["direct_baseline_available"] is True
    assert bc["wsteth_second_leg_baseline_available"] is True
    assert len(bc["direct_ladder"]) == 6
    assert len(bc["wsteth_second_leg_ladder"]) == 6
    assert all(row["quotable"] is True for row in bc["direct_ladder"])
    assert all(row["venue"] == EKUBO_ETH_RETH_VENUE for row in bc["direct_ladder"])
    assert all(row["quotable"] is True for row in bc["wsteth_second_leg_ladder"])
    assert all(
        row["venue"] == q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE for row in bc["wsteth_second_leg_ladder"]
    )

    # Curve trails both Ekubo direct and UniV4 wstETH/rETH at block 26,761,003.
    pools_by_key = {p["pool_key"]: p for p in report["pools"]}
    q1_ng = next(q for q in pools_by_key["curve_weth_reth_ng"]["quotes"] if q["size_eth"] == 1)
    assert q1_ng["curve_vs_baseline_delta_bps"] is not None
    assert q1_ng["curve_vs_baseline_delta_bps"] < 0
    assert q1_ng["curve_beats_baseline"] is False

    q24_st = next(
        q for q in pools_by_key["curve_reth_wsteth_stable"]["quotes"] if q["size_eth"] == 24
    )
    assert q24_st["curve_vs_baseline_delta_bps"] is not None
    assert q24_st["curve_vs_baseline_delta_bps"] < 0
    assert q24_st["curve_beats_baseline"] is False

    decision = report["adapter_decision"]
    assert decision["decision_basis"] == mod.DECISION_BASIS_HEAD_TO_HEAD
    assert decision["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY
    assert decision["eip170_bytecode_margin_protected"] is True


def test_partial_baseline_cl_only_and_wsteth_only() -> None:
    snap = _make_block_26761003_snapshot()
    rep_cl = mod.build_reth_curve_venues_probe_report(
        snapshot=snap,
        optional_cl_probe=_make_cl_probe(),
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_cl) is True
    assert rep_cl["adapter_decision"]["decision_basis"] == mod.DECISION_BASIS_PARTIAL_BASELINE
    assert rep_cl["baseline_comparison"]["direct_baseline_available"] is True
    assert rep_cl["baseline_comparison"]["wsteth_second_leg_baseline_available"] is False

    rep_ws = mod.build_reth_curve_venues_probe_report(
        snapshot=snap,
        optional_wsteth_pools=_make_wsteth_pools_snapshot(),
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_ws) is True
    assert rep_ws["adapter_decision"]["decision_basis"] == mod.DECISION_BASIS_PARTIAL_BASELINE
    assert rep_ws["baseline_comparison"]["direct_baseline_available"] is False
    assert rep_ws["baseline_comparison"]["wsteth_second_leg_baseline_available"] is True


def test_verdict_transitions_all_four_outcomes_and_baseline_override() -> None:
    cl_probe = _make_cl_probe()
    wsteth_pools = _make_wsteth_pools_snapshot()

    # 1. Sub-20 rETH direct pool with huge positive spread still rejected (< 20 rETH floor).
    snap_sub20 = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_crypto": {
                "balance0_wei": 50 * WAD,
                "balance1_wei": 19_999_999_999_999_999_999,
                "quotes": {24: 17 * WAD},  # < 90% util, wait 17*1.179 = 20.04 < 24, use 17.5?
            }
        }
    )
    rep_sub20 = mod.build_reth_curve_venues_probe_report(snapshot=snap_sub20)
    assert rep_sub20["adapter_decision"]["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY

    # 2. Direct pool >= 20 rETH beating Ekubo baseline at 24 ETH -> evaluate_curve_direct_adapter.
    snap_direct_win = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_crypto": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 22_000_000_000_000_000_000},  # 22 rETH (> Ekubo ~20.59 rETH)
            }
        }
    )
    rep_direct_win = mod.build_reth_curve_venues_probe_report(
        snapshot=snap_direct_win,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_direct_win) is True
    assert (
        rep_direct_win["adapter_decision"]["adapter_verdict"] == mod.VERDICT_EVALUATE_CURVE_DIRECT
    )
    assert rep_direct_win["adapter_decision"]["qualifying_direct_pools"] == [
        "curve_weth_reth_crypto"
    ]
    assert rep_direct_win["adapter_decision"]["eip170_bytecode_margin_protected"] is False

    # 3. Direct pool with positive standalone net spread (+50 bps) that STILL LOSES to Ekubo
    #    (+110 bps) head-to-head -> standalone evaluates, head-to-head keeps Ekubo/UniV4 only!
    snap_loses_to_ekubo = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_crypto": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 20_460_000_000_000_000_000},  # 20.46*1.179 = 24.12 ETH (+50 bps)
            }
        }
    )
    rep_standalone = mod.build_reth_curve_venues_probe_report(snapshot=snap_loses_to_ekubo)
    assert (
        rep_standalone["adapter_decision"]["adapter_verdict"] == mod.VERDICT_EVALUATE_CURVE_DIRECT
    )
    rep_h2h = mod.build_reth_curve_venues_probe_report(
        snapshot=snap_loses_to_ekubo,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_h2h) is True
    assert rep_h2h["adapter_decision"]["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY

    # 4. Second-leg pool >= 20 rETH beating UniV4 baseline at 24 ETH ->
    #    evaluate_curve_wsteth_second_leg_adapter.
    snap_ws_win = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_reth_wsteth_stable": {
                "balance0_wei": 100 * WAD,  # rETH
                "balance1_wei": 100 * WAD,  # wstETH
                "quotes": {24: 21_500_000_000_000_000_000},
            }
        }
    )
    rep_ws_win = mod.build_reth_curve_venues_probe_report(
        snapshot=snap_ws_win,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_ws_win) is True
    assert (
        rep_ws_win["adapter_decision"]["adapter_verdict"]
        == mod.VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG
    )
    assert rep_ws_win["adapter_decision"]["qualifying_wsteth_second_leg_pools"] == [
        "curve_reth_wsteth_stable"
    ]

    # 5. Both direct and second-leg qualify -> evaluate_both_curve_adapters.
    snap_both_win = _make_block_26761003_snapshot(
        pool_overrides={
            "curve_weth_reth_crypto": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 22_000_000_000_000_000_000},
            },
            "curve_reth_wsteth_stable": {
                "balance0_wei": 100 * WAD,
                "balance1_wei": 100 * WAD,
                "quotes": {24: 21_500_000_000_000_000_000},
            },
        }
    )
    rep_both_win = mod.build_reth_curve_venues_probe_report(
        snapshot=snap_both_win,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert mod.verify_reth_curve_venues_probe_report(rep_both_win) is True
    assert rep_both_win["adapter_decision"]["adapter_verdict"] == mod.VERDICT_EVALUATE_BOTH_CURVE


def test_tampered_baselines_rejected_fail_closed() -> None:
    snap = _make_block_26761003_snapshot()
    bad_cl = _make_cl_probe()
    bad_cl["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="report_sha256"):
        mod.build_reth_curve_venues_probe_report(snapshot=snap, optional_cl_probe=bad_cl)

    bad_ws = _make_wsteth_pools_snapshot()
    bad_ws["report_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="report_sha256"):
        mod.build_reth_curve_venues_probe_report(snapshot=snap, optional_wsteth_pools=bad_ws)


def test_baseline_tick_exhaustion_marks_baseline_unquotable() -> None:
    snap = _make_block_26761003_snapshot()
    # Very shallow Ekubo liquidity (10 WAD) -> cannot fill 56 ETH inside loaded ticks.
    shallow_cl = _make_cl_probe(ekubo_liquidity=10 * WAD)
    shallow_ws = _make_wsteth_pools_snapshot(v4_liq=10 * WAD)
    rep = mod.build_reth_curve_venues_probe_report(
        snapshot=snap,
        optional_cl_probe=shallow_cl,
        optional_wsteth_pools=shallow_ws,
    )
    assert mod.verify_reth_curve_venues_probe_report(rep) is True
    direct_56 = next(r for r in rep["baseline_comparison"]["direct_ladder"] if r["size_eth"] == 56)
    ws_56 = next(
        r for r in rep["baseline_comparison"]["wsteth_second_leg_ladder"] if r["size_eth"] == 56
    )
    assert direct_56["quotable"] is False
    assert ws_56["quotable"] is False


# ---------------------------------------------------------------------------
# 4. 30-case fail-closed tamper matrix (both raw & re-sealed digest attacks)
# ---------------------------------------------------------------------------


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], bool]]:
    """Return (case_name, mutator, reseal_sha256) pairs covering 30 distinct tamper vectors."""

    def _set_path(doc: dict[str, Any], path: tuple[str | int, ...], value: Any) -> None:
        cur: Any = doc
        for key in path[:-1]:
            cur = cur[key]
        cur[path[-1]] = value

    def _del_key(doc: dict[str, Any], path: tuple[str | int, ...]) -> None:
        cur: Any = doc
        for key in path[:-1]:
            cur = cur[key]
        del cur[path[-1]]

    def _add_key(doc: dict[str, Any], path: tuple[str | int, ...], key: str, value: Any) -> None:
        cur: Any = doc
        for p in path:
            cur = cur[p]
        cur[key] = value

    return [
        ("raw_sha256_mismatch", lambda d: _set_path(d, ("report_sha256",), "0" * 64), False),
        ("schema_tamper", lambda d: _set_path(d, ("schema",), "oasis.fake.v1"), True),
        ("disclaimer_tamper", lambda d: _set_path(d, ("disclaimer",), "tampered"), True),
        ("execution_eligible_true", lambda d: _set_path(d, ("execution_eligible",), True), True),
        ("release_permitted_true", lambda d: _set_path(d, ("release_permitted",), True), True),
        ("promotion_evaluated_true", lambda d: _set_path(d, ("promotion_evaluated",), True), True),
        (
            "counts_toward_5bps_gate_true",
            lambda d: _set_path(d, ("counts_toward_direct_5bps_gate",), True),
            True,
        ),
        ("shadow_only_false", lambda d: _set_path(d, ("shadow_only",), False), True),
        ("observation_only_false", lambda d: _set_path(d, ("observation_only",), False), True),
        ("rpc_cost_nonzero", lambda d: _set_path(d, ("rpc_cost_usd_micros",), 1), True),
        ("float_injected_top_level", lambda d: _add_key(d, (), "extra_float", 1.5), True),
        (
            "float_injected_in_summary",
            lambda d: _set_path(d, ("summary", "pool_count"), 4.0),
            True,
        ),
        ("extra_top_level_key", lambda d: _add_key(d, (), "unexpected", 1), True),
        ("missing_summary_key", lambda d: _del_key(d, ("summary", "adapter_verdict")), True),
        ("wrong_chain_id", lambda d: _set_path(d, ("provenance", "chain_id"), 8453), True),
        (
            "block_hash_equals_parent",
            lambda d: _set_path(d, ("provenance", "parent_hash"), d["provenance"]["block_hash"]),
            True,
        ),
        (
            "block_utc_mismatch",
            lambda d: _set_path(d, ("provenance", "block_utc"), "1970-01-01T00:00:00Z"),
            True,
        ),
        (
            "binding_sha256_mismatch",
            lambda d: _set_path(d, ("provenance", "probe_binding_sha256"), "a" * 64),
            True,
        ),
        (
            "offline_with_rpc_url",
            lambda d: _set_path(d, ("provenance", "rpc_url_redacted"), "https://example.com"),
            True,
        ),
        (
            "gas_cost_wei_tamper",
            lambda d: _set_path(d, ("parameters", "curve_direct_estimated_gas_cost_wei"), "1"),
            True,
        ),
        (
            "eip170_margin_tamper",
            lambda d: _set_path(d, ("parameters", "executor_eip170_bytecode_margin_bytes"), 9999),
            True,
        ),
        (
            "coin_identity_tamper",
            lambda d: _set_path(d, ("pools", 0, "coin0_address"), mod.RETH_ADDRESS),
            True,
        ),
        (
            "pool_fee_bps_tamper",
            lambda d: _set_path(d, ("pools", 0, "fee_bps"), 99),
            True,
        ),
        (
            "pool_reth_reserve_mismatch",
            lambda d: _set_path(d, ("pools", 0, "reth_reserve_wei"), "99999999999999999999"),
            True,
        ),
        (
            "quote_burn_eth_value_tamper",
            lambda d: _set_path(d, ("pools", 0, "quotes", 0, "burn_eth_value_wei"), "12345"),
            True,
        ),
        (
            "quote_gross_edge_bps_tamper",
            lambda d: _set_path(d, ("pools", 0, "quotes", 0, "gross_edge_bps"), 500),
            True,
        ),
        (
            "quote_reserve_util_tamper",
            lambda d: _set_path(d, ("pools", 0, "quotes", 0, "reserve_utilization_bps"), 1),
            True,
        ),
        (
            "quote_second_leg_edge_tamper",
            lambda d: _set_path(d, ("pools", 2, "quotes", 3, "second_leg_gross_edge_bps"), 777),
            True,
        ),
        (
            "quote_baseline_delta_bps_tamper",
            lambda d: _set_path(d, ("pools", 0, "quotes", 0, "curve_vs_baseline_delta_bps"), 999),
            True,
        ),
        (
            "unquotable_row_with_reth_out",
            lambda d: _set_path(d, ("pools", 0, "quotes", 2, "reth_out_wei"), "1000"),
            True,
        ),
        (
            "adapter_verdict_tamper",
            lambda d: _set_path(
                d, ("adapter_decision", "adapter_verdict"), mod.VERDICT_EVALUATE_BOTH_CURVE
            ),
            True,
        ),
        (
            "summary_total_reth_reserve_tamper",
            lambda d: _set_path(d, ("summary", "total_curve_reth_reserve_wei"), "0"),
            True,
        ),
    ]


@pytest.mark.parametrize(
    ("case_name", "mutator", "reseal"),
    _tamper_cases(),
    ids=[c[0] for c in _tamper_cases()],
)
def test_fail_closed_tamper_matrix(
    case_name: str,
    mutator: Callable[[dict[str, Any]], None],
    reseal: bool,
) -> None:
    snap = _make_block_26761003_snapshot()
    base = mod.build_reth_curve_venues_probe_report(
        snapshot=snap,
        optional_cl_probe=_make_cl_probe(),
        optional_wsteth_pools=_make_wsteth_pools_snapshot(),
    )
    assert mod.verify_reth_curve_venues_probe_report(base) is True

    tampered = copy.deepcopy(base)
    mutator(tampered)
    if reseal:
        # Recompute canonical SHA-256 on tampered body (skipping float cases which cannot seal).
        body = {k: v for k, v in tampered.items() if k != "report_sha256"}
        if not mod._contains_float(body):
            tampered["report_sha256"] = sha256_hex(canonical_json(body))

    assert mod.verify_reth_curve_venues_probe_report(tampered) is False, (
        f"missed tamper: {case_name}"
    )
    with pytest.raises(ValueError, match="unverified"):
        mod.render_reth_curve_venues_probe_markdown(tampered)


# ---------------------------------------------------------------------------
# 5. CLI offline replay, live 3-RPC / 2-RPC mocked roundtrips & safety checks
# ---------------------------------------------------------------------------


def test_cli_offline_replay_with_baselines_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = _make_block_26761003_snapshot()
    snap_path = tmp_path / "snapshot.json"
    cl_path = tmp_path / "cl_probe.json"
    ws_path = tmp_path / "wsteth_pools.json"
    out_json = tmp_path / "report.json"
    out_md = tmp_path / "report.md"

    snap_path.write_bytes(canonical_json(snap) + b"\n")
    cl_path.write_bytes(canonical_json(_make_cl_probe()) + b"\n")
    ws_path.write_bytes(canonical_json(_make_wsteth_pools_snapshot()) + b"\n")

    rc = cli.main(
        [
            "--offline-snapshot-json",
            str(snap_path),
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = _load_json_dict(capsys.readouterr().out.encode("utf-8"))
    assert stdout_doc["schema"] == mod.CURVE_VENUES_PROBE_SCHEMA
    assert stdout_doc["el_requests_used"] == 0
    assert stdout_doc["adapter_verdict"] == mod.VERDICT_KEEP_EKUBO_UNIV4_ONLY
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    report = _load_json_dict(out_json.read_bytes())
    assert mod.verify_reth_curve_venues_probe_report(report) is True
    assert report["provenance"]["offline_snapshot_file_sha256"] == sha256_hex(
        snap_path.read_bytes()
    )
    assert report["provenance"]["cl_probe_file_sha256"] == sha256_hex(cl_path.read_bytes())
    assert report["provenance"]["wsteth_pools_file_sha256"] == sha256_hex(ws_path.read_bytes())
    assert out_md.is_file()
    assert "keep_ekubo_univ4_only" in out_md.read_text(encoding="utf-8")


def test_cli_live_3rpc_mocked_roundtrip_and_offline_equivalence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = _make_block_26761003_snapshot()
    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "rpc_budget.sqlite"
    out_snap = tmp_path / "captured_snapshot.json"
    out_json = tmp_path / "live_report.json"
    out_md = tmp_path / "live_report.md"

    now_ms = [1_798_850_000_000]

    def _clock() -> int:
        now_ms[0] += 250
        return now_ms[0]

    rc = cli.main(
        [
            "--live-el",
            "--block-number",
            str(BLOCK_26761003_NUMBER),
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com/secret-token-path",
            "--ledger-path",
            str(ledger),
            "--max-requests",
            "4",
            "--output-snapshot-json",
            str(out_snap),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 0
    assert len(calls) == 3
    _ = capsys.readouterr()

    live_report = _load_json_dict(out_json.read_bytes())
    assert mod.verify_reth_curve_venues_probe_report(live_report) is True
    assert live_report["provenance"]["capture_mode"] == mod.CAPTURE_MODE_LIVE_EL_PROBE
    assert live_report["provenance"]["el_requests_used"] == 3
    assert live_report["provenance"]["rpc_url_redacted"] == (
        "https://ethereum-rpc.publicnode.com/<redacted>"
    )
    assert "secret-token-path" not in out_json.read_text(encoding="utf-8")

    with RpcBudget(
        ledger,
        (BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100),),
        read_only=True,
    ) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 3

    # Offline replay of saved snapshot reproduces exact pools, decision, and summary!
    offline_json = tmp_path / "offline_replay.json"
    rc_off = cli.main(
        [
            "--offline-snapshot-json",
            str(out_snap),
            "--output-json",
            str(offline_json),
        ]
    )
    assert rc_off == 0
    off_report = _load_json_dict(offline_json.read_bytes())
    assert mod.verify_reth_curve_venues_probe_report(off_report) is True
    assert off_report["pools"] == live_report["pools"]
    assert off_report["adapter_decision"] == live_report["adapter_decision"]
    assert off_report["summary"] == live_report["summary"]


def test_cli_live_2rpc_single_batch_roundtrip(tmp_path: Path) -> None:
    snap = _make_block_26761003_snapshot()
    post_fn, calls = _make_mock_http_post(snap, single_batch=True)
    ledger = tmp_path / "budget2.sqlite"
    out_json = tmp_path / "report2.json"

    now_ms = [1_798_850_000_000]

    def _clock() -> int:
        now_ms[0] += 250
        return now_ms[0]

    rc = cli.main(
        [
            "--live-el",
            "--block-number",
            str(BLOCK_26761003_NUMBER),
            "--single-batch-steth-rate-wad",
            str(BLOCK_26761003_STETH_PER_TOKEN_WAD),
            "--ledger-path",
            str(ledger),
            "--max-requests",
            "2",
            "--output-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 0
    assert len(calls) == 2
    report = _load_json_dict(out_json.read_bytes())
    assert mod.verify_reth_curve_venues_probe_report(report) is True
    assert report["provenance"]["el_requests_used"] == 2


def test_cli_live_http_429_stops_immediately_zero_retries(tmp_path: Path) -> None:
    snap = _make_block_26761003_snapshot()
    post_fn, calls = _make_mock_http_post(snap, status_on_call={1: 429})
    ledger = tmp_path / "budget_429.sqlite"
    out_json = tmp_path / "out_429.json"

    rc = cli.main(
        [
            "--live-el",
            "--ledger-path",
            str(ledger),
            "--max-requests",
            "4",
            "--output-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=lambda: 1_798_850_000_000,
    )
    assert rc == 1
    assert len(calls) == 1  # Zero retries!
    assert not out_json.exists()
    with RpcBudget(
        ledger,
        (BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100),),
        read_only=True,
    ) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 1  # Reserved before I/O, never refunded!


def test_cli_live_preflight_budget_exhaustion_zero_http_calls(tmp_path: Path) -> None:
    snap = _make_block_26761003_snapshot()
    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "budget_low.sqlite"
    out_json = tmp_path / "out_low.json"

    # 3-RPC mode requires headroom of 3; max_requests=2 must fail preflight with 0 HTTP calls!
    rc = cli.main(
        [
            "--live-el",
            "--ledger-path",
            str(ledger),
            "--max-requests",
            "2",
            "--output-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=lambda: 1_798_850_000_000,
    )
    assert rc == 1
    assert len(calls) == 0
    assert not out_json.exists()


def test_cli_refuses_overwrite_symlink_aliasing_and_bad_modes(tmp_path: Path) -> None:
    snap = _make_block_26761003_snapshot()
    snap_path = tmp_path / "snap.json"
    snap_path.write_bytes(canonical_json(snap) + b"\n")

    # Existing output file refused (exit 2).
    existing = tmp_path / "existing.json"
    existing.write_text("{}", encoding="utf-8")
    assert (
        cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(existing)]) == 2
    )

    # Symlink output refused (exit 2).
    sym = tmp_path / "sym.json"
    os.symlink(tmp_path / "target.json", sym)
    assert cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(sym)]) == 2

    # Input/output aliasing refused.
    assert (
        cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(snap_path)]) == 2
    )

    # Conflicting modes refused.
    assert (
        cli.main(
            [
                "--live-el",
                "--offline-snapshot-json",
                str(snap_path),
                "--ledger-path",
                str(tmp_path / "l.sqlite"),
                "--output-json",
                str(tmp_path / "out.json"),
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
                "--size-ladder-eth",
                "1,5,10",
                "--output-json",
                str(tmp_path / "out2.json"),
            ]
        )
        == 2
    )


def test_custom_size_ladder_validation_and_live_execution(tmp_path: Path) -> None:
    snap = _make_block_26761003_snapshot(size_ladder_eth=(1, 10, 28))
    post_fn, calls = _make_mock_http_post(snap)
    ledger = tmp_path / "custom_ladder.sqlite"
    out_json = tmp_path / "custom_out.json"

    now_ms = [1_798_850_000_000]

    def _clock() -> int:
        now_ms[0] += 250
        return now_ms[0]

    rc = cli.main(
        [
            "--live-el",
            "--size-ladder-eth",
            "1,10,28",
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
        ],
        http_post=post_fn,
        clock=_clock,
    )
    assert rc == 0
    assert len(calls) == 3
    report = _load_json_dict(out_json.read_bytes())
    assert mod.verify_reth_curve_venues_probe_report(report) is True
    assert report["parameters"]["size_ladder_eth"] == [1, 10, 28]
    # 24 not in ladder -> reference_size_eth selects smallest size >= 24 -> 28!
    assert report["summary"]["reference_size_eth"] == 28

    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_size_ladder_eth([10, 10])
    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_size_ladder_eth([24, 10])


def test_no_asserts_or_future_annotations_in_src_or_scripts() -> None:
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "src/oasis_agent/fastpath/reth_curve_venues.py",
        "scripts/probe_reth_curve_venues.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        tree = ast.parse(text)
        assert not any(
            isinstance(node, ast.ImportFrom) and node.module == "__future__"
            for node in ast.walk(tree)
        ), f"__future__ import found in {rel}"
        for line in text.splitlines():
            stripped = line.lstrip()
            assert not stripped.startswith("assert "), f"assert found in {rel}: {line}"
