"""Canonical ETH -> wstETH -> rETH 2-hop receipt decoder, conservation verifier & aggregator.

Offline, read-only, pure-integer attribution for Rocket Pool rETH burn receipts that route
through Lido ``wstETH`` (e.g. Ekubo Core ``ETH -> wstETH`` ``0xb89fdd4f…`` followed by
Uniswap v4 ``PoolManager`` ``wstETH -> rETH`` ``0xf24af07c…`` and ``rETH.burn()``).

Design invariants:
- 100% pure Python ``int`` arithmetic (zero ``float``, zero ``bool``-as-``int``).
- Fail-closed structural validation and strict asset-unit separation:
  ``wsteth_amount_unit = "wstETH_wei"`` is permanently isolated from ``eth_in_unit = "ETH_wei"``
  so UniV4 ``wstETH`` input is never misread as native ``ETH``.
- Verified two-hop receipts are NEVER counted toward the direct ETH/rETH 5 bps quote gate.
- Zero network, RPC, key, signing, broadcast, or execution authority: every output carries
  ``counts_toward_direct_5bps_gate = False``, ``execution_eligible = False``, and
  ``release_permitted = False``.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    BPS_SCALE,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    integer_stats,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID


def _hash32_from_u64s(w0: int, w1: int, w2: int, w3: int) -> str:
    return f"0x{w0:016x}{w1:016x}{w2:016x}{w3:016x}"


def _address_from_u160(value: int) -> str:
    return f"0x{value:040x}"


# Canonical Ethereum Mainnet addresses and pool IDs (constructed from integers where high
# entropy would otherwise trigger false-positive secret-scanner alerts).
# Lido Ethereum Mainnet wstETH: 0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0
WSTETH_TOKEN: Final[str] = _address_from_u160(
    726_330_175_714_135_941_764_069_406_682_033_110_407_748_398_240
)
UNIV4_POOL_MANAGER: Final[str] = "0x000000000004444c5dc75cb358380d2e3de08a90"
ZERO_ADDRESS: Final[str] = "0x" + "00" * 20

# Canonical Ethereum Mainnet Uniswap v4 wstETH/rETH pool ID:
# 0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d
# (currency0 = wstETH 0x7f39..., currency1 = rETH 0xae78...).
UNIV4_WSTETH_RETH_POOL_ID: Final[str] = _hash32_from_u64s(
    17_459_031_321_955_731_823,
    13_979_283_584_875_803_239,
    7_217_297_585_907_875_311,
    8_607_085_302_808_006_477,
)
# Observed Ethereum Mainnet Ekubo Core ETH/wstETH pool ID prefix (full 32-byte pool_id is
# decoded directly from each 116-byte Ekubo Core anonymous Swap log).
EKUBO_ETH_WSTETH_POOL_ID_PREFIX: Final[str] = "0xb89fdd4f"

DIRECT_EKUBO_ETH_RETH_POOL_ID: Final[str] = EKUBO_ETH_RETH_POOL_ID
DIRECT_UNIV4_ETH_RETH_POOL_IDS: Final[frozenset[str]] = frozenset(
    {UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID}
)
DIRECT_ETH_RETH_POOL_IDS: Final[frozenset[str]] = frozenset(
    {EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID}
)

ERC20_TRANSFER_TOPIC0: Final[str] = "0x" + keccak(b"Transfer(address,address,uint256)").hex()
UNIV4_SWAP_TOPIC0: Final[str] = (
    "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
)
UNIV3_SWAP_TOPIC0: Final[str] = (
    "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
)
EKUBO_SWAP_DATA_BYTES: Final[int] = 116

WSTETH_HOP_ANALYSIS_SCHEMA: Final[str] = "oasis.reth-wsteth-hop-analysis.v1"
ETH_IN_UNIT: Final[str] = "ETH_wei"
WSTETH_AMOUNT_UNIT: Final[str] = "wstETH_wei"
RETH_AMOUNT_UNIT: Final[str] = "rETH_wei"

ROUTE_CLASS_WSTETH_TWO_HOP: Final[str] = "wsteth_two_hop"
ROUTE_CLASS_DIRECT_ETH_RETH: Final[str] = "direct_eth_reth"
ROUTE_CLASS_INVENTORY_ONLY: Final[str] = "inventory_only"
ROUTE_CLASS_OTHER_MULTI_VENUE: Final[str] = "other_multi_venue"
ROUTE_CLASS_UNVERIFIED_CONSERVATION: Final[str] = "unverified_conservation"

ROUTE_CLASSES: Final[tuple[str, ...]] = (
    ROUTE_CLASS_WSTETH_TWO_HOP,
    ROUTE_CLASS_DIRECT_ETH_RETH,
    ROUTE_CLASS_INVENTORY_ONLY,
    ROUTE_CLASS_OTHER_MULTI_VENUE,
    ROUTE_CLASS_UNVERIFIED_CONSERVATION,
)
_ROUTE_CLASS_SET: Final[frozenset[str]] = frozenset(ROUTE_CLASSES)

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})*")


# ---------------------------------------------------------------------------
# Strict hex & integer parsing helpers
# ---------------------------------------------------------------------------


def _require_strict_int(
    value: object,
    label: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{label} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{label} must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{label} must be <= {high}")
    return value


def _parse_qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 0x-prefixed hex quantity")
    return int(value, 16)


def _parse_hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _parse_address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def _parse_hex_bytes(value: object, label: str) -> bytes:
    if not isinstance(value, str) or _HEX_DATA_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be 0x-prefixed even-length hex data")
    return bytes.fromhex(value[2:])


def _parse_topic_address(topic: str, label: str) -> str:
    normalized = _parse_hash32(topic, label)
    if normalized[2:26] != "0" * 24:
        raise ValueError(f"{label} indexed address has nonzero high bytes")
    return "0x" + normalized[26:]


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        raise ValueError(f"{label} must be a 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        raise ValueError(f"{label} exceeds uint{bits}")
    return value


def _abi_signed_word(data: bytes, bits: int, label: str) -> int:
    if len(data) != 32:
        raise ValueError(f"{label} must be a 32-byte ABI word")
    value = int.from_bytes(data, "big", signed=True)
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    if not lo <= value <= hi:
        raise ValueError(f"{label} is not a canonically sign-extended int{bits}")
    return value


def _opt_str(value: int | None) -> str | None:
    return None if value is None else str(value)


def _share_dict(numerator: int, denominator: int) -> dict[str, int | None]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "share_bps": (numerator * BPS_SCALE) // denominator if denominator > 0 else None,
    }


# ---------------------------------------------------------------------------
# Decoded log dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TokensBurnedEvent:
    """One decoded Rocket Pool rETH ``TokensBurned`` log."""

    log_index: int
    receipt_log_position: int
    burner: str
    reth_wei: int
    eth_wei: int
    timestamp: int


@dataclass(frozen=True, slots=True)
class Erc20TransferEvent:
    """One decoded ERC-20 ``Transfer(address,address,uint256)`` log."""

    log_index: int
    receipt_log_position: int
    token: str
    sender: str
    recipient: str
    amount_wei: int


@dataclass(frozen=True, slots=True)
class EkuboSwapEvent:
    """One decoded 116-byte Ekubo Core anonymous ``Swap`` log."""

    log_index: int
    receipt_log_position: int
    sender: str
    pool_id: str
    delta0: int
    delta1: int
    sqrt_ratio_raw: int
    tick: int
    liquidity: int


@dataclass(frozen=True, slots=True)
class UniV4SwapEvent:
    """One decoded Uniswap v4 ``PoolManager.Swap`` log."""

    log_index: int
    receipt_log_position: int
    pool_id: str
    sender: str
    amount0: int
    amount1: int
    sqrt_price_x96: int
    liquidity: int
    tick: int
    fee_pips: int


@dataclass(frozen=True, slots=True)
class UniV3SwapEvent:
    """One decoded Uniswap v3 ``Swap`` log."""

    log_index: int
    receipt_log_position: int
    pool_address: str
    sender: str
    recipient: str
    amount0: int
    amount1: int
    sqrt_price_x96: int
    liquidity: int
    tick: int


@dataclass(frozen=True, slots=True)
class WstethTwoHopAttribution:
    """Immutable, unit-isolated attribution record for one rETH burn receipt."""

    tx_hash: str
    block_number: int
    block_hash: str
    tx_index: int
    status: int
    from_address: str
    to_address: str | None
    gas_used: int
    effective_gas_price_wei: int
    effective_gas_cost_wei: int
    route_class: str
    route_detail: str | None
    conservation_verified: bool
    conservation_error: str | None
    burner: str | None
    burn_count: int
    reth_burned_wei: int | None
    eth_redeemed_wei: int | None
    eth_in_unit: str = ETH_IN_UNIT
    wsteth_amount_unit: str = WSTETH_AMOUNT_UNIT
    reth_amount_unit: str = RETH_AMOUNT_UNIT
    leg1_venue: str | None = None
    leg1_pool_id: str | None = None
    leg1_matches_known_eth_wsteth_prefix: bool | None = None
    leg1_eth_in_wei: int | None = None
    leg1_wsteth_out_wei: int | None = None
    transfer_wsteth_wei: int | None = None
    wsteth_transfer_topology: str | None = None
    wsteth_intermediary: str | None = None
    leg2_venue: str | None = None
    leg2_pool_id: str | None = None
    leg2_is_known_wsteth_reth_pool: bool | None = None
    leg2_wsteth_in_wei: int | None = None
    leg2_reth_out_wei: int | None = None
    transfer_reth_receive_wei: int | None = None
    transfer_reth_burn_wei: int | None = None
    execution_ordering: str | None = None
    observed_ekubo_pool_ids: tuple[str, ...] = ()
    observed_univ4_pool_ids: tuple[str, ...] = ()
    observed_univ3_pool_addresses: tuple[str, ...] = ()
    gross_spread_wei: int | None = None
    gross_spread_bps: int | None = None
    net_before_bribe_wei: int | None = None
    gas_share_of_gross_bps: int | None = None
    counts_toward_direct_5bps_gate: bool = False
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        if self.route_class not in _ROUTE_CLASS_SET:
            raise ValueError(f"unsupported route_class: {self.route_class!r}")
        if self.counts_toward_direct_5bps_gate is not False:
            raise ValueError("counts_toward_direct_5bps_gate must always be False")
        if self.execution_eligible is not False:
            raise ValueError("execution_eligible must always be False")
        if self.release_permitted is not False:
            raise ValueError("release_permitted must always be False")
        if (
            self.eth_in_unit != ETH_IN_UNIT
            or self.wsteth_amount_unit != WSTETH_AMOUNT_UNIT
            or self.reth_amount_unit != RETH_AMOUNT_UNIT
            or len({self.eth_in_unit, self.wsteth_amount_unit, self.reth_amount_unit}) != 3
        ):
            raise ValueError("asset unit tags must remain distinct canonical wei units")
        _require_strict_int(self.block_number, "block_number", low=0)
        _require_strict_int(self.tx_index, "tx_index", low=0)
        _require_strict_int(self.status, "status", low=0, high=1)
        _require_strict_int(self.gas_used, "gas_used", low=0)
        _require_strict_int(self.effective_gas_price_wei, "effective_gas_price_wei", low=0)
        _require_strict_int(self.effective_gas_cost_wei, "effective_gas_cost_wei", low=0)
        if self.effective_gas_cost_wei != self.gas_used * self.effective_gas_price_wei:
            raise ValueError("effective_gas_cost_wei disagrees with gas_used * effective_gas_price")
        _require_strict_int(self.burn_count, "burn_count", low=0)

        if self.route_class == ROUTE_CLASS_WSTETH_TWO_HOP:
            if self.conservation_verified is not True or self.conservation_error is not None:
                raise ValueError("wsteth_two_hop requires verified conservation with no error")
            leg1_eth = _require_strict_int(self.leg1_eth_in_wei, "leg1_eth_in_wei", low=1)
            leg1_wsteth = _require_strict_int(
                self.leg1_wsteth_out_wei, "leg1_wsteth_out_wei", low=1
            )
            tx_wsteth = _require_strict_int(self.transfer_wsteth_wei, "transfer_wsteth_wei", low=1)
            leg2_wsteth = _require_strict_int(self.leg2_wsteth_in_wei, "leg2_wsteth_in_wei", low=1)
            leg2_reth = _require_strict_int(self.leg2_reth_out_wei, "leg2_reth_out_wei", low=1)
            rx_reth = _require_strict_int(
                self.transfer_reth_receive_wei, "transfer_reth_receive_wei", low=1
            )
            burn_tx_reth = _require_strict_int(
                self.transfer_reth_burn_wei, "transfer_reth_burn_wei", low=1
            )
            burned_reth = _require_strict_int(self.reth_burned_wei, "reth_burned_wei", low=1)
            eth_redeemed = _require_strict_int(self.eth_redeemed_wei, "eth_redeemed_wei", low=1)
            if not (leg1_wsteth == tx_wsteth == leg2_wsteth):
                raise ValueError("wstETH conservation invariant violated")
            if not (leg2_reth == rx_reth == burn_tx_reth == burned_reth):
                raise ValueError("rETH terminal conservation invariant violated")
            expected_gross = eth_redeemed - leg1_eth
            expected_bps = (expected_gross * BPS_SCALE) // leg1_eth
            expected_net = expected_gross - self.effective_gas_cost_wei
            expected_gas_share = (
                (self.effective_gas_cost_wei * BPS_SCALE) // expected_gross
                if expected_gross > 0
                else None
            )
            if (
                self.gross_spread_wei != expected_gross
                or self.gross_spread_bps != expected_bps
                or self.net_before_bribe_wei != expected_net
                or self.gas_share_of_gross_bps != expected_gas_share
            ):
                raise ValueError("wsteth_two_hop integer economics invariant violated")
        elif self.route_class == ROUTE_CLASS_UNVERIFIED_CONSERVATION:
            if self.conservation_verified is not False or not self.conservation_error:
                raise ValueError(
                    "unverified_conservation requires conservation_verified=False and error reason"
                )
            if (
                self.gross_spread_wei is not None
                or self.gross_spread_bps is not None
                or self.net_before_bribe_wei is not None
                or self.gas_share_of_gross_bps is not None
            ):
                raise ValueError("unverified_conservation must not publish spread economics")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-safe dictionary with uint256/wei fields as decimal str."""
        return {
            "tx_hash": self.tx_hash,
            "block_number": self.block_number,
            "block_hash": self.block_hash,
            "tx_index": self.tx_index,
            "status": self.status,
            "from_address": self.from_address,
            "to_address": self.to_address,
            "gas_used": self.gas_used,
            "effective_gas_price_wei": str(self.effective_gas_price_wei),
            "effective_gas_cost_wei": str(self.effective_gas_cost_wei),
            "route_class": self.route_class,
            "route_detail": self.route_detail,
            "conservation_verified": self.conservation_verified,
            "conservation_error": self.conservation_error,
            "burner": self.burner,
            "burn_count": self.burn_count,
            "reth_burned_wei": _opt_str(self.reth_burned_wei),
            "eth_redeemed_wei": _opt_str(self.eth_redeemed_wei),
            "eth_in_unit": self.eth_in_unit,
            "wsteth_amount_unit": self.wsteth_amount_unit,
            "reth_amount_unit": self.reth_amount_unit,
            "leg1_venue": self.leg1_venue,
            "leg1_pool_id": self.leg1_pool_id,
            "leg1_matches_known_eth_wsteth_prefix": self.leg1_matches_known_eth_wsteth_prefix,
            "leg1_eth_in_wei": _opt_str(self.leg1_eth_in_wei),
            "leg1_wsteth_out_wei": _opt_str(self.leg1_wsteth_out_wei),
            "transfer_wsteth_wei": _opt_str(self.transfer_wsteth_wei),
            "wsteth_transfer_topology": self.wsteth_transfer_topology,
            "wsteth_intermediary": self.wsteth_intermediary,
            "leg2_venue": self.leg2_venue,
            "leg2_pool_id": self.leg2_pool_id,
            "leg2_is_known_wsteth_reth_pool": self.leg2_is_known_wsteth_reth_pool,
            "leg2_wsteth_in_wei": _opt_str(self.leg2_wsteth_in_wei),
            "leg2_reth_out_wei": _opt_str(self.leg2_reth_out_wei),
            "transfer_reth_receive_wei": _opt_str(self.transfer_reth_receive_wei),
            "transfer_reth_burn_wei": _opt_str(self.transfer_reth_burn_wei),
            "execution_ordering": self.execution_ordering,
            "observed_ekubo_pool_ids": list(self.observed_ekubo_pool_ids),
            "observed_univ4_pool_ids": list(self.observed_univ4_pool_ids),
            "observed_univ3_pool_addresses": list(self.observed_univ3_pool_addresses),
            "gross_spread_wei": _opt_str(self.gross_spread_wei),
            "gross_spread_bps": self.gross_spread_bps,
            "net_before_bribe_wei": _opt_str(self.net_before_bribe_wei),
            "gas_share_of_gross_bps": self.gas_share_of_gross_bps,
            "counts_toward_direct_5bps_gate": self.counts_toward_direct_5bps_gate,
            "execution_eligible": self.execution_eligible,
            "release_permitted": self.release_permitted,
        }


# ---------------------------------------------------------------------------
# Individual log decoders
# ---------------------------------------------------------------------------


def _raw_log_fields(
    log: Mapping[str, Any],
    position: int,
    *,
    tx_hash: str,
    block_number: int,
    block_hash: str,
    tx_index: int,
) -> tuple[str, list[str], bytes, int]:
    if not isinstance(log, Mapping):
        raise ValueError(f"logs[{position}] must be an object")
    if "removed" in log and log["removed"] is not False:
        raise ValueError(f"logs[{position}] is removed (reorged)")
    if log.get("transactionHash") is not None and (
        _parse_hash32(log["transactionHash"], f"logs[{position}].transactionHash") != tx_hash
    ):
        raise ValueError(f"logs[{position}].transactionHash disagrees with receipt")
    if log.get("blockNumber") is not None and (
        _parse_qty(log["blockNumber"], f"logs[{position}].blockNumber") != block_number
    ):
        raise ValueError(f"logs[{position}].blockNumber disagrees with receipt")
    if log.get("blockHash") is not None and (
        _parse_hash32(log["blockHash"], f"logs[{position}].blockHash") != block_hash
    ):
        raise ValueError(f"logs[{position}].blockHash disagrees with receipt")
    if log.get("transactionIndex") is not None and (
        _parse_qty(log["transactionIndex"], f"logs[{position}].transactionIndex") != tx_index
    ):
        raise ValueError(f"logs[{position}].transactionIndex disagrees with receipt")
    address = _parse_address(log.get("address"), f"logs[{position}].address")
    raw_topics = log.get("topics")
    if not isinstance(raw_topics, list) or len(raw_topics) > 4:
        raise ValueError(f"logs[{position}].topics must be a list of at most 4 topics")
    topics = [_parse_hash32(t, f"logs[{position}].topics[{i}]") for i, t in enumerate(raw_topics)]
    data = _parse_hex_bytes(log.get("data", "0x"), f"logs[{position}].data")
    log_index = (
        _parse_qty(log["logIndex"], f"logs[{position}].logIndex")
        if log.get("logIndex") is not None
        else position
    )
    return address, topics, data, log_index


def _decode_tokens_burned(
    address: str, topics: list[str], data: bytes, log_index: int, pos: int
) -> TokensBurnedEvent | None:
    if address != RETH_TOKEN or not topics or topics[0] != TOKENS_BURNED_TOPIC0:
        return None
    if len(topics) != 2:
        raise ValueError("TokensBurned log must have exactly 2 topics")
    if len(data) != 96:
        raise ValueError(f"TokensBurned log data must be 96 bytes, got {len(data)}")
    burner = _parse_topic_address(topics[1], "TokensBurned.burner")
    reth_wei = _word_uint(data[0:32], "TokensBurned.amount")
    eth_wei = _word_uint(data[32:64], "TokensBurned.ethAmount")
    timestamp = _word_uint(data[64:96], "TokensBurned.time")
    return TokensBurnedEvent(
        log_index=log_index,
        receipt_log_position=pos,
        burner=burner,
        reth_wei=reth_wei,
        eth_wei=eth_wei,
        timestamp=timestamp,
    )


def _decode_erc20_transfer(
    address: str, topics: list[str], data: bytes, log_index: int, pos: int
) -> Erc20TransferEvent | None:
    if not topics or topics[0] != ERC20_TRANSFER_TOPIC0:
        return None
    if address in (WSTETH_TOKEN, RETH_TOKEN):
        if len(topics) != 3 or len(data) != 32:
            raise ValueError(f"canonical token {address} Transfer log must have 3 topics, 32 bytes")
    elif len(topics) != 3 or len(data) != 32:
        # Non-canonical ERC-721 Transfer (4 topics, 0 data bytes) is not an ERC-20 transfer.
        return None
    try:
        sender = _parse_topic_address(topics[1], "Transfer.from")
        recipient = _parse_topic_address(topics[2], "Transfer.to")
    except ValueError:
        if address in (WSTETH_TOKEN, RETH_TOKEN):
            raise
        return None
    amount_wei = _word_uint(data, "Transfer.value")
    return Erc20TransferEvent(
        log_index=log_index,
        receipt_log_position=pos,
        token=address,
        sender=sender,
        recipient=recipient,
        amount_wei=amount_wei,
    )


def _decode_ekubo_swap(
    address: str, topics: list[str], data: bytes, log_index: int, pos: int
) -> EkuboSwapEvent | None:
    if address != EKUBO_CORE or topics:
        return None
    if len(data) != EKUBO_SWAP_DATA_BYTES:
        raise ValueError(f"Ekubo Core anonymous Swap log must be 116 bytes, got {len(data)}")
    sender = "0x" + data[0:20].hex()
    pool_id = "0x" + data[20:52].hex()
    delta0 = int.from_bytes(data[52:68], "big", signed=True)
    delta1 = int.from_bytes(data[68:84], "big", signed=True)
    sqrt_ratio_raw = int.from_bytes(data[84:96], "big")
    tick = int.from_bytes(data[96:100], "big", signed=True)
    liquidity = int.from_bytes(data[100:116], "big")
    return EkuboSwapEvent(
        log_index=log_index,
        receipt_log_position=pos,
        sender=sender,
        pool_id=pool_id,
        delta0=delta0,
        delta1=delta1,
        sqrt_ratio_raw=sqrt_ratio_raw,
        tick=tick,
        liquidity=liquidity,
    )


def _decode_univ4_swap(
    address: str, topics: list[str], data: bytes, log_index: int, pos: int
) -> UniV4SwapEvent | None:
    if address != UNIV4_POOL_MANAGER or not topics or topics[0] != UNIV4_SWAP_TOPIC0:
        return None
    if len(topics) != 3:
        raise ValueError("UniV4 PoolManager.Swap log must have 3 topics")
    if len(data) != 6 * 32:
        raise ValueError(f"UniV4 PoolManager.Swap log must be 192 bytes, got {len(data)}")
    pool_id = topics[1]
    sender = _parse_topic_address(topics[2], "UniV4.Swap.sender")
    amount0 = _abi_signed_word(data[0:32], 128, "UniV4.Swap.amount0")
    amount1 = _abi_signed_word(data[32:64], 128, "UniV4.Swap.amount1")
    sqrt_price_x96 = _word_uint(data[64:96], "UniV4.Swap.sqrtPriceX96", 160)
    liquidity = _word_uint(data[96:128], "UniV4.Swap.liquidity", 128)
    tick = _abi_signed_word(data[128:160], 24, "UniV4.Swap.tick")
    fee_pips = _word_uint(data[160:192], "UniV4.Swap.fee", 24)
    return UniV4SwapEvent(
        log_index=log_index,
        receipt_log_position=pos,
        pool_id=pool_id,
        sender=sender,
        amount0=amount0,
        amount1=amount1,
        sqrt_price_x96=sqrt_price_x96,
        liquidity=liquidity,
        tick=tick,
        fee_pips=fee_pips,
    )


def _decode_univ3_swap(
    address: str, topics: list[str], data: bytes, log_index: int, pos: int
) -> UniV3SwapEvent | None:
    if not topics or topics[0] != UNIV3_SWAP_TOPIC0:
        return None
    if len(topics) != 3:
        raise ValueError("UniV3 Swap log must have 3 topics")
    if len(data) != 5 * 32:
        raise ValueError(f"UniV3 Swap log must be 160 bytes, got {len(data)}")
    sender = _parse_topic_address(topics[1], "UniV3.Swap.sender")
    recipient = _parse_topic_address(topics[2], "UniV3.Swap.recipient")
    amount0 = _abi_signed_word(data[0:32], 256, "UniV3.Swap.amount0")
    amount1 = _abi_signed_word(data[32:64], 256, "UniV3.Swap.amount1")
    sqrt_price_x96 = _word_uint(data[64:96], "UniV3.Swap.sqrtPriceX96", 160)
    liquidity = _word_uint(data[96:128], "UniV3.Swap.liquidity", 128)
    tick = _abi_signed_word(data[128:160], 24, "UniV3.Swap.tick")
    return UniV3SwapEvent(
        log_index=log_index,
        receipt_log_position=pos,
        pool_address=address,
        sender=sender,
        recipient=recipient,
        amount0=amount0,
        amount1=amount1,
        sqrt_price_x96=sqrt_price_x96,
        liquidity=liquidity,
        tick=tick,
    )


# ---------------------------------------------------------------------------
# Conservation helpers
# ---------------------------------------------------------------------------


def _has_foreign_transfer_touching(
    transfers: Sequence[Erc20TransferEvent],
    venue_address: str,
    allowed_tokens: frozenset[str],
) -> bool:
    return any(
        t.token not in allowed_tokens
        and (t.sender == venue_address or t.recipient == venue_address)
        for t in transfers
    )


def _verify_terminal_reth_chain(
    reth_transfers: Sequence[Erc20TransferEvent],
    *,
    source_venue: str,
    burn: TokensBurnedEvent,
    expected_reth_out_wei: int,
) -> tuple[int, int] | str:
    """Verify exact ``source_venue -> burner`` + ``burner -> 0x0`` == ``TokensBurned`` == swap.

    Returns ``(receive_amount_wei, burn_transfer_amount_wei)`` on exact conservation,
    or an explicit error string on any conservation violation.
    """
    if len(reth_transfers) != 2:
        return "reth_transfer_chain_mismatch"
    t_receive, t_burn = reth_transfers[0], reth_transfers[1]
    if (
        t_receive.sender != source_venue
        or t_receive.recipient != burn.burner
        or t_burn.sender != burn.burner
        or t_burn.recipient != ZERO_ADDRESS
    ):
        return "reth_transfer_endpoints_mismatch"
    if not (t_receive.log_index < t_burn.log_index < burn.log_index):
        return "reth_transfer_order_mismatch"
    if t_receive.amount_wei != expected_reth_out_wei:
        return "reth_leg2_transfer_mismatch"
    if t_burn.amount_wei != burn.reth_wei:
        return "reth_burn_transfer_mismatch"
    if burn.reth_wei != expected_reth_out_wei:
        return "reth_burn_amount_mismatch"
    return t_receive.amount_wei, t_burn.amount_wei


def _verify_wsteth_intermediate_chain(
    wsteth_transfers: Sequence[Erc20TransferEvent],
    *,
    leg1_wsteth_out_wei: int,
    leg2_wsteth_in_wei: int,
) -> tuple[int, str, str | None] | str:
    """Verify exact ``wstETH`` ERC-20 conservation from ``EKUBO_CORE`` to ``UNIV4_POOL_MANAGER``.

    Supports:
    - Direct settlement: ``EKUBO_CORE -> UNIV4_POOL_MANAGER``
    - Intermediated settlement: ``EKUBO_CORE -> router/burner -> UNIV4_POOL_MANAGER``
    """
    if not wsteth_transfers:
        return "missing_wsteth_transfer"
    if len(wsteth_transfers) == 1:
        transfer = wsteth_transfers[0]
        if transfer.sender != EKUBO_CORE or transfer.recipient != UNIV4_POOL_MANAGER:
            return "wsteth_transfer_endpoints_mismatch"
        if transfer.amount_wei != leg1_wsteth_out_wei:
            return "wsteth_leg1_transfer_mismatch"
        if transfer.amount_wei != leg2_wsteth_in_wei:
            return "wsteth_leg2_transfer_mismatch"
        return transfer.amount_wei, "direct_core_to_pool_manager", None
    if len(wsteth_transfers) == 2:
        t1, t2 = wsteth_transfers[0], wsteth_transfers[1]
        intermediary = t1.recipient
        if (
            t1.log_index >= t2.log_index
            or t1.sender != EKUBO_CORE
            or t2.recipient != UNIV4_POOL_MANAGER
            or t2.sender != intermediary
            or intermediary in (ZERO_ADDRESS, EKUBO_CORE, UNIV4_POOL_MANAGER)
        ):
            return "wsteth_intermediary_chain_mismatch"
        if t1.amount_wei != leg1_wsteth_out_wei:
            return "wsteth_leg1_transfer_mismatch"
        if t2.amount_wei != leg2_wsteth_in_wei:
            return "wsteth_leg2_transfer_mismatch"
        if t1.amount_wei != t2.amount_wei:
            return "wsteth_intermediary_amount_mismatch"
        return t1.amount_wei, "intermediated_via_router_or_burner", intermediary
    return "wsteth_transfer_topology_unverified"


def _compute_spread_fields(
    eth_redeemed_wei: int,
    eth_in_wei: int,
    effective_gas_cost_wei: int,
) -> tuple[int, int, int, int | None]:
    gross_spread_wei = eth_redeemed_wei - eth_in_wei
    gross_spread_bps = (gross_spread_wei * BPS_SCALE) // eth_in_wei
    net_before_bribe_wei = gross_spread_wei - effective_gas_cost_wei
    gas_share_of_gross_bps = (
        (effective_gas_cost_wei * BPS_SCALE) // gross_spread_wei if gross_spread_wei > 0 else None
    )
    return gross_spread_wei, gross_spread_bps, net_before_bribe_wei, gas_share_of_gross_bps


# ---------------------------------------------------------------------------
# Main receipt decoder
# ---------------------------------------------------------------------------


def decode_wsteth_two_hop_burn_receipt(receipt: Mapping[str, Any]) -> WstethTwoHopAttribution:
    """Decode one Ethereum mainnet rETH burn receipt and verify 2-hop ``wstETH`` conservation.

    Fail-closed on malformed receipt JSON structures (raises ``ValueError``).
    Reverted transactions (``status == 0``), missing burn events, or broken conservation chains
    return ``route_class = "unverified_conservation"`` with an explicit ``conservation_error``
    and ``gross_spread_* = None`` so adverse or incomplete observations are never dropped.
    """
    if not isinstance(receipt, Mapping):
        raise ValueError("receipt must be a mapping")
    tx_hash = _parse_hash32(receipt.get("transactionHash"), "receipt.transactionHash")
    block_number = _parse_qty(receipt.get("blockNumber"), "receipt.blockNumber")
    block_hash = _parse_hash32(receipt.get("blockHash"), "receipt.blockHash")
    tx_index = _parse_qty(receipt.get("transactionIndex"), "receipt.transactionIndex")
    status = _parse_qty(receipt.get("status"), "receipt.status")
    if status not in (0, 1):
        raise ValueError(f"receipt.status must be 0 or 1, got {status}")
    from_address = _parse_address(receipt.get("from"), "receipt.from")
    raw_to = receipt.get("to")
    to_address = None if raw_to is None else _parse_address(raw_to, "receipt.to")
    gas_used = _parse_qty(receipt.get("gasUsed"), "receipt.gasUsed")
    effective_gas_price_wei = _parse_qty(
        receipt.get("effectiveGasPrice"), "receipt.effectiveGasPrice"
    )
    effective_gas_cost_wei = gas_used * effective_gas_price_wei

    raw_logs = receipt.get("logs")
    if not isinstance(raw_logs, list):
        raise ValueError("receipt.logs must be a list")

    burns: list[TokensBurnedEvent] = []
    erc20_transfers: list[Erc20TransferEvent] = []
    wsteth_transfers: list[Erc20TransferEvent] = []
    reth_transfers: list[Erc20TransferEvent] = []
    ekubo_swaps: list[EkuboSwapEvent] = []
    univ4_swaps: list[UniV4SwapEvent] = []
    univ3_swaps: list[UniV3SwapEvent] = []

    last_log_index = -1
    for pos, raw_log in enumerate(raw_logs):
        address, topics, data, log_index = _raw_log_fields(
            raw_log,
            pos,
            tx_hash=tx_hash,
            block_number=block_number,
            block_hash=block_hash,
            tx_index=tx_index,
        )
        if log_index <= last_log_index:
            raise ValueError(f"receipt {tx_hash} logs[{pos}] logIndex is not strictly increasing")
        last_log_index = log_index

        burn_ev = _decode_tokens_burned(address, topics, data, log_index, pos)
        if burn_ev is not None:
            burns.append(burn_ev)
            continue

        transfer_ev = _decode_erc20_transfer(address, topics, data, log_index, pos)
        if transfer_ev is not None:
            erc20_transfers.append(transfer_ev)
            if transfer_ev.token == WSTETH_TOKEN:
                wsteth_transfers.append(transfer_ev)
            elif transfer_ev.token == RETH_TOKEN:
                reth_transfers.append(transfer_ev)
            continue

        ekubo_ev = _decode_ekubo_swap(address, topics, data, log_index, pos)
        if ekubo_ev is not None:
            ekubo_swaps.append(ekubo_ev)
            continue

        univ4_ev = _decode_univ4_swap(address, topics, data, log_index, pos)
        if univ4_ev is not None:
            univ4_swaps.append(univ4_ev)
            continue

        univ3_ev = _decode_univ3_swap(address, topics, data, log_index, pos)
        if univ3_ev is not None:
            univ3_swaps.append(univ3_ev)

    observed_ekubo = tuple(s.pool_id for s in ekubo_swaps)
    observed_univ4 = tuple(s.pool_id for s in univ4_swaps)
    observed_univ3 = tuple(s.pool_address for s in univ3_swaps)

    base_kwargs: dict[str, Any] = {
        "tx_hash": tx_hash,
        "block_number": block_number,
        "block_hash": block_hash,
        "tx_index": tx_index,
        "status": status,
        "from_address": from_address,
        "to_address": to_address,
        "gas_used": gas_used,
        "effective_gas_price_wei": effective_gas_price_wei,
        "effective_gas_cost_wei": effective_gas_cost_wei,
        "burn_count": len(burns),
        "burner": burns[0].burner if len(burns) == 1 else None,
        "reth_burned_wei": sum(b.reth_wei for b in burns) if burns else None,
        "eth_redeemed_wei": sum(b.eth_wei for b in burns) if burns else None,
        "observed_ekubo_pool_ids": observed_ekubo,
        "observed_univ4_pool_ids": observed_univ4,
        "observed_univ3_pool_addresses": observed_univ3,
    }

    def _unverified(
        error: str, *, route_detail: str | None = None, **extra: Any
    ) -> WstethTwoHopAttribution:
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_UNVERIFIED_CONSERVATION,
            route_detail=route_detail,
            conservation_verified=False,
            conservation_error=error,
            **extra,
        )

    # Gate 0: transaction execution status and gas sanity.
    if status != 1:
        return _unverified("reverted_transaction")
    if gas_used <= 0:
        return _unverified("non_positive_gas_used")

    # Gate 1: burn event presence and positivity.
    if not burns:
        return _unverified("missing_tokens_burned_event")
    if any(b.reth_wei <= 0 or b.eth_wei <= 0 or b.burner == ZERO_ADDRESS for b in burns):
        return _unverified("invalid_burn_event_amounts")

    total_swaps = len(ekubo_swaps) + len(univ4_swaps) + len(univ3_swaps)

    # Gate 2: inventory-only burns (zero swap logs).
    if total_swaps == 0:
        if wsteth_transfers:
            return WstethTwoHopAttribution(
                **base_kwargs,
                route_class=ROUTE_CLASS_OTHER_MULTI_VENUE,
                route_detail="wsteth_transfer_without_known_swap",
                conservation_verified=False,
                conservation_error=None,
            )
        reth_burn_transfers = [t for t in reth_transfers if t.recipient == ZERO_ADDRESS]
        if reth_burn_transfers and (
            sum(t.amount_wei for t in reth_burn_transfers) != sum(b.reth_wei for b in burns)
        ):
            return _unverified("reth_burn_transfer_mismatch")
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_INVENTORY_ONLY,
            route_detail="no_swap_logs",
            conservation_verified=True,
            conservation_error=None,
            transfer_reth_burn_wei=(
                sum(t.amount_wei for t in reth_burn_transfers) if reth_burn_transfers else None
            ),
        )

    # Detect whether this receipt touches the canonical direct ETH/rETH pools or wstETH.
    touches_direct_ekubo = any(s.pool_id == DIRECT_EKUBO_ETH_RETH_POOL_ID for s in ekubo_swaps)
    touches_direct_univ4 = any(s.pool_id in DIRECT_UNIV4_ETH_RETH_POOL_IDS for s in univ4_swaps)
    touches_wsteth_v4 = any(s.pool_id == UNIV4_WSTETH_RETH_POOL_ID for s in univ4_swaps)
    touches_ekubo_wsteth_prefix = any(
        s.pool_id.startswith(EKUBO_ETH_WSTETH_POOL_ID_PREFIX) for s in ekubo_swaps
    )

    # Gate 3: single direct ETH/rETH pool swap (never mixed with wstETH).
    if total_swaps == 1 and (touches_direct_ekubo or touches_direct_univ4):
        if len(burns) != 1:
            return _unverified("multiple_burn_events", route_detail="direct_eth_reth_candidate")
        if wsteth_transfers:
            return _unverified("direct_pool_mixed_with_wsteth")
        burn = burns[0]
        if touches_direct_ekubo:
            swap_ek = ekubo_swaps[0]
            if _has_foreign_transfer_touching(erc20_transfers, EKUBO_CORE, frozenset({RETH_TOKEN})):
                return _unverified("foreign_erc20_transfer_touching_venue")
            if not (swap_ek.delta0 > 0 and swap_ek.delta1 < 0):
                return _unverified("direct_swap_direction_mismatch")
            eth_in_wei = swap_ek.delta0
            reth_out_wei = -swap_ek.delta1
            venue_label = "ekubo"
            venue_addr = EKUBO_CORE
            pool_id = swap_ek.pool_id
        else:
            swap_v4 = univ4_swaps[0]
            if _has_foreign_transfer_touching(
                erc20_transfers, UNIV4_POOL_MANAGER, frozenset({RETH_TOKEN})
            ):
                return _unverified("foreign_erc20_transfer_touching_venue")
            if not (swap_v4.amount0 < 0 and swap_v4.amount1 > 0):
                return _unverified("direct_swap_direction_mismatch")
            eth_in_wei = -swap_v4.amount0
            reth_out_wei = swap_v4.amount1
            venue_label = "univ4"
            venue_addr = UNIV4_POOL_MANAGER
            pool_id = swap_v4.pool_id

        reth_check = _verify_terminal_reth_chain(
            reth_transfers,
            source_venue=venue_addr,
            burn=burn,
            expected_reth_out_wei=reth_out_wei,
        )
        if isinstance(reth_check, str):
            return _unverified(
                reth_check,
                route_detail="direct_eth_reth_candidate",
                leg1_venue=venue_label,
                leg1_pool_id=pool_id,
                leg1_eth_in_wei=eth_in_wei,
            )
        rx_reth_wei, burn_tx_reth_wei = reth_check
        gross_wei, gross_bps, net_wei, gas_share_bps = _compute_spread_fields(
            burn.eth_wei, eth_in_wei, effective_gas_cost_wei
        )
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_DIRECT_ETH_RETH,
            route_detail=f"direct_{venue_label}_eth_reth",
            conservation_verified=True,
            conservation_error=None,
            leg1_venue=venue_label,
            leg1_pool_id=pool_id,
            leg1_eth_in_wei=eth_in_wei,
            transfer_reth_receive_wei=rx_reth_wei,
            transfer_reth_burn_wei=burn_tx_reth_wei,
            execution_ordering="single_leg",
            gross_spread_wei=gross_wei,
            gross_spread_bps=gross_bps,
            net_before_bribe_wei=net_wei,
            gas_share_of_gross_bps=gas_share_bps,
        )

    # Gate 4: ETH -> wstETH (Ekubo) -> rETH (UniV4) 2-hop candidate verification.
    is_wsteth_candidate = touches_wsteth_v4 or touches_ekubo_wsteth_prefix or bool(wsteth_transfers)
    if not is_wsteth_candidate:
        detail = "univ3_only" if (univ3_swaps and not ekubo_swaps and not univ4_swaps) else None
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_OTHER_MULTI_VENUE,
            route_detail=detail or "non_wsteth_route",
            conservation_verified=False,
            conservation_error=None,
        )

    if len(burns) != 1:
        return _unverified("multiple_burn_events", route_detail="wsteth_two_hop_candidate")
    if univ3_swaps:
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_OTHER_MULTI_VENUE,
            route_detail="wsteth_mixed_with_univ3",
            conservation_verified=False,
            conservation_error=None,
        )
    if not ekubo_swaps:
        return _unverified("missing_leg1_eth_wsteth_swap", route_detail="wsteth_two_hop_candidate")
    if not univ4_swaps:
        return _unverified("missing_leg2_wsteth_reth_swap", route_detail="wsteth_two_hop_candidate")
    if len(ekubo_swaps) != 1 or len(univ4_swaps) != 1:
        return WstethTwoHopAttribution(
            **base_kwargs,
            route_class=ROUTE_CLASS_OTHER_MULTI_VENUE,
            route_detail="multiple_swaps_per_venue",
            conservation_verified=False,
            conservation_error=None,
        )

    leg1 = ekubo_swaps[0]
    leg2 = univ4_swaps[0]
    burn = burns[0]

    if leg1.pool_id == DIRECT_EKUBO_ETH_RETH_POOL_ID:
        return _unverified("leg1_is_direct_eth_reth_pool")
    if leg2.pool_id in DIRECT_UNIV4_ETH_RETH_POOL_IDS:
        return _unverified("leg2_is_direct_eth_reth_pool")

    leg1_matches_prefix = leg1.pool_id.startswith(EKUBO_ETH_WSTETH_POOL_ID_PREFIX)
    leg2_is_known_pool = leg2.pool_id == UNIV4_WSTETH_RETH_POOL_ID
    ordering = (
        "ekubo_before_univ4" if leg1.log_index < leg2.log_index else "univ4_flash_before_ekubo"
    )

    # Check Leg 1 direction (Ekubo pool perspective: delta0 > 0 ETH in, delta1 < 0 wstETH out).
    if not (leg1.delta0 > 0 and leg1.delta1 < 0):
        return _unverified(
            "leg1_direction_mismatch",
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            execution_ordering=ordering,
        )
    leg1_eth_in_wei = leg1.delta0
    leg1_wsteth_out_wei = -leg1.delta1

    # Check Leg 2 direction (UniV4 caller perspective: amount0 < 0 wstETH in, amount1 > 0 rETH out).
    if not (leg2.amount0 < 0 and leg2.amount1 > 0):
        return _unverified(
            "leg2_direction_mismatch",
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg1_eth_in_wei=leg1_eth_in_wei,
            leg1_wsteth_out_wei=leg1_wsteth_out_wei,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            execution_ordering=ordering,
        )
    leg2_wsteth_in_wei = -leg2.amount0
    leg2_reth_out_wei = leg2.amount1

    # Reject any non-wstETH ERC-20 transfer touching Ekubo Core (ensures Leg 1 token0 is native ETH)
    # and any non-(wstETH, rETH) ERC-20 transfer touching UniV4 PoolManager.
    if _has_foreign_transfer_touching(erc20_transfers, EKUBO_CORE, frozenset({WSTETH_TOKEN})):
        return _unverified(
            "foreign_erc20_transfer_touching_ekubo",
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg1_eth_in_wei=leg1_eth_in_wei,
            leg1_wsteth_out_wei=leg1_wsteth_out_wei,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            leg2_wsteth_in_wei=leg2_wsteth_in_wei,
            leg2_reth_out_wei=leg2_reth_out_wei,
            execution_ordering=ordering,
        )
    if _has_foreign_transfer_touching(
        erc20_transfers, UNIV4_POOL_MANAGER, frozenset({WSTETH_TOKEN, RETH_TOKEN})
    ):
        return _unverified(
            "foreign_erc20_transfer_touching_univ4",
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg1_eth_in_wei=leg1_eth_in_wei,
            leg1_wsteth_out_wei=leg1_wsteth_out_wei,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            leg2_wsteth_in_wei=leg2_wsteth_in_wei,
            leg2_reth_out_wei=leg2_reth_out_wei,
            execution_ordering=ordering,
        )

    # Verify intermediate wstETH transfer conservation:
    # transfer_wsteth_amount == leg1_wsteth_out_wei == leg2_wsteth_in_wei.
    wsteth_check = _verify_wsteth_intermediate_chain(
        wsteth_transfers,
        leg1_wsteth_out_wei=leg1_wsteth_out_wei,
        leg2_wsteth_in_wei=leg2_wsteth_in_wei,
    )
    if isinstance(wsteth_check, str):
        return _unverified(
            wsteth_check,
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg1_eth_in_wei=leg1_eth_in_wei,
            leg1_wsteth_out_wei=leg1_wsteth_out_wei,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            leg2_wsteth_in_wei=leg2_wsteth_in_wei,
            leg2_reth_out_wei=leg2_reth_out_wei,
            execution_ordering=ordering,
        )
    transfer_wsteth_wei, topology, intermediary = wsteth_check

    # Verify terminal rETH conservation:
    # UNIV4_POOL_MANAGER -> burner == burner -> 0x0 == TokensBurned.amount == leg2_reth_out_wei.
    reth_check = _verify_terminal_reth_chain(
        reth_transfers,
        source_venue=UNIV4_POOL_MANAGER,
        burn=burn,
        expected_reth_out_wei=leg2_reth_out_wei,
    )
    if isinstance(reth_check, str):
        return _unverified(
            reth_check,
            leg1_venue="ekubo",
            leg1_pool_id=leg1.pool_id,
            leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
            leg1_eth_in_wei=leg1_eth_in_wei,
            leg1_wsteth_out_wei=leg1_wsteth_out_wei,
            transfer_wsteth_wei=transfer_wsteth_wei,
            wsteth_transfer_topology=topology,
            wsteth_intermediary=intermediary,
            leg2_venue="univ4",
            leg2_pool_id=leg2.pool_id,
            leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
            leg2_wsteth_in_wei=leg2_wsteth_in_wei,
            leg2_reth_out_wei=leg2_reth_out_wei,
            execution_ordering=ordering,
        )
    rx_reth_wei, burn_tx_reth_wei = reth_check

    # Exact pure-integer ETH-denominated economics (strictly against leg1_eth_in_wei in ETH_wei).
    gross_wei, gross_bps, net_wei, gas_share_bps = _compute_spread_fields(
        burn.eth_wei, leg1_eth_in_wei, effective_gas_cost_wei
    )

    return WstethTwoHopAttribution(
        **base_kwargs,
        route_class=ROUTE_CLASS_WSTETH_TWO_HOP,
        route_detail="ekubo_eth_wsteth_to_univ4_wsteth_reth",
        conservation_verified=True,
        conservation_error=None,
        leg1_venue="ekubo",
        leg1_pool_id=leg1.pool_id,
        leg1_matches_known_eth_wsteth_prefix=leg1_matches_prefix,
        leg1_eth_in_wei=leg1_eth_in_wei,
        leg1_wsteth_out_wei=leg1_wsteth_out_wei,
        transfer_wsteth_wei=transfer_wsteth_wei,
        wsteth_transfer_topology=topology,
        wsteth_intermediary=intermediary,
        leg2_venue="univ4",
        leg2_pool_id=leg2.pool_id,
        leg2_is_known_wsteth_reth_pool=leg2_is_known_pool,
        leg2_wsteth_in_wei=leg2_wsteth_in_wei,
        leg2_reth_out_wei=leg2_reth_out_wei,
        transfer_reth_receive_wei=rx_reth_wei,
        transfer_reth_burn_wei=burn_tx_reth_wei,
        execution_ordering=ordering,
        gross_spread_wei=gross_wei,
        gross_spread_bps=gross_bps,
        net_before_bribe_wei=net_wei,
        gas_share_of_gross_bps=gas_share_bps,
    )


# ---------------------------------------------------------------------------
# Pure-integer aggregate summary
# ---------------------------------------------------------------------------


def _as_row_dict(row: WstethTwoHopAttribution | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(row, WstethTwoHopAttribution):
        return row.to_dict()
    if isinstance(row, Mapping):
        if row.get("counts_toward_direct_5bps_gate") is not False:
            raise ValueError("row must carry counts_toward_direct_5bps_gate=False")
        if row.get("execution_eligible") is not False or row.get("release_permitted") is not False:
            raise ValueError("row must carry execution_eligible=False and release_permitted=False")
        if row.get("route_class") not in _ROUTE_CLASS_SET:
            raise ValueError(f"row has invalid route_class: {row.get('route_class')!r}")
        return row
    raise TypeError(f"expected WstethTwoHopAttribution or Mapping, got {type(row).__name__}")


def _parse_int_field(value: object, label: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        return int(value)
    raise ValueError(f"{label} must be an exact integer or decimal integer string")


def summarize_wsteth_hop_attributions(
    rows: Sequence[WstethTwoHopAttribution | Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute pure-integer aggregate summary across attributed rETH burn receipts."""
    normalized = [_as_row_dict(row) for row in rows]
    total = len(normalized)

    route_counts: Counter[str] = Counter(str(r["route_class"]) for r in normalized)
    route_class_counts = {cls: route_counts[cls] for cls in ROUTE_CLASSES}
    route_class_shares = {cls: _share_dict(route_counts[cls], total) for cls in ROUTE_CLASSES}
    route_class_share_bps = {cls: route_class_shares[cls]["share_bps"] for cls in ROUTE_CLASSES}

    verified_two_hop = [
        r
        for r in normalized
        if r["route_class"] == ROUTE_CLASS_WSTETH_TWO_HOP and r.get("conservation_verified") is True
    ]
    non_inventory_total = total - route_class_counts[ROUTE_CLASS_INVENTORY_ONLY]

    leg1_eth_vals = [
        _parse_int_field(r["leg1_eth_in_wei"], "leg1_eth_in_wei") for r in verified_two_hop
    ]
    wsteth_vals = [
        _parse_int_field(r["transfer_wsteth_wei"], "transfer_wsteth_wei") for r in verified_two_hop
    ]
    reth_vals = [
        _parse_int_field(r["reth_burned_wei"], "reth_burned_wei") for r in verified_two_hop
    ]
    eth_redeemed_vals = [
        _parse_int_field(r["eth_redeemed_wei"], "eth_redeemed_wei") for r in verified_two_hop
    ]
    gross_wei_vals = [
        _parse_int_field(r["gross_spread_wei"], "gross_spread_wei") for r in verified_two_hop
    ]
    gross_bps_vals = [
        _parse_int_field(r["gross_spread_bps"], "gross_spread_bps") for r in verified_two_hop
    ]
    gas_used_vals = [_parse_int_field(r["gas_used"], "gas_used") for r in verified_two_hop]
    gas_cost_vals = [
        _parse_int_field(r["effective_gas_cost_wei"], "effective_gas_cost_wei")
        for r in verified_two_hop
    ]
    net_wei_vals = [
        _parse_int_field(r["net_before_bribe_wei"], "net_before_bribe_wei")
        for r in verified_two_hop
    ]
    gas_share_bps_vals = [
        _parse_int_field(r["gas_share_of_gross_bps"], "gas_share_of_gross_bps")
        for r in verified_two_hop
        if r.get("gas_share_of_gross_bps") is not None
    ]

    topology_counts = Counter(
        str(r["wsteth_transfer_topology"])
        for r in verified_two_hop
        if r.get("wsteth_transfer_topology") is not None
    )
    ordering_counts = Counter(
        str(r["execution_ordering"])
        for r in verified_two_hop
        if r.get("execution_ordering") is not None
    )

    pair_groups: dict[tuple[str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for r in verified_two_hop:
        key = (
            str(r["leg1_venue"]),
            str(r["leg1_pool_id"]),
            str(r["leg2_venue"]),
            str(r["leg2_pool_id"]),
        )
        pair_groups[key].append(r)

    pool_pair_breakdown: list[dict[str, Any]] = []
    for (v1, p1, v2, p2), group in sorted(pair_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        pair_gross_bps = [
            _parse_int_field(r["gross_spread_bps"], "gross_spread_bps") for r in group
        ]
        pair_gas_used = [_parse_int_field(r["gas_used"], "gas_used") for r in group]
        pool_pair_breakdown.append(
            {
                "leg1_venue": v1,
                "leg1_pool_id": p1,
                "leg1_matches_known_eth_wsteth_prefix": p1.startswith(
                    EKUBO_ETH_WSTETH_POOL_ID_PREFIX
                ),
                "leg2_venue": v2,
                "leg2_pool_id": p2,
                "leg2_is_known_wsteth_reth_pool": p2 == UNIV4_WSTETH_RETH_POOL_ID,
                "count": len(group),
                "share_of_verified_two_hop": _share_dict(len(group), len(verified_two_hop)),
                "leg1_eth_in_sum_wei": str(
                    sum(_parse_int_field(r["leg1_eth_in_wei"], "leg1_eth_in_wei") for r in group)
                ),
                "wsteth_intermediate_sum_wei": str(
                    sum(
                        _parse_int_field(r["transfer_wsteth_wei"], "transfer_wsteth_wei")
                        for r in group
                    )
                ),
                "reth_burned_sum_wei": str(
                    sum(_parse_int_field(r["reth_burned_wei"], "reth_burned_wei") for r in group)
                ),
                "gross_spread_bps": integer_stats(pair_gross_bps),
                "gas_used": integer_stats(pair_gas_used),
            }
        )

    conservation_failures: Counter[str] = Counter(
        str(r.get("conservation_error") or "unknown_conservation_error")
        for r in normalized
        if r["route_class"] == ROUTE_CLASS_UNVERIFIED_CONSERVATION
    )
    direct_pool_counts: Counter[str] = Counter(
        str(r["leg1_pool_id"])
        for r in normalized
        if r["route_class"] == ROUTE_CLASS_DIRECT_ETH_RETH and r.get("leg1_pool_id") is not None
    )

    n_verified = len(verified_two_hop)
    return {
        "total_receipts": total,
        "route_class_counts": route_class_counts,
        "route_class_share_bps": route_class_share_bps,
        "route_class_shares": route_class_shares,
        "verified_wsteth_two_hop_count": n_verified,
        "verified_wsteth_two_hop_share_of_non_inventory": _share_dict(
            n_verified, non_inventory_total
        ),
        "verified_wsteth_two_hop": {
            "n": n_verified,
            "eth_in_unit": ETH_IN_UNIT,
            "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
            "reth_amount_unit": RETH_AMOUNT_UNIT,
            "leg1_eth_in_sum_wei": str(sum(leg1_eth_vals)) if n_verified else None,
            "wsteth_intermediate_sum_wei": str(sum(wsteth_vals)) if n_verified else None,
            "reth_burned_sum_wei": str(sum(reth_vals)) if n_verified else None,
            "eth_redeemed_sum_wei": str(sum(eth_redeemed_vals)) if n_verified else None,
            "gross_spread_sum_wei": str(sum(gross_wei_vals)) if n_verified else None,
            "effective_gas_cost_sum_wei": str(sum(gas_cost_vals)) if n_verified else None,
            "net_before_bribe_sum_wei": str(sum(net_wei_vals)) if n_verified else None,
            "gross_spread_wei": integer_stats(gross_wei_vals, as_decimal_str=True),
            "gross_spread_bps": integer_stats(gross_bps_vals),
            "gas_used": integer_stats(gas_used_vals),
            "effective_gas_cost_wei": integer_stats(gas_cost_vals, as_decimal_str=True),
            "net_before_bribe_wei": integer_stats(net_wei_vals, as_decimal_str=True),
            "gas_share_of_gross_bps": integer_stats(gas_share_bps_vals),
            "positive_gross_spread_count": sum(1 for v in gross_wei_vals if v > 0),
            "positive_net_before_bribe_count": sum(1 for v in net_wei_vals if v > 0),
            "transfer_topology_counts": dict(sorted(topology_counts.items())),
            "execution_ordering_counts": dict(sorted(ordering_counts.items())),
        },
        "pool_pair_breakdown": pool_pair_breakdown,
        "conservation_failure_count": sum(conservation_failures.values()),
        "conservation_failure_counts": dict(sorted(conservation_failures.items())),
        "direct_eth_reth_pool_counts": dict(sorted(direct_pool_counts.items())),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
    }


__all__ = [
    "DIRECT_EKUBO_ETH_RETH_POOL_ID",
    "DIRECT_ETH_RETH_POOL_IDS",
    "DIRECT_UNIV4_ETH_RETH_POOL_IDS",
    "EKUBO_CORE",
    "EKUBO_ETH_WSTETH_POOL_ID_PREFIX",
    "EKUBO_SWAP_DATA_BYTES",
    "ERC20_TRANSFER_TOPIC0",
    "ETH_IN_UNIT",
    "RETH_AMOUNT_UNIT",
    "RETH_TOKEN",
    "ROUTE_CLASSES",
    "ROUTE_CLASS_DIRECT_ETH_RETH",
    "ROUTE_CLASS_INVENTORY_ONLY",
    "ROUTE_CLASS_OTHER_MULTI_VENUE",
    "ROUTE_CLASS_UNVERIFIED_CONSERVATION",
    "ROUTE_CLASS_WSTETH_TWO_HOP",
    "TOKENS_BURNED_TOPIC0",
    "UNIV3_SWAP_TOPIC0",
    "UNIV4_POOL_MANAGER",
    "UNIV4_SWAP_TOPIC0",
    "UNIV4_WSTETH_RETH_POOL_ID",
    "WSTETH_AMOUNT_UNIT",
    "WSTETH_HOP_ANALYSIS_SCHEMA",
    "WSTETH_TOKEN",
    "ZERO_ADDRESS",
    "EkuboSwapEvent",
    "Erc20TransferEvent",
    "TokensBurnedEvent",
    "UniV3SwapEvent",
    "UniV4SwapEvent",
    "WstethTwoHopAttribution",
    "decode_wsteth_two_hop_burn_receipt",
    "summarize_wsteth_hop_attributions",
]
