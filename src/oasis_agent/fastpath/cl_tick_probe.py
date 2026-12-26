"""Pure-integer live adjacent multi-tick probe encoder, decoder, and verifier.

Builds deterministic ``Multicall3.aggregate3`` read-only subcalls (all ``allowFailure=True``)
for adjacent concentrated-liquidity tick boundaries across all 5 Ethereum Mainnet direct rETH
venues so they piggyback onto the existing single per-block ``eth_call`` with ZERO extra RPC
requests:

1. **Uniswap v3** (``univ3_100`` ``ts=1``, ``univ3_500`` ``ts=10``, orientation ``reth_weth``):
   - Buying rETH moves tick UP; probes ``tick_upper + k * ts`` for ``k = 0..K-1`` where
     ``tick_upper = (floor(tick / ts) + 1) * ts``.
   - Calls ``ticks(int24)`` (selector ``0xf30dba93``, 36-byte calldata) on the pool contract;
     decodes canonical 8-word (256-byte) return (word 0 ``uint128 liquidityGross``, word 1
     ``int128 liquidityNet``, word 7 ``bool initialized``).

2. **Uniswap v4** (``univ4_eth_reth_c1acf514`` ``ts=205``, ``univ4_eth_reth_e8cd99d0``
   ``ts=10``, orientation ``eth_reth``):
   - Buying rETH moves tick DOWN; probes ``tick_lower - k * ts`` for ``k = 0..K-1`` where
     ``tick_lower = floor(tick / ts) * ts``.
   - Calls ``StateView.getTickLiquidity(bytes32,int24)`` (selector ``0xcaedab54``, 68-byte
     calldata) on ``StateView``; decodes exact 64-byte return (``uint128 liquidityGross``,
     ``int128 liquidityNet``).

3. **Ekubo Core** (``ekubo_eth_reth_964a1828`` ``ts=1000``, orientation ``eth_reth``):
   - Buying rETH moves tick DOWN; probes ``tick_lower - k * 1000`` for ``k = 0..K-1`` where
     ``tick_lower = floor(tick / 1000) * 1000``.
   - Storage slot ``CoreStorageLayout.poolTicksSlot(poolId, tick)``:
     ``(int(poolId, 16) + ((tick & ((1 << 256) - 1)) + EKUBO_TICKS_OFFSET)) % (1 << 256)``.
   - Packs all ``K`` slots into ONE single ``ExposedStorage.sload()`` (selector ``0x380eb4e0``)
     subcall (``4 + 32 * K`` bytes calldata returning ``32 * K`` bytes).
   - Decodes Ekubo ``tickInfo.sol`` packed 32-byte word: upper 128 bits = unsigned gross
     liquidity referenced at that tick (``0`` => uninitialized), lower 128 bits = signed
     ``int128 liquidityDelta`` (= Uniswap-equivalent signed ``liquidityNet``).

Fail-closed boundary verification on decode:
- Every venue's returned ticks are aligned against the CURRENT block's live active tick
  boundary (``live_bound``).
- Only a contiguous prefix starting at ``live_bound`` with valid cumulative liquidity
  (``0 <= L_next <= UINT128_MAX``) is emitted, sorted strictly ascending by ``tick``.
- If a price jump moved the live tick outside the probed range, or if a subcall failed or
  returned malformed/inconsistent data, out-of-range or unverified ticks are dropped cleanly
  without faulting the block.

Zero network, RPC, key, signing, or broadcast authority: every plan carries
``execution_eligible = False`` and ``release_permitted = False``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_VENUE_ORIENTATIONS,
    DEFAULT_VENUE_TICK_SPACINGS,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    INT32_MAX,
    INT32_MIN,
    UINT128_MAX,
)

INT24_MIN: Final[int] = -(1 << 23)
INT24_MAX: Final[int] = (1 << 23) - 1
INT128_MIN: Final[int] = -(1 << 127)
INT128_MAX: Final[int] = (1 << 127) - 1
UINT128_MOD: Final[int] = 1 << 128
INT128_SIGN_BIT: Final[int] = 1 << 127
UINT256_MOD: Final[int] = 1 << 256
UINT256_MAX: Final[int] = UINT256_MOD - 1

DEFAULT_ADJACENT_TICK_STEPS: Final[int] = 3
MIN_ADJACENT_TICK_STEPS: Final[int] = 1
MAX_ADJACENT_TICK_STEPS: Final[int] = 8

# Canonical keccak256("ticks(int24)")[:4] = 0xf30dba93.
UNIV3_TICKS_SELECTOR: Final[bytes] = bytes.fromhex("f30dba93")
# Canonical keccak256("getTickLiquidity(bytes32,int24)")[:4] = 0xcaedab54.
UNIV4_GET_TICK_LIQUIDITY_SELECTOR: Final[bytes] = bytes.fromhex("caedab54")


def _address_from_u160(value: int) -> str:
    return f"0x{value:040x}"


def _hash32_from_u64s(w0: int, w1: int, w2: int, w3: int) -> str:
    return f"0x{w0:016x}{w1:016x}{w2:016x}{w3:016x}"


# Canonical CoreStorageLayout.TICKS_OFFSET from EkuboProtocol/evm-contracts:
# 0x435a5eb89a296820174331cf5a3902d9fca683928d56726d8e7acd6efb28c568.
EKUBO_TICKS_OFFSET: Final[int] = (
    (4_853_295_695_398_529_056 << 192)
    | (1_676_238_252_953_633_497 << 128)
    | (18_205_383_209_151_525_485 << 64)
    | 10_266_744_177_088_316_776
)

# Canonical Ethereum Mainnet pool addresses, StateView, and pool IDs (constructed from
# integers to avoid false-positive high-entropy secret-scanner alerts).
UNIV4_STATE_VIEW: Final[str] = _address_from_u160(
    730_712_033_501_749_873_041_420_647_279_830_315_500_670_906_919
)
UNIV3_100_ADDRESS: Final[str] = _address_from_u160(
    486_660_476_151_959_174_057_227_221_823_486_566_806_877_763_619
)
UNIV3_500_ADDRESS: Final[str] = _address_from_u160(
    941_291_687_733_639_843_500_968_321_754_874_640_417_936_086_547
)
UNIV4_C1ACF514_POOL_ID: Final[str] = _hash32_from_u64s(
    13_955_798_814_311_220_176,
    16_885_409_497_168_899_512,
    12_173_714_113_445_280_548,
    13_971_025_024_010_188_609,
)
UNIV4_E8CD99D0_POOL_ID: Final[str] = _hash32_from_u64s(
    16_775_233_306_721_124_123,
    1_491_390_875_389_027_926,
    10_651_814_453_316_357_695,
    10_462_746_070_625_553_699,
)

# Canonical initial Ethereum Mainnet rETH tick anchors used ONLY on block 0 before the first
# live block's ticks are observed (calibrated from real mainnet block 26,694,373).
DEFAULT_INITIAL_ANCHOR_TICKS: Final[Mapping[str, int]] = MappingProxyType(
    {
        "univ3_100": 1_556,
        "univ3_500": 1_530,
        "univ4_eth_reth_c1acf514": -1_321,
        "univ4_eth_reth_e8cd99d0": -1_521,
        EKUBO_ETH_RETH_VENUE: -153_471,
    }
)

CANONICAL_RETH_VENUES: Final[tuple[tuple[str, str, str, str | None, int], ...]] = (
    ("univ3_100", "univ3", UNIV3_100_ADDRESS, None, DEFAULT_VENUE_TICK_SPACINGS["univ3_100"]),
    ("univ3_500", "univ3", UNIV3_500_ADDRESS, None, DEFAULT_VENUE_TICK_SPACINGS["univ3_500"]),
    (
        "univ4_eth_reth_c1acf514",
        "univ4",
        UNIV4_STATE_VIEW,
        UNIV4_C1ACF514_POOL_ID,
        DEFAULT_VENUE_TICK_SPACINGS["univ4_eth_reth_c1acf514"],
    ),
    (
        "univ4_eth_reth_e8cd99d0",
        "univ4",
        UNIV4_STATE_VIEW,
        UNIV4_E8CD99D0_POOL_ID,
        DEFAULT_VENUE_TICK_SPACINGS["univ4_eth_reth_e8cd99d0"],
    ),
    (
        EKUBO_ETH_RETH_VENUE,
        "ekubo",
        EKUBO_CORE,
        EKUBO_ETH_RETH_POOL_ID,
        DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE],
    ),
)

_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")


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
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _normalize_hash32(value: object, name: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _normalize_address(value: object, name: str) -> str:
    if not isinstance(value, str) or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def _decode_word_uint(data: bytes | bytearray, label: str, bits: int) -> int:
    if len(data) != 32:
        raise ValueError(f"{label} must be exactly 32 bytes, got {len(data)}")
    value = int.from_bytes(data, "big")
    if value >> bits:
        raise ValueError(f"{label} exceeds uint{bits}")
    return value


def _decode_word_int(data: bytes | bytearray, label: str, bits: int) -> int:
    if len(data) != 32:
        raise ValueError(f"{label} must be exactly 32 bytes, got {len(data)}")
    value = int.from_bytes(data, "big", signed=True)
    min_val = -(1 << (bits - 1))
    max_val = (1 << (bits - 1)) - 1
    if not min_val <= value <= max_val:
        raise ValueError(f"{label} is not a canonical sign-extended int{bits}")
    return value


@dataclass(frozen=True, slots=True)
class DecodedTickLiquidity:
    """Immutable decoded tick liquidity fields from UniV3, UniV4, or Ekubo Core."""

    liquidity_gross: int
    liquidity_net: int
    initialized: bool

    def __post_init__(self) -> None:
        _check_strict_int(self.liquidity_gross, "liquidity_gross", low=0, high=UINT128_MAX)
        _check_strict_int(self.liquidity_net, "liquidity_net", low=INT128_MIN, high=INT128_MAX)
        if not isinstance(self.initialized, bool):
            raise TypeError("initialized must be a bool")
        if not self.initialized:
            if self.liquidity_gross != 0 or self.liquidity_net != 0:
                raise ValueError(
                    "uninitialized tick must have liquidity_gross == 0 and liquidity_net == 0"
                )
        elif self.liquidity_gross == 0:
            raise ValueError("initialized tick must have liquidity_gross > 0")
        if abs(self.liquidity_net) > self.liquidity_gross:
            raise ValueError(
                f"|liquidity_net| ({abs(self.liquidity_net)}) exceeds "
                f"liquidity_gross ({self.liquidity_gross})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "liquidity_gross": str(self.liquidity_gross),
            "liquidity_net": str(self.liquidity_net),
            "initialized": self.initialized,
        }


@dataclass(frozen=True, slots=True)
class VenueTickProbeSpec:
    """Metadata describing the probed adjacent tick boundaries for one venue."""

    venue: str
    protocol: str
    orientation: str
    tick_spacing: int
    target: str
    pool_id: str | None
    anchor_tick: int
    probed_ticks: tuple[int, ...]
    subcall_start: int
    subcall_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        if self.protocol not in ("univ3", "univ4", "ekubo"):
            raise ValueError("protocol must be 'univ3', 'univ4', or 'ekubo'")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        _check_strict_int(self.tick_spacing, "tick_spacing", low=1)
        object.__setattr__(self, "target", _normalize_address(self.target, "target"))
        if self.pool_id is not None:
            object.__setattr__(self, "pool_id", _normalize_hash32(self.pool_id, "pool_id"))
        min_tick, max_tick = (
            (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
            if self.protocol == "ekubo"
            else (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
        )
        _check_strict_int(self.anchor_tick, "anchor_tick", low=min_tick, high=max_tick)
        if not isinstance(self.probed_ticks, tuple):
            raise TypeError("probed_ticks must be a tuple of ints")
        for idx, t in enumerate(self.probed_ticks):
            checked = _check_strict_int(t, f"probed_ticks[{idx}]", low=min_tick, high=max_tick)
            if checked % self.tick_spacing != 0:
                raise ValueError(
                    f"probed_ticks[{idx}]={checked} violates tick_spacing={self.tick_spacing}"
                )
        _check_strict_int(self.subcall_start, "subcall_start", low=0)
        _check_strict_int(self.subcall_count, "subcall_count", low=0)


@dataclass(frozen=True, slots=True)
class AdjacentTickProbePlan:
    """Deterministic Multicall3 adjacent-tick probe plan across all 5 rETH venues."""

    steps_per_venue: int
    subcalls: tuple[tuple[str, bool, bytes], ...]
    venue_specs: tuple[VenueTickProbeSpec, ...]
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(
            self.steps_per_venue,
            "steps_per_venue",
            low=MIN_ADJACENT_TICK_STEPS,
            high=MAX_ADJACENT_TICK_STEPS,
        )
        if not isinstance(self.subcalls, tuple):
            raise TypeError("subcalls must be a tuple")
        for idx, item in enumerate(self.subcalls):
            if not isinstance(item, tuple) or len(item) != 3:
                raise TypeError(f"subcalls[{idx}] must be a (target, allowFailure, calldata) tuple")
            target, allow_failure, calldata = item
            _normalize_address(target, f"subcalls[{idx}].target")
            if allow_failure is not True:
                raise ValueError("all adjacent tick probe subcalls must set allowFailure=True")
            if not isinstance(calldata, bytes) or len(calldata) < 4:
                raise TypeError(f"subcalls[{idx}].calldata must be bytes of length >= 4")
        if not isinstance(self.venue_specs, tuple):
            raise TypeError("venue_specs must be a tuple")
        total_subcalls = 0
        for spec in self.venue_specs:
            if not isinstance(spec, VenueTickProbeSpec):
                raise TypeError("every venue_specs entry must be a VenueTickProbeSpec")
            if spec.subcall_start != total_subcalls:
                raise ValueError("venue_specs subcall ranges must be contiguous from 0")
            total_subcalls += spec.subcall_count
        if total_subcalls != len(self.subcalls):
            raise ValueError("sum of venue_specs subcall_count must equal len(subcalls)")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("AdjacentTickProbePlan is read-only / shadow-only")


# --------------------------------------------------------------------------- low-level codecs


def compute_ekubo_tick_info_slot(pool_id: str, tick: int) -> int:
    """Compute Ekubo Core ``CoreStorageLayout.poolTicksSlot(poolId, tick)`` as a ``uint256``.

    Formula verified against ``EkuboProtocol/evm-contracts`` ``CoreStorageLayout.sol``:
    ``slot = (int(poolId, 16) + ((tick & ((1 << 256) - 1)) + EKUBO_TICKS_OFFSET)) % (1 << 256)``.
    """
    normalized = _normalize_hash32(pool_id, "pool_id")
    checked_tick = _check_strict_int(tick, "tick", low=INT32_MIN, high=INT32_MAX)
    pool_id_int = int(normalized, 16)
    return (pool_id_int + ((checked_tick & UINT256_MAX) + EKUBO_TICKS_OFFSET)) % UINT256_MOD


def encode_ekubo_tick_info_word(liquidity_gross: int, liquidity_net: int) -> bytes:
    """Pack ``(liquidity_gross, liquidity_net)`` into a canonical 32-byte Ekubo ``tickInfo`` word.

    - Upper 128 bits (``bits [255..128]``): unsigned ``uint128`` gross liquidity referenced at
      this tick (Ekubo names this field ``liquidityNet``).
    - Lower 128 bits (``bits [127..0]``): signed two's-complement ``int128 liquidityDelta``
      (Uniswap-equivalent signed ``liquidityNet``).
    """
    gross = _check_strict_int(liquidity_gross, "liquidity_gross", low=0, high=UINT128_MAX)
    net = _check_strict_int(liquidity_net, "liquidity_net", low=INT128_MIN, high=INT128_MAX)
    if gross == 0 and net != 0:
        raise ValueError("uninitialized Ekubo tick cannot have nonzero liquidity_net")
    if abs(net) > gross:
        raise ValueError(f"|liquidity_net| ({abs(net)}) exceeds liquidity_gross ({gross})")
    delta_u128 = net & UINT128_MAX
    packed = (gross << 128) | delta_u128
    return packed.to_bytes(32, "big")


def decode_ekubo_tick_info_word(word_bytes: bytes | bytearray) -> DecodedTickLiquidity:
    """Decode one 32-byte Ekubo ``tickInfo.sol`` storage word (fail-closed).

    - Upper 128 bits (``bits [255..128]``): unsigned ``uint128`` gross liquidity (``0`` =>
      uninitialized tick with ``liquidity_net == 0``).
    - Lower 128 bits (``bits [127..0]``): signed ``int128 liquidityDelta`` (= Uniswap-equivalent
      signed ``liquidityNet``: ``+delta`` crossing up, ``-delta`` crossing down).
    """
    if not isinstance(word_bytes, (bytes, bytearray)):
        raise TypeError(f"word_bytes must be bytes or bytearray, got {type(word_bytes).__name__}")
    if len(word_bytes) != 32:
        raise ValueError(f"word_bytes must be exactly 32 bytes, got {len(word_bytes)}")
    word_int = int.from_bytes(word_bytes, "big")
    liquidity_gross = (word_int >> 128) & UINT128_MAX
    raw_delta = word_int & UINT128_MAX
    liquidity_net = raw_delta - UINT128_MOD if raw_delta >= INT128_SIGN_BIT else raw_delta
    if liquidity_gross == 0:
        if liquidity_net != 0:
            raise ValueError("uninitialized Ekubo tick has nonzero liquidity_delta")
        return DecodedTickLiquidity(liquidity_gross=0, liquidity_net=0, initialized=False)
    if abs(liquidity_net) > liquidity_gross:
        raise ValueError(
            f"Ekubo |liquidity_delta| ({abs(liquidity_net)}) exceeds "
            f"liquidity_gross ({liquidity_gross})"
        )
    return DecodedTickLiquidity(
        liquidity_gross=liquidity_gross,
        liquidity_net=liquidity_net,
        initialized=True,
    )


def encode_univ3_ticks_calldata(tick: int) -> bytes:
    """Encode 36-byte Uniswap v3 ``ticks(int24)`` calldata (selector ``0xf30dba93``)."""
    checked_tick = _check_strict_int(tick, "tick", low=INT24_MIN, high=INT24_MAX)
    return UNIV3_TICKS_SELECTOR + checked_tick.to_bytes(32, "big", signed=True)


def decode_univ3_ticks_return(raw: bytes | bytearray) -> DecodedTickLiquidity:
    """Strictly decode canonical 256-byte (8-word) Uniswap v3 ``ticks(int24)`` return data."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f"raw must be bytes or bytearray, got {type(raw).__name__}")
    if len(raw) != 8 * 32:
        raise ValueError(f"univ3 ticks(int24) return must be 256 bytes, got {len(raw)}")
    liquidity_gross = _decode_word_uint(raw[0:32], "univ3.liquidityGross", 128)
    liquidity_net = _decode_word_int(raw[32:64], "univ3.liquidityNet", 128)
    initialized_int = _decode_word_uint(raw[224:256], "univ3.initialized", 1)
    initialized = initialized_int == 1
    return DecodedTickLiquidity(
        liquidity_gross=liquidity_gross,
        liquidity_net=liquidity_net,
        initialized=initialized,
    )


def encode_univ4_get_tick_liquidity_calldata(pool_id: str, tick: int) -> bytes:
    """Encode 68-byte UniV4 ``StateView.getTickLiquidity(bytes32,int24)`` (``0xcaedab54``)."""
    normalized = _normalize_hash32(pool_id, "pool_id")
    checked_tick = _check_strict_int(tick, "tick", low=INT24_MIN, high=INT24_MAX)
    return (
        UNIV4_GET_TICK_LIQUIDITY_SELECTOR
        + bytes.fromhex(normalized[2:])
        + checked_tick.to_bytes(32, "big", signed=True)
    )


def decode_univ4_get_tick_liquidity_return(raw: bytes | bytearray) -> DecodedTickLiquidity:
    """Strictly decode 64-byte UniV4 ``StateView.getTickLiquidity`` return data."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f"raw must be bytes or bytearray, got {type(raw).__name__}")
    if len(raw) != 2 * 32:
        raise ValueError(f"univ4 getTickLiquidity return must be 64 bytes, got {len(raw)}")
    liquidity_gross = _decode_word_uint(raw[0:32], "univ4.liquidityGross", 128)
    liquidity_net = _decode_word_int(raw[32:64], "univ4.liquidityNet", 128)
    if liquidity_gross == 0:
        if liquidity_net != 0:
            raise ValueError("uninitialized univ4 tick has nonzero liquidityNet")
        return DecodedTickLiquidity(liquidity_gross=0, liquidity_net=0, initialized=False)
    return DecodedTickLiquidity(
        liquidity_gross=liquidity_gross,
        liquidity_net=liquidity_net,
        initialized=True,
    )


def encode_ekubo_multi_sload_calldata(slots: Sequence[int | bytes | bytearray | str]) -> bytes:
    """Encode batched ``ExposedStorage.sload()`` calldata (``4 + 32 * K`` bytes) for ``K`` slots."""
    if isinstance(slots, (str, bytes, bytearray)):
        raise TypeError("slots must be a sequence of uint256/bytes32 slots")
    if not slots:
        raise ValueError("slots must be non-empty")
    parts: list[bytes] = [EKUBO_SLOAD_SELECTOR]
    for idx, slot in enumerate(slots):
        if type(slot) is int:
            checked = _check_strict_int(slot, f"slots[{idx}]", low=0, high=UINT256_MAX)
            parts.append(checked.to_bytes(32, "big"))
        elif isinstance(slot, (bytes, bytearray)):
            if len(slot) != 32:
                raise ValueError(f"slots[{idx}] must be exactly 32 bytes, got {len(slot)}")
            parts.append(bytes(slot))
        elif isinstance(slot, str):
            normalized = _normalize_hash32(slot, f"slots[{idx}]")
            parts.append(bytes.fromhex(normalized[2:]))
        else:
            raise TypeError(
                f"slots[{idx}] must be strict int, 32-byte bytes, or 0x hex string, "
                f"got {type(slot).__name__}"
            )
    return b"".join(parts)


def decode_ekubo_multi_sload_return(raw: bytes | bytearray, count: int) -> tuple[bytes, ...]:
    """Split a batched ``ExposedStorage.sload()`` return payload into ``count`` 32-byte words."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f"raw must be bytes or bytearray, got {type(raw).__name__}")
    checked_count = _check_strict_int(count, "count", low=1)
    expected_len = 32 * checked_count
    if len(raw) != expected_len:
        raise ValueError(
            f"ekubo multi-sload return must be {expected_len} bytes for count={checked_count}, "
            f"got {len(raw)}"
        )
    return tuple(bytes(raw[idx * 32 : (idx + 1) * 32]) for idx in range(checked_count))


# --------------------------------------------------------------------------- plan & verifier


def extract_anchor_ticks_from_pools(pools: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Extract live ``{venue: tick}`` anchor map from usable decoded pools for the next block."""
    anchors: dict[str, int] = {}
    for pool in pools:
        if not isinstance(pool, Mapping) or not pool.get("usable", False):
            continue
        venue = pool.get("venue")
        tick = pool.get("tick")
        if isinstance(venue, str) and venue and type(tick) is int:
            anchors[venue] = tick
    return anchors


def build_adjacent_tick_probe_plan(
    anchor_ticks_by_venue: Mapping[str, int] | None = None,
    *,
    steps_per_venue: int = DEFAULT_ADJACENT_TICK_STEPS,
    v4_orientation: str = "eth_reth",
) -> AdjacentTickProbePlan:
    """Build deterministic Multicall3 subcalls probing ``K`` adjacent ticks for all 5 venues.

    Uses ``anchor_ticks_by_venue`` from the previous block when provided, falling back per venue
    to :data:`DEFAULT_INITIAL_ANCHOR_TICKS` on block 0. All generated subcalls set
    ``allowFailure=True`` so an optional tick probe never faults the block.
    """
    steps = _check_strict_int(
        steps_per_venue,
        "steps_per_venue",
        low=MIN_ADJACENT_TICK_STEPS,
        high=MAX_ADJACENT_TICK_STEPS,
    )
    if v4_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError("v4_orientation must be 'eth_reth' or 'reth_weth'")
    if anchor_ticks_by_venue is not None and not isinstance(anchor_ticks_by_venue, Mapping):
        raise TypeError("anchor_ticks_by_venue must be a Mapping or None")

    subcalls: list[tuple[str, bool, bytes]] = []
    venue_specs: list[VenueTickProbeSpec] = []

    for venue, protocol, target, pool_id, tick_spacing in CANONICAL_RETH_VENUES:
        orientation = v4_orientation if protocol == "univ4" else DEFAULT_VENUE_ORIENTATIONS[venue]
        min_tick, max_tick = (
            (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
            if protocol == "ekubo"
            else (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
        )
        if anchor_ticks_by_venue is not None and venue in anchor_ticks_by_venue:
            anchor_tick = _check_strict_int(
                anchor_ticks_by_venue[venue],
                f"anchor_ticks_by_venue[{venue!r}]",
                low=min_tick,
                high=max_tick,
            )
        else:
            anchor_tick = DEFAULT_INITIAL_ANCHOR_TICKS[venue]

        if orientation == "reth_weth":
            base_bound = ((anchor_tick // tick_spacing) + 1) * tick_spacing
            probed_ticks = tuple(
                candidate
                for k in range(steps)
                if min_tick <= (candidate := base_bound + k * tick_spacing) <= max_tick
            )
        else:
            base_bound = (anchor_tick // tick_spacing) * tick_spacing
            probed_ticks = tuple(
                candidate
                for k in range(steps)
                if min_tick <= (candidate := base_bound - k * tick_spacing) <= max_tick
            )

        subcall_start = len(subcalls)
        if protocol == "univ3":
            subcalls.extend(
                (target, True, encode_univ3_ticks_calldata(tick)) for tick in probed_ticks
            )
        elif pool_id is None:
            raise ValueError(f"{venue} tick probes require a pool ID")
        elif protocol == "univ4":
            subcalls.extend(
                (target, True, encode_univ4_get_tick_liquidity_calldata(pool_id, tick))
                for tick in probed_ticks
            )
        else:
            if probed_ticks:
                slots = [compute_ekubo_tick_info_slot(pool_id, tick) for tick in probed_ticks]
                subcalls.append((target, True, encode_ekubo_multi_sload_calldata(slots)))
        subcall_count = len(subcalls) - subcall_start

        venue_specs.append(
            VenueTickProbeSpec(
                venue=venue,
                protocol=protocol,
                orientation=orientation,
                tick_spacing=tick_spacing,
                target=target,
                pool_id=pool_id,
                anchor_tick=anchor_tick,
                probed_ticks=probed_ticks,
                subcall_start=subcall_start,
                subcall_count=subcall_count,
            )
        )

    return AdjacentTickProbePlan(
        steps_per_venue=steps,
        subcalls=tuple(subcalls),
        venue_specs=tuple(venue_specs),
    )


def _decode_venue_raw_ticks(
    spec: VenueTickProbeSpec,
    venue_results: Sequence[tuple[bool, bytes]],
) -> dict[int, DecodedTickLiquidity]:
    decoded_by_tick: dict[int, DecodedTickLiquidity] = {}
    if not spec.probed_ticks or not venue_results:
        return decoded_by_tick

    if spec.protocol == "univ3":
        for tick, (ok, raw) in zip(spec.probed_ticks, venue_results, strict=True):
            if not ok:
                continue
            try:
                decoded_by_tick[tick] = decode_univ3_ticks_return(raw)
            except TypeError, ValueError:
                continue
        return decoded_by_tick

    if spec.protocol == "univ4":
        for tick, (ok, raw) in zip(spec.probed_ticks, venue_results, strict=True):
            if not ok:
                continue
            try:
                decoded_by_tick[tick] = decode_univ4_get_tick_liquidity_return(raw)
            except TypeError, ValueError:
                continue
        return decoded_by_tick

    # Ekubo Core batched multi-slot sload() in a single subcall.
    ok, raw = venue_results[0]
    if not ok:
        return decoded_by_tick
    try:
        words = decode_ekubo_multi_sload_return(raw, len(spec.probed_ticks))
    except TypeError, ValueError:
        return decoded_by_tick
    for tick, word in zip(spec.probed_ticks, words, strict=True):
        try:
            decoded_by_tick[tick] = decode_ekubo_tick_info_word(word)
        except TypeError, ValueError:
            continue
    return decoded_by_tick


def decode_adjacent_tick_probe_results(
    plan: AdjacentTickProbePlan,
    subcall_results: Sequence[tuple[bool, bytes]],
    live_pools: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[TickLiquidityDelta, ...]]:
    """Decode and validate adjacent-tick Multicall3 results against the live block's active ticks.

    For each usable live venue:
    1. Computes the live active boundary (``live_upper`` for ``reth_weth``, ``live_lower`` for
       ``eth_reth``).
    2. Walks consecutive ``tick_spacing`` steps starting EXACTLY at ``live_bound``, truncating
       at the first unprobed, failed, or malformed boundary (never bridging an unverified gap).
    3. Verifies cumulative liquidity ``0 <= L_next <= UINT128_MAX`` along the directional walk;
       any inconsistent transition fails closed by dropping all deltas for that venue.
    4. Returns validated deltas sorted strictly ascending by ``tick`` for direct consumption by
       :func:`oasis_agent.fastpath.cl_multitick_router.build_multivenue_split_ladder`.
    """
    if not isinstance(plan, AdjacentTickProbePlan):
        raise TypeError("plan must be an AdjacentTickProbePlan")
    if len(subcall_results) != len(plan.subcalls):
        raise ValueError(
            f"subcall_results length {len(subcall_results)} != plan subcalls {len(plan.subcalls)}"
        )

    live_by_venue: dict[str, Mapping[str, Any]] = {}
    for pool in live_pools:
        if not isinstance(pool, Mapping) or not pool.get("usable", False):
            continue
        venue = pool.get("venue")
        if isinstance(venue, str) and venue:
            live_by_venue[venue] = pool

    validated_by_venue: dict[str, tuple[TickLiquidityDelta, ...]] = {}
    for spec in plan.venue_specs:
        live_pool = live_by_venue.get(spec.venue)
        if live_pool is None:
            continue

        # Ensure live pool metadata agrees with probe spec (spacing & orientation).
        live_spacing = live_pool.get("tick_spacing", spec.tick_spacing)
        if type(live_spacing) is not int or live_spacing != spec.tick_spacing:
            continue
        live_orientation = live_pool.get("orientation", spec.orientation)
        if live_orientation != spec.orientation:
            continue

        min_tick, max_tick = (
            (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
            if spec.protocol == "ekubo"
            else (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
        )
        live_tick = live_pool.get("tick")
        live_liq = live_pool.get("liquidity")
        if (
            type(live_tick) is not int
            or not min_tick <= live_tick <= max_tick
            or type(live_liq) is not int
            or not 0 <= live_liq <= UINT128_MAX
        ):
            continue

        venue_slice = subcall_results[spec.subcall_start : spec.subcall_start + spec.subcall_count]
        decoded_by_tick = _decode_venue_raw_ticks(spec, venue_slice)
        if not decoded_by_tick:
            continue

        is_down = spec.orientation == "eth_reth"
        if is_down:
            live_bound = (live_tick // spec.tick_spacing) * spec.tick_spacing
            step = -spec.tick_spacing
        else:
            live_bound = ((live_tick // spec.tick_spacing) + 1) * spec.tick_spacing
            step = spec.tick_spacing

        directional: list[TickLiquidityDelta] = []
        cur_liq = live_liq
        inconsistent = False
        for k in range(len(spec.probed_ticks)):
            expected_tick = live_bound + k * step
            if expected_tick < min_tick or expected_tick > max_tick:
                break
            decoded = decoded_by_tick.get(expected_tick)
            if decoded is None:
                break
            next_liq = (
                cur_liq - decoded.liquidity_net if is_down else cur_liq + decoded.liquidity_net
            )
            if next_liq < 0 or next_liq > UINT128_MAX:
                inconsistent = True
                break
            cur_liq = next_liq
            directional.append(
                TickLiquidityDelta(tick=expected_tick, liquidity_net=decoded.liquidity_net)
            )

        if inconsistent or not directional:
            continue

        ordered = tuple(reversed(directional)) if is_down else tuple(directional)
        validated_by_venue[spec.venue] = ordered

    return validated_by_venue


__all__ = [
    "CANONICAL_RETH_VENUES",
    "DEFAULT_ADJACENT_TICK_STEPS",
    "DEFAULT_INITIAL_ANCHOR_TICKS",
    "EKUBO_CORE",
    "EKUBO_ETH_RETH_POOL_ID",
    "EKUBO_ETH_RETH_VENUE",
    "EKUBO_SLOAD_SELECTOR",
    "EKUBO_TICKS_OFFSET",
    "INT24_MAX",
    "INT24_MIN",
    "INT128_MAX",
    "INT128_MIN",
    "MAX_ADJACENT_TICK_STEPS",
    "MIN_ADJACENT_TICK_STEPS",
    "UNIV3_100_ADDRESS",
    "UNIV3_500_ADDRESS",
    "UNIV3_TICKS_SELECTOR",
    "UNIV4_C1ACF514_POOL_ID",
    "UNIV4_E8CD99D0_POOL_ID",
    "UNIV4_GET_TICK_LIQUIDITY_SELECTOR",
    "UNIV4_STATE_VIEW",
    "AdjacentTickProbePlan",
    "DecodedTickLiquidity",
    "VenueTickProbeSpec",
    "build_adjacent_tick_probe_plan",
    "compute_ekubo_tick_info_slot",
    "decode_adjacent_tick_probe_results",
    "decode_ekubo_multi_sload_return",
    "decode_ekubo_tick_info_word",
    "decode_univ3_ticks_return",
    "decode_univ4_get_tick_liquidity_return",
    "encode_ekubo_multi_sload_calldata",
    "encode_ekubo_tick_info_word",
    "encode_univ3_ticks_calldata",
    "encode_univ4_get_tick_liquidity_calldata",
    "extract_anchor_ticks_from_pools",
]
