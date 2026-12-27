"""Strict receipt codecs shared by observation, retained replay and quote reconstruction."""

import re
from collections.abc import Mapping
from typing import Any, NoReturn

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import ETHER_DEPOSITED_TOPIC0, RETH_TOKEN
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.models.common import ZERO_ADDRESS

UNIV4_POOL_MANAGER = "0x000000000004444c5dc75cb358380d2e3de08a90"
DEFAULT_UNIV4_POOL_IDS = (UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID)

UNIV4_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
)
EKUBO_SWAP_DATA_BYTES = 116
_HEX_DATA = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_QTY = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")


class MalformedResponse(ValueError):
    """A provider response or retained receipt artifact failed strict validation."""


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY.fullmatch(value) is None:
        _malformed(f"{label} must be a hex quantity")
    return int(value, 16)


def _hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32.fullmatch(value) is None:
        _malformed(f"{label} must be a 32-byte hex string")
    return value.lower()


def _address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR.fullmatch(value) is None:
        _malformed(f"{label} must be a 20-byte hex address")
    return value.lower()


def _hex_bytes(value: object, label: str) -> bytes:
    if not isinstance(value, str) or _HEX_DATA.fullmatch(value) is None:
        _malformed(f"{label} must be 0x-prefixed even-length hex")
    return bytes.fromhex(value[2:])


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        _malformed(f"{label} exceeds uint{bits}")
    return value


def _word_address(data: bytes, label: str) -> str:
    return "0x" + _word_uint(data, label, 160).to_bytes(20, "big").hex()


def _abi_signed_word(data: bytes, bits: int, label: str) -> int:
    if len(data) != 32:
        _malformed(f"{label} must be a 32-byte ABI word")
    value = int.from_bytes(data, "big", signed=True)
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    if not lo <= value <= hi:
        _malformed(f"{label} is not a canonically sign-extended int{bits}")
    return value


def _topic_address(topic: str, label: str) -> str:
    normalized = _hash32(topic, label)
    if normalized[2:26] != "0" * 24:
        _malformed(f"{label} indexed address has nonzero high bytes")
    return "0x" + normalized[26:]


def _raw_log_fields(log: Mapping[str, Any], position: int) -> tuple[str, list[str], bytes, int]:
    if not isinstance(log, Mapping):
        _malformed(f"logs[{position}] must be an object")
    if "removed" in log and log["removed"] is not False:
        _malformed(f"logs[{position}] is removed")
    address = _address(log.get("address"), f"logs[{position}].address")
    raw_topics = log.get("topics")
    if not isinstance(raw_topics, list):
        _malformed(f"logs[{position}].topics must be a list")
    topics = [_hash32(t, f"logs[{position}].topics[{i}]") for i, t in enumerate(raw_topics)]
    data = _hex_bytes(log.get("data", "0x"), f"logs[{position}].data")
    log_index = (
        _qty(log["logIndex"], f"logs[{position}].logIndex")
        if log.get("logIndex") is not None
        else position
    )
    return address, topics, data, log_index


def _reth_deposit(address: str, topics: list[str], data: bytes) -> tuple[int, int] | None:
    """Return (wei, timestamp) for a valid rETH EtherDeposited event, including zero wei."""
    if (
        address != RETH_TOKEN
        or len(topics) != 2
        or topics[0] != ETHER_DEPOSITED_TOPIC0
        or _topic_address(topics[1], "depositor") == ZERO_ADDRESS
        or len(data) != 64
    ):
        return None
    return int.from_bytes(data[:32], "big"), int.from_bytes(data[32:], "big")


def decode_ekubo_swap_log(
    log: Mapping[str, Any], receipt_log_position: int
) -> dict[str, Any] | None:
    """Decode the 116-byte anonymous Core swap, including its 32-byte post-state suffix."""
    address, topics, data, log_index = _raw_log_fields(log, receipt_log_position)
    if address != EKUBO_CORE or topics:
        return None
    if len(data) != EKUBO_SWAP_DATA_BYTES:
        _malformed(f"expected 116 bytes in Ekubo Core anonymous swap, got {len(data)}")
    sender = "0x" + data[0:20].hex()
    pool_id = "0x" + data[20:52].hex()
    delta0 = int.from_bytes(data[52:68], "big", signed=True)
    delta1 = int.from_bytes(data[68:84], "big", signed=True)
    return {
        "log_index": log_index,
        "receipt_log_position": receipt_log_position,
        "sender": sender,
        "pool_id": pool_id,
        "delta0": delta0,
        "delta1": delta1,
        "data_bytes": len(data),
        "is_known_eth_reth_pool": pool_id == EKUBO_ETH_RETH_POOL_ID,
    }


def decode_univ4_swap_log(
    log: Mapping[str, Any], receipt_log_position: int
) -> dict[str, Any] | None:
    """Decode one Uniswap v4 ``PoolManager`` ``Swap`` log with strict canonical validation."""
    address, topics, data, log_index = _raw_log_fields(log, receipt_log_position)
    if address != UNIV4_POOL_MANAGER or not topics or topics[0] != UNIV4_SWAP_TOPIC0:
        return None
    if len(topics) != 3:
        _malformed("UniV4 Swap log must have 3 topics")
    if len(data) != 6 * 32:
        _malformed(f"UniV4 Swap log data must be 192 bytes, got {len(data)}")
    pool_id = topics[1]
    sender = _topic_address(topics[2], "univ4.swap.sender")
    amount0 = _abi_signed_word(data[0:32], 128, "univ4.swap.amount0")
    amount1 = _abi_signed_word(data[32:64], 128, "univ4.swap.amount1")
    sqrt_price = _word_uint(data[64:96], "univ4.swap.sqrtPriceX96", 160)
    liquidity = _word_uint(data[96:128], "univ4.swap.liquidity", 128)
    tick = _abi_signed_word(data[128:160], 24, "univ4.swap.tick")
    fee_pips = _word_uint(data[160:192], "univ4.swap.fee", 24)
    return {
        "log_index": log_index,
        "receipt_log_position": receipt_log_position,
        "pool_id": pool_id,
        "sender": sender,
        "amount0": amount0,
        "amount1": amount1,
        "sqrt_price_x96": sqrt_price,
        "liquidity": liquidity,
        "tick": tick,
        "fee_pips": fee_pips,
        "is_known_eth_reth_pool": pool_id in DEFAULT_UNIV4_POOL_IDS,
    }
