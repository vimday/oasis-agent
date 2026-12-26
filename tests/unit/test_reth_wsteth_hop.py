"""Offline unit & CLI tests for ETH -> wstETH -> rETH 2-hop receipt attribution.

All receipts, panels, and forward-shadow bundles are 100% synthetic — zero network calls,
zero RPC requests, zero private keys.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    compute_panel_sha256,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_shadow_monitor import SHADOW_REPORT_SCHEMA, build_shadow_report
from oasis_agent.fastpath.reth_wsteth_hop import (
    DIRECT_ETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID_PREFIX,
    ERC20_TRANSFER_TOPIC0,
    ETH_IN_UNIT,
    RETH_AMOUNT_UNIT,
    ROUTE_CLASS_DIRECT_ETH_RETH,
    ROUTE_CLASS_INVENTORY_ONLY,
    ROUTE_CLASS_OTHER_MULTI_VENUE,
    ROUTE_CLASS_UNVERIFIED_CONSERVATION,
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV3_SWAP_TOPIC0,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_AMOUNT_UNIT,
    WSTETH_HOP_ANALYSIS_SCHEMA,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
    WstethTwoHopAttribution,
    decode_wsteth_two_hop_burn_receipt,
    summarize_wsteth_hop_attributions,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import analyze_reth_wsteth_hops as cli
from tests.unit import test_reth_forward_replay as forward_replay_tests

# Synthetic mainnet-like pool IDs and actor addresses (low-entropy hex to stay non-secret).
EKUBO_WSTETH_POOL_ID = EKUBO_ETH_WSTETH_POOL_ID_PREFIX + "00" * 28
EKUBO_ALT_WSTETH_POOL_ID = "0x" + "ab" * 32
UNIV4_ALT_WSTETH_POOL_ID = "0x" + "cd" * 32
EKUBO_FOREIGN_POOL_ID = "0x" + "44" * 32
UNIV4_FOREIGN_POOL_ID = "0x" + "55" * 32
UNIV3_POOL = "0x" + "33" * 20
USDC_TOKEN = "0x" + "a0" * 20

BURNER = "0x" + "11" * 20
ROUTER = "0x" + "22" * 20
CALLER = "0x" + "77" * 20
TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"

Q96 = 1 << 96
BLOCK_BASE = 26_712_528
TS_BASE = 1_798_264_000


def _tx(n: int) -> str:
    return f"0x{n:064x}"


def _bhash(block: int) -> str:
    return f"0x{block:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _int_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _addr_topic(address: str) -> str:
    return "0x" + "00" * 12 + address[2:].lower()


def _ekubo_swap_log(
    sender: str,
    pool_id: str,
    delta0: int,
    delta1: int,
    *,
    log_index: int,
    sqrt_ratio_raw: int = 1 << 80,
    tick: int = -180_000,
    liquidity: int = 10**20,
    extra_bytes: bytes | None = None,
) -> dict[str, Any]:
    suffix = (
        extra_bytes
        if extra_bytes is not None
        else encode_ekubo_pool_state_word(sqrt_ratio_raw, tick, liquidity)
    )
    payload = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(pool_id[2:])
        + delta0.to_bytes(16, "big", signed=True)
        + delta1.to_bytes(16, "big", signed=True)
        + suffix
    )
    return {
        "address": EKUBO_CORE,
        "topics": [],
        "data": "0x" + payload.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ4_swap_log(
    pool_id: str,
    sender: str,
    amount0: int,
    amount1: int,
    *,
    log_index: int,
    sqrt_price: int = Q96 * 96 // 100,
    liquidity: int = 10**21,
    tick: int = -750,
    fee_pips: int = 100,
) -> dict[str, Any]:
    data = (
        _int_word(amount0)
        + _int_word(amount1)
        + _word(sqrt_price)
        + _word(liquidity)
        + _int_word(tick)
        + _word(fee_pips)
    )
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, pool_id, _addr_topic(sender)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ3_swap_log(
    pool_address: str,
    sender: str,
    recipient: str,
    amount0: int,
    amount1: int,
    *,
    log_index: int,
) -> dict[str, Any]:
    data = _int_word(amount0) + _int_word(amount1) + _word(Q96) + _word(10**20) + _int_word(1200)
    return {
        "address": pool_address,
        "topics": [UNIV3_SWAP_TOPIC0, _addr_topic(sender), _addr_topic(recipient)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _transfer_log(token: str, src: str, dst: str, amount: int, *, log_index: int) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _addr_topic(src), _addr_topic(dst)],
        "data": "0x" + _word(amount).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _burn_log(
    burner: str, reth_wei: int, eth_wei: int, *, log_index: int, ts: int = TS_BASE
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_topic(burner)],
        "data": "0x" + (_word(reth_wei) + _word(eth_wei) + _word(ts)).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _make_receipt(
    logs: list[dict[str, Any]],
    *,
    tx_n: int = 1,
    block: int = BLOCK_BASE,
    tx_index: int = 0,
    status: int = 1,
    gas_used: int = 245_000,
    effective_gas_price: int = 100_000_000,
    from_addr: str = CALLER,
    to_addr: str | None = BURNER,
) -> dict[str, Any]:
    tx_hash = _tx(tx_n)
    bhash = _bhash(block)
    stamped_logs = [
        {
            **entry,
            "transactionHash": tx_hash,
            "transactionIndex": hex(tx_index),
            "blockNumber": hex(block),
            "blockHash": bhash,
        }
        for entry in logs
    ]
    return {
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block),
        "blockHash": bhash,
        "from": from_addr,
        "to": to_addr,
        "status": hex(status),
        "gasUsed": hex(gas_used),
        "effectiveGasPrice": hex(effective_gas_price),
        "logs": stamped_logs,
    }


def _wsteth_two_hop_receipt(
    *,
    tx_n: int = 1,
    block: int = BLOCK_BASE,
    tx_index: int = 0,
    eth_in_wei: int = 1_160_000_000_000_000_000,
    wsteth_wei: int = 970_000_000_000_000_000,
    reth_wei: int = 1_000_000_000_000_000_000,
    eth_redeemed_wei: int = 1_172_000_000_000_000_000,
    gas_used: int = 245_000,
    effective_gas_price: int = 100_000_000,
    ekubo_pool_id: str = EKUBO_WSTETH_POOL_ID,
    univ4_pool_id: str = UNIV4_WSTETH_RETH_POOL_ID,
    intermediary: str | None = None,
    flash_order: bool = False,
) -> dict[str, Any]:
    if flash_order:
        logs = [
            _univ4_swap_log(univ4_pool_id, BURNER, -wsteth_wei, reth_wei, log_index=1),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_wei, log_index=2),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_wei, log_index=3),
            _burn_log(BURNER, reth_wei, eth_redeemed_wei, log_index=4),
            _ekubo_swap_log(BURNER, ekubo_pool_id, eth_in_wei, -wsteth_wei, log_index=5),
        ]
        if intermediary is None:
            logs.append(
                _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_wei, log_index=6)
            )
        else:
            logs.extend(
                [
                    _transfer_log(WSTETH_TOKEN, EKUBO_CORE, intermediary, wsteth_wei, log_index=6),
                    _transfer_log(
                        WSTETH_TOKEN, intermediary, UNIV4_POOL_MANAGER, wsteth_wei, log_index=7
                    ),
                ]
            )
    else:
        logs = [_ekubo_swap_log(BURNER, ekubo_pool_id, eth_in_wei, -wsteth_wei, log_index=1)]
        if intermediary is None:
            logs.append(
                _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_wei, log_index=2)
            )
            nxt = 3
        else:
            logs.extend(
                [
                    _transfer_log(WSTETH_TOKEN, EKUBO_CORE, intermediary, wsteth_wei, log_index=2),
                    _transfer_log(
                        WSTETH_TOKEN, intermediary, UNIV4_POOL_MANAGER, wsteth_wei, log_index=3
                    ),
                ]
            )
            nxt = 4
        logs.extend(
            [
                _univ4_swap_log(univ4_pool_id, BURNER, -wsteth_wei, reth_wei, log_index=nxt),
                _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_wei, log_index=nxt + 1),
                _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_wei, log_index=nxt + 2),
                _burn_log(BURNER, reth_wei, eth_redeemed_wei, log_index=nxt + 3),
            ]
        )
    return _make_receipt(
        logs,
        tx_n=tx_n,
        block=block,
        tx_index=tx_index,
        gas_used=gas_used,
        effective_gas_price=effective_gas_price,
    )


def _direct_receipt(
    *,
    venue: str,
    pool_id: str,
    tx_n: int = 10,
    block: int = BLOCK_BASE + 1,
    eth_in_wei: int = 1_165_000_000_000_000_000,
    reth_wei: int = 1_000_000_000_000_000_000,
    eth_redeemed_wei: int = 1_172_000_000_000_000_000,
) -> dict[str, Any]:
    if venue == "ekubo":
        swap = _ekubo_swap_log(BURNER, pool_id, eth_in_wei, -reth_wei, log_index=1)
        source = EKUBO_CORE
    else:
        swap = _univ4_swap_log(pool_id, BURNER, -eth_in_wei, reth_wei, log_index=1)
        source = UNIV4_POOL_MANAGER
    logs = [
        swap,
        _transfer_log(RETH_TOKEN, source, BURNER, reth_wei, log_index=2),
        _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_wei, log_index=3),
        _burn_log(BURNER, reth_wei, eth_redeemed_wei, log_index=4),
    ]
    return _make_receipt(logs, tx_n=tx_n, block=block)


def _inventory_receipt(
    *,
    tx_n: int = 20,
    block: int = BLOCK_BASE + 2,
    reth_wei: int = 500_000_000_000_000_000,
    eth_redeemed_wei: int = 586_000_000_000_000_000,
    include_burn_transfer: bool = True,
) -> dict[str, Any]:
    logs: list[dict[str, Any]] = []
    if include_burn_transfer:
        logs.append(_transfer_log(RETH_TOKEN, TRACKED, ZERO_ADDRESS, reth_wei, log_index=1))
    logs.append(_burn_log(TRACKED, reth_wei, eth_redeemed_wei, log_index=2))
    return _make_receipt(logs, tx_n=tx_n, block=block, gas_used=195_000)


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_floats(value)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_floats(item)


# ---------------------------------------------------------------------------
# Constants & canonical decoding tests
# ---------------------------------------------------------------------------


def test_canonical_mainnet_constants() -> None:
    assert int(WSTETH_TOKEN, 16) == 726_330_175_714_135_941_764_069_406_682_033_110_407_748_398_240
    assert WSTETH_TOKEN.startswith("0x7f39c581") and WSTETH_TOKEN.endswith("935e2ca0")
    assert RETH_TOKEN == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert EKUBO_CORE == "0x00000000000014aa86c5d3c41765bb24e11bd701"
    assert UNIV4_POOL_MANAGER == "0x000000000004444c5dc75cb358380d2e3de08a90"
    assert UNIV4_WSTETH_RETH_POOL_ID.startswith("0xf24af07c")
    assert UNIV4_WSTETH_RETH_POOL_ID.endswith("095b4f4d")
    assert len(UNIV4_WSTETH_RETH_POOL_ID) == 66
    assert UNIV4_WSTETH_RETH_POOL_ID not in DIRECT_ETH_RETH_POOL_IDS
    assert EKUBO_ETH_WSTETH_POOL_ID_PREFIX == "0xb89fdd4f"
    assert int(WSTETH_TOKEN, 16) < int(RETH_TOKEN, 16)


def test_decode_verified_wsteth_two_hop_direct_transfer() -> None:
    eth_in = 1_160_000_000_000_000_000
    wsteth_amt = 970_000_000_000_000_000
    reth_amt = 1_000_000_000_000_000_000
    eth_redeemed = 1_172_000_000_000_000_000
    gas_used = 245_000
    gas_price = 100_000_000

    receipt = _wsteth_two_hop_receipt(
        eth_in_wei=eth_in,
        wsteth_wei=wsteth_amt,
        reth_wei=reth_amt,
        eth_redeemed_wei=eth_redeemed,
        gas_used=gas_used,
        effective_gas_price=gas_price,
    )
    attr = decode_wsteth_two_hop_burn_receipt(receipt)

    assert attr.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert attr.conservation_verified is True
    assert attr.conservation_error is None
    assert attr.leg1_venue == "ekubo"
    assert attr.leg1_pool_id == EKUBO_WSTETH_POOL_ID
    assert attr.leg1_matches_known_eth_wsteth_prefix is True
    assert attr.leg1_eth_in_wei == eth_in
    assert attr.leg1_wsteth_out_wei == wsteth_amt
    assert attr.transfer_wsteth_wei == wsteth_amt
    assert attr.wsteth_transfer_topology == "direct_core_to_pool_manager"
    assert attr.wsteth_intermediary is None
    assert attr.leg2_venue == "univ4"
    assert attr.leg2_pool_id == UNIV4_WSTETH_RETH_POOL_ID
    assert attr.leg2_is_known_wsteth_reth_pool is True
    assert attr.leg2_wsteth_in_wei == wsteth_amt
    assert attr.leg2_reth_out_wei == reth_amt
    assert attr.transfer_reth_receive_wei == reth_amt
    assert attr.transfer_reth_burn_wei == reth_amt
    assert attr.reth_burned_wei == reth_amt
    assert attr.eth_redeemed_wei == eth_redeemed
    assert attr.execution_ordering == "ekubo_before_univ4"

    expected_gross = eth_redeemed - eth_in
    expected_gas_cost = gas_used * gas_price
    assert attr.gross_spread_wei == expected_gross
    assert attr.gross_spread_bps == (expected_gross * 10_000) // eth_in
    assert attr.effective_gas_cost_wei == expected_gas_cost
    assert attr.net_before_bribe_wei == expected_gross - expected_gas_cost
    assert attr.gas_share_of_gross_bps == (expected_gas_cost * 10_000) // expected_gross

    assert attr.eth_in_unit == ETH_IN_UNIT == "ETH_wei"
    assert attr.wsteth_amount_unit == WSTETH_AMOUNT_UNIT == "wstETH_wei"
    assert attr.reth_amount_unit == RETH_AMOUNT_UNIT == "rETH_wei"
    assert attr.counts_toward_direct_5bps_gate is False
    assert attr.execution_eligible is False
    assert attr.release_permitted is False
    _assert_no_floats(attr.to_dict())


def test_decode_wsteth_two_hop_intermediated_and_flash_ordering() -> None:
    intermediated = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(intermediary=ROUTER, flash_order=False)
    )
    assert intermediated.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert intermediated.conservation_verified is True
    assert intermediated.wsteth_transfer_topology == "intermediated_via_router_or_burner"
    assert intermediated.wsteth_intermediary == ROUTER
    assert intermediated.execution_ordering == "ekubo_before_univ4"

    flash = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(intermediary=None, flash_order=True)
    )
    assert flash.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert flash.conservation_verified is True
    assert flash.execution_ordering == "univ4_flash_before_ekubo"
    assert flash.wsteth_transfer_topology == "direct_core_to_pool_manager"
    assert flash.counts_toward_direct_5bps_gate is False


def test_decode_wsteth_two_hop_negative_gross_spread_has_none_gas_share() -> None:
    receipt = _wsteth_two_hop_receipt(
        eth_in_wei=1_200_000_000_000_000_000,
        eth_redeemed_wei=1_195_000_000_000_000_000,
    )
    attr = decode_wsteth_two_hop_burn_receipt(receipt)
    assert attr.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert attr.gross_spread_wei == -5_000_000_000_000_000
    assert attr.gross_spread_bps == (-5_000_000_000_000_000 * 10_000) // 1_200_000_000_000_000_000
    assert attr.gas_share_of_gross_bps is None


# ---------------------------------------------------------------------------
# Unit isolation & gate separation regressions
# ---------------------------------------------------------------------------


def test_wsteth_input_is_never_misread_as_eth_input_and_never_counts_for_5bps_gate() -> None:
    # Realistic ~1.20 ETH/wstETH exchange ratio: 965e15 wstETH costs 1_160e15 ETH.
    # Misreading wstETH as ETH would fabricate a bogus +2,145 bps spread instead of +103 bps!
    eth_in = 1_160_000_000_000_000_000
    wsteth_amt = 965_000_000_000_000_000
    reth_amt = 1_000_000_000_000_000_000
    eth_redeemed = 1_172_000_000_000_000_000

    attr = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(
            eth_in_wei=eth_in,
            wsteth_wei=wsteth_amt,
            reth_wei=reth_amt,
            eth_redeemed_wei=eth_redeemed,
        )
    )
    assert attr.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert attr.eth_in_unit == "ETH_wei"
    assert attr.wsteth_amount_unit == "wstETH_wei"
    assert attr.eth_in_unit != attr.wsteth_amount_unit
    assert attr.leg1_eth_in_wei == eth_in
    assert attr.leg2_wsteth_in_wei == wsteth_amt
    assert attr.gross_spread_wei == eth_redeemed - eth_in == 12_000_000_000_000_000
    assert attr.gross_spread_bps == 103
    bogus_cross_asset_bps = ((eth_redeemed - wsteth_amt) * 10_000) // wsteth_amt
    assert bogus_cross_asset_bps > 2000
    assert attr.gross_spread_bps != bogus_cross_asset_bps
    assert attr.counts_toward_direct_5bps_gate is False
    assert attr.execution_eligible is False
    assert attr.release_permitted is False

    # Dataclass invariants refuse any attempt to flip safety or unit separation flags.
    with pytest.raises(ValueError, match="counts_toward_direct_5bps_gate"):
        WstethTwoHopAttribution(
            tx_hash=_tx(1),
            block_number=BLOCK_BASE,
            block_hash=_bhash(BLOCK_BASE),
            tx_index=0,
            status=1,
            from_address=CALLER,
            to_address=BURNER,
            gas_used=100_000,
            effective_gas_price_wei=10,
            effective_gas_cost_wei=1_000_000,
            route_class=ROUTE_CLASS_INVENTORY_ONLY,
            route_detail=None,
            conservation_verified=True,
            conservation_error=None,
            burner=BURNER,
            burn_count=1,
            reth_burned_wei=1000,
            eth_redeemed_wei=1100,
            counts_toward_direct_5bps_gate=True,
        )
    with pytest.raises(ValueError, match="asset unit tags"):
        WstethTwoHopAttribution(
            tx_hash=_tx(1),
            block_number=BLOCK_BASE,
            block_hash=_bhash(BLOCK_BASE),
            tx_index=0,
            status=1,
            from_address=CALLER,
            to_address=BURNER,
            gas_used=100_000,
            effective_gas_price_wei=10,
            effective_gas_cost_wei=1_000_000,
            route_class=ROUTE_CLASS_INVENTORY_ONLY,
            route_detail=None,
            conservation_verified=True,
            conservation_error=None,
            burner=BURNER,
            burn_count=1,
            reth_burned_wei=1000,
            eth_redeemed_wei=1100,
            wsteth_amount_unit="ETH_wei",
        )


# ---------------------------------------------------------------------------
# Conservation violation negative tests
# ---------------------------------------------------------------------------


def test_conservation_violations_fail_closed() -> None:
    eth_in = 1_160_000_000_000_000_000
    wsteth_amt = 970_000_000_000_000_000
    reth_amt = 1_000_000_000_000_000_000
    eth_redeemed = 1_172_000_000_000_000_000

    # 1. wstETH mismatch between Leg 1 & Transfer
    r_leg1_mismatch = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -(wsteth_amt + 1), log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a1 = decode_wsteth_two_hop_burn_receipt(r_leg1_mismatch)
    assert a1.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a1.conservation_verified is False
    assert a1.conservation_error == "wsteth_leg1_transfer_mismatch"
    assert a1.gross_spread_wei is None

    # 2. Leg 2 wstETH input mismatch vs Transfer / Leg 1
    r_leg2_mismatch = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(
                UNIV4_WSTETH_RETH_POOL_ID, BURNER, -(wsteth_amt - 5), reth_amt, log_index=3
            ),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a2 = decode_wsteth_two_hop_burn_receipt(r_leg2_mismatch)
    assert a2.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a2.conservation_error == "wsteth_leg2_transfer_mismatch"
    assert a2.gross_spread_wei is None

    # 3. rETH transfer mismatch (PoolManager -> burner != Leg 2 out)
    r_reth_mismatch = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt - 1, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a3 = decode_wsteth_two_hop_burn_receipt(r_reth_mismatch)
    assert a3.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a3.conservation_error == "reth_leg2_transfer_mismatch"

    # 4. rETH burn transfer mismatch vs TokensBurned
    r_reth_burn_mismatch = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt - 2, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a4 = decode_wsteth_two_hop_burn_receipt(r_reth_burn_mismatch)
    assert a4.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a4.conservation_error == "reth_burn_transfer_mismatch"

    # 5. Reverted transaction (status=0)
    r_reverted = _wsteth_two_hop_receipt()
    r_reverted["status"] = "0x0"
    a5 = decode_wsteth_two_hop_burn_receipt(r_reverted)
    assert a5.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a5.conservation_verified is False
    assert a5.conservation_error == "reverted_transaction"
    assert a5.gross_spread_wei is None

    # 6. Missing TokensBurned event
    r_no_burn = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=3),
        ]
    )
    a6 = decode_wsteth_two_hop_burn_receipt(r_no_burn)
    assert a6.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a6.conservation_error == "missing_tokens_burned_event"

    # 7. Foreign ERC-20 transfer into Ekubo Core (non-ETH Leg 1 input disguised as ETH!)
    r_foreign_leg1 = _make_receipt(
        [
            _transfer_log(USDC_TOKEN, BURNER, EKUBO_CORE, eth_in, log_index=1),
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=2),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=3),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=5),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=6),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=7),
        ]
    )
    a7 = decode_wsteth_two_hop_burn_receipt(r_foreign_leg1)
    assert a7.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a7.conservation_error == "foreign_erc20_transfer_touching_ekubo"

    # 8. Missing Leg 1 Ekubo swap (only UniV4 wstETH/rETH swap present)
    r_no_leg1 = _make_receipt(
        [
            _transfer_log(WSTETH_TOKEN, BURNER, UNIV4_POOL_MANAGER, wsteth_amt, log_index=1),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=2),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=4),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=5),
        ]
    )
    a8 = decode_wsteth_two_hop_burn_receipt(r_no_leg1)
    assert a8.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a8.conservation_error == "missing_leg1_eth_wsteth_swap"

    # 9. Direct ETH/rETH pool mixed with wstETH transfer
    r_direct_mixed = _direct_receipt(venue="ekubo", pool_id=EKUBO_ETH_RETH_POOL_ID)
    r_direct_mixed["logs"].insert(
        0,
        {
            **_transfer_log(WSTETH_TOKEN, CALLER, BURNER, 12345, log_index=0),
            "transactionHash": r_direct_mixed["transactionHash"],
            "transactionIndex": r_direct_mixed["transactionIndex"],
            "blockNumber": r_direct_mixed["blockNumber"],
            "blockHash": r_direct_mixed["blockHash"],
        },
    )
    a9 = decode_wsteth_two_hop_burn_receipt(r_direct_mixed)
    assert a9.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a9.conservation_error == "direct_pool_mixed_with_wsteth"

    for attr in (a1, a2, a3, a4, a5, a6, a7, a8, a9):
        assert attr.counts_toward_direct_5bps_gate is False
        assert attr.execution_eligible is False
        assert attr.release_permitted is False


def test_intermediated_and_direction_conservation_edge_cases() -> None:
    eth_in = 1_160_000_000_000_000_000
    wsteth_amt = 970_000_000_000_000_000
    reth_amt = 1_000_000_000_000_000_000
    eth_redeemed = 1_172_000_000_000_000_000

    # Intermediated wstETH chain where second hop drops 1 wei -> mismatch.
    bad_inter = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, ROUTER, wsteth_amt, log_index=2),
            _transfer_log(WSTETH_TOKEN, ROUTER, UNIV4_POOL_MANAGER, wsteth_amt - 1, log_index=3),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=5),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=6),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=7),
        ]
    )
    a_inter = decode_wsteth_two_hop_burn_receipt(bad_inter)
    assert a_inter.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a_inter.conservation_error == "wsteth_leg2_transfer_mismatch"

    # Reversed leg 1 direction (delta0 < 0, delta1 > 0).
    bad_dir1 = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, -eth_in, wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, -wsteth_amt, reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a_dir1 = decode_wsteth_two_hop_burn_receipt(bad_dir1)
    assert a_dir1.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a_dir1.conservation_error == "leg1_direction_mismatch"

    # Reversed leg 2 direction (amount0 > 0, amount1 < 0).
    bad_dir2 = _make_receipt(
        [
            _ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, eth_in, -wsteth_amt, log_index=1),
            _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_amt, log_index=2),
            _univ4_swap_log(UNIV4_WSTETH_RETH_POOL_ID, BURNER, wsteth_amt, -reth_amt, log_index=3),
            _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, BURNER, reth_amt, log_index=4),
            _transfer_log(RETH_TOKEN, BURNER, ZERO_ADDRESS, reth_amt, log_index=5),
            _burn_log(BURNER, reth_amt, eth_redeemed, log_index=6),
        ]
    )
    a_dir2 = decode_wsteth_two_hop_burn_receipt(bad_dir2)
    assert a_dir2.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    assert a_dir2.conservation_error == "leg2_direction_mismatch"

    # Non-prefix Ekubo ETH/wstETH pool still verifies conservation and sets prefix flag False.
    alt_ek = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(ekubo_pool_id=EKUBO_ALT_WSTETH_POOL_ID)
    )
    assert alt_ek.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert alt_ek.leg1_matches_known_eth_wsteth_prefix is False
    assert alt_ek.leg2_is_known_wsteth_reth_pool is True


def test_malformed_receipt_structures_raise_value_error() -> None:
    bad_ekubo = _make_receipt(
        [_ekubo_swap_log(BURNER, EKUBO_WSTETH_POOL_ID, 100, -90, log_index=1, extra_bytes=b"")]
    )
    with pytest.raises(ValueError, match="116 bytes"):
        decode_wsteth_two_hop_burn_receipt(bad_ekubo)

    bad_status = _wsteth_two_hop_receipt()
    bad_status["status"] = "0x2"
    with pytest.raises(ValueError, match="status"):
        decode_wsteth_two_hop_burn_receipt(bad_status)

    removed = _wsteth_two_hop_receipt()
    removed["logs"][0]["removed"] = True
    with pytest.raises(ValueError, match="removed"):
        decode_wsteth_two_hop_burn_receipt(removed)


# ---------------------------------------------------------------------------
# Direct ETH/rETH, inventory_only, other_multi_venue, and summary tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("venue", "pool_id"),
    [
        ("ekubo", EKUBO_ETH_RETH_POOL_ID),
        ("univ4", UNIV4_C1ACF514_POOL_ID),
        ("univ4", UNIV4_E8CD99D0_POOL_ID),
    ],
)
def test_direct_eth_reth_routes_classified_without_counting_for_5bps_gate(
    venue: str, pool_id: str
) -> None:
    attr = decode_wsteth_two_hop_burn_receipt(_direct_receipt(venue=venue, pool_id=pool_id))
    assert attr.route_class == ROUTE_CLASS_DIRECT_ETH_RETH
    assert attr.conservation_verified is True
    assert attr.leg1_venue == venue
    assert attr.leg1_pool_id == pool_id
    assert attr.leg2_pool_id is None
    assert attr.transfer_wsteth_wei is None
    assert attr.gross_spread_wei == 7_000_000_000_000_000
    assert attr.counts_toward_direct_5bps_gate is False
    assert attr.execution_eligible is False
    assert attr.release_permitted is False


def test_inventory_only_and_other_multi_venue_classification() -> None:
    inv_with_tx = decode_wsteth_two_hop_burn_receipt(_inventory_receipt(include_burn_transfer=True))
    assert inv_with_tx.route_class == ROUTE_CLASS_INVENTORY_ONLY
    assert inv_with_tx.conservation_verified is True
    assert inv_with_tx.counts_toward_direct_5bps_gate is False

    inv_minimal = decode_wsteth_two_hop_burn_receipt(
        _inventory_receipt(include_burn_transfer=False)
    )
    assert inv_minimal.route_class == ROUTE_CLASS_INVENTORY_ONLY
    assert inv_minimal.counts_toward_direct_5bps_gate is False

    univ3_only = decode_wsteth_two_hop_burn_receipt(
        _make_receipt(
            [
                _univ3_swap_log(UNIV3_POOL, BURNER, BURNER, -(10**18), 117 * 10**16, log_index=1),
                _burn_log(BURNER, 10**18, 118 * 10**16, log_index=2),
            ],
            tx_n=30,
        )
    )
    assert univ3_only.route_class == ROUTE_CLASS_OTHER_MULTI_VENUE
    assert univ3_only.route_detail == "univ3_only"

    foreign_multi = decode_wsteth_two_hop_burn_receipt(
        _make_receipt(
            [
                _ekubo_swap_log(BURNER, EKUBO_FOREIGN_POOL_ID, 10**18, -2000 * 10**6, log_index=1),
                _univ4_swap_log(UNIV4_FOREIGN_POOL_ID, BURNER, -2000 * 10**6, 10**18, log_index=2),
                _burn_log(BURNER, 10**18, 117 * 10**16, log_index=3),
            ],
            tx_n=31,
        )
    )
    assert foreign_multi.route_class == ROUTE_CLASS_OTHER_MULTI_VENUE
    assert foreign_multi.counts_toward_direct_5bps_gate is False


def test_summarize_wsteth_hop_attributions_pure_integer_aggregates() -> None:
    # Wave 21 shape: 12 inventory_only + 9 verified wsteth_two_hop + 1 direct + 2 failures.
    rows: list[WstethTwoHopAttribution] = [
        decode_wsteth_two_hop_burn_receipt(_inventory_receipt(tx_n=100 + i, block=BLOCK_BASE))
        for i in range(12)
    ]
    for i in range(9):
        eth_in = 1_000_000_000_000_000_000
        # Spread bps: 40, 50, 60, 70, 80, 90, 100, 110, 120
        eth_redeemed = eth_in + (40 + 10 * i) * (eth_in // 10_000)
        ek_pool = EKUBO_WSTETH_POOL_ID if i < 7 else EKUBO_ALT_WSTETH_POOL_ID
        v4_pool = UNIV4_WSTETH_RETH_POOL_ID if i < 8 else UNIV4_ALT_WSTETH_POOL_ID
        rows.append(
            decode_wsteth_two_hop_burn_receipt(
                _wsteth_two_hop_receipt(
                    tx_n=200 + i,
                    block=BLOCK_BASE + i,
                    eth_in_wei=eth_in,
                    wsteth_wei=830_000_000_000_000_000,
                    reth_wei=860_000_000_000_000_000,
                    eth_redeemed_wei=eth_redeemed,
                    gas_used=230_000 + i * 5_000,
                    ekubo_pool_id=ek_pool,
                    univ4_pool_id=v4_pool,
                    flash_order=(i % 2 == 1),
                )
            )
        )
    rows.append(
        decode_wsteth_two_hop_burn_receipt(
            _direct_receipt(venue="univ4", pool_id=UNIV4_C1ACF514_POOL_ID, tx_n=300)
        )
    )
    reverted = _wsteth_two_hop_receipt(tx_n=301)
    reverted["status"] = "0x0"
    rows.append(decode_wsteth_two_hop_burn_receipt(reverted))
    rows.append(
        decode_wsteth_two_hop_burn_receipt(_make_receipt([], tx_n=302, status=1, gas_used=21_000))
    )

    summary = summarize_wsteth_hop_attributions(rows)
    _assert_no_floats(summary)

    assert summary["total_receipts"] == 24
    assert summary["route_class_counts"] == {
        ROUTE_CLASS_WSTETH_TWO_HOP: 9,
        ROUTE_CLASS_DIRECT_ETH_RETH: 1,
        ROUTE_CLASS_INVENTORY_ONLY: 12,
        ROUTE_CLASS_OTHER_MULTI_VENUE: 0,
        ROUTE_CLASS_UNVERIFIED_CONSERVATION: 2,
    }
    assert summary["route_class_share_bps"][ROUTE_CLASS_INVENTORY_ONLY] == 5000
    assert summary["verified_wsteth_two_hop_count"] == 9
    assert summary["verified_wsteth_two_hop_share_of_non_inventory"] == {
        "numerator": 9,
        "denominator": 12,
        "share_bps": 7500,
    }
    two_hop = summary["verified_wsteth_two_hop"]
    assert two_hop["n"] == 9
    assert two_hop["gross_spread_bps"] == {
        "n": 9,
        "min": 40,
        "p25": 60,
        "median": 80,
        "p75": 100,
        "max": 120,
    }
    assert two_hop["gas_used"] == {
        "n": 9,
        "min": 230_000,
        "p25": 240_000,
        "median": 250_000,
        "p75": 260_000,
        "max": 270_000,
    }
    assert two_hop["eth_in_unit"] == "ETH_wei"
    assert two_hop["wsteth_amount_unit"] == "wstETH_wei"
    assert len(summary["pool_pair_breakdown"]) == 3
    assert summary["pool_pair_breakdown"][0]["count"] == 7
    assert summary["pool_pair_breakdown"][0]["leg1_matches_known_eth_wsteth_prefix"] is True
    assert summary["pool_pair_breakdown"][0]["leg2_is_known_wsteth_reth_pool"] is True
    assert summary["conservation_failure_count"] == 2
    assert summary["conservation_failure_counts"] == {
        "missing_tokens_burned_event": 1,
        "reverted_transaction": 1,
    }
    assert summary["direct_eth_reth_pool_counts"] == {UNIV4_C1ACF514_POOL_ID: 1}
    assert summary["counts_toward_direct_5bps_gate"] is False
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False

    empty = summarize_wsteth_hop_attributions([])
    assert empty["total_receipts"] == 0
    assert empty["verified_wsteth_two_hop"]["gross_spread_bps"]["median"] is None
    assert empty["counts_toward_direct_5bps_gate"] is False


# ---------------------------------------------------------------------------
# Offline CLI tests (--panel and --forward-shadow)
# ---------------------------------------------------------------------------


def _write_rpc_pair(
    rpc_dir: Path, call_id: int, method: str, params: list[Any], result: object
) -> dict[str, Any]:
    req_rel = f"rpc/{call_id:03d}-{method}.request"
    resp_rel = f"rpc/{call_id:03d}-{method}.response"
    req_bytes = canonical_json(
        {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params}
    )
    resp_bytes = canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})
    (rpc_dir.parent / req_rel).write_bytes(req_bytes)
    (rpc_dir.parent / resp_rel).write_bytes(resp_bytes)
    return {
        "id": call_id,
        "method": method,
        "status_code": 200,
        "request_sha256": sha256_hex(req_bytes),
        "response_sha256": sha256_hex(resp_bytes),
        "request_path": req_rel,
        "response_path": resp_rel,
    }


def _build_synthetic_panel(
    root: Path, receipts: list[dict[str, Any]], *, include_rpc: bool = True
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rpc_dir = root / "rpc"
    if include_rpc:
        rpc_dir.mkdir(exist_ok=True)
    evidence: list[dict[str, Any]] = []
    burns: list[dict[str, Any]] = []
    panel_receipts: list[dict[str, Any]] = []

    call_id = 1
    for receipt in receipts:
        block = int(receipt["blockNumber"], 16)
        tx_hash = receipt["transactionHash"]
        tx_index = int(receipt["transactionIndex"], 16)
        base_fee = 100_000_000
        eff_price = int(receipt["effectiveGasPrice"], 16)
        panel_logs = [
            {
                "address": log["address"].lower(),
                "topic0": log["topics"][0].lower() if log["topics"] else None,
            }
            for log in receipt["logs"]
        ]
        panel_receipts.append(
            {
                "tx_hash": tx_hash,
                "block_number": block,
                "status": int(receipt["status"], 16),
                "from": receipt["from"].lower(),
                "to": None if receipt["to"] is None else receipt["to"].lower(),
                "gas_used": int(receipt["gasUsed"], 16),
                "effective_gas_price_wei": str(eff_price),
                "base_fee_wei": str(base_fee),
                "priority_fee_wei": str(eff_price - base_fee),
                "logs": panel_logs,
            }
        )
        for log in receipt["logs"]:
            if (
                log["address"].lower() == RETH_TOKEN
                and log["topics"]
                and log["topics"][0].lower() == TOKENS_BURNED_TOPIC0
            ):
                data = bytes.fromhex(log["data"][2:])
                burns.append(
                    {
                        "block_number": block,
                        "tx_hash": tx_hash,
                        "tx_index": tx_index,
                        "log_index": int(log["logIndex"], 16),
                        "burner": "0x" + log["topics"][1][26:].lower(),
                        "reth_wei": str(int.from_bytes(data[0:32], "big")),
                        "eth_wei": str(int.from_bytes(data[32:64], "big")),
                        "base_fee_wei": str(base_fee),
                    }
                )
        if include_rpc:
            evidence.append(
                _write_rpc_pair(rpc_dir, call_id, "eth_getTransactionReceipt", [tx_hash], receipt)
            )
            call_id += 1

    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/rpc",
        "head_block": BLOCK_BASE + 10,
        "head_block_hash": _bhash(BLOCK_BASE + 10),
        "from_block": BLOCK_BASE,
        "to_block": BLOCK_BASE + 10,
        "retrieved_at": "2026-12-26T06:00:00Z",
        "requests_used": len(evidence),
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": panel_receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "synthetic test panel",
        },
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["panel_sha256"] = compute_panel_sha256(body)
    panel_path = root / "panel.json"
    panel_path.write_bytes(canonical_json(body))
    return panel_path


def _build_synthetic_forward_shadow(root: Path, receipts: list[dict[str, Any]]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rpc_dir = root / "rpc"
    rpc_dir.mkdir(exist_ok=True)
    evidence: list[dict[str, Any]] = []

    call_id = 1
    evidence.append(_write_rpc_pair(rpc_dir, call_id, "eth_chainId", [], "0x1"))
    call_id += 1

    burn_logs = [
        log
        for receipt in receipts
        for log in receipt["logs"]
        if (
            log["address"].lower() == RETH_TOKEN
            and log["topics"]
            and log["topics"][0].lower() == TOKENS_BURNED_TOPIC0
        )
    ]
    evidence.append(
        _write_rpc_pair(
            rpc_dir,
            call_id,
            "eth_getLogs",
            [{"address": RETH_TOKEN, "topics": [TOKENS_BURNED_TOPIC0], "blockHash": _bhash(1)}],
            burn_logs,
        )
    )
    call_id += 1

    for receipt in receipts:
        evidence.append(
            _write_rpc_pair(
                rpc_dir,
                call_id,
                "eth_getTransactionReceipt",
                [receipt["transactionHash"]],
                receipt,
            )
        )
        call_id += 1

    report = build_shadow_report(
        {
            "schema": SHADOW_REPORT_SCHEMA,
            "chain_id": 1,
            "source": "https://example.invalid/rpc",
            "source_alias": "drpc",
            "panel_sha256": "0" * 64,
            "started_at": "2026-12-26T05:46:18Z",
            "retrieved_at": "2026-12-26T06:05:39Z",
            "stop_reason": "max_blocks_reached",
            "fault": None,
            "requests_used": len(evidence),
            "request_cap": 650,
            "polls_made": 1,
            "rpc_cost_usd": "0",
            "config": {
                "capture_direct_quotes": True,
                "capture_burn_receipts": True,
                "pricing_mode": "block",
            },
            "blocks": [],
            "summary": {"blocks_observed": 1, "burns_observed": len(burn_logs)},
            "evidence": evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }
    )
    shadow_path = root / "shadow_report.json"
    shadow_path.write_bytes(canonical_json(report))
    return shadow_path


def test_cli_forward_shadow_end_to_end_and_reproducibility(tmp_path: Path) -> None:
    receipts = [
        _wsteth_two_hop_receipt(tx_n=1, block=BLOCK_BASE),
        _wsteth_two_hop_receipt(
            tx_n=2, block=BLOCK_BASE + 1, intermediary=ROUTER, flash_order=True
        ),
        _inventory_receipt(tx_n=3, block=BLOCK_BASE + 2),
        _direct_receipt(
            venue="ekubo", pool_id=EKUBO_ETH_RETH_POOL_ID, tx_n=4, block=BLOCK_BASE + 3
        ),
    ]
    shadow_path = _build_synthetic_forward_shadow(tmp_path / "forward", receipts)
    out1 = tmp_path / "analysis1.json"
    out2 = tmp_path / "analysis2.json"

    assert cli.main(["--forward-shadow", str(shadow_path), "--out", str(out1)]) == 0
    assert cli.main(["--forward-shadow", str(shadow_path), "--out", str(out2)]) == 0
    assert out1.read_bytes() == out2.read_bytes()

    report = json.loads(out1.read_bytes())
    _assert_no_floats(report)
    digest = report.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(report))
    assert report["schema"] == WSTETH_HOP_ANALYSIS_SCHEMA
    assert report["input_mode"] == "forward_shadow"
    assert report["requests_used"] == 0
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["input_verification"] == {
        "self_hash_verified": True,
        "evidence_entries_verified": 6,
        "receipt_files_verified": 4,
        "raw_receipt_logs_available": True,
    }
    assert report["summary"]["route_class_counts"] == {
        ROUTE_CLASS_WSTETH_TWO_HOP: 2,
        ROUTE_CLASS_DIRECT_ETH_RETH: 1,
        ROUTE_CLASS_INVENTORY_ONLY: 1,
        ROUTE_CLASS_OTHER_MULTI_VENUE: 0,
        ROUTE_CLASS_UNVERIFIED_CONSERVATION: 0,
    }


def test_cli_forward_shadow_compatible_with_wave21_capture_harness(tmp_path: Path) -> None:
    capture_path = forward_replay_tests._capture(tmp_path / "wave21")
    out = tmp_path / "wave21_hops.json"
    assert cli.main(["--forward-shadow", str(capture_path), "--out", str(out)]) == 0
    report = json.loads(out.read_bytes())
    assert report["schema"] == WSTETH_HOP_ANALYSIS_SCHEMA
    assert report["summary"]["total_receipts"] == 3
    assert report["summary"]["route_class_counts"][ROUTE_CLASS_DIRECT_ETH_RETH] == 3
    assert report["summary"]["verified_wsteth_two_hop_count"] == 0
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False


def test_cli_panel_with_rpc_and_summary_only_panel(tmp_path: Path) -> None:
    receipts = [
        _wsteth_two_hop_receipt(tx_n=11, block=BLOCK_BASE),
        _inventory_receipt(tx_n=12, block=BLOCK_BASE + 1),
    ]
    panel_with_rpc = _build_synthetic_panel(tmp_path / "with_rpc", receipts, include_rpc=True)
    out_rpc = tmp_path / "panel_rpc_out.json"
    assert cli.main(["--panel", str(panel_with_rpc), "--out", str(out_rpc)]) == 0
    rep_rpc = json.loads(out_rpc.read_bytes())
    assert rep_rpc["input_mode"] == "panel"
    assert rep_rpc["input_verification"]["raw_receipt_logs_available"] is True
    assert rep_rpc["summary"]["verified_wsteth_two_hop_count"] == 1
    assert rep_rpc["summary"]["route_class_counts"][ROUTE_CLASS_INVENTORY_ONLY] == 1

    # Explicit --rpc-dir override with --panel succeeds; --rpc-dir with --forward-shadow refuses.
    alt_rpc_dir = tmp_path / "alt_rpc"
    alt_rpc_dir.mkdir()
    for src in (tmp_path / "with_rpc" / "rpc").iterdir():
        (alt_rpc_dir / src.name).write_bytes(src.read_bytes())
    out_alt = tmp_path / "panel_alt_rpc_out.json"
    assert (
        cli.main(
            [
                "--panel",
                str(panel_with_rpc),
                "--rpc-dir",
                str(alt_rpc_dir),
                "--out",
                str(out_alt),
            ]
        )
        == 0
    )
    assert out_alt.read_bytes() == out_rpc.read_bytes()

    # Summary-only panel (no rpc/ retained, evidence=[]): fails closed on atomic receipts.
    panel_summary = _build_synthetic_panel(tmp_path / "summary_only", receipts, include_rpc=False)
    out_sum = tmp_path / "panel_summary_out.json"
    assert cli.main(["--panel", str(panel_summary), "--out", str(out_sum)]) == 0
    rep_sum = json.loads(out_sum.read_bytes())
    assert rep_sum["input_verification"]["raw_receipt_logs_available"] is False
    assert rep_sum["summary"]["route_class_counts"][ROUTE_CLASS_INVENTORY_ONLY] == 1
    assert rep_sum["summary"]["conservation_failure_counts"] == {"missing_raw_receipt_logs": 1}


def test_cli_refuses_tampered_hashes_overwrites_and_symlinks(tmp_path: Path) -> None:
    receipts = [_wsteth_two_hop_receipt(tx_n=41, block=BLOCK_BASE)]
    shadow_path = _build_synthetic_forward_shadow(tmp_path / "shadow", receipts)
    panel_path = _build_synthetic_panel(tmp_path / "panel", receipts, include_rpc=True)

    # 1. Existing output overwrite refusal.
    existing = tmp_path / "existing.json"
    existing.write_bytes(b"sentinel")
    assert cli.main(["--forward-shadow", str(shadow_path), "--out", str(existing)]) == 2
    assert existing.read_bytes() == b"sentinel"

    # 2. Symlink output refusal (both dangling and target-present).
    dangling = tmp_path / "dangling_out.json"
    dangling.symlink_to(tmp_path / "does_not_exist.json")
    assert cli.main(["--forward-shadow", str(shadow_path), "--out", str(dangling)]) == 2
    assert not (tmp_path / "does_not_exist.json").exists()

    # 3. Symlink parent directory refusal.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    assert cli.main(["--panel", str(panel_path), "--out", str(link_dir / "out.json")]) == 2
    assert not (real_dir / "out.json").exists()

    # 4. Symlink input refusal.
    link_panel = tmp_path / "link_panel.json"
    link_panel.symlink_to(panel_path)
    assert cli.main(["--panel", str(link_panel), "--out", str(tmp_path / "out_link.json")]) == 2

    # 5. Tampered forward-shadow self-hash refusal.
    tampered_shadow = tmp_path / "shadow_tampered" / "shadow_report.json"
    _build_synthetic_forward_shadow(tampered_shadow.parent, receipts)
    doc = json.loads(tampered_shadow.read_bytes())
    doc["polls_made"] = 999
    tampered_shadow.write_bytes(canonical_json(doc))
    out_ts = tmp_path / "out_ts.json"
    assert cli.main(["--forward-shadow", str(tampered_shadow), "--out", str(out_ts)]) == 2
    assert not out_ts.exists()

    # 6. Tampered rpc/ response file refusal (SHA-256 mismatch).
    tampered_rpc = tmp_path / "shadow_rpc_tampered"
    shadow_rpc_path = _build_synthetic_forward_shadow(tampered_rpc, receipts)
    resp_file = min((tampered_rpc / "rpc").glob("*-eth_getTransactionReceipt.response"))
    resp_file.write_bytes(b"{}")
    out_rpc_bad = tmp_path / "out_rpc_bad.json"
    assert cli.main(["--forward-shadow", str(shadow_rpc_path), "--out", str(out_rpc_bad)]) == 2
    assert not out_rpc_bad.exists()

    # 7. Unaccounted extra file in forward-shadow rpc/ refusal.
    extra_rpc = tmp_path / "shadow_extra_rpc"
    shadow_extra_path = _build_synthetic_forward_shadow(extra_rpc, receipts)
    (extra_rpc / "rpc" / "999-extra.response").write_bytes(b"{}")
    out_extra = tmp_path / "out_extra.json"
    assert cli.main(["--forward-shadow", str(shadow_extra_path), "--out", str(out_extra)]) == 2
    assert not out_extra.exists()

    # 8. Tampered panel_sha256 refusal.
    tampered_panel = tmp_path / "panel_tampered"
    panel_bad_path = _build_synthetic_panel(tampered_panel, receipts, include_rpc=True)
    pdoc = json.loads(panel_bad_path.read_bytes())
    pdoc["requests_used"] = 99
    panel_bad_path.write_bytes(canonical_json(pdoc))
    out_tp = tmp_path / "out_tp.json"
    assert cli.main(["--panel", str(panel_bad_path), "--out", str(out_tp)]) == 2
    assert not out_tp.exists()
