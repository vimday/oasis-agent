"""Pure-integer size-aware concentrated-liquidity depth quoter for Ethereum rETH burns.

Models exact single-active-tick price impact and capacity across Ethereum Mainnet direct
rETH liquidity venues in both orientations:

- ``eth_reth`` (``token0 = ETH``, ``token1 = rETH``):
  - Ekubo Core direct ETH/rETH pool (``tick_spacing = 1000``, Q128 ``fixed_sqrt_ratio_x128``,
    ``fee_u64 / 2**64``, tick base ``1.000001``)
  - Uniswap v4 ETH/rETH pools (``e8cd99d0`` ``tick_spacing = 10``, ``c1acf514``
    ``tick_spacing = 205``, Q96 ``sqrt_price_x96``, ``fee_pips / 1_000_000``, tick base
    ``1.0001``)
- ``reth_weth`` (``token0 = rETH``, ``token1 = WETH``):
  - Uniswap v3 rETH/WETH pools (``univ3_100`` ``tick_spacing = 1``, ``univ3_500``
    ``tick_spacing = 10``, Q96 ``sqrt_price_x96``, ``fee_pips / 1_000_000``, tick base
    ``1.0001``)

All prices, capacities, fees, impacts, and spreads use strict Python ``int`` values (never
``bool`` or ``float``). Capacities and fill ratios are floored; ETH inputs and costs are
ceiled; orders exceeding active-tick capacity fail closed with
``executable_in_active_tick = False`` and ``crosses_active_tick = True``.

Zero network, RPC, key, signing, or broadcast authority: every quote and venue selection
carries ``execution_eligible = False`` and ``release_permitted = False``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
Q64: Final[int] = 1 << 64
Q96: Final[int] = 1 << 96
Q128: Final[int] = 1 << 128
Q192: Final[int] = 1 << 192
Q256: Final[int] = 1 << 256
Q384: Final[int] = 1 << 384
UINT128_MAX: Final[int] = (1 << 128) - 1
UINT160_MAX: Final[int] = (1 << 160) - 1
UINT192_MAX: Final[int] = (1 << 192) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1
FEE_PIPS_DENOMINATOR: Final[int] = 1_000_000
# Canonical @uniswap/v4-core/src/libraries/ProtocolFeeLibrary.sol bounds.
UNIV4_MAX_PROTOCOL_FEE: Final[int] = 1_000
UNIV4_PROTOCOL_FEE_MASK: Final[int] = 0xFFF
UNIV4_PROTOCOL_FEE_UINT24_MAX: Final[int] = 0xFFFFFF
_CANONICAL_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")

UNISWAP_MIN_TICK: Final[int] = -887_272
UNISWAP_MAX_TICK: Final[int] = 887_272
EKUBO_MIN_TICK: Final[int] = -88_722_883
EKUBO_MAX_TICK: Final[int] = 88_722_883

DEFAULT_PROBE_SIZE_RETH_WEI: Final[int] = 10**17  # 0.1 rETH
DEFAULT_LADDER_PROBE_SIZES_RETH_WEI: Final[tuple[int, ...]] = (
    10**16,  # 0.01 rETH
    10**17,  # 0.10 rETH
    10**18,  # 1.00 rETH
    5 * 10**18,  # 5.00 rETH
)

DEFAULT_VENUE_TICK_SPACINGS: Final[Mapping[str, int]] = MappingProxyType(
    {
        "univ3_100": 1,
        "univ3_500": 10,
        "univ4_eth_reth_c1acf514": 205,
        "univ4_eth_reth_e8cd99d0": 10,
        EKUBO_ETH_RETH_VENUE: 1_000,
    }
)
DEFAULT_VENUE_ORIENTATIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "univ3_100": "reth_weth",
        "univ3_500": "reth_weth",
        "univ4_eth_reth_c1acf514": "eth_reth",
        "univ4_eth_reth_e8cd99d0": "eth_reth",
        EKUBO_ETH_RETH_VENUE: "eth_reth",
    }
)

# Canonical Uniswap v3/v4 TickMath bit-exact Q128 multipliers for 1.0001^(-2^i / 2).
_UNISWAP_TICK_RATIOS: Final[tuple[int, ...]] = (
    0xFFFCB933BD6FAD37AA2D162D1A594001,
    0xFFF97272373D413259A46990580E213A,
    0xFFF2E50F5F656932EF12357CF3C7FDCC,
    0xFFE5CACA7E10E4E61C3624EAA0941CD0,
    0xFFCB9843D60F6159C9DB58835C926644,
    0xFF973B41FA98C081472E6896DFB254C0,
    0xFF2EA16466C96A3843EC78B326B52861,
    0xFE5DEE046A99A2A811C461F1969C3053,
    0xFCBE86C7900A88AEDCFFC83B479AA3A4,
    0xF987A7253AC413176F2B074CF7815E54,
    0xF3392B0822B70005940C7A398E4B70F3,
    0xE7159475A2C29B7443B29C7FA6E889D9,
    0xD097F3BDFD2022B8845AD8F792AA5825,
    0xA9F746462D870FDF8A65DC1F90E061E5,
    0x70D869A156D2A1B890BB3DF62BAF32F7,
    0x31BE135F97D08FD981231505542FCFA6,
    0x9AA508B5B7A84E1C677DE54F3E99BC9,
    0x5D6AF8DEDB81196699C329225EE604,
    0x2216E584F5FA1EA926041BEDFE98,
    0x48A170391F7DC42444E8FA2,
)

# Exact Q192 fixed-point multipliers for Ekubo 1.000001^(-2^i / 2), i = 0..26.
# Shifted >> 64 to Q128 after binary exponentiation (relative error < 3e-20 over full domain).
_EKUBO_TICK_RATIOS_Q192: Final[tuple[int, ...]] = (
    6277098596838166981684584934684516510310519183699540045808,
    6277095458291222472613316809890856525245830198633835879060,
    6277089181202041270572046237844618680627149571484264394796,
    6277076627042510108924785878163937566873851886213618115673,
    6277051518798772579613462436589901315422621428013328482199,
    6277001302612595290865470507933573253775350121433157257252,
    6276900871445420544487396247816031797228221516070893215499,
    6276700013931700390506996132530969941735618893969658831167,
    6276298318186057573678202580729604610558388141068820356820,
    6275495003816203338301735444776278412989618383043143434432,
    6273888683516157458485474646581867686384221520644709810454,
    6270677276306300472151371639340297699998166197824028000583,
    6264259392501615140706514477975307008478047331865388438818,
    6251443323807685824834872648122777132006503146363765632090,
    6225889794085399640573037919519122545416421230756231420174,
    6175095667094353573991590724025823973345657063716889065813,
    6074747248846122401512836905870168796401939744580398940372,
    5878916049636125455634129285272311813182284690696338463945,
    5505989129319116670301636694251021700533202576287362790257,
    4829604102364093589587520551490674774138905144692156482842,
    3715898956054631404669488639813454652341857994892100439007,
    2199726184740147069451696629088161426533774819524148749241,
    770864563267009903859287262263949012654270399979226160149,
    94666647116916951381014169150403381364525321922454455666,
    1427692979044383630881993226356747073361848484771637111,
    324721078029025037444549899452287196925266959014173,
    16798163063361062503542977854492043211853890,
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


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _compute_spread_bps(exchange_rate_wad: int, dex_cost_wad: int | None) -> int | None:
    if dex_cost_wad is None or dex_cost_wad <= 0:
        return None
    diff = exchange_rate_wad - dex_cost_wad
    if diff >= 0:
        return (diff * BPS_SCALE) // exchange_rate_wad
    return -_ceil_div((-diff) * BPS_SCALE, exchange_rate_wad)


def calculate_univ4_swap_fee(
    lp_fee_pips: int,
    protocol_fee: int,
    *,
    zero_for_one: bool,
) -> int:
    """Canonical ``@uniswap/v4-core`` ``ProtocolFeeLibrary.calculateSwapFee`` in pure int math.

    Extracts the directional 12-bit protocol fee from packed ``uint24`` ``slot0.protocolFee``:
    - ``zero_for_one = True`` (``eth_reth`` buying rETH): ``protocol_fee & 0xFFF``
    - ``zero_for_one = False`` (``reth_eth``): ``(protocol_fee >> 12) & 0xFFF``

    Enforces ``0 <= lp_fee_pips <= 1_000_000``, ``0 <= protocol_fee <= 0xFFFFFF``, and
    ``proto_dir <= 1_000`` (``ProtocolFeeLibrary.MAX_PROTOCOL_FEE``). Returns
    ``proto_dir + lp_fee_pips - (proto_dir * lp_fee_pips) // 1_000_000``.
    When ``protocol_fee == 0`` (or ``proto_dir == 0``), returns ``lp_fee_pips`` unchanged.
    """
    checked_lp = _check_strict_int(lp_fee_pips, "lp_fee_pips", low=0, high=FEE_PIPS_DENOMINATOR)
    checked_proto = _check_strict_int(
        protocol_fee, "protocol_fee", low=0, high=UNIV4_PROTOCOL_FEE_UINT24_MAX
    )
    if type(zero_for_one) is not bool:
        raise TypeError(f"zero_for_one must be a bool, got {type(zero_for_one).__name__}")
    proto_dir = (
        checked_proto & UNIV4_PROTOCOL_FEE_MASK
        if zero_for_one
        else (checked_proto >> 12) & UNIV4_PROTOCOL_FEE_MASK
    )
    if proto_dir > UNIV4_MAX_PROTOCOL_FEE:
        raise ValueError(
            f"directional protocol_fee {proto_dir} exceeds MAX_PROTOCOL_FEE "
            f"({UNIV4_MAX_PROTOCOL_FEE})"
        )
    if proto_dir == 0:
        return checked_lp
    swap_fee = proto_dir + checked_lp - (proto_dir * checked_lp) // FEE_PIPS_DENOMINATOR
    if swap_fee > FEE_PIPS_DENOMINATOR:
        raise ValueError(f"computed swap_fee {swap_fee} exceeds {FEE_PIPS_DENOMINATOR}")
    return swap_fee


def parse_optional_univ4_protocol_fee(value: object, name: str = "protocol_fee") -> int:
    """Parse optional UniV4 packed ``uint24`` ``protocol_fee`` (``None``, int, or decimal str)."""
    if value is None:
        return 0
    if type(value) is int:
        return _check_strict_int(value, name, low=0, high=UNIV4_PROTOCOL_FEE_UINT24_MAX)
    if type(value) is str:
        if _CANONICAL_DECIMAL_RE.fullmatch(value) is None:
            raise ValueError(f"{name} must be a canonical non-negative decimal integer string")
        return _check_strict_int(int(value), name, low=0, high=UNIV4_PROTOCOL_FEE_UINT24_MAX)
    raise TypeError(
        f"{name} must be a strict int, canonical decimal str, or None, got {type(value).__name__}"
    )


def resolve_univ4_pool_swap_fee_pips(
    *,
    venue: str,
    protocol: str,
    orientation: str,
    lp_fee_pips: int,
    protocol_fee: object = None,
) -> int:
    """Return the effective exact-out swap fee in pips for a Uniswap v3/v4 pool.

    Parses optional ``protocol_fee`` (``None``, strict ``int``, or canonical decimal ``str``).
    For ``univ4``, applies :func:`calculate_univ4_swap_fee` in the buy-rETH direction
    (``zero_for_one = (orientation == "eth_reth")``) and verifies the resulting swap fee is
    strictly below ``1_000_000`` pips. Fails closed if a non-``univ4`` pool carries a non-zero
    ``protocol_fee``.
    """
    checked_lp = _check_strict_int(
        lp_fee_pips, f"{venue}.fee_pips", low=0, high=FEE_PIPS_DENOMINATOR - 1
    )
    checked_proto = parse_optional_univ4_protocol_fee(protocol_fee, f"{venue}.protocol_fee")
    if checked_proto == 0:
        return checked_lp
    if protocol != "univ4":
        raise ValueError(f"{venue}.protocol_fee is only supported for univ4 pools")
    if orientation not in ("eth_reth", "reth_weth"):
        raise ValueError(f"invalid orientation {orientation!r} for venue {venue!r}")
    swap_fee = calculate_univ4_swap_fee(
        checked_lp,
        checked_proto,
        zero_for_one=(orientation == "eth_reth"),
    )
    return _check_strict_int(
        swap_fee, f"{venue}.swap_fee_pips", low=0, high=FEE_PIPS_DENOMINATOR - 1
    )


def uniswap_tick_to_sqrt_price_x96(tick: int) -> int:
    """Bit-exact Uniswap v3/v4 ``TickMath.getSqrtPriceAtTick(tick)`` in Q64.96."""
    checked = _check_strict_int(tick, "tick", low=UNISWAP_MIN_TICK, high=UNISWAP_MAX_TICK)
    abs_tick = -checked if checked < 0 else checked
    ratio = _UNISWAP_TICK_RATIOS[0] if (abs_tick & 1) else Q128
    for bit, multiplier in enumerate(_UNISWAP_TICK_RATIOS[1:], start=1):
        if abs_tick & (1 << bit):
            ratio = (ratio * multiplier) >> 128
    if checked > 0:
        ratio = UINT256_MAX // ratio
    return (ratio + (1 << 32) - 1) >> 32


def ekubo_tick_to_fixed_sqrt_ratio_x128(tick: int) -> int:
    """Pure-integer Ekubo fixed-point ``1.000001^(tick / 2) * 2**128`` in Q64.128."""
    checked = _check_strict_int(tick, "tick", low=EKUBO_MIN_TICK, high=EKUBO_MAX_TICK)
    abs_tick = -checked if checked < 0 else checked
    ratio = Q192
    for bit, multiplier in enumerate(_EKUBO_TICK_RATIOS_Q192):
        if abs_tick & (1 << bit):
            ratio = (ratio * multiplier) >> 192
    if checked > 0:
        ratio = Q384 // ratio
    return ratio >> 64


@dataclass(frozen=True, slots=True)
class ClDepthQuote:
    """Immutable pure-integer single-active-tick exact-output quote for buying rETH with ETH."""

    venue: str
    orientation: str
    protocol: str
    reth_out_wei: int
    tick: int
    tick_spacing: int
    active_tick_bound: int
    liquidity: int
    max_in_tick_reth_wei: int
    executable_in_active_tick: bool
    crosses_active_tick: bool
    active_tick_fill_bps: int
    marginal_effective_cost_wad: int
    eth_in_no_fee_wei: int | None
    eth_in_wei: int | None
    effective_cost_wad: int | None
    price_impact_bps: int | None
    spread_bps: int | None
    sqrt_price_next: int | None
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        if self.protocol not in ("ekubo", "univ4", "univ3"):
            raise ValueError("protocol must be 'ekubo', 'univ4', or 'univ3'")
        _check_strict_int(self.reth_out_wei, "reth_out_wei", low=1)
        _check_strict_int(self.tick, "tick")
        _check_strict_int(self.tick_spacing, "tick_spacing", low=1)
        _check_strict_int(self.active_tick_bound, "active_tick_bound")
        _check_strict_int(self.liquidity, "liquidity", low=0, high=UINT128_MAX)
        _check_strict_int(self.max_in_tick_reth_wei, "max_in_tick_reth_wei", low=0)
        if not isinstance(self.executable_in_active_tick, bool):
            raise TypeError("executable_in_active_tick must be a bool")
        if not isinstance(self.crosses_active_tick, bool):
            raise TypeError("crosses_active_tick must be a bool")
        if self.executable_in_active_tick == self.crosses_active_tick:
            raise ValueError("executable_in_active_tick and crosses_active_tick must be opposites")
        _check_strict_int(self.active_tick_fill_bps, "active_tick_fill_bps", low=0, high=BPS_SCALE)
        _check_strict_int(self.marginal_effective_cost_wad, "marginal_effective_cost_wad", low=1)
        if self.executable_in_active_tick:
            if self.active_tick_fill_bps != BPS_SCALE:
                raise ValueError("executable quote must have active_tick_fill_bps == 10000")
            _check_strict_int(self.eth_in_no_fee_wei, "eth_in_no_fee_wei", low=1)
            _check_strict_int(self.eth_in_wei, "eth_in_wei", low=1)
            _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
            _check_strict_int(self.price_impact_bps, "price_impact_bps", low=0)
            _check_strict_int(self.sqrt_price_next, "sqrt_price_next", low=1)
            if self.spread_bps is not None:
                _check_strict_int(self.spread_bps, "spread_bps")
        else:
            if (
                self.eth_in_no_fee_wei is not None
                or self.eth_in_wei is not None
                or self.effective_cost_wad is not None
                or self.price_impact_bps is not None
                or self.spread_bps is not None
                or self.sqrt_price_next is not None
            ):
                raise ValueError("crossing quote must fail closed with None cost fields")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("ClDepthQuote is shadow-only")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe float-free dictionary with wei/wad values as decimal strings."""
        return {
            "venue": self.venue,
            "orientation": self.orientation,
            "protocol": self.protocol,
            "reth_out_wei": str(self.reth_out_wei),
            "tick": self.tick,
            "tick_spacing": self.tick_spacing,
            "active_tick_bound": self.active_tick_bound,
            "liquidity": str(self.liquidity),
            "max_in_tick_reth_wei": str(self.max_in_tick_reth_wei),
            "executable_in_active_tick": self.executable_in_active_tick,
            "crosses_active_tick": self.crosses_active_tick,
            "active_tick_fill_bps": self.active_tick_fill_bps,
            "marginal_effective_cost_wad": str(self.marginal_effective_cost_wad),
            "eth_in_no_fee_wei": (
                None if self.eth_in_no_fee_wei is None else str(self.eth_in_no_fee_wei)
            ),
            "eth_in_wei": None if self.eth_in_wei is None else str(self.eth_in_wei),
            "effective_cost_wad": (
                None if self.effective_cost_wad is None else str(self.effective_cost_wad)
            ),
            "price_impact_bps": self.price_impact_bps,
            "spread_bps": self.spread_bps,
            "sqrt_price_next": None if self.sqrt_price_next is None else str(self.sqrt_price_next),
            "execution_eligible": False,
            "release_permitted": False,
        }


@dataclass(frozen=True, slots=True)
class VenueSelectionForSize:
    """Deterministic multi-venue selection result at a single target ``reth_out_wei`` size."""

    reth_out_wei: int
    exchange_rate_wad: int
    selected_venue: str | None
    selected_quote: ClDepthQuote | None
    effective_cost_wad: int | None
    spread_bps: int | None
    liquidity: int
    all_venues_cross_tick: bool
    executable_venues_count: int
    usable_venues_count: int
    marginal_best_venue: str | None
    marginal_best_effective_cost_wad: int | None
    depth_overrode_marginal: bool
    quotes: tuple[ClDepthQuote, ...]
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.reth_out_wei, "reth_out_wei", low=1)
        _check_strict_int(self.exchange_rate_wad, "exchange_rate_wad", low=1)
        if self.effective_cost_wad is not None:
            _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
        if self.spread_bps is not None:
            _check_strict_int(self.spread_bps, "spread_bps")
        _check_strict_int(self.liquidity, "liquidity", low=0, high=UINT128_MAX)
        _check_strict_int(self.executable_venues_count, "executable_venues_count", low=0)
        _check_strict_int(self.usable_venues_count, "usable_venues_count", low=0)
        if self.marginal_best_effective_cost_wad is not None:
            _check_strict_int(
                self.marginal_best_effective_cost_wad, "marginal_best_effective_cost_wad", low=1
            )
        if not isinstance(self.all_venues_cross_tick, bool):
            raise TypeError("all_venues_cross_tick must be a bool")
        if not isinstance(self.depth_overrode_marginal, bool):
            raise TypeError("depth_overrode_marginal must be a bool")
        if not isinstance(self.quotes, tuple):
            raise TypeError("quotes must be a tuple of ClDepthQuote")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("VenueSelectionForSize is shadow-only")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe float-free dictionary with wei/wad values as decimal strings."""
        return {
            "reth_out_wei": str(self.reth_out_wei),
            "exchange_rate_wad": str(self.exchange_rate_wad),
            "selected_venue": self.selected_venue,
            "effective_cost_wad": (
                None if self.effective_cost_wad is None else str(self.effective_cost_wad)
            ),
            "spread_bps": self.spread_bps,
            "liquidity": str(self.liquidity),
            "all_venues_cross_tick": self.all_venues_cross_tick,
            "executable_venues_count": self.executable_venues_count,
            "usable_venues_count": self.usable_venues_count,
            "marginal_best_venue": self.marginal_best_venue,
            "marginal_best_effective_cost_wad": (
                None
                if self.marginal_best_effective_cost_wad is None
                else str(self.marginal_best_effective_cost_wad)
            ),
            "depth_overrode_marginal": self.depth_overrode_marginal,
            "selected_quote": (
                None if self.selected_quote is None else self.selected_quote.to_dict()
            ),
            "quotes": [quote.to_dict() for quote in self.quotes],
            "execution_eligible": False,
            "release_permitted": False,
        }


def quote_cl_exact_out_eth_for_reth(
    *,
    venue: str,
    orientation: str,
    reth_out_wei: int,
    tick: int,
    tick_spacing: int,
    liquidity: int,
    sqrt_price: int,
    fee_num: int,
    fee_denom: int,
    is_ekubo: bool = False,
    exchange_rate_wad: int | None = None,
    protocol: str | None = None,
    protocol_fee: int = 0,
) -> ClDepthQuote:
    """Compute an exact pure-integer single-active-tick ETH-in quote for ``reth_out_wei`` out.

    - ``orientation == "eth_reth"`` (``token0 = ETH``, ``token1 = rETH``): buying ``rETH`` moves
      ``sqrtP`` down toward ``tick_lower = floor(tick / tick_spacing) * tick_spacing``.
    - ``orientation == "reth_weth"`` (``token0 = rETH``, ``token1 = WETH``): buying ``rETH`` moves
      ``sqrtP`` up toward ``tick_upper = (floor(tick / tick_spacing) + 1) * tick_spacing``.

    Fails closed (``executable_in_active_tick = False``, ``crosses_active_tick = True``,
    ``eth_in_wei = None``, ``effective_cost_wad = None``) whenever ``reth_out_wei`` exceeds the
    active tick's floored rETH capacity, liquidity is zero, or price denominators collapse.
    """
    if not isinstance(venue, str) or not venue:
        raise ValueError("venue must be a non-empty string")
    if orientation not in ("eth_reth", "reth_weth"):
        raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
    if not isinstance(is_ekubo, bool):
        raise TypeError("is_ekubo must be a bool")

    out_wei = _check_strict_int(reth_out_wei, "reth_out_wei", low=1)
    spacing = _check_strict_int(tick_spacing, "tick_spacing", low=1)
    liq = _check_strict_int(liquidity, "liquidity", low=0, high=UINT128_MAX)
    f_denom = _check_strict_int(fee_denom, "fee_denom", low=1)
    f_num = _check_strict_int(fee_num, "fee_num", low=0, high=f_denom - 1)
    checked_proto = _check_strict_int(
        protocol_fee, "protocol_fee", low=0, high=UNIV4_PROTOCOL_FEE_UINT24_MAX
    )
    if exchange_rate_wad is not None:
        _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)

    if is_ekubo:
        q_scale = Q128
        q_sq = Q256
        min_tick, max_tick = EKUBO_MIN_TICK, EKUBO_MAX_TICK
        checked_tick = _check_strict_int(tick, "tick", low=min_tick, high=max_tick)
        sqrt_p = _check_strict_int(sqrt_price, "sqrt_price", low=1, high=UINT192_MAX)
        resolved_protocol = "ekubo" if protocol is None else protocol
    else:
        q_scale = Q96
        q_sq = Q192
        min_tick, max_tick = UNISWAP_MIN_TICK, UNISWAP_MAX_TICK
        checked_tick = _check_strict_int(tick, "tick", low=min_tick, high=max_tick)
        sqrt_p = _check_strict_int(sqrt_price, "sqrt_price", low=1, high=UINT160_MAX)
        if protocol is not None:
            resolved_protocol = protocol
        elif venue.startswith("univ3"):
            resolved_protocol = "univ3"
        else:
            resolved_protocol = "univ4"

    if checked_proto != 0:
        if resolved_protocol != "univ4":
            raise ValueError(
                f"protocol_fee is only supported for univ4 pools, got {resolved_protocol!r}"
            )
        if f_denom != FEE_PIPS_DENOMINATOR:
            raise ValueError(
                f"univ4 protocol_fee requires fee_denom == {FEE_PIPS_DENOMINATOR}, got {f_denom}"
            )
        f_num = calculate_univ4_swap_fee(
            f_num,
            checked_proto,
            zero_for_one=(orientation == "eth_reth"),
        )
        f_num = _check_strict_int(f_num, "effective_swap_fee_pips", low=0, high=f_denom - 1)

    if orientation == "eth_reth":
        marginal_cost = _ceil_div(q_sq * WAD * f_denom, sqrt_p * sqrt_p * (f_denom - f_num))
        tick_lower = max(min_tick, (checked_tick // spacing) * spacing)
        active_bound = tick_lower
        sqrt_lower = (
            ekubo_tick_to_fixed_sqrt_ratio_x128(tick_lower)
            if is_ekubo
            else uniswap_tick_to_sqrt_price_x96(tick_lower)
        )
        max_in_tick = (
            0 if (liq == 0 or sqrt_p <= sqrt_lower) else (liq * (sqrt_p - sqrt_lower)) // q_scale
        )
    else:
        marginal_cost = _ceil_div(sqrt_p * sqrt_p * WAD * f_denom, q_sq * (f_denom - f_num))
        tick_upper = min(max_tick, ((checked_tick // spacing) + 1) * spacing)
        active_bound = tick_upper
        sqrt_upper = (
            ekubo_tick_to_fixed_sqrt_ratio_x128(tick_upper)
            if is_ekubo
            else uniswap_tick_to_sqrt_price_x96(tick_upper)
        )
        max_in_tick = (
            0
            if (liq == 0 or sqrt_upper <= sqrt_p)
            else (liq * q_scale * (sqrt_upper - sqrt_p)) // (sqrt_p * sqrt_upper)
        )

    def _crossing_quote(fill_bps: int) -> ClDepthQuote:
        return ClDepthQuote(
            venue=venue,
            orientation=orientation,
            protocol=resolved_protocol,
            reth_out_wei=out_wei,
            tick=checked_tick,
            tick_spacing=spacing,
            active_tick_bound=active_bound,
            liquidity=liq,
            max_in_tick_reth_wei=max_in_tick,
            executable_in_active_tick=False,
            crosses_active_tick=True,
            active_tick_fill_bps=fill_bps,
            marginal_effective_cost_wad=marginal_cost,
            eth_in_no_fee_wei=None,
            eth_in_wei=None,
            effective_cost_wad=None,
            price_impact_bps=None,
            spread_bps=None,
            sqrt_price_next=None,
        )

    if liq == 0 or out_wei > max_in_tick:
        fill_bps = (max_in_tick * BPS_SCALE) // out_wei
        return _crossing_quote(min(fill_bps, BPS_SCALE - 1))

    if orientation == "eth_reth":
        delta_sqrt = _ceil_div(out_wei * q_scale, liq)
        sqrt_next = sqrt_p - delta_sqrt
        if sqrt_next <= 0:
            return _crossing_quote(min((max_in_tick * BPS_SCALE) // out_wei, BPS_SCALE - 1))
        eth_in_no_fee = _ceil_div(out_wei * q_sq, sqrt_p * sqrt_next)
    else:
        denom = liq * q_scale - out_wei * sqrt_p
        if denom <= 0:
            return _crossing_quote(min((max_in_tick * BPS_SCALE) // out_wei, BPS_SCALE - 1))
        sqrt_next = _ceil_div(liq * q_scale * sqrt_p, denom)
        if sqrt_next <= sqrt_p:
            sqrt_next = sqrt_p + 1
        eth_in_no_fee = _ceil_div(liq * (sqrt_next - sqrt_p), q_scale)

    eth_in_wei = _ceil_div(eth_in_no_fee * f_denom, f_denom - f_num)
    eff_cost_wad = _ceil_div(eth_in_wei * WAD, out_wei)
    if eff_cost_wad > marginal_cost:
        impact_bps = _ceil_div((eff_cost_wad - marginal_cost) * BPS_SCALE, marginal_cost)
    else:
        impact_bps = 0
    spread = (
        None if exchange_rate_wad is None else _compute_spread_bps(exchange_rate_wad, eff_cost_wad)
    )

    return ClDepthQuote(
        venue=venue,
        orientation=orientation,
        protocol=resolved_protocol,
        reth_out_wei=out_wei,
        tick=checked_tick,
        tick_spacing=spacing,
        active_tick_bound=active_bound,
        liquidity=liq,
        max_in_tick_reth_wei=max_in_tick,
        executable_in_active_tick=True,
        crosses_active_tick=False,
        active_tick_fill_bps=BPS_SCALE,
        marginal_effective_cost_wad=marginal_cost,
        eth_in_no_fee_wei=eth_in_no_fee,
        eth_in_wei=eth_in_wei,
        effective_cost_wad=eff_cost_wad,
        price_impact_bps=impact_bps,
        spread_bps=spread,
        sqrt_price_next=sqrt_next,
    )


def quote_pool_exact_out_eth_for_reth(
    pool: Mapping[str, Any],
    reth_out_wei: int,
    *,
    exchange_rate_wad: int | None = None,
) -> ClDepthQuote | None:
    """Quote a decoded live/shadow pool dictionary at ``reth_out_wei``.

    Returns ``None`` for unusable or zero-liquidity pools. Raises ``TypeError``/``ValueError``
    if a usable pool carries malformed or floating-point fields.
    """
    if not isinstance(pool, Mapping):
        raise TypeError("pool must be a mapping")
    if not pool.get("usable", False):
        return None
    liq = _check_strict_int(pool.get("liquidity"), "pool.liquidity", low=0, high=UINT128_MAX)
    if liq <= 0:
        return None
    venue = pool.get("venue")
    if not isinstance(venue, str) or not venue:
        raise ValueError("pool.venue must be a non-empty string")

    raw_spacing = pool.get("tick_spacing", DEFAULT_VENUE_TICK_SPACINGS.get(venue))
    if raw_spacing is None:
        raise ValueError(f"unknown tick_spacing for venue {venue!r}")
    tick_spacing = _check_strict_int(raw_spacing, f"{venue}.tick_spacing", low=1)

    raw_orientation = pool.get("orientation", DEFAULT_VENUE_ORIENTATIONS.get(venue))
    if not isinstance(raw_orientation, str) or raw_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError(f"invalid orientation {raw_orientation!r} for venue {venue!r}")

    tick = pool.get("tick")
    if type(tick) is not int:
        raise TypeError(f"{venue}.tick must be a strict int")

    explicit_protocol = pool.get("protocol")
    if explicit_protocol is not None and explicit_protocol not in ("ekubo", "univ4", "univ3"):
        raise ValueError(f"invalid protocol {explicit_protocol!r} for venue {venue!r}")

    is_ekubo = "fixed_sqrt_ratio_x128" in pool or "fee_u64" in pool or venue.startswith("ekubo")
    if is_ekubo:
        if explicit_protocol in ("univ3", "univ4"):
            raise ValueError(f"{venue}.protocol mismatch for Ekubo pool: {explicit_protocol!r}")
        if (
            parse_optional_univ4_protocol_fee(pool.get("protocol_fee"), f"{venue}.protocol_fee")
            != 0
        ):
            raise ValueError(f"{venue}.protocol_fee is only supported for univ4 pools")
        sqrt_price = _check_strict_int(
            pool.get("fixed_sqrt_ratio_x128"), f"{venue}.fixed_sqrt_ratio_x128", low=1
        )
        fee_num = _check_strict_int(pool.get("fee_u64"), f"{venue}.fee_u64", low=0, high=Q64 - 1)
        fee_denom = Q64
        protocol = "ekubo"
    else:
        if explicit_protocol == "ekubo":
            raise ValueError(f"{venue}.protocol mismatch for Uniswap pool: 'ekubo'")
        sqrt_price = _check_strict_int(
            pool.get("sqrt_price_x96"), f"{venue}.sqrt_price_x96", low=1, high=UINT160_MAX
        )
        raw_fee_pips = _check_strict_int(
            pool.get("fee_pips"), f"{venue}.fee_pips", low=0, high=FEE_PIPS_DENOMINATOR - 1
        )
        fee_denom = FEE_PIPS_DENOMINATOR
        protocol = (
            explicit_protocol
            if isinstance(explicit_protocol, str)
            else ("univ3" if venue.startswith("univ3") else "univ4")
        )
        fee_num = resolve_univ4_pool_swap_fee_pips(
            venue=venue,
            protocol=protocol,
            orientation=raw_orientation,
            lp_fee_pips=raw_fee_pips,
            protocol_fee=pool.get("protocol_fee"),
        )

    return quote_cl_exact_out_eth_for_reth(
        venue=venue,
        orientation=raw_orientation,
        reth_out_wei=reth_out_wei,
        tick=tick,
        tick_spacing=tick_spacing,
        liquidity=liq,
        sqrt_price=sqrt_price,
        fee_num=fee_num,
        fee_denom=fee_denom,
        is_ekubo=is_ekubo,
        exchange_rate_wad=exchange_rate_wad,
        protocol=protocol,
    )


def select_best_venue_for_size(
    pools: Sequence[Mapping[str, Any]],
    reth_out_wei: int,
    exchange_rate_wad: int,
) -> VenueSelectionForSize:
    """Select the best venue for buying ``reth_out_wei`` rETH across usable concentrated pools.

    Selection rule:
    1. Among usable pools whose active tick covers ``reth_out_wei``
       (``executable_in_active_tick == True``), pick the lowest ``effective_cost_wad``
       (tie-break: highest ``max_in_tick_reth_wei``, then lexicographical ``venue``).
    2. If no usable pool fits inside a single active tick, set ``all_venues_cross_tick = True``
       and fall back deterministically to the usable pool with highest ``max_in_tick_reth_wei``
       (tie-break: lowest ``marginal_effective_cost_wad``, then ``venue``) while keeping
       ``effective_cost_wad = None`` fail-closed.
    """
    out_wei = _check_strict_int(reth_out_wei, "reth_out_wei", low=1)
    rate_wad = _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)

    quotes: list[ClDepthQuote] = []
    for pool in pools:
        quoted = quote_pool_exact_out_eth_for_reth(pool, out_wei, exchange_rate_wad=rate_wad)
        if quoted is not None:
            quotes.append(quoted)

    if not quotes:
        return VenueSelectionForSize(
            reth_out_wei=out_wei,
            exchange_rate_wad=rate_wad,
            selected_venue=None,
            selected_quote=None,
            effective_cost_wad=None,
            spread_bps=None,
            liquidity=0,
            all_venues_cross_tick=False,
            executable_venues_count=0,
            usable_venues_count=0,
            marginal_best_venue=None,
            marginal_best_effective_cost_wad=None,
            depth_overrode_marginal=False,
            quotes=(),
        )

    marginal_best = min(quotes, key=lambda q: (q.marginal_effective_cost_wad, q.venue))
    executable = [q for q in quotes if q.executable_in_active_tick]

    if executable:
        best = min(
            executable,
            key=lambda q: (
                q.effective_cost_wad if q.effective_cost_wad is not None else UINT256_MAX,
                -q.max_in_tick_reth_wei,
                q.venue,
            ),
        )
        return VenueSelectionForSize(
            reth_out_wei=out_wei,
            exchange_rate_wad=rate_wad,
            selected_venue=best.venue,
            selected_quote=best,
            effective_cost_wad=best.effective_cost_wad,
            spread_bps=best.spread_bps,
            liquidity=best.liquidity,
            all_venues_cross_tick=False,
            executable_venues_count=len(executable),
            usable_venues_count=len(quotes),
            marginal_best_venue=marginal_best.venue,
            marginal_best_effective_cost_wad=marginal_best.marginal_effective_cost_wad,
            depth_overrode_marginal=best.venue != marginal_best.venue,
            quotes=tuple(quotes),
        )

    deepest = min(
        quotes,
        key=lambda q: (-q.max_in_tick_reth_wei, q.marginal_effective_cost_wad, q.venue),
    )
    return VenueSelectionForSize(
        reth_out_wei=out_wei,
        exchange_rate_wad=rate_wad,
        selected_venue=deepest.venue,
        selected_quote=deepest,
        effective_cost_wad=None,
        spread_bps=None,
        liquidity=deepest.liquidity,
        all_venues_cross_tick=True,
        executable_venues_count=0,
        usable_venues_count=len(quotes),
        marginal_best_venue=marginal_best.venue,
        marginal_best_effective_cost_wad=marginal_best.marginal_effective_cost_wad,
        depth_overrode_marginal=deepest.venue != marginal_best.venue,
        quotes=tuple(quotes),
    )


def build_venue_size_ladder(
    pools: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    probe_sizes_reth_wei: Sequence[int] = DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
) -> tuple[VenueSelectionForSize, ...]:
    """Evaluate multi-venue depth-aware selection across an ordered ladder of rETH burn sizes."""
    rate_wad = _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    if not probe_sizes_reth_wei:
        raise ValueError("probe_sizes_reth_wei must be non-empty")
    checked_sizes = tuple(
        _check_strict_int(size, f"probe_sizes_reth_wei[{idx}]", low=1)
        for idx, size in enumerate(probe_sizes_reth_wei)
    )
    return tuple(select_best_venue_for_size(pools, size, rate_wad) for size in checked_sizes)


__all__ = [
    "BPS_SCALE",
    "DEFAULT_LADDER_PROBE_SIZES_RETH_WEI",
    "DEFAULT_PROBE_SIZE_RETH_WEI",
    "DEFAULT_VENUE_ORIENTATIONS",
    "DEFAULT_VENUE_TICK_SPACINGS",
    "EKUBO_MAX_TICK",
    "EKUBO_MIN_TICK",
    "FEE_PIPS_DENOMINATOR",
    "Q64",
    "Q96",
    "Q128",
    "Q192",
    "Q256",
    "Q384",
    "UNISWAP_MAX_TICK",
    "UNISWAP_MIN_TICK",
    "UNIV4_MAX_PROTOCOL_FEE",
    "UNIV4_PROTOCOL_FEE_MASK",
    "UNIV4_PROTOCOL_FEE_UINT24_MAX",
    "WAD",
    "ClDepthQuote",
    "VenueSelectionForSize",
    "build_venue_size_ladder",
    "calculate_univ4_swap_fee",
    "ekubo_tick_to_fixed_sqrt_ratio_x128",
    "parse_optional_univ4_protocol_fee",
    "quote_cl_exact_out_eth_for_reth",
    "quote_pool_exact_out_eth_for_reth",
    "resolve_univ4_pool_swap_fee_pips",
    "select_best_venue_for_size",
    "uniswap_tick_to_sqrt_price_x96",
]
