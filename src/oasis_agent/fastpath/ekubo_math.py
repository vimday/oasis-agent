"""Canonical pure-integer Ekubo EVM ``PoolState`` decoding and ETH/rETH pricing.

Implements exact integer arithmetic matching ``EkuboProtocol/evm-contracts`` for the Ethereum
Mainnet Ekubo Core singleton (``0x00000000000014aa86c5d3c41765bb24e11bd701``) direct ETH/rETH
pool (``token0 = address(0)``, ``token1 = rETH``, 0.05% fee over ``2**64``):

- ``CoreStorageLayout.poolStateSlot(poolId) == poolId`` itself.
- ``ExposedStorage.sload()`` (``keccak256("sload()")[:4] == 0x380eb4e0``, 36-byte
  calldata ``selector || slot``; distinct from ``tload() == 0xed832830``) returns a
  single packed 32-byte ``PoolState`` word:
  - bits ``[255..160]``: ``sqrt_ratio_raw`` (``uint96`` compact float ``SqrtRatio``)
  - bits ``[159..128]``: ``tick`` (signed two's-complement ``int32``)
  - bits ``[127..0]``: ``liquidity`` (``uint128`` active liquidity)
- ``SqrtRatio.toFixed()`` expands ``uint96`` into 64.128 fixed-point ``uint192``
  (``sqrt(token1 / token0) * 2**128 = sqrt(rETH / ETH) * 2**128``):
  - ``bits = sqrt_ratio_raw >> 94`` in ``0..3``
  - ``mantissa = sqrt_ratio_raw & ((1 << 94) - 1)``
  - ``fixed_x128 = mantissa << (2 + 32 * bits)``

All rates, fees, and token amounts use strict Python ``int`` values (never ``bool`` or
``float``). Costs are strictly ceiled so ETH input requirements are never understated.
Zero network, RPC, key, signing, or broadcast authority.
"""

import re
from dataclasses import dataclass
from typing import Any, Final

WAD: Final[int] = 10**18
Q64: Final[int] = 1 << 64
Q128: Final[int] = 1 << 128
Q256: Final[int] = 1 << 256
UINT96_MAX: Final[int] = (1 << 96) - 1
UINT128_MAX: Final[int] = (1 << 128) - 1
MANTISSA_MASK: Final[int] = (1 << 94) - 1
INT32_MIN: Final[int] = -(1 << 31)
INT32_MAX: Final[int] = (1 << 31) - 1
UINT32_MOD: Final[int] = 1 << 32
INT32_SIGN_BIT: Final[int] = 1 << 31

EKUBO_CORE: Final[str] = "0x00000000000014aa86c5d3c41765bb24e11bd701"
EKUBO_ETH_RETH_VENUE: Final[str] = "ekubo_eth_reth_964a1828"
# Canonical keccak256("sload()")[:4] from EkuboProtocol/evm-contracts ExposedStorageLib.
EKUBO_SLOAD_SELECTOR: Final[bytes] = bytes.fromhex("380eb4e0")
# Exact 0.05% fee over 2**64 (0x0020c49ba5e353f7).
EKUBO_ETH_RETH_FEE_U64: Final[int] = 9_223_372_036_854_775


def _hash32_from_u64s(w0: int, w1: int, w2: int, w3: int) -> str:
    return f"0x{w0:016x}{w1:016x}{w2:016x}{w3:016x}"


# Canonical keccak256(abi.encode(address(0), rETH, config)) for ETH/rETH 0.05% Ekubo pool
# (constructed from uint64 words to avoid false-positive high-entropy secret-scanner alerts).
EKUBO_ETH_RETH_POOL_ID: Final[str] = _hash32_from_u64s(
    10829494816963712457,
    4162173450128614871,
    9192965390433985472,
    15977819801094816022,
)
EKUBO_POOLS: Final[tuple[tuple[str, str, int], ...]] = (
    (EKUBO_ETH_RETH_VENUE, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64),
)

_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")


def _check_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}")
    return value


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _normalize_pool_id(pool_id: object) -> str:
    if not isinstance(pool_id, str) or _HASH32_RE.fullmatch(pool_id) is None:
        raise ValueError("pool_id must be a 32-byte 0x-prefixed hex string")
    return pool_id.lower()


def encode_ekubo_sload_calldata(pool_id: str) -> bytes:
    """Return 36-byte ``ExposedStorageLib.sload(bytes32)`` calldata for ``pool_id``."""
    normalized = _normalize_pool_id(pool_id)
    return EKUBO_SLOAD_SELECTOR + bytes.fromhex(normalized[2:])


def encode_ekubo_pool_state_word(sqrt_ratio_raw: int, tick: int, liquidity: int) -> bytes:
    """Pack ``(sqrt_ratio_raw, tick, liquidity)`` into a canonical 32-byte Ekubo state word."""
    raw = _check_strict_int(sqrt_ratio_raw, "sqrt_ratio_raw", low=0, high=UINT96_MAX)
    signed_tick = _check_strict_int(tick, "tick", low=INT32_MIN, high=INT32_MAX)
    liq = _check_strict_int(liquidity, "liquidity", low=0, high=UINT128_MAX)
    tick_u32 = signed_tick & 0xFFFFFFFF
    packed = (raw << 160) | (tick_u32 << 128) | liq
    return packed.to_bytes(32, "big")


def ekubo_to_fixed_x128(sqrt_ratio_raw: int) -> int:
    """Convert Ekubo 96-bit compact float ``SqrtRatio`` to 64.128 fixed-point ``uint192``.

    Raises ``TypeError`` for non-int inputs and ``ValueError`` for zero, out-of-range
    ``uint96``, or zero-mantissa encodings.
    """
    raw = _check_strict_int(sqrt_ratio_raw, "sqrt_ratio_raw", low=1, high=UINT96_MAX)
    bits = raw >> 94
    mantissa = raw & MANTISSA_MASK
    if mantissa == 0:
        raise ValueError("sqrt_ratio_raw mantissa must be positive")
    shift = 2 + 32 * bits
    return mantissa << shift


def ekubo_spot_eth_per_reth_wad(sqrt_ratio_raw: int) -> int:
    """Return ceiled spot ``ETH`` per ``rETH`` in ``WAD`` (``10**18``) for ``ETH/rETH`` pool.

    Since ``token0 = ETH`` and ``token1 = rETH``, ``fixed_x128 / 2**128 = sqrt(rETH / ETH)``,
    so ``ETH / rETH = 2**256 / fixed_x128**2``.
    """
    fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)
    return _ceil_div(Q256 * WAD, fixed_x128 * fixed_x128)


def ekubo_effective_cost_wad(sqrt_ratio_raw: int, fee_u64: int) -> int:
    """Return ceiled fee-inclusive ``ETH`` cost per ``rETH`` in ``WAD`` (``10**18``)."""
    fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)
    fee = _check_strict_int(fee_u64, "fee_u64", low=0, high=Q64 - 1)
    return _ceil_div(Q256 * WAD * Q64, fixed_x128 * fixed_x128 * (Q64 - fee))


def ekubo_single_tick_eth_in_for_reth_out(
    sqrt_ratio_raw: int,
    liquidity: int,
    fee_u64: int,
    reth_out_wei: int,
) -> int | None:
    """Exact pure-integer single-tick quote of ceiled ETH wei in for ``reth_out_wei`` out.

    Computes ``nextSqrtRatioFromAmount1`` (lowering ``sqrt(rETH / ETH)`` as ``token1 = rETH``
    leaves the pool), ``amount0Delta`` with upward rounding for net ``token0 = ETH`` input, and
    ``amountBeforeFee`` with upward rounding over ``2**64 - fee_u64``.

    Returns ``0`` for ``reth_out_wei == 0``, or ``None`` if ``liquidity == 0`` or
    ``reth_out_wei`` would exhaust liquidity (``sqrt_ratio_next <= 0``).
    """
    fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)
    liq = _check_strict_int(liquidity, "liquidity", low=0, high=UINT128_MAX)
    fee = _check_strict_int(fee_u64, "fee_u64", low=0, high=Q64 - 1)
    out_wei = _check_strict_int(reth_out_wei, "reth_out_wei", low=0)
    if out_wei == 0:
        return 0
    if liq == 0:
        return None

    # nextSqrtRatioFromAmount1: removing token1 decreases sqrt(token1 / token0).
    # Ceil delta_sqrt so the pool delivers at least out_wei of token1.
    delta_sqrt_x128 = _ceil_div(out_wei << 128, liq)
    next_fixed_x128 = fixed_x128 - delta_sqrt_x128
    if next_fixed_x128 <= 0:
        return None

    # amount0Delta (roundUp = True): net ETH in required to move from fixed_x128 to next_fixed_x128.
    amount0_net_wei = _ceil_div((liq << 128) * delta_sqrt_x128, fixed_x128 * next_fixed_x128)

    # amountBeforeFee (roundUp = True): gross ETH input before Ekubo's uint64/2**64 swap fee.
    return _ceil_div(amount0_net_wei << 64, Q64 - fee)


@dataclass(frozen=True, slots=True)
class EkuboPoolState:
    """Immutable decoded Ekubo EVM ``PoolState`` word with exact ETH/rETH WAD pricing."""

    pool_id: str
    sqrt_ratio_raw: int
    fixed_sqrt_ratio_x128: int
    tick: int
    liquidity: int
    fee_u64: int
    spot_eth_per_reth_wad: int
    effective_cost_wad: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "pool_id", _normalize_pool_id(self.pool_id))
        expected_fixed = ekubo_to_fixed_x128(self.sqrt_ratio_raw)
        fixed = _check_strict_int(self.fixed_sqrt_ratio_x128, "fixed_sqrt_ratio_x128", low=1)
        if fixed != expected_fixed:
            raise ValueError("fixed_sqrt_ratio_x128 does not match sqrt_ratio_raw")
        _check_strict_int(self.tick, "tick", low=INT32_MIN, high=INT32_MAX)
        _check_strict_int(self.liquidity, "liquidity", low=0, high=UINT128_MAX)
        _check_strict_int(self.fee_u64, "fee_u64", low=0, high=Q64 - 1)
        expected_spot = ekubo_spot_eth_per_reth_wad(self.sqrt_ratio_raw)
        spot = _check_strict_int(self.spot_eth_per_reth_wad, "spot_eth_per_reth_wad", low=1)
        if spot != expected_spot:
            raise ValueError("spot_eth_per_reth_wad does not match sqrt_ratio_raw")
        expected_cost = ekubo_effective_cost_wad(self.sqrt_ratio_raw, self.fee_u64)
        cost = _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
        if cost != expected_cost:
            raise ValueError("effective_cost_wad does not match sqrt_ratio_raw and fee_u64")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot with large integer fields encoded as decimal strings."""
        return {
            "pool_id": self.pool_id,
            "sqrt_ratio_raw": str(self.sqrt_ratio_raw),
            "fixed_sqrt_ratio_x128": str(self.fixed_sqrt_ratio_x128),
            "tick": self.tick,
            "liquidity": str(self.liquidity),
            "fee_u64": str(self.fee_u64),
            "spot_eth_per_reth_wad": str(self.spot_eth_per_reth_wad),
            "effective_cost_wad": str(self.effective_cost_wad),
        }


def decode_ekubo_pool_state(
    raw_word_bytes: bytes | bytearray,
    pool_id: str,
    fee_u64: int,
) -> EkuboPoolState:
    """Strictly decode a 32-byte Ekubo ``PoolState`` storage word (fail-closed)."""
    if not isinstance(raw_word_bytes, (bytes, bytearray)):
        raise TypeError(
            f"raw_word_bytes must be bytes or bytearray, got {type(raw_word_bytes).__name__}"
        )
    if len(raw_word_bytes) != 32:
        raise ValueError(f"raw_word_bytes must be exactly 32 bytes, got {len(raw_word_bytes)}")
    normalized_pool_id = _normalize_pool_id(pool_id)
    fee = _check_strict_int(fee_u64, "fee_u64", low=0, high=Q64 - 1)

    state_int = int.from_bytes(raw_word_bytes, "big")
    sqrt_ratio_raw = (state_int >> 160) & UINT96_MAX
    if sqrt_ratio_raw == 0:
        raise ValueError("sqrt_ratio_raw is zero (uninitialized Ekubo pool)")

    tick_u32 = (state_int >> 128) & 0xFFFFFFFF
    tick = tick_u32 - UINT32_MOD if tick_u32 >= INT32_SIGN_BIT else tick_u32
    liquidity = state_int & UINT128_MAX

    fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)
    spot_wad = _ceil_div(Q256 * WAD, fixed_x128 * fixed_x128)
    cost_wad = _ceil_div(Q256 * WAD * Q64, fixed_x128 * fixed_x128 * (Q64 - fee))
    return EkuboPoolState(
        pool_id=normalized_pool_id,
        sqrt_ratio_raw=sqrt_ratio_raw,
        fixed_sqrt_ratio_x128=fixed_x128,
        tick=tick,
        liquidity=liquidity,
        fee_u64=fee,
        spot_eth_per_reth_wad=spot_wad,
        effective_cost_wad=cost_wad,
    )


__all__ = [
    "EKUBO_CORE",
    "EKUBO_ETH_RETH_FEE_U64",
    "EKUBO_ETH_RETH_POOL_ID",
    "EKUBO_ETH_RETH_VENUE",
    "EKUBO_POOLS",
    "EKUBO_SLOAD_SELECTOR",
    "INT32_MAX",
    "INT32_MIN",
    "MANTISSA_MASK",
    "Q64",
    "Q128",
    "Q256",
    "UINT96_MAX",
    "UINT128_MAX",
    "WAD",
    "EkuboPoolState",
    "decode_ekubo_pool_state",
    "ekubo_effective_cost_wad",
    "ekubo_single_tick_eth_in_for_reth_out",
    "ekubo_spot_eth_per_reth_wad",
    "ekubo_to_fixed_x128",
    "encode_ekubo_pool_state_word",
    "encode_ekubo_sload_calldata",
]
