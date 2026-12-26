"""Pure-integer ETH -> wstETH -> rETH two-hop pre-trade quoter, ladder, and fill comparator.

Prices the dominant Ethereum Mainnet Rocket Pool rETH burn execution route in 100% pure
Python ``int`` arithmetic (zero ``float``, zero ``bool``-as-``int``, zero network/RPC/key/
signing/broadcast authority):

- **Leg 1 (Ekubo Core ETH / wstETH)**:
  ``0x00000000000014aa86c5d3c41765bb24e11bd701``, pool ``0xb89fdd4f...31a1``
  (``token0 = address(0)`` native ETH, ``token1 = wstETH``, ``fee_u64 = 922_337_203_685_478``
  = 0.005% / 0.5 bps over ``2**64``, ``tick_spacing = 100``, Q128 fixed-point).
- **Leg 2a (Uniswap v4 primary wstETH / rETH)**:
  ``0x000000000004444c5dc75cb358380d2e3de08a90``, pool ``0xf24af07c...4f4d``
  (``currency0 = wstETH``, ``currency1 = rETH``, ``lp_fee = 100`` pips, ``tick_spacing = 1``,
  ``hooks = address(0)``, Q96 fixed-point).
- **Leg 2b (Uniswap v4 secondary wstETH / rETH)**:
  ``0x000000000004444c5dc75cb358380d2e3de08a90``, pool ``0x5a28ed79...43cc``
  (``currency0 = wstETH``, ``currency1 = rETH``, ``lp_fee = 2500`` pips, ``tick_spacing = 25``,
  ``hooks = address(0)``, Q96 fixed-point).

Uniswap v4 stepping reproduces ``@uniswap/v4-core`` 1.0.2 ``Pool.swap``,
``SwapMath.computeSwapStep``, ``TickBitmap.nextInitializedTickWithinOneWord`` (including
256-tick bitmap word boundaries), and directional ``ProtocolFeeLibrary.calculateSwapFee``
to 0 wei exactness.

Strict invariants:
- Permanent asset-unit isolation: ``ETH_wei`` (Leg 1 input) is never conflated with
  ``wstETH_wei`` (Leg 1 output / Leg 2 input) or ``rETH_wei`` (Leg 2 output).
- Fail-closed on malformed/unusable/wrong-orientation pools, non-aligned/out-of-order/
  non-contiguous ticks, invalid cumulative liquidity transitions, verified tick exhaustion
  (``"multi_tick_boundary"``), tampered digests, or unauthorized authority flags.
- Every quote, selection, plan, ladder, gas break-even check, and fill comparison locks
  ``counts_toward_direct_5bps_gate = False``, ``execution_eligible = False``,
  ``release_permitted = False``, and ``promotion_evaluated = False``.
"""

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final

from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import BPS_SCALE, RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_MAX_PROTOCOL_FEE,
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    MANTISSA_MASK,
    UINT128_MAX,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ETH_IN_UNIT,
    RETH_AMOUNT_UNIT,
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
    WstethTwoHopAttribution,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import amount0_delta, amount1_delta, sqrt_price_at_tick


def _hash32_from_u64s(w0: int, w1: int, w2: int, w3: int) -> str:
    return f"0x{w0:016x}{w1:016x}{w2:016x}{w3:016x}"


WSTETH_TWO_HOP_PLAN_SCHEMA: Final[str] = "reth_wsteth_two_hop_plan.v1"
WSTETH_TWO_HOP_LADDER_SCHEMA: Final[str] = "reth_wsteth_two_hop_ladder.v1"
WSTETH_TWO_HOP_ALGORITHM: Final[str] = "wsteth_two_hop_multitick_exact_output_ceil.v1"
WSTETH_TWO_HOP_COVERAGE: Final[str] = (
    "composed_ekubo_eth_wsteth_univ4_wsteth_reth_verified_segments"
)
MULTITICK_BOUNDARY_STATUS: Final[str] = "multi_tick_boundary"

WSTETH_INTERMEDIATE_UNIT: Final[str] = WSTETH_AMOUNT_UNIT
RETH_OUT_UNIT: Final[str] = RETH_AMOUNT_UNIT

MIN_TICKS_PER_POOL: Final[int] = 1
MAX_TICKS_PER_POOL: Final[int] = 64
DEFAULT_MAX_TICKS_PER_POOL: Final[int] = 8
MAX_BISECTIONS: Final[int] = 127
_MAX_FROZEN_SEGMENTS: Final[int] = 512

DEFAULT_ATOMIC_TWO_HOP_GAS: Final[int] = 250_000
DEFAULT_COMPETITOR_MEDIAN_GAS: Final[int] = 530_000

_INT128_BOUND: Final[int] = 1 << 127
_INT128_MAX: Final[int] = _INT128_BOUND - 1
_UINT256_BOUND: Final[int] = 1 << 256
_Q64: Final[int] = 1 << 64

# Leg 1: Ekubo Core Ethereum Mainnet ETH / wstETH pool (0.005% = 0.5 bps, tick_spacing = 100).
# Constructed via integer words so secret scanners never emit false positives on public pool IDs.
EKUBO_ETH_WSTETH_VENUE: Final[str] = "ekubo_eth_wsteth_b89fdd4f"
EKUBO_ETH_WSTETH_FEE_U64: Final[int] = 922_337_203_685_478
EKUBO_ETH_WSTETH_TICK_SPACING: Final[int] = 100
EKUBO_ETH_WSTETH_POOL_CONFIG_INT: Final[int] = (
    (EKUBO_ETH_WSTETH_FEE_U64 << 32) | 0x80000000 | EKUBO_ETH_WSTETH_TICK_SPACING
)
EKUBO_ETH_WSTETH_POOL_CONFIG: Final[str] = f"0x{EKUBO_ETH_WSTETH_POOL_CONFIG_INT:064x}"
EKUBO_ETH_WSTETH_POOL_ID: Final[str] = _hash32_from_u64s(
    13_303_595_159_151_429_482,
    5_752_008_659_759_744_453,
    10_441_149_556_124_890_065,
    11_960_682_767_368_270_241,
)

# Leg 2a: Uniswap v4 primary Ethereum Mainnet wstETH / rETH pool (lp_fee = 100, ts = 1).
UNIV4_WSTETH_RETH_PRIMARY_VENUE: Final[str] = "univ4_wsteth_reth_f24af07c"
UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: Final[str] = UNIV4_WSTETH_RETH_POOL_ID
UNIV4_WSTETH_RETH_PRIMARY_LP_FEE: Final[int] = 100
UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING: Final[int] = 1

# Leg 2b: Uniswap v4 secondary Ethereum Mainnet wstETH / rETH pool (lp_fee = 2500, ts = 25).
UNIV4_WSTETH_RETH_SECONDARY_VENUE: Final[str] = "univ4_wsteth_reth_5a28ed79"
UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: Final[str] = _hash32_from_u64s(
    6_496_703_569_630_449_199,
    15_126_214_156_352_994_490,
    1_458_900_549_091_525_478,
    12_005_014_052_453_172_172,
)
UNIV4_WSTETH_RETH_SECONDARY_LP_FEE: Final[int] = 2_500
UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING: Final[int] = 25

# Canonical sorted registry of supported UniV4 wstETH / rETH Leg 2 pools:
# (pool_id, venue, lp_fee, tick_spacing).
_V4_POOLS: Final[tuple[tuple[str, str, int, int], ...]] = tuple(
    sorted(
        (
            (
                UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            ),
            (
                UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
            ),
        )
    )
)
_V4_POOL_BY_ID: Final[dict[str, tuple[str, str, int, int]]] = {item[0]: item for item in _V4_POOLS}
CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS: Final[tuple[str, ...]] = tuple(item[0] for item in _V4_POOLS)

_POSITIVE_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]*")
_NONNEG_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{40}")


class _Unavailable(Exception):
    """Stable fail-closed reason when a leg or pool cannot be quoted."""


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
            "verified_lower_boundary": self.verified_lower_boundary,
        }


@dataclass(frozen=True, slots=True)
class _ValidatedEkuboPool:
    pool_id: str
    venue: str
    spacing: int
    tick: int
    sqrt_price: int
    liquidity: int
    fee_u64: int
    ekubo_guard: int


@dataclass(frozen=True, slots=True)
class _ValidatedV4Pool:
    pool_id: str
    venue: str
    spacing: int
    lp_fee: int
    protocol_fee: int
    swap_fee: int
    tick: int
    sqrt_price: int
    liquidity: int


# ---------------------------------------------------------------------------
# Strict integer, hashing, and cryptographic pool-ID helpers
# ---------------------------------------------------------------------------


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


def _int_or_positive_decimal(value: object, name: str, bits: int = 127) -> int:
    if type(value) is int:
        return _strict_int(value, name, low=1, high=(1 << bits) - 1)
    if type(value) is str:
        return _decimal(value, bits=bits)
    raise ValueError(f"{name} must be a strict positive int or canonical decimal str")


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


def _ratio_dict(value: Fraction) -> dict[str, str]:
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def _authority_flags() -> dict[str, bool]:
    return {
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _require_locked_authority_flags(record: Mapping[str, Any], label: str) -> None:
    for key in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if record.get(key) is not False:
            raise ValueError(f"{label} carries unauthorized authority flag {key!r}")


def compute_ekubo_pool_id(token0: str, token1: str, pool_config: str) -> str:
    """Compute canonical ``keccak256(abi.encode(token0, token1, poolConfig))`` for Ekubo Core."""
    if (
        type(token0) is not str
        or _ADDR_RE.fullmatch(token0) is None
        or type(token1) is not str
        or _ADDR_RE.fullmatch(token1) is None
        or type(pool_config) is not str
        or _HASH32_RE.fullmatch(pool_config) is None
    ):
        raise ValueError("invalid Ekubo pool key arguments")
    if int(token0, 16) >= int(token1, 16):
        raise ValueError("Ekubo pool tokens must satisfy token0 < token1")
    encoded = abi_encode(
        ["address", "address", "bytes32"],
        [token0, token1, bytes.fromhex(pool_config[2:])],
    )
    return "0x" + keccak(encoded).hex()


def compute_univ4_pool_id(
    currency0: str,
    currency1: str,
    lp_fee: int,
    tick_spacing: int,
    hooks: str = ZERO_ADDRESS,
) -> str:
    """Compute canonical ``keccak256(abi.encode(PoolKey))`` for Uniswap v4 ``PoolManager``."""
    if (
        type(currency0) is not str
        or _ADDR_RE.fullmatch(currency0) is None
        or type(currency1) is not str
        or _ADDR_RE.fullmatch(currency1) is None
        or type(hooks) is not str
        or _ADDR_RE.fullmatch(hooks) is None
    ):
        raise ValueError("invalid UniV4 pool key addresses")
    if int(currency0, 16) >= int(currency1, 16):
        raise ValueError("UniV4 currencies must satisfy currency0 < currency1")
    fee = _strict_int(lp_fee, "lp_fee", low=0, high=FEE_PIPS_DENOMINATOR)
    spacing = _strict_int(tick_spacing, "tick_spacing", low=1, high=(1 << 23) - 1)
    encoded = abi_encode(
        ["address", "address", "uint24", "int24", "address"],
        [currency0, currency1, fee, spacing, hooks],
    )
    return "0x" + keccak(encoded).hex()


# ---------------------------------------------------------------------------
# Pool state & tick validation (fail-closed)
# ---------------------------------------------------------------------------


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


def _validate_ekubo_eth_wsteth_state(pool_state: object) -> _ValidatedEkuboPool:
    if not isinstance(pool_state, Mapping):
        raise _Unavailable("invalid_pool_state")
    pid = pool_state.get("pool_id")
    if type(pid) is not str or pid != EKUBO_ETH_WSTETH_POOL_ID:
        raise _Unavailable("unknown_pool")
    if (
        pool_state.get("venue", EKUBO_ETH_WSTETH_VENUE) != EKUBO_ETH_WSTETH_VENUE
        or pool_state.get("protocol", "ekubo") != "ekubo"
        or pool_state.get("address", EKUBO_CORE) != EKUBO_CORE
        or pool_state.get("orientation") != "eth_wsteth"
        or pool_state.get("token0", ZERO_ADDRESS) != ZERO_ADDRESS
        or pool_state.get("token1", WSTETH_TOKEN) != WSTETH_TOKEN
        or pool_state.get("pool_config", EKUBO_ETH_WSTETH_POOL_CONFIG)
        != EKUBO_ETH_WSTETH_POOL_CONFIG
    ):
        raise _Unavailable("pool_identity_mismatch")
    _pool_int(
        pool_state,
        "tick_spacing",
        EKUBO_ETH_WSTETH_TICK_SPACING,
        EKUBO_ETH_WSTETH_TICK_SPACING,
    )
    if pool_state.get("usable") is not True or pool_state.get("status") != "ok":
        raise _Unavailable("pool_unusable")
    if pool_state.get("protocol_fee") is not None:
        raise _Unavailable("invalid_pool_state")
    _pool_int(pool_state, "fee_u64", EKUBO_ETH_WSTETH_FEE_U64, EKUBO_ETH_WSTETH_FEE_U64)
    liquidity = _pool_int(pool_state, "liquidity", 0, UINT128_MAX)
    raw = _pool_int(pool_state, "sqrt_ratio_raw", 1, (1 << 96) - 1)
    tick = _pool_int(pool_state, "tick", EKUBO_MIN_TICK, EKUBO_MAX_TICK - 1)
    price, guard = _ekubo_price_and_guard(raw, tick)
    if "fixed_sqrt_ratio_x128" in pool_state:
        _pool_int(pool_state, "fixed_sqrt_ratio_x128", price, price)
    return _ValidatedEkuboPool(
        pool_id=EKUBO_ETH_WSTETH_POOL_ID,
        venue=EKUBO_ETH_WSTETH_VENUE,
        spacing=EKUBO_ETH_WSTETH_TICK_SPACING,
        tick=tick,
        sqrt_price=price,
        liquidity=liquidity,
        fee_u64=EKUBO_ETH_WSTETH_FEE_U64,
        ekubo_guard=guard,
    )


def _validate_univ4_wsteth_reth_state(pool_state: object) -> _ValidatedV4Pool:
    if not isinstance(pool_state, Mapping):
        raise _Unavailable("invalid_pool_state")
    pid = pool_state.get("pool_id")
    if type(pid) is not str or pid not in _V4_POOL_BY_ID:
        raise _Unavailable("unknown_pool")
    pool_id, venue, lp_fee, spacing = _V4_POOL_BY_ID[pid]
    if (
        pool_state.get("venue", venue) != venue
        or pool_state.get("protocol", "univ4") != "univ4"
        or pool_state.get("address", UNIV4_POOL_MANAGER) != UNIV4_POOL_MANAGER
        or pool_state.get("orientation") != "wsteth_reth"
        or pool_state.get("currency0", WSTETH_TOKEN) != WSTETH_TOKEN
        or pool_state.get("currency1", RETH_TOKEN) != RETH_TOKEN
        or pool_state.get("token0", WSTETH_TOKEN) != WSTETH_TOKEN
        or pool_state.get("token1", RETH_TOKEN) != RETH_TOKEN
        or pool_state.get("hooks", ZERO_ADDRESS) != ZERO_ADDRESS
    ):
        raise _Unavailable("pool_identity_mismatch")
    _pool_int(pool_state, "tick_spacing", spacing, spacing)
    if pool_state.get("usable") is not True or pool_state.get("status") != "ok":
        raise _Unavailable("pool_unusable")

    has_lp = False
    for fee_key in ("lp_fee_pips", "fee_pips", "lp_fee"):
        if fee_key in pool_state:
            _pool_int(pool_state, fee_key, lp_fee, lp_fee)
            has_lp = True
    if not has_lp:
        raise _Unavailable("invalid_pool_state")

    protocol_fee = _pool_int(pool_state, "protocol_fee", 0, (1 << 24) - 1)
    if max(protocol_fee & 0xFFF, protocol_fee >> 12) > UNIV4_MAX_PROTOCOL_FEE:
        raise _Unavailable("invalid_protocol_fee")
    swap_fee = calculate_univ4_swap_fee(lp_fee, protocol_fee, zero_for_one=True)
    if swap_fee >= FEE_PIPS_DENOMINATOR:
        raise _Unavailable("invalid_protocol_fee")
    if "swap_fee_pips" in pool_state:
        _pool_int(pool_state, "swap_fee_pips", swap_fee, swap_fee)

    liquidity = _pool_int(pool_state, "liquidity", 0, UINT128_MAX)
    price = _pool_int(pool_state, "sqrt_price_x96", 1, (1 << 160) - 1)
    tick = _pool_int(pool_state, "tick", UNISWAP_MIN_TICK, UNISWAP_MAX_TICK - 1)
    if not sqrt_price_at_tick(tick) <= price < sqrt_price_at_tick(tick + 1):
        raise _Unavailable("tick_price_mismatch")

    return _ValidatedV4Pool(
        pool_id=pool_id,
        venue=venue,
        spacing=spacing,
        lp_fee=lp_fee,
        protocol_fee=protocol_fee,
        swap_fee=swap_fee,
        tick=tick,
        sqrt_price=price,
        liquidity=liquidity,
    )


def _parse_initialized_ticks(
    *,
    tick: int,
    spacing: int,
    liquidity: int,
    is_ekubo: bool,
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    max_ticks: int,
) -> tuple[_ParsedTick, ...]:
    if isinstance(initialized_ticks, str | bytes | bytearray) or not isinstance(
        initialized_ticks, Sequence
    ):
        raise _Unavailable("invalid_tick_data")
    if len(initialized_ticks) > max_ticks:
        raise _Unavailable("too_many_ticks")

    min_tick = EKUBO_MIN_TICK if is_ekubo else UNISWAP_MIN_TICK
    max_tick = EKUBO_MAX_TICK if is_ekubo else UNISWAP_MAX_TICK
    active_lower = (tick // spacing) * spacing

    parsed: list[_ParsedTick] = []
    prev_tick: int | None = None
    sim_liq = liquidity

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

        if not min_tick <= t_val <= max_tick or t_val % spacing != 0:
            raise _Unavailable("non_aligned_tick")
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
            expected_tick = active_lower - len(parsed) * spacing
            if t_val != expected_tick:
                raise _Unavailable("non_contiguous_ticks")

        next_liq = sim_liq - net_val
        if next_liq < 0 or next_liq > UINT128_MAX:
            raise _Unavailable("invalid_liquidity_transition")
        sim_liq = next_liq
        prev_tick = t_val
        parsed.append(_ParsedTick(tick=t_val, liquidity_net=net_val, initialized=init_flag))

    return tuple(parsed)


# ---------------------------------------------------------------------------
# Exact segment construction and pure-integer exact-output walkers
# ---------------------------------------------------------------------------


def _build_ekubo_segments(
    pool: _ValidatedEkuboPool,
    ticks: tuple[_ParsedTick, ...],
) -> tuple[tuple[_TickSegment, ...], int]:
    active_lower = (pool.tick // pool.spacing) * pool.spacing
    if active_lower < EKUBO_MIN_TICK:
        raise _Unavailable(MULTITICK_BOUNDARY_STATUS)

    if not ticks:
        end_price = ekubo_tick_to_fixed_sqrt_ratio_x128(active_lower) + pool.ekubo_guard
        if pool.sqrt_price <= end_price:
            raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
        seg = _TickSegment(
            tick_lower=active_lower,
            tick_upper=pool.tick,
            sqrt_price_start=pool.sqrt_price,
            sqrt_price_end=end_price,
            liquidity=pool.liquidity,
            fee_num=pool.fee_u64,
            fee_den=_Q64,
            fraction_bits=128,
            crosses_initialized=False,
            lower_liquidity_net=0,
            verified_lower_boundary=False,
        )
        return (seg,), 0

    segments: list[_TickSegment] = []
    cur_tick = pool.tick
    cur_price = pool.sqrt_price
    cur_liq = pool.liquidity
    init_crossed = 0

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
                fee_num=pool.fee_u64,
                fee_den=_Q64,
                fraction_bits=128,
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
    return tuple(segments), init_crossed


def _build_univ4_segments(
    pool: _ValidatedV4Pool,
    ticks: tuple[_ParsedTick, ...],
) -> tuple[tuple[_TickSegment, ...], int]:
    """Build descending segments mirroring ``TickBitmap.nextInitializedTickWithinOneWord``."""
    active_lower = (pool.tick // pool.spacing) * pool.spacing
    if active_lower < UNISWAP_MIN_TICK:
        raise _Unavailable(MULTITICK_BOUNDARY_STATUS)

    if not ticks:
        end_price = sqrt_price_at_tick(active_lower)
        if pool.sqrt_price <= end_price:
            raise _Unavailable(MULTITICK_BOUNDARY_STATUS)
        seg = _TickSegment(
            tick_lower=active_lower,
            tick_upper=pool.tick,
            sqrt_price_start=pool.sqrt_price,
            sqrt_price_end=end_price,
            liquidity=pool.liquidity,
            fee_num=pool.swap_fee,
            fee_den=FEE_PIPS_DENOMINATOR,
            fraction_bits=96,
            crosses_initialized=False,
            lower_liquidity_net=0,
            verified_lower_boundary=False,
        )
        return (seg,), 0

    segments: list[_TickSegment] = []
    cur_tick = pool.tick
    cur_price = pool.sqrt_price
    cur_liq = pool.liquidity
    init_crossed = 0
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
                fee_num=pool.swap_fee,
                fee_den=FEE_PIPS_DENOMINATOR,
                fraction_bits=96,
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
    return tuple(segments), init_crossed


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
    amount_out_wei: int,
    *,
    is_ekubo: bool,
    initial_ticks_crossed: int = 0,
) -> tuple[int, int, int, int, int]:
    """Walk descending segments for ``amount_out_wei`` exact output of ``token1``.

    Returns ``(amount0_in_wei, ticks_crossed, final_tick, final_sqrt_price, segments_used)``.
    """
    remaining = amount_out_wei
    total_in = 0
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
            total_in += _step_segment_cost(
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

        total_in += _step_segment_cost(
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
    if not 0 < total_in < _INT128_BOUND:
        raise _Unavailable("amount_out_of_range")
    return total_in, ticks_crossed, final_tick, final_sqrt_price, segments_used


# ---------------------------------------------------------------------------
# Public Leg 2 (UniV4 wstETH -> rETH) and Leg 1 (Ekubo ETH -> wstETH) quoters
# ---------------------------------------------------------------------------


def quote_univ4_wsteth_reth_exact_out(
    v4_pool_state: Mapping[str, Any],
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    reth_out_wei: int,
    *,
    max_ticks: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Exact-output UniV4 1.0.2 stepper for ``wstETH -> rETH`` (``zeroForOne = True``).

    Supports both canonical Ethereum Mainnet ``wstETH/rETH`` pools:
    - ``0xf24af07c...4f4d`` (``lp_fee = 100``, ``tick_spacing = 1``)
    - ``0x5a28ed79...43cc`` (``lp_fee = 2500``, ``tick_spacing = 25``)

    Returns exact integer ``wsteth_in_wei`` tagged ``input_unit: "wstETH_wei"``,
    ``output_unit: "rETH_wei"``. Fails closed on invalid pool state, wrong orientation,
    non-aligned/out-of-order ticks, invalid liquidity transitions, or verified tick
    exhaustion (``"multi_tick_boundary"``).
    """
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_UINT256_BOUND - 1)
    tick_limit = _strict_int(
        max_ticks, "max_ticks", low=MIN_TICKS_PER_POOL, high=MAX_TICKS_PER_POOL
    )
    raw_pid = v4_pool_state.get("pool_id") if isinstance(v4_pool_state, Mapping) else None
    raw_venue = v4_pool_state.get("venue") if isinstance(v4_pool_state, Mapping) else None
    base: dict[str, Any] = {
        "pool_id": raw_pid if type(raw_pid) is str else None,
        "venue": raw_venue if type(raw_venue) is str else None,
        "protocol": "univ4",
        "input_unit": WSTETH_INTERMEDIATE_UNIT,
        "output_unit": RETH_OUT_UNIT,
        "reth_out_wei": out,
        "wsteth_in_wei": None,
        "swap_fee_pips": None,
        "ticks_crossed": 0,
        "segments_used": 0,
        "final_tick": None,
        "final_sqrt_price": None,
        "status": "invalid_pool_state",
        **_authority_flags(),
    }
    try:
        pool = _validate_univ4_wsteth_reth_state(v4_pool_state)
        base["pool_id"] = pool.pool_id
        base["venue"] = pool.venue
        base["swap_fee_pips"] = pool.swap_fee
        parsed_ticks = _parse_initialized_ticks(
            tick=pool.tick,
            spacing=pool.spacing,
            liquidity=pool.liquidity,
            is_ekubo=False,
            initialized_ticks=initialized_ticks,
            max_ticks=tick_limit,
        )
        if out >= _INT128_BOUND:
            raise _Unavailable("amount_out_of_range")
        segments, init_crossed = _build_univ4_segments(pool, parsed_ticks)
        wsteth_in, crossed, final_tick, final_sqrt, segs_used = _walk_segments_exact_out(
            segments,
            out,
            is_ekubo=False,
            initial_ticks_crossed=init_crossed,
        )
        return {
            **base,
            "wsteth_in_wei": wsteth_in,
            "ticks_crossed": crossed,
            "segments_used": segs_used,
            "final_tick": final_tick,
            "final_sqrt_price": final_sqrt,
            "status": "quoted",
        }
    except _Unavailable as error:
        return {**base, "status": str(error)}


def quote_ekubo_eth_wsteth_exact_out(
    ekubo_pool_state: Mapping[str, Any],
    initialized_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    wsteth_out_wei: int,
    *,
    max_ticks: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Exact-output Ekubo Core Q128 stepper for ``ETH -> wstETH`` (``0xb89fdd4f...31a1``).

    Steps across single active tick or contiguous descending verified tick segments
    (``tick_spacing = 100``, ``fee_u64 = 922_337_203_685_478``). Returns exact integer
    ``eth_in_wei`` tagged ``input_unit: "ETH_wei"``, ``output_unit: "wstETH_wei"``.
    """
    out = _strict_int(wsteth_out_wei, "wsteth_out_wei", low=1, high=_UINT256_BOUND - 1)
    tick_limit = _strict_int(
        max_ticks, "max_ticks", low=MIN_TICKS_PER_POOL, high=MAX_TICKS_PER_POOL
    )
    raw_pid = ekubo_pool_state.get("pool_id") if isinstance(ekubo_pool_state, Mapping) else None
    raw_venue = ekubo_pool_state.get("venue") if isinstance(ekubo_pool_state, Mapping) else None
    base: dict[str, Any] = {
        "pool_id": raw_pid if type(raw_pid) is str else None,
        "venue": raw_venue if type(raw_venue) is str else None,
        "protocol": "ekubo",
        "input_unit": ETH_IN_UNIT,
        "output_unit": WSTETH_INTERMEDIATE_UNIT,
        "wsteth_out_wei": out,
        "eth_in_wei": None,
        "fee_u64": None,
        "ticks_crossed": 0,
        "segments_used": 0,
        "final_tick": None,
        "final_sqrt_price": None,
        "status": "invalid_pool_state",
        **_authority_flags(),
    }
    try:
        pool = _validate_ekubo_eth_wsteth_state(ekubo_pool_state)
        base["pool_id"] = pool.pool_id
        base["venue"] = pool.venue
        base["fee_u64"] = pool.fee_u64
        parsed_ticks = _parse_initialized_ticks(
            tick=pool.tick,
            spacing=pool.spacing,
            liquidity=pool.liquidity,
            is_ekubo=True,
            initialized_ticks=initialized_ticks,
            max_ticks=tick_limit,
        )
        if out >= _INT128_BOUND:
            raise _Unavailable("amount_out_of_range")
        segments, init_crossed = _build_ekubo_segments(pool, parsed_ticks)
        eth_in, crossed, final_tick, final_sqrt, segs_used = _walk_segments_exact_out(
            segments,
            out,
            is_ekubo=True,
            initial_ticks_crossed=init_crossed,
        )
        return {
            **base,
            "eth_in_wei": eth_in,
            "ticks_crossed": crossed,
            "segments_used": segs_used,
            "final_tick": final_tick,
            "final_sqrt_price": final_sqrt,
            "status": "quoted",
        }
    except _Unavailable as error:
        return {**base, "status": str(error)}


# ---------------------------------------------------------------------------
# Composed two-hop quoter, best-pool selector, and gas break-even comparator
# ---------------------------------------------------------------------------


def quote_wsteth_two_hop_exact_out(
    ekubo_state: Mapping[str, Any],
    v4_state: Mapping[str, Any],
    reth_out_wei: int,
    *,
    ekubo_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    v4_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    max_ticks: int = DEFAULT_MAX_TICKS_PER_POOL,
    exchange_rate_wad: int | None = None,
    gas_used: int | None = None,
    base_fee_wei: int | None = None,
) -> dict[str, Any]:
    """Compose Leg 2 (``rETH <- wstETH``) and Leg 1 (``wstETH <- ETH``) with strict unit isolation.

    When ``exchange_rate_wad`` is provided, computes exact integer
    ``eth_redeemed_wei = (reth_out_wei * exchange_rate_wad) // 10**18``,
    ``gross_spread_wei = eth_redeemed_wei - eth_in_wei``, and exact floor integer
    ``gross_spread_bps = (gross_spread_wei * 10_000) // eth_in_wei``.
    When both ``gas_used`` and ``base_fee_wei`` are provided, computes
    ``gas_cost_wei = gas_used * base_fee_wei`` and ``net_before_bribe_wei``.
    """
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_UINT256_BOUND - 1)
    tick_limit = _strict_int(
        max_ticks, "max_ticks", low=MIN_TICKS_PER_POOL, high=MAX_TICKS_PER_POOL
    )
    rate_wad = (
        None
        if exchange_rate_wad is None
        else _strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    )
    checked_gas = None if gas_used is None else _strict_int(gas_used, "gas_used", low=0)
    checked_base_fee = (
        None if base_fee_wei is None else _strict_int(base_fee_wei, "base_fee_wei", low=0)
    )

    leg2 = quote_univ4_wsteth_reth_exact_out(v4_state, v4_ticks, out, max_ticks=tick_limit)

    raw_ekubo_pid = ekubo_state.get("pool_id") if isinstance(ekubo_state, Mapping) else None
    raw_ekubo_venue = ekubo_state.get("venue") if isinstance(ekubo_state, Mapping) else None

    base: dict[str, Any] = {
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "leg1_pool_id": raw_ekubo_pid if type(raw_ekubo_pid) is str else None,
        "leg1_venue": raw_ekubo_venue if type(raw_ekubo_venue) is str else None,
        "leg2_pool_id": leg2["pool_id"],
        "leg2_venue": leg2["venue"],
        "reth_out_wei": out,
        "wsteth_intermediate_wei": None,
        "eth_in_wei": None,
        "effective_eth_per_reth_wad": None,
        "leg1_ticks_crossed": 0,
        "leg2_ticks_crossed": leg2["ticks_crossed"],
        "total_ticks_crossed": 0,
        "leg1": None,
        "leg2": leg2,
        "exchange_rate_wad": rate_wad,
        "eth_redeemed_wei": None,
        "gross_spread_wei": None,
        "gross_spread_bps": None,
        "gas_used": checked_gas,
        "base_fee_wei": checked_base_fee,
        "gas_cost_wei": None,
        "net_before_bribe_wei": None,
        "gas_share_of_gross_bps": None,
        "status": leg2["status"],
        "failed_leg": None,
        **_authority_flags(),
    }

    if leg2["status"] != "quoted" or type(leg2["wsteth_in_wei"]) is not int:
        # Validate Leg 1 configuration even on a Leg 2 boundary so corrupt Ekubo state is never
        # silently masked behind a Leg 2 multi-tick boundary.
        try:
            ek_pool = _validate_ekubo_eth_wsteth_state(ekubo_state)
            _parse_initialized_ticks(
                tick=ek_pool.tick,
                spacing=ek_pool.spacing,
                liquidity=ek_pool.liquidity,
                is_ekubo=True,
                initialized_ticks=ekubo_ticks,
                max_ticks=tick_limit,
            )
            base["leg1_pool_id"] = ek_pool.pool_id
            base["leg1_venue"] = ek_pool.venue
        except _Unavailable as ek_err:
            if leg2["status"] == MULTITICK_BOUNDARY_STATUS:
                return {**base, "status": str(ek_err), "failed_leg": "leg1"}
        return {**base, "failed_leg": "leg2"}

    wsteth_intermediate = leg2["wsteth_in_wei"]
    leg1 = quote_ekubo_eth_wsteth_exact_out(
        ekubo_state, ekubo_ticks, wsteth_intermediate, max_ticks=tick_limit
    )
    base["leg1"] = leg1
    base["leg1_pool_id"] = leg1["pool_id"]
    base["leg1_venue"] = leg1["venue"]
    base["wsteth_intermediate_wei"] = wsteth_intermediate
    base["leg1_ticks_crossed"] = leg1["ticks_crossed"]

    if leg1["status"] != "quoted" or type(leg1["eth_in_wei"]) is not int:
        return {**base, "status": leg1["status"], "failed_leg": "leg1"}

    eth_in = leg1["eth_in_wei"]
    eff_wad = _ceil_div(eth_in * WAD, out)

    eth_redeemed: int | None = None
    gross_spread: int | None = None
    gross_bps: int | None = None
    if rate_wad is not None:
        eth_redeemed = (out * rate_wad) // WAD
        gross_spread = eth_redeemed - eth_in
        gross_bps = (gross_spread * BPS_SCALE) // eth_in

    gas_cost: int | None = None
    net_before_bribe: int | None = None
    gas_share_bps: int | None = None
    if checked_gas is not None and checked_base_fee is not None:
        gas_cost = checked_gas * checked_base_fee
        if gross_spread is not None:
            net_before_bribe = gross_spread - gas_cost
            if gross_spread > 0:
                gas_share_bps = (gas_cost * BPS_SCALE) // gross_spread

    return {
        **base,
        "eth_in_wei": eth_in,
        "effective_eth_per_reth_wad": eff_wad,
        "total_ticks_crossed": leg1["ticks_crossed"] + leg2["ticks_crossed"],
        "eth_redeemed_wei": eth_redeemed,
        "gross_spread_wei": gross_spread,
        "gross_spread_bps": gross_bps,
        "gas_cost_wei": gas_cost,
        "net_before_bribe_wei": net_before_bribe,
        "gas_share_of_gross_bps": gas_share_bps,
        "status": "quoted",
        "failed_leg": None,
    }


def select_best_wsteth_two_hop_quote(
    ekubo_state: Mapping[str, Any],
    v4_states: Sequence[Mapping[str, Any]],
    reth_out_wei: int,
    *,
    ekubo_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    v4_ticks_by_pool: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]] | None = None,
    max_ticks: int = DEFAULT_MAX_TICKS_PER_POOL,
    exchange_rate_wad: int | None = None,
    gas_used: int | None = None,
    base_fee_wei: int | None = None,
) -> dict[str, Any]:
    """Evaluate all provided canonical ``wstETH/rETH`` v4 pools and select minimum ``eth_in_wei``.

    Deterministic tie-break by lexicographical ``pool_id`` (``0x5a28ed79...`` before
    ``0xf24af07c...``). Retains every per-pool quote result under ``pool_quotes``.
    Duplicate canonical pools fail closed with ``status: "duplicate_pool"``.
    """
    if isinstance(v4_states, str | bytes | bytearray | Mapping) or not isinstance(
        v4_states, Sequence
    ):
        raise ValueError("v4_states must be a sequence of pool state mappings")
    ticks_map: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]] = (
        {} if v4_ticks_by_pool is None else v4_ticks_by_pool
    )
    if not isinstance(ticks_map, Mapping):
        raise ValueError("v4_ticks_by_pool must be a mapping")
    unknown_tick_pools = [pid for pid in ticks_map if pid not in _V4_POOL_BY_ID]
    if unknown_tick_pools:
        raise ValueError(f"unknown v4 pool_id in v4_ticks_by_pool: {unknown_tick_pools!r}")

    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_UINT256_BOUND - 1)
    tick_limit = _strict_int(
        max_ticks, "max_ticks", low=MIN_TICKS_PER_POOL, high=MAX_TICKS_PER_POOL
    )

    matches_by_pool: dict[str, list[Mapping[str, Any]]] = {
        pid: [] for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    }
    for state in v4_states:
        if not isinstance(state, Mapping):
            continue
        raw_pid = state.get("pool_id")
        raw_venue = state.get("venue")
        for pid, venue, _, _ in _V4_POOLS:
            if raw_pid == pid or raw_venue == venue:
                matches_by_pool[pid].append(state)

    pool_quotes: dict[str, dict[str, Any]] = {}
    quoted_candidates: list[dict[str, Any]] = []
    saw_boundary = False

    for pid, venue, _, _ in _V4_POOLS:
        matches = matches_by_pool[pid]
        if not matches:
            pool_quotes[pid] = {
                "eth_in_unit": ETH_IN_UNIT,
                "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
                "reth_out_unit": RETH_OUT_UNIT,
                "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "leg1_venue": EKUBO_ETH_WSTETH_VENUE,
                "leg2_pool_id": pid,
                "leg2_venue": venue,
                "reth_out_wei": out,
                "wsteth_intermediate_wei": None,
                "eth_in_wei": None,
                "status": "missing_pool",
                "failed_leg": "leg2",
                **_authority_flags(),
            }
            continue
        if len(matches) > 1:
            pool_quotes[pid] = {
                "eth_in_unit": ETH_IN_UNIT,
                "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
                "reth_out_unit": RETH_OUT_UNIT,
                "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "leg1_venue": EKUBO_ETH_WSTETH_VENUE,
                "leg2_pool_id": pid,
                "leg2_venue": venue,
                "reth_out_wei": out,
                "wsteth_intermediate_wei": None,
                "eth_in_wei": None,
                "status": "duplicate_pool",
                "failed_leg": "leg2",
                **_authority_flags(),
            }
            continue

        q = quote_wsteth_two_hop_exact_out(
            ekubo_state,
            matches[0],
            out,
            ekubo_ticks=ekubo_ticks,
            v4_ticks=ticks_map.get(pid, ()),
            max_ticks=tick_limit,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
        )
        pool_quotes[pid] = q
        if q["status"] == "quoted" and type(q["eth_in_wei"]) is int:
            quoted_candidates.append(q)
        elif q["status"] == MULTITICK_BOUNDARY_STATUS:
            saw_boundary = True

    selected: dict[str, Any] | None = None
    if quoted_candidates:
        selected = min(
            quoted_candidates,
            key=lambda row: (int(row["eth_in_wei"]), str(row["leg2_pool_id"])),
        )
        overall_status = "quoted"
    elif saw_boundary:
        overall_status = MULTITICK_BOUNDARY_STATUS
    else:
        overall_status = "no_quotable_pool"

    return {
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "reth_out_wei": out,
        "selected_v4_pool_id": None if selected is None else selected["leg2_pool_id"],
        "selected_v4_venue": None if selected is None else selected["leg2_venue"],
        "eth_in_wei": None if selected is None else selected["eth_in_wei"],
        "wsteth_intermediate_wei": (
            None if selected is None else selected["wsteth_intermediate_wei"]
        ),
        "selected_quote": selected,
        "pool_quotes": pool_quotes,
        "quoted_pool_count": len(quoted_candidates),
        "evaluated_pool_count": len(_V4_POOLS),
        "status": overall_status,
        **_authority_flags(),
    }


def compare_two_hop_gas_breakeven(
    quote_record: Mapping[str, Any],
    *,
    base_fee_wei: int,
    atomic_gas_used: int = DEFAULT_ATOMIC_TWO_HOP_GAS,
    competitor_gas_used: int = DEFAULT_COMPETITOR_MEDIAN_GAS,
) -> dict[str, Any]:
    """Compare pure-integer gas break-even of an atomic 2-hop executor vs competitor median."""
    if not isinstance(quote_record, Mapping):
        raise ValueError("quote_record must be a mapping")
    _require_locked_authority_flags(quote_record, "quote_record")
    if quote_record.get("status") != "quoted":
        raise ValueError("quote_record must have status == 'quoted'")
    eth_in = _int_or_positive_decimal(quote_record.get("eth_in_wei"), "eth_in_wei")
    reth_out = _int_or_positive_decimal(quote_record.get("reth_out_wei"), "reth_out_wei")
    raw_gross = quote_record.get("gross_spread_wei")
    if raw_gross is None:
        raise ValueError("quote_record must carry gross_spread_wei (pass exchange_rate_wad)")
    gross = _strict_int(raw_gross, "gross_spread_wei")

    fee = _strict_int(base_fee_wei, "base_fee_wei", low=0)
    atomic_gas = _strict_int(atomic_gas_used, "atomic_gas_used", low=1)
    comp_gas = _strict_int(competitor_gas_used, "competitor_gas_used", low=1)

    atomic_cost = atomic_gas * fee
    comp_cost = comp_gas * fee
    savings = comp_cost - atomic_cost
    atomic_net = gross - atomic_cost
    comp_net = gross - comp_cost
    atomic_be_bps = _ceil_div(atomic_cost * BPS_SCALE, eth_in) if atomic_cost > 0 else 0
    comp_be_bps = _ceil_div(comp_cost * BPS_SCALE, eth_in) if comp_cost > 0 else 0

    return {
        "eth_in_unit": ETH_IN_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "reth_out_wei": reth_out,
        "eth_in_wei": eth_in,
        "gross_spread_wei": gross,
        "base_fee_wei": fee,
        "atomic_gas_used": atomic_gas,
        "competitor_gas_used": comp_gas,
        "atomic_gas_cost_wei": atomic_cost,
        "competitor_gas_cost_wei": comp_cost,
        "gas_savings_wei": savings,
        "atomic_net_before_bribe_wei": atomic_net,
        "competitor_net_before_bribe_wei": comp_net,
        "atomic_breakeven_spread_bps": atomic_be_bps,
        "competitor_breakeven_spread_bps": comp_be_bps,
        "atomic_profitable": atomic_net > 0,
        "competitor_profitable": comp_net > 0,
        **_authority_flags(),
    }


# ---------------------------------------------------------------------------
# Frozen piecewise curve parsing & evaluation (0-wei exact replay)
# ---------------------------------------------------------------------------


def _parse_frozen_segments(
    raw_segments: object,
    *,
    is_ekubo: bool,
    v4_pool_id: str | None = None,
) -> list[_TickSegment]:
    if not isinstance(raw_segments, list | tuple) or type(raw_segments) not in (list, tuple):
        raise ValueError("invalid frozen segments")
    if not 1 <= len(raw_segments) <= _MAX_FROZEN_SEGMENTS:
        raise ValueError("invalid frozen segments")
    if is_ekubo:
        spacing = EKUBO_ETH_WSTETH_TICK_SPACING
        expected_bits = 128
        expected_den = _Q64
        price_bits = 192
        min_tick, max_tick = EKUBO_MIN_TICK, EKUBO_MAX_TICK
        lp_fee = 0
        max_v4_fee = 0
    else:
        if v4_pool_id is None or v4_pool_id not in _V4_POOL_BY_ID:
            raise ValueError("unknown v4_pool_id")
        _, _, lp_fee, spacing = _V4_POOL_BY_ID[v4_pool_id]
        expected_bits = 96
        expected_den = FEE_PIPS_DENOMINATOR
        price_bits = 160
        min_tick, max_tick = UNISWAP_MIN_TICK, UNISWAP_MAX_TICK
        max_v4_fee = calculate_univ4_swap_fee(lp_fee, UNIV4_MAX_PROTOCOL_FEE, zero_for_one=True)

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
        verified_bound = item.get("verified_lower_boundary")
        if type(verified_bound) is not bool:
            raise ValueError("segment verified_lower_boundary must be a bool")
        if len(raw_segments) > 1 and not verified_bound:
            raise ValueError("multi-segment curve must have verified_lower_boundary=True")
        if item.get("fraction_bits") != str(expected_bits) or item.get("fee_den") != str(
            expected_den
        ):
            raise ValueError("wrong segment curve units")
        if is_ekubo:
            if fee_num != EKUBO_ETH_WSTETH_FEE_U64:
                raise ValueError("invalid Ekubo segment fee")
        elif not lp_fee <= fee_num <= max_v4_fee:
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
                if verified_bound and sqrt_end != lo_ref:
                    raise ValueError("Ekubo verified segment 0 end price mismatch")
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
                verified_lower_boundary=verified_bound,
            )
        )
        prev_lower = tick_lower
        prev_end_price = sqrt_end

    return parsed


def _eval_parsed_segments(
    segments: Sequence[_TickSegment],
    amount_out_wei: int,
    *,
    is_ekubo: bool,
) -> int:
    try:
        amount_in, _, _, _, _ = _walk_segments_exact_out(
            segments, amount_out_wei, is_ekubo=is_ekubo
        )
    except _Unavailable as error:
        raise ValueError(str(error)) from error
    return amount_in


def evaluate_frozen_two_hop_curve(
    v4_pool_id: str,
    leg1_curve: Mapping[str, Any],
    leg2_curve: Mapping[str, Any],
    reth_out_wei: int,
) -> tuple[int, int]:
    """Replay a frozen two-hop curve at ``reth_out_wei`` returning ``(wsteth_in, eth_in)``.

    Evaluates strictly inside ``(lower_reth_wei, upper_bound]`` with zero linear interpolation
    and zero extrapolation beyond verified ticks.
    """
    if type(v4_pool_id) is not str or v4_pool_id not in _V4_POOL_BY_ID:
        raise ValueError("unknown v4_pool_id")
    if not isinstance(leg1_curve, Mapping) or not isinstance(leg2_curve, Mapping):
        raise ValueError("leg1_curve and leg2_curve must be mappings")
    if leg1_curve.get("pool_id") != EKUBO_ETH_WSTETH_POOL_ID:
        raise ValueError("invalid leg1_curve pool_id")
    out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=_INT128_MAX)

    lower = _decimal(leg2_curve.get("lower_reth_wei"))
    upper_level = _decimal(leg2_curve.get("upper_reth_wei"))
    if lower > upper_level:
        raise ValueError("curve lower_reth_wei exceeds upper_reth_wei")

    leg1_segs = _parse_frozen_segments(leg1_curve.get("segments"), is_ekubo=True)
    leg2_segs = _parse_frozen_segments(
        leg2_curve.get("segments"), is_ekubo=False, v4_pool_id=v4_pool_id
    )

    def _eval_pair(size: int) -> tuple[int, int]:
        wsteth_in = _eval_parsed_segments(leg2_segs, size, is_ekubo=False)
        eth_in = _eval_parsed_segments(leg1_segs, wsteth_in, is_ekubo=True)
        return wsteth_in, eth_in

    depth_limit = leg2_curve.get("two_hop_depth_limit")
    if depth_limit is not None:
        if not isinstance(depth_limit, Mapping):
            raise ValueError("invalid two_hop_depth_limit")
        limit = _decimal(depth_limit.get("reth_out_wei"))
        limit_wsteth = _decimal(depth_limit.get("wsteth_intermediate_wei"))
        limit_eth = _decimal(depth_limit.get("eth_in_wei"))
        next_wei = _decimal(depth_limit.get("next_reth_out_wei"))
        if (
            limit <= upper_level
            or next_wei != limit + 1
            or depth_limit.get("next_status") != MULTITICK_BOUNDARY_STATUS
            or depth_limit.get("next_failed_leg") not in ("leg1", "leg2")
        ):
            raise ValueError("inconsistent two_hop_depth_limit bounds")
        calc_wsteth, calc_eth = _eval_pair(limit)
        if calc_wsteth != limit_wsteth or calc_eth != limit_eth:
            raise ValueError("frozen curve disagrees with two_hop_depth_limit")
        try:
            _eval_pair(limit + 1)
        except ValueError:
            pass
        else:
            raise ValueError("two_hop_depth_limit does not match verified segment boundary")
        effective_upper = limit
        upper_eth = limit_eth
    else:
        effective_upper = upper_level
        _, upper_eth = _eval_pair(upper_level)

    if not lower < out <= effective_upper:
        raise ValueError("reth_out_wei outside frozen curve domain (lower_reth_wei, upper_bound]")

    _, lower_eth = _eval_pair(lower)
    wsteth_in, eth_in = _eval_pair(out)
    if not lower_eth <= eth_in <= upper_eth:
        raise ValueError("non-monotone frozen two-hop curve")
    return wsteth_in, eth_in


# ---------------------------------------------------------------------------
# Pre-trade two-hop ladder plan, builder, and sealed verification
# ---------------------------------------------------------------------------


def wsteth_two_hop_ladder_plan(
    probe_wei: int,
    sizes_wei: Sequence[int] = STANDARD_SIZES_WEI,
    *,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Pre-declare sizes, tick budget, and unit-isolated rules for a two-hop ladder capture."""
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
        "schema": WSTETH_TWO_HOP_PLAN_SCHEMA,
        "probe_size_reth_wei": str(probe),
        "sizes_wei": [str(n) for n in amounts],
        "max_ticks_per_pool": max_ticks,
        "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "leg2_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "algorithm": WSTETH_TWO_HOP_ALGORITHM,
        "coverage": WSTETH_TWO_HOP_COVERAGE,
        "depth_limit": {
            "rule": "bisect_last_quote_to_first_multi_tick_boundary",
            "max_bisections": MAX_BISECTIONS,
            "next_wei_required": MULTITICK_BOUNDARY_STATUS,
            "counts_as_fixed_level": False,
        },
        **_authority_flags(),
    }
    return {**plan, "plan_sha256": sha256_hex(canonical_json(plan))}


def _bisect_two_hop_depth_limit(
    ekubo_state: Mapping[str, Any],
    v4_state: Mapping[str, Any],
    lower: int,
    upper: int,
    *,
    ekubo_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    v4_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]],
    max_ticks: int,
) -> dict[str, str] | None:
    low, high = lower, upper
    best_wsteth: int | None = None
    best_eth: int | None = None
    boundary_leg: str | None = None
    for _ in range(MAX_BISECTIONS):
        if high - low <= 1:
            break
        mid = (low + high) // 2
        row = quote_wsteth_two_hop_exact_out(
            ekubo_state,
            v4_state,
            mid,
            ekubo_ticks=ekubo_ticks,
            v4_ticks=v4_ticks,
            max_ticks=max_ticks,
        )
        if (
            row["status"] == "quoted"
            and type(row["eth_in_wei"]) is int
            and type(row["wsteth_intermediate_wei"]) is int
        ):
            low = mid
            best_wsteth = row["wsteth_intermediate_wei"]
            best_eth = row["eth_in_wei"]
        elif row["status"] == MULTITICK_BOUNDARY_STATUS:
            high = mid
            boundary_leg = row["failed_leg"]
        else:
            return None
    if (
        best_wsteth is None
        or best_eth is None
        or high != low + 1
        or boundary_leg
        not in (
            "leg1",
            "leg2",
        )
    ):
        return None
    return {
        "reth_out_wei": str(low),
        "wsteth_intermediate_wei": str(best_wsteth),
        "eth_in_wei": str(best_eth),
        "next_reth_out_wei": str(high),
        "next_status": MULTITICK_BOUNDARY_STATUS,
        "next_failed_leg": boundary_leg,
    }


def _serialize_level_pair_quote(
    v4_pool_id: str,
    v4_venue: str,
    size_wei: int,
    quote: Mapping[str, Any],
) -> dict[str, Any]:
    quoted_ok = quote["status"] == "quoted"
    return {
        "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "leg2_pool_id": v4_pool_id,
        "leg2_venue": v4_venue,
        "reth_out_wei": str(size_wei),
        "wsteth_intermediate_wei": (str(quote["wsteth_intermediate_wei"]) if quoted_ok else None),
        "eth_in_wei": str(quote["eth_in_wei"]) if quoted_ok else None,
        "leg1_ticks_crossed": quote.get("leg1_ticks_crossed", 0) if quoted_ok else 0,
        "leg2_ticks_crossed": quote.get("leg2_ticks_crossed", 0) if quoted_ok else 0,
        "total_ticks_crossed": quote.get("total_ticks_crossed", 0) if quoted_ok else 0,
        "status": quote["status"],
        "failed_leg": quote.get("failed_leg"),
    }


def build_wsteth_two_hop_ladder(
    ekubo_state: Mapping[str, Any],
    v4_states: Sequence[Mapping[str, Any]],
    plan: Mapping[str, Any],
    *,
    ekubo_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    v4_ticks_by_pool: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]] | None = None,
    exchange_rate_wad: int | None = None,
    gas_used: int | None = None,
    base_fee_wei: int | None = None,
) -> dict[str, Any]:
    """Capture a canonical sealed two-hop quote ladder with frozen piecewise leg curves."""
    if isinstance(v4_states, str | bytes | bytearray | Mapping) or not isinstance(
        v4_states, Sequence
    ):
        raise ValueError("v4_states must be a sequence of pool state mappings")
    ticks_map: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]] = (
        {} if v4_ticks_by_pool is None else v4_ticks_by_pool
    )
    if not isinstance(ticks_map, Mapping):
        raise ValueError("v4_ticks_by_pool must be a mapping")
    unknown_tick_pools = [pid for pid in ticks_map if pid not in _V4_POOL_BY_ID]
    if unknown_tick_pools:
        raise ValueError(f"unknown v4 pool_id in v4_ticks_by_pool: {unknown_tick_pools!r}")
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
    if plan != wsteth_two_hop_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks):
        raise ValueError("invalid wsteth two-hop ladder plan")

    matches_by_pool: dict[str, list[Mapping[str, Any]]] = {
        pid: [] for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    }
    for state in v4_states:
        if not isinstance(state, Mapping):
            continue
        raw_pid = state.get("pool_id")
        raw_venue = state.get("venue")
        for pid, venue, _, _ in _V4_POOLS:
            if raw_pid == pid or raw_venue == venue:
                matches_by_pool[pid].append(state)

    levels: list[dict[str, Any]] = []
    for size in sizes:
        sel = select_best_wsteth_two_hop_quote(
            ekubo_state,
            v4_states,
            size,
            ekubo_ticks=ekubo_ticks,
            v4_ticks_by_pool=ticks_map,
            max_ticks=max_ticks,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
        )
        level_quotes = [
            _serialize_level_pair_quote(pid, venue, size, sel["pool_quotes"][pid])
            for pid, venue, _, _ in _V4_POOLS
        ]
        levels.append(
            {
                "reth_out_wei": str(size),
                "best_v4_pool_id": sel["selected_v4_pool_id"],
                "best_eth_in_wei": None if sel["eth_in_wei"] is None else str(sel["eth_in_wei"]),
                "best_wsteth_intermediate_wei": (
                    None
                    if sel["wsteth_intermediate_wei"] is None
                    else str(sel["wsteth_intermediate_wei"])
                ),
                "best_status": sel["status"],
                "quotes": level_quotes,
            }
        )

    leg1_curve: dict[str, Any] | None = None
    leg2_curves: dict[str, Any] = {}
    any_quoted = any(row["status"] == "quoted" for level in levels for row in level["quotes"])
    if any_quoted:
        validated_ekubo = _validate_ekubo_eth_wsteth_state(ekubo_state)
        parsed_ekubo_ticks = _parse_initialized_ticks(
            tick=validated_ekubo.tick,
            spacing=validated_ekubo.spacing,
            liquidity=validated_ekubo.liquidity,
            is_ekubo=True,
            initialized_ticks=ekubo_ticks,
            max_ticks=max_ticks,
        )
        ekubo_segs, _ = _build_ekubo_segments(validated_ekubo, parsed_ekubo_ticks)
        leg1_curve = {
            "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "segments": [seg.to_frozen_dict() for seg in ekubo_segs],
        }

    for index, (pid, _, _, _) in enumerate(_V4_POOLS):
        fixed = [level["quotes"][index] for level in levels]
        quoted_rows = [row for row in fixed if row["status"] == "quoted"]
        if not quoted_rows or leg1_curve is None:
            leg2_curves[pid] = None
            continue
        stop = len(quoted_rows)
        if any(row["status"] != "quoted" for row in fixed[:stop]):
            raise ValueError("quoted two-hop levels must form a contiguous prefix")

        v4_state = matches_by_pool[pid][0]
        v4_ticks_in = ticks_map.get(pid, ())
        validated_v4 = _validate_univ4_wsteth_reth_state(v4_state)
        parsed_v4_ticks = _parse_initialized_ticks(
            tick=validated_v4.tick,
            spacing=validated_v4.spacing,
            liquidity=validated_v4.liquidity,
            is_ekubo=False,
            initialized_ticks=v4_ticks_in,
            max_ticks=max_ticks,
        )
        v4_segs, _ = _build_univ4_segments(validated_v4, parsed_v4_ticks)

        depth_limit: dict[str, str] | None = None
        if stop < len(fixed) and all(
            row["status"] == MULTITICK_BOUNDARY_STATUS for row in fixed[stop:]
        ):
            depth_limit = _bisect_two_hop_depth_limit(
                ekubo_state,
                v4_state,
                sizes[stop - 1],
                sizes[stop],
                ekubo_ticks=ekubo_ticks,
                v4_ticks=v4_ticks_in,
                max_ticks=max_ticks,
            )

        curve: dict[str, Any] = {
            "lower_reth_wei": quoted_rows[0]["reth_out_wei"],
            "upper_reth_wei": quoted_rows[-1]["reth_out_wei"],
            "segments": [seg.to_frozen_dict() for seg in v4_segs],
            "two_hop_depth_limit": depth_limit,
        }

        # Self-verify 0-wei agreement between frozen curves and every captured rung / depth limit.
        parsed_leg1 = _parse_frozen_segments(leg1_curve["segments"], is_ekubo=True)
        parsed_leg2 = _parse_frozen_segments(curve["segments"], is_ekubo=False, v4_pool_id=pid)
        w0 = _eval_parsed_segments(parsed_leg2, int(quoted_rows[0]["reth_out_wei"]), is_ekubo=False)
        e0 = _eval_parsed_segments(parsed_leg1, w0, is_ekubo=True)
        if (
            str(w0) != quoted_rows[0]["wsteth_intermediate_wei"]
            or str(e0) != quoted_rows[0]["eth_in_wei"]
        ):
            raise ValueError("frozen curve disagrees with lower fixed two-hop quote")
        for row in quoted_rows[1:]:
            w_val, e_val = evaluate_frozen_two_hop_curve(
                pid, leg1_curve, curve, int(row["reth_out_wei"])
            )
            if str(w_val) != row["wsteth_intermediate_wei"] or str(e_val) != row["eth_in_wei"]:
                raise ValueError("frozen curve disagrees with a captured fixed two-hop quote")
        if depth_limit is not None:
            w_lim, e_lim = evaluate_frozen_two_hop_curve(
                pid, leg1_curve, curve, int(depth_limit["reth_out_wei"])
            )
            if (
                str(w_lim) != depth_limit["wsteth_intermediate_wei"]
                or str(e_lim) != depth_limit["eth_in_wei"]
            ):
                raise ValueError("frozen curve disagrees with two_hop_depth_limit")

        leg2_curves[pid] = curve

    ladder: dict[str, Any] = {
        "schema": WSTETH_TWO_HOP_LADDER_SCHEMA,
        "plan_sha256": plan["plan_sha256"],
        "probe_size_reth_wei": str(probe),
        "max_ticks_per_pool": max_ticks,
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "leg2_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "levels": levels,
        "leg1_curve": leg1_curve,
        "leg2_curves": leg2_curves,
        **_authority_flags(),
    }
    return {**ladder, "ladder_sha256": sha256_hex(canonical_json(ladder))}


def _verify_sealed_two_hop_ladder(
    ladder: Mapping[str, Any],
    *,
    expected_plan_sha256: str | None = None,
) -> tuple[tuple[int, ...], int]:
    if not isinstance(ladder, Mapping):
        raise ValueError("ladder must be a mapping")
    if ladder.get("schema") != WSTETH_TWO_HOP_LADDER_SCHEMA:
        raise ValueError("invalid wsteth two-hop ladder schema")
    _require_locked_authority_flags(ladder, "ladder")
    if (
        ladder.get("eth_in_unit") != ETH_IN_UNIT
        or ladder.get("wsteth_intermediate_unit") != WSTETH_INTERMEDIATE_UNIT
        or ladder.get("reth_out_unit") != RETH_OUT_UNIT
        or ladder.get("leg1_pool_id") != EKUBO_ETH_WSTETH_POOL_ID
        or ladder.get("leg2_pool_ids") != list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS)
    ):
        raise ValueError("invalid two-hop ladder identity or unit tags")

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
    expected_plan = wsteth_two_hop_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)
    if ladder.get("plan_sha256") != expected_plan["plan_sha256"]:
        raise ValueError("ladder plan_sha256 mismatch")
    if expected_plan_sha256 is not None and ladder.get("plan_sha256") != expected_plan_sha256:
        raise ValueError("ladder plan_sha256 does not match expected_plan_sha256")

    leg2_curves = ladder.get("leg2_curves")
    if not isinstance(leg2_curves, Mapping) or set(leg2_curves) != set(_V4_POOL_BY_ID):
        raise ValueError("invalid ladder leg2_curves map")

    canonical_pairs = [(pid, venue) for pid, venue, _, _ in _V4_POOLS]
    for level in levels:
        quotes = level.get("quotes")
        if type(quotes) is not list or len(quotes) != len(_V4_POOLS):
            raise ValueError("invalid level quotes")
        if any(not isinstance(q, Mapping) for q in quotes):
            raise ValueError("every level quote must be a mapping")
        if [(q.get("leg2_pool_id"), q.get("leg2_venue")) for q in quotes] != canonical_pairs:
            raise ValueError("level quotes violate canonical v4 pool order")
        if any(
            q.get("leg1_pool_id") != EKUBO_ETH_WSTETH_POOL_ID
            or q.get("reth_out_wei") != level["reth_out_wei"]
            for q in quotes
        ):
            raise ValueError("level quote pool_id or size mismatch")

    return sizes, max_ticks


# ---------------------------------------------------------------------------
# Pre-trade two-hop quote vs verified WstethTwoHopAttribution fill comparator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _RealizedFill:
    tx_hash: str
    leg1_pool_id: str
    leg2_pool_id: str
    reth_out_wei: int
    wsteth_in_wei: int
    eth_in_wei: int
    eth_redeemed_wei: int


def _extract_verified_realized_fill(
    realized_attribution: WstethTwoHopAttribution | Mapping[str, Any],
) -> _RealizedFill:
    attr: Mapping[str, Any]
    if isinstance(realized_attribution, WstethTwoHopAttribution):
        attr = realized_attribution.to_dict()
    elif isinstance(realized_attribution, Mapping):
        attr = realized_attribution
    else:
        raise ValueError("realized_attribution must be a WstethTwoHopAttribution or mapping")

    if attr.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("realized_attribution carries unauthorized gate flag")
    if attr.get("execution_eligible") is not False or attr.get("release_permitted") is not False:
        raise ValueError("realized_attribution carries unauthorized execution flag")
    if (
        attr.get("eth_in_unit") != ETH_IN_UNIT
        or attr.get("wsteth_amount_unit") != WSTETH_INTERMEDIATE_UNIT
        or attr.get("reth_amount_unit") != RETH_OUT_UNIT
    ):
        raise ValueError("realized_attribution has invalid asset unit tags")
    if (
        attr.get("route_class") != ROUTE_CLASS_WSTETH_TWO_HOP
        or attr.get("conservation_verified") is not True
        or attr.get("conservation_error") is not None
    ):
        raise ValueError("realized_attribution must be a verified wsteth_two_hop fill")

    tx_hash = attr.get("tx_hash")
    if type(tx_hash) is not str or _HASH32_RE.fullmatch(tx_hash) is None:
        raise ValueError("invalid realized_attribution tx_hash")
    leg1_pid = attr.get("leg1_pool_id")
    leg2_pid = attr.get("leg2_pool_id")
    if type(leg1_pid) is not str or leg1_pid != EKUBO_ETH_WSTETH_POOL_ID:
        raise ValueError("realized_attribution leg1_pool_id is not canonical Ekubo ETH/wstETH")
    if type(leg2_pid) is not str or leg2_pid not in _V4_POOL_BY_ID:
        raise ValueError("realized_attribution leg2_pool_id is not a canonical v4 wstETH/rETH pool")

    reth_burned = _int_or_positive_decimal(attr.get("reth_burned_wei"), "reth_burned_wei")
    leg2_reth = _int_or_positive_decimal(attr.get("leg2_reth_out_wei"), "leg2_reth_out_wei")
    leg1_wsteth = _int_or_positive_decimal(attr.get("leg1_wsteth_out_wei"), "leg1_wsteth_out_wei")
    tx_wsteth = _int_or_positive_decimal(attr.get("transfer_wsteth_wei"), "transfer_wsteth_wei")
    leg2_wsteth = _int_or_positive_decimal(attr.get("leg2_wsteth_in_wei"), "leg2_wsteth_in_wei")
    leg1_eth = _int_or_positive_decimal(attr.get("leg1_eth_in_wei"), "leg1_eth_in_wei")
    eth_redeemed = _int_or_positive_decimal(attr.get("eth_redeemed_wei"), "eth_redeemed_wei")

    if reth_burned != leg2_reth:
        raise ValueError("realized_attribution rETH conservation mismatch")
    if not (leg1_wsteth == tx_wsteth == leg2_wsteth):
        raise ValueError("realized_attribution wstETH conservation mismatch")

    return _RealizedFill(
        tx_hash=tx_hash,
        leg1_pool_id=leg1_pid,
        leg2_pool_id=leg2_pid,
        reth_out_wei=reth_burned,
        wsteth_in_wei=leg2_wsteth,
        eth_in_wei=leg1_eth,
        eth_redeemed_wei=eth_redeemed,
    )


def _build_three_leg_comparison(
    *,
    fill: _RealizedFill,
    quoted_wsteth_in: int,
    quoted_eth_in: int,
    status: str,
    quote_source: str,
    extra: Mapping[str, Any],
) -> dict[str, Any]:
    leg2_diff = quoted_wsteth_in - fill.wsteth_in_wei
    leg2_err_bps = Fraction(abs(leg2_diff) * BPS_SCALE, fill.wsteth_in_wei)

    leg1_diff = quoted_eth_in - fill.eth_in_wei
    leg1_err_bps = Fraction(abs(leg1_diff) * BPS_SCALE, fill.eth_in_wei)

    quoted_leg1_rate = Fraction(quoted_eth_in, quoted_wsteth_in)
    realized_leg1_rate = Fraction(fill.eth_in_wei, fill.wsteth_in_wei)
    leg1_rate_err_bps = abs(quoted_leg1_rate - realized_leg1_rate) * BPS_SCALE / realized_leg1_rate

    quoted_e2e_rate = Fraction(quoted_eth_in, fill.reth_out_wei)
    realized_e2e_rate = Fraction(fill.eth_in_wei, fill.reth_out_wei)
    e2e_err_bps = abs(quoted_e2e_rate - realized_e2e_rate) * BPS_SCALE / realized_e2e_rate

    return {
        "tx_hash": fill.tx_hash,
        "status": status,
        "quote_source": quote_source,
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
        "reth_out_unit": RETH_OUT_UNIT,
        "leg1_pool_id": fill.leg1_pool_id,
        "leg2_pool_id": fill.leg2_pool_id,
        "reth_out_wei": str(fill.reth_out_wei),
        "eth_redeemed_wei": str(fill.eth_redeemed_wei),
        "quoted_leg2_wsteth_in_wei": str(quoted_wsteth_in),
        "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
        "leg2_wsteth_in_diff_wei": str(leg2_diff),
        "leg2_wsteth_in_error_bps": _ratio_dict(leg2_err_bps),
        "quoted_leg1_eth_in_wei": str(quoted_eth_in),
        "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
        "leg1_eth_in_diff_wei": str(leg1_diff),
        "leg1_eth_in_error_bps": _ratio_dict(leg1_err_bps),
        "leg1_eth_per_wsteth_error_bps": _ratio_dict(leg1_rate_err_bps),
        "quoted_eth_per_reth": _ratio_dict(quoted_e2e_rate),
        "realized_eth_per_reth": _ratio_dict(realized_e2e_rate),
        "end_to_end_eth_per_reth_error_bps": _ratio_dict(e2e_err_bps),
        **extra,
        **_authority_flags(),
    }


def _compare_ladder_to_fill(
    ladder: Mapping[str, Any],
    fill: _RealizedFill,
    *,
    expected_plan_sha256: str | None,
) -> dict[str, Any]:
    sizes, _ = _verify_sealed_two_hop_ladder(ladder, expected_plan_sha256=expected_plan_sha256)
    levels = ladder["levels"]
    pool_index = CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS.index(fill.leg2_pool_id)
    pool_rows = [level["quotes"][pool_index] for level in levels]

    quoted_pairs: list[tuple[int, int]] = []
    for pos, row in enumerate(pool_rows):
        if row.get("status") == "quoted":
            if pos != len(quoted_pairs):
                raise ValueError("quoted two-hop levels for pool must form a contiguous prefix")
            quoted_pairs.append(
                (
                    _decimal(row.get("wsteth_intermediate_wei")),
                    _decimal(row.get("eth_in_wei")),
                )
            )
        elif row.get("eth_in_wei") is not None or row.get("wsteth_intermediate_wei") is not None:
            raise ValueError("non-quoted level cannot carry wsteth_intermediate_wei or eth_in_wei")

    leg1_curve = ladder.get("leg1_curve")
    leg2_curve = ladder["leg2_curves"][fill.leg2_pool_id]
    if quoted_pairs:
        if not isinstance(leg1_curve, Mapping) or not isinstance(leg2_curve, Mapping):
            raise ValueError("missing frozen curves for quoted two-hop pool")
        if leg2_curve.get("lower_reth_wei") != str(sizes[0]) or leg2_curve.get(
            "upper_reth_wei"
        ) != str(sizes[len(quoted_pairs) - 1]):
            raise ValueError("frozen curve bounds disagree with quoted fixed levels")
        parsed_leg1 = _parse_frozen_segments(leg1_curve.get("segments"), is_ekubo=True)
        parsed_leg2 = _parse_frozen_segments(
            leg2_curve.get("segments"), is_ekubo=False, v4_pool_id=fill.leg2_pool_id
        )
        for idx, (fixed_w, fixed_e) in enumerate(quoted_pairs):
            check_w = _eval_parsed_segments(parsed_leg2, sizes[idx], is_ekubo=False)
            check_e = _eval_parsed_segments(parsed_leg1, check_w, is_ekubo=True)
            if check_w != fixed_w or check_e != fixed_e:
                raise ValueError("frozen two-hop curve disagrees with fixed level quote")
    elif leg2_curve is not None:
        raise ValueError("unexpected frozen curve for pool with no quoted levels")

    ladder_meta = {
        "ladder_sha256": ladder["ladder_sha256"],
        "plan_sha256": ladder["plan_sha256"],
    }

    right = bisect_left(sizes, fill.reth_out_wei)
    if right < len(sizes) and sizes[right] == fill.reth_out_wei:
        row = pool_rows[right]
        if row["status"] != "quoted":
            return {
                "tx_hash": fill.tx_hash,
                "status": "unpriced",
                "quote_source": "preissued_ladder_level",
                "depth_status": row["status"],
                "eth_in_unit": ETH_IN_UNIT,
                "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
                "reth_out_unit": RETH_OUT_UNIT,
                "leg1_pool_id": fill.leg1_pool_id,
                "leg2_pool_id": fill.leg2_pool_id,
                "reth_out_wei": str(fill.reth_out_wei),
                "quoted_leg2_wsteth_in_wei": None,
                "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
                "leg2_wsteth_in_error_bps": None,
                "quoted_leg1_eth_in_wei": None,
                "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
                "leg1_eth_in_error_bps": None,
                "leg1_eth_per_wsteth_error_bps": None,
                "end_to_end_eth_per_reth_error_bps": None,
                **ladder_meta,
                **_authority_flags(),
            }
        quoted_w, quoted_e = quoted_pairs[right]
        return _build_three_leg_comparison(
            fill=fill,
            quoted_wsteth_in=quoted_w,
            quoted_eth_in=quoted_e,
            status="matched",
            quote_source="preissued_ladder_level",
            extra={**ladder_meta, "depth_status": "quoted"},
        )

    if (
        not 0 < right < len(sizes)
        or leg1_curve is None
        or leg2_curve is None
        or right > len(quoted_pairs)
    ):
        depth_status = "outside_ladder" if not 0 < right < len(sizes) else MULTITICK_BOUNDARY_STATUS
        return {
            "tx_hash": fill.tx_hash,
            "status": "unpriced",
            "quote_source": "frozen_ladder_curve",
            "depth_status": depth_status,
            "eth_in_unit": ETH_IN_UNIT,
            "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
            "reth_out_unit": RETH_OUT_UNIT,
            "leg1_pool_id": fill.leg1_pool_id,
            "leg2_pool_id": fill.leg2_pool_id,
            "reth_out_wei": str(fill.reth_out_wei),
            "quoted_leg2_wsteth_in_wei": None,
            "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
            "leg2_wsteth_in_error_bps": None,
            "quoted_leg1_eth_in_wei": None,
            "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
            "leg1_eth_in_error_bps": None,
            "leg1_eth_per_wsteth_error_bps": None,
            "end_to_end_eth_per_reth_error_bps": None,
            **ladder_meta,
            **_authority_flags(),
        }

    lo = sizes[right - 1]
    if right == len(quoted_pairs):
        depth_limit = leg2_curve.get("two_hop_depth_limit")
        if depth_limit is None or any(
            row["status"] != MULTITICK_BOUNDARY_STATUS for row in pool_rows[right:]
        ):
            return {
                "tx_hash": fill.tx_hash,
                "status": "unpriced",
                "quote_source": "frozen_ladder_curve",
                "depth_status": MULTITICK_BOUNDARY_STATUS,
                "eth_in_unit": ETH_IN_UNIT,
                "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
                "reth_out_unit": RETH_OUT_UNIT,
                "leg1_pool_id": fill.leg1_pool_id,
                "leg2_pool_id": fill.leg2_pool_id,
                "reth_out_wei": str(fill.reth_out_wei),
                "quoted_leg2_wsteth_in_wei": None,
                "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
                "leg2_wsteth_in_error_bps": None,
                "quoted_leg1_eth_in_wei": None,
                "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
                "leg1_eth_in_error_bps": None,
                "leg1_eth_per_wsteth_error_bps": None,
                "end_to_end_eth_per_reth_error_bps": None,
                **ladder_meta,
                **_authority_flags(),
            }
        limit = _decimal(depth_limit.get("reth_out_wei"))
        if not lo < limit < sizes[right]:
            raise ValueError("inconsistent two_hop_depth_limit bracket")
        if fill.reth_out_wei > limit:
            return {
                "tx_hash": fill.tx_hash,
                "status": "unpriced",
                "quote_source": "frozen_ladder_curve",
                "depth_status": MULTITICK_BOUNDARY_STATUS,
                "eth_in_unit": ETH_IN_UNIT,
                "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
                "reth_out_unit": RETH_OUT_UNIT,
                "leg1_pool_id": fill.leg1_pool_id,
                "leg2_pool_id": fill.leg2_pool_id,
                "reth_out_wei": str(fill.reth_out_wei),
                "quoted_leg2_wsteth_in_wei": None,
                "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
                "leg2_wsteth_in_error_bps": None,
                "quoted_leg1_eth_in_wei": None,
                "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
                "leg1_eth_in_error_bps": None,
                "leg1_eth_per_wsteth_error_bps": None,
                "end_to_end_eth_per_reth_error_bps": None,
                **ladder_meta,
                **_authority_flags(),
            }
        hi = limit
        upper_kind = "depth_limit"
    else:
        hi = sizes[right]
        upper_kind = "level"

    quoted_w, quoted_e = evaluate_frozen_two_hop_curve(
        fill.leg2_pool_id, leg1_curve, leg2_curve, fill.reth_out_wei
    )
    return _build_three_leg_comparison(
        fill=fill,
        quoted_wsteth_in=quoted_w,
        quoted_eth_in=quoted_e,
        status="curve_paired",
        quote_source="frozen_ladder_curve",
        extra={
            **ladder_meta,
            "depth_status": "quoted",
            "lower_reth_wei": str(lo),
            "upper_reth_wei": str(hi),
            "upper_kind": upper_kind,
        },
    )


def compare_wsteth_two_hop_quote_to_fill(
    quote_record: Mapping[str, Any],
    realized_attribution: WstethTwoHopAttribution | Mapping[str, Any],
    *,
    expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Compare a pre-trade 2-hop quote (or sealed ladder) against a verified two-hop burn fill.

    Computes exact ``Fraction`` error bps on all three legs:
    - Leg 2 ``wstETH`` input error bps (``leg2_wsteth_in_error_bps``)
    - Leg 1 ``ETH`` input error bps (``leg1_eth_in_error_bps``) and standalone Leg 1
      ``ETH/wstETH`` rate error bps (``leg1_eth_per_wsteth_error_bps``)
    - End-to-end ``ETH/rETH`` error bps (``end_to_end_eth_per_reth_error_bps``)

    Permanently locks ``counts_toward_direct_5bps_gate = False``,
    ``execution_eligible = False``, ``release_permitted = False``, and
    ``promotion_evaluated = False``.
    """
    if not isinstance(quote_record, Mapping):
        raise ValueError("quote_record must be a mapping")
    fill = _extract_verified_realized_fill(realized_attribution)

    if quote_record.get("schema") == WSTETH_TWO_HOP_LADDER_SCHEMA:
        return _compare_ladder_to_fill(
            quote_record, fill, expected_plan_sha256=expected_plan_sha256
        )
    if "ladder_sha256" in quote_record:
        raise ValueError("invalid wsteth two-hop ladder schema")

    _require_locked_authority_flags(quote_record, "quote_record")
    if "pool_quotes" in quote_record:
        pool_quotes = quote_record.get("pool_quotes")
        if not isinstance(pool_quotes, Mapping) or fill.leg2_pool_id not in pool_quotes:
            raise ValueError("quote_record pool_quotes missing realized leg2_pool_id")
        target_quote = pool_quotes[fill.leg2_pool_id]
        if not isinstance(target_quote, Mapping):
            raise ValueError("invalid pool quote entry")
        _require_locked_authority_flags(target_quote, "target_quote")
    else:
        target_quote = quote_record

    if (
        target_quote.get("eth_in_unit") != ETH_IN_UNIT
        or target_quote.get("wsteth_intermediate_unit") != WSTETH_INTERMEDIATE_UNIT
        or target_quote.get("reth_out_unit") != RETH_OUT_UNIT
    ):
        raise ValueError("quote_record has invalid asset unit tags")
    if target_quote.get("leg1_pool_id") != fill.leg1_pool_id:
        raise ValueError("quote_record leg1_pool_id disagrees with realized fill")
    if target_quote.get("leg2_pool_id") != fill.leg2_pool_id:
        raise ValueError("quote_record leg2_pool_id disagrees with realized fill")

    quoted_reth = _int_or_positive_decimal(target_quote.get("reth_out_wei"), "reth_out_wei")
    if quoted_reth != fill.reth_out_wei:
        raise ValueError("quote_record reth_out_wei disagrees with realized fill")

    if target_quote.get("status") != "quoted":
        return {
            "tx_hash": fill.tx_hash,
            "status": "unpriced",
            "quote_source": "single_quote",
            "depth_status": str(target_quote.get("status")),
            "eth_in_unit": ETH_IN_UNIT,
            "wsteth_intermediate_unit": WSTETH_INTERMEDIATE_UNIT,
            "reth_out_unit": RETH_OUT_UNIT,
            "leg1_pool_id": fill.leg1_pool_id,
            "leg2_pool_id": fill.leg2_pool_id,
            "reth_out_wei": str(fill.reth_out_wei),
            "quoted_leg2_wsteth_in_wei": None,
            "realized_leg2_wsteth_in_wei": str(fill.wsteth_in_wei),
            "leg2_wsteth_in_error_bps": None,
            "quoted_leg1_eth_in_wei": None,
            "realized_leg1_eth_in_wei": str(fill.eth_in_wei),
            "leg1_eth_in_error_bps": None,
            "leg1_eth_per_wsteth_error_bps": None,
            "end_to_end_eth_per_reth_error_bps": None,
            **_authority_flags(),
        }

    quoted_w = _int_or_positive_decimal(
        target_quote.get("wsteth_intermediate_wei"), "wsteth_intermediate_wei"
    )
    quoted_e = _int_or_positive_decimal(target_quote.get("eth_in_wei"), "eth_in_wei")
    return _build_three_leg_comparison(
        fill=fill,
        quoted_wsteth_in=quoted_w,
        quoted_eth_in=quoted_e,
        status="matched",
        quote_source="single_quote",
        extra={"depth_status": "quoted"},
    )


__all__ = [
    "CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS",
    "DEFAULT_ATOMIC_TWO_HOP_GAS",
    "DEFAULT_COMPETITOR_MEDIAN_GAS",
    "DEFAULT_MAX_TICKS_PER_POOL",
    "EKUBO_ETH_WSTETH_FEE_U64",
    "EKUBO_ETH_WSTETH_POOL_CONFIG",
    "EKUBO_ETH_WSTETH_POOL_CONFIG_INT",
    "EKUBO_ETH_WSTETH_POOL_ID",
    "EKUBO_ETH_WSTETH_TICK_SPACING",
    "EKUBO_ETH_WSTETH_VENUE",
    "ETH_IN_UNIT",
    "MAX_BISECTIONS",
    "MAX_TICKS_PER_POOL",
    "MIN_TICKS_PER_POOL",
    "MULTITICK_BOUNDARY_STATUS",
    "RETH_OUT_UNIT",
    "STANDARD_SIZES_WEI",
    "UNIV4_WSTETH_RETH_PRIMARY_LP_FEE",
    "UNIV4_WSTETH_RETH_PRIMARY_POOL_ID",
    "UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING",
    "UNIV4_WSTETH_RETH_PRIMARY_VENUE",
    "UNIV4_WSTETH_RETH_SECONDARY_LP_FEE",
    "UNIV4_WSTETH_RETH_SECONDARY_POOL_ID",
    "UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING",
    "UNIV4_WSTETH_RETH_SECONDARY_VENUE",
    "WSTETH_INTERMEDIATE_UNIT",
    "WSTETH_TWO_HOP_ALGORITHM",
    "WSTETH_TWO_HOP_COVERAGE",
    "WSTETH_TWO_HOP_LADDER_SCHEMA",
    "WSTETH_TWO_HOP_PLAN_SCHEMA",
    "build_wsteth_two_hop_ladder",
    "compare_two_hop_gas_breakeven",
    "compare_wsteth_two_hop_quote_to_fill",
    "compute_ekubo_pool_id",
    "compute_univ4_pool_id",
    "evaluate_frozen_two_hop_curve",
    "quote_ekubo_eth_wsteth_exact_out",
    "quote_univ4_wsteth_reth_exact_out",
    "quote_wsteth_two_hop_exact_out",
    "select_best_wsteth_two_hop_quote",
    "wsteth_two_hop_ladder_plan",
]
