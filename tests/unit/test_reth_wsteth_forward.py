"""Unit and CLI tests for ETH -> wstETH -> rETH live forward capture and offline replay.

All transports, headers, Multicall3 responses, and burn receipts are 100% synthetic:
zero network calls, zero RPC spending, zero private keys, zero floats.
"""

import copy
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.bridge import FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.cl_depth_quote import (
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    ROUTE_CLASS_DIRECT_ETH_RETH,
    ROUTE_CLASS_INVENTORY_ONLY,
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_FEE_U64,
    EKUBO_ETH_WSTETH_POOL_CONFIG,
    EKUBO_ETH_WSTETH_POOL_ID,
    EKUBO_ETH_WSTETH_TICK_SPACING,
    EKUBO_ETH_WSTETH_VENUE,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    compare_two_hop_gas_breakeven,
    quote_univ4_wsteth_reth_exact_out,
    quote_wsteth_two_hop_exact_out,
    select_best_wsteth_two_hop_quote,
    wsteth_two_hop_ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import replay_reth_wsteth_forward as replay
from scripts import run_reth_wsteth_forward_shadow as shadow

# Mainnet-calibrated UniV4 wstETH/rETH pool states (identical to Wave 23 quoter tests).
_PRIMARY_SQRT = 81_864_668_802_076_715_727_670_314_381
_PRIMARY_TICK = 654
_PRIMARY_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
_PRIMARY_LIQ = 100_665_186_451_912_562_370_620

_SECONDARY_SQRT = 81_878_401_383_083_203_901_138_180_977
_SECONDARY_TICK = 658
_SECONDARY_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
_SECONDARY_LIQ = 6_439_470_205_406_877_788_495

_EXCHANGE_RATE_WAD = 1_170_000_000_000_000_000
_BASE_FEE_WEI = 200_000_000  # 0.2 gwei
_BLOCK_BASE = 26_720_000
_TS_BASE = 1_798_300_000  # seconds

# Low-entropy synthetic addresses (never secret candidates).
_MINIPOOL_A = "0x" + "11" * 20
_MINIPOOL_B = "0x" + "22" * 20
_EOA_NON_MINIPOOL = "0x" + "33" * 20
_BURNER_WSTETH = "0x" + "44" * 20
_BURNER_INV = "0x" + "55" * 20
_BURNER_DIRECT = "0x" + "66" * 20
_CALLER = "0x" + "77" * 20


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


_EKUBO_TICK = -216_750
_EKUBO_RAW = _encode_ekubo_raw_mid(_EKUBO_TICK)
_EKUBO_FIXED = ekubo_to_fixed_x128(_EKUBO_RAW)
_EKUBO_LIQ = 40_000_000_000_000_000_000_000


def _bhash(block_num: int) -> str:
    return f"0x{block_num:064x}"


def _tx_hash(seed: int) -> str:
    return f"0x{seed:064x}"


def _u256_word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _i256_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _addr_topic(addr: str) -> str:
    return "0x" + "00" * 12 + addr[2:].lower()


def _ekubo_state_dict() -> dict[str, Any]:
    return {
        "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "venue": EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": _EKUBO_RAW,
        "fixed_sqrt_ratio_x128": _EKUBO_FIXED,
        "tick": _EKUBO_TICK,
        "liquidity": _EKUBO_LIQ,
        "usable": True,
        "status": "ok",
    }


def _v4_primary_state_dict() -> dict[str, Any]:
    return {
        "pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        "venue": UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "token0": WSTETH_TOKEN,
        "token1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": _PRIMARY_PROTO,
        "swap_fee_pips": calculate_univ4_swap_fee(
            UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, _PRIMARY_PROTO, zero_for_one=True
        ),
        "tick_spacing": UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": _PRIMARY_SQRT,
        "tick": _PRIMARY_TICK,
        "liquidity": _PRIMARY_LIQ,
        "usable": True,
        "status": "ok",
    }


def _v4_secondary_state_dict() -> dict[str, Any]:
    return {
        "pool_id": UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "token0": WSTETH_TOKEN,
        "token1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": _SECONDARY_PROTO,
        "swap_fee_pips": calculate_univ4_swap_fee(
            UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, _SECONDARY_PROTO, zero_for_one=True
        ),
        "tick_spacing": UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": _SECONDARY_SQRT,
        "tick": _SECONDARY_TICK,
        "liquidity": _SECONDARY_LIQ,
        "usable": True,
        "status": "ok",
    }


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, Mapping):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _assert_isolated(record: Mapping[str, Any]) -> None:
    assert record["counts_toward_direct_5bps_gate"] is False
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False


def _make_header(
    block_number: int,
    *,
    parent_hash: str | None = None,
    block_hash: str | None = None,
    timestamp: int,
    base_fee_wei: int = _BASE_FEE_WEI,
    transactions: Sequence[str] = (),
    withdrawals: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    return {
        "number": hex(block_number),
        "hash": _bhash(block_number) if block_hash is None else block_hash,
        "parentHash": _bhash(block_number - 1) if parent_hash is None else parent_hash,
        "timestamp": hex(timestamp),
        "baseFeePerGas": hex(base_fee_wei),
        "transactions": list(transactions),
        "withdrawals": [dict(w) for w in withdrawals],
    }


def _encode_slot0(sqrt_price: int, tick: int, protocol_fee: int, lp_fee: int) -> bytes:
    return _u256_word(sqrt_price) + _i256_word(tick) + _u256_word(protocol_fee) + _u256_word(lp_fee)


def _encode_multicall_reply(
    block_number: int,
    *,
    exchange_rate_wad: int = _EXCHANGE_RATE_WAD,
    collateral_wei: int = 0,
    minipool_shares: Mapping[str, tuple[bool, int | None]] | None = None,
    withdrawals_wei: Sequence[tuple[str, int]] = (),
    corrupt_minipool_exists_raw: bytes | None = None,
) -> str:
    """Build canonical Multicall3.aggregate3 return hex matching ``build_wsteth_block_subcalls``."""
    shares_map = {} if minipool_shares is None else minipool_shares
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(block_number)),
        (True, _u256_word(exchange_rate_wad)),
        (True, _u256_word(collateral_wei)),
        (True, encode_ekubo_pool_state_word(_EKUBO_RAW, _EKUBO_TICK, _EKUBO_LIQ)),
    ]
    # Canonical sorted order of CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS: secondary then primary.
    for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _SECONDARY_SQRT,
                        _SECONDARY_TICK,
                        _SECONDARY_PROTO,
                        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_SECONDARY_LIQ)))
        else:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _PRIMARY_SQRT,
                        _PRIMARY_TICK,
                        _PRIMARY_PROTO,
                        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_PRIMARY_LIQ)))

    for addr, _ in withdrawals_wei:
        is_mp, share = shares_map.get(addr.lower(), (False, None))
        if corrupt_minipool_exists_raw is not None:
            items.append((True, corrupt_minipool_exists_raw))
        else:
            items.append((True, _u256_word(1 if is_mp else 0)))
        if share is None:
            items.append((False, b""))
        else:
            items.append((True, _u256_word(share)))

    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def _transfer_log(
    token: str,
    src: str,
    dst: str,
    amount: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _addr_topic(src), _addr_topic(dst)],
        "data": "0x" + _u256_word(amount).hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _burn_log(
    burner: str,
    reth_wei: int,
    eth_wei: int,
    ts: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_topic(burner)],
        "data": "0x" + (_u256_word(reth_wei) + _u256_word(eth_wei) + _u256_word(ts)).hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _ekubo_swap_log(
    sender: str,
    pool_id: str,
    delta0: int,
    delta1: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    payload = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(pool_id[2:])
        + delta0.to_bytes(16, "big", signed=True)
        + delta1.to_bytes(16, "big", signed=True)
        + encode_ekubo_pool_state_word(_EKUBO_RAW, _EKUBO_TICK, _EKUBO_LIQ)
    )
    return {
        "address": EKUBO_CORE,
        "topics": [],
        "data": "0x" + payload.hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _v4_swap_log(
    pool_id: str,
    sender: str,
    amount0: int,
    amount1: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    data = (
        _i256_word(amount0)
        + _i256_word(amount1)
        + _u256_word(_PRIMARY_SQRT)
        + _u256_word(_PRIMARY_LIQ)
        + _i256_word(_PRIMARY_TICK)
        + _u256_word(125)
    )
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, pool_id, _addr_topic(sender)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _make_wsteth_two_hop_receipt(
    *,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
    timestamp: int,
    reth_wei: int,
    wsteth_wei: int,
    eth_in_wei: int,
    eth_redeemed_wei: int,
    gas_used: int = 530_916,
    effective_gas_price_wei: int = _BASE_FEE_WEI + 50_000_000,
    first_log_index: int = 0,
    leg2_pool_id: str = UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
) -> tuple[dict[str, Any], dict[str, Any]]:
    burn_ev = _burn_log(
        _BURNER_WSTETH,
        reth_wei,
        eth_redeemed_wei,
        timestamp,
        log_index=first_log_index + 5,
        tx_hash=tx_hash,
        tx_index=tx_index,
        block_number=block_number,
        block_hash=block_hash,
    )
    logs = [
        _ekubo_swap_log(
            _BURNER_WSTETH,
            EKUBO_ETH_WSTETH_POOL_ID,
            eth_in_wei,
            -wsteth_wei,
            log_index=first_log_index,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _transfer_log(
            WSTETH_TOKEN,
            EKUBO_CORE,
            UNIV4_POOL_MANAGER,
            wsteth_wei,
            log_index=first_log_index + 1,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _v4_swap_log(
            leg2_pool_id,
            _BURNER_WSTETH,
            -wsteth_wei,
            reth_wei,
            log_index=first_log_index + 2,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _transfer_log(
            RETH_TOKEN,
            UNIV4_POOL_MANAGER,
            _BURNER_WSTETH,
            reth_wei,
            log_index=first_log_index + 3,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _transfer_log(
            RETH_TOKEN,
            _BURNER_WSTETH,
            ZERO_ADDRESS,
            reth_wei,
            log_index=first_log_index + 4,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        burn_ev,
    ]
    receipt = {
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "from": _CALLER,
        "to": _BURNER_WSTETH,
        "status": "0x1",
        "gasUsed": hex(gas_used),
        "effectiveGasPrice": hex(effective_gas_price_wei),
        "logs": logs,
    }
    return receipt, burn_ev


def _make_inventory_only_receipt(
    *,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
    timestamp: int,
    reth_wei: int,
    eth_redeemed_wei: int,
    first_log_index: int = 10,
) -> tuple[dict[str, Any], dict[str, Any]]:
    burn_ev = _burn_log(
        _BURNER_INV,
        reth_wei,
        eth_redeemed_wei,
        timestamp,
        log_index=first_log_index + 1,
        tx_hash=tx_hash,
        tx_index=tx_index,
        block_number=block_number,
        block_hash=block_hash,
    )
    logs = [
        _transfer_log(
            RETH_TOKEN,
            _BURNER_INV,
            ZERO_ADDRESS,
            reth_wei,
            log_index=first_log_index,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        burn_ev,
    ]
    receipt = {
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "from": _CALLER,
        "to": _BURNER_INV,
        "status": "0x1",
        "gasUsed": hex(201_968),
        "effectiveGasPrice": hex(_BASE_FEE_WEI),
        "logs": logs,
    }
    return receipt, burn_ev


def _make_direct_eth_reth_receipt(
    *,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
    timestamp: int,
    reth_wei: int,
    eth_in_wei: int,
    eth_redeemed_wei: int,
    first_log_index: int = 20,
) -> tuple[dict[str, Any], dict[str, Any]]:
    burn_ev = _burn_log(
        _BURNER_DIRECT,
        reth_wei,
        eth_redeemed_wei,
        timestamp,
        log_index=first_log_index + 3,
        tx_hash=tx_hash,
        tx_index=tx_index,
        block_number=block_number,
        block_hash=block_hash,
    )
    logs = [
        _ekubo_swap_log(
            _BURNER_DIRECT,
            EKUBO_ETH_RETH_POOL_ID,
            eth_in_wei,
            -reth_wei,
            log_index=first_log_index,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _transfer_log(
            RETH_TOKEN,
            EKUBO_CORE,
            _BURNER_DIRECT,
            reth_wei,
            log_index=first_log_index + 1,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        _transfer_log(
            RETH_TOKEN,
            _BURNER_DIRECT,
            ZERO_ADDRESS,
            reth_wei,
            log_index=first_log_index + 2,
            tx_hash=tx_hash,
            tx_index=tx_index,
            block_number=block_number,
            block_hash=block_hash,
        ),
        burn_ev,
    ]
    receipt = {
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "from": _CALLER,
        "to": _BURNER_DIRECT,
        "status": "0x1",
        "gasUsed": hex(227_000),
        "effectiveGasPrice": hex(_BASE_FEE_WEI),
        "logs": logs,
    }
    return receipt, burn_ev


class _SyntheticRpcServer:
    """Deterministic offline JSON-RPC responder for multi-block shadow tests."""

    def __init__(
        self,
        *,
        head_sequence: Sequence[dict[str, Any]],
        multicall_by_hash: Mapping[str, str],
        logs_by_hash: Mapping[str, list[dict[str, Any]]],
        receipts_by_tx: Mapping[str, dict[str, Any]],
        v4_logs_by_hash: Mapping[str, list[dict[str, Any]]] | None = None,
        head_number_sequence: Sequence[int | str] | None = None,
        headers_by_number: Mapping[int, dict[str, Any]] | None = None,
        fail_on_call_id: int | None = None,
        fail_status: int = 429,
        fail_body: bytes | None = None,
    ) -> None:
        self.head_sequence = list(head_sequence)
        self.head_cursor = 0
        self.head_number_sequence = (
            None if head_number_sequence is None else list(head_number_sequence)
        )
        self.head_number_cursor = 0
        self.headers_by_number = (
            {int(h["number"], 16): h for h in head_sequence}
            if headers_by_number is None
            else dict(headers_by_number)
        )
        self.multicall_by_hash = dict(multicall_by_hash)
        self.logs_by_hash = dict(logs_by_hash)
        self.v4_logs_by_hash = {} if v4_logs_by_hash is None else dict(v4_logs_by_hash)
        self.receipts_by_tx = dict(receipts_by_tx)
        self.fail_on_call_id = fail_on_call_id
        self.fail_status = fail_status
        self.fail_body = fail_body
        self.calls: list[dict[str, Any]] = []

    def __call__(self, _url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body)
        assert isinstance(req, dict)
        self.calls.append(req)
        call_id = int(req["id"])
        if self.fail_on_call_id is not None and call_id == self.fail_on_call_id:
            if self.fail_body is not None:
                return self.fail_status, self.fail_body
            return self.fail_status, b'{"error":"rate_limited"}'
        method = req["method"]
        params = req["params"]
        if method == "eth_chainId":
            result: object = "0x1"
        elif method == "eth_blockNumber":
            assert self.head_number_sequence is not None
            idx = min(self.head_number_cursor, len(self.head_number_sequence) - 1)
            raw_num = self.head_number_sequence[idx]
            self.head_number_cursor += 1
            result = raw_num if isinstance(raw_num, str) else hex(raw_num)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            if tag == "latest":
                idx = min(self.head_cursor, len(self.head_sequence) - 1)
                result = self.head_sequence[idx]
                self.head_cursor += 1
            else:
                result = self.headers_by_number[int(tag, 16)]
        elif method == "eth_call":
            block_tag = params[1]
            bhash = block_tag["blockHash"]
            # Verify aggregate3 calldata actually decodes cleanly.
            calldata = bytes.fromhex(params[0]["data"][2:])
            assert calldata[:4] == shadow.SEL_AGGREGATE3
            abi_decode(["(address,bool,bytes)[]"], calldata[4:])
            result = self.multicall_by_hash[bhash]
        elif method == "eth_getLogs":
            log_filter = params[0]
            bhash = log_filter["blockHash"]
            if log_filter.get("address") == UNIV4_POOL_MANAGER:
                result = self.v4_logs_by_hash.get(bhash, [])
            else:
                result = self.logs_by_hash.get(bhash, [])
        elif method == "eth_getTransactionReceipt":
            tx_hash = params[0]
            result = self.receipts_by_tx[tx_hash]
        else:
            raise AssertionError(f"unexpected RPC method: {method}")
        return 200, canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})


def _make_step_clock(start_ms: int, step_ms: int = 250) -> Callable[[], int]:
    current = [start_ms]

    def _clock() -> int:
        val = current[0]
        current[0] += step_ms
        return val

    return _clock


def _build_three_block_campaign(
    *,
    late_parent_clock: bool = False,
) -> tuple[_SyntheticRpcServer, Callable[[], int], dict[str, Any]]:
    """Build a realistic 3-block campaign:

    - Block H (parent): EIP-4895 withdrawals from verified minipool A (LEB8 5% fee 57/80)
      + verified minipool B (14% fee 129/200) + non-minipool EOA (reverts calculateUserShare).
      Predicts an exact non-round burn size ``pred_reth_wei`` NOT in ``STANDARD_SIZES_WEI``.
    - Block H+1 (child 1):
      1. Non-round ``wsteth_two_hop`` burn matching ``pred_reth_wei`` to 0 wei (gas 530,916)
      2. ``inventory_only`` burn (never misattributed)
      3. ``direct_eth_reth`` burn on Ekubo 0x964a1828 (never misattributed)
      Also repeats block H head once before advancing to H+1.
    - Block H+2 (child 2):
      1. Round static-ladder ``wsteth_two_hop`` burn of ``10**17`` (0.1 rETH, gas 418,774)
         hitting ``static_ladder_exact_hits`` to 0 wei!
    """
    b0 = _BLOCK_BASE
    b1 = _BLOCK_BASE + 1
    b2 = _BLOCK_BASE + 2
    t0 = _TS_BASE
    t1 = _TS_BASE + 12
    t2 = _TS_BASE + 24

    # Block H withdrawals (Gwei):
    # Minipool A: 32,000,000 gwei (0.032 ETH) -> LEB8 5% user share = 32e15 * 57 // 80 = 22.8e15
    # Minipool B: 10,547,871 gwei (real mainnet 0x43008b51...!) -> 129/200 = 6,803,376,795,000,000
    # Non-minipool EOA: 5,000,000 gwei -> getMinipoolExists=False, calculateUserShare reverts
    w_a_gwei = 32_000_000
    w_b_gwei = 10_547_871
    w_eoa_gwei = 5_000_000
    share_a = (w_a_gwei * shadow.GWEI * 57) // 80
    share_b = (w_b_gwei * shadow.GWEI * 129) // 200
    assert share_b == 6_803_376_795_000_000

    collateral_b0 = 15_340_123_456_789_000  # ~0.01534 ETH
    total_eth_b0 = collateral_b0 + share_a + share_b
    pred_reth_wei = (total_eth_b0 * WAD) // _EXCHANGE_RATE_WAD
    assert pred_reth_wei not in STANDARD_SIZES_WEI

    # Compute exact 0-wei 2-hop quote for pred_reth_wei on primary pool 0xf24af07c.
    ekubo_st = _ekubo_state_dict()
    v4_prim = _v4_primary_state_dict()
    q_pred = quote_wsteth_two_hop_exact_out(
        ekubo_st,
        v4_prim,
        pred_reth_wei,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_pred["status"] == "quoted"
    pred_wsteth_in = int(q_pred["wsteth_intermediate_wei"])
    pred_eth_in = int(q_pred["eth_in_wei"])
    pred_eth_redeemed = int(q_pred["eth_redeemed_wei"])

    # Compute exact 0-wei 2-hop quote for static ladder rung 10**17 (0.1 rETH).
    static_reth_wei = 10**17
    assert static_reth_wei in STANDARD_SIZES_WEI
    q_static = quote_wsteth_two_hop_exact_out(
        ekubo_st,
        v4_prim,
        static_reth_wei,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_static["status"] == "quoted"
    static_wsteth_in = int(q_static["wsteth_intermediate_wei"])
    static_eth_in = int(q_static["eth_in_wei"])
    static_eth_redeemed = int(q_static["eth_redeemed_wei"])

    tx_b1_twohop = _tx_hash(101)
    tx_b1_inv = _tx_hash(102)
    tx_b1_direct = _tx_hash(103)
    tx_b2_static = _tx_hash(201)

    h0 = _make_header(
        b0,
        timestamp=t0,
        transactions=(),
        withdrawals=(
            {
                "index": "0x1",
                "validatorIndex": "0x10",
                "address": _MINIPOOL_A,
                "amount": hex(w_a_gwei),
            },
            {
                "index": "0x2",
                "validatorIndex": "0x11",
                "address": _MINIPOOL_B,
                "amount": hex(w_b_gwei),
            },
            {
                "index": "0x3",
                "validatorIndex": "0x12",
                "address": _EOA_NON_MINIPOOL,
                "amount": hex(w_eoa_gwei),
            },
        ),
    )
    h1 = _make_header(
        b1,
        timestamp=t1,
        transactions=(tx_b1_twohop, tx_b1_inv, tx_b1_direct),
        withdrawals=(),
    )
    h2 = _make_header(
        b2,
        timestamp=t2,
        transactions=(tx_b2_static,),
        withdrawals=(),
    )

    w0 = shadow.extract_block_withdrawals_wei(h0)
    mc0 = _encode_multicall_reply(
        b0,
        collateral_wei=collateral_b0,
        minipool_shares={
            _MINIPOOL_A: (True, share_a),
            _MINIPOOL_B: (True, share_b),
            _EOA_NON_MINIPOOL: (False, None),
        },
        withdrawals_wei=w0,
    )
    mc1 = _encode_multicall_reply(b1, collateral_wei=0, withdrawals_wei=())
    mc2 = _encode_multicall_reply(b2, collateral_wei=0, withdrawals_wei=())

    r_b1_twohop, burn_b1_twohop = _make_wsteth_two_hop_receipt(
        tx_hash=tx_b1_twohop,
        tx_index=0,
        block_number=b1,
        block_hash=h1["hash"],
        timestamp=t1,
        reth_wei=pred_reth_wei,
        wsteth_wei=pred_wsteth_in,
        eth_in_wei=pred_eth_in,
        eth_redeemed_wei=pred_eth_redeemed,
        gas_used=530_916,
        first_log_index=0,
    )
    r_b1_inv, burn_b1_inv = _make_inventory_only_receipt(
        tx_hash=tx_b1_inv,
        tx_index=1,
        block_number=b1,
        block_hash=h1["hash"],
        timestamp=t1,
        reth_wei=5 * 10**16,
        eth_redeemed_wei=(5 * 10**16 * _EXCHANGE_RATE_WAD) // WAD,
        first_log_index=10,
    )
    r_b1_direct, burn_b1_direct = _make_direct_eth_reth_receipt(
        tx_hash=tx_b1_direct,
        tx_index=2,
        block_number=b1,
        block_hash=h1["hash"],
        timestamp=t1,
        reth_wei=2 * 10**16,
        eth_in_wei=23_200_000_000_000_000,
        eth_redeemed_wei=(2 * 10**16 * _EXCHANGE_RATE_WAD) // WAD,
        first_log_index=20,
    )
    r_b2_static, burn_b2_static = _make_wsteth_two_hop_receipt(
        tx_hash=tx_b2_static,
        tx_index=0,
        block_number=b2,
        block_hash=h2["hash"],
        timestamp=t2,
        reth_wei=static_reth_wei,
        wsteth_wei=static_wsteth_in,
        eth_in_wei=static_eth_in,
        eth_redeemed_wei=static_eth_redeemed,
        gas_used=418_774,
        first_log_index=0,
    )

    server = _SyntheticRpcServer(
        head_sequence=(h0, h0, h1, h2),  # repeats h0 once before advancing!
        multicall_by_hash={h0["hash"]: mc0, h1["hash"]: mc1, h2["hash"]: mc2},
        logs_by_hash={
            h0["hash"]: [],
            h1["hash"]: [burn_b1_twohop, burn_b1_inv, burn_b1_direct],
            h2["hash"]: [burn_b2_static],
        },
        receipts_by_tx={
            tx_b1_twohop: r_b1_twohop,
            tx_b1_inv: r_b1_inv,
            tx_b1_direct: r_b1_direct,
            tx_b2_static: r_b2_static,
        },
    )

    # Clock helper aligned to Ethereum block timestamps:
    # Call sequence:
    # started_at_ms -> chainId -> poll(h0) -> eth_call(h0) -> quoted_at_ms(h0) -> eth_getLogs(h0)
    # -> poll(h0 repeat) -> poll(h1) -> eth_call(h1) -> quoted_at_ms(h1) -> eth_getLogs(h1)
    # -> receipts(x3) -> poll(h2) -> eth_call(h2) -> quoted_at_ms(h2) -> eth_getLogs(h2)
    # -> receipt(x1) -> retrieved_at_ms
    if late_parent_clock:
        # Block H's quoted_at_ms is timely (t0+9s), but eth_getLogs reservation happens at t1+500ms
        # (>= child timestamp t1 * 1000), making publication_upper_bound_ms unconfirmed!
        stamps = [
            t0 * 1_000,  # started_at_ms
            t0 * 1_000 + 100,  # eth_chainId
            t0 * 1_000 + 400,  # poll h0
            t0 * 1_000 + 800,  # eth_call h0
            t0 * 1_000 + 9_000,  # quoted_at_ms h0 (< t1*1000)
            t1 * 1_000 + 500,  # eth_getLogs h0 (>= t1*1000 -> publication_unconfirmed!)
            t1 * 1_000 + 900,  # repeat poll h0
            t1 * 1_000 + 1_300,  # poll h1
            t1 * 1_000 + 1_700,  # eth_call h1
            t1 * 1_000 + 2_000,  # quoted_at_ms h1
            t1 * 1_000 + 2_400,  # eth_getLogs h1 (< t2*1000 -> timely for h2)
            t1 * 1_000 + 2_800,  # receipt 1
            t1 * 1_000 + 3_200,  # receipt 2
            t1 * 1_000 + 3_600,  # receipt 3
            t2 * 1_000 + 300,  # poll h2
            t2 * 1_000 + 700,  # eth_call h2
            t2 * 1_000 + 1_000,  # quoted_at_ms h2
            t2 * 1_000 + 1_400,  # eth_getLogs h2
            t2 * 1_000 + 1_800,  # receipt b2
            t2 * 1_000 + 2_200,  # retrieved_at_ms
        ]
    else:
        stamps = [
            t0 * 1_000,  # started_at_ms
            t0 * 1_000 + 100,  # eth_chainId
            t0 * 1_000 + 400,  # poll h0
            t0 * 1_000 + 800,  # eth_call h0
            t0 * 1_000 + 1_200,  # quoted_at_ms h0
            t0 * 1_000 + 1_600,  # eth_getLogs h0 (< t1*1000)
            t0 * 1_000 + 6_000,  # repeat poll h0
            t1 * 1_000 + 300,  # poll h1
            t1 * 1_000 + 700,  # eth_call h1
            t1 * 1_000 + 1_100,  # quoted_at_ms h1
            t1 * 1_000 + 1_500,  # eth_getLogs h1 (< t2*1000)
            t1 * 1_000 + 1_900,  # receipt 1
            t1 * 1_000 + 2_300,  # receipt 2
            t1 * 1_000 + 2_700,  # receipt 3
            t2 * 1_000 + 300,  # poll h2
            t2 * 1_000 + 700,  # eth_call h2
            t2 * 1_000 + 1_100,  # quoted_at_ms h2
            t2 * 1_000 + 1_500,  # eth_getLogs h2
            t2 * 1_000 + 1_900,  # receipt b2
            t2 * 1_000 + 2_300,  # retrieved_at_ms
        ]

    idx_box = [0]

    def _clock() -> int:
        pos = idx_box[0]
        if pos < len(stamps):
            idx_box[0] = pos + 1
            return stamps[pos]
        return stamps[-1] + (pos - len(stamps) + 1) * 400

    meta = {
        "pred_reth_wei": pred_reth_wei,
        "pred_wsteth_in": pred_wsteth_in,
        "pred_eth_in": pred_eth_in,
        "static_reth_wei": static_reth_wei,
        "tx_b1_twohop": tx_b1_twohop,
        "tx_b1_inv": tx_b1_inv,
        "tx_b1_direct": tx_b1_direct,
        "tx_b2_static": tx_b2_static,
    }
    return server, _clock, meta


# ---------------------------------------------------------------------------
# End-to-end live capture + offline replay tests
# ---------------------------------------------------------------------------


def test_end_to_end_minipool_parent_predicted_0wei_hit_and_gas_edge(tmp_path: Path) -> None:
    server, clock, meta = _build_three_block_campaign()
    out_dir = tmp_path / "capture"
    expected_plan = wsteth_two_hop_ladder_plan(
        10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=shadow.DEFAULT_MAX_TICKS_PER_POOL
    )

    report = shadow.run_wsteth_forward_shadow(
        out_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        direct_quote_sizes_wei="standard",
        our_executor_gas=271_555,
        competitor_gas=530_916,
        http_post=server,
        clock=clock,
    )

    _assert_no_floats(report)
    _assert_isolated(report)
    assert report["schema"] == "oasis.reth-wsteth-forward-shadow.v1"
    assert report["fault"] is None
    assert report["stop_reason"] == "max_blocks_reached"
    assert report["summary"]["blocks_observed"] == 3
    assert report["summary"]["burns_observed"] == 4
    assert report["summary"]["receipts_captured"] == 4
    assert report["summary"]["blocks_with_verified_minipools"] == 1
    assert report["summary"]["total_verified_minipools"] == 2
    assert (out_dir / shadow.PLAN_NAME).is_file()
    assert (out_dir / shadow.LEDGER_NAME).is_file()
    assert report["config"]["wsteth_two_hop_plan"]["plan_sha256"] == expected_plan["plan_sha256"]

    # Block 0 must have pre-issued the exact non-round parent-predicted quantity + gas breakeven.
    b0_pred = report["blocks"][0]["parent_predicted_quotes"]
    _assert_isolated(b0_pred)
    assert str(meta["pred_reth_wei"]) in b0_pred["parent_predicted_sizes_wei"]
    pred_quote_entry = next(
        q for q in b0_pred["quotes"] if q["reth_out_wei"] == str(meta["pred_reth_wei"])
    )
    assert "floor" in pred_quote_entry["roles"]
    assert pred_quote_entry["selection"]["status"] == "quoted"
    assert pred_quote_entry["gas_breakeven"]["atomic_gas_used"] == 271_555
    assert pred_quote_entry["gas_breakeven"]["competitor_gas_used"] == 530_916
    assert int(pred_quote_entry["gas_breakeven"]["gas_savings_wei"]) == (
        (530_916 - 271_555) * _BASE_FEE_WEI
    )

    # Now run offline zero-RPC replay!
    replayed = replay.replay_wsteth_forward(
        out_dir / shadow.REPORT_NAME,
        expected_plan["plan_sha256"],
    )
    _assert_no_floats(replayed)
    _assert_isolated(replayed)
    assert replayed["schema"] == "oasis.reth-wsteth-forward-replay.v1"
    assert replayed["requests_used"] == 0
    assert replayed["plan_pin_matched"] is True
    assert replayed["blocks_verified"] == 3
    assert replayed["parent_child_pairs"] == 2
    assert replayed["timely_publication_confirmed_pairs"] == 2
    assert replayed["late_quote_pairs"] == 0
    assert replayed["publication_unconfirmed_pairs"] == 0

    val = replayed["two_hop_validation"]
    _assert_isolated(val)
    assert val["threshold_bps"] == 5
    assert val["total_two_hop_fills"] == 2
    assert val["timely_two_hop_fills"] == 2

    # Parent-predicted exact 0-wei hit on non-round mainnet-style burn!
    pp = val["parent_predicted_exact_hits"]
    _assert_isolated(pp)
    assert pp["count"] == 1
    assert pp["counts_toward_two_hop_threshold"] is True
    assert pp["within_threshold"] is True
    assert pp["tx_hashes"] == [meta["tx_b1_twohop"]]
    assert pp["leg2_wsteth_in_error_bps"]["median_exact_bps"] == {
        "numerator": "0",
        "denominator": "1",
    }
    assert pp["leg1_eth_in_error_bps"]["median_exact_bps"] == {
        "numerator": "0",
        "denominator": "1",
    }
    assert pp["end_to_end_eth_per_reth_error_bps"]["median_exact_bps"] == {
        "numerator": "0",
        "denominator": "1",
    }

    # Static ladder exact 0-wei hit on 0.1 rETH burn in block H+2!
    sl = val["static_ladder_exact_hits"]
    _assert_isolated(sl)
    assert sl["count"] == 1
    assert sl["counts_toward_two_hop_threshold"] is True
    assert sl["within_threshold"] is True
    assert sl["tx_hashes"] == [meta["tx_b2_static"]]
    assert sl["end_to_end_eth_per_reth_error_bps"]["median_exact_bps"] == {
        "numerator": "0",
        "denominator": "1",
    }

    # Curve diagnostic paired the off-rung non-round fill, NEVER counting toward threshold!
    cd = val["curve_diagnostic_pairs"]
    _assert_isolated(cd)
    assert cd["count"] == 1
    assert cd["counts_toward_two_hop_threshold"] is False
    assert cd["tx_hashes"] == [meta["tx_b1_twohop"]]
    assert cd["end_to_end_eth_per_reth_error_bps"]["median_exact_bps"] == {
        "numerator": "0",
        "denominator": "1",
    }

    # Combined pre-issued exact hits pass 5 bps gate cleanly.
    comb = val["combined_preissued_exact_hits"]
    _assert_isolated(comb)
    assert comb["count"] == 2
    assert comb["status"] == "within_threshold"
    assert comb["within_threshold"] is True
    assert comb["blockers"] == {}

    # Competitive gas edge: 530,916 - 271,555 = +259,361 gas on fill 1!
    comp_b1 = next(c for c in val["comparisons"] if c["tx_hash"] == meta["tx_b1_twohop"])
    _assert_isolated(comp_b1)
    assert comp_b1["status"] == "matched_parent_predicted"
    assert comp_b1["primary_match_tier"] == "parent_predicted_exact"
    assert comp_b1["leg2_wsteth_in_diff_wei"] == "0"
    assert comp_b1["leg1_eth_in_diff_wei"] == "0"
    assert comp_b1["competitive_gas_edge"]["gas_saved_vs_winner"] == 259_361
    assert int(comp_b1["competitive_gas_edge"]["implied_gas_savings_wei_at_base_fee"]) == (
        259_361 * _BASE_FEE_WEI
    )
    assert comp_b1["static_ladder_match"]["status"] == "amount_not_on_static_rung"
    assert comp_b1["curve_diagnostic_match"]["counts_toward_two_hop_threshold"] is False

    edge_summary = val["competitive_gas_edge"]
    assert edge_summary["our_executor_gas"] == 271_555
    assert edge_summary["two_hop_fills_evaluated"] == 2
    assert edge_summary["fills_beating_winner_gas"] == 2
    expected_total_gas_saved = (530_916 - 271_555) + (418_774 - 271_555)
    assert int(edge_summary["total_implied_gas_savings_wei_at_base_fee"]) == (
        expected_total_gas_saved * _BASE_FEE_WEI
    )

    # inventory_only & direct_eth_reth burns cleanly separated, NEVER misattributed!
    non_two_hop = {row["tx_hash"]: row for row in replayed["non_two_hop_burns"]}
    assert set(non_two_hop) == {meta["tx_b1_inv"], meta["tx_b1_direct"]}
    assert non_two_hop[meta["tx_b1_inv"]]["route_class"] == ROUTE_CLASS_INVENTORY_ONLY
    assert non_two_hop[meta["tx_b1_direct"]]["route_class"] == ROUTE_CLASS_DIRECT_ETH_RETH
    for row in non_two_hop.values():
        _assert_isolated(row)
        assert row["counts_toward_two_hop_threshold"] is False

    attr_counts = replayed["route_attribution_summary"]["route_class_counts"]
    assert attr_counts[ROUTE_CLASS_WSTETH_TWO_HOP] == 2
    assert attr_counts[ROUTE_CLASS_INVENTORY_ONLY] == 1
    assert attr_counts[ROUTE_CLASS_DIRECT_ETH_RETH] == 1


def test_curve_diagnostic_only_fill_never_satisfies_two_hop_threshold(tmp_path: Path) -> None:
    """An off-rung, unpredicted 2-hop fill pairs on frozen curve only (does NOT pass gate)."""
    b0, b1 = _BLOCK_BASE, _BLOCK_BASE + 1
    t0, t1 = _TS_BASE, _TS_BASE + 12
    # Off-rung size between 1e16 and 2e16; parent collateral=0 and withdrawals=[] -> unpredicted.
    off_rung_reth = 13_456_789_012_345_678
    assert off_rung_reth not in STANDARD_SIZES_WEI
    q_off = quote_wsteth_two_hop_exact_out(
        _ekubo_state_dict(),
        _v4_primary_state_dict(),
        off_rung_reth,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_off["status"] == "quoted"

    tx_off = _tx_hash(301)
    h0 = _make_header(b0, timestamp=t0)
    h1 = _make_header(b1, timestamp=t1, transactions=(tx_off,))
    mc0 = _encode_multicall_reply(b0, collateral_wei=0)
    mc1 = _encode_multicall_reply(b1, collateral_wei=0)
    r_off, burn_off = _make_wsteth_two_hop_receipt(
        tx_hash=tx_off,
        tx_index=0,
        block_number=b1,
        block_hash=h1["hash"],
        timestamp=t1,
        reth_wei=off_rung_reth,
        wsteth_wei=int(q_off["wsteth_intermediate_wei"]),
        eth_in_wei=int(q_off["eth_in_wei"]),
        eth_redeemed_wei=int(q_off["eth_redeemed_wei"]),
        gas_used=400_000,
    )
    server = _SyntheticRpcServer(
        head_sequence=(h0, h1),
        multicall_by_hash={h0["hash"]: mc0, h1["hash"]: mc1},
        logs_by_hash={h0["hash"]: [], h1["hash"]: [burn_off]},
        receipts_by_tx={tx_off: r_off},
    )
    stamps = [
        t0 * 1_000,  # started_at_ms
        t0 * 1_000 + 100,  # eth_chainId
        t0 * 1_000 + 400,  # poll h0
        t0 * 1_000 + 800,  # eth_call h0
        t0 * 1_000 + 1_200,  # quoted_at_ms h0
        t0 * 1_000 + 1_600,  # eth_getLogs h0 (< t1 * 1000)
        t1 * 1_000 + 300,  # poll h1
        t1 * 1_000 + 700,  # eth_call h1
        t1 * 1_000 + 1_100,  # quoted_at_ms h1
        t1 * 1_000 + 1_500,  # eth_getLogs h1
        t1 * 1_000 + 1_900,  # receipt
        t1 * 1_000 + 2_300,  # retrieved_at_ms
    ]
    idx_box = [0]

    def _clock() -> int:
        pos = idx_box[0]
        idx_box[0] = pos + 1
        return stamps[pos] if pos < len(stamps) else stamps[-1] + 500

    out_dir = tmp_path / "curve_only"
    report = shadow.run_wsteth_forward_shadow(
        out_dir,
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=server,
        clock=_clock,
    )
    plan_sha = report["config"]["wsteth_two_hop_plan"]["plan_sha256"]
    replayed = replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)
    val = replayed["two_hop_validation"]
    assert val["parent_predicted_exact_hits"]["count"] == 0
    assert val["static_ladder_exact_hits"]["count"] == 0
    assert val["curve_diagnostic_pairs"]["count"] == 1
    assert val["curve_diagnostic_pairs"]["counts_toward_two_hop_threshold"] is False
    assert val["combined_preissued_exact_hits"]["count"] == 0
    assert val["combined_preissued_exact_hits"]["within_threshold"] is None
    assert val["combined_preissued_exact_hits"]["status"] == "insufficient_evidence"
    assert val["combined_preissued_exact_hits"]["blockers"] == {"curve_diagnostic_only": 1}

    # CLI must exit 3 (not 0) because curve_diagnostic_only does not satisfy pre-issued gate.
    replay_out = tmp_path / "curve_replay.json"
    rc = replay.main(
        [
            "--shadow",
            str(out_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc == 3


# ---------------------------------------------------------------------------
# Fail-closed tamper, reorg, timing, plan-pin, symlink & overwrite tests
# ---------------------------------------------------------------------------


def _run_clean_capture(tmp_path: Path, name: str = "clean") -> tuple[Path, str]:
    server, clock, _ = _build_three_block_campaign()
    out_dir = tmp_path / name
    report = shadow.run_wsteth_forward_shadow(
        out_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=server,
        clock=clock,
    )
    assert report["fault"] is None
    plan_sha = str(report["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    return out_dir, plan_sha


def test_tampered_rpc_bytes_fails_closed(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_capture(tmp_path, "tamper_rpc")
    rpc_resp = out_dir / "rpc" / "003-eth_call.response"
    original = rpc_resp.read_bytes()
    rpc_resp.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


def test_unaccounted_rpc_and_quote_files_fail_closed(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_capture(tmp_path, "extra_rpc")
    extra_rpc = out_dir / "rpc" / "999-eth_call.response"
    extra_rpc.write_bytes(b"{}")
    with pytest.raises(ValueError, match="unaccounted or missing files in rpc/"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)
    extra_rpc.unlink()

    extra_quote = out_dir / shadow.QUOTES_DIR / "999.json"
    extra_quote.write_bytes(b"{}")
    with pytest.raises(ValueError, match="unaccounted or missing files in quotes/"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


def test_tampered_sqlite_ledger_fails_closed(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_capture(tmp_path, "tamper_ledger")
    conn = sqlite3.connect(out_dir / shadow.LEDGER_NAME)
    conn.execute("DELETE FROM rpc_usage WHERE seq = (SELECT MAX(seq) FROM rpc_usage)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="ledger count disagrees"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


def test_wrong_expected_plan_sha256_fails_closed(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_capture(tmp_path, "wrong_plan")
    wrong_sha = ("0" if plan_sha[0] != "0" else "1") + plan_sha[1:]
    with pytest.raises(ValueError, match="plan_sha256 mismatch"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, wrong_sha)

    rc = replay.main(
        [
            "--shadow",
            str(out_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            wrong_sha,
            "--out",
            str(tmp_path / "should_not_exist.json"),
        ]
    )
    assert rc == 2
    assert not (tmp_path / "should_not_exist.json").exists()


def test_reorg_and_non_contiguous_block_jump_fail_closed(tmp_path: Path) -> None:
    b0, b1 = _BLOCK_BASE, _BLOCK_BASE + 1
    t0, t1 = _TS_BASE, _TS_BASE + 12

    # Case 1: broken parentHash (reorg) during capture.
    h0 = _make_header(b0, timestamp=t0)
    h1_reorg = _make_header(b1, parent_hash=_bhash(999_999), timestamp=t1)
    server_reorg = _SyntheticRpcServer(
        head_sequence=(h0, h1_reorg),
        multicall_by_hash={h0["hash"]: _encode_multicall_reply(b0)},
        logs_by_hash={h0["hash"]: []},
        receipts_by_tx={},
    )
    reorg_dir = tmp_path / "reorg_capture"
    rep = shadow.run_wsteth_forward_shadow(
        reorg_dir,
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=server_reorg,
        clock=_make_step_clock(t0 * 1_000, step_ms=500),
    )
    assert rep["fault"] is not None
    assert rep["fault"]["error_type"] == "ReorgDetected"
    with pytest.raises(ValueError, match="without fault"):
        replay.replay_wsteth_forward(
            reorg_dir / shadow.REPORT_NAME,
            rep["config"]["wsteth_two_hop_plan"]["plan_sha256"],
        )

    # Case 2: skipped block height (H -> H+2) during capture.
    h2_skip = _make_header(b0 + 2, timestamp=t0 + 24)
    server_skip = _SyntheticRpcServer(
        head_sequence=(h0, h2_skip),
        multicall_by_hash={h0["hash"]: _encode_multicall_reply(b0)},
        logs_by_hash={h0["hash"]: []},
        receipts_by_tx={},
    )
    skip_dir = tmp_path / "skip_capture"
    rep_skip = shadow.run_wsteth_forward_shadow(
        skip_dir,
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=server_skip,
        clock=_make_step_clock(t0 * 1_000, step_ms=500),
    )
    assert rep_skip["fault"] is not None
    assert rep_skip["fault"]["error_type"] == "BlockGap"

    # Case 3: broken parentHash forged directly in a resealed archive -> replay rejects!
    out_dir, plan_sha = _run_clean_capture(tmp_path, "forged_reorg")
    # Find the eth_getBlockByNumber response for block H+1 (id 6 in 3-block campaign).
    raw_report = json.loads((out_dir / shadow.REPORT_NAME).read_bytes())
    b1_header_id = int(raw_report["blocks"][1]["header_evidence_id"])
    resp_path = out_dir / "rpc" / f"{b1_header_id:03d}-eth_getBlockByNumber.response"
    env = json.loads(resp_path.read_bytes())
    env["result"]["parentHash"] = _bhash(888_888)
    new_bytes = canonical_json(env)
    resp_path.write_bytes(new_bytes)
    raw_report["evidence"][b1_header_id - 1]["response_sha256"] = sha256_hex(new_bytes)
    raw_report["blocks"][1]["parent_hash"] = _bhash(888_888)
    resealed = shadow.seal_wsteth_shadow_report(raw_report)
    (out_dir / shadow.REPORT_NAME).write_bytes(canonical_json(resealed))
    with pytest.raises(ValueError, match="broken parent-child block hash linkage"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


def test_late_publication_bound_and_forged_quote_clock_fail_closed(tmp_path: Path) -> None:
    # Case 1: publication_upper_bound_ms >= child_timestamp * 1000 rejects block H+1 hit!
    server, clock, meta = _build_three_block_campaign(late_parent_clock=True)
    out_dir = tmp_path / "late_pub"
    report = shadow.run_wsteth_forward_shadow(
        out_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=server,
        clock=clock,
    )
    plan_sha = str(report["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    replayed = replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)
    assert replayed["publication_unconfirmed_pairs"] == 1
    assert replayed["timely_publication_confirmed_pairs"] == 1
    val = replayed["two_hop_validation"]
    # Block H+1 fill MUST NOT count toward parent_predicted_exact_hits or curve_diagnostic_pairs!
    assert val["parent_predicted_exact_hits"]["count"] == 0
    assert val["curve_diagnostic_pairs"]["count"] == 0
    comp_b1 = next(c for c in val["comparisons"] if c["tx_hash"] == meta["tx_b1_twohop"])
    assert comp_b1["status"] == "publication_unconfirmed"
    assert comp_b1["counts_toward_two_hop_threshold"] is False
    # Blockers prevent combined_preissued_exact_hits from passing!
    assert val["combined_preissued_exact_hits"]["status"] == "insufficient_evidence"
    assert val["combined_preissued_exact_hits"]["within_threshold"] is None
    assert val["combined_preissued_exact_hits"]["blockers"] == {"publication_unconfirmed": 1}

    # Case 2: forged quoted_at_ms > publication_upper_bound_ms fails closed with ValueError!
    raw_report = copy.deepcopy(report)
    b0_state_id = int(raw_report["blocks"][0]["state_evidence_id"])
    forged_ms = _TS_BASE * 1_000 + 50_000  # well after eth_getLogs reservation
    raw_report["blocks"][0]["quoted_at_ms"] = forged_ms
    q_path = out_dir / shadow.QUOTES_DIR / f"{b0_state_id:03d}.json"
    q_obj = json.loads(q_path.read_bytes())
    q_obj["quoted_at_ms"] = forged_ms
    q_path.write_bytes(canonical_json(q_obj))
    resealed = shadow.seal_wsteth_shadow_report(raw_report)
    (out_dir / shadow.REPORT_NAME).write_bytes(canonical_json(resealed))
    with pytest.raises(ValueError, match="quoted_at_ms"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


def test_replay_refuses_symlink_and_overwrite_out(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_capture(tmp_path, "out_safety")
    shadow_path = out_dir / shadow.REPORT_NAME

    # 1. Existing file at --out must be refused without overwriting.
    existing = tmp_path / "existing.json"
    existing.write_text("sentinel", encoding="utf-8")
    rc_existing = replay.main(
        [
            "--shadow",
            str(shadow_path),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(existing),
        ]
    )
    assert rc_existing == 2
    assert existing.read_text(encoding="utf-8") == "sentinel"

    # 2. Dangling symlink at --out must be refused.
    dangling_link = tmp_path / "dangling_out.json"
    dangling_link.symlink_to(tmp_path / "target_does_not_exist.json")
    rc_link = replay.main(
        [
            "--shadow",
            str(shadow_path),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(dangling_link),
        ]
    )
    assert rc_link == 2
    assert not (tmp_path / "target_does_not_exist.json").exists()

    # 3. Symlinked parent directory for --out must be refused.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    rc_dir = replay.main(
        [
            "--shadow",
            str(shadow_path),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(link_dir / "replay.json"),
        ]
    )
    assert rc_dir == 2
    assert not (real_dir / "replay.json").exists()

    # 4. Symlinked --shadow input must be refused.
    link_shadow = tmp_path / "link_shadow.json"
    link_shadow.symlink_to(shadow_path)
    rc_shadow = replay.main(
        [
            "--shadow",
            str(link_shadow),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(tmp_path / "valid_out.json"),
        ]
    )
    assert rc_shadow == 2


def test_minipool_multicall_failures_and_http_429_stop_one_shot(tmp_path: Path) -> None:
    b0 = _BLOCK_BASE
    t0 = _TS_BASE
    h0 = _make_header(
        b0,
        timestamp=t0,
        withdrawals=(
            {
                "index": "0x1",
                "validatorIndex": "0x10",
                "address": _MINIPOOL_A,
                "amount": hex(10_000_000),  # 0.01 ETH
            },
        ),
    )
    w0 = shadow.extract_block_withdrawals_wei(h0)

    # 1. Verified minipool whose calculateUserShare reverts -> fail closed!
    mc_revert = _encode_multicall_reply(
        b0,
        minipool_shares={_MINIPOOL_A: (True, None)},
        withdrawals_wei=w0,
    )
    rep_rev = shadow.run_wsteth_forward_shadow(
        tmp_path / "mp_revert",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=_SyntheticRpcServer(
            head_sequence=(h0,),
            multicall_by_hash={h0["hash"]: mc_revert},
            logs_by_hash={},
            receipts_by_tx={},
        ),
        clock=_make_step_clock(t0 * 1_000),
    )
    assert rep_rev["fault"] is not None
    assert "reverted" in rep_rev["fault"]["detail"]

    # 2. Verified minipool returning user_share > withdrawal_wei -> fail closed!
    mc_overflow = _encode_multicall_reply(
        b0,
        minipool_shares={_MINIPOOL_A: (True, 10_000_000 * shadow.GWEI + 1)},
        withdrawals_wei=w0,
    )
    rep_ov = shadow.run_wsteth_forward_shadow(
        tmp_path / "mp_overflow",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=_SyntheticRpcServer(
            head_sequence=(h0,),
            multicall_by_hash={h0["hash"]: mc_overflow},
            logs_by_hash={},
            receipts_by_tx={},
        ),
        clock=_make_step_clock(t0 * 1_000),
    )
    assert rep_ov["fault"] is not None
    assert "user_share" in rep_ov["fault"]["detail"]

    # 3. Non-canonical ABI bool (2) for getMinipoolExists -> fail closed!
    mc_bad_bool = _encode_multicall_reply(
        b0,
        minipool_shares={_MINIPOOL_A: (True, 100)},
        withdrawals_wei=w0,
        corrupt_minipool_exists_raw=_u256_word(2),
    )
    rep_bool = shadow.run_wsteth_forward_shadow(
        tmp_path / "mp_bad_bool",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=_SyntheticRpcServer(
            head_sequence=(h0,),
            multicall_by_hash={h0["hash"]: mc_bad_bool},
            logs_by_hash={},
            receipts_by_tx={},
        ),
        clock=_make_step_clock(t0 * 1_000),
    )
    assert rep_bool["fault"] is not None
    assert "canonical ABI bool" in rep_bool["fault"]["detail"]

    # 4. HTTP 429 on call 2 stops one-shot with ZERO retries and ledger matches requests_used!
    server_429 = _SyntheticRpcServer(
        head_sequence=(h0,),
        multicall_by_hash={},
        logs_by_hash={},
        receipts_by_tx={},
        fail_on_call_id=2,
        fail_status=429,
    )
    rep_429 = shadow.run_wsteth_forward_shadow(
        tmp_path / "http_429",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server_429,
        clock=_make_step_clock(t0 * 1_000),
    )
    assert rep_429["fault"] is not None
    assert rep_429["fault"]["error_type"] == "RateLimited"
    assert rep_429["requests_used"] == 2
    assert len(server_429.calls) == 2


def test_cli_capture_and_replay_roundtrip_strict_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server, clock, _ = _build_three_block_campaign()
    cap_dir = tmp_path / "cli_cap"
    replay_out = tmp_path / "cli_replay.json"

    rc_cap = shadow.main(
        [
            "--rpc-url",
            "https://eth.drpc.org",
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
            "--direct-quote-sizes-wei",
            "standard",
            "--our-executor-gas",
            "271555",
            "--competitor-gas",
            "530916",
        ],
        http_post=server,
        clock=clock,
    )
    assert rc_cap == 0
    cap_stdout = json.loads(capsys.readouterr().out)
    _assert_isolated(cap_stdout)
    plan_sha = str(cap_stdout["plan_sha256"])

    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    rep_stdout = json.loads(capsys.readouterr().out)
    _assert_isolated(rep_stdout)
    assert rep_stdout["requests_used"] == 0
    assert rep_stdout["parent_predicted_exact_hits"] == 1
    assert rep_stdout["static_ladder_exact_hits"] == 1
    assert rep_stdout["curve_diagnostic_pairs"] == 1
    assert rep_stdout["within_threshold"] is True

    written = json.loads(replay_out.read_bytes())
    _assert_no_floats(written)
    _assert_isolated(written)
    assert written["report_sha256"] == rep_stdout["report_sha256"]


def test_outside_threshold_error_and_projection_tamper_and_float_refusal(tmp_path: Path) -> None:
    # 1. Floats strictly refused on poll_interval_s; exact decimal string works.
    assert shadow.parse_poll_interval_ms("1.5") == 1_500
    assert shadow.parse_poll_interval_ms(0) == 0
    with pytest.raises(TypeError, match="floats prohibited"):
        shadow.parse_poll_interval_ms(1.5)  # type: ignore[arg-type]

    # 2. Realized fill deviating > 5 bps from pre-issued parent-predicted quote -> outside_threshold
    b0, b1 = _BLOCK_BASE, _BLOCK_BASE + 1
    t0, t1 = _TS_BASE, _TS_BASE + 12
    collateral_b0 = 40_000_000_000_000_000
    pred_reth = (collateral_b0 * WAD) // _EXCHANGE_RATE_WAD
    q_pred = quote_wsteth_two_hop_exact_out(
        _ekubo_state_dict(),
        _v4_primary_state_dict(),
        pred_reth,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_pred["status"] == "quoted"
    # Realize 10 bps worse ETH input than pre-issued quote (> 5 bps threshold).
    bad_eth_in = (int(q_pred["eth_in_wei"]) * 10_010) // 10_000
    tx_bad = _tx_hash(401)
    h0 = _make_header(b0, timestamp=t0)
    h1 = _make_header(b1, timestamp=t1, transactions=(tx_bad,))
    r_bad, burn_bad = _make_wsteth_two_hop_receipt(
        tx_hash=tx_bad,
        tx_index=0,
        block_number=b1,
        block_hash=h1["hash"],
        timestamp=t1,
        reth_wei=pred_reth,
        wsteth_wei=int(q_pred["wsteth_intermediate_wei"]),
        eth_in_wei=bad_eth_in,
        eth_redeemed_wei=int(q_pred["eth_redeemed_wei"]),
        gas_used=400_000,
    )
    stamps = [
        t0 * 1_000,
        t0 * 1_000 + 100,
        t0 * 1_000 + 400,
        t0 * 1_000 + 800,
        t0 * 1_000 + 1_200,
        t0 * 1_000 + 1_600,
        t1 * 1_000 + 300,
        t1 * 1_000 + 700,
        t1 * 1_000 + 1_100,
        t1 * 1_000 + 1_500,
        t1 * 1_000 + 1_900,
        t1 * 1_000 + 2_300,
    ]
    pos_box = [0]

    def _clock() -> int:
        pos = pos_box[0]
        pos_box[0] = pos + 1
        return stamps[pos] if pos < len(stamps) else stamps[-1] + 500

    out_dir = tmp_path / "outside_thresh"
    rep = shadow.run_wsteth_forward_shadow(
        out_dir,
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=200,
        http_post=_SyntheticRpcServer(
            head_sequence=(h0, h1),
            multicall_by_hash={
                h0["hash"]: _encode_multicall_reply(b0, collateral_wei=collateral_b0),
                h1["hash"]: _encode_multicall_reply(b1, collateral_wei=0),
            },
            logs_by_hash={h0["hash"]: [], h1["hash"]: [burn_bad]},
            receipts_by_tx={tx_bad: r_bad},
        ),
        clock=_clock,
    )
    plan_sha = str(rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    replayed = replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)
    val = replayed["two_hop_validation"]
    assert val["parent_predicted_exact_hits"]["count"] == 1
    assert val["parent_predicted_exact_hits"]["within_threshold"] is False
    assert val["combined_preissued_exact_hits"]["status"] == "outside_threshold"
    assert val["combined_preissued_exact_hits"]["within_threshold"] is False

    # 3. Tampered report_sha256 fails closed.
    bad_rep = copy.deepcopy(rep)
    bad_rep["summary"]["burns_observed"] = 999
    (out_dir / shadow.REPORT_NAME).write_bytes(canonical_json(bad_rep))
    with pytest.raises(ValueError, match="report_sha256"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)

    # 4. Tampered summary EVEN WITH resealed report_sha256 fails closed!
    resealed_bad = shadow.seal_wsteth_shadow_report(bad_rep)
    (out_dir / shadow.REPORT_NAME).write_bytes(canonical_json(resealed_bad))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_wsteth_forward(out_dir / shadow.REPORT_NAME, plan_sha)


# ---------------------------------------------------------------------------
# Wave 28: Opt-in natural UniV4 0xf24af07c/0x5a28ed79 swap capture & replay
# ---------------------------------------------------------------------------


def _build_natural_v4_campaign(
    *,
    late_parent_clock: bool = False,
) -> tuple[_SyntheticRpcServer, Callable[[], int], dict[str, Any]]:
    """Build a 3-block lull campaign (ZERO TokensBurned burns, REAL natural UniV4 swaps)."""
    b0, b1, b2 = _BLOCK_BASE, _BLOCK_BASE + 1, _BLOCK_BASE + 2
    t0, t1, t2 = _TS_BASE, _TS_BASE + 12, _TS_BASE + 24

    # Parent block H has a verified minipool withdrawal yielding non-round pred_reth_wei.
    w_a_gwei = 32_000_000
    share_a = (w_a_gwei * shadow.GWEI * 57) // 80
    collateral_b0 = 15_340_123_456_789_000
    pred_reth_wei = ((collateral_b0 + share_a) * WAD) // _EXCHANGE_RATE_WAD
    assert pred_reth_wei not in STANDARD_SIZES_WEI

    v4_prim = _v4_primary_state_dict()
    v4_sec = _v4_secondary_state_dict()

    q_pred = quote_univ4_wsteth_reth_exact_out(v4_prim, (), pred_reth_wei)
    assert q_pred["status"] == "quoted"
    pred_wsteth = int(q_pred["wsteth_in_wei"])

    static_reth_wei = 10**17  # 0.1 rETH on STANDARD_SIZES_WEI
    q_static = quote_univ4_wsteth_reth_exact_out(v4_prim, (), static_reth_wei)
    assert q_static["status"] == "quoted"
    static_wsteth = int(q_static["wsteth_in_wei"])

    off_rung_reth = 13_456_789_012_345_678
    assert off_rung_reth not in STANDARD_SIZES_WEI
    q_sec = quote_univ4_wsteth_reth_exact_out(v4_sec, (), off_rung_reth)
    assert q_sec["status"] == "quoted"
    sec_wsteth = int(q_sec["wsteth_in_wei"])

    b2_reth = 25_000_000_000_000_000
    q_b2 = quote_univ4_wsteth_reth_exact_out(v4_prim, (), b2_reth)
    assert q_b2["status"] == "quoted"
    b2_quoted_wsteth = int(q_b2["wsteth_in_wei"])
    # Realize +2 bps higher wstETH input on block H+2 to verify exact Fraction error bps.
    b2_realized_wsteth = (b2_quoted_wsteth * 10_002) // 10_000

    tx_b1_pred = _tx_hash(701)
    tx_b1_static = _tx_hash(702)
    tx_b1_sec = _tx_hash(703)
    tx_b1_rev = _tx_hash(704)
    tx_b2_buy = _tx_hash(705)

    h0 = _make_header(
        b0,
        timestamp=t0,
        withdrawals=(
            {
                "index": "0x1",
                "validatorIndex": "0x10",
                "address": _MINIPOOL_A,
                "amount": hex(w_a_gwei),
            },
        ),
    )
    h1 = _make_header(
        b1,
        timestamp=t1,
        transactions=(tx_b1_pred, tx_b1_static, tx_b1_sec, tx_b1_rev),
    )
    h2 = _make_header(b2, timestamp=t2, transactions=(tx_b2_buy,))

    w0 = shadow.extract_block_withdrawals_wei(h0)
    mc0 = _encode_multicall_reply(
        b0,
        collateral_wei=collateral_b0,
        minipool_shares={_MINIPOOL_A: (True, share_a)},
        withdrawals_wei=w0,
    )
    mc1 = _encode_multicall_reply(b1, collateral_wei=0)
    mc2 = _encode_multicall_reply(b2, collateral_wei=0)

    b1_v4_logs = [
        _v4_swap_log(
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            _CALLER,
            -pred_wsteth,
            pred_reth_wei,
            log_index=2,
            tx_hash=tx_b1_pred,
            tx_index=0,
            block_number=b1,
            block_hash=h1["hash"],
        ),
        _v4_swap_log(
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            _CALLER,
            -static_wsteth,
            static_reth_wei,
            log_index=5,
            tx_hash=tx_b1_static,
            tx_index=1,
            block_number=b1,
            block_hash=h1["hash"],
        ),
        _v4_swap_log(
            UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
            _CALLER,
            -sec_wsteth,
            off_rung_reth,
            log_index=9,
            tx_hash=tx_b1_sec,
            tx_index=2,
            block_number=b1,
            block_hash=h1["hash"],
        ),
        # Reverse swap (rETH -> wstETH: amount0 > 0, amount1 < 0) must not count as a buy.
        _v4_swap_log(
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            _CALLER,
            5_000_000_000_000_000,
            -4_900_000_000_000_000,
            log_index=12,
            tx_hash=tx_b1_rev,
            tx_index=3,
            block_number=b1,
            block_hash=h1["hash"],
        ),
    ]
    b2_v4_logs = [
        _v4_swap_log(
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            _CALLER,
            -b2_realized_wsteth,
            b2_reth,
            log_index=3,
            tx_hash=tx_b2_buy,
            tx_index=0,
            block_number=b2,
            block_hash=h2["hash"],
        )
    ]

    server = _SyntheticRpcServer(
        head_sequence=(h0, h1, h2),
        multicall_by_hash={h0["hash"]: mc0, h1["hash"]: mc1, h2["hash"]: mc2},
        logs_by_hash={h0["hash"]: [], h1["hash"]: [], h2["hash"]: []},
        v4_logs_by_hash={h0["hash"]: [], h1["hash"]: b1_v4_logs, h2["hash"]: b2_v4_logs},
        receipts_by_tx={},
    )

    # Clock per block: poll -> eth_call -> quoted_at_ms -> TokensBurned logs -> UniV4 Swap logs.
    if late_parent_clock:
        stamps = [
            t0 * 1_000,  # started_at_ms
            t0 * 1_000 + 100,  # eth_chainId
            t0 * 1_000 + 400,  # poll h0
            t0 * 1_000 + 800,  # eth_call h0
            t0 * 1_000 + 9_000,  # quoted_at_ms h0 (< t1*1000)
            t1 * 1_000 + 200,  # TokensBurned eth_getLogs h0 (>= t1*1000 -> unconfirmed!)
            t1 * 1_000 + 600,  # UniV4 Swap eth_getLogs h0
            t1 * 1_000 + 1_000,  # poll h1
            t1 * 1_000 + 1_400,  # eth_call h1
            t1 * 1_000 + 1_800,  # quoted_at_ms h1
            t1 * 1_000 + 2_200,  # TokensBurned eth_getLogs h1 (< t2*1000 -> timely)
            t1 * 1_000 + 2_600,  # UniV4 Swap eth_getLogs h1
            t2 * 1_000 + 300,  # poll h2
            t2 * 1_000 + 700,  # eth_call h2
            t2 * 1_000 + 1_100,  # quoted_at_ms h2
            t2 * 1_000 + 1_500,  # TokensBurned eth_getLogs h2
            t2 * 1_000 + 1_900,  # UniV4 Swap eth_getLogs h2
            t2 * 1_000 + 2_300,  # retrieved_at_ms
        ]
    else:
        stamps = [
            t0 * 1_000,
            t0 * 1_000 + 100,
            t0 * 1_000 + 400,
            t0 * 1_000 + 800,
            t0 * 1_000 + 1_200,
            t0 * 1_000 + 1_600,  # TokensBurned eth_getLogs h0 (< t1*1000)
            t0 * 1_000 + 2_000,  # UniV4 Swap eth_getLogs h0
            t1 * 1_000 + 300,
            t1 * 1_000 + 700,
            t1 * 1_000 + 1_100,
            t1 * 1_000 + 1_500,  # TokensBurned eth_getLogs h1 (< t2*1000)
            t1 * 1_000 + 1_900,  # UniV4 Swap eth_getLogs h1
            t2 * 1_000 + 300,
            t2 * 1_000 + 700,
            t2 * 1_000 + 1_100,
            t2 * 1_000 + 1_500,
            t2 * 1_000 + 1_900,
            t2 * 1_000 + 2_300,
        ]
    pos_box = [0]

    def _clock() -> int:
        pos = pos_box[0]
        pos_box[0] = pos + 1
        return stamps[pos] if pos < len(stamps) else stamps[-1] + 400

    meta = {
        "tx_b1_pred": tx_b1_pred,
        "tx_b1_static": tx_b1_static,
        "tx_b1_sec": tx_b1_sec,
        "tx_b1_rev": tx_b1_rev,
        "tx_b2_buy": tx_b2_buy,
        "b2_quoted_wsteth": b2_quoted_wsteth,
        "b2_realized_wsteth": b2_realized_wsteth,
    }
    return server, _clock, meta


def test_natural_v4_swap_capture_and_0wei_leg2_replay_with_strict_gate_isolation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server, clock, meta = _build_natural_v4_campaign()
    cap_dir = tmp_path / "nat_v4_cap"
    replay_out = tmp_path / "nat_v4_replay.json"

    rc_cap = shadow.main(
        [
            "--rpc-url",
            "https://eth.drpc.org",
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "30",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
            "--capture-natural-v4-swaps",
        ],
        http_post=server,
        clock=clock,
    )
    assert rc_cap == 0
    cap_stdout = json.loads(capsys.readouterr().out)
    assert cap_stdout["burns_observed"] == 0
    assert cap_stdout["natural_v4_buys_observed"] == 4
    plan_sha = str(cap_stdout["plan_sha256"])

    # Verify raw shadow_report.json structure & exact RPC budget accounting (1 + 3*4 = 13 RPCs).
    raw_shadow = json.loads((cap_dir / shadow.REPORT_NAME).read_bytes())
    _assert_no_floats(raw_shadow)
    _assert_isolated(raw_shadow)
    assert raw_shadow["config"]["capture_natural_v4_swaps"] is True
    assert raw_shadow["requests_used"] == 13
    assert raw_shadow["summary"]["burns_observed"] == 0
    assert raw_shadow["summary"]["v4_swaps_observed"] == 5
    assert raw_shadow["summary"]["natural_v4_buys_observed"] == 4
    assert raw_shadow["summary"]["natural_v4_buys_by_pool"] == {
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: 1,
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: 3,
    }
    for blk in raw_shadow["blocks"]:
        assert blk["v4_swaps_evidence_id"] == blk["logs_evidence_id"] + 1

    # Offline zero-RPC replay: MUST exit 3 because zero 2-hop burns occurred (strict isolation!).
    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out)
    assert rep_stdout["natural_v4_buys"] == 4
    assert rep_stdout["natural_v4_timely_paired_buys"] == 4
    assert rep_stdout["within_threshold"] is None

    replayed = json.loads(replay_out.read_bytes())
    _assert_no_floats(replayed)
    _assert_isolated(replayed)

    # 2-hop burn gate MUST stay completely untouched by natural v4 swaps!
    two_hop = replayed["two_hop_validation"]
    assert two_hop["total_two_hop_fills"] == 0
    assert two_hop["combined_preissued_exact_hits"]["count"] == 0
    assert two_hop["combined_preissued_exact_hits"]["within_threshold"] is None
    assert two_hop["combined_preissued_exact_hits"]["status"] == "insufficient_evidence"

    # Dedicated natural_v4_swap_validation section!
    nat = replayed["natural_v4_swap_validation"]
    _assert_isolated(nat)
    assert nat["counts_toward_two_hop_threshold"] is False
    assert nat["total_v4_swaps"] == 5
    assert nat["reverse_v4_swaps"] == 1
    assert nat["total_natural_buys"] == 4
    assert nat["timely_natural_buys"] == 4
    assert nat["timely_paired_buys"] == 4
    assert nat["parent_predicted_exact_hits"] == 1
    assert nat["static_ladder_exact_hits"] == 1
    assert nat["parent_state_reeval_paired"] == 2
    assert nat["unpriced_timely_buys"] == 0
    assert nat["median_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert nat["within_threshold"] is True

    # Max error comes from block H+2's +2 bps swap (exact Fraction).
    diff_b2 = abs(meta["b2_quoted_wsteth"] - meta["b2_realized_wsteth"])
    expected_max_bps = Fraction(diff_b2 * 10_000, meta["b2_realized_wsteth"])
    assert nat["max_leg2_error_bps"] == {
        "numerator": str(expected_max_bps.numerator),
        "denominator": str(expected_max_bps.denominator),
    }

    # Per-pool breakdown covers both 0xf24af07c and 0x5a28ed79 with full isolation flags.
    prim_pool = nat["by_pool"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    sec_pool = nat["by_pool"][UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]
    for pool_entry in (prim_pool, sec_pool):
        _assert_isolated(pool_entry)
        assert pool_entry["counts_toward_two_hop_threshold"] is False
    assert prim_pool["total_natural_buys"] == 3
    assert prim_pool["timely_paired_buys"] == 3
    assert prim_pool["parent_predicted_exact_hits"] == 1
    assert prim_pool["static_ladder_exact_hits"] == 1
    assert prim_pool["median_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert sec_pool["total_natural_buys"] == 1
    assert sec_pool["timely_paired_buys"] == 1
    assert sec_pool["parent_state_reeval_paired"] == 1
    assert sec_pool["median_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert sec_pool["max_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}

    by_tx = {row["tx_hash"]: row for row in nat["comparisons"]}
    assert meta["tx_b1_rev"] not in by_tx
    assert by_tx[meta["tx_b1_pred"]]["primary_match_tier"] == "parent_predicted_exact"
    assert by_tx[meta["tx_b1_pred"]]["leg2_wsteth_in_diff_wei"] == "0"
    assert by_tx[meta["tx_b1_static"]]["primary_match_tier"] == "static_ladder_exact"
    assert by_tx[meta["tx_b1_static"]]["leg2_wsteth_in_diff_wei"] == "0"
    assert by_tx[meta["tx_b1_sec"]]["primary_match_tier"] == "parent_state_reeval_diagnostic"
    assert by_tx[meta["tx_b1_sec"]]["leg2_wsteth_in_diff_wei"] == "0"
    for row in by_tx.values():
        _assert_isolated(row)
        assert row["counts_toward_two_hop_threshold"] is False


def test_tampered_v4_swaps_logs_and_late_publication_fail_closed(tmp_path: Path) -> None:
    # 0. Non-bool capture_natural_v4_swaps fails closed.
    with pytest.raises(TypeError, match="capture_natural_v4_swaps"):
        shadow.run_wsteth_forward_shadow(
            tmp_path / "bad_flag",
            capture_natural_v4_swaps=1,  # type: ignore[arg-type]
        )

    # 1. Late TokensBurned reservation timestamp excludes child block H+1 natural buys!
    server_late, clock_late, meta_late = _build_natural_v4_campaign(late_parent_clock=True)
    late_dir = tmp_path / "nat_late"
    late_rep = shadow.run_wsteth_forward_shadow(
        late_dir,
        max_blocks=3,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=200,
        capture_natural_v4_swaps=True,
        http_post=server_late,
        clock=clock_late,
    )
    late_plan_sha = str(late_rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    late_replayed = replay.replay_wsteth_forward(late_dir / shadow.REPORT_NAME, late_plan_sha)
    late_nat = late_replayed["natural_v4_swap_validation"]
    assert late_nat["total_natural_buys"] == 4
    # Only block H+2's 1 buy has a timely parent (H+1); block H+1's 3 buys are unconfirmed!
    assert late_nat["timely_paired_buys"] == 1
    by_tx_late = {r["tx_hash"]: r for r in late_nat["comparisons"]}
    assert by_tx_late[meta_late["tx_b1_pred"]]["status"] == "publication_unconfirmed"
    assert by_tx_late[meta_late["tx_b1_static"]]["status"] == "publication_unconfirmed"
    assert by_tx_late[meta_late["tx_b1_sec"]]["status"] == "publication_unconfirmed"
    assert by_tx_late[meta_late["tx_b2_buy"]]["status"] == "reeval_paired"

    # 2. Tampered v4_swaps eth_getLogs request filter (even with updated sha + resealed report)!
    server_ok, clock_ok, _ = _build_natural_v4_campaign()
    tamp_dir = tmp_path / "nat_tamper"
    ok_rep = shadow.run_wsteth_forward_shadow(
        tamp_dir,
        max_blocks=3,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=200,
        capture_natural_v4_swaps=True,
        http_post=server_ok,
        clock=clock_ok,
    )
    plan_sha = str(ok_rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    b1_v4_id = int(ok_rep["blocks"][1]["v4_swaps_evidence_id"])
    req_path = tamp_dir / "rpc" / f"{b1_v4_id:03d}-eth_getLogs.request"
    orig_req_bytes = req_path.read_bytes()
    req_obj = json.loads(orig_req_bytes)
    # Drop the secondary pool from topics[1] filter.
    req_obj["params"][0]["topics"][1] = [UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    bad_req_bytes = canonical_json(req_obj)
    req_path.write_bytes(bad_req_bytes)
    mod_rep = copy.deepcopy(ok_rep)
    mod_rep["evidence"][b1_v4_id - 1]["request_sha256"] = sha256_hex(bad_req_bytes)
    (tamp_dir / shadow.REPORT_NAME).write_bytes(
        canonical_json(shadow.seal_wsteth_shadow_report(mod_rep))
    )
    with pytest.raises(ValueError, match="retained eth_getLogs request bytes differ"):
        replay.replay_wsteth_forward(tamp_dir / shadow.REPORT_NAME, plan_sha)

    # Restore valid request and tamper raw response bytes without updating digest.
    req_path.write_bytes(orig_req_bytes)
    (tamp_dir / shadow.REPORT_NAME).write_bytes(canonical_json(ok_rep))
    resp_path = tamp_dir / "rpc" / f"{b1_v4_id:03d}-eth_getLogs.response"
    orig_resp_bytes = resp_path.read_bytes()
    resp_path.write_bytes(orig_resp_bytes + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        replay.replay_wsteth_forward(tamp_dir / shadow.REPORT_NAME, plan_sha)

    # 3. Foreign pool ID injected into raw v4_swaps response (with updated sha + resealed report).
    resp_obj = json.loads(orig_resp_bytes)
    resp_obj["result"][0]["topics"][1] = "0x" + "aa" * 32
    foreign_resp_bytes = canonical_json(resp_obj)
    resp_path.write_bytes(foreign_resp_bytes)
    mod_rep2 = copy.deepcopy(ok_rep)
    mod_rep2["evidence"][b1_v4_id - 1]["response_sha256"] = sha256_hex(foreign_resp_bytes)
    (tamp_dir / shadow.REPORT_NAME).write_bytes(
        canonical_json(shadow.seal_wsteth_shadow_report(mod_rep2))
    )
    with pytest.raises(ValueError, match="not a canonical wstETH/rETH pool"):
        replay.replay_wsteth_forward(tamp_dir / shadow.REPORT_NAME, plan_sha)

    # 4. Restored response + tampered observed_v4_swaps projection (resealed) -> fails closed!
    resp_path.write_bytes(orig_resp_bytes)
    mod_rep3 = copy.deepcopy(ok_rep)
    mod_rep3["blocks"][1]["observed_v4_swaps"] = []
    (tamp_dir / shadow.REPORT_NAME).write_bytes(
        canonical_json(shadow.seal_wsteth_shadow_report(mod_rep3))
    )
    with pytest.raises(ValueError, match="observed_v4_swaps disagrees"):
        replay.replay_wsteth_forward(tamp_dir / shadow.REPORT_NAME, plan_sha)

    # 5. Confirm default capture_natural_v4_swaps=False leaves Wave 27 replay unchanged.
    clean_dir, clean_plan_sha = _run_clean_capture(tmp_path, "legacy_compat")
    legacy_replayed = replay.replay_wsteth_forward(clean_dir / shadow.REPORT_NAME, clean_plan_sha)
    assert "natural_v4_swap_validation" not in legacy_replayed


# ---------------------------------------------------------------------------
# Wave 29 Track 2: Live Rust FastpathBridge shadow differential tests
# ---------------------------------------------------------------------------

# Live Ethereum Mainnet block 26,725,708 snapshot (Wave 27 Aleph capture).
_BLK_26725708_RATE_WAD = 1_178_627_113_708_307_255
_BLK_26725708_BASE_FEE = 53_413_247
_BLK_26725708_EKUBO_RAW = 37_507_896_968_367_369_079_062_658_470
_BLK_26725708_EKUBO_TICK = -224_849
_BLK_26725708_EKUBO_LIQ = 1_280_718_491_661_846_044_347_444
_BLK_26725708_PRIM_SQRT = 82_344_928_861_601_755_522_932_526_453
_BLK_26725708_PRIM_TICK = 771
_BLK_26725708_PRIM_PROTO = 102_425
_BLK_26725708_PRIM_LIQ = 22_736_421_999_769_337_835_184
_BLK_26725708_SEC_SQRT = 82_381_538_302_586_703_777_898_095_756
_BLK_26725708_SEC_TICK = 780
_BLK_26725708_SEC_PROTO = 1_638_800
_BLK_26725708_SEC_LIQ = 6_439_470_205_406_877_788_495


def _encode_live_mainnet_multicall(
    block_number: int,
    *,
    exchange_rate_wad: int = _BLK_26725708_RATE_WAD,
    collateral_wei: int = 0,
    primary_subcall_failed: bool = False,
) -> str:
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(block_number)),
        (True, _u256_word(exchange_rate_wad)),
        (True, _u256_word(collateral_wei)),
        (
            True,
            encode_ekubo_pool_state_word(
                _BLK_26725708_EKUBO_RAW,
                _BLK_26725708_EKUBO_TICK,
                _BLK_26725708_EKUBO_LIQ,
            ),
        ),
    ]
    for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _BLK_26725708_SEC_SQRT,
                        _BLK_26725708_SEC_TICK,
                        _BLK_26725708_SEC_PROTO,
                        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_BLK_26725708_SEC_LIQ)))
        elif primary_subcall_failed:
            items.append((False, b""))
            items.append((False, b""))
        else:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _BLK_26725708_PRIM_SQRT,
                        _BLK_26725708_PRIM_TICK,
                        _BLK_26725708_PRIM_PROTO,
                        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_BLK_26725708_PRIM_LIQ)))
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


class _FakeWstethTwoHopBridge:
    """Deterministic Python-emulated FastpathBridge with optional 1-wei perturbation injection."""

    def __init__(
        self,
        *,
        perturb_call_index: int | None = None,
        perturb_size_wei: int | None = None,
        eth_in_delta_wei: int = 0,
    ) -> None:
        self.perturb_call_index = perturb_call_index
        self.perturb_size_wei = perturb_size_wei
        self.eth_in_delta_wei = eth_in_delta_wei
        self.calls: list[dict[str, Any]] = []

    def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
        call_idx = len(self.calls)
        self.calls.append(copy.deepcopy(dict(request)))
        ekubo_pool = request["ekubo_pool"]
        v4_pools = request["v4_pools"]
        sizes_wei = request["reth_out_sizes_wei"]
        ekubo_ticks = request.get("ekubo_ticks", ())
        v4_ticks_by_pool = request.get("v4_ticks_by_pool", {})
        max_ticks = int(request["max_ticks"])
        exchange_rate_wad = request.get("exchange_rate_wad")
        gas_used = request.get("gas_used")
        base_fee_wei = request.get("base_fee_wei")
        atomic_gas = int(request.get("atomic_gas_used", shadow.DEFAULT_OUR_EXECUTOR_GAS))
        comp_gas = int(request.get("competitor_gas_used", shadow.DEFAULT_COMPETITOR_GAS))

        results: list[dict[str, Any]] = []
        for size in sizes_wei:
            sel = select_best_wsteth_two_hop_quote(
                ekubo_pool,
                v4_pools,
                size,
                ekubo_ticks=ekubo_ticks,
                v4_ticks_by_pool=v4_ticks_by_pool,
                max_ticks=max_ticks,
                exchange_rate_wad=exchange_rate_wad,
                gas_used=gas_used,
                base_fee_wei=base_fee_wei,
            )
            be: dict[str, Any] | None = None
            if (
                sel["selected_quote"] is not None
                and exchange_rate_wad is not None
                and base_fee_wei is not None
            ):
                be = compare_two_hop_gas_breakeven(
                    sel["selected_quote"],
                    base_fee_wei=base_fee_wei,
                    atomic_gas_used=atomic_gas,
                    competitor_gas_used=comp_gas,
                )
            entry = {**sel, "gas_breakeven": be}
            if (
                self.perturb_call_index == call_idx
                and self.perturb_size_wei == size
                and self.eth_in_delta_wei != 0
                and entry["eth_in_wei"] is not None
                and entry["selected_quote"] is not None
            ):
                entry = copy.deepcopy(entry)
                delta = self.eth_in_delta_wei
                entry["eth_in_wei"] += delta
                sel_q = entry["selected_quote"]
                sel_q["eth_in_wei"] += delta
                if sel_q["gross_spread_wei"] is not None:
                    sel_q["gross_spread_wei"] -= delta
                if sel_q["net_before_bribe_wei"] is not None:
                    sel_q["net_before_bribe_wei"] -= delta
                sel_pid = entry["selected_v4_pool_id"]
                if sel_pid in entry["pool_quotes"] and entry["pool_quotes"][sel_pid] is not sel_q:
                    entry["pool_quotes"][sel_pid]["eth_in_wei"] += delta
                if entry["gas_breakeven"] is not None:
                    entry["gas_breakeven"]["eth_in_wei"] += delta
                    entry["gas_breakeven"]["gross_spread_wei"] -= delta
                    entry["gas_breakeven"]["atomic_net_before_bribe_wei"] -= delta
                    entry["gas_breakeven"]["competitor_net_before_bribe_wei"] -= delta
            results.append(entry)

        return {
            "schema": shadow.RUST_WSTETH_TWO_HOP_SCHEMA,
            "eth_in_unit": "ETH_wei",
            "wsteth_intermediate_unit": "wstETH_wei",
            "reth_out_unit": "rETH_wei",
            "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "leg2_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
            "max_ticks": max_ticks,
            "results": results,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }


def test_rust_wsteth_shadow_live_bridge_0wei_parity_and_replay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real compiled Rust FastpathBridge 0-wei shadow parity + replay across mainnet snapshots."""
    try:
        shadow._resolve_rust_wsteth_bridge(None)
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library unavailable: {exc}")

    # 1. Multi-block mainnet-derived campaign covering:
    #    - Block 0: Wave 23 slot0 snapshot
    #    - Block 1: Live block 26,725,708 snapshot (primary->secondary fallback at 1 rETH)
    #    - Block 2: Live block 26,725,708 with primary subcall_failed (unusable pool -> secondary)
    b0, b1, b2 = 26_725_707, 26_725_708, 26_725_709
    t0, t1, t2 = _TS_BASE, _TS_BASE + 12, _TS_BASE + 24
    h0 = _make_header(b0, timestamp=t0, base_fee_wei=_BASE_FEE_WEI)
    h1 = _make_header(b1, timestamp=t1, base_fee_wei=_BLK_26725708_BASE_FEE)
    h2 = _make_header(b2, timestamp=t2, base_fee_wei=_BLK_26725708_BASE_FEE + 10_000_000)

    mc0 = _encode_multicall_reply(b0, collateral_wei=10**16)
    mc1 = _encode_live_mainnet_multicall(b1, collateral_wei=0, primary_subcall_failed=False)
    mc2 = _encode_live_mainnet_multicall(b2, collateral_wei=0, primary_subcall_failed=True)

    def _make_server_and_clock() -> tuple[_SyntheticRpcServer, Callable[[], int]]:
        srv = _SyntheticRpcServer(
            head_sequence=(h0, h1, h2),
            multicall_by_hash={h0["hash"]: mc0, h1["hash"]: mc1, h2["hash"]: mc2},
            logs_by_hash={h0["hash"]: [], h1["hash"]: [], h2["hash"]: []},
            receipts_by_tx={},
        )
        stamps = [
            t0 * 1_000,
            t0 * 1_000 + 100,
            t0 * 1_000 + 400,
            t0 * 1_000 + 800,
            t0 * 1_000 + 1_200,
            t0 * 1_000 + 1_600,
            t1 * 1_000 + 300,
            t1 * 1_000 + 700,
            t1 * 1_000 + 1_100,
            t1 * 1_000 + 1_500,
            t2 * 1_000 + 300,
            t2 * 1_000 + 700,
            t2 * 1_000 + 1_100,
            t2 * 1_000 + 1_500,
            t2 * 1_000 + 1_900,
        ]
        pos_box = [0]

        def _clk() -> int:
            pos = pos_box[0]
            pos_box[0] = pos + 1
            return stamps[pos] if pos < len(stamps) else stamps[-1] + 400

        return srv, _clk

    srv_off, clk_off = _make_server_and_clock()
    off_dir = tmp_path / "live_off"
    rc_off = shadow.main(
        [
            "--out",
            str(off_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "30",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
        ],
        http_post=srv_off,
        clock=clk_off,
    )
    assert rc_off == 0
    off_stdout = json.loads(capsys.readouterr().out)
    assert "rust_blocks_exact_zero_wei" not in off_stdout
    assert "rust_total_mismatches" not in off_stdout
    off_report = json.loads((off_dir / shadow.REPORT_NAME).read_bytes())

    srv_shadow, clk_shadow = _make_server_and_clock()
    shadow_dir = tmp_path / "live_shadow"
    rc_shadow = shadow.main(
        [
            "--out",
            str(shadow_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "30",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
            "--rust-two-hop-mode",
            "shadow",
        ],
        http_post=srv_shadow,
        clock=clk_shadow,
    )
    assert rc_shadow == 0
    shadow_stdout = json.loads(capsys.readouterr().out)
    assert shadow_stdout["rust_blocks_exact_zero_wei"] == 3
    assert shadow_stdout["rust_total_mismatches"] == 0
    plan_sha = str(shadow_stdout["plan_sha256"])

    shadow_report = json.loads((shadow_dir / shadow.REPORT_NAME).read_bytes())
    _assert_no_floats(shadow_report)
    _assert_isolated(shadow_report)
    assert shadow_report["config"]["rust_two_hop_mode"] == "shadow"

    # Canonical Python ladder MUST remain 100% identical to off mode on every block!
    for blk_off, blk_sh in zip(off_report["blocks"], shadow_report["blocks"], strict=True):
        assert blk_sh["ladder"] == blk_off["ladder"]
        parity = blk_sh["rust_shadow_parity"]
        assert parity["mode"] == "shadow"
        assert parity["schema"] == "oasis.rust-wsteth-two-hop-eval.v1"
        assert parity["matched"] is True
        assert parity["rungs_compared"] == 19
        assert parity["mismatched_rungs"] == 0
        assert parity["max_abs_diff_wei"] == "0"
        assert parity["mismatches"] == []
        assert type(parity["python_quote_us"]) is int and parity["python_quote_us"] >= 0
        assert type(parity["rust_quote_us"]) is int and parity["rust_quote_us"] >= 0

    r_sum = shadow_report["summary"]["rust_two_hop_shadow"]
    _assert_isolated(r_sum)
    assert r_sum["mode"] == "shadow"
    assert r_sum["blocks_compared"] == 3
    assert r_sum["blocks_exact_zero_wei"] == 3
    assert r_sum["blocks_mismatched"] == 0
    assert r_sum["total_rungs_compared"] == 57
    assert r_sum["total_mismatches"] == 0
    assert r_sum["max_abs_diff_wei"] == "0"
    assert r_sum["all_zero_wei_matched"] is True
    assert type(r_sum["median_python_us"]) is int and r_sum["median_python_us"] >= 0
    assert type(r_sum["median_rust_us"]) is int and r_sum["median_rust_us"] >= 0
    assert type(r_sum["total_python_us"]) is int
    assert type(r_sum["total_rust_us"]) is int
    if r_sum["total_rust_us"] > 0:
        expected_ratio = Fraction(r_sum["total_python_us"], r_sum["total_rust_us"])
        assert r_sum["speedup_ratio"] == {
            "numerator": expected_ratio.numerator,
            "denominator": expected_ratio.denominator,
        }
    else:
        assert r_sum["speedup_ratio"] is None

    # Offline zero-RPC replay verifies and reproduces rust_two_hop_shadow exactly!
    replay_out = tmp_path / "live_shadow_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(shadow_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3  # zero 2-hop burns in this capture -> insufficient_evidence
    rep_stdout = json.loads(capsys.readouterr().out)
    assert rep_stdout["rust_all_zero_wei_matched"] is True
    assert rep_stdout["rust_total_mismatches"] == 0
    replayed = json.loads(replay_out.read_bytes())
    _assert_no_floats(replayed)
    _assert_isolated(replayed)
    _assert_isolated(replayed["rust_two_hop_shadow"])
    assert replayed["rust_two_hop_shadow"] == r_sum

    # 2. Campaign WITH timely 2-hop burns + real Rust shadow -> replay.main exits 0!
    burn_srv, burn_clk, _ = _build_three_block_campaign()
    burn_dir = tmp_path / "live_burns_shadow"
    burn_rep = shadow.run_wsteth_forward_shadow(
        burn_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        rust_two_hop_mode="shadow",
        http_post=burn_srv,
        clock=burn_clk,
    )
    burn_plan_sha = str(burn_rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    burn_replay_out = tmp_path / "live_burns_replay.json"
    rc_burn_rep = replay.main(
        [
            "--shadow",
            str(burn_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            burn_plan_sha,
            "--out",
            str(burn_replay_out),
        ]
    )
    assert rc_burn_rep == 0
    burn_replayed = json.loads(burn_replay_out.read_bytes())
    assert burn_replayed["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert burn_replayed["rust_two_hop_shadow"]["total_mismatches"] == 0


def test_rust_wsteth_shadow_injected_1wei_mismatch_reported_honestly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An honest 1-wei mismatch from an injected bridge is captured and replayed fail-closed."""
    server, clock, _ = _build_three_block_campaign()
    mismatch_bridge = _FakeWstethTwoHopBridge(
        perturb_call_index=1,
        perturb_size_wei=10**17,
        eth_in_delta_wei=1,
    )
    cap_dir = tmp_path / "mismatch_cap"
    rc_cap = shadow.main(
        [
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
            "--rust-two-hop-mode",
            "shadow",
        ],
        http_post=server,
        clock=clock,
        rust_bridge=mismatch_bridge,
    )
    assert rc_cap == 0
    cap_stdout = json.loads(capsys.readouterr().out)
    assert cap_stdout["rust_blocks_exact_zero_wei"] == 2
    assert cap_stdout["rust_total_mismatches"] == 1
    plan_sha = str(cap_stdout["plan_sha256"])

    report = json.loads((cap_dir / shadow.REPORT_NAME).read_bytes())
    _assert_no_floats(report)
    _assert_isolated(report)
    assert report["blocks"][0]["rust_shadow_parity"]["matched"] is True
    assert report["blocks"][2]["rust_shadow_parity"]["matched"] is True

    b1_parity = report["blocks"][1]["rust_shadow_parity"]
    assert b1_parity["matched"] is False
    assert b1_parity["rungs_compared"] == 19
    assert b1_parity["mismatched_rungs"] == 1
    assert b1_parity["max_abs_diff_wei"] == "1"
    assert len(b1_parity["mismatches"]) == 1
    m0 = b1_parity["mismatches"][0]
    assert m0["reth_out_wei"] == str(10**17)
    assert m0["max_abs_diff_wei"] == "1"
    assert "eth_in_wei" in m0["fields"]
    assert int(m0["rust"]["eth_in_wei"]) - int(m0["python"]["eth_in_wei"]) == 1

    # Canonical Python ladder MUST retain the exact unperturbed Python eth_in_wei!
    b1_lvl = next(
        lvl for lvl in report["blocks"][1]["ladder"]["levels"] if lvl["reth_out_wei"] == str(10**17)
    )
    assert b1_lvl["best_eth_in_wei"] == m0["python"]["eth_in_wei"]

    r_sum = report["summary"]["rust_two_hop_shadow"]
    _assert_isolated(r_sum)
    assert r_sum["blocks_compared"] == 3
    assert r_sum["blocks_exact_zero_wei"] == 2
    assert r_sum["blocks_mismatched"] == 1
    assert r_sum["total_rungs_compared"] == 57
    assert r_sum["total_mismatches"] == 1
    assert r_sum["max_abs_diff_wei"] == "1"
    assert r_sum["all_zero_wei_matched"] is False

    # Replay accepts the honest mismatch record, recomputes aggregates, and fails closed (exit 3)!
    replay_out = tmp_path / "mismatch_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out)
    assert rep_stdout["within_threshold"] is True
    assert rep_stdout["rust_all_zero_wei_matched"] is False
    assert rep_stdout["rust_total_mismatches"] == 1

    replayed = json.loads(replay_out.read_bytes())
    _assert_no_floats(replayed)
    _assert_isolated(replayed["rust_two_hop_shadow"])
    assert replayed["rust_two_hop_shadow"] == r_sum
    assert replayed["rust_two_hop_shadow"]["all_zero_wei_matched"] is False


def test_rust_wsteth_shadow_tampered_parity_and_missing_lib_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalid mode, missing native lib, and every tampered rust_shadow_parity fail closed."""
    # 1. Invalid rust_two_hop_mode raises ValueError.
    for bad_mode in ("live", "on", "", True, 1):
        with pytest.raises(ValueError, match="rust_two_hop_mode"):
            shadow.run_wsteth_forward_shadow(
                tmp_path / f"bad_mode_{bad_mode!r}",
                rust_two_hop_mode=bad_mode,  # type: ignore[arg-type]
            )

    # 2. Missing native library fails closed BEFORE creating out_dir or issuing any RPC.
    monkeypatch.delenv("OASIS_CORE_LIB_PATH", raising=False)
    monkeypatch.setenv("OASIS_FASTPATH_LIB", str(tmp_path / "missing_liboasis_core.dylib"))
    missing_dir = tmp_path / "missing_lib_out"
    with pytest.raises(FastpathUnavailableError):
        shadow.run_wsteth_forward_shadow(missing_dir, rust_two_hop_mode="shadow")
    assert not missing_dir.exists()
    rc_missing = shadow.main(["--out", str(missing_dir), "--rust-two-hop-mode", "shadow"])
    assert rc_missing == 2
    assert not missing_dir.exists()

    # Build a clean shadow capture with an injected zero-mismatch fake bridge for tamper tests.
    srv_ok, clk_ok, _ = _build_three_block_campaign()
    tamp_dir = tmp_path / "tamper_shadow"
    ok_rep = shadow.run_wsteth_forward_shadow(
        tamp_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        rust_two_hop_mode="shadow",
        rust_bridge=_FakeWstethTwoHopBridge(),
        http_post=srv_ok,
        clock=clk_ok,
    )
    plan_sha = str(ok_rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])
    report_path = tamp_dir / shadow.REPORT_NAME
    assert (
        replay.replay_wsteth_forward(report_path, plan_sha)["rust_two_hop_shadow"][
            "all_zero_wei_matched"
        ]
        is True
    )

    def _reseal_and_expect_reject(mutator: Callable[[dict[str, Any]], None], match: str) -> None:
        mod = copy.deepcopy(ok_rep)
        mutator(mod)
        report_path.write_bytes(canonical_json(shadow.seal_wsteth_shadow_report(mod)))
        with pytest.raises(ValueError, match=match):
            replay.replay_wsteth_forward(report_path, plan_sha)

    # 3a. matched=True with mismatched_rungs=1 (inconsistent!)
    def _tamp_matched_vs_count(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["mismatched_rungs"] = 1

    _reseal_and_expect_reject(_tamp_matched_vs_count, "mismatches length")

    # 3b. matched=True with mismatched_rungs=1 AND 1 mismatch entry (inconsistent matched!)
    def _tamp_matched_true_with_entry(doc: dict[str, Any]) -> None:
        p = doc["blocks"][0]["rust_shadow_parity"]
        p["matched"] = True
        p["mismatched_rungs"] = 1
        p["max_abs_diff_wei"] = "1"
        p["mismatches"] = [
            {
                "reth_out_wei": str(10**17),
                "fields": ["eth_in_wei"],
                "max_abs_diff_wei": "1",
                "python": {"eth_in_wei": "100"},
                "rust": {"eth_in_wei": "101"},
            }
        ]

    _reseal_and_expect_reject(_tamp_matched_true_with_entry, "inconsistent")

    # 3c. matched=False with zero mismatches & 0-wei diff
    def _tamp_matched_false_clean(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["matched"] = False

    _reseal_and_expect_reject(_tamp_matched_false_clean, "inconsistent")

    # 3d. Missing required field
    def _tamp_missing_field(doc: dict[str, Any]) -> None:
        del doc["blocks"][0]["rust_shadow_parity"]["rust_quote_us"]

    _reseal_and_expect_reject(_tamp_missing_field, "missing or unexpected keys")

    # 3e. Extra unexpected field
    def _tamp_extra_field(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["rogue"] = 1

    _reseal_and_expect_reject(_tamp_extra_field, "missing or unexpected keys")

    # 3f. Bool latency
    def _tamp_bool_latency(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["rust_quote_us"] = True

    _reseal_and_expect_reject(_tamp_bool_latency, "invalid .*rust_quote_us")

    # 3g. Negative latency
    def _tamp_neg_latency(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["python_quote_us"] = -1

    _reseal_and_expect_reject(_tamp_neg_latency, "invalid .*python_quote_us")

    # 3h. Tampered rungs_compared
    def _tamp_rungs_compared(doc: dict[str, Any]) -> None:
        doc["blocks"][0]["rust_shadow_parity"]["rungs_compared"] = 18

    _reseal_and_expect_reject(_tamp_rungs_compared, "rungs_compared")

    # 3i. Tampered mismatch entry max_abs_diff_wei (hiding 1-wei diff as "0")
    def _tamp_hide_wei_diff(doc: dict[str, Any]) -> None:
        p = doc["blocks"][0]["rust_shadow_parity"]
        p["matched"] = False
        p["mismatched_rungs"] = 1
        p["max_abs_diff_wei"] = "0"
        p["mismatches"] = [
            {
                "reth_out_wei": str(10**17),
                "fields": ["eth_in_wei"],
                "max_abs_diff_wei": "0",
                "python": {"eth_in_wei": "100"},
                "rust": {"eth_in_wei": "101"},
            }
        ]

    _reseal_and_expect_reject(_tamp_hide_wei_diff, "disagrees with logged diffs")

    # 3j. Tampered summary rust_two_hop_shadow disagreeing with per-block entries
    def _tamp_summary(doc: dict[str, Any]) -> None:
        doc["summary"]["rust_two_hop_shadow"]["total_rust_us"] += 999

    _reseal_and_expect_reject(_tamp_summary, "summary disagrees")

    # 3k. Invalid config.rust_two_hop_mode
    def _tamp_bad_config_mode(doc: dict[str, Any]) -> None:
        doc["config"]["rust_two_hop_mode"] = "live"

    _reseal_and_expect_reject(_tamp_bad_config_mode, "rust_two_hop_mode")

    # 3l. Raw float latency literal inside shadow_report.json -> strict_json_loads rejects!
    raw_mod = copy.deepcopy(ok_rep)
    raw_mod["blocks"][0]["rust_shadow_parity"]["python_quote_us"] = 12.5
    raw_body = {k: v for k, v in raw_mod.items() if k != "report_sha256"}
    raw_bytes = json.dumps(raw_body, sort_keys=True, separators=(",", ":")).encode()
    raw_sealed = json.dumps(
        {**raw_body, "report_sha256": sha256_hex(raw_bytes)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    report_path.write_bytes(raw_sealed)
    with pytest.raises(ValueError, match="float"):
        replay.replay_wsteth_forward(report_path, plan_sha)

    # 3m. rust_shadow_parity injected on a default ("off") capture -> fails closed!
    off_dir, off_plan_sha = _run_clean_capture(tmp_path, "tamper_off_inject")
    off_rep = json.loads((off_dir / shadow.REPORT_NAME).read_bytes())
    off_rep["blocks"][0]["rust_shadow_parity"] = copy.deepcopy(
        ok_rep["blocks"][0]["rust_shadow_parity"]
    )
    (off_dir / shadow.REPORT_NAME).write_bytes(
        canonical_json(shadow.seal_wsteth_shadow_report(off_rep))
    )
    with pytest.raises(ValueError, match="rust_shadow_parity while rust_two_hop_mode=off"):
        replay.replay_wsteth_forward(off_dir / shadow.REPORT_NAME, off_plan_sha)


def test_rust_wsteth_shadow_off_default_backward_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Default & explicit --rust-two-hop-mode off never loads Rust and preserves exact schema."""
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "does_not_exist_1.dylib"))
    monkeypatch.setenv("OASIS_FASTPATH_LIB", str(tmp_path / "does_not_exist_2.dylib"))

    for label, extra_args in (("default", []), ("explicit_off", ["--rust-two-hop-mode", "off"])):
        srv, clk, _ = _build_three_block_campaign()
        cap_dir = tmp_path / f"compat_{label}"
        rc = shadow.main(
            [
                "--out",
                str(cap_dir),
                "--max-blocks",
                "3",
                "--max-requests",
                "40",
                "--poll-interval-s",
                "0",
                "--min-interval-ms",
                "200",
                *extra_args,
            ],
            http_post=srv,
            clock=clk,
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert "rust_blocks_exact_zero_wei" not in out
        assert "rust_total_mismatches" not in out
        plan_sha = str(out["plan_sha256"])

        rep = json.loads((cap_dir / shadow.REPORT_NAME).read_bytes())
        assert "rust_two_hop_mode" not in rep["config"]
        assert "rust_two_hop_shadow" not in rep["summary"]
        for blk in rep["blocks"]:
            assert "rust_shadow_parity" not in blk

        replayed = replay.replay_wsteth_forward(cap_dir / shadow.REPORT_NAME, plan_sha)
        assert "rust_two_hop_shadow" not in replayed
        combined = replayed["two_hop_validation"]["combined_preissued_exact_hits"]
        assert combined["within_threshold"] is True


# ---------------------------------------------------------------------------
# Wave 30: Opt-in --confirmations {0, 1} capture & replay tests
# ---------------------------------------------------------------------------


def _build_confirmations_server(
    head_number_sequence: Sequence[int | str],
    *,
    headers_override: Mapping[int, dict[str, Any]] | None = None,
    fail_on_call_id: int | None = None,
    fail_status: int = 200,
    fail_body: bytes | None = None,
) -> tuple[_SyntheticRpcServer, dict[str, Any]]:
    base_srv, _, meta = _build_three_block_campaign()
    headers_by_num = (
        dict(base_srv.headers_by_number) if headers_override is None else dict(headers_override)
    )
    srv = _SyntheticRpcServer(
        head_sequence=base_srv.head_sequence,
        multicall_by_hash=base_srv.multicall_by_hash,
        logs_by_hash=base_srv.logs_by_hash,
        receipts_by_tx=base_srv.receipts_by_tx,
        head_number_sequence=head_number_sequence,
        headers_by_number=headers_by_num,
        fail_on_call_id=fail_on_call_id,
        fail_status=fail_status,
        fail_body=fail_body,
    )
    return srv, meta


def test_confirmations_1_observes_head_minus_1_and_replays_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--confirmations 1 polls eth_blockNumber, fetches head - 1 contiguously, and replays."""
    b0, b1, b2 = _BLOCK_BASE, _BLOCK_BASE + 1, _BLOCK_BASE + 2
    t0, t1, t2 = _TS_BASE, _TS_BASE + 12, _TS_BASE + 24

    # 1. Standard head progression with one repeated head poll (head = b1, b1, b2, b3).
    # Wall-clock reflects realistic 1-block lag (block b0 observed at t1+..., b1 at t2+...,
    # b2 at (t2+12)+...), proving replay preserves publication-time checks honestly instead
    # of faking timeliness!
    srv_lag, _ = _build_confirmations_server([b0 + 1, b0 + 1, b1 + 1, b2 + 1])
    t3 = _TS_BASE + 36
    lag_stamps = [
        t1 * 1_000,  # started_at_ms
        t1 * 1_000 + 100,  # eth_chainId
        t1 * 1_000 + 400,  # eth_blockNumber -> b0+1
        t1 * 1_000 + 800,  # eth_getBlockByNumber(b0)
        t1 * 1_000 + 1_200,  # eth_call b0
        t1 * 1_000 + 1_500,  # quoted_at_ms b0 (>= t1*1000 -> late_quote!)
        t1 * 1_000 + 1_800,  # eth_getLogs b0
        t1 * 1_000 + 6_000,  # repeat eth_blockNumber -> b0+1
        t2 * 1_000 + 300,  # eth_blockNumber -> b1+1
        t2 * 1_000 + 700,  # eth_getBlockByNumber(b1)
        t2 * 1_000 + 1_100,  # eth_call b1
        t2 * 1_000 + 1_400,  # quoted_at_ms b1 (>= t2*1000 -> late_quote!)
        t2 * 1_000 + 1_700,  # eth_getLogs b1
        t2 * 1_000 + 2_100,  # receipt 1
        t2 * 1_000 + 2_500,  # receipt 2
        t2 * 1_000 + 2_900,  # receipt 3
        t3 * 1_000 + 300,  # eth_blockNumber -> b2+1
        t3 * 1_000 + 700,  # eth_getBlockByNumber(b2)
        t3 * 1_000 + 1_100,  # eth_call b2
        t3 * 1_000 + 1_400,  # quoted_at_ms b2 (>= t2*1000)
        t3 * 1_000 + 1_700,  # eth_getLogs b2
        t3 * 1_000 + 2_100,  # receipt b2
        t3 * 1_000 + 2_500,  # retrieved_at_ms
    ]
    lag_idx = [0]

    def clk_lag() -> int:
        pos = lag_idx[0]
        lag_idx[0] = pos + 1
        return lag_stamps[pos] if pos < len(lag_stamps) else lag_stamps[-1] + 500

    cap_lag = tmp_path / "conf1_lag"
    rc = shadow.main(
        [
            "--out",
            str(cap_lag),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "200",
            "--confirmations",
            "1",
        ],
        http_post=srv_lag,
        clock=clk_lag,
    )
    assert rc == 0
    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["confirmations"] == 1
    assert stdout_obj["blocks_observed"] == 3
    plan_sha = str(stdout_obj["plan_sha256"])

    # Verify eth_blockNumber was polled and eth_getBlockByNumber fetched exact hex(head - 1).
    bn_calls = [c for c in srv_lag.calls if c["method"] == "eth_blockNumber"]
    hdr_calls = [c for c in srv_lag.calls if c["method"] == "eth_getBlockByNumber"]
    assert len(bn_calls) == 4
    assert [c["params"] for c in hdr_calls] == [
        [hex(b0), False],
        [hex(b1), False],
        [hex(b2), False],
    ]

    rep = json.loads((cap_lag / shadow.REPORT_NAME).read_bytes())
    _assert_no_floats(rep)
    _assert_isolated(rep)
    assert rep["config"]["confirmations"] == 1
    assert rep["polls_made"] == 4
    assert [blk["block_number"] for blk in rep["blocks"]] == [b0, b1, b2]

    replay_out = tmp_path / "conf1_lag_replay.json"
    replay_rc = replay.main(
        [
            "--shadow",
            str(cap_lag / shadow.REPORT_NAME),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    # Lagged pairs are honestly classified as late_quote -> insufficient_evidence (exit 3),
    # while replay verification itself succeeds completely offline with confirmations=1!
    assert replay_rc == 3
    replay_stdout = json.loads(capsys.readouterr().out)
    assert replay_stdout["confirmations"] == 1
    replayed = json.loads(replay_out.read_bytes())
    _assert_no_floats(replayed)
    _assert_isolated(replayed)
    assert replayed["confirmations"] == 1
    assert replayed["requests_used"] == 0
    assert replayed["blocks_verified"] == 3
    assert replayed["from_block"] == b0
    assert replayed["to_block"] == b2
    assert replayed["late_quote_pairs"] == 2
    assert replayed["timely_publication_confirmed_pairs"] == 0

    # 2. Multi-block jump catch-up: head jumps from b0+1 straight to b2+1 -> advances
    # contiguously b0 -> b1 -> b2 up to target_num = b2 with only 2 eth_blockNumber polls!
    srv_catchup, _ = _build_confirmations_server([b0 + 1, b2 + 1])
    # Timestamps staged cleanly before child block timestamps to verify timely path too.
    catchup_stamps = [
        t0 * 1_000,  # started_at_ms
        t0 * 1_000 + 100,  # eth_chainId
        t0 * 1_000 + 400,  # eth_blockNumber -> b0+1
        t0 * 1_000 + 800,  # eth_getBlockByNumber(b0)
        t0 * 1_000 + 1_200,  # eth_call b0
        t0 * 1_000 + 1_500,  # quoted_at_ms b0
        t0 * 1_000 + 1_800,  # eth_getLogs b0 (< t1*1000)
        t1 * 1_000 + 200,  # eth_blockNumber -> b2+1 (target = b2)
        t1 * 1_000 + 600,  # eth_getBlockByNumber(b1)
        t1 * 1_000 + 1_000,  # eth_call b1
        t1 * 1_000 + 1_300,  # quoted_at_ms b1
        t1 * 1_000 + 1_600,  # eth_getLogs b1 (< t2*1000)
        t1 * 1_000 + 2_000,  # receipt 1
        t1 * 1_000 + 2_400,  # receipt 2
        t1 * 1_000 + 2_800,  # receipt 3
        t2 * 1_000 + 200,  # eth_getBlockByNumber(b2) (no extra eth_blockNumber needed!)
        t2 * 1_000 + 600,  # eth_call b2
        t2 * 1_000 + 900,  # quoted_at_ms b2
        t2 * 1_000 + 1_200,  # eth_getLogs b2
        t2 * 1_000 + 1_600,  # receipt b2
        t2 * 1_000 + 2_000,  # retrieved_at_ms
    ]
    c_idx = [0]

    def _catchup_clock() -> int:
        pos = c_idx[0]
        c_idx[0] = pos + 1
        return catchup_stamps[pos] if pos < len(catchup_stamps) else catchup_stamps[-1] + 500

    cap_catchup = tmp_path / "conf1_catchup"
    rep_catchup = shadow.run_wsteth_forward_shadow(
        cap_catchup,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=200,
        confirmations=1,
        http_post=srv_catchup,
        clock=_catchup_clock,
    )
    assert rep_catchup["fault"] is None
    assert rep_catchup["stop_reason"] == "max_blocks_reached"
    assert rep_catchup["polls_made"] == 2
    assert [c["params"] for c in srv_catchup.calls if c["method"] == "eth_getBlockByNumber"] == [
        [hex(b0), False],
        [hex(b1), False],
        [hex(b2), False],
    ]
    replayed_catchup = replay.replay_wsteth_forward(
        cap_catchup / shadow.REPORT_NAME,
        rep_catchup["config"]["wsteth_two_hop_plan"]["plan_sha256"],
    )
    assert replayed_catchup["confirmations"] == 1
    assert replayed_catchup["blocks_verified"] == 3
    assert replayed_catchup["timely_publication_confirmed_pairs"] == 2
    assert (
        replayed_catchup["two_hop_validation"]["combined_preissued_exact_hits"]["within_threshold"]
        is True
    )


def test_confirmations_fail_closed_invalid_values_and_rpc_faults(tmp_path: Path) -> None:
    """Reject invalid confirmations values, target_num < 0, reorgs, regressions, and tampering."""
    srv_unused, _ = _build_confirmations_server([_BLOCK_BASE + 1])

    # 1. Python API rejects bools, negatives, > 1, and non-ints BEFORE writing anything.
    for bad_val in (-1, 2, True, False, "1", 1.0):
        bad_dir = tmp_path / f"bad_api_{bad_val!r}"
        with pytest.raises(ValueError, match="confirmations"):
            shadow.run_wsteth_forward_shadow(
                bad_dir,
                max_blocks=1,
                max_requests=10,
                confirmations=bad_val,  # type: ignore[arg-type]
                http_post=srv_unused,
            )
        assert not bad_dir.exists()
    assert srv_unused.calls == []

    # 2. CLI argparse rejects -1, 2, and True fail-closed.
    for bad_cli in ("-1", "2", "True"):
        with pytest.raises(SystemExit) as exc_info:
            shadow.main(
                ["--out", str(tmp_path / f"bad_cli_{bad_cli}"), "--confirmations", bad_cli],
                http_post=srv_unused,
            )
        assert exc_info.value.code == 2

    # 3. eth_blockNumber == 0 with confirmations == 1 -> target_num < 0 fails closed one-shot.
    srv_zero, _ = _build_confirmations_server([0])
    rep_zero = shadow.run_wsteth_forward_shadow(
        tmp_path / "conf1_head_zero",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        confirmations=1,
        http_post=srv_zero,
        clock=_make_step_clock(_TS_BASE * 1_000, step_ms=300),
    )
    assert rep_zero["fault"] is not None
    assert rep_zero["fault"]["error_type"] == "MalformedResponse"
    assert rep_zero["requests_used"] == 2  # eth_chainId + eth_blockNumber (zero retries!)

    # 4. Head regression on eth_blockNumber -> StaleHead one-shot.
    srv_reg, _ = _build_confirmations_server([_BLOCK_BASE + 1, _BLOCK_BASE])
    rep_reg = shadow.run_wsteth_forward_shadow(
        tmp_path / "conf1_regressed",
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=0,
        confirmations=1,
        http_post=srv_reg,
        clock=_make_step_clock((_TS_BASE + 12) * 1_000, step_ms=300),
    )
    assert rep_reg["fault"] is not None
    assert rep_reg["fault"]["error_type"] == "StaleHead"

    # 5. Broken parent_hash on confirmed block H+1 -> ReorgDetected one-shot.
    base_srv, _, _ = _build_three_block_campaign()
    bad_headers = copy.deepcopy(dict(base_srv.headers_by_number))
    bad_headers[_BLOCK_BASE + 1]["parentHash"] = _bhash(0xFF)
    srv_reorg, _ = _build_confirmations_server(
        [_BLOCK_BASE + 1, _BLOCK_BASE + 2], headers_override=bad_headers
    )
    rep_reorg = shadow.run_wsteth_forward_shadow(
        tmp_path / "conf1_reorg",
        max_blocks=2,
        max_requests=20,
        poll_interval_s=0,
        min_interval_ms=0,
        confirmations=1,
        http_post=srv_reorg,
        clock=_make_step_clock((_TS_BASE + 12) * 1_000, step_ms=300),
    )
    assert rep_reorg["fault"] is not None
    assert rep_reorg["fault"]["error_type"] == "ReorgDetected"

    # 6. JsonRpcError -32001 on eth_call (call #4) stops one-shot with ZERO retry!
    srv_rpc_err, _ = _build_confirmations_server(
        [_BLOCK_BASE + 1],
        fail_on_call_id=4,
        fail_status=200,
        fail_body=canonical_json(
            {"jsonrpc": "2.0", "id": 4, "error": {"code": -32001, "message": "state unavailable"}}
        ),
    )
    rep_err = shadow.run_wsteth_forward_shadow(
        tmp_path / "conf1_rpc_err",
        max_blocks=1,
        max_requests=10,
        poll_interval_s=0,
        min_interval_ms=0,
        confirmations=1,
        http_post=srv_rpc_err,
        clock=_make_step_clock((_TS_BASE + 12) * 1_000, step_ms=300),
    )
    assert rep_err["fault"] is not None
    assert rep_err["fault"]["error_type"] == "JsonRpcError"
    assert rep_err["requests_used"] == 4
    assert len(srv_rpc_err.calls) == 4  # Never retried!

    # 7. Replay fails closed on invalid config.confirmations (-1, 2, True, None) or mismatch.
    clean_dir, clean_plan = _run_clean_capture(tmp_path, "conf_replay_tamper")
    orig_rep = json.loads((clean_dir / shadow.REPORT_NAME).read_bytes())
    for bad_conf in (-1, 2, True, None):
        tampered = copy.deepcopy(orig_rep)
        tampered["config"]["confirmations"] = bad_conf
        (clean_dir / shadow.REPORT_NAME).write_bytes(
            canonical_json(shadow.seal_wsteth_shadow_report(tampered))
        )
        with pytest.raises(ValueError, match=r"config\.confirmations"):
            replay.replay_wsteth_forward(clean_dir / shadow.REPORT_NAME, clean_plan)

    # Flipping confirmations=1 on a confirmations=0 capture (missing eth_blockNumber) fails closed.
    flipped = copy.deepcopy(orig_rep)
    flipped["config"]["confirmations"] = 1
    (clean_dir / shadow.REPORT_NAME).write_bytes(
        canonical_json(shadow.seal_wsteth_shadow_report(flipped))
    )
    with pytest.raises(ValueError, match="eth_blockNumber"):
        replay.replay_wsteth_forward(clean_dir / shadow.REPORT_NAME, clean_plan)


def test_confirmations_0_default_backward_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """confirmations=0 (default and explicit --confirmations 0) stays 100% byte-identical."""
    digests: list[tuple[str, str, str]] = []
    for label, extra_args in (("default", []), ("explicit_0", ["--confirmations", "0"])):
        srv, clk, _ = _build_three_block_campaign()
        cap_dir = tmp_path / f"conf0_{label}"
        rc = shadow.main(
            [
                "--out",
                str(cap_dir),
                "--max-blocks",
                "3",
                "--max-requests",
                "40",
                "--poll-interval-s",
                "0",
                "--min-interval-ms",
                "200",
                *extra_args,
            ],
            http_post=srv,
            clock=clk,
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert "confirmations" not in out
        assert not any(c["method"] == "eth_blockNumber" for c in srv.calls)

        rep = json.loads((cap_dir / shadow.REPORT_NAME).read_bytes())
        assert "confirmations" not in rep["config"]
        plan_sha = str(rep["config"]["wsteth_two_hop_plan"]["plan_sha256"])

        replayed = replay.replay_wsteth_forward(cap_dir / shadow.REPORT_NAME, plan_sha)
        assert "confirmations" not in replayed
        assert (
            replayed["two_hop_validation"]["combined_preissued_exact_hits"]["within_threshold"]
            is True
        )
        digests.append((rep["report_sha256"], plan_sha, replayed["report_sha256"]))

    assert digests[0] == digests[1]
