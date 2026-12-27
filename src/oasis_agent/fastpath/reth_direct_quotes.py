"""Offline single-interval ETH inputs for exact rETH outputs on three mainnet pools.

The caller binds the decoded shadow Multicall3 state to the intended parent block.
These estimates exclude gas and cannot establish settlement or execution eligibility.
"""

from collections.abc import Mapping, Sequence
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
from oasis_agent.fastpath.cl_tick_probe import (
    CANONICAL_RETH_VENUES,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    MANTISSA_MASK,
    ekubo_single_tick_eth_in_for_reth_out,
    ekubo_to_fixed_x128,
)
from oasis_agent.uniswap_v4.liquidity_math import amount0_delta, amount1_delta, sqrt_price_at_tick

_POOLS: Final = tuple(
    sorted(
        (pool_id, venue, protocol, address, spacing)
        for venue, protocol, address, pool_id, spacing in CANONICAL_RETH_VENUES
        if pool_id is not None
    )
)
_LP_FEES: Final = {UNIV4_C1ACF514_POOL_ID: 20_500, UNIV4_E8CD99D0_POOL_ID: 500}
_SPACING: Final = {pid: spacing for pid, _, _, _, spacing in _POOLS}


class _Unavailable(Exception):
    """A stable, local reason for leaving one ETH input unknown."""


def _integer(pool: Mapping[str, Any], key: str, low: int, high: int) -> int:
    value = pool.get(key)
    if type(value) is not int or not low <= value <= high:
        raise _Unavailable("invalid_pool_state")
    return value


def _ceil_div(n: int, d: int) -> int:
    return -(-n // d)


def _v4_price_matches_tick(
    price: int, tick: int, spacing: int, *, require_left_boundary: bool = False
) -> bool:
    # v4-core 1.0.2 Pool.swap records tickNext - 1 on a zeroForOne crossing.
    # TickBitmap returns a spacing multiple, and the pool already applied its delta.
    if not UNISWAP_MIN_TICK <= tick < UNISWAP_MAX_TICK:
        return False
    upper = sqrt_price_at_tick(tick + 1)
    if price == upper:
        return tick + 1 < UNISWAP_MAX_TICK and (tick + 1) % spacing == 0
    return not require_left_boundary and sqrt_price_at_tick(tick) <= price < upper


def _v4_input(pool: Mapping[str, Any], spacing: int, liquidity: int, out: int) -> int:
    lp = _LP_FEES[pool["pool_id"]]
    _integer(pool, "fee_pips", lp, lp)
    _integer(pool, "lp_fee_pips", lp, lp)
    protocol = _integer(pool, "protocol_fee", 0, (1 << 24) - 1)
    if max(protocol & 0xFFF, protocol >> 12) > UNIV4_MAX_PROTOCOL_FEE:
        raise _Unavailable("invalid_protocol_fee")
    fee = calculate_univ4_swap_fee(lp, protocol, zero_for_one=True)
    _integer(pool, "swap_fee_pips", fee, fee)

    price = _integer(pool, "sqrt_price_x96", 1, (1 << 160) - 1)
    tick = _integer(pool, "tick", UNISWAP_MIN_TICK, UNISWAP_MAX_TICK - 1)
    if not _v4_price_matches_tick(price, tick, spacing):
        raise _Unavailable("tick_price_mismatch")
    lower = tick // spacing * spacing
    if lower < UNISWAP_MIN_TICK:
        raise _Unavailable("active_tick_boundary")
    target = sqrt_price_at_tick(lower)
    # @uniswap/v4-core 1.0.2 SwapMath.computeSwapStep, exact out, zeroForOne.
    # Equality could select the target-price branch, which needs bitmap evidence.
    if out >= amount1_delta(target, price, liquidity, round_up=False):
        raise _Unavailable("active_tick_boundary")
    next_price = price - _ceil_div(out << 96, liquidity)
    if next_price <= target:
        raise _Unavailable("active_tick_boundary")
    net = amount0_delta(next_price, price, liquidity, round_up=True)
    return net + _ceil_div(net * fee, FEE_PIPS_DENOMINATOR - fee)


def _ekubo_price_and_guard(raw: int, tick: int) -> tuple[int, int]:
    if not EKUBO_MIN_TICK <= tick < EKUBO_MAX_TICK:
        raise _Unavailable("invalid_pool_state")
    if (raw & MANTISSA_MASK) < 1 << 62:
        raise _Unavailable("invalid_pool_state")
    price = ekubo_to_fixed_x128(raw)
    upper = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    # Allow one compact price increment plus the Q192 tick model's relative error.
    guard = (1 << (2 + 32 * (raw >> 94))) + _ceil_div(3 * upper, 10**20)
    if not ekubo_tick_to_fixed_sqrt_ratio_x128(tick) + guard < price < upper - guard:
        raise _Unavailable("tick_price_mismatch")
    return price, guard


def _ekubo_input(pool: Mapping[str, Any], spacing: int, liquidity: int, out: int) -> int:
    fee = EKUBO_ETH_RETH_FEE_U64
    _integer(pool, "fee_u64", fee, fee)
    raw = _integer(pool, "sqrt_ratio_raw", 1, (1 << 96) - 1)
    tick = _integer(pool, "tick", EKUBO_MIN_TICK, EKUBO_MAX_TICK - 1)
    price, guard = _ekubo_price_and_guard(raw, tick)
    _integer(pool, "fixed_sqrt_ratio_x128", price, price)
    lower = tick // spacing * spacing
    if lower < EKUBO_MIN_TICK:
        raise _Unavailable("active_tick_boundary")
    target = ekubo_tick_to_fixed_sqrt_ratio_x128(lower) + guard
    if out >= (liquidity * (price - target)) >> 128:
        raise _Unavailable("active_tick_boundary")
    amount = ekubo_single_tick_eth_in_for_reth_out(raw, liquidity, fee, out)
    if amount is None:
        raise _Unavailable("active_tick_boundary")
    return amount


def valid_direct_swap_state(pool_id: str, swap: Mapping[str, Any], log_data: bytes) -> bool:
    """Check the receipt fill against the event data and its post-swap state.

    The receipt decoder binds the emitter and topics. Structural consistency alone
    cannot establish the pre-swap state, the actual protocol fee or the execution path.
    """
    if type(log_data) is not bytes or type(pool_id) is not str or swap.get("pool_id") != pool_id:
        return False
    if pool_id == EKUBO_ETH_RETH_POOL_ID:
        if len(log_data) != 116 or "0x" + log_data[20:52].hex() != pool_id:
            return False
        # Core log0 appends the 64-byte swap return: two int128 deltas and PoolState.
        delta0 = int.from_bytes(log_data[52:68], "big", signed=True)
        delta1 = int.from_bytes(log_data[68:84], "big", signed=True)
        try:
            _ekubo_price_and_guard(
                int.from_bytes(log_data[84:96], "big"),
                int.from_bytes(log_data[96:100], "big", signed=True),
            )
        except _Unavailable:
            return False
        return (
            swap.get("sender") == "0x" + log_data[:20].hex()
            and swap.get("delta0") == str(delta0)
            and swap.get("delta1") == str(delta1)
            and delta0 > 0 > delta1
            and int.from_bytes(log_data[100:], "big") > 0
        )
    if pool_id not in _LP_FEES or len(log_data) != 192:
        return False
    amount0 = int.from_bytes(log_data[:32], "big", signed=True)
    amount1 = int.from_bytes(log_data[32:64], "big", signed=True)
    price = int.from_bytes(log_data[64:96], "big")
    liquidity = int.from_bytes(log_data[96:128], "big")
    tick = int.from_bytes(log_data[128:160], "big", signed=True)
    fee = int.from_bytes(log_data[160:], "big")
    lp = _LP_FEES[pool_id]
    # Each 1-pip increase in protocol fee raises the swap fee by 0 or 1 pip.
    maximum = calculate_univ4_swap_fee(lp, UNIV4_MAX_PROTOCOL_FEE, zero_for_one=True)
    return (
        -(1 << 127) <= amount0 < 0 < amount1 < 1 << 127
        and swap.get("amount0") == str(amount0)
        and swap.get("amount1") == str(amount1)
        and swap.get("sqrt_price_x96") == str(price)
        and swap.get("liquidity") == str(liquidity)
        and type(swap.get("tick")) is int
        and swap["tick"] == tick
        and type(swap.get("fee_pips")) is int
        and swap["fee_pips"] == fee
        and lp <= fee <= maximum
        and liquidity < 1 << 128
        # A positive fill may exhaust the last active range on its final step.
        and _v4_price_matches_tick(
            price, tick, _SPACING[pool_id], require_left_boundary=liquidity == 0
        )
    )


def direct_quotes_for_size(
    pools: Sequence[Mapping[str, Any]], reth_out_wei: int
) -> list[dict[str, Any]]:
    """Use unmodified parse_multicall_state pools and a positive uint256 output.

    Keep missing, unusable and ambiguous pools visible in canonical pool ID order.
    Both protocols require signed 128-bit balance deltas for the modeled direction.
    """
    if type(reth_out_wei) is not int or not 0 < reth_out_wei < 1 << 256:
        raise ValueError("reth_out_wei must be a positive uint256")
    rows: list[dict[str, Any]] = []
    for pool_id, venue, protocol, address, spacing in _POOLS:
        row: dict[str, Any] = {
            "pool_id": pool_id,
            "venue": venue,
            "reth_out_wei": str(reth_out_wei),
            "eth_in_wei": None,
        }
        matches = [p for p in pools if p.get("pool_id") == pool_id or p.get("venue") == venue]
        try:
            if len(matches) != 1:
                raise _Unavailable("duplicate_pool" if matches else "missing_pool")
            pool = matches[0]
            if (
                pool.get("pool_id") != pool_id
                or pool.get("venue") != venue
                or pool.get("protocol", protocol) != protocol
                or pool.get("address") != address
                or pool.get("orientation") != "eth_reth"
            ):
                raise _Unavailable("pool_identity_mismatch")
            _integer(pool, "tick_spacing", spacing, spacing)
            if pool.get("usable") is not True or pool.get("status") != "ok":
                raise _Unavailable("pool_unusable")
            if reth_out_wei >= 1 << 127:
                raise _Unavailable("amount_out_of_range")
            liquidity = _integer(pool, "liquidity", 1, (1 << 128) - 1)
            quote = _ekubo_input if protocol == "ekubo" else _v4_input
            cost = quote(pool, spacing, liquidity, reth_out_wei)
            if not 0 < cost < 1 << 127:
                raise _Unavailable("amount_out_of_range")
            row.update(status="quoted", eth_in_wei=str(cost))
        except _Unavailable as error:
            row["status"] = str(error)
        rows.append(row)
    return rows
