"""Pure-integer Uniswap v3/v4 ``tickBitmap`` exact initialized-tick discovery engine.

Blind consecutive adjacent-tick probes (``tick_lower - k * tick_spacing``) only cover ``K`` tick
spacings per venue (3 bps on ``univ3_100`` ``spacing=1``) and silently miss real initialized
liquidity further inside the bitmap word. This module replaces guessing with exact discovery in
two deterministic read-only ``Multicall3.aggregate3`` passes (every subcall ``allowFailure=True``):

1. **Bitmap pass** (:func:`build_bitmap_word_plan`): reads ``words_per_venue`` contiguous 256-bit
   ``tickBitmap`` words per UniV3/UniV4 venue in the buy-rETH traversal direction, i.e.
   ``256 * words_per_venue`` tick spacings per venue:

   - UniV3 pool ``tickBitmap(int16)`` (selector ``0x5339c296``, 36-byte calldata).
   - UniV4 ``StateView.getTickBitmap(bytes32,int16)`` (selector ``0x1c7ccb4c``, 68-byte
     calldata; ``PoolId`` is ABI-encoded as ``bytes32``).

   :func:`extract_tick_bitmap_discovery` applies exact Solidity ``TickBitmap`` semantics:
   ``compressed = floor(tick / tick_spacing)`` (Python ``//`` floors toward ``-inf`` exactly like
   ``if (tick < 0 && tick % tickSpacing != 0) compressed--``), ``word_pos = compressed >> 8``
   (arithmetic shift), ``bit_pos = compressed & 0xFF``:

   - ``eth_reth`` (UniV4 ETH/rETH, buying rETH moves the tick DOWN, ``lte = true``): scans bits
     ``bit_pos .. 0`` of ``word_pos`` then ``255 .. 0`` of ``word_pos - 1``, ``word_pos - 2``...
   - ``reth_weth`` (UniV3 rETH/WETH, buying rETH moves the tick UP, ``lte = false``): starts at
     ``compressed + 1`` and scans bits upward through ``(compressed + 1) >> 8`` and higher words.

   Every set bit ``(w, b)`` maps back to the exact aligned tick ``((w << 8) | b) * tick_spacing``.

2. **Exact tick pass** (:func:`build_exact_tick_liquidity_plan`): fetches ONLY the discovered
   initialized ticks (UniV3 ``ticks(int24)``, UniV4 ``StateView.getTickLiquidity``) plus
   ``ekubo_steps`` adjacent Ekubo Core tick slots in a single multi-slot ``ExposedStorage.sload()``.

:func:`decode_exact_tick_liquidity_with_profiles` verifies cumulative liquidity along the
traversal (``0 <= L_next <= UINT128_MAX``), records the exact liquidity-cliff tick where
``L_next == 0``, and emits strictly ascending :class:`TickLiquidityDelta` tuples ready for
:func:`oasis_agent.fastpath.cl_multitick_router.build_multivenue_split_ladder` and the Rust
``FastpathBridge.optimize_cl_split`` kernel. Because the bitmap proves every tick spacing between
consecutive emitted ticks is uninitialized, the router's constant-liquidity segments between them
are exact rather than extrapolated.

Fail-closed rules: a failed or malformed bitmap word truncates discovery at that word (never
bridging an unverified gap); a set bit outside protocol tick bounds, a bitmap-set tick that the
pool reports as uninitialized, or an out-of-range cumulative liquidity drops the whole venue.

Zero network, RPC, key, signing, or broadcast authority: every plan carries
``execution_eligible = False`` and ``release_permitted = False``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_VENUE_ORIENTATIONS,
    DEFAULT_VENUE_TICK_SPACINGS,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
)
from oasis_agent.fastpath.cl_multitick_router import (
    TickLiquidityDelta,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV3_100_ADDRESS,
    UNIV3_500_ADDRESS,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_STATE_VIEW,
    DecodedTickLiquidity,
    compute_ekubo_tick_info_slot,
    decode_ekubo_multi_sload_return,
    decode_ekubo_tick_info_word,
    decode_univ3_ticks_return,
    decode_univ4_get_tick_liquidity_return,
    encode_ekubo_multi_sload_calldata,
    encode_univ3_ticks_calldata,
    encode_univ4_get_tick_liquidity_calldata,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    UINT128_MAX,
)

INT16_MIN: Final[int] = -(1 << 15)
INT16_MAX: Final[int] = (1 << 15) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1
WORD_BITS: Final[int] = 256
# Uniswap v4 ``TickMath.MAX_TICK_SPACING = type(int16).max``.
MAX_TICK_SPACING: Final[int] = INT16_MAX

# Canonical keccak256("tickBitmap(int16)")[:4] = 0x5339c296 (Uniswap v3 pool).
UNIV3_TICK_BITMAP_SELECTOR: Final[bytes] = bytes.fromhex("5339c296")
# Canonical keccak256("getTickBitmap(bytes32,int16)")[:4] = 0x1c7ccb4c (Uniswap v4 StateView
# ``getTickBitmap(PoolId poolId, int16 tick) returns (uint256 tickBitmap)``).
UNIV4_GET_TICK_BITMAP_SELECTOR: Final[bytes] = bytes.fromhex("1c7ccb4c")

DEFAULT_WORDS_PER_VENUE: Final[int] = 2
MIN_WORDS_PER_VENUE: Final[int] = 1
MAX_WORDS_PER_VENUE: Final[int] = 16
DEFAULT_MAX_TICKS_PER_VENUE: Final[int] = 8
MIN_MAX_TICKS_PER_VENUE: Final[int] = 1
MAX_MAX_TICKS_PER_VENUE: Final[int] = 64
DEFAULT_EKUBO_STEPS: Final[int] = 8
MIN_EKUBO_STEPS: Final[int] = 1
MAX_EKUBO_STEPS: Final[int] = 32
# Probe size used to measure the maximum verified fill capacity of a venue (floored rETH wei).
CAPACITY_PROBE_RETH_WEI: Final[int] = UINT128_MAX

DISCOVERY_TICK_BITMAP: Final[str] = "tick_bitmap"
DISCOVERY_ADJACENT_SLOAD: Final[str] = "adjacent_sload"

# (venue, protocol, target, pool_id) for the 4 canonical Ethereum Mainnet UniV3/UniV4 rETH venues.
BITMAP_VENUES: Final[tuple[tuple[str, str, str, str | None], ...]] = (
    ("univ3_100", "univ3", UNIV3_100_ADDRESS, None),
    ("univ3_500", "univ3", UNIV3_500_ADDRESS, None),
    ("univ4_eth_reth_c1acf514", "univ4", UNIV4_STATE_VIEW, UNIV4_C1ACF514_POOL_ID),
    ("univ4_eth_reth_e8cd99d0", "univ4", UNIV4_STATE_VIEW, UNIV4_E8CD99D0_POOL_ID),
)
_BITMAP_VENUE_NAMES: Final[frozenset[str]] = frozenset(item[0] for item in BITMAP_VENUES)

# Venue statuses that mean on-chain data was internally inconsistent: the venue is dropped.
_DROP_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "invalid_bitmap_tick",
        "bitmap_tick_not_initialized",
        "inconsistent_liquidity",
        "inconsistent_tick_order",
    }
)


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


def _pool_id_bytes(pool_id: object) -> bytes:
    if (
        not isinstance(pool_id, str)
        or len(pool_id) != 66
        or not pool_id.startswith("0x")
        or any(ch not in "0123456789abcdefABCDEF" for ch in pool_id[2:])
    ):
        raise ValueError("pool_id must be a 32-byte 0x-prefixed hex string")
    return bytes.fromhex(pool_id[2:])


def _check_results(raw_results: Sequence[tuple[bool, bytes]], expected: int) -> None:
    if isinstance(raw_results, (str, bytes, bytearray)):
        raise TypeError("raw_results must be a sequence of (success, returnData) tuples")
    if len(raw_results) != expected:
        raise ValueError(f"raw_results length {len(raw_results)} != plan subcalls {expected}")
    for idx, item in enumerate(raw_results):
        if not isinstance(item, tuple) or len(item) != 2:
            raise TypeError(f"raw_results[{idx}] must be a (success, returnData) tuple")
        ok, data = item
        if type(ok) is not bool:
            raise TypeError(f"raw_results[{idx}].success must be a bool")
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"raw_results[{idx}].returnData must be bytes")


def _check_subcalls(subcalls: object) -> None:
    if not isinstance(subcalls, tuple):
        raise TypeError("subcalls must be a tuple")
    for idx, item in enumerate(subcalls):
        if not isinstance(item, tuple) or len(item) != 3:
            raise TypeError(f"subcalls[{idx}] must be a (target, allowFailure, calldata) tuple")
        target, allow_failure, calldata = item
        if not isinstance(target, str) or len(target) != 42 or not target.startswith("0x"):
            raise ValueError(f"subcalls[{idx}].target must be a 20-byte 0x-prefixed address")
        if allow_failure is not True:
            raise ValueError("every discovery subcall must set allowFailure=True")
        if not isinstance(calldata, bytes) or len(calldata) < 4:
            raise TypeError(f"subcalls[{idx}].calldata must be bytes of length >= 4")


def _venue_bounds(protocol: str) -> tuple[int, int]:
    if protocol == "ekubo":
        return EKUBO_MIN_TICK, EKUBO_MAX_TICK
    return UNISWAP_MIN_TICK, UNISWAP_MAX_TICK


def _active_bound(tick: int, tick_spacing: int, *, is_down: bool) -> int:
    compressed = tick // tick_spacing
    return compressed * tick_spacing if is_down else (compressed + 1) * tick_spacing


# --------------------------------------------------------------------------- low-level codecs


def encode_univ3_tick_bitmap_call(word_pos: int) -> bytes:
    """Encode 36-byte Uniswap v3 pool ``tickBitmap(int16)`` calldata (``0x5339c296``)."""
    word = _check_strict_int(word_pos, "word_pos", low=INT16_MIN, high=INT16_MAX)
    return UNIV3_TICK_BITMAP_SELECTOR + word.to_bytes(32, "big", signed=True)


def encode_univ4_get_tick_bitmap_call(pool_id: str, word_pos: int) -> bytes:
    """Encode 68-byte UniV4 ``StateView.getTickBitmap(bytes32,int16)`` calldata (``0x1c7ccb4c``)."""
    pool_id_raw = _pool_id_bytes(pool_id)
    word = _check_strict_int(word_pos, "word_pos", low=INT16_MIN, high=INT16_MAX)
    return UNIV4_GET_TICK_BITMAP_SELECTOR + pool_id_raw + word.to_bytes(32, "big", signed=True)


def decode_tick_bitmap_word(return_data: bytes | bytearray) -> int:
    """Strictly decode one exact 32-byte ``uint256`` bitmap word (fail closed on wrong length)."""
    if not isinstance(return_data, (bytes, bytearray)):
        raise TypeError(f"return_data must be bytes, got {type(return_data).__name__}")
    if len(return_data) != 32:
        raise ValueError(f"tick bitmap word must be exactly 32 bytes, got {len(return_data)}")
    return int.from_bytes(return_data, "big")


def compute_tick_word_and_bit(tick: int, tick_spacing: int) -> tuple[int, int]:
    """Return Uniswap ``TickBitmap.position(compress(tick, tickSpacing))`` as ``(word, bit)``.

    ``compressed = tick // tick_spacing`` (floor toward ``-inf``), ``word = compressed >> 8``
    (signed ``int16``), ``bit = compressed & 0xFF`` (``0..255``).
    """
    spacing = _check_strict_int(tick_spacing, "tick_spacing", low=1, high=MAX_TICK_SPACING)
    checked = _check_strict_int(tick, "tick", low=UNISWAP_MIN_TICK, high=UNISWAP_MAX_TICK)
    compressed = checked // spacing
    word_pos = compressed >> 8
    if not INT16_MIN <= word_pos <= INT16_MAX:
        raise ValueError(f"word_pos {word_pos} overflows int16")
    return word_pos, compressed & 0xFF


def tick_from_word_and_bit(word_pos: int, bit_pos: int, tick_spacing: int) -> int:
    """Convert a set bitmap bit ``(word, bit)`` back to its exact aligned tick (fail closed)."""
    word = _check_strict_int(word_pos, "word_pos", low=INT16_MIN, high=INT16_MAX)
    bit = _check_strict_int(bit_pos, "bit_pos", low=0, high=WORD_BITS - 1)
    spacing = _check_strict_int(tick_spacing, "tick_spacing", low=1, high=MAX_TICK_SPACING)
    tick = ((word << 8) | bit) * spacing
    if not UNISWAP_MIN_TICK <= tick <= UNISWAP_MAX_TICK:
        raise ValueError(f"bitmap bit ({word}, {bit}) maps to out-of-range tick {tick}")
    return tick


def _iter_set_bits(word: int, *, descending: bool) -> list[int]:
    bits: list[int] = []
    remaining = word
    if descending:
        while remaining:
            bit = remaining.bit_length() - 1
            bits.append(bit)
            remaining ^= 1 << bit
    else:
        while remaining:
            low = remaining & -remaining
            bits.append(low.bit_length() - 1)
            remaining ^= low
    return bits


# --------------------------------------------------------------------------- bitmap plan


@dataclass(frozen=True, slots=True)
class VenueBitmapSpec:
    """Bitmap words probed for one UniV3/UniV4 venue, in buy-rETH traversal order."""

    venue: str
    protocol: str
    orientation: str
    tick_spacing: int
    target: str
    pool_id: str | None
    active_tick: int
    start_compressed: int
    word_positions: tuple[int, ...]
    subcall_start: int
    subcall_count: int

    def __post_init__(self) -> None:
        if self.venue not in _BITMAP_VENUE_NAMES:
            raise ValueError(f"unknown bitmap venue {self.venue!r}")
        if self.protocol not in ("univ3", "univ4"):
            raise ValueError("protocol must be 'univ3' or 'univ4'")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        _check_strict_int(self.tick_spacing, "tick_spacing", low=1, high=MAX_TICK_SPACING)
        _check_strict_int(
            self.active_tick, "active_tick", low=UNISWAP_MIN_TICK, high=UNISWAP_MAX_TICK
        )
        _check_strict_int(self.start_compressed, "start_compressed")
        if not isinstance(self.word_positions, tuple):
            raise TypeError("word_positions must be a tuple")
        step = -1 if self.orientation == "eth_reth" else 1
        for idx, word in enumerate(self.word_positions):
            _check_strict_int(word, f"word_positions[{idx}]", low=INT16_MIN, high=INT16_MAX)
            expected = (self.start_compressed >> 8) + idx * step
            if word != expected:
                raise ValueError("word_positions must be contiguous from the start word")
        _check_strict_int(self.subcall_start, "subcall_start", low=0)
        _check_strict_int(self.subcall_count, "subcall_count", low=0)
        if self.subcall_count != len(self.word_positions):
            raise ValueError("subcall_count must equal len(word_positions)")


@dataclass(frozen=True, slots=True)
class TickBitmapPlan:
    """Deterministic read-only Multicall3 ``tickBitmap`` word plan across UniV3/UniV4 venues."""

    words_per_venue: int
    subcalls: tuple[tuple[str, bool, bytes], ...]
    venue_specs: tuple[VenueBitmapSpec, ...]
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(
            self.words_per_venue,
            "words_per_venue",
            low=MIN_WORDS_PER_VENUE,
            high=MAX_WORDS_PER_VENUE,
        )
        _check_subcalls(self.subcalls)
        if not isinstance(self.venue_specs, tuple):
            raise TypeError("venue_specs must be a tuple")
        total = 0
        for spec in self.venue_specs:
            if not isinstance(spec, VenueBitmapSpec):
                raise TypeError("every venue_specs entry must be a VenueBitmapSpec")
            if spec.subcall_start != total:
                raise ValueError("venue_specs subcall ranges must be contiguous from 0")
            total += spec.subcall_count
        if total != len(self.subcalls):
            raise ValueError("sum of venue_specs subcall_count must equal len(subcalls)")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("TickBitmapPlan is read-only / shadow-only")


def _usable_live_pool(
    live_pools: Mapping[str, Mapping[str, Any]], venue: str
) -> Mapping[str, Any] | None:
    pool = live_pools.get(venue)
    if pool is None:
        return None
    if not isinstance(pool, Mapping):
        raise TypeError(f"live_pools[{venue!r}] must be a Mapping")
    if pool.get("usable") is not True:
        return None
    return pool


def _check_live_metadata(pool: Mapping[str, Any], venue: str) -> tuple[int, str]:
    spacing = DEFAULT_VENUE_TICK_SPACINGS[venue]
    orientation = DEFAULT_VENUE_ORIENTATIONS[venue]
    live_spacing = pool.get("tick_spacing", spacing)
    if type(live_spacing) is not int or live_spacing != spacing:
        raise ValueError(f"{venue}.tick_spacing {live_spacing!r} != canonical {spacing}")
    live_orientation = pool.get("orientation", orientation)
    if live_orientation != orientation:
        raise ValueError(f"{venue}.orientation {live_orientation!r} != canonical {orientation}")
    return spacing, orientation


def build_bitmap_word_plan(
    live_pools: Mapping[str, Mapping[str, Any]],
    *,
    words_per_venue: int = DEFAULT_WORDS_PER_VENUE,
) -> TickBitmapPlan:
    """Build Multicall3 subcalls probing ``words_per_venue`` contiguous bitmap words per venue.

    ``live_pools`` maps venue name to the decoded live pool state of the SAME block (``tick``,
    ``usable``, optional ``tick_spacing``/``orientation`` which must match the canonical venue).
    Missing or unusable venues are skipped; a usable venue with a malformed tick fails closed.
    """
    if not isinstance(live_pools, Mapping):
        raise TypeError("live_pools must be a Mapping of venue -> pool state")
    words = _check_strict_int(
        words_per_venue,
        "words_per_venue",
        low=MIN_WORDS_PER_VENUE,
        high=MAX_WORDS_PER_VENUE,
    )
    subcalls: list[tuple[str, bool, bytes]] = []
    specs: list[VenueBitmapSpec] = []
    for venue, protocol, target, pool_id in BITMAP_VENUES:
        pool = _usable_live_pool(live_pools, venue)
        if pool is None:
            continue
        spacing, orientation = _check_live_metadata(pool, venue)
        tick = _check_strict_int(
            pool.get("tick"), f"{venue}.tick", low=UNISWAP_MIN_TICK, high=UNISWAP_MAX_TICK
        )
        min_word = (UNISWAP_MIN_TICK // spacing) >> 8
        max_word = (UNISWAP_MAX_TICK // spacing) >> 8
        if orientation == "eth_reth":
            start = tick // spacing
            first = start >> 8
            word_positions = tuple(w for w in range(first, first - words, -1) if w >= min_word)
        else:
            start = tick // spacing + 1
            first = start >> 8
            word_positions = tuple(w for w in range(first, first + words) if w <= max_word)
        subcall_start = len(subcalls)
        for word in word_positions:
            if protocol == "univ3":
                calldata = encode_univ3_tick_bitmap_call(word)
            else:
                if pool_id is None:
                    raise ValueError("v4 tick bitmap requires a pool ID")
                calldata = encode_univ4_get_tick_bitmap_call(pool_id, word)
            subcalls.append((target, True, calldata))
        specs.append(
            VenueBitmapSpec(
                venue=venue,
                protocol=protocol,
                orientation=orientation,
                tick_spacing=spacing,
                target=target,
                pool_id=pool_id,
                active_tick=tick,
                start_compressed=start,
                word_positions=word_positions,
                subcall_start=subcall_start,
                subcall_count=len(word_positions),
            )
        )
    return TickBitmapPlan(
        words_per_venue=words,
        subcalls=tuple(subcalls),
        venue_specs=tuple(specs),
    )


@dataclass(frozen=True, slots=True)
class VenueBitmapDiscovery:
    """Exact initialized ticks discovered from one venue's decoded bitmap window."""

    venue: str
    protocol: str
    orientation: str
    tick_spacing: int
    active_tick: int
    word_positions: tuple[int, ...]
    bitmap_words: tuple[int, ...]
    total_initialized_ticks_in_window: int
    initialized_ticks: tuple[int, ...]
    window_start_tick: int
    window_end_tick: int | None
    complete: bool
    status: str

    @property
    def words_decoded(self) -> int:
        return len(self.bitmap_words)

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "protocol": self.protocol,
            "orientation": self.orientation,
            "tick_spacing": self.tick_spacing,
            "active_tick": self.active_tick,
            "word_positions": list(self.word_positions),
            "words_decoded": self.words_decoded,
            "bitmap_words_hex": [f"0x{word:064x}" for word in self.bitmap_words],
            "total_initialized_ticks_in_window": self.total_initialized_ticks_in_window,
            "initialized_ticks": list(self.initialized_ticks),
            "window_start_tick": self.window_start_tick,
            "window_end_tick": self.window_end_tick,
            "window_tick_spacings_scanned": (
                0
                if self.window_end_tick is None
                else abs(self.window_end_tick - self.window_start_tick) // self.tick_spacing + 1
            ),
            "complete": self.complete,
            "status": self.status,
        }


def _discover_venue(
    spec: VenueBitmapSpec,
    venue_results: Sequence[tuple[bool, bytes]],
    max_ticks: int,
) -> VenueBitmapDiscovery:
    is_down = spec.orientation == "eth_reth"
    start_bit = spec.start_compressed & 0xFF
    window_start = max(
        UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, spec.start_compressed * spec.tick_spacing)
    )
    decoded_words: list[int] = []
    ticks: list[int] = []
    status = "ok" if spec.word_positions else "no_words_in_range"
    for idx, (word_pos, (ok, raw)) in enumerate(
        zip(spec.word_positions, venue_results, strict=True)
    ):
        if not ok:
            status = "bitmap_subcall_failed"
            break
        try:
            word = decode_tick_bitmap_word(raw)
        except TypeError, ValueError:
            status = "malformed_bitmap_word"
            break
        masked = word
        if idx == 0:
            if is_down:
                masked &= (1 << (start_bit + 1)) - 1
            else:
                masked &= UINT256_MAX ^ ((1 << start_bit) - 1)
        try:
            ticks.extend(
                tick_from_word_and_bit(word_pos, bit, spec.tick_spacing)
                for bit in _iter_set_bits(masked, descending=is_down)
            )
        except TypeError, ValueError:
            status = "invalid_bitmap_tick"
            break
        decoded_words.append(word)

    if status == "invalid_bitmap_tick":
        decoded_words = []
        ticks = []

    window_end: int | None = None
    if decoded_words:
        last_word = spec.word_positions[len(decoded_words) - 1]
        edge_compressed = (last_word << 8) if is_down else ((last_word << 8) | 0xFF)
        window_end = max(
            UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, edge_compressed * spec.tick_spacing)
        )
    return VenueBitmapDiscovery(
        venue=spec.venue,
        protocol=spec.protocol,
        orientation=spec.orientation,
        tick_spacing=spec.tick_spacing,
        active_tick=spec.active_tick,
        word_positions=spec.word_positions,
        bitmap_words=tuple(decoded_words),
        total_initialized_ticks_in_window=len(ticks),
        initialized_ticks=tuple(ticks[:max_ticks]),
        window_start_tick=window_start,
        window_end_tick=window_end,
        complete=bool(spec.word_positions) and len(decoded_words) == len(spec.word_positions),
        status=status,
    )


def extract_tick_bitmap_discovery(
    plan: TickBitmapPlan,
    raw_results: Sequence[tuple[bool, bytes]],
    *,
    max_ticks_per_venue: int = DEFAULT_MAX_TICKS_PER_VENUE,
) -> dict[str, VenueBitmapDiscovery]:
    """Decode bitmap words into per-venue discovery records (nearest ``K`` ticks + window count)."""
    if not isinstance(plan, TickBitmapPlan):
        raise TypeError("plan must be a TickBitmapPlan")
    max_ticks = _check_strict_int(
        max_ticks_per_venue,
        "max_ticks_per_venue",
        low=MIN_MAX_TICKS_PER_VENUE,
        high=MAX_MAX_TICKS_PER_VENUE,
    )
    _check_results(raw_results, len(plan.subcalls))
    return {
        spec.venue: _discover_venue(
            spec,
            raw_results[spec.subcall_start : spec.subcall_start + spec.subcall_count],
            max_ticks,
        )
        for spec in plan.venue_specs
    }


def extract_initialized_ticks_from_bitmaps(
    plan: TickBitmapPlan,
    raw_results: Sequence[tuple[bool, bytes]],
    *,
    max_ticks_per_venue: int = DEFAULT_MAX_TICKS_PER_VENUE,
) -> dict[str, tuple[int, ...]]:
    """Return the exact nearest ``K`` initialized ticks per venue in trade-traversal order.

    Venues whose bitmap data was internally invalid are omitted; venues with a verified empty
    window map to ``()``. Use :func:`extract_tick_bitmap_discovery` for window counts and status.
    """
    discovery = extract_tick_bitmap_discovery(
        plan, raw_results, max_ticks_per_venue=max_ticks_per_venue
    )
    return {
        venue: item.initialized_ticks
        for venue, item in discovery.items()
        if item.status not in _DROP_STATUSES
    }


# --------------------------------------------------------------------------- exact tick plan


@dataclass(frozen=True, slots=True)
class ExactVenueTickSpec:
    """Exact ticks fetched for one venue (traversal order), with Multicall3 subcall range."""

    venue: str
    protocol: str
    orientation: str
    tick_spacing: int
    target: str
    pool_id: str | None
    discovery: str
    anchor_tick: int | None
    ticks: tuple[int, ...]
    subcall_start: int
    subcall_count: int

    def __post_init__(self) -> None:
        if self.protocol not in ("univ3", "univ4", "ekubo"):
            raise ValueError("protocol must be 'univ3', 'univ4', or 'ekubo'")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        if self.discovery not in (DISCOVERY_TICK_BITMAP, DISCOVERY_ADJACENT_SLOAD):
            raise ValueError("discovery must be 'tick_bitmap' or 'adjacent_sload'")
        _check_strict_int(self.tick_spacing, "tick_spacing", low=1)
        min_tick, max_tick = _venue_bounds(self.protocol)
        if self.anchor_tick is not None:
            _check_strict_int(self.anchor_tick, "anchor_tick", low=min_tick, high=max_tick)
        if not isinstance(self.ticks, tuple):
            raise TypeError("ticks must be a tuple")
        is_down = self.orientation == "eth_reth"
        prev: int | None = None
        for idx, tick in enumerate(self.ticks):
            _check_strict_int(tick, f"ticks[{idx}]", low=min_tick, high=max_tick)
            if tick % self.tick_spacing != 0:
                raise ValueError(f"ticks[{idx}]={tick} violates tick_spacing={self.tick_spacing}")
            if prev is not None and (tick >= prev if is_down else tick <= prev):
                raise ValueError("ticks must be strictly monotone in traversal direction")
            prev = tick
        _check_strict_int(self.subcall_start, "subcall_start", low=0)
        _check_strict_int(self.subcall_count, "subcall_count", low=0)


@dataclass(frozen=True, slots=True)
class ExactTickLiquidityPlan:
    """Single Multicall3 batch fetching only discovered ticks plus adjacent Ekubo slots."""

    subcalls: tuple[tuple[str, bool, bytes], ...]
    venue_specs: tuple[ExactVenueTickSpec, ...]
    ekubo_steps: int
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(
            self.ekubo_steps, "ekubo_steps", low=MIN_EKUBO_STEPS, high=MAX_EKUBO_STEPS
        )
        _check_subcalls(self.subcalls)
        if not isinstance(self.venue_specs, tuple):
            raise TypeError("venue_specs must be a tuple")
        total = 0
        for spec in self.venue_specs:
            if not isinstance(spec, ExactVenueTickSpec):
                raise TypeError("every venue_specs entry must be an ExactVenueTickSpec")
            if spec.subcall_start != total:
                raise ValueError("venue_specs subcall ranges must be contiguous from 0")
            total += spec.subcall_count
        if total != len(self.subcalls):
            raise ValueError("sum of venue_specs subcall_count must equal len(subcalls)")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("ExactTickLiquidityPlan is read-only / shadow-only")


def build_exact_tick_liquidity_plan(
    initialized_ticks_by_venue: Mapping[str, Sequence[int]],
    *,
    ekubo_tick: int | None = None,
    ekubo_steps: int = DEFAULT_EKUBO_STEPS,
    anchor_ticks_by_venue: Mapping[str, int] | None = None,
) -> ExactTickLiquidityPlan:
    """Build ONE Multicall3 batch reading only the exact discovered initialized ticks.

    - UniV3: ``ticks(int24)`` per discovered tick on the pool contract.
    - UniV4: ``StateView.getTickLiquidity(bytes32,int24)`` per discovered tick.
    - Ekubo (when ``ekubo_tick`` is given): ``ekubo_steps`` adjacent ``tickInfo`` slots
      ``floor(tick / 1000) * 1000 - k * 1000`` in one multi-slot ``ExposedStorage.sload()``.

    ``anchor_ticks_by_venue`` (the live ticks used for bitmap discovery) lets the decoder prove the
    live block's active tick is still in the same compressed position.
    """
    if not isinstance(initialized_ticks_by_venue, Mapping):
        raise TypeError("initialized_ticks_by_venue must be a Mapping")
    unknown = sorted(set(initialized_ticks_by_venue) - _BITMAP_VENUE_NAMES)
    if unknown:
        raise ValueError(f"unknown bitmap venues: {unknown}")
    if anchor_ticks_by_venue is not None and not isinstance(anchor_ticks_by_venue, Mapping):
        raise TypeError("anchor_ticks_by_venue must be a Mapping or None")
    steps = _check_strict_int(ekubo_steps, "ekubo_steps", low=MIN_EKUBO_STEPS, high=MAX_EKUBO_STEPS)

    subcalls: list[tuple[str, bool, bytes]] = []
    specs: list[ExactVenueTickSpec] = []
    for venue, protocol, target, pool_id in BITMAP_VENUES:
        if venue not in initialized_ticks_by_venue:
            continue
        raw_ticks = initialized_ticks_by_venue[venue]
        if isinstance(raw_ticks, (str, bytes, bytearray)) or not isinstance(raw_ticks, Sequence):
            raise TypeError(f"initialized_ticks_by_venue[{venue!r}] must be a sequence of ints")
        if len(raw_ticks) > MAX_MAX_TICKS_PER_VENUE:
            raise ValueError(f"{venue} has more than {MAX_MAX_TICKS_PER_VENUE} ticks")
        ticks = tuple(raw_ticks)
        spacing = DEFAULT_VENUE_TICK_SPACINGS[venue]
        orientation = DEFAULT_VENUE_ORIENTATIONS[venue]
        anchor: int | None = None
        if anchor_ticks_by_venue is not None and venue in anchor_ticks_by_venue:
            anchor = _check_strict_int(
                anchor_ticks_by_venue[venue],
                f"anchor_ticks_by_venue[{venue!r}]",
                low=UNISWAP_MIN_TICK,
                high=UNISWAP_MAX_TICK,
            )
        spec_start = len(subcalls)
        spec = ExactVenueTickSpec(
            venue=venue,
            protocol=protocol,
            orientation=orientation,
            tick_spacing=spacing,
            target=target,
            pool_id=pool_id,
            discovery=DISCOVERY_TICK_BITMAP,
            anchor_tick=anchor,
            ticks=ticks,
            subcall_start=spec_start,
            subcall_count=len(ticks),
        )
        if anchor is not None:
            bound = _active_bound(anchor, spacing, is_down=orientation == "eth_reth")
            for tick in ticks:
                if (tick > bound) if orientation == "eth_reth" else (tick < bound):
                    raise ValueError(f"{venue} tick {tick} lies behind active bound {bound}")
        for tick in ticks:
            if protocol == "univ3":
                subcalls.append((target, True, encode_univ3_ticks_calldata(tick)))
            else:
                if pool_id is None:
                    raise ValueError("v4 tick liquidity requires a pool ID")
                subcalls.append(
                    (target, True, encode_univ4_get_tick_liquidity_calldata(pool_id, tick))
                )
        specs.append(spec)

    if ekubo_tick is not None:
        checked = _check_strict_int(
            ekubo_tick, "ekubo_tick", low=EKUBO_MIN_TICK, high=EKUBO_MAX_TICK
        )
        spacing = DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE]
        base = (checked // spacing) * spacing
        probed = tuple(
            candidate
            for k in range(steps)
            if EKUBO_MIN_TICK <= (candidate := base - k * spacing) <= EKUBO_MAX_TICK
        )
        spec_start = len(subcalls)
        if probed:
            slots = [compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, t) for t in probed]
            subcalls.append((EKUBO_CORE, True, encode_ekubo_multi_sload_calldata(slots)))
        specs.append(
            ExactVenueTickSpec(
                venue=EKUBO_ETH_RETH_VENUE,
                protocol="ekubo",
                orientation=DEFAULT_VENUE_ORIENTATIONS[EKUBO_ETH_RETH_VENUE],
                tick_spacing=spacing,
                target=EKUBO_CORE,
                pool_id=EKUBO_ETH_RETH_POOL_ID,
                discovery=DISCOVERY_ADJACENT_SLOAD,
                anchor_tick=checked,
                ticks=probed,
                subcall_start=spec_start,
                subcall_count=len(subcalls) - spec_start,
            )
        )

    return ExactTickLiquidityPlan(
        subcalls=tuple(subcalls),
        venue_specs=tuple(specs),
        ekubo_steps=steps,
    )


# --------------------------------------------------------------------------- exact decode


@dataclass(frozen=True, slots=True)
class VenueDepthProfile:
    """Verified per-venue depth profile from the exact tick pass on one block."""

    venue: str
    protocol: str
    orientation: str
    tick_spacing: int
    discovery: str
    active_tick: int | None
    active_liquidity: int | None
    initialized_ticks: tuple[int, ...]
    tick_deltas: tuple[TickLiquidityDelta, ...]
    liquidity_path: tuple[int, ...]
    liquidity_cliff_tick: int | None
    ticks_requested: int
    ticks_verified: int
    single_tick_capacity_reth_wei: int | None
    capacity_reth_wei: int | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "protocol": self.protocol,
            "orientation": self.orientation,
            "tick_spacing": self.tick_spacing,
            "discovery": self.discovery,
            "active_tick": self.active_tick,
            "active_liquidity": (
                None if self.active_liquidity is None else str(self.active_liquidity)
            ),
            "initialized_ticks": list(self.initialized_ticks),
            "tick_deltas": [delta.to_dict() for delta in self.tick_deltas],
            "liquidity_path": [str(value) for value in self.liquidity_path],
            "liquidity_cliff_tick": self.liquidity_cliff_tick,
            "ticks_requested": self.ticks_requested,
            "ticks_verified": self.ticks_verified,
            "single_tick_capacity_reth_wei": (
                None
                if self.single_tick_capacity_reth_wei is None
                else str(self.single_tick_capacity_reth_wei)
            ),
            "capacity_reth_wei": (
                None if self.capacity_reth_wei is None else str(self.capacity_reth_wei)
            ),
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class ExactTickLiquidityDecode:
    """Router-ready ascending tick deltas plus structured per-venue depth profiles."""

    tick_deltas_by_venue: dict[str, tuple[TickLiquidityDelta, ...]]
    depth_profiles: dict[str, VenueDepthProfile]
    execution_eligible: bool = False
    release_permitted: bool = False


def _capacity(pool: Mapping[str, Any], deltas: Sequence[TickLiquidityDelta]) -> int | None:
    try:
        quote = quote_pool_multitick_exact_out(
            pool,
            CAPACITY_PROBE_RETH_WEI,
            tick_deltas=deltas,
            max_tick_steps=MAX_MAX_TICKS_PER_VENUE,
        )
    except TypeError, ValueError, KeyError:
        return None
    return None if quote is None else quote.filled_reth_wei


def _decode_uniswap_ticks(
    spec: ExactVenueTickSpec,
    venue_results: Sequence[tuple[bool, bytes]],
) -> tuple[list[tuple[int, DecodedTickLiquidity]], str]:
    decoded: list[tuple[int, DecodedTickLiquidity]] = []
    for tick, (ok, raw) in zip(spec.ticks, venue_results, strict=True):
        if not ok:
            return decoded, "tick_subcall_failed"
        try:
            item = (
                decode_univ3_ticks_return(raw)
                if spec.protocol == "univ3"
                else decode_univ4_get_tick_liquidity_return(raw)
            )
        except TypeError, ValueError:
            return decoded, "malformed_tick_return"
        if not item.initialized:
            return [], "bitmap_tick_not_initialized"
        decoded.append((tick, item))
    return decoded, "ok"


def _decode_ekubo_ticks(
    spec: ExactVenueTickSpec,
    venue_results: Sequence[tuple[bool, bytes]],
    live_bound: int,
) -> tuple[list[tuple[int, DecodedTickLiquidity]], str]:
    if not spec.ticks or not venue_results:
        return [], "no_ticks_requested"
    ok, raw = venue_results[0]
    if not ok:
        return [], "tick_subcall_failed"
    try:
        words = decode_ekubo_multi_sload_return(raw, len(spec.ticks))
    except TypeError, ValueError:
        return [], "malformed_tick_return"
    by_tick: dict[int, DecodedTickLiquidity] = {}
    for tick, word in zip(spec.ticks, words, strict=True):
        try:
            by_tick[tick] = decode_ekubo_tick_info_word(word)
        except TypeError, ValueError:
            break
    if live_bound not in by_tick:
        return [], "malformed_tick_return" if live_bound in spec.ticks else "anchor_mismatch"
    decoded: list[tuple[int, DecodedTickLiquidity]] = []
    status = "ok"
    for k in range(len(spec.ticks)):
        expected = live_bound - k * spec.tick_spacing
        item = by_tick.get(expected)
        if item is None:
            if expected in spec.ticks:
                status = "malformed_tick_return"
            break
        decoded.append((expected, item))
    return decoded, status


def _empty_profile(
    spec: ExactVenueTickSpec,
    status: str,
    *,
    active_tick: int | None = None,
    active_liquidity: int | None = None,
    single_capacity: int | None = None,
) -> VenueDepthProfile:
    return VenueDepthProfile(
        venue=spec.venue,
        protocol=spec.protocol,
        orientation=spec.orientation,
        tick_spacing=spec.tick_spacing,
        discovery=spec.discovery,
        active_tick=active_tick,
        active_liquidity=active_liquidity,
        initialized_ticks=(),
        tick_deltas=(),
        liquidity_path=(),
        liquidity_cliff_tick=None,
        ticks_requested=len(spec.ticks),
        ticks_verified=0,
        single_tick_capacity_reth_wei=single_capacity,
        capacity_reth_wei=single_capacity,
        status=status,
    )


def _decode_venue_profile(
    spec: ExactVenueTickSpec,
    venue_results: Sequence[tuple[bool, bytes]],
    live_pools: Mapping[str, Mapping[str, Any]],
) -> VenueDepthProfile:
    pool = _usable_live_pool(live_pools, spec.venue)
    if pool is None:
        return _empty_profile(spec, "pool_unusable")
    live_spacing = pool.get("tick_spacing", spec.tick_spacing)
    live_orientation = pool.get("orientation", spec.orientation)
    if (
        type(live_spacing) is not int
        or live_spacing != spec.tick_spacing
        or live_orientation != spec.orientation
    ):
        return _empty_profile(spec, "pool_metadata_mismatch")
    min_tick, max_tick = _venue_bounds(spec.protocol)
    live_tick = pool.get("tick")
    live_liq = pool.get("liquidity")
    if (
        type(live_tick) is not int
        or not min_tick <= live_tick <= max_tick
        or type(live_liq) is not int
        or not 0 <= live_liq <= UINT128_MAX
    ):
        return _empty_profile(spec, "invalid_live_state")

    single_capacity = _capacity(pool, ())
    is_down = spec.orientation == "eth_reth"
    live_bound = _active_bound(live_tick, spec.tick_spacing, is_down=is_down)

    if spec.protocol == "ekubo":
        decoded, status = _decode_ekubo_ticks(spec, venue_results, live_bound)
    else:
        if spec.anchor_tick is not None and (
            spec.anchor_tick // spec.tick_spacing != live_tick // spec.tick_spacing
        ):
            return _empty_profile(
                spec,
                "anchor_mismatch",
                active_tick=live_tick,
                active_liquidity=live_liq,
                single_capacity=single_capacity,
            )
        if any((t > live_bound) if is_down else (t < live_bound) for t in spec.ticks):
            return _empty_profile(
                spec,
                "inconsistent_tick_order",
                active_tick=live_tick,
                active_liquidity=live_liq,
                single_capacity=single_capacity,
            )
        decoded, status = _decode_uniswap_ticks(spec, venue_results)

    if status in _DROP_STATUSES or (status == "anchor_mismatch" and not decoded):
        return _empty_profile(
            spec,
            status,
            active_tick=live_tick,
            active_liquidity=live_liq,
            single_capacity=single_capacity,
        )

    cur_liq = live_liq
    path: list[int] = []
    directional: list[TickLiquidityDelta] = []
    initialized: list[int] = []
    cliff: int | None = None
    for tick, item in decoded:
        next_liq = cur_liq - item.liquidity_net if is_down else cur_liq + item.liquidity_net
        if next_liq < 0 or next_liq > UINT128_MAX:
            return _empty_profile(
                spec,
                "inconsistent_liquidity",
                active_tick=live_tick,
                active_liquidity=live_liq,
                single_capacity=single_capacity,
            )
        if next_liq == 0 and cur_liq > 0 and cliff is None:
            cliff = tick
        cur_liq = next_liq
        path.append(next_liq)
        directional.append(TickLiquidityDelta(tick=tick, liquidity_net=item.liquidity_net))
        if item.initialized:
            initialized.append(tick)

    ascending = tuple(reversed(directional)) if is_down else tuple(directional)
    return VenueDepthProfile(
        venue=spec.venue,
        protocol=spec.protocol,
        orientation=spec.orientation,
        tick_spacing=spec.tick_spacing,
        discovery=spec.discovery,
        active_tick=live_tick,
        active_liquidity=live_liq,
        initialized_ticks=tuple(initialized),
        tick_deltas=ascending,
        liquidity_path=tuple(path),
        liquidity_cliff_tick=cliff,
        ticks_requested=len(spec.ticks),
        ticks_verified=len(directional),
        single_tick_capacity_reth_wei=single_capacity,
        capacity_reth_wei=_capacity(pool, ascending) if ascending else single_capacity,
        status=status if status != "ok" or directional or not spec.ticks else "no_ticks_verified",
    )


def decode_exact_tick_liquidity_with_profiles(
    plan: ExactTickLiquidityPlan,
    raw_results: Sequence[tuple[bool, bytes]],
    *,
    live_pools: Mapping[str, Mapping[str, Any]],
) -> ExactTickLiquidityDecode:
    """Decode the exact tick pass into router-ready deltas plus per-venue depth profiles.

    Walks every venue in trade-traversal order from the live block's active liquidity, applying
    ``L_next = L - liquidity_net`` (``eth_reth``, downward) or ``L + liquidity_net``
    (``reth_weth``, upward). Any ``L_next`` outside ``[0, UINT128_MAX]`` drops the venue; the
    first crossing that reaches ``L_next == 0`` is reported as ``liquidity_cliff_tick``.
    """
    if not isinstance(plan, ExactTickLiquidityPlan):
        raise TypeError("plan must be an ExactTickLiquidityPlan")
    if not isinstance(live_pools, Mapping):
        raise TypeError("live_pools must be a Mapping of venue -> pool state")
    _check_results(raw_results, len(plan.subcalls))
    profiles: dict[str, VenueDepthProfile] = {}
    deltas: dict[str, tuple[TickLiquidityDelta, ...]] = {}
    for spec in plan.venue_specs:
        profile = _decode_venue_profile(
            spec,
            raw_results[spec.subcall_start : spec.subcall_start + spec.subcall_count],
            live_pools,
        )
        profiles[spec.venue] = profile
        if profile.tick_deltas:
            deltas[spec.venue] = profile.tick_deltas
    return ExactTickLiquidityDecode(tick_deltas_by_venue=deltas, depth_profiles=profiles)


def decode_exact_tick_liquidity_plan(
    plan: ExactTickLiquidityPlan,
    raw_results: Sequence[tuple[bool, bytes]],
    *,
    live_pools: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[TickLiquidityDelta, ...]]:
    """Return strictly ascending, cumulative-liquidity-verified tick deltas per venue."""
    return decode_exact_tick_liquidity_with_profiles(
        plan, raw_results, live_pools=live_pools
    ).tick_deltas_by_venue


def tick_deltas_to_json(
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]],
) -> dict[str, list[dict[str, Any]]]:
    """Serialize tick deltas for JSON reports and the Rust ``optimize_cl_split`` request."""
    return {
        venue: [delta.to_dict() for delta in deltas]
        for venue, deltas in sorted(tick_deltas_by_venue.items())
    }


__all__ = [
    "BITMAP_VENUES",
    "CAPACITY_PROBE_RETH_WEI",
    "DEFAULT_EKUBO_STEPS",
    "DEFAULT_MAX_TICKS_PER_VENUE",
    "DEFAULT_WORDS_PER_VENUE",
    "DISCOVERY_ADJACENT_SLOAD",
    "DISCOVERY_TICK_BITMAP",
    "INT16_MAX",
    "INT16_MIN",
    "MAX_EKUBO_STEPS",
    "MAX_MAX_TICKS_PER_VENUE",
    "MAX_TICK_SPACING",
    "MAX_WORDS_PER_VENUE",
    "MIN_EKUBO_STEPS",
    "MIN_MAX_TICKS_PER_VENUE",
    "MIN_WORDS_PER_VENUE",
    "UNIV3_TICK_BITMAP_SELECTOR",
    "UNIV4_GET_TICK_BITMAP_SELECTOR",
    "ExactTickLiquidityDecode",
    "ExactTickLiquidityPlan",
    "ExactVenueTickSpec",
    "TickBitmapPlan",
    "VenueBitmapDiscovery",
    "VenueBitmapSpec",
    "VenueDepthProfile",
    "build_bitmap_word_plan",
    "build_exact_tick_liquidity_plan",
    "compute_tick_word_and_bit",
    "decode_exact_tick_liquidity_plan",
    "decode_exact_tick_liquidity_with_profiles",
    "decode_tick_bitmap_word",
    "encode_univ3_tick_bitmap_call",
    "encode_univ4_get_tick_bitmap_call",
    "extract_initialized_ticks_from_bitmaps",
    "extract_tick_bitmap_discovery",
    "tick_deltas_to_json",
    "tick_from_word_and_bit",
]
