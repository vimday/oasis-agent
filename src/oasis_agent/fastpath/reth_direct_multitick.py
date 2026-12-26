"""Cross-tick direct-pool quote ladder, piecewise curve replay, and fill comparison.

Extends single-tick direct ETH/rETH quoting (:mod:`oasis_agent.fastpath.reth_direct_quotes` and
:mod:`oasis_agent.fastpath.reth_quote_ladder`) across verified initialized ticks for the three
canonical Ethereum Mainnet direct ETH/rETH pools:

- Ekubo Core ``0x964a1828…`` (Q128 fixed-point, ``tick_spacing = 1000``, contiguous verified
  adjacent tick segments in descending tick order)
- Uniswap v4 ``0xc1acf514…`` (Q96 fixed-point, ``lp_fee = 20_500``, ``tick_spacing = 205``)
- Uniswap v4 ``0xe8cd99d0…`` (Q96 fixed-point, ``lp_fee = 500``, ``tick_spacing = 10``)

Uniswap v4 stepping reproduces ``@uniswap/v4-core`` 1.0.2 ``Pool.swap``,
``SwapMath.computeSwapStep``, ``TickBitmap.nextInitializedTickWithinOneWord``, and
``ProtocolFeeLibrary.calculateSwapFee`` in 100% pure Python ``int`` arithmetic (0-wei exact,
zero floats, fail-closed on invalid/non-aligned/out-of-order/non-contiguous ticks or invalid
cumulative liquidity transitions).

Zero network, RPC, key, signing, or broadcast authority. Every plan, ladder, quote, and fill
comparison locks ``execution_eligible = False``, ``release_permitted = False``, and
``promotion_evaluated = False`` while preserving the strict 5 bps gate separation between
pre-issued fixed levels (``matched``) and frozen multi-tick curves (``curve_paired``,
``counts_toward_threshold = False``).
"""

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final

from oasis_agent.fastpath.cl_depth_quote import (
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_MAX_PROTOCOL_FEE,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_probe import (
    CANONICAL_RETH_VENUES,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    MANTISSA_MASK,
    UINT128_MAX,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import amount0_delta, amount1_delta, sqrt_price_at_tick

MULTITICK_LADDER_SCHEMA: Final[str] = "reth_direct_multitick_ladder.v1"
MULTITICK_PLAN_SCHEMA: Final[str] = "reth_direct_multitick_plan.v1"
MULTITICK_ALGORITHM: Final[str] = "multitick_exact_output_ceil.v1"
MULTITICK_COVERAGE: Final[str] = "piecewise_verified_tick_segments_exact_ceil"
MULTITICK_BOUNDARY_STATUS: Final[str] = "multi_tick_boundary"

THRESHOLD_BPS: Final[int] = 5
MIN_TICKS_PER_POOL: Final[int] = 1
MAX_TICKS_PER_POOL: Final[int] = 64
DEFAULT_MAX_TICKS_PER_POOL: Final[int] = 8
MAX_BISECTIONS: Final[int] = 127
_MAX_FROZEN_SEGMENTS: Final[int] = 512

_INT128_BOUND: Final[int] = 1 << 127
_INT128_MAX: Final[int] = _INT128_BOUND - 1
_UINT256_BOUND: Final[int] = 1 << 256
_Q64: Final[int] = 1 << 64
_Q96: Final[int] = 1 << 96

_POOLS: Final[tuple[tuple[str, str, str, str, int], ...]] = tuple(
    sorted(
        (pool_id, venue, protocol, address, spacing)
        for venue, protocol, address, pool_id, spacing in CANONICAL_RETH_VENUES
        if pool_id is not None
    )
)
_POOL_BY_ID: Final[dict[str, tuple[str, str, str, str, int]]] = {item[0]: item for item in _POOLS}
_LP_FEES: Final[dict[str, int]] = {
    UNIV4_C1ACF514_POOL_ID: 20_500,
    UNIV4_E8CD99D0_POOL_ID: 500,
}

_POSITIVE_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]*")
_NONNEG_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_TX_HASH_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{64}")


class _Unavailable(Exception):
    """Stable local fail-closed reason for an unquotable direct pool."""


@dataclass(frozen=True, slots=True)
class _ParsedTick:
    tick: int
    liquidity_net: int
    initialized: bool


@dataclass(frozen=True, slots=True)
class _TickSegment:
    tick_lower: int
    tick_upper: int
    sqrt_price_start: int
    sqrt_price_end: int
    liquidity: int
    fee_num: int
    fee_den: int
    fraction_bits: int
    crosses_initialized: bool
    lower_liquidity_net: int
    verified_lower_boundary: bool

    def to_frozen_dict(self) -> dict[str, Any]:
        return {
            "tick_lower": self.tick_lower,
            "tick_upper": self.tick_upper,
            "sqrt_price_start": str(self.sqrt_price_start),
            "sqrt_price_end": str(self.sqrt_price_end),
            "liquidity": str(self.liquidity),
            "fee_num": str(self.fee_num),
            "fee_den": str(self.fee_den),
            "fraction_bits": str(self.fraction_bits),
        }


@dataclass(frozen=True, slots=True)
class _ValidatedPool:
    pool_id: str
    venue: str
    protocol: str
    address: str
    spacing: int
    tick: int
    sqrt_price: int
    liquidity: int
    fee_num: int
    fee_den: int
    fraction_bits: int
    ekubo_guard: int


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _strict_int(
    value: object, name: str, *, low: int | None = None, high: int | None = None
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be a strict int")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}")
    return value


def _decimal(value: object, bits: int = 127) -> int:
    if (
        type(value) is not str
        or len(value) > 64
        or _POSITIVE_DECIMAL_RE.fullmatch(value) is None
        or int(value) >= 1 << bits
    ):
        raise ValueError("invalid positive decimal integer")
    return int(value)


def _nonneg_decimal(value: object, bits: int = 128) -> int:
    if (
        type(value) is not str
        or len(value) > 64
        or _NONNEG_DECIMAL_RE.fullmatch(value) is None
        or int(value) >= 1 << bits
    ):
        raise ValueError("invalid non-negative decimal integer")
    return int(value)


def _checked_sizes(sizes: Sequence[int]) -> tuple[int, ...]:
    if type(sizes) not in (tuple, list) or not 2 <= len(sizes) <= 32:
        raise ValueError("expected 2..32 strictly increasing positive int128 amounts")
    items = tuple(sizes)
    if any(type(n) is not int or not 0 < n < _INT128_BOUND for n in items):
        raise ValueError("expected 2..32 strictly increasing positive int128 amounts")
    if tuple(sorted(set(items))) != items:
        raise ValueError("expected 2..32 strictly increasing positive int128 amounts")
    return items


def _pool_int(pool: Mapping[str, Any], key: str, low: int, high: int) -> int:
    value = pool.get(key)
    if type(value) is not int or not low <= value <= high:
        raise _Unavailable("invalid_pool_state")
    return value


def _ekubo_price_and_guard(raw: int, tick: int) -> tuple[int, int]:
    if not EKUBO_MIN_TICK <= tick < EKUBO_MAX_TICK:
        raise _Unavailable("invalid_pool_state")
    if (raw & MANTISSA_MASK) < 1 << 62:
        raise _Unavailable("invalid_pool_state")
    price = ekubo_to_fixed_x128(raw)
    upper = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    guard = (1 << (2 + 32 * (raw >> 94))) + _ceil_div(3 * upper, 10**20)
    if not ekubo_tick_to_fixed_sqrt_ratio_x128(tick) + guard < price < upper - guard:
        raise _Unavailable("tick_price_mismatch")
    return price, guard


def _validate_pool_state(pool_state: object) -> _ValidatedPool:
    if not isinstance(pool_state, Mapping):
        raise _Unavailable("invalid_pool_state")
    pid = pool_state.get("pool_id")
    if type(pid) is not str or pid not in _POOL_BY_ID:
        raise _Unavailable("unknown_pool")
    pool_id, venue, protocol, address, spacing = _POOL_BY_ID[pid]
    if (
        pool_state.get("venue") != venue
        or pool_state.get("protocol", protocol) != protocol
        or pool_state.get("address") != address
        or pool_state.get("orientation") != "eth_reth"
    ):
        raise _Unavailable("pool_identity_mismatch")
    _pool_int(pool_state, "tick_spacing", spacing, spacing)
    if pool_state.get("usable") is not True or pool_state.get("status") != "ok":
        raise _Unavailable("pool_unusable")
    liquidity = _pool_int(pool_state, "liquidity", 0, UINT128_MAX)

    if protocol == "ekubo":
        fee_u64 = EKUBO_ETH_RETH_FEE_U64
        _pool_int(pool_state, "fee_u64", fee_u64, fee_u64)
        raw = _pool_int(pool_state, "sqrt_ratio_raw", 1, (1 << 96) - 1)
        tick = _pool_int(pool_state, "tick", EKUBO_MIN_TICK, EKUBO_MAX_TICK - 1)
        price, guard = _ekubo_price_and_guard(raw, tick)
        _pool_int(pool_state, "fixed_sqrt_ratio_x128", price, price)
        return _ValidatedPool(
            pool_id=pool_id,
            venue=venue,
            protocol=protocol,
            address=address,
            spacing=spacing,
            tick=tick,
            sqrt_price=price,
            liquidity=liquidity,
            fee_num=fee_u64,
            fee_den=_Q64,
            fraction_bits=128,
            ekubo_guard=guard,
        )

    lp = _LP_FEES[pool_id]
    _pool_int(pool_state, "fee_pips", lp, lp)
    _pool_int(pool_state, "lp_fee_pips", lp, lp)
    protocol_fee = _pool_int(pool_state, "protocol_fee", 0, (1 << 24) - 1)
    if max(protocol_fee & 0xFFF, protocol_fee >> 12) > UNIV4_MAX_PROTOCOL_FEE:
        raise _Unavailable("invalid_protocol_fee")
    swap_fee = calculate_univ4_swap_fee(lp, protocol_fee, zero_for_one=True)
    if swap_fee >= FEE_PIPS_DENOMINATOR:
        raise _Unavailable("invalid_protocol_fee")
    _pool_int(pool_state, "swap_fee_pips", swap_fee, swap_fee)
    price = _pool_int(pool_state, "sqrt_price_x96", 1, (1 << 160) - 1)
    tick = _pool_int(pool_state, "tick", UNISWAP_MIN_TICK, UNISWAP_MAX_TICK - 1)
    if not sqrt_price_at_tick(tick) <= price < sqrt_price_at_tick(tick + 1):
        raise _Unavailable("tick_price_mismatch")
    return _ValidatedPool(
        pool_id=pool_id,
        venue=venue,
        protocol=protocol,
        address=address,
        spacing=spacing,
        tick=tick,
        sqrt_price=price,
        liquidity=liquidity,
        fee_num=swap_fee,
        fee_den=FEE_PIPS_DENOMINATOR,
        fraction_bits=96,
        ekubo_guard=0,
    )


def _parse_initialized_ticks(
    pool: _ValidatedPool,
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    *,
    max_ticks: int,
) -> tuple[_ParsedTick, ...]:
    if isinstance(initialized_ticks, (str, bytes, bytearray)) or not isinstance(
        initialized_ticks, Sequence
    ):
        raise _Unavailable("invalid_tick_data")
    if len(initialized_ticks) > max_ticks:
        raise _Unavailable("too_many_ticks")

    is_ekubo = pool.protocol == "ekubo"
    min_tick = EKUBO_MIN_TICK if is_ekubo else UNISWAP_MIN_TICK
    max_tick = EKUBO_MAX_TICK if is_ekubo else UNISWAP_MAX_TICK
    active_lower = (pool.tick // pool.spacing) * pool.spacing

    parsed: list[_ParsedTick] = []
    prev_tick: int | None = None
    sim_liq = pool.liquidity

    for entry in initialized_ticks:
        if isinstance(entry, TickLiquidityDelta):
            t_val = entry.tick
            net_val = entry.liquidity_net
            init_flag = True
            gross_val: int | None = None
        elif isinstance(entry, Mapping):
            raw_tick = entry.get("tick")
            raw_net = entry.get("liquidity_net")
            if type(raw_tick) is not int or type(raw_net) is not int:
                raise _Unavailable("invalid_tick_data")
            t_val = raw_tick
            net_val = raw_net
            raw_init = entry.get("initialized", True)
            if type(raw_init) is not bool:
                raise _Unavailable("invalid_tick_data")
            init_flag = raw_init
            raw_gross = entry.get("liquidity_gross")
            if raw_gross is not None:
                if type(raw_gross) is not int or not 0 <= raw_gross <= UINT128_MAX:
                    raise _Unavailable("invalid_tick_data")
                gross_val = raw_gross
            else:
                gross_val = None
        else:
            raise _Unavailable("invalid_tick_data")

        if not min_tick <= t_val <= max_tick:
            raise _Unavailable("non_aligned_tick")
        if t_val % pool.spacing != 0:
            raise _Unavailable("non_aligned_tick")
        # int128.min cannot be negated safely in Pool.sol crossTick.
        if not -_INT128_MAX <= net_val <= _INT128_MAX:
            raise _Unavailable("invalid_tick_data")
        if not init_flag:
            if not is_ekubo or net_val != 0 or (gross_val is not None and gross_val != 0):
                raise _Unavailable("invalid_tick_data")
        elif gross_val is not None and (gross_val == 0 or abs(net_val) > gross_val):
            raise _Unavailable("invalid_tick_data")

        if t_val > active_lower:
            raise _Unavailable("out_of_order_ticks")
        if prev_tick is not None and t_val >= prev_tick:
            raise _Unavailable("out_of_order_ticks")

        if is_ekubo:
            expected_tick = active_lower - len(parsed) * pool.spacing
            if t_val != expected_tick:
                raise _Unavailable("non_contiguous_ticks")

        next_liq = sim_liq - net_val
        if next_liq < 0 or next_liq > UINT128_MAX:
            raise _Unavailable("invalid_liquidity_transition")
        sim_liq = next_liq
        prev_tick = t_val
        parsed.append(_ParsedTick(tick=t_val, liquidity_net=net_val, initialized=init_flag))

    return tuple(parsed)


def _build_verified_segments(
    pool: _ValidatedPool,
    ticks: tuple[_ParsedTick, ...],
) -> tuple[tuple[_TickSegment, ...], int, int]:
    """Construct exact descending segments matching on-chain step boundaries.

    Returns ``(segments, initial_ticks_crossed, initial_liquidity)`` where
    ``initial_ticks_crossed`` is ``1`` only when the pool begins exactly on an
    initialized lower tick boundary ``sqrt_price == sqrt_price_at_tick(t_0)``
    (in which case ``Pool.swap`` crosses ``t_0`` with 0 delta before stepping downward).
    """
    is_ekubo = pool.protocol == "ekubo"
    min_tick = EKUBO_MIN_TICK if is_ekubo else UNISWAP_MIN_TICK
    active_lower = (pool.tick // pool.spacing) * pool.spacing
    if active_lower < min_tick:
        raise _Unavailable(MULTITICK_BOUNDARY_STATUS)

    if not ticks:
        if is_ekubo:
            end_price = ekubo_tick_to_fixed_sqrt_ratio_x128(active_lower) + pool.ekubo_guard
            if pool.sqrt_price <= end_price:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
        else:
            end_price = sqrt_price_at_tick(active_lower)
            if pool.sqrt_price <= end_price:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
        seg = _TickSegment(
            tick_lower=active_lower,
            tick_upper=pool.tick,
            sqrt_price_start=pool.sqrt_price,
            sqrt_price_end=end_price,
            liquidity=pool.liquidity,
            fee_num=pool.fee_num,
            fee_den=pool.fee_den,
            fraction_bits=pool.fraction_bits,
            crosses_initialized=False,
            lower_liquidity_net=0,
            verified_lower_boundary=False,
        )
        return (seg,), 0, pool.liquidity

    segments: list[_TickSegment] = []
    cur_tick = pool.tick
    cur_price = pool.sqrt_price
    cur_liq = pool.liquidity
    init_crossed = 0

    if is_ekubo:
        for entry in ticks:
            end_price = ekubo_tick_to_fixed_sqrt_ratio_x128(entry.tick)
            if cur_price < end_price:
                raise _Unavailable("tick_price_mismatch")
            if cur_price == end_price:
                cur_liq -= entry.liquidity_net
                cur_tick = entry.tick - 1
                if entry.initialized:
                    init_crossed += 1
                continue
            segments.append(
                _TickSegment(
                    tick_lower=entry.tick,
                    tick_upper=cur_tick if not segments else segments[-1].tick_lower,
                    sqrt_price_start=cur_price,
                    sqrt_price_end=end_price,
                    liquidity=cur_liq,
                    fee_num=pool.fee_num,
                    fee_den=pool.fee_den,
                    fraction_bits=pool.fraction_bits,
                    crosses_initialized=entry.initialized,
                    lower_liquidity_net=entry.liquidity_net,
                    verified_lower_boundary=True,
                )
            )
            cur_price = end_price
            cur_liq -= entry.liquidity_net
            cur_tick = entry.tick - 1
        if not segments:
            raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
        return tuple(segments), init_crossed, cur_liq

    # Uniswap v4: mirror TickBitmap.nextInitializedTickWithinOneWord(tick, spacing, lte=true)
    # exactly, including uninitialized 256-tick word boundary splits so Pool.swap rounding
    # matches to 0 wei even across bitmap word boundaries.
    idx = 0
    num_ticks = len(ticks)
    while idx < num_ticks:
        if len(segments) >= _MAX_FROZEN_SEGMENTS:
            raise _Unavailable("too_many_segments")
        compressed = cur_tick // pool.spacing
        word_pos = compressed >> 8
        word_min_tick = max(UNISWAP_MIN_TICK, (word_pos << 8) * pool.spacing)
        next_entry = ticks[idx]

        if next_entry.tick >= word_min_tick:
            step_tick = next_entry.tick
            step_init = True
            step_net = next_entry.liquidity_net
            idx += 1
        else:
            step_tick = word_min_tick
            step_init = False
            step_net = 0

        end_price = sqrt_price_at_tick(step_tick)
        if cur_price < end_price:
            raise _Unavailable("tick_price_mismatch")
        if cur_price == end_price:
            if step_init:
                cur_liq -= step_net
                init_crossed += 1
            cur_tick = step_tick - 1
            continue

        seg_upper = pool.tick if not segments else segments[-1].tick_lower
        segments.append(
            _TickSegment(
                tick_lower=step_tick,
                tick_upper=seg_upper,
                sqrt_price_start=cur_price,
                sqrt_price_end=end_price,
                liquidity=cur_liq,
                fee_num=pool.fee_num,
                fee_den=pool.fee_den,
                fraction_bits=pool.fraction_bits,
                crosses_initialized=step_init,
                lower_liquidity_net=step_net,
                verified_lower_boundary=True,
            )
        )
        cur_price = end_price
        if step_init:
            cur_liq -= step_net
        cur_tick = step_tick - 1

    if not segments:
        raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
    return tuple(segments), init_crossed, cur_liq


def _tick_at_sqrt_price(
    sqrt_price: int,
    *,
    is_ekubo: bool,
    lo: int,
    hi: int,
) -> int:
    tick_fn = ekubo_tick_to_fixed_sqrt_ratio_x128 if is_ekubo else sqrt_price_at_tick
    low = lo
    high = hi
    while low < high:
        mid = (low + high + 1) // 2
        if tick_fn(mid) <= sqrt_price:
            low = mid
        else:
            high = mid - 1
    return low


def _step_segment_cost(
    *,
    is_ekubo: bool,
    sqrt_start: int,
    sqrt_next: int,
    liquidity: int,
    fee_num: int,
    fee_den: int,
) -> int:
    if is_ekubo:
        net = _ceil_div((liquidity << 128) * (sqrt_start - sqrt_next), sqrt_start * sqrt_next)
    else:
        net = amount0_delta(sqrt_next, sqrt_start, liquidity, round_up=True)
    return net + _ceil_div(net * fee_num, fee_den - fee_num)


def _walk_segments_exact_out(
    segments: Sequence[_TickSegment],
    reth_out_wei: int,
    *,
    is_ekubo: bool,
    initial_ticks_crossed: int = 0,
) -> tuple[int, int, int, int, int]:
    """Walk descending segments for ``reth_out_wei`` exact output.

    Returns ``(eth_in_wei, ticks_crossed, final_tick, final_sqrt_price, segments_used)``.
    Raises ``_Unavailable(MULTITICK_BOUNDARY_STATUS)`` if verified ticks are exhausted or
    an unverified boundary is touched.
    """
    remaining = reth_out_wei
    total_eth_in = 0
    ticks_crossed = initial_ticks_crossed
    segments_used = 0
    final_tick = segments[0].tick_upper
    final_sqrt_price = segments[0].sqrt_price_start

    for seg in segments:
        if remaining == 0:
            break
        segments_used += 1
        liq = seg.liquidity
        p_start = seg.sqrt_price_start
        p_end = seg.sqrt_price_end

        if liq == 0:
            if not seg.verified_lower_boundary:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
            final_sqrt_price = p_end
            if seg.crosses_initialized:
                ticks_crossed += 1
            final_tick = seg.tick_lower - 1
            continue

        if is_ekubo:
            step_cap = (liq * (p_start - p_end)) >> 128
        else:
            step_cap = amount1_delta(p_end, p_start, liq, round_up=False)

        if not seg.verified_lower_boundary:
            if remaining >= step_cap:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
            delta = _ceil_div(remaining << seg.fraction_bits, liq)
            p_next = p_start - delta
            if p_next <= p_end:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
            total_eth_in += _step_segment_cost(
                is_ekubo=is_ekubo,
                sqrt_start=p_start,
                sqrt_next=p_next,
                liquidity=liq,
                fee_num=seg.fee_num,
                fee_den=seg.fee_den,
            )
            remaining = 0
            final_sqrt_price = p_next
            final_tick = _tick_at_sqrt_price(
                p_next,
                is_ekubo=is_ekubo,
                lo=seg.tick_lower,
                hi=seg.tick_upper,
            )
            break

        if remaining >= step_cap:
            p_next = p_end
            remaining -= step_cap
        else:
            delta = _ceil_div(remaining << seg.fraction_bits, liq)
            p_next = p_start - delta
            if p_next < p_end or p_next <= 0:
                raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
            remaining = 0

        total_eth_in += _step_segment_cost(
            is_ekubo=is_ekubo,
            sqrt_start=p_start,
            sqrt_next=p_next,
            liquidity=liq,
            fee_num=seg.fee_num,
            fee_den=seg.fee_den,
        )
        final_sqrt_price = p_next
        if p_next == p_end:
            if seg.crosses_initialized:
                ticks_crossed += 1
            final_tick = seg.tick_lower - 1
        else:
            final_tick = _tick_at_sqrt_price(
                p_next,
                is_ekubo=is_ekubo,
                lo=seg.tick_lower,
                hi=seg.tick_upper,
            )

    if remaining != 0:
        raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
    if not 0 < total_eth_in < _INT128_BOUND:
        raise _Unavailable("amount_out_of_range")
    return total_eth_in, ticks_crossed, final_tick, final_sqrt_price, segments_used


def multitick_ladder_plan(
    probe_wei: int,
    sizes_wei: Sequence[int] = STANDARD_SIZES_WEI,
    *,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Pre-declare exact sizes, tick budget, and piecewise curve rules before observing fills."""
    probe = _strict_int(probe_wei, "probe_wei", low=1, high=_INT128_MAX)
    checked_sizes = _checked_sizes(sizes_wei)
    max_ticks = _strict_int(
        max_ticks_per_pool,
        "max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    amounts = _checked_sizes(tuple(sorted({probe, *checked_sizes})))
    plan: dict[str, Any] = {
        "schema": MULTITICK_PLAN_SCHEMA,
        "probe_size_reth_wei": str(probe),
        "sizes_wei": [str(n) for n in amounts],
        "max_ticks_per_pool": max_ticks,
        "algorithm": MULTITICK_ALGORITHM,
        "coverage": MULTITICK_COVERAGE,
        "depth_limit": {
            "rule": "bisect_last_quote_to_first_multi_tick_boundary",
            "max_bisections": MAX_BISECTIONS,
            "next_wei_required": MULTITICK_BOUNDARY_STATUS,
            "counts_as_fixed_level": False,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    return {**plan, "plan_sha256": sha256_hex(canonical_json(plan))}


def quote_pool_multitick_exact_out(
    pool_state: Mapping[str, Any],
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    reth_out_wei: int,
    *,
    max_ticks: int = MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Exact-output cross-tick direct-pool quote for UniV4 and Ekubo ETH/rETH pools.

    Fails closed on invalid state, non-aligned ticks, non-contiguous or out-of-order ticks,
    invalid cumulative liquidity transitions (``L_after < 0`` or ``>= 2**128``), or exhausting
    verified ticks (``status: "multi_tick_boundary"`` — never extrapolates past the last
    verified initialized tick).
    """
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_UINT256_BOUND - 1)
    tick_limit = _strict_int(
        max_ticks,
        "max_ticks",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    raw_pid = pool_state.get("pool_id") if isinstance(pool_state, Mapping) else None
    raw_venue = pool_state.get("venue") if isinstance(pool_state, Mapping) else None
    base: dict[str, Any] = {
        "pool_id": raw_pid if type(raw_pid) is str else None,
        "venue": raw_venue if type(raw_venue) is str else None,
        "reth_out_wei": out,
        "eth_in_wei": None,
        "ticks_crossed": 0,
        "final_tick": None,
        "final_sqrt_price": None,
        "segments_used": 0,
        "status": "invalid_pool_state",
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    try:
        pool = _validate_pool_state(pool_state)
        base["pool_id"] = pool.pool_id
        base["venue"] = pool.venue
        parsed_ticks = _parse_initialized_ticks(pool, initialized_ticks, max_ticks=tick_limit)
        if out >= _INT128_BOUND:
            raise _Unavailable("amount_out_of_range")
        segments, init_crossed, _ = _build_verified_segments(pool, parsed_ticks)
        eth_in, crossed, final_tick, final_sqrt, segs_used = _walk_segments_exact_out(
            segments,
            out,
            is_ekubo=(pool.protocol == "ekubo"),
            initial_ticks_crossed=init_crossed,
        )
        return {
            **base,
            "eth_in_wei": eth_in,
            "ticks_crossed": crossed,
            "final_tick": final_tick,
            "final_sqrt_price": final_sqrt,
            "segments_used": segs_used,
            "status": "quoted",
        }
    except _Unavailable as error:
        return {**base, "status": str(error)}


def _parse_frozen_segments(
    pool_id: str,
    raw_segments: object,
) -> tuple[list[_TickSegment], bool]:
    if not isinstance(raw_segments, (list, tuple)) or type(raw_segments) not in (list, tuple):
        raise ValueError("invalid frozen segments")
    if not 1 <= len(raw_segments) <= _MAX_FROZEN_SEGMENTS:
        raise ValueError("invalid frozen segments")
    _, _, protocol, _, spacing = _POOL_BY_ID[pool_id]
    is_ekubo = protocol == "ekubo"
    expected_bits = 128 if is_ekubo else 96
    expected_den = _Q64 if is_ekubo else FEE_PIPS_DENOMINATOR
    price_bits = 192 if is_ekubo else 160
    min_tick = EKUBO_MIN_TICK if is_ekubo else UNISWAP_MIN_TICK
    max_tick = EKUBO_MAX_TICK if is_ekubo else UNISWAP_MAX_TICK
    if not is_ekubo:
        lp = _LP_FEES[pool_id]
        max_v4_fee = calculate_univ4_swap_fee(lp, UNIV4_MAX_PROTOCOL_FEE, zero_for_one=True)
    else:
        lp = 0
        max_v4_fee = 0

    parsed: list[_TickSegment] = []
    first_fee: int | None = None
    prev_lower: int | None = None
    prev_end_price: int | None = None

    for idx, item in enumerate(raw_segments):
        if not isinstance(item, Mapping):
            raise ValueError("segment must be a mapping")
        tick_lower = _strict_int(item.get("tick_lower"), "tick_lower", low=min_tick, high=max_tick)
        tick_upper = _strict_int(item.get("tick_upper"), "tick_upper", low=min_tick, high=max_tick)
        if tick_lower % spacing != 0:
            raise ValueError("non-aligned segment tick_lower")
        sqrt_start = _decimal(item.get("sqrt_price_start"), price_bits)
        sqrt_end = _decimal(item.get("sqrt_price_end"), price_bits)
        if sqrt_start <= sqrt_end:
            raise ValueError("segment sqrt prices must strictly decrease")
        liquidity = _nonneg_decimal(item.get("liquidity"), 128)
        fee_num = _decimal(item.get("fee_num"), 64)
        if item.get("fraction_bits") != str(expected_bits) or item.get("fee_den") != str(
            expected_den
        ):
            raise ValueError("wrong segment curve units")
        if is_ekubo:
            if fee_num != EKUBO_ETH_RETH_FEE_U64:
                raise ValueError("invalid Ekubo segment fee")
        elif not lp <= fee_num <= max_v4_fee:
            raise ValueError("unreachable v4 segment fee")
        if first_fee is None:
            first_fee = fee_num
        elif fee_num != first_fee:
            raise ValueError("inconsistent fee_num across segments")

        if idx == 0:
            if tick_lower > tick_upper or tick_upper >= max_tick:
                raise ValueError("segment 0 tick bounds invalid")
            if is_ekubo:
                if len(raw_segments) > 1 and tick_lower != (tick_upper // spacing) * spacing:
                    raise ValueError("Ekubo multi-tick segments must start at active lower tick")
                lo_ref = ekubo_tick_to_fixed_sqrt_ratio_x128(tick_lower)
                hi_ref = ekubo_tick_to_fixed_sqrt_ratio_x128(tick_upper + 1)
                if not lo_ref <= sqrt_end < sqrt_start < hi_ref:
                    raise ValueError("Ekubo segment 0 sqrt prices inconsistent with ticks")
                if len(raw_segments) > 1 and sqrt_end != lo_ref:
                    raise ValueError("Ekubo multi-tick segment 0 end price mismatch")
            else:
                if sqrt_end != sqrt_price_at_tick(tick_lower):
                    raise ValueError("v4 segment 0 end price mismatch")
                if (
                    not sqrt_price_at_tick(tick_upper)
                    <= sqrt_start
                    < sqrt_price_at_tick(tick_upper + 1)
                ):
                    raise ValueError("v4 segment 0 start price inconsistent with tick_upper")
        else:
            if tick_upper != prev_lower or tick_lower >= tick_upper:
                raise ValueError("non-contiguous or out-of-order segment ticks")
            if sqrt_start != prev_end_price:
                raise ValueError("non-contiguous segment sqrt prices")
            if is_ekubo:
                if tick_upper - tick_lower != spacing:
                    raise ValueError("Ekubo segments must be contiguous tick spacings")
                if sqrt_end != ekubo_tick_to_fixed_sqrt_ratio_x128(tick_lower):
                    raise ValueError("Ekubo segment end price mismatch")
            elif sqrt_end != sqrt_price_at_tick(tick_lower):
                raise ValueError("v4 segment end price mismatch")

        parsed.append(
            _TickSegment(
                tick_lower=tick_lower,
                tick_upper=tick_upper,
                sqrt_price_start=sqrt_start,
                sqrt_price_end=sqrt_end,
                liquidity=liquidity,
                fee_num=fee_num,
                fee_den=expected_den,
                fraction_bits=expected_bits,
                crosses_initialized=False,
                lower_liquidity_net=0,
                verified_lower_boundary=True,
            )
        )
        prev_lower = tick_lower
        prev_end_price = sqrt_end

    return parsed, is_ekubo


def _eval_parsed_segments(
    segments: Sequence[_TickSegment],
    reth_out_wei: int,
    *,
    is_ekubo: bool,
) -> tuple[int, bool]:
    """Evaluate frozen segments and return ``(eth_in_wei, touched_final_boundary)``."""
    remaining = reth_out_wei
    total_eth_in = 0
    touched_final_boundary = False
    last_index = len(segments) - 1

    for idx, seg in enumerate(segments):
        if remaining == 0:
            break
        liq = seg.liquidity
        p_start = seg.sqrt_price_start
        p_end = seg.sqrt_price_end
        if liq == 0:
            if idx == last_index:
                touched_final_boundary = True
            continue
        if is_ekubo:
            step_cap = (liq * (p_start - p_end)) >> 128
        else:
            step_cap = amount1_delta(p_end, p_start, liq, round_up=False)

        if remaining >= step_cap:
            p_next = p_end
            remaining -= step_cap
        else:
            delta = _ceil_div(remaining << seg.fraction_bits, liq)
            p_next = p_start - delta
            if p_next < p_end or p_next <= 0:
                raise ValueError("invalid frozen curve step")
            remaining = 0

        total_eth_in += _step_segment_cost(
            is_ekubo=is_ekubo,
            sqrt_start=p_start,
            sqrt_next=p_next,
            liquidity=liq,
            fee_num=seg.fee_num,
            fee_den=seg.fee_den,
        )
        if idx == last_index and p_next == p_end:
            touched_final_boundary = True

    if remaining != 0:
        raise ValueError("amount exceeds frozen curve verified tick capacity")
    if not 0 < total_eth_in < _INT128_BOUND:
        raise ValueError("out-of-range ETH input")
    return total_eth_in, touched_final_boundary


def evaluate_frozen_multitick_curve(
    pool_id: str,
    frozen_pool_curve: Mapping[str, Any],
    reth_out_wei: int,
) -> int:
    """Evaluate a fill size strictly inside ``(lower_reth_wei, upper_bound]`` using frozen segments.

    ``upper_bound`` is ``multi_tick_depth_limit["reth_out_wei"]`` when present, otherwise
    ``upper_reth_wei``. Performs zero linear interpolation and zero extrapolation, applying the
    exact same integer rounding on every piecewise segment as
    :func:`quote_pool_multitick_exact_out`.
    """
    if type(pool_id) is not str or pool_id not in _POOL_BY_ID:
        raise ValueError("unknown pool_id")
    if not isinstance(frozen_pool_curve, Mapping):
        raise ValueError("frozen_pool_curve must be a mapping")
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_INT128_MAX)

    lower = _decimal(frozen_pool_curve.get("lower_reth_wei"))
    upper_level = _decimal(frozen_pool_curve.get("upper_reth_wei"))
    if lower > upper_level:
        raise ValueError("curve lower_reth_wei exceeds upper_reth_wei")

    segments, is_ekubo = _parse_frozen_segments(pool_id, frozen_pool_curve.get("segments"))

    depth_limit = frozen_pool_curve.get("multi_tick_depth_limit")
    if depth_limit is not None:
        if not isinstance(depth_limit, Mapping):
            raise ValueError("invalid multi_tick_depth_limit")
        limit = _decimal(depth_limit.get("reth_out_wei"))
        limit_cost = _decimal(depth_limit.get("eth_in_wei"))
        next_wei = _decimal(depth_limit.get("next_reth_out_wei"))
        if (
            limit <= upper_level
            or next_wei != limit + 1
            or depth_limit.get("next_status") != MULTITICK_BOUNDARY_STATUS
        ):
            raise ValueError("inconsistent multi_tick_depth_limit bounds")
        computed_limit_cost, _ = _eval_parsed_segments(segments, limit, is_ekubo=is_ekubo)
        if computed_limit_cost != limit_cost:
            raise ValueError("frozen curve disagrees with multi_tick_depth_limit cost")
        # Verify limit + 1 genuinely exhausts the verified segments or hits the final boundary.
        try:
            _, next_hit_boundary = _eval_parsed_segments(segments, limit + 1, is_ekubo=is_ekubo)
        except ValueError:
            next_hit_boundary = True
        if not next_hit_boundary:
            raise ValueError("multi_tick_depth_limit does not match verified segment boundary")
        effective_upper = limit
        upper_cost = limit_cost
    else:
        effective_upper = upper_level
        upper_cost, _ = _eval_parsed_segments(segments, upper_level, is_ekubo=is_ekubo)

    if not lower < out <= effective_upper:
        raise ValueError("reth_out_wei outside frozen curve domain (lower_reth_wei, upper_bound]")

    lower_cost, _ = _eval_parsed_segments(segments, lower, is_ekubo=is_ekubo)
    cost, _ = _eval_parsed_segments(segments, out, is_ekubo=is_ekubo)
    if not lower_cost <= cost <= upper_cost:
        raise ValueError("non-monotone frozen multi-tick curve")
    return cost


def _bisect_multitick_depth_limit(
    pool_state: Mapping[str, Any],
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    lower: int,
    upper: int,
    *,
    max_ticks: int,
) -> dict[str, str] | None:
    """Bisect during ladder capture between last quoted level and first boundary level."""
    low, high = lower, upper
    cost: int | None = None
    for _ in range(MAX_BISECTIONS):
        if high - low <= 1:
            break
        mid = (low + high) // 2
        row = quote_pool_multitick_exact_out(
            pool_state, initialized_ticks, mid, max_ticks=max_ticks
        )
        if row["status"] == "quoted" and type(row["eth_in_wei"]) is int:
            low = mid
            cost = row["eth_in_wei"]
        elif row["status"] == MULTITICK_BOUNDARY_STATUS:
            high = mid
        else:
            return None
    if cost is None or high != low + 1:
        return None
    return {
        "reth_out_wei": str(low),
        "eth_in_wei": str(cost),
        "next_reth_out_wei": str(high),
        "next_status": MULTITICK_BOUNDARY_STATUS,
    }


def _quote_level_row(
    pool_id: str,
    venue: str,
    size_wei: int,
    matches: list[Mapping[str, Any]],
    ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    *,
    max_ticks: int,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pool_id": pool_id,
        "venue": venue,
        "reth_out_wei": str(size_wei),
        "eth_in_wei": None,
        "ticks_crossed": 0,
        "segments_used": 0,
        "final_tick": None,
        "final_sqrt_price": None,
        "status": "missing_pool",
    }
    if len(matches) != 1:
        row["status"] = "duplicate_pool" if matches else "missing_pool"
        return row
    quoted = quote_pool_multitick_exact_out(matches[0], ticks, size_wei, max_ticks=max_ticks)
    row["status"] = quoted["status"]
    if quoted["status"] == "quoted":
        row["eth_in_wei"] = str(quoted["eth_in_wei"])
        row["ticks_crossed"] = quoted["ticks_crossed"]
        row["segments_used"] = quoted["segments_used"]
        row["final_tick"] = quoted["final_tick"]
        row["final_sqrt_price"] = str(quoted["final_sqrt_price"])
    return row


def build_multitick_pool_ladder(
    pool_states: Sequence[Mapping[str, Any]],
    initialized_ticks_by_pool: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]],
    plan: Mapping[str, Any],
) -> dict[str, Any]:
    """Capture a canonical sealed multi-tick quote ladder with frozen piecewise tick segments."""
    if isinstance(pool_states, (str, bytes, bytearray, Mapping)) or not isinstance(
        pool_states, Sequence
    ):
        raise ValueError("pool_states must be a sequence of pool state mappings")
    if not isinstance(initialized_ticks_by_pool, Mapping):
        raise ValueError("initialized_ticks_by_pool must be a mapping")
    unknown_tick_pools = [pid for pid in initialized_ticks_by_pool if pid not in _POOL_BY_ID]
    if unknown_tick_pools:
        raise ValueError(f"unknown pool_id in initialized_ticks_by_pool: {unknown_tick_pools!r}")
    if not isinstance(plan, Mapping):
        raise ValueError("plan must be a mapping")

    texts = plan.get("sizes_wei")
    if type(texts) is not list or not 2 <= len(texts) <= 32:
        raise ValueError("invalid ladder plan sizes_wei")
    sizes = tuple(_decimal(text) for text in texts)
    probe = _decimal(plan.get("probe_size_reth_wei"))
    max_ticks = _strict_int(
        plan.get("max_ticks_per_pool"),
        "max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    if plan != multitick_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks):
        raise ValueError("invalid multitick ladder plan")

    matches_by_pool: dict[str, list[Mapping[str, Any]]] = {}
    for pool_id, venue, _, _, _ in _POOLS:
        matches_by_pool[pool_id] = [
            p
            for p in pool_states
            if isinstance(p, Mapping) and (p.get("pool_id") == pool_id or p.get("venue") == venue)
        ]

    levels: list[dict[str, Any]] = []
    for size in sizes:
        level_quotes = [
            _quote_level_row(
                pool_id,
                venue,
                size,
                matches_by_pool[pool_id],
                initialized_ticks_by_pool.get(pool_id, ()),
                max_ticks=max_ticks,
            )
            for pool_id, venue, _, _, _ in _POOLS
        ]
        levels.append({"reth_out_wei": str(size), "quotes": level_quotes})

    curves: dict[str, Any] = {}
    for index, (pool_id, _, _, _, _) in enumerate(_POOLS):
        fixed = [level["quotes"][index] for level in levels]
        quoted_rows = [row for row in fixed if row["status"] == "quoted"]
        if not quoted_rows:
            curves[pool_id] = None
            continue
        stop = len(quoted_rows)
        if any(row["status"] != "quoted" for row in fixed[:stop]):
            raise ValueError("quoted multi-tick levels must form a contiguous prefix")

        pool_state = matches_by_pool[pool_id][0]
        ticks_input = initialized_ticks_by_pool.get(pool_id, ())
        validated = _validate_pool_state(pool_state)
        parsed_ticks = _parse_initialized_ticks(validated, ticks_input, max_ticks=max_ticks)
        verified_segments, _, _ = _build_verified_segments(validated, parsed_ticks)

        depth_limit: dict[str, str] | None = None
        if stop < len(fixed) and all(
            row["status"] == MULTITICK_BOUNDARY_STATUS for row in fixed[stop:]
        ):
            depth_limit = _bisect_multitick_depth_limit(
                pool_state,
                ticks_input,
                sizes[stop - 1],
                sizes[stop],
                max_ticks=max_ticks,
            )

        curve: dict[str, Any] = {
            "lower_reth_wei": quoted_rows[0]["reth_out_wei"],
            "upper_reth_wei": quoted_rows[-1]["reth_out_wei"],
            "segments": [seg.to_frozen_dict() for seg in verified_segments],
            "multi_tick_depth_limit": depth_limit,
        }

        # Self-verify 0-wei agreement between frozen piecewise curve and every captured quote.
        parsed_frozen, is_ekubo = _parse_frozen_segments(pool_id, curve["segments"])
        first_cost, _ = _eval_parsed_segments(
            parsed_frozen, int(quoted_rows[0]["reth_out_wei"]), is_ekubo=is_ekubo
        )
        if str(first_cost) != quoted_rows[0]["eth_in_wei"]:
            raise ValueError("frozen curve disagrees with lower fixed quote")
        for row in quoted_rows[1:]:
            if (
                str(evaluate_frozen_multitick_curve(pool_id, curve, int(row["reth_out_wei"])))
                != row["eth_in_wei"]
            ):
                raise ValueError("frozen curve disagrees with a captured fixed quote")
        if depth_limit is not None and (
            str(evaluate_frozen_multitick_curve(pool_id, curve, int(depth_limit["reth_out_wei"])))
            != depth_limit["eth_in_wei"]
        ):
            raise ValueError("frozen curve disagrees with multi_tick_depth_limit")

        curves[pool_id] = curve

    ladder: dict[str, Any] = {
        "schema": MULTITICK_LADDER_SCHEMA,
        "plan_sha256": plan["plan_sha256"],
        "probe_size_reth_wei": str(probe),
        "max_ticks_per_pool": max_ticks,
        "levels": levels,
        "curves": curves,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    return {**ladder, "ladder_sha256": sha256_hex(canonical_json(ladder))}


def _verify_sealed_ladder(
    ladder: Mapping[str, Any],
    *,
    expected_plan_sha256: str | None = None,
) -> tuple[tuple[int, ...], int]:
    if not isinstance(ladder, Mapping):
        raise ValueError("ladder must be a mapping")
    if ladder.get("schema") != MULTITICK_LADDER_SCHEMA:
        raise ValueError("invalid multitick ladder schema")
    if (
        ladder.get("execution_eligible") is not False
        or ladder.get("release_permitted") is not False
        or ladder.get("promotion_evaluated") is not False
    ):
        raise ValueError("unauthorized authority flag in multitick ladder")

    digest = ladder.get("ladder_sha256")
    if type(digest) is not str or _HEX64_RE.fullmatch(digest) is None:
        raise ValueError("invalid ladder_sha256")
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        raise ValueError("tampered ladder_sha256")

    levels = ladder.get("levels")
    if type(levels) is not list or not 2 <= len(levels) <= 32:
        raise ValueError("invalid ladder levels")
    if any(not isinstance(level, Mapping) for level in levels):
        raise ValueError("every ladder level must be a mapping")
    sizes = tuple(_decimal(level.get("reth_out_wei")) for level in levels)
    if tuple(sorted(set(sizes))) != sizes:
        raise ValueError("ladder levels must be strictly increasing")
    probe = _decimal(ladder.get("probe_size_reth_wei"))
    if probe not in sizes:
        raise ValueError("probe_size_reth_wei missing from ladder levels")
    max_ticks = _strict_int(
        ladder.get("max_ticks_per_pool"),
        "max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    expected_plan = multitick_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)
    if ladder.get("plan_sha256") != expected_plan["plan_sha256"]:
        raise ValueError("ladder plan_sha256 mismatch")
    if expected_plan_sha256 is not None and ladder.get("plan_sha256") != expected_plan_sha256:
        raise ValueError("ladder plan_sha256 does not match expected_plan_sha256")

    curves = ladder.get("curves")
    if not isinstance(curves, Mapping) or set(curves) != set(_POOL_BY_ID):
        raise ValueError("invalid ladder curves map")

    canonical_pairs = [(pid, venue) for pid, venue, _, _, _ in _POOLS]
    for level in levels:
        quotes = level.get("quotes")
        if type(quotes) is not list or len(quotes) != len(_POOLS):
            raise ValueError("invalid level quotes")
        if any(not isinstance(q, Mapping) for q in quotes):
            raise ValueError("every level quote must be a mapping")
        if [(q.get("pool_id"), q.get("venue")) for q in quotes] != canonical_pairs:
            raise ValueError("level quotes violate canonical pool order")
        if any(q.get("reth_out_wei") != level["reth_out_wei"] for q in quotes):
            raise ValueError("level quote size mismatch")

    return sizes, max_ticks


def _ratio_dict(value: Fraction) -> dict[str, str]:
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def compare_multitick_quote_to_fill(
    ladder: Mapping[str, Any],
    pool_id: str,
    reth_out_wei: int,
    realized_eth_in_wei: int,
    *,
    tx_hash: str | None = None,
    expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Compare one realized direct fill against a pre-sealed multi-tick quote ladder.

    - Exact fixed rungs classify as ``status: "matched"``, ``quote_kind: "preissued"``,
      ``counts_toward_threshold: True`` (counts toward the unchanged 5 bps gate).
    - Fill sizes strictly inside verified frozen segments classify as
      ``status: "curve_paired"``, ``quote_kind: "frozen_curve"``,
      ``counts_toward_threshold: False`` (diagnostic only, never relaxes the 5 bps gate).
    - Always verifies ``ladder_sha256``, plan integrity, and authority flags fail-closed,
      and always returns ``execution_eligible: False``, ``release_permitted: False``,
      ``promotion_evaluated: False``.
    """
    sizes, _ = _verify_sealed_ladder(ladder, expected_plan_sha256=expected_plan_sha256)
    if type(pool_id) is not str or pool_id not in _POOL_BY_ID:
        raise ValueError("unknown pool_id")
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_INT128_MAX)
    realized = _strict_int(realized_eth_in_wei, "realized_eth_in_wei", low=1, high=_INT128_MAX)
    if tx_hash is not None and (type(tx_hash) is not str or _TX_HASH_RE.fullmatch(tx_hash) is None):
        raise ValueError("invalid tx_hash")

    levels = ladder["levels"]
    pool_index = [pid for pid, _, _, _, _ in _POOLS].index(pool_id)
    pool_rows = [level["quotes"][pool_index] for level in levels]

    # Verify quoted levels for this pool form a prefix with consistent frozen segments.
    quoted_costs: list[int] = []
    for pos, row in enumerate(pool_rows):
        if row.get("status") == "quoted":
            if pos != len(quoted_costs):
                raise ValueError("quoted levels for pool must form a contiguous prefix")
            quoted_costs.append(_decimal(row.get("eth_in_wei")))
        elif row.get("eth_in_wei") is not None:
            raise ValueError("non-quoted level cannot carry eth_in_wei")

    curve = ladder["curves"][pool_id]
    if quoted_costs:
        if not isinstance(curve, Mapping):
            raise ValueError("missing frozen curve for quoted pool")
        if curve.get("lower_reth_wei") != str(sizes[0]) or curve.get("upper_reth_wei") != str(
            sizes[len(quoted_costs) - 1]
        ):
            raise ValueError("frozen curve bounds disagree with quoted fixed levels")
        parsed_segs, is_ekubo = _parse_frozen_segments(pool_id, curve.get("segments"))
        for idx, fixed_cost in enumerate(quoted_costs):
            check_cost, _ = _eval_parsed_segments(parsed_segs, sizes[idx], is_ekubo=is_ekubo)
            if check_cost != fixed_cost:
                raise ValueError("frozen curve disagrees with fixed level quote")
    elif curve is not None:
        raise ValueError("unexpected frozen curve for pool with no quoted levels")

    common: dict[str, Any] = {
        "pool_id": pool_id,
        "tx_hash": tx_hash,
        "fill_match": "exact",
        "reth_out_wei": str(out),
        "realized_eth_in_wei": str(realized),
        "threshold_bps": THRESHOLD_BPS,
        "ladder_sha256": ladder["ladder_sha256"],
        "plan_sha256": ladder["plan_sha256"],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }

    right = bisect_left(sizes, out)
    if right < len(sizes) and sizes[right] == out:
        row = pool_rows[right]
        if row["status"] != "quoted":
            return {
                **common,
                "status": "unpriced",
                "quote_kind": "preissued",
                "counts_toward_threshold": False,
                "depth_status": row["status"],
                "predeclared_reth_out_wei": str(out),
                "quoted_eth_in_wei": None,
                "difference_wei": None,
                "absolute_error_bps": None,
                "within_5bps_threshold": None,
            }
        quoted = quoted_costs[right]
        ticks_crossed = _strict_int(
            row.get("ticks_crossed"), "ticks_crossed", low=0, high=MAX_TICKS_PER_POOL
        )
        diff = quoted - realized
        error = Fraction(abs(diff) * 10_000, realized)
        return {
            **common,
            "status": "matched",
            "quote_kind": "preissued",
            "counts_toward_threshold": True,
            "depth_status": "quoted",
            "predeclared_reth_out_wei": str(out),
            "quoted_eth_in_wei": str(quoted),
            "difference_wei": str(diff),
            "absolute_error_bps": _ratio_dict(error),
            "within_5bps_threshold": error <= THRESHOLD_BPS,
            "ticks_crossed": ticks_crossed,
        }

    # Not an exact pre-issued rung: attempt frozen piecewise curve pairing (diagnostic only).
    if not 0 < right < len(sizes) or curve is None or right > len(quoted_costs):
        depth_status = "outside_ladder" if not 0 < right < len(sizes) else MULTITICK_BOUNDARY_STATUS
        return {
            **common,
            "status": "unpriced",
            "quote_kind": "frozen_curve",
            "counts_toward_threshold": False,
            "depth_status": depth_status,
            "predeclared_reth_out_wei": None,
            "lower_reth_wei": str(sizes[right - 1]) if 0 < right < len(sizes) else None,
            "upper_reth_wei": str(sizes[right]) if 0 < right < len(sizes) else None,
            "upper_kind": None,
            "quoted_eth_in_wei": None,
            "difference_wei": None,
            "absolute_error_bps": None,
            "within_5bps_threshold": None,
        }

    lo = sizes[right - 1]
    if right == len(quoted_costs):
        depth_limit = curve.get("multi_tick_depth_limit")
        if depth_limit is None or any(
            row["status"] != MULTITICK_BOUNDARY_STATUS for row in pool_rows[right:]
        ):
            return {
                **common,
                "status": "unpriced",
                "quote_kind": "frozen_curve",
                "counts_toward_threshold": False,
                "depth_status": MULTITICK_BOUNDARY_STATUS,
                "predeclared_reth_out_wei": None,
                "lower_reth_wei": str(lo),
                "upper_reth_wei": str(sizes[right]),
                "upper_kind": None,
                "quoted_eth_in_wei": None,
                "difference_wei": None,
                "absolute_error_bps": None,
                "within_5bps_threshold": None,
            }
        limit = _decimal(depth_limit.get("reth_out_wei"))
        if not lo < limit < sizes[right]:
            raise ValueError("inconsistent multi_tick_depth_limit bracket")
        if out > limit:
            return {
                **common,
                "status": "unpriced",
                "quote_kind": "frozen_curve",
                "counts_toward_threshold": False,
                "depth_status": MULTITICK_BOUNDARY_STATUS,
                "predeclared_reth_out_wei": None,
                "lower_reth_wei": str(lo),
                "upper_reth_wei": str(limit),
                "upper_kind": "depth_limit",
                "quoted_eth_in_wei": None,
                "difference_wei": None,
                "absolute_error_bps": None,
                "within_5bps_threshold": None,
            }
        hi = limit
        upper_kind = "depth_limit"
    else:
        hi = sizes[right]
        upper_kind = "level"

    quoted = evaluate_frozen_multitick_curve(pool_id, curve, out)
    diff = quoted - realized
    error = Fraction(abs(diff) * 10_000, realized)
    return {
        **common,
        "status": "curve_paired",
        "quote_kind": "frozen_curve",
        "counts_toward_threshold": False,
        "depth_status": "quoted",
        "predeclared_reth_out_wei": None,
        "lower_reth_wei": str(lo),
        "upper_reth_wei": str(hi),
        "upper_kind": upper_kind,
        "quoted_eth_in_wei": str(quoted),
        "difference_wei": str(diff),
        "absolute_error_bps": _ratio_dict(error),
        "within_5bps_threshold": error <= THRESHOLD_BPS,
    }


__all__ = [
    "DEFAULT_MAX_TICKS_PER_POOL",
    "MAX_BISECTIONS",
    "MAX_TICKS_PER_POOL",
    "MIN_TICKS_PER_POOL",
    "MULTITICK_ALGORITHM",
    "MULTITICK_BOUNDARY_STATUS",
    "MULTITICK_COVERAGE",
    "MULTITICK_LADDER_SCHEMA",
    "MULTITICK_PLAN_SCHEMA",
    "STANDARD_SIZES_WEI",
    "THRESHOLD_BPS",
    "build_multitick_pool_ladder",
    "compare_multitick_quote_to_fill",
    "evaluate_frozen_multitick_curve",
    "multitick_ladder_plan",
    "quote_pool_multitick_exact_out",
]
