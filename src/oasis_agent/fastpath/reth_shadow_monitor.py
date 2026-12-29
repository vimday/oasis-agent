"""Pure-integer real-time rETH burn shadow monitor and virtual two-zone inventory ledger.

Evaluates live Ethereum Mainnet blocks against our empirically calibrated
:mod:`oasis_agent.fastpath.burn_win_model` and :mod:`oasis_agent.fastpath.inventory_regime`
decision engine, tracks a counterfactual resting inventory ledger (1.077 rETH + 1 wei dust
sentinel, 0.652 ETH, low-baseFee virtual rebalance), and compares every shadow decision
head-to-head against actual on-chain ``TokensBurned`` winners in the same block.

All monetary, rate, gas, and fee values are strict Python ``int`` values (never ``bool`` or
``float``). Profits are floored, costs are ceiled, and dust sentinels are enforced fail-closed.

Zero network, RPC, key, signing, or broadcast authority: every output carries
``execution_eligible = False`` and ``release_permitted = False``. Virtual fills and rebalances
are strictly counterfactual ``shadow_only`` bookkeeping, never executed trades.
"""

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, Protocol, cast

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathCallError
from oasis_agent.fastpath.burn_bribe_model import BribeCell, BribeModel, BribeQuantile
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    MAINNET_CHAIN_ID,
    SIZE_BUCKET_LABELS,
    BurnPanel,
    assign_base_fee_band,
    assign_size_bucket,
    calibrate_gas_profile_from_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    BurnWinModel,
    ExpectedValueDecision,
    WinClass,
    WinLevel,
    decide_with_win_model,
    ev_decision_to_dict,
)
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    DEFAULT_PROBE_SIZE_RETH_WEI,
    DEFAULT_VENUE_ORIENTATIONS,
    VenueSelectionForSize,
    build_venue_size_ladder,
    parse_optional_univ4_protocol_fee,
    resolve_univ4_pool_swap_fee_pips,
    select_best_venue_for_size,
)
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_GRID_CHUNKS,
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_MAX_LEGS,
    DEFAULT_MAX_TICK_STEPS,
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    MultiVenueSplitPlan,
    SplitRouteGas,
    TickLiquidityDelta,
    VenueSplitLeg,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    BITMAP_VENUES,
    DISCOVERY_TICK_BITMAP,
    MAX_MAX_TICKS_PER_VENUE,
    MIN_MAX_TICKS_PER_VENUE,
    ExactTickLiquidityDecode,
    ExactTickLiquidityPlan,
    TickBitmapPlan,
    VenueBitmapDiscovery,
    build_exact_tick_liquidity_plan,
    extract_initialized_ticks_from_bitmaps,
    extract_tick_bitmap_discovery,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
)
from oasis_agent.fastpath.inventory_regime import (
    WAD,
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RegimeDecision,
    RethBurnOpportunity,
    calibrated_reth_gas_profile,
)
from oasis_agent.fastpath.reth_recovery import InventoryProbe
from oasis_agent.models.common import canonical_json, sha256_hex

SHADOW_REPORT_SCHEMA: Final[str] = "oasis.reth-burn-live-shadow.v1"
TRACKED_BURNER_ADDRESS: Final[str] = "0x000000003f645570b6f04a9db0f0623c96a2b081"

DEFAULT_RETH_BALANCE_WEI: Final[int] = 1_077_000_000_000_000_001
DEFAULT_ETH_BALANCE_WEI: Final[int] = 652_000_000_000_000_000
DEFAULT_MIN_DUST_SENTINEL_WEI: Final[int] = 1
DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI: Final[int] = 100_000_000  # 0.10 Gwei
DEFAULT_REBALANCE_TRIGGER_RETH_WEI: Final[int] = 500_000_000_000_000_000  # 0.50 rETH
DEFAULT_REBALANCE_GAS: Final[int] = 180_000
DEFAULT_MAX_INVENTORY_ETH_WEI: Final[int] = 5 * 10**18
DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI: Final[int] = 10**17  # 0.10 rETH
DEFAULT_ETH_PRICE_USD_MICROS: Final[int] = 3_000_000_000

SHADOW_ONLY_FILL_STATUS: Final[str] = "shadow_only"
NOT_APPLIED_FILL_STATUS: Final[str] = "not_applied"
PRICING_MODE_SIZE_AWARE: Final[str] = "size_aware"
PRICING_MODE_MARGINAL: Final[str] = "marginal"
RUST_PARITY_SCOPE_FULL_EV: Final[str] = "full_ev"
RUST_PARITY_SCOPE_REGIME_ONLY: Final[str] = "regime_only"

# Wave 13 Aleph Docker Osaka Anvil `executeAtomicBurnEkuboUniV4Split` measured an empirical
# incremental gas of 48,326 per extra split leg; 48,500 keeps a small conservative margin over
# that measurement while replacing the prior uncalibrated 55,000 router default.
DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS: Final[int] = 48_500
LEGACY_SHADOW_SPLIT_EXTRA_LEG_GAS: Final[int] = DEFAULT_INCREMENTAL_LEG_GAS

type RustSplitMode = Literal["off", "parity", "primary"]
RUST_SPLIT_MODE_OFF: Final[RustSplitMode] = "off"
RUST_SPLIT_MODE_PARITY: Final[RustSplitMode] = "parity"
RUST_SPLIT_MODE_PRIMARY: Final[RustSplitMode] = "primary"
RUST_SPLIT_MODES: Final[tuple[RustSplitMode, ...]] = (
    RUST_SPLIT_MODE_OFF,
    RUST_SPLIT_MODE_PARITY,
    RUST_SPLIT_MODE_PRIMARY,
)
# Exact `ClDepthPoolInput` field set accepted by the Rust `#[serde(deny_unknown_fields)]` schema.
_RUST_SPLIT_POOL_KEYS: Final[tuple[str, ...]] = (
    "venue",
    "orientation",
    "protocol",
    "tick",
    "tick_spacing",
    "liquidity",
    "sqrt_price_x96",
    "fee_pips",
    "fixed_sqrt_ratio_x128",
    "sqrt_ratio_raw",
    "fee_u64",
    "ekubo_state_word_hex",
    "pool_id",
)
_NS_PER_US: Final[int] = 1_000
_SPEEDUP_BPS_SCALE: Final[int] = 10_000

# Wave 14 exact ``tickBitmap`` discovery wiring. ``bitmap_refresh_blocks == 0`` disables it so
# the live shadow monitor keeps its legacy behavior byte-for-byte.
DEFAULT_BITMAP_REFRESH_BLOCKS: Final[int] = 0
DEFAULT_BITMAP_WORDS_PER_VENUE: Final[int] = 2
MIN_BITMAP_WORDS_PER_VENUE: Final[int] = 1
MAX_BITMAP_WORDS_PER_VENUE: Final[int] = 4
DEFAULT_BITMAP_MAX_TICKS_PER_VENUE: Final[int] = 8
MIN_BITMAP_MAX_TICKS_PER_VENUE: Final[int] = 1
MAX_BITMAP_MAX_TICKS_PER_VENUE: Final[int] = 16
DEFAULT_BITMAP_EKUBO_STEPS: Final[int] = 8
MIN_BITMAP_EKUBO_STEPS: Final[int] = 1
MAX_BITMAP_EKUBO_STEPS: Final[int] = 16
# Pass-2 bitmap words + Pass-3 exact ticks: the only extra eth_calls a refresh block may spend.
BITMAP_REFRESH_RPC_CALLS: Final[int] = 2
BITMAP_REFRESH_REASON_INITIAL: Final[str] = "initial"
BITMAP_REFRESH_REASON_PERIODIC: Final[str] = "periodic"
BITMAP_REFRESH_REASON_BRACKET_EXIT: Final[str] = "bracket_exit"
BITMAP_REFRESH_REASON_STALE_CACHE: Final[str] = "stale_cache"
BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER: Final[str] = "minipool_parent_trigger"
BITMAP_REFRESH_REASONS: Final[tuple[str, ...]] = (
    BITMAP_REFRESH_REASON_INITIAL,
    BITMAP_REFRESH_REASON_PERIODIC,
    BITMAP_REFRESH_REASON_BRACKET_EXIT,
    BITMAP_REFRESH_REASON_STALE_CACHE,
    BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER,
)
_BITMAP_VENUE_NAMES: Final[frozenset[str]] = frozenset(item[0] for item in BITMAP_VENUES)
# Bitmap discovery statuses that mean the venue's on-chain bitmap data was inconsistent.
_BITMAP_DISCOVERY_DROP_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "invalid_bitmap_tick",
        "bitmap_tick_not_initialized",
        "inconsistent_liquidity",
        "inconsistent_tick_order",
    }
)
# Exact-tick profile statuses proving a cached bitmap venue no longer matches chain state.
_BITMAP_STALE_PROFILE_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "anchor_mismatch",
        "bitmap_tick_not_initialized",
        "inconsistent_liquidity",
        "inconsistent_tick_order",
    }
)
SHADOW_ONLY_DISCLAIMER: Final[str] = (
    "All virtual ledger fills and rebalances are counterfactual shadow_only simulations; "
    "no transactions were signed, broadcast, or executed."
)

# Re-exported canonical Ekubo EVM ETH/rETH venue constants for shadow monitor consumers.
EKUBO_MONITOR_CONSTANTS: Final[tuple[str, str, int, str]] = (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_VENUE,
)

_ADDRESS_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")


class RethBurnKernelBridge(Protocol):
    """Minimal FFI protocol implemented by :class:`FastpathBridge` for rETH burn audit."""

    def evaluate_reth_burn(self, payload: Mapping[str, Any]) -> dict[str, Any]: ...


class ClSplitKernelBridge(Protocol):
    """Minimal FFI protocol implemented by :class:`FastpathBridge` for multi-tick split routing."""

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class TickBitmapKernelBridge(Protocol):
    """Minimal FFI protocol implemented by :class:`FastpathBridge` for Rust bitmap scanning."""

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class RethBlockKernelBridge(Protocol):
    """Minimal FFI protocol implemented by :class:`FastpathBridge` for unified full-block eval."""

    def evaluate_reth_block(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class RustUnifiedBlockAudit:
    """Deterministic audit summary for one unified single-FFI ``evaluate_reth_block`` call."""

    unified_calls: int
    parity_mismatches: int
    latency_ns: int
    best_size_reth_wei: int | None
    best_mode: str
    best_ev_wei: int
    parity_diffs: tuple[str, ...] = ()
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.unified_calls, "unified_calls", non_negative=True)
        _check_strict_int(self.parity_mismatches, "parity_mismatches", non_negative=True)
        _check_strict_int(self.latency_ns, "latency_ns", non_negative=True)
        if self.best_size_reth_wei is not None:
            _check_positive_int(self.best_size_reth_wei, "best_size_reth_wei")
        if not isinstance(self.best_mode, str) or not self.best_mode:
            raise ValueError("best_mode must be a non-empty str")
        _check_strict_int(self.best_ev_wei, "best_ev_wei")
        if not isinstance(self.parity_diffs, tuple) or not all(
            isinstance(item, str) for item in self.parity_diffs
        ):
            raise TypeError("parity_diffs must be a tuple of str")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("RustUnifiedBlockAudit is shadow-only")

    @property
    def latency_us(self) -> int:
        return self.latency_ns // _NS_PER_US

    def to_dict(self) -> dict[str, Any]:
        return {
            "unified_calls": self.unified_calls,
            "parity_mismatches": self.parity_mismatches,
            "parity_diffs": list(self.parity_diffs),
            "latency_ns": self.latency_ns,
            "latency_us": self.latency_us,
            "best_size_reth_wei": (
                None if self.best_size_reth_wei is None else str(self.best_size_reth_wei)
            ),
            "best_mode": self.best_mode,
            "best_ev_wei": str(self.best_ev_wei),
            "execution_eligible": False,
            "release_permitted": False,
        }


@dataclass(frozen=True, slots=True)
class RustBitmapScanAudit:
    """Deterministic audit summary for one compiled Rust ``scan_tick_bitmaps`` parity check."""

    rust_bitmap_scans: int
    rust_bitmap_parity_mismatches: int
    rust_bitmap_latency_ns: int
    rust_bitmap_parity_diffs: tuple[str, ...] = ()
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.rust_bitmap_scans, "rust_bitmap_scans", non_negative=True)
        _check_strict_int(
            self.rust_bitmap_parity_mismatches,
            "rust_bitmap_parity_mismatches",
            non_negative=True,
        )
        _check_strict_int(self.rust_bitmap_latency_ns, "rust_bitmap_latency_ns", non_negative=True)
        if not isinstance(self.rust_bitmap_parity_diffs, tuple) or not all(
            isinstance(item, str) for item in self.rust_bitmap_parity_diffs
        ):
            raise TypeError("rust_bitmap_parity_diffs must be a tuple of str")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("RustBitmapScanAudit is shadow-only")


@dataclass(frozen=True, slots=True)
class RustKernelAudit:
    """Deterministic audit summary for one compiled Rust ``evaluate_reth_burn`` cross-check."""

    rust_mode: str
    rust_regime_mode: str
    rust_latency_us: int
    parity_scope: str
    parity_ok: bool
    parity_diffs: tuple[str, ...] = ()
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.rust_latency_us, "rust_latency_us", non_negative=True)
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("RustKernelAudit is shadow-only")


def _check_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _check_positive_int(value: object, name: str) -> int:
    checked = _check_strict_int(value, name, non_negative=True)
    if checked <= 0:
        raise ValueError(f"{name} must be positive")
    return checked


def _check_bounded_int(value: object, name: str, low: int, high: int) -> int:
    checked = _check_strict_int(value, name)
    if not low <= checked <= high:
        raise ValueError(f"{name} must be an integer in {low}..{high}, got {checked}")
    return checked


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _normalize_address(value: object, name: str) -> str:
    if not isinstance(value, str) or _ADDRESS_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 20-byte 0x hex address")
    return value.lower()


def _normalize_hash32(value: object, name: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x hex hash")
    return value.lower()


def parse_rust_split_mode(value: object, name: str = "rust_split_mode") -> RustSplitMode:
    """Return the canonical :data:`RustSplitMode` literal or raise ``ValueError`` fail-closed."""
    for mode in RUST_SPLIT_MODES:
        if type(value) is str and value == mode:
            return mode
    raise ValueError(f"{name} must be one of {', '.join(RUST_SPLIT_MODES)}; got {value!r}")


@dataclass(frozen=True, slots=True)
class RethShadowConfig:
    """Validated split-routing gas calibration and Rust split-kernel mode for the shadow monitor.

    ``split_extra_leg_gas`` is charged once per additional split leg (Wave 13 Aleph Osaka
    empirical ``48,326`` gas, rounded up to ``48,500``). ``rust_split_mode`` ``parity`` and
    ``primary`` require both ``use_rust_kernel`` and ``enable_split_routing``: the compiled split
    optimizer never runs without the explicit native-kernel opt-in, and a Rust mode is never
    configured against a disabled split ladder.
    """

    split_extra_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS
    rust_split_mode: RustSplitMode = RUST_SPLIT_MODE_OFF
    use_rust_kernel: bool = False
    enable_split_routing: bool = True
    bitmap_refresh_blocks: int = DEFAULT_BITMAP_REFRESH_BLOCKS
    bitmap_words_per_venue: int = DEFAULT_BITMAP_WORDS_PER_VENUE
    bitmap_max_ticks_per_venue: int = DEFAULT_BITMAP_MAX_TICKS_PER_VENUE
    bitmap_ekubo_steps: int = DEFAULT_BITMAP_EKUBO_STEPS
    use_unified_rust_block: bool = False
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("RethShadowConfig is shadow-only")
        _check_strict_int(self.split_extra_leg_gas, "split_extra_leg_gas", non_negative=True)
        _check_strict_int(self.bitmap_refresh_blocks, "bitmap_refresh_blocks", non_negative=True)
        _check_bounded_int(
            self.bitmap_words_per_venue,
            "bitmap_words_per_venue",
            MIN_BITMAP_WORDS_PER_VENUE,
            MAX_BITMAP_WORDS_PER_VENUE,
        )
        _check_bounded_int(
            self.bitmap_max_ticks_per_venue,
            "bitmap_max_ticks_per_venue",
            MIN_BITMAP_MAX_TICKS_PER_VENUE,
            MAX_BITMAP_MAX_TICKS_PER_VENUE,
        )
        _check_bounded_int(
            self.bitmap_ekubo_steps,
            "bitmap_ekubo_steps",
            MIN_BITMAP_EKUBO_STEPS,
            MAX_BITMAP_EKUBO_STEPS,
        )
        mode = parse_rust_split_mode(self.rust_split_mode)
        if not isinstance(self.use_rust_kernel, bool):
            raise TypeError("use_rust_kernel must be a bool")
        if not isinstance(self.enable_split_routing, bool):
            raise TypeError("enable_split_routing must be a bool")
        if not isinstance(self.use_unified_rust_block, bool):
            raise TypeError("use_unified_rust_block must be a bool")
        if mode != RUST_SPLIT_MODE_OFF and not self.use_rust_kernel:
            raise ValueError(
                f"rust_split_mode={mode!r} requires use_rust_kernel=True (--use-rust-kernel)"
            )
        if mode != RUST_SPLIT_MODE_OFF and not self.enable_split_routing:
            raise ValueError(
                f"rust_split_mode={mode!r} requires enable_split_routing=True "
                "(drop --no-split-routing)"
            )
        if self.use_unified_rust_block and not self.use_rust_kernel:
            raise ValueError("use_unified_rust_block=True requires use_rust_kernel=True")
        if self.use_unified_rust_block and not self.enable_split_routing:
            raise ValueError("use_unified_rust_block=True requires enable_split_routing=True")

    @classmethod
    def from_flags(
        cls,
        *,
        use_rust_kernel: bool,
        enable_split_routing: bool,
        split_extra_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
        rust_split_mode: str | None = None,
        bitmap_refresh_blocks: int = DEFAULT_BITMAP_REFRESH_BLOCKS,
        bitmap_words_per_venue: int = DEFAULT_BITMAP_WORDS_PER_VENUE,
        bitmap_max_ticks_per_venue: int = DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
        bitmap_ekubo_steps: int = DEFAULT_BITMAP_EKUBO_STEPS,
        use_unified_rust_block: bool = False,
    ) -> RethShadowConfig:
        """Resolve CLI-style flags: unset ``rust_split_mode`` defaults to ``parity`` only when
        both ``use_rust_kernel`` and ``enable_split_routing`` are enabled, otherwise ``off``."""
        if not isinstance(use_rust_kernel, bool):
            raise TypeError("use_rust_kernel must be a bool")
        if not isinstance(enable_split_routing, bool):
            raise TypeError("enable_split_routing must be a bool")
        if not isinstance(use_unified_rust_block, bool):
            raise TypeError("use_unified_rust_block must be a bool")
        if rust_split_mode is None:
            resolved = (
                RUST_SPLIT_MODE_PARITY
                if use_rust_kernel and enable_split_routing
                else RUST_SPLIT_MODE_OFF
            )
        else:
            resolved = parse_rust_split_mode(rust_split_mode)
        return cls(
            split_extra_leg_gas=split_extra_leg_gas,
            rust_split_mode=resolved,
            use_rust_kernel=use_rust_kernel,
            enable_split_routing=enable_split_routing,
            bitmap_refresh_blocks=bitmap_refresh_blocks,
            bitmap_words_per_venue=bitmap_words_per_venue,
            bitmap_max_ticks_per_venue=bitmap_max_ticks_per_venue,
            bitmap_ekubo_steps=bitmap_ekubo_steps,
            use_unified_rust_block=use_unified_rust_block,
        )

    @property
    def bitmap_enabled(self) -> bool:
        """Whether live exact ``tickBitmap`` discovery and caching is enabled."""
        return self.bitmap_refresh_blocks > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "split_extra_leg_gas": self.split_extra_leg_gas,
            "rust_split_mode": self.rust_split_mode,
            "use_rust_kernel": self.use_rust_kernel,
            "enable_split_routing": self.enable_split_routing,
            "bitmap_refresh_blocks": self.bitmap_refresh_blocks,
            "bitmap_words_per_venue": self.bitmap_words_per_venue,
            "bitmap_max_ticks_per_venue": self.bitmap_max_ticks_per_venue,
            "bitmap_ekubo_steps": self.bitmap_ekubo_steps,
            "use_unified_rust_block": self.use_unified_rust_block,
            "execution_eligible": False,
            "release_permitted": False,
        }


@dataclass(frozen=True, slots=True)
class BitmapVenueBracket:
    """Live-tick bracket in which one venue's cached bitmap tick set is still exact.

    A live tick ``t`` is inside the bracket when ``min_live_compressed <= t // tick_spacing <=
    max_live_compressed``. Inside it, no initialized tick lies between the live tick and the
    nearest cached tick in the buy-rETH traversal direction, and none was skipped behind the
    discovery anchor, so the cached ticks are still the exact nearest-``K`` prefix of the
    traversal. Crossing past the nearest cached tick (ahead) or past the nearest initialized tick
    behind the anchor (or the edge of the decoded behind-word) exits the bracket.
    """

    venue: str
    orientation: str
    tick_spacing: int
    anchor_tick: int
    initialized_ticks: tuple[int, ...]
    min_live_compressed: int
    max_live_compressed: int

    def __post_init__(self) -> None:
        if self.venue not in _BITMAP_VENUE_NAMES:
            raise ValueError(f"unknown bitmap venue {self.venue!r}")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        _check_positive_int(self.tick_spacing, "tick_spacing")
        _check_strict_int(self.anchor_tick, "anchor_tick")
        if not isinstance(self.initialized_ticks, tuple):
            raise TypeError("initialized_ticks must be a tuple")
        for idx, tick in enumerate(self.initialized_ticks):
            _check_strict_int(tick, f"initialized_ticks[{idx}]")
        _check_strict_int(self.min_live_compressed, "min_live_compressed")
        _check_strict_int(self.max_live_compressed, "max_live_compressed")
        anchor_compressed = self.anchor_tick // self.tick_spacing
        if not self.min_live_compressed <= anchor_compressed <= self.max_live_compressed:
            raise ValueError("bitmap bracket must contain its discovery anchor tick")

    def contains(self, live_tick: object) -> bool:
        """Return whether ``live_tick`` (strict int) is still inside the exact cached bracket."""
        if type(live_tick) is not int:
            return False
        compressed = live_tick // self.tick_spacing
        return self.min_live_compressed <= compressed <= self.max_live_compressed

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "orientation": self.orientation,
            "tick_spacing": self.tick_spacing,
            "anchor_tick": self.anchor_tick,
            "initialized_ticks": list(self.initialized_ticks),
            "min_live_tick": self.min_live_compressed * self.tick_spacing,
            "max_live_tick": self.max_live_compressed * self.tick_spacing + self.tick_spacing - 1,
        }


def build_bitmap_venue_bracket(discovery: VenueBitmapDiscovery) -> BitmapVenueBracket | None:
    """Derive the exact live-tick bracket of one venue's bitmap discovery (``None`` = unusable).

    Returns ``None`` (fail closed: the venue is not cached) when bitmap data was internally
    inconsistent or no bitmap word was decoded at all.
    """
    if not isinstance(discovery, VenueBitmapDiscovery):
        raise TypeError("discovery must be a VenueBitmapDiscovery")
    if discovery.status in _BITMAP_DISCOVERY_DROP_STATUSES or not discovery.bitmap_words:
        return None
    spacing = discovery.tick_spacing
    is_down = discovery.orientation == "eth_reth"
    anchor_compressed = discovery.active_tick // spacing
    start = anchor_compressed if is_down else anchor_compressed + 1
    first_word_pos = discovery.word_positions[0]
    if start >> 8 != first_word_pos:
        return None
    first_word = discovery.bitmap_words[0]
    start_bit = start & 0xFF
    ticks = discovery.initialized_ticks
    last_word_pos = discovery.word_positions[len(discovery.bitmap_words) - 1]
    if is_down:
        min_c = ticks[0] // spacing if ticks else last_word_pos << 8
        behind = first_word >> (start_bit + 1)
        if behind:
            behind_bit = (behind & -behind).bit_length() - 1 + start_bit + 1
            max_c = ((first_word_pos << 8) | behind_bit) - 1
        else:
            max_c = (first_word_pos << 8) | 0xFF
    else:
        max_c = ticks[0] // spacing - 1 if ticks else ((last_word_pos << 8) | 0xFF) - 1
        behind = first_word & ((1 << start_bit) - 1)
        if behind:
            min_c = (first_word_pos << 8) | (behind.bit_length() - 1)
        else:
            min_c = (first_word_pos << 8) - 1
    return BitmapVenueBracket(
        venue=discovery.venue,
        orientation=discovery.orientation,
        tick_spacing=spacing,
        anchor_tick=discovery.active_tick,
        initialized_ticks=ticks,
        min_live_compressed=min_c,
        max_live_compressed=max_c,
    )


def bitmap_verified_ticks(decoded: ExactTickLiquidityDecode) -> int:
    """Total exact initialized ticks verified across ``tickBitmap``-discovered venues."""
    return sum(
        profile.ticks_verified
        for profile in decoded.depth_profiles.values()
        if profile.discovery == DISCOVERY_TICK_BITMAP
    )


def bitmap_liquidity_cliffs(decoded: ExactTickLiquidityDecode) -> dict[str, int | None]:
    """Per-venue exact liquidity-cliff tick (``None`` when no cliff was reached)."""
    return {
        venue: profile.liquidity_cliff_tick
        for venue, profile in sorted(decoded.depth_profiles.items())
    }


@dataclass(slots=True)
class BitmapTickCache:
    """In-memory exact ``tickBitmap`` cache carried across observed live shadow blocks.

    ``cached_initialized_ticks_by_venue`` holds the exact nearest initialized ticks discovered
    for each UniV3/UniV4 venue at ``last_bitmap_refresh_block``; non-refresh blocks re-read only
    those ticks (plus adjacent Ekubo slots) inside the existing per-block Multicall3 while every
    venue's live tick stays inside its :class:`BitmapVenueBracket`. A tick newly initialized
    between refreshes is only seen at the next periodic or event-driven refresh; a cached tick
    that is no longer initialized fails closed (venue dropped, refresh forced).
    """

    cached_initialized_ticks_by_venue: dict[str, tuple[int, ...]] = field(default_factory=dict)
    cached_liquidity_cliffs: dict[str, int | None] = field(default_factory=dict)
    last_bitmap_refresh_block: int | None = None
    brackets: dict[str, BitmapVenueBracket] = field(default_factory=dict)
    scanned_venues: frozenset[str] = frozenset()

    @property
    def populated(self) -> bool:
        return self.last_bitmap_refresh_block is not None

    def scheduled_refresh_reason(self, blocks_observed: int, refresh_blocks: int) -> str | None:
        """Refresh on the first observed block and every ``refresh_blocks`` observed blocks."""
        observed = _check_strict_int(blocks_observed, "blocks_observed", non_negative=True)
        period = _check_positive_int(refresh_blocks, "refresh_blocks")
        if not self.populated:
            return BITMAP_REFRESH_REASON_INITIAL
        if observed % period == 0:
            return BITMAP_REFRESH_REASON_PERIODIC
        return None

    def bracket_exits(self, live_pools: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
        """Venues whose usable live tick left the cached bracket (or newly became usable)."""
        if not isinstance(live_pools, Mapping):
            raise TypeError("live_pools must be a Mapping of venue -> pool state")
        exits: list[str] = []
        for venue, _protocol, _target, _pool_id in BITMAP_VENUES:
            pool = live_pools.get(venue)
            if not isinstance(pool, Mapping) or pool.get("usable") is not True:
                continue
            bracket = self.brackets.get(venue)
            if bracket is not None:
                if not bracket.contains(pool.get("tick")):
                    exits.append(venue)
            elif venue not in self.scanned_venues:
                exits.append(venue)
        return tuple(exits)

    def build_piggyback_plan(
        self, *, ekubo_tick: int | None, ekubo_steps: int
    ) -> ExactTickLiquidityPlan:
        """Exact cached-tick subcalls to append to the block's existing Multicall3 batch."""
        return build_exact_tick_liquidity_plan(
            self.cached_initialized_ticks_by_venue,
            ekubo_tick=ekubo_tick,
            ekubo_steps=ekubo_steps,
        )

    def stale_venues(self, decoded: ExactTickLiquidityDecode) -> tuple[str, ...]:
        """Venues whose exact piggybacked re-read contradicts the cache (forces a refresh)."""
        return tuple(
            venue
            for venue, profile in sorted(decoded.depth_profiles.items())
            if profile.status in _BITMAP_STALE_PROFILE_STATUSES
        )

    def select_refresh_ticks(
        self, discovery: Mapping[str, VenueBitmapDiscovery]
    ) -> tuple[dict[str, BitmapVenueBracket], dict[str, tuple[int, ...]]]:
        """Return ``(brackets, ticks)`` for every venue with a usable verified bitmap window."""
        brackets: dict[str, BitmapVenueBracket] = {}
        for venue, item in sorted(discovery.items()):
            bracket = build_bitmap_venue_bracket(item)
            if bracket is not None:
                brackets[venue] = bracket
        return brackets, {venue: b.initialized_ticks for venue, b in brackets.items()}

    def apply_refresh(
        self,
        block_number: int,
        *,
        discovery: Mapping[str, VenueBitmapDiscovery],
        brackets: Mapping[str, BitmapVenueBracket],
        decoded: ExactTickLiquidityDecode,
    ) -> None:
        """Replace the cache with a freshly verified Pass-2/Pass-3 discovery."""
        checked_block = _check_strict_int(block_number, "block_number", non_negative=True)
        kept = {
            venue: bracket
            for venue, bracket in brackets.items()
            if (profile := decoded.depth_profiles.get(venue)) is None
            or profile.status not in _BITMAP_STALE_PROFILE_STATUSES
        }
        self.brackets = dict(sorted(kept.items()))
        self.cached_initialized_ticks_by_venue = {
            venue: bracket.initialized_ticks for venue, bracket in self.brackets.items()
        }
        self.cached_liquidity_cliffs = bitmap_liquidity_cliffs(decoded)
        self.scanned_venues = frozenset(discovery)
        self.last_bitmap_refresh_block = checked_block

    def observe_cache_hit(self, decoded: ExactTickLiquidityDecode) -> None:
        """Record the latest liquidity cliffs observed on a piggybacked cache-hit block."""
        self.cached_liquidity_cliffs = bitmap_liquidity_cliffs(decoded)


@dataclass(frozen=True, slots=True)
class VirtualInventoryLedger:
    """Immutable pure-integer virtual two-zone inventory ledger (shadow-only).

    Tracks resting rETH and ETH balances with a ``min_dust_sentinel_wei`` floor,
    counterfactual virtual burns, and low-baseFee virtual ETH -> rETH rebalances.
    """

    reth_balance_wei: int = DEFAULT_RETH_BALANCE_WEI
    eth_balance_wei: int = DEFAULT_ETH_BALANCE_WEI
    min_dust_sentinel_wei: int = DEFAULT_MIN_DUST_SENTINEL_WEI
    rebalance_base_fee_ceiling_wei: int = DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI
    rebalance_trigger_reth_wei: int = DEFAULT_REBALANCE_TRIGGER_RETH_WEI
    cumulative_realized_virtual_profit_wei: int = 0
    total_burns: int = 0
    virtual_wins: int = 0
    cumulative_reth_burned_wei: int = 0
    cumulative_eth_received_wei: int = 0
    cumulative_gas_spent_wei: int = 0
    cumulative_bribes_spent_wei: int = 0
    virtual_rebalances_count: int = 0
    cumulative_rebalance_eth_spent_wei: int = 0
    cumulative_rebalance_reth_acquired_wei: int = 0
    cumulative_rebalance_gas_spent_wei: int = 0
    unrebalanced_fill_count: int = 0
    last_rebal_timestamp_s: int = 0
    peak_burn_gas_wei: int = 0

    def __post_init__(self) -> None:
        _check_strict_int(self.reth_balance_wei, "reth_balance_wei", non_negative=True)
        _check_strict_int(self.eth_balance_wei, "eth_balance_wei", non_negative=True)
        _check_strict_int(self.min_dust_sentinel_wei, "min_dust_sentinel_wei", non_negative=True)
        _check_strict_int(
            self.rebalance_base_fee_ceiling_wei,
            "rebalance_base_fee_ceiling_wei",
            non_negative=True,
        )
        _check_strict_int(
            self.rebalance_trigger_reth_wei, "rebalance_trigger_reth_wei", non_negative=True
        )
        _check_strict_int(
            self.cumulative_realized_virtual_profit_wei,
            "cumulative_realized_virtual_profit_wei",
        )
        _check_strict_int(self.total_burns, "total_burns", non_negative=True)
        _check_strict_int(self.virtual_wins, "virtual_wins", non_negative=True)
        _check_strict_int(
            self.cumulative_reth_burned_wei, "cumulative_reth_burned_wei", non_negative=True
        )
        _check_strict_int(
            self.cumulative_eth_received_wei, "cumulative_eth_received_wei", non_negative=True
        )
        _check_strict_int(
            self.cumulative_gas_spent_wei, "cumulative_gas_spent_wei", non_negative=True
        )
        _check_strict_int(
            self.cumulative_bribes_spent_wei, "cumulative_bribes_spent_wei", non_negative=True
        )
        _check_strict_int(
            self.virtual_rebalances_count, "virtual_rebalances_count", non_negative=True
        )
        _check_strict_int(
            self.cumulative_rebalance_eth_spent_wei,
            "cumulative_rebalance_eth_spent_wei",
            non_negative=True,
        )
        _check_strict_int(
            self.cumulative_rebalance_reth_acquired_wei,
            "cumulative_rebalance_reth_acquired_wei",
            non_negative=True,
        )
        _check_strict_int(
            self.cumulative_rebalance_gas_spent_wei,
            "cumulative_rebalance_gas_spent_wei",
            non_negative=True,
        )
        _check_strict_int(
            self.unrebalanced_fill_count, "unrebalanced_fill_count", non_negative=True
        )
        _check_strict_int(self.last_rebal_timestamp_s, "last_rebal_timestamp_s", non_negative=True)
        _check_strict_int(self.peak_burn_gas_wei, "peak_burn_gas_wei", non_negative=True)

    @property
    def usable_reth_wei(self) -> int:
        """Resting rETH above the dust sentinel available for counterfactual burns."""
        return max(0, self.reth_balance_wei - self.min_dust_sentinel_wei)

    @property
    def usable_eth_wei(self) -> int:
        """Resting ETH above the dust sentinel available for virtual rebalances."""
        return max(0, self.eth_balance_wei - self.min_dust_sentinel_wei)

    def to_inventory_state(self) -> InventoryState:
        """Project this virtual ledger into the regime engine's :class:`InventoryState`."""
        return InventoryState(
            reth_balance_wei=self.reth_balance_wei,
            eth_balance_wei=self.eth_balance_wei,
            cumulative_burned_reth_wei=self.cumulative_reth_burned_wei,
            unrebalanced_fill_count=self.unrebalanced_fill_count,
            last_rebal_timestamp_s=self.last_rebal_timestamp_s,
        )

    def nav_eth_wei(self, reth_rate_wad: int) -> int:
        """Floored total virtual portfolio value in ETH wei at ``reth_rate_wad``."""
        rate = _check_positive_int(reth_rate_wad, "reth_rate_wad")
        return self.eth_balance_wei + (self.reth_balance_wei * rate) // WAD

    def apply_virtual_burn(
        self,
        reth_burned_wei: int,
        eth_received_wei: int,
        gas_cost_wei: int,
        bribe_wei: int,
        *,
        replacement_cost_wei: int | None = None,
    ) -> VirtualInventoryLedger:
        """Return a new ledger after a counterfactual virtual inventory burn.

        Enforces both ``reth_balance_wei - reth_burned_wei >= min_dust_sentinel_wei`` and
        ``eth_balance_wei + eth_received_wei - gas_cost_wei - bribe_wei >= min_dust_sentinel_wei``.
        When ``replacement_cost_wei`` is provided (ceiled DEX replacement cost of the burned
        rETH), realized virtual profit accrues ``eth_received_wei - replacement_cost_wei -
        gas_cost_wei - bribe_wei``; otherwise it conservatively records ``-(gas_cost_wei +
        bribe_wei)`` without counting principal redemption as profit.
        """
        burned = _check_positive_int(reth_burned_wei, "reth_burned_wei")
        received = _check_strict_int(eth_received_wei, "eth_received_wei", non_negative=True)
        gas_cost = _check_strict_int(gas_cost_wei, "gas_cost_wei", non_negative=True)
        bribe = _check_strict_int(bribe_wei, "bribe_wei", non_negative=True)
        if replacement_cost_wei is not None:
            replacement = _check_strict_int(
                replacement_cost_wei, "replacement_cost_wei", non_negative=True
            )
            profit_delta = received - replacement - gas_cost - bribe
        else:
            profit_delta = -(gas_cost + bribe)

        new_reth = self.reth_balance_wei - burned
        if new_reth < self.min_dust_sentinel_wei:
            raise ValueError(
                f"virtual burn of {burned} wei would breach rETH min_dust_sentinel_wei "
                f"({self.min_dust_sentinel_wei}) from balance {self.reth_balance_wei}"
            )
        new_eth = self.eth_balance_wei + received - gas_cost - bribe
        if new_eth < self.min_dust_sentinel_wei:
            raise ValueError(
                f"virtual burn would breach ETH min_dust_sentinel_wei "
                f"({self.min_dust_sentinel_wei}); resulting ETH balance {new_eth}"
            )
        return replace(
            self,
            reth_balance_wei=new_reth,
            eth_balance_wei=new_eth,
            cumulative_realized_virtual_profit_wei=(
                self.cumulative_realized_virtual_profit_wei + profit_delta
            ),
            total_burns=self.total_burns + 1,
            virtual_wins=self.virtual_wins + 1,
            cumulative_reth_burned_wei=self.cumulative_reth_burned_wei + burned,
            cumulative_eth_received_wei=self.cumulative_eth_received_wei + received,
            cumulative_gas_spent_wei=self.cumulative_gas_spent_wei + gas_cost,
            peak_burn_gas_wei=max(self.peak_burn_gas_wei, gas_cost),
            cumulative_bribes_spent_wei=self.cumulative_bribes_spent_wei + bribe,
            unrebalanced_fill_count=self.unrebalanced_fill_count + 1,
        )

    def maybe_virtual_rebalance(
        self,
        base_fee_wei: int,
        dex_effective_cost_wad: int,
        rebalance_gas: int = DEFAULT_REBALANCE_GAS,
        *,
        timestamp_s: int | None = None,
        next_burn_reserve_wei: int = 0,
        fill_limit: int | None = None,
    ) -> VirtualInventoryLedger:
        """Convert available ETH back to virtual rETH during low-baseFee windows.

        Triggers on low rETH or a full unrebalanced fill window, provided
        ``base_fee_wei <= rebalance_base_fee_ceiling_wei``. Preserves ``min_dust_sentinel_wei``
        plus the next burn reserve, and pays the current gas bill. Uses floored rETH output and
        ceiled ETH cost so the ledger never overstates acquired rETH or understates spend.
        """
        fee = _check_strict_int(base_fee_wei, "base_fee_wei", non_negative=True)
        cost_wad = _check_positive_int(dex_effective_cost_wad, "dex_effective_cost_wad")
        gas_units = _check_strict_int(rebalance_gas, "rebalance_gas", non_negative=True)
        new_ts = self.last_rebal_timestamp_s
        if timestamp_s is not None:
            checked_ts = _check_strict_int(timestamp_s, "timestamp_s", non_negative=True)
            new_ts = max(new_ts, checked_ts)

        due = fill_limit is not None and self.unrebalanced_fill_count >= _check_positive_int(
            fill_limit, "fill_limit"
        )
        if not due and self.reth_balance_wei >= self.rebalance_trigger_reth_wei:
            return self
        if fee > self.rebalance_base_fee_ceiling_wei:
            return self

        gas_cost_wei = gas_units * fee
        reserve = _check_strict_int(
            next_burn_reserve_wei, "next_burn_reserve_wei", non_negative=True
        )
        available_eth_wei = (
            self.usable_eth_wei - gas_cost_wei - max(reserve, self.peak_burn_gas_wei)
        )
        if available_eth_wei <= 0:
            return self

        reth_out_wei = (available_eth_wei * WAD) // cost_wad
        if reth_out_wei <= 0:
            return self

        # Since reth_out_wei * cost_wad <= available_eth_wei * WAD and available_eth_wei is an
        # integer, ceil(reth_out_wei * cost_wad / WAD) <= available_eth_wei is guaranteed.
        eth_spent_wei = _ceil_div(reth_out_wei * cost_wad, WAD)
        new_eth = self.eth_balance_wei - eth_spent_wei - gas_cost_wei
        if new_eth < self.min_dust_sentinel_wei:
            return self

        return replace(
            self,
            reth_balance_wei=self.reth_balance_wei + reth_out_wei,
            eth_balance_wei=new_eth,
            cumulative_realized_virtual_profit_wei=(
                self.cumulative_realized_virtual_profit_wei - gas_cost_wei
            ),
            cumulative_gas_spent_wei=self.cumulative_gas_spent_wei + gas_cost_wei,
            virtual_rebalances_count=self.virtual_rebalances_count + 1,
            cumulative_rebalance_eth_spent_wei=(
                self.cumulative_rebalance_eth_spent_wei + eth_spent_wei
            ),
            cumulative_rebalance_reth_acquired_wei=(
                self.cumulative_rebalance_reth_acquired_wei + reth_out_wei
            ),
            cumulative_rebalance_gas_spent_wei=(
                self.cumulative_rebalance_gas_spent_wei + gas_cost_wei
            ),
            unrebalanced_fill_count=0,
            last_rebal_timestamp_s=new_ts,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot with wei quantities encoded as decimal strings."""
        return {
            "reth_balance_wei": str(self.reth_balance_wei),
            "eth_balance_wei": str(self.eth_balance_wei),
            "min_dust_sentinel_wei": str(self.min_dust_sentinel_wei),
            "rebalance_base_fee_ceiling_wei": str(self.rebalance_base_fee_ceiling_wei),
            "rebalance_trigger_reth_wei": str(self.rebalance_trigger_reth_wei),
            "cumulative_realized_virtual_profit_wei": str(
                self.cumulative_realized_virtual_profit_wei
            ),
            "total_burns": self.total_burns,
            "virtual_wins": self.virtual_wins,
            "cumulative_reth_burned_wei": str(self.cumulative_reth_burned_wei),
            "cumulative_eth_received_wei": str(self.cumulative_eth_received_wei),
            "cumulative_gas_spent_wei": str(self.cumulative_gas_spent_wei),
            "cumulative_bribes_spent_wei": str(self.cumulative_bribes_spent_wei),
            "virtual_rebalances_count": self.virtual_rebalances_count,
            "cumulative_rebalance_eth_spent_wei": str(self.cumulative_rebalance_eth_spent_wei),
            "cumulative_rebalance_reth_acquired_wei": str(
                self.cumulative_rebalance_reth_acquired_wei
            ),
            "cumulative_rebalance_gas_spent_wei": str(self.cumulative_rebalance_gas_spent_wei),
            "unrebalanced_fill_count": self.unrebalanced_fill_count,
            "last_rebal_timestamp_s": self.last_rebal_timestamp_s,
            "peak_burn_gas_wei": str(self.peak_burn_gas_wei),
        }


@dataclass(frozen=True, slots=True)
class ObservedBurn:
    """One actual on-chain rETH ``TokensBurned`` log observed in a live block."""

    burner: str
    reth_wei: int
    eth_wei: int
    tx_hash: str
    tx_index: int = 0
    log_index: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "burner", _normalize_address(self.burner, "burner"))
        object.__setattr__(self, "tx_hash", _normalize_hash32(self.tx_hash, "tx_hash"))
        _check_strict_int(self.reth_wei, "reth_wei", non_negative=True)
        _check_strict_int(self.eth_wei, "eth_wei", non_negative=True)
        _check_strict_int(self.tx_index, "tx_index", non_negative=True)
        _check_strict_int(self.log_index, "log_index", non_negative=True)


@dataclass(frozen=True, slots=True)
class BlockObservation:
    """Immutable pure-integer snapshot of one live Ethereum Mainnet block."""

    block_number: int
    block_hash: str
    timestamp: int
    base_fee_wei: int
    exchange_rate_wad: int
    reth_total_collateral_wei: int
    best_dex_effective_cost_wad: int | None
    best_dex_liquidity: int
    observed_burns: tuple[ObservedBurn, ...] = ()
    chain_id: int = MAINNET_CHAIN_ID
    best_dex_venue: str | None = None
    pricing_block_number: int | None = None
    pools: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        _check_strict_int(self.block_number, "block_number", non_negative=True)
        object.__setattr__(self, "block_hash", _normalize_hash32(self.block_hash, "block_hash"))
        _check_strict_int(self.timestamp, "timestamp", non_negative=True)
        _check_strict_int(self.base_fee_wei, "base_fee_wei", non_negative=True)
        _check_positive_int(self.exchange_rate_wad, "exchange_rate_wad")
        _check_strict_int(
            self.reth_total_collateral_wei, "reth_total_collateral_wei", non_negative=True
        )
        if self.best_dex_effective_cost_wad is not None:
            _check_positive_int(self.best_dex_effective_cost_wad, "best_dex_effective_cost_wad")
        _check_strict_int(self.best_dex_liquidity, "best_dex_liquidity", non_negative=True)
        _check_positive_int(self.chain_id, "chain_id")
        if self.pricing_block_number is not None:
            _check_strict_int(self.pricing_block_number, "pricing_block_number", non_negative=True)
        if not isinstance(self.observed_burns, tuple):
            raise TypeError("observed_burns must be a tuple of ObservedBurn")
        for burn in self.observed_burns:
            if not isinstance(burn, ObservedBurn):
                raise TypeError("every observed_burns entry must be an ObservedBurn")
        if not isinstance(self.pools, tuple):
            raise TypeError("pools must be a tuple of pool mappings")
        for pool in self.pools:
            if not isinstance(pool, Mapping):
                raise TypeError("every pools entry must be a Mapping")


@dataclass(frozen=True, slots=True)
class BurnShadowComparison:
    """Head-to-head comparison of our shadow decision vs. an actual on-chain burn."""

    block_number: int
    tx_hash: str
    tx_index: int
    log_index: int
    actual_burner: str
    actual_winner_kind: str  # "tracked_burner" | "other"
    reth_wei: int
    eth_wei: int
    size_bucket: str
    base_fee_band: str
    is_small_burn: bool
    engine_mode: ExecutionMode
    inventory_ev_wei: int
    atomic_ev_wei: int
    recommended_inventory_reth_wei: int
    recommended_atomic_reth_wei: int
    recommended_bribe_wei: int
    expected_net_profit_wei: int
    inventory_win_used_ppm: int
    inventory_win_level: WinLevel
    atomic_win_ppm: int
    atomic_win_level: WinLevel
    reasons: tuple[str, ...]
    virtual_fill_applied: bool
    virtual_fill_status: str
    virtual_fill_reth_wei: int
    virtual_fill_eth_received_wei: int
    virtual_fill_replacement_cost_wei: int
    virtual_fill_gas_cost_wei: int
    virtual_fill_bribe_wei: int
    virtual_fill_profit_wei: int
    decision: ExpectedValueDecision | None
    execution_eligible: bool = False
    rust_mode: str | None = None
    rust_latency_us: int | None = None
    rust_parity_ok: bool | None = None
    rust_parity_scope: str | None = None
    rust_parity_diffs: tuple[str, ...] = ()
    pricing_mode_used: str = PRICING_MODE_MARGINAL
    quoted_dex_venue: str | None = None
    quoted_dex_effective_cost_wad: int | None = None
    quoted_price_impact_bps: int | None = None
    quoted_max_in_tick_reth_wei: int | None = None
    quoted_active_tick_fill_bps: int | None = None
    quoted_crosses_active_tick: bool = False
    quoted_all_venues_cross_tick: bool = False
    depth_overrode_marginal: bool = False

    def __post_init__(self) -> None:
        if self.execution_eligible is not False:
            raise ValueError("BurnShadowComparison is shadow-only; execution_eligible=False")
        if self.rust_latency_us is not None:
            _check_strict_int(self.rust_latency_us, "rust_latency_us", non_negative=True)
        if self.pricing_mode_used not in (PRICING_MODE_MARGINAL, PRICING_MODE_SIZE_AWARE):
            raise ValueError("pricing_mode_used must be 'marginal' or 'size_aware'")
        if self.quoted_dex_effective_cost_wad is not None:
            _check_positive_int(self.quoted_dex_effective_cost_wad, "quoted_dex_effective_cost_wad")
        if self.quoted_price_impact_bps is not None:
            _check_strict_int(
                self.quoted_price_impact_bps, "quoted_price_impact_bps", non_negative=True
            )
        if self.quoted_max_in_tick_reth_wei is not None:
            _check_strict_int(
                self.quoted_max_in_tick_reth_wei, "quoted_max_in_tick_reth_wei", non_negative=True
            )
        if self.quoted_active_tick_fill_bps is not None:
            _check_strict_int(
                self.quoted_active_tick_fill_bps, "quoted_active_tick_fill_bps", non_negative=True
            )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe counterfactual comparison record."""
        return {
            "block_number": self.block_number,
            "tx_hash": self.tx_hash,
            "tx_index": self.tx_index,
            "log_index": self.log_index,
            "actual_burner": self.actual_burner,
            "actual_winner_kind": self.actual_winner_kind,
            "reth_wei": str(self.reth_wei),
            "eth_wei": str(self.eth_wei),
            "size_bucket": self.size_bucket,
            "base_fee_band": self.base_fee_band,
            "is_small_burn": self.is_small_burn,
            "engine_mode": self.engine_mode.value,
            "inventory_ev_wei": str(self.inventory_ev_wei),
            "atomic_ev_wei": str(self.atomic_ev_wei),
            "recommended_inventory_reth_wei": str(self.recommended_inventory_reth_wei),
            "recommended_atomic_reth_wei": str(self.recommended_atomic_reth_wei),
            "recommended_bribe_wei": str(self.recommended_bribe_wei),
            "expected_net_profit_wei": str(self.expected_net_profit_wei),
            "inventory_win_used_ppm": self.inventory_win_used_ppm,
            "inventory_win_level": self.inventory_win_level.value,
            "atomic_win_ppm": self.atomic_win_ppm,
            "atomic_win_level": self.atomic_win_level.value,
            "reasons": list(self.reasons),
            "virtual_fill_applied": self.virtual_fill_applied,
            "virtual_fill_status": self.virtual_fill_status,
            "virtual_fill_reth_wei": str(self.virtual_fill_reth_wei),
            "virtual_fill_eth_received_wei": str(self.virtual_fill_eth_received_wei),
            "virtual_fill_replacement_cost_wei": str(self.virtual_fill_replacement_cost_wei),
            "virtual_fill_gas_cost_wei": str(self.virtual_fill_gas_cost_wei),
            "virtual_fill_bribe_wei": str(self.virtual_fill_bribe_wei),
            "virtual_fill_profit_wei": str(self.virtual_fill_profit_wei),
            "decision": None if self.decision is None else ev_decision_to_dict(self.decision),
            "rust_mode": self.rust_mode,
            "rust_latency_us": self.rust_latency_us,
            "rust_parity_ok": self.rust_parity_ok,
            "rust_parity_scope": self.rust_parity_scope,
            "rust_parity_diffs": list(self.rust_parity_diffs),
            "pricing_mode_used": self.pricing_mode_used,
            "quoted_dex_venue": self.quoted_dex_venue,
            "quoted_dex_effective_cost_wad": (
                None
                if self.quoted_dex_effective_cost_wad is None
                else str(self.quoted_dex_effective_cost_wad)
            ),
            "quoted_price_impact_bps": self.quoted_price_impact_bps,
            "quoted_max_in_tick_reth_wei": (
                None
                if self.quoted_max_in_tick_reth_wei is None
                else str(self.quoted_max_in_tick_reth_wei)
            ),
            "quoted_active_tick_fill_bps": self.quoted_active_tick_fill_bps,
            "quoted_crosses_active_tick": self.quoted_crosses_active_tick,
            "quoted_all_venues_cross_tick": self.quoted_all_venues_cross_tick,
            "depth_overrode_marginal": self.depth_overrode_marginal,
            "execution_eligible": False,
        }


@dataclass(frozen=True, slots=True)
class IdleCollateralEvaluation:
    """Shadow evaluation of a block's idle rETH protocol collateral (never applied to ledger)."""

    reth_total_collateral_wei: int
    burnable_reth_wei: int
    engine_mode: ExecutionMode
    inventory_ev_wei: int
    atomic_ev_wei: int
    recommended_inventory_reth_wei: int
    recommended_atomic_reth_wei: int
    recommended_bribe_wei: int
    reasons: tuple[str, ...]
    decision: ExpectedValueDecision | None
    applied_to_virtual_ledger: bool = False
    execution_eligible: bool = False
    rust_mode: str | None = None
    rust_latency_us: int | None = None
    rust_parity_ok: bool | None = None
    rust_parity_scope: str | None = None
    rust_parity_diffs: tuple[str, ...] = ()
    pricing_mode_used: str = PRICING_MODE_MARGINAL
    quoted_dex_venue: str | None = None
    quoted_dex_effective_cost_wad: int | None = None
    quoted_price_impact_bps: int | None = None
    quoted_max_in_tick_reth_wei: int | None = None
    quoted_active_tick_fill_bps: int | None = None
    quoted_crosses_active_tick: bool = False
    quoted_all_venues_cross_tick: bool = False
    depth_overrode_marginal: bool = False

    def __post_init__(self) -> None:
        if self.applied_to_virtual_ledger is not False:
            raise ValueError("idle collateral evaluation never mutates the virtual ledger")
        if self.execution_eligible is not False:
            raise ValueError("IdleCollateralEvaluation is shadow-only; execution_eligible=False")
        if self.rust_latency_us is not None:
            _check_strict_int(self.rust_latency_us, "rust_latency_us", non_negative=True)
        if self.pricing_mode_used not in (PRICING_MODE_MARGINAL, PRICING_MODE_SIZE_AWARE):
            raise ValueError("pricing_mode_used must be 'marginal' or 'size_aware'")
        if self.quoted_dex_effective_cost_wad is not None:
            _check_positive_int(self.quoted_dex_effective_cost_wad, "quoted_dex_effective_cost_wad")
        if self.quoted_price_impact_bps is not None:
            _check_strict_int(
                self.quoted_price_impact_bps, "quoted_price_impact_bps", non_negative=True
            )
        if self.quoted_max_in_tick_reth_wei is not None:
            _check_strict_int(
                self.quoted_max_in_tick_reth_wei, "quoted_max_in_tick_reth_wei", non_negative=True
            )
        if self.quoted_active_tick_fill_bps is not None:
            _check_strict_int(
                self.quoted_active_tick_fill_bps, "quoted_active_tick_fill_bps", non_negative=True
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reth_total_collateral_wei": str(self.reth_total_collateral_wei),
            "burnable_reth_wei": str(self.burnable_reth_wei),
            "engine_mode": self.engine_mode.value,
            "inventory_ev_wei": str(self.inventory_ev_wei),
            "atomic_ev_wei": str(self.atomic_ev_wei),
            "recommended_inventory_reth_wei": str(self.recommended_inventory_reth_wei),
            "recommended_atomic_reth_wei": str(self.recommended_atomic_reth_wei),
            "recommended_bribe_wei": str(self.recommended_bribe_wei),
            "reasons": list(self.reasons),
            "decision": None if self.decision is None else ev_decision_to_dict(self.decision),
            "rust_mode": self.rust_mode,
            "rust_latency_us": self.rust_latency_us,
            "rust_parity_ok": self.rust_parity_ok,
            "rust_parity_scope": self.rust_parity_scope,
            "rust_parity_diffs": list(self.rust_parity_diffs),
            "pricing_mode_used": self.pricing_mode_used,
            "quoted_dex_venue": self.quoted_dex_venue,
            "quoted_dex_effective_cost_wad": (
                None
                if self.quoted_dex_effective_cost_wad is None
                else str(self.quoted_dex_effective_cost_wad)
            ),
            "quoted_price_impact_bps": self.quoted_price_impact_bps,
            "quoted_max_in_tick_reth_wei": (
                None
                if self.quoted_max_in_tick_reth_wei is None
                else str(self.quoted_max_in_tick_reth_wei)
            ),
            "quoted_active_tick_fill_bps": self.quoted_active_tick_fill_bps,
            "quoted_crosses_active_tick": self.quoted_crosses_active_tick,
            "quoted_all_venues_cross_tick": self.quoted_all_venues_cross_tick,
            "depth_overrode_marginal": self.depth_overrode_marginal,
            "applied_to_virtual_ledger": False,
            "execution_eligible": False,
        }


@dataclass(frozen=True, slots=True)
class VirtualRebalanceDelta:
    """Summary of whether a virtual ETH -> rETH rebalance executed at block end."""

    executed: bool
    eth_spent_wei: int
    reth_acquired_wei: int
    gas_cost_wei: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "executed": self.executed,
            "eth_spent_wei": str(self.eth_spent_wei),
            "reth_acquired_wei": str(self.reth_acquired_wei),
            "gas_cost_wei": str(self.gas_cost_wei),
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class BlockShadowEvaluation:
    """Complete deterministic shadow evaluation output for one observed block."""

    block_number: int
    block_hash: str
    pricing_block_number: int | None
    timestamp: int
    base_fee_wei: int
    base_fee_band: str
    exchange_rate_wad: int
    reth_total_collateral_wei: int
    best_dex_venue: str | None
    best_dex_effective_cost_wad: int | None
    best_dex_liquidity: int
    spread_bps: int | None
    burn_comparisons: tuple[BurnShadowComparison, ...]
    idle_collateral: IdleCollateralEvaluation | None
    rebalance: VirtualRebalanceDelta
    ledger_before: VirtualInventoryLedger
    ledger_after: VirtualInventoryLedger
    next_burn_reserve_wei: int = 0
    inventory_gas_units: int = 0
    execution_eligible: bool = False
    release_permitted: bool = False
    rust_kernel_evaluated_count: int = 0
    rust_parity_mismatches: int = 0
    rust_max_latency_us: int | None = None
    rust_total_latency_us: int = 0
    size_aware_pricing: bool = False
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI
    marginal_best_dex_venue: str | None = None
    marginal_best_dex_effective_cost_wad: int | None = None
    marginal_spread_bps: int | None = None
    depth_best_dex_venue: str | None = None
    depth_best_dex_effective_cost_wad: int | None = None
    depth_best_dex_liquidity: int = 0
    depth_spread_bps: int | None = None
    depth_price_impact_bps: int | None = None
    depth_all_venues_cross_tick: bool = False
    depth_venue_overrode_marginal: bool = False
    venue_size_ladder: tuple[VenueSelectionForSize, ...] = ()
    enable_split_routing: bool = True
    split_routing_ladder: tuple[MultiVenueSplitPlan, ...] = ()
    split_beats_single_blocks: int = 0
    split_rescued_unfillable_count: int = 0
    multitick_depth_loaded_venues: tuple[str, ...] = ()
    multitick_ticks_loaded: int = 0
    multitick_deltas_by_venue: tuple[tuple[str, tuple[TickLiquidityDelta, ...]], ...] = ()
    split_extra_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS
    rust_split_mode: RustSplitMode = RUST_SPLIT_MODE_OFF
    rust_split_evaluated_count: int = 0
    rust_split_batched_calls: int = 0
    rust_split_parity_mismatches: int = 0
    rust_split_parity_diffs: tuple[str, ...] = ()
    rust_split_latency_ns: int | None = None
    python_split_latency_ns: int | None = None
    bitmap_refresh_blocks: int = DEFAULT_BITMAP_REFRESH_BLOCKS
    bitmap_refresh_count: int = 0
    bitmap_cached_hit_blocks: int = 0
    bitmap_refresh_reason: str | None = None
    bitmap_extra_rpc_calls: int = 0
    bitmap_initialized_ticks_discovered: int = 0
    bitmap_liquidity_cliffs: tuple[tuple[str, int | None], ...] = ()
    bitmap_initialized_ticks_by_venue: tuple[tuple[str, tuple[int, ...]], ...] = ()
    rust_bitmap_scans: int = 0
    rust_bitmap_parity_mismatches: int = 0
    rust_bitmap_parity_diffs: tuple[str, ...] = ()
    rust_bitmap_latency_ns: int | None = None
    unified_rust_block_audit: RustUnifiedBlockAudit | None = None

    def __post_init__(self) -> None:
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("BlockShadowEvaluation is shadow-only")
        if self.unified_rust_block_audit is not None and not isinstance(
            self.unified_rust_block_audit, RustUnifiedBlockAudit
        ):
            raise TypeError("unified_rust_block_audit must be a RustUnifiedBlockAudit or None")
        _check_strict_int(self.split_extra_leg_gas, "split_extra_leg_gas", non_negative=True)
        _check_strict_int(self.bitmap_refresh_blocks, "bitmap_refresh_blocks", non_negative=True)
        _check_bounded_int(self.bitmap_refresh_count, "bitmap_refresh_count", 0, 1)
        _check_bounded_int(self.bitmap_cached_hit_blocks, "bitmap_cached_hit_blocks", 0, 1)
        if self.bitmap_refresh_count + self.bitmap_cached_hit_blocks > 1:
            raise ValueError("a block cannot be both a bitmap refresh and a bitmap cache hit")
        if (self.bitmap_refresh_reason is None) != (self.bitmap_refresh_count == 0):
            raise ValueError("bitmap_refresh_reason must be set exactly on bitmap refresh blocks")
        if (
            self.bitmap_refresh_reason is not None
            and self.bitmap_refresh_reason not in BITMAP_REFRESH_REASONS
        ):
            raise ValueError(f"unknown bitmap_refresh_reason {self.bitmap_refresh_reason!r}")
        _check_bounded_int(
            self.bitmap_extra_rpc_calls, "bitmap_extra_rpc_calls", 0, BITMAP_REFRESH_RPC_CALLS
        )
        _check_strict_int(
            self.bitmap_initialized_ticks_discovered,
            "bitmap_initialized_ticks_discovered",
            non_negative=True,
        )
        if not isinstance(self.bitmap_liquidity_cliffs, tuple):
            raise TypeError("bitmap_liquidity_cliffs must be a tuple of (venue, tick) pairs")
        for venue, cliff in self.bitmap_liquidity_cliffs:
            if not isinstance(venue, str) or not venue:
                raise ValueError("bitmap_liquidity_cliffs venue must be a non-empty str")
            if cliff is not None:
                _check_strict_int(cliff, f"bitmap_liquidity_cliffs[{venue!r}]")
        if not isinstance(self.bitmap_initialized_ticks_by_venue, tuple):
            raise TypeError("bitmap_initialized_ticks_by_venue must be a tuple of pairs")
        for venue, ticks in self.bitmap_initialized_ticks_by_venue:
            if not isinstance(venue, str) or not venue or not isinstance(ticks, tuple):
                raise TypeError("bitmap_initialized_ticks_by_venue entries must be (str, tuple)")
            for tick in ticks:
                _check_strict_int(tick, f"bitmap_initialized_ticks_by_venue[{venue!r}]")
        parse_rust_split_mode(self.rust_split_mode)
        _check_strict_int(
            self.rust_split_evaluated_count, "rust_split_evaluated_count", non_negative=True
        )
        _check_strict_int(
            self.rust_split_batched_calls, "rust_split_batched_calls", non_negative=True
        )
        _check_strict_int(
            self.rust_split_parity_mismatches, "rust_split_parity_mismatches", non_negative=True
        )
        _check_strict_int(self.rust_bitmap_scans, "rust_bitmap_scans", non_negative=True)
        _check_strict_int(
            self.rust_bitmap_parity_mismatches,
            "rust_bitmap_parity_mismatches",
            non_negative=True,
        )
        if not isinstance(self.rust_bitmap_parity_diffs, tuple) or not all(
            isinstance(item, str) for item in self.rust_bitmap_parity_diffs
        ):
            raise TypeError("rust_bitmap_parity_diffs must be a tuple of str")
        if self.rust_bitmap_latency_ns is not None:
            _check_strict_int(
                self.rust_bitmap_latency_ns, "rust_bitmap_latency_ns", non_negative=True
            )
        if not isinstance(self.rust_split_parity_diffs, tuple) or not all(
            isinstance(item, str) for item in self.rust_split_parity_diffs
        ):
            raise TypeError("rust_split_parity_diffs must be a tuple of str")
        if self.rust_split_latency_ns is not None:
            _check_strict_int(
                self.rust_split_latency_ns, "rust_split_latency_ns", non_negative=True
            )
        if self.python_split_latency_ns is not None:
            _check_strict_int(
                self.python_split_latency_ns, "python_split_latency_ns", non_negative=True
            )
        _check_strict_int(
            self.rust_kernel_evaluated_count,
            "rust_kernel_evaluated_count",
            non_negative=True,
        )
        _check_strict_int(
            self.rust_parity_mismatches,
            "rust_parity_mismatches",
            non_negative=True,
        )
        if self.rust_max_latency_us is not None:
            _check_strict_int(
                self.rust_max_latency_us,
                "rust_max_latency_us",
                non_negative=True,
            )
        _check_strict_int(
            self.rust_total_latency_us,
            "rust_total_latency_us",
            non_negative=True,
        )
        _check_positive_int(self.probe_size_reth_wei, "probe_size_reth_wei")
        if self.marginal_best_dex_effective_cost_wad is not None:
            _check_positive_int(
                self.marginal_best_dex_effective_cost_wad, "marginal_best_dex_effective_cost_wad"
            )
        if self.depth_best_dex_effective_cost_wad is not None:
            _check_positive_int(
                self.depth_best_dex_effective_cost_wad, "depth_best_dex_effective_cost_wad"
            )
        _check_strict_int(
            self.depth_best_dex_liquidity, "depth_best_dex_liquidity", non_negative=True
        )
        if self.depth_price_impact_bps is not None:
            _check_strict_int(
                self.depth_price_impact_bps, "depth_price_impact_bps", non_negative=True
            )
        if not isinstance(self.enable_split_routing, bool):
            raise TypeError("enable_split_routing must be a bool")
        if not isinstance(self.split_routing_ladder, tuple):
            raise TypeError("split_routing_ladder must be a tuple of MultiVenueSplitPlan")
        for plan in self.split_routing_ladder:
            if not isinstance(plan, MultiVenueSplitPlan):
                raise TypeError("every split_routing_ladder entry must be a MultiVenueSplitPlan")
        _check_strict_int(
            self.split_beats_single_blocks, "split_beats_single_blocks", non_negative=True
        )
        _check_strict_int(
            self.split_rescued_unfillable_count,
            "split_rescued_unfillable_count",
            non_negative=True,
        )
        if not isinstance(self.multitick_depth_loaded_venues, tuple):
            raise TypeError("multitick_depth_loaded_venues must be a tuple of venue names")
        for venue in self.multitick_depth_loaded_venues:
            if not isinstance(venue, str) or not venue:
                raise ValueError(
                    "every multitick_depth_loaded_venues entry must be a non-empty str"
                )
        _check_strict_int(
            self.multitick_ticks_loaded,
            "multitick_ticks_loaded",
            non_negative=True,
        )
        if not isinstance(self.multitick_deltas_by_venue, tuple):
            raise TypeError("multitick_deltas_by_venue must be a tuple of (venue, deltas) pairs")
        for venue, deltas in self.multitick_deltas_by_venue:
            if not isinstance(venue, str) or not venue:
                raise ValueError("multitick_deltas_by_venue venue key must be a non-empty str")
            if not isinstance(deltas, tuple):
                raise TypeError("multitick_deltas_by_venue values must be tuples")
            for delta in deltas:
                if not isinstance(delta, TickLiquidityDelta):
                    raise TypeError("every multitick delta must be a TickLiquidityDelta")

    @property
    def rust_split_latency_us(self) -> int | None:
        """Floored integer microseconds of this block's Rust split call (``None`` if not run)."""
        ns = self.rust_split_latency_ns
        return None if ns is None else ns // _NS_PER_US

    @property
    def python_split_latency_us(self) -> int | None:
        """Floored integer microseconds of this block's Python split ladder (or ``None``)."""
        ns = self.python_split_latency_ns
        return None if ns is None else ns // _NS_PER_US

    @property
    def rust_split_speedup_bps(self) -> int | None:
        """Pure-integer Python/Rust speedup in bps (``108300`` = 10.83x) when both ran."""
        return _speedup_bps(self.python_split_latency_ns, self.rust_split_latency_ns)

    @property
    def rust_bitmap_latency_us(self) -> int | None:
        """Floored integer microseconds of this block's Rust bitmap scan (``None`` if not run)."""
        ns = self.rust_bitmap_latency_ns
        return None if ns is None else ns // _NS_PER_US

    def split_kernel_telemetry_dict(self) -> dict[str, Any]:
        """Pure-integer per-block split calibration, Rust parity, and latency telemetry."""
        return {
            "split_extra_leg_gas": self.split_extra_leg_gas,
            "rust_split_mode": self.rust_split_mode,
            "rust_split_evaluated_count": self.rust_split_evaluated_count,
            "rust_split_batched_calls": self.rust_split_batched_calls,
            "rust_split_parity_mismatches": self.rust_split_parity_mismatches,
            "rust_split_parity_diffs": list(self.rust_split_parity_diffs),
            "rust_split_latency_ns": self.rust_split_latency_ns,
            "python_split_latency_ns": self.python_split_latency_ns,
            "rust_split_mean_latency_us": self.rust_split_latency_us,
            "rust_split_max_latency_us": self.rust_split_latency_us,
            "python_split_mean_latency_us": self.python_split_latency_us,
            "rust_split_speedup_bps": self.rust_split_speedup_bps,
        }

    def bitmap_telemetry_dict(self) -> dict[str, Any]:
        """Pure-integer per-block exact ``tickBitmap`` discovery and cache telemetry."""
        return {
            "bitmap_refresh_blocks": self.bitmap_refresh_blocks,
            "bitmap_refresh_count": self.bitmap_refresh_count,
            "bitmap_cached_hit_blocks": self.bitmap_cached_hit_blocks,
            "bitmap_refresh_reason": self.bitmap_refresh_reason,
            "bitmap_extra_rpc_calls": self.bitmap_extra_rpc_calls,
            "bitmap_initialized_ticks_discovered": self.bitmap_initialized_ticks_discovered,
            "bitmap_liquidity_cliffs": dict(self.bitmap_liquidity_cliffs),
            "bitmap_initialized_ticks_by_venue": {
                venue: list(ticks) for venue, ticks in self.bitmap_initialized_ticks_by_venue
            },
            "rust_bitmap_scans": self.rust_bitmap_scans,
            "rust_bitmap_parity_mismatches": self.rust_bitmap_parity_mismatches,
            "rust_bitmap_parity_diffs": list(self.rust_bitmap_parity_diffs),
            "rust_bitmap_latency_ns": self.rust_bitmap_latency_ns,
            "rust_bitmap_mean_latency_us": self.rust_bitmap_latency_us,
            "rust_bitmap_max_latency_us": self.rust_bitmap_latency_us,
        }

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "block_number": self.block_number,
            "block_hash": self.block_hash,
            "pricing_block_number": self.pricing_block_number,
            "timestamp": self.timestamp,
            "base_fee_wei": str(self.base_fee_wei),
            "base_fee_band": self.base_fee_band,
            "exchange_rate_wad": str(self.exchange_rate_wad),
            "reth_total_collateral_wei": str(self.reth_total_collateral_wei),
            "best_dex_venue": self.best_dex_venue,
            "best_dex_effective_cost_wad": (
                None
                if self.best_dex_effective_cost_wad is None
                else str(self.best_dex_effective_cost_wad)
            ),
            "best_dex_liquidity": str(self.best_dex_liquidity),
            "spread_bps": self.spread_bps,
            "size_aware_pricing": self.size_aware_pricing,
            "probe_size_reth_wei": str(self.probe_size_reth_wei),
            "marginal_best_dex_venue": self.marginal_best_dex_venue,
            "marginal_best_dex_effective_cost_wad": (
                None
                if self.marginal_best_dex_effective_cost_wad is None
                else str(self.marginal_best_dex_effective_cost_wad)
            ),
            "marginal_spread_bps": self.marginal_spread_bps,
            "depth_best_dex_venue": self.depth_best_dex_venue,
            "depth_best_dex_effective_cost_wad": (
                None
                if self.depth_best_dex_effective_cost_wad is None
                else str(self.depth_best_dex_effective_cost_wad)
            ),
            "depth_best_dex_liquidity": str(self.depth_best_dex_liquidity),
            "depth_spread_bps": self.depth_spread_bps,
            "depth_price_impact_bps": self.depth_price_impact_bps,
            "depth_all_venues_cross_tick": self.depth_all_venues_cross_tick,
            "depth_venue_overrode_marginal": self.depth_venue_overrode_marginal,
            "venue_size_ladder": [entry.to_dict() for entry in self.venue_size_ladder],
            "enable_split_routing": self.enable_split_routing,
            "split_routing_ladder": [plan.to_dict() for plan in self.split_routing_ladder],
            "split_beats_single_blocks": self.split_beats_single_blocks,
            "split_rescued_unfillable_count": self.split_rescued_unfillable_count,
            "multitick_depth_loaded_venues": list(self.multitick_depth_loaded_venues),
            "multitick_ticks_loaded": self.multitick_ticks_loaded,
            "multitick_deltas_by_venue": {
                venue: [delta.to_dict() for delta in deltas]
                for venue, deltas in self.multitick_deltas_by_venue
            },
            **self.split_kernel_telemetry_dict(),
            **self.bitmap_telemetry_dict(),
            "observed_burns_count": len(self.burn_comparisons),
            "burn_comparisons": [item.to_dict() for item in self.burn_comparisons],
            "idle_collateral": (
                None if self.idle_collateral is None else self.idle_collateral.to_dict()
            ),
            "next_burn_reserve_wei": str(self.next_burn_reserve_wei),
            "inventory_gas_units": self.inventory_gas_units,
            "rebalance": self.rebalance.to_dict(),
            "ledger_after": self.ledger_after.to_dict(),
            "rust_kernel_evaluated_count": self.rust_kernel_evaluated_count,
            "rust_parity_mismatches": self.rust_parity_mismatches,
            "rust_max_latency_us": self.rust_max_latency_us,
            "rust_total_latency_us": self.rust_total_latency_us,
            "execution_eligible": False,
            "release_permitted": False,
        }
        if self.unified_rust_block_audit is not None:
            out["unified_rust_block"] = self.unified_rust_block_audit.to_dict()
        return out

    def compact_summary_dict(self) -> dict[str, Any]:
        """Compact single-line JSON summary for live console output."""
        tracked_wins = sum(
            1 for item in self.burn_comparisons if item.actual_winner_kind == "tracked_burner"
        )
        modes = [item.engine_mode.value for item in self.burn_comparisons]
        out: dict[str, Any] = {
            "block_number": self.block_number,
            "base_fee_wei": str(self.base_fee_wei),
            "spread_bps": self.spread_bps,
            "best_dex_venue": self.best_dex_venue,
            "marginal_best_dex_venue": self.marginal_best_dex_venue,
            "marginal_spread_bps": self.marginal_spread_bps,
            "probe_size_reth_wei": str(self.probe_size_reth_wei),
            "depth_best_dex_venue": self.depth_best_dex_venue,
            "depth_spread_bps": self.depth_spread_bps,
            "depth_price_impact_bps": self.depth_price_impact_bps,
            "depth_all_venues_cross_tick": self.depth_all_venues_cross_tick,
            "depth_venue_overrode_marginal": self.depth_venue_overrode_marginal,
            "size_aware_pricing": self.size_aware_pricing,
            "enable_split_routing": self.enable_split_routing,
            "split_beats_single_blocks": self.split_beats_single_blocks,
            "split_rescued_unfillable_count": self.split_rescued_unfillable_count,
            "multitick_depth_loaded_venues": list(self.multitick_depth_loaded_venues),
            "multitick_ticks_loaded": self.multitick_ticks_loaded,
            "burns": len(self.burn_comparisons),
            "tracked_wins": tracked_wins,
            "modes": modes,
            "idle_mode": (
                None if self.idle_collateral is None else self.idle_collateral.engine_mode.value
            ),
            "rebalanced": self.rebalance.executed,
            "reth_balance_wei": str(self.ledger_after.reth_balance_wei),
            "eth_balance_wei": str(self.ledger_after.eth_balance_wei),
            "virtual_profit_wei": str(self.ledger_after.cumulative_realized_virtual_profit_wei),
            "execution_eligible": False,
        }
        if self.rust_kernel_evaluated_count > 0:
            out["rust_evals"] = self.rust_kernel_evaluated_count
            out["rust_mismatches"] = self.rust_parity_mismatches
            out["rust_max_latency_us"] = self.rust_max_latency_us
        if self.enable_split_routing:
            out["split_extra_leg_gas"] = self.split_extra_leg_gas
            out["rust_split_mode"] = self.rust_split_mode
            out["python_split_latency_us"] = self.python_split_latency_us
        if self.rust_split_mode != RUST_SPLIT_MODE_OFF:
            out["rust_split_evals"] = self.rust_split_evaluated_count
            out["rust_split_batched_calls"] = self.rust_split_batched_calls
            out["rust_split_mismatches"] = self.rust_split_parity_mismatches
            out["rust_split_latency_us"] = self.rust_split_latency_us
            out["rust_split_speedup_bps"] = self.rust_split_speedup_bps
        if self.bitmap_refresh_blocks > 0:
            out["bitmap_refresh_reason"] = self.bitmap_refresh_reason
            out["bitmap_cache_hit"] = self.bitmap_cached_hit_blocks == 1
            out["bitmap_extra_rpc_calls"] = self.bitmap_extra_rpc_calls
            out["bitmap_initialized_ticks_discovered"] = self.bitmap_initialized_ticks_discovered
            if self.rust_bitmap_scans > 0:
                out["rust_bitmap_scans"] = self.rust_bitmap_scans
                out["rust_bitmap_parity_mismatches"] = self.rust_bitmap_parity_mismatches
                out["rust_bitmap_latency_us"] = self.rust_bitmap_latency_us
        if self.unified_rust_block_audit is not None:
            out["unified_rust_block_calls"] = self.unified_rust_block_audit.unified_calls
            out["unified_rust_block_mismatches"] = self.unified_rust_block_audit.parity_mismatches
            out["unified_rust_block_latency_us"] = self.unified_rust_block_audit.latency_us
            out["unified_rust_block_best_mode"] = self.unified_rust_block_audit.best_mode
        return out


def select_shadow_gas_profile(
    panel: BurnPanel,
    minipool_count: int = 1,
    *,
    inventory_gas_override: int | None = None,
    atomic_gas_override: int | None = None,
) -> tuple[GasProfile, str]:
    """Calibrate gas profile from panel receipts, falling back to forensic calibration.

    Optional positive integer ``inventory_gas_override`` / ``atomic_gas_override`` replace the
    respective gas count while preserving replenishment and dust-sentinel parameters.
    """
    if not isinstance(panel, BurnPanel):
        raise TypeError("panel must be a BurnPanel")
    calibrated = calibrate_gas_profile_from_panel(panel, minipool_count)
    if calibrated is not None:
        base_profile, base_source = calibrated, "panel_receipts"
    else:
        base_profile, base_source = calibrated_reth_gas_profile(minipool_count), "forensic_default"
    if inventory_gas_override is None and atomic_gas_override is None:
        return base_profile, base_source
    inv_gas = (
        base_profile.inventory_gas
        if inventory_gas_override is None
        else _check_positive_int(inventory_gas_override, "inventory_gas_override")
    )
    atm_gas = (
        base_profile.atomic_gas
        if atomic_gas_override is None
        else _check_positive_int(atomic_gas_override, "atomic_gas_override")
    )
    return (
        GasProfile(
            atomic_gas=atm_gas,
            inventory_gas=inv_gas,
            replenish_swap_gas=base_profile.replenish_swap_gas,
            dust_sentinel_saved_gas=base_profile.dust_sentinel_saved_gas,
        ),
        f"{base_source}+override",
    )


def _compute_spread_bps(exchange_rate_wad: int, dex_cost_wad: int | None) -> int | None:
    if dex_cost_wad is None or dex_cost_wad <= 0:
        return None
    diff = exchange_rate_wad - dex_cost_wad
    if diff >= 0:
        return (diff * BPS_SCALE) // exchange_rate_wad
    return -_ceil_div((-diff) * BPS_SCALE, exchange_rate_wad)


def build_rust_reth_burn_payload(
    opp: RethBurnOpportunity,
    state: InventoryState,
    policy: InventoryRiskPolicy,
    win_model: BurnWinModel,
    *,
    gas_profile: GasProfile,
    revert_cost_wei: int,
    use_lower_bound: bool,
) -> dict[str, Any]:
    """Build the canonical strict-integer ``RethBurnRequest`` payload for ``FastpathBridge``."""
    payload: dict[str, Any] = {
        "opportunity": {
            "chain_id": opp.chain_id,
            "block_number": opp.block_number,
            "base_fee_wei": opp.base_fee_wei,
            "minipool_count": opp.minipool_count,
            "reth_burn_amount_wei": opp.reth_burn_amount_wei,
            "protocol_exchange_rate_wad": opp.protocol_exchange_rate_wad,
            "secondary_dex_rate_wad": opp.secondary_dex_rate_wad,
            "eth_price_usd_micros": opp.eth_price_usd_micros,
            "expected_fills_per_rebalance": opp.expected_fills_per_rebalance,
            "expected_hold_seconds": opp.expected_hold_seconds,
            "competitor_bribe_share_bps": opp.competitor_bribe_share_bps,
        },
        "state": {
            "reth_balance_wei": state.reth_balance_wei,
            "eth_balance_wei": state.eth_balance_wei,
            "cumulative_burned_reth_wei": state.cumulative_burned_reth_wei,
            "unrebalanced_fill_count": state.unrebalanced_fill_count,
            "last_rebal_timestamp_s": state.last_rebal_timestamp_s,
        },
        "policy": {
            "max_inventory_eth_wei": policy.max_inventory_eth_wei,
            "min_dust_sentinel_wei": policy.min_dust_sentinel_wei,
            "max_basis_stress_bps": policy.max_basis_stress_bps,
            "max_unrebalanced_fills": policy.max_unrebalanced_fills,
            "target_rebal_base_fee_wei": policy.target_rebal_base_fee_wei,
            "annual_staking_carry_bps": policy.annual_staking_carry_bps,
            "annual_capital_cost_bps": policy.annual_capital_cost_bps,
            "min_net_profit_wei": policy.min_net_profit_wei,
            "max_bribe_share_bps": policy.max_bribe_share_bps,
        },
        "gas_profile": {
            "atomic_gas": gas_profile.atomic_gas,
            "inventory_gas": gas_profile.inventory_gas,
            "replenish_swap_gas": gas_profile.replenish_swap_gas,
            "dust_sentinel_saved_gas": gas_profile.dust_sentinel_saved_gas,
        },
        "revert_cost_wei": revert_cost_wei,
        "opportunity_cost_wei": 0,
    }
    if opp.reth_burn_amount_wei >= 0:
        inv_p, inv_lo, inv_hi, inv_lvl = win_model.win_probability_ppm(
            opp.reth_burn_amount_wei, opp.base_fee_wei, WinClass.INVENTORY_LIKE
        )
        atm_p, atm_lo, atm_hi, atm_lvl = win_model.win_probability_ppm(
            opp.reth_burn_amount_wei, opp.base_fee_wei, WinClass.NON_INVENTORY
        )
        payload["win_override"] = {
            "inventory_win_ppm": inv_p,
            "inventory_lower_ppm": inv_lo,
            "inventory_upper_ppm": inv_hi,
            "inventory_win_level": inv_lvl.value,
            "atomic_win_ppm": atm_p,
            "atomic_lower_ppm": atm_lo,
            "atomic_upper_ppm": atm_hi,
            "atomic_win_level": atm_lvl.value,
            "use_lower_bound": use_lower_bound,
        }
    return payload


def _diff_regime_parity(rust_regime: Mapping[str, Any], py_regime: RegimeDecision) -> list[str]:
    expected_pairs: tuple[tuple[str, object], ...] = (
        ("mode", py_regime.mode.value),
        ("recommended_inventory_reth_wei", py_regime.recommended_inventory_reth_wei),
        ("recommended_atomic_reth_wei", py_regime.recommended_atomic_reth_wei),
        ("gross_spread_wei", py_regime.gross_spread_wei),
        ("atomic_gas_cost_wei", py_regime.atomic_gas_cost_wei),
        ("inventory_gas_cost_wei", py_regime.inventory_gas_cost_wei),
        ("gas_advantage_wei", py_regime.gas_advantage_wei),
        ("amortized_rebal_cost_wei", py_regime.amortized_rebal_cost_wei),
        ("net_carry_and_risk_wei", py_regime.net_carry_and_risk_wei),
        ("atomic_max_bribe_wei", py_regime.atomic_max_bribe_wei),
        ("inventory_max_bribe_wei", py_regime.inventory_max_bribe_wei),
        ("bid_advantage_wei", py_regime.bid_advantage_wei),
        ("base_fee_flip_wei", py_regime.base_fee_flip_wei),
        ("recommended_bribe_wei", py_regime.recommended_bribe_wei),
        ("expected_net_profit_wei", py_regime.expected_net_profit_wei),
        ("rejection_reasons", list(py_regime.rejection_reasons)),
    )
    return [f"regime.{key}" for key, expected in expected_pairs if rust_regime.get(key) != expected]


def _diff_rust_vs_python(
    rust: Mapping[str, Any],
    py_decision: ExpectedValueDecision,
    *,
    check_full_ev: bool,
) -> tuple[str, ...]:
    diffs: list[str] = []
    if rust.get("execution_eligible") is not False:
        diffs.append("execution_eligible")
    if rust.get("release_permitted") is not False:
        diffs.append("release_permitted")
    raw_regime = rust.get("regime")
    if not isinstance(raw_regime, Mapping):
        diffs.append("regime")
    else:
        diffs.extend(_diff_regime_parity(raw_regime, py_decision.regime))
    if check_full_ev:
        ev_pairs: tuple[tuple[str, object], ...] = (
            ("mode", py_decision.mode.value),
            ("regime_mode", py_decision.regime_mode.value),
            ("inventory_ev_wei", py_decision.inventory_ev_wei),
            ("atomic_ev_wei", py_decision.atomic_ev_wei),
            ("inventory_net_wei", py_decision.inventory_net_wei),
            ("atomic_net_wei", py_decision.atomic_net_wei),
            ("inventory_win_ppm", py_decision.inventory_win_ppm),
            ("inventory_lower_ppm", py_decision.inventory_lower_ppm),
            ("inventory_upper_ppm", py_decision.inventory_upper_ppm),
            ("inventory_win_used_ppm", py_decision.inventory_win_used_ppm),
            ("inventory_win_level", py_decision.inventory_win_level.value),
            ("atomic_win_ppm", py_decision.atomic_win_ppm),
            ("atomic_lower_ppm", py_decision.atomic_lower_ppm),
            ("atomic_upper_ppm", py_decision.atomic_upper_ppm),
            ("atomic_win_level", py_decision.atomic_win_level.value),
            ("revert_cost_wei", py_decision.revert_cost_wei),
            ("opportunity_cost_wei", py_decision.opportunity_cost_wei),
            ("recommended_inventory_reth_wei", py_decision.recommended_inventory_reth_wei),
            ("recommended_atomic_reth_wei", py_decision.recommended_atomic_reth_wei),
            ("recommended_bribe_wei", py_decision.recommended_bribe_wei),
            ("expected_net_profit_wei", py_decision.expected_net_profit_wei),
            ("reasons", list(py_decision.reasons)),
        )
        diffs.extend(key for key, expected in ev_pairs if rust.get(key) != expected)
    return tuple(diffs)


def _cross_check_rust_kernel(
    bridge: RethBurnKernelBridge,
    opp: RethBurnOpportunity,
    state: InventoryState,
    policy: InventoryRiskPolicy,
    win_model: BurnWinModel,
    *,
    gas_profile: GasProfile,
    revert_cost_wei: int,
    use_lower_bound: bool,
    py_decision: ExpectedValueDecision,
    has_bribe_model: bool,
) -> RustKernelAudit:
    payload = build_rust_reth_burn_payload(
        opp,
        state,
        policy,
        win_model,
        gas_profile=gas_profile,
        revert_cost_wei=revert_cost_wei,
        use_lower_bound=use_lower_bound,
    )
    t0 = time.perf_counter_ns()
    rust = bridge.evaluate_reth_burn(payload)
    elapsed_ns = max(0, time.perf_counter_ns() - t0)
    latency_us = elapsed_ns // 1_000

    check_full_ev = not has_bribe_model
    parity_scope = RUST_PARITY_SCOPE_FULL_EV if check_full_ev else RUST_PARITY_SCOPE_REGIME_ONLY
    diffs = _diff_rust_vs_python(rust, py_decision, check_full_ev=check_full_ev)
    rust_mode = str(rust.get("mode", "unknown"))
    rust_regime_mode = str(rust.get("regime_mode", "unknown"))
    return RustKernelAudit(
        rust_mode=rust_mode,
        rust_regime_mode=rust_regime_mode,
        rust_latency_us=latency_us,
        parity_scope=parity_scope,
        parity_ok=len(diffs) == 0,
        parity_diffs=diffs,
    )


@dataclass(frozen=True, slots=True)
class _OpportunityDexQuote:
    pricing_mode_used: str
    dex_venue: str | None
    dex_cost_wad: int | None
    price_impact_bps: int | None
    max_in_tick_reth_wei: int | None
    active_tick_fill_bps: int | None
    crosses_active_tick: bool
    all_venues_cross_tick: bool
    depth_overrode_marginal: bool
    reject_reason: str | None


def _resolve_opportunity_dex_quote(
    observation: BlockObservation,
    size_reth_wei: int,
    *,
    size_aware_pricing: bool,
) -> _OpportunityDexQuote:
    if size_aware_pricing and observation.pools and size_reth_wei > 0:
        selection = select_best_venue_for_size(
            observation.pools, size_reth_wei, observation.exchange_rate_wad
        )
        if selection.usable_venues_count == 0 or selection.selected_quote is None:
            return _OpportunityDexQuote(
                pricing_mode_used=PRICING_MODE_SIZE_AWARE,
                dex_venue=None,
                dex_cost_wad=None,
                price_impact_bps=None,
                max_in_tick_reth_wei=None,
                active_tick_fill_bps=None,
                crosses_active_tick=False,
                all_venues_cross_tick=False,
                depth_overrode_marginal=False,
                reject_reason="no_liquid_dex_pool",
            )
        selected = selection.selected_quote
        marginal_venue = (
            observation.best_dex_venue
            if observation.best_dex_venue is not None
            else selection.marginal_best_venue
        )
        overrode = (
            marginal_venue is not None
            and selection.selected_venue is not None
            and selection.selected_venue != marginal_venue
        )
        if selection.all_venues_cross_tick or selection.effective_cost_wad is None:
            return _OpportunityDexQuote(
                pricing_mode_used=PRICING_MODE_SIZE_AWARE,
                dex_venue=selection.selected_venue,
                dex_cost_wad=None,
                price_impact_bps=None,
                max_in_tick_reth_wei=selected.max_in_tick_reth_wei,
                active_tick_fill_bps=selected.active_tick_fill_bps,
                crosses_active_tick=True,
                all_venues_cross_tick=True,
                depth_overrode_marginal=overrode,
                reject_reason="all_venues_cross_active_tick",
            )
        return _OpportunityDexQuote(
            pricing_mode_used=PRICING_MODE_SIZE_AWARE,
            dex_venue=selection.selected_venue,
            dex_cost_wad=selection.effective_cost_wad,
            price_impact_bps=selected.price_impact_bps,
            max_in_tick_reth_wei=selected.max_in_tick_reth_wei,
            active_tick_fill_bps=selected.active_tick_fill_bps,
            crosses_active_tick=False,
            all_venues_cross_tick=False,
            depth_overrode_marginal=overrode,
            reject_reason=None,
        )

    if observation.best_dex_effective_cost_wad is None or observation.best_dex_liquidity <= 0:
        return _OpportunityDexQuote(
            pricing_mode_used=PRICING_MODE_MARGINAL,
            dex_venue=observation.best_dex_venue,
            dex_cost_wad=None,
            price_impact_bps=None,
            max_in_tick_reth_wei=None,
            active_tick_fill_bps=None,
            crosses_active_tick=False,
            all_venues_cross_tick=False,
            depth_overrode_marginal=False,
            reject_reason="no_liquid_dex_pool",
        )
    return _OpportunityDexQuote(
        pricing_mode_used=PRICING_MODE_MARGINAL,
        dex_venue=observation.best_dex_venue,
        dex_cost_wad=observation.best_dex_effective_cost_wad,
        price_impact_bps=None,
        max_in_tick_reth_wei=None,
        active_tick_fill_bps=None,
        crosses_active_tick=False,
        all_venues_cross_tick=False,
        depth_overrode_marginal=False,
        reject_reason=None,
    )


def _evaluate_idle_collateral(
    observation: BlockObservation,
    ledger: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    win_model: BurnWinModel,
    *,
    gas_profile: GasProfile,
    minipool_count: int,
    eth_price_usd_micros: int,
    revert_cost_wei: int,
    use_lower_bound: bool,
    size_aware_pricing: bool = True,
    bribe_model: BribeModel | None = None,
    bribe_quantile: BribeQuantile | str = BribeQuantile.P50,
    rust_bridge: RethBurnKernelBridge | None = None,
    probe_size: int | None = None,
) -> tuple[IdleCollateralEvaluation | None, RustKernelAudit | None]:
    if observation.reth_total_collateral_wei <= 0:
        return None, None
    burnable_reth_wei = (observation.reth_total_collateral_wei * WAD) // (
        observation.exchange_rate_wad
    )
    if probe_size is not None:
        if probe_size > burnable_reth_wei:
            return None, None
        burnable_reth_wei = probe_size
    if burnable_reth_wei <= 0:
        return (
            IdleCollateralEvaluation(
                reth_total_collateral_wei=observation.reth_total_collateral_wei,
                burnable_reth_wei=0,
                engine_mode=ExecutionMode.REJECT,
                inventory_ev_wei=0,
                atomic_ev_wei=0,
                recommended_inventory_reth_wei=0,
                recommended_atomic_reth_wei=0,
                recommended_bribe_wei=0,
                reasons=("zero_burnable_reth",),
                decision=None,
            ),
            None,
        )
    dex_quote = _resolve_opportunity_dex_quote(
        observation,
        burnable_reth_wei,
        size_aware_pricing=size_aware_pricing,
    )
    if dex_quote.dex_cost_wad is None:
        return (
            IdleCollateralEvaluation(
                reth_total_collateral_wei=observation.reth_total_collateral_wei,
                burnable_reth_wei=burnable_reth_wei,
                engine_mode=ExecutionMode.REJECT,
                inventory_ev_wei=0,
                atomic_ev_wei=0,
                recommended_inventory_reth_wei=0,
                recommended_atomic_reth_wei=0,
                recommended_bribe_wei=0,
                reasons=(dex_quote.reject_reason or "no_liquid_dex_pool",),
                decision=None,
                pricing_mode_used=dex_quote.pricing_mode_used,
                quoted_dex_venue=dex_quote.dex_venue,
                quoted_dex_effective_cost_wad=None,
                quoted_price_impact_bps=None,
                quoted_max_in_tick_reth_wei=dex_quote.max_in_tick_reth_wei,
                quoted_active_tick_fill_bps=dex_quote.active_tick_fill_bps,
                quoted_crosses_active_tick=dex_quote.crosses_active_tick,
                quoted_all_venues_cross_tick=dex_quote.all_venues_cross_tick,
                depth_overrode_marginal=dex_quote.depth_overrode_marginal,
            ),
            None,
        )
    opp = RethBurnOpportunity(
        chain_id=observation.chain_id,
        block_number=observation.block_number,
        base_fee_wei=observation.base_fee_wei,
        minipool_count=minipool_count,
        reth_burn_amount_wei=burnable_reth_wei,
        protocol_exchange_rate_wad=observation.exchange_rate_wad,
        secondary_dex_rate_wad=dex_quote.dex_cost_wad,
        eth_price_usd_micros=eth_price_usd_micros,
    )
    inv_state = ledger.to_inventory_state()
    decision = decide_with_win_model(
        opp,
        inv_state,
        policy,
        win_model,
        gas_profile=gas_profile,
        revert_cost_wei=revert_cost_wei,
        use_lower_bound=use_lower_bound,
        bribe_model=bribe_model,
        bribe_quantile=bribe_quantile,
    )
    audit: RustKernelAudit | None = None
    if rust_bridge is not None:
        audit = _cross_check_rust_kernel(
            rust_bridge,
            opp,
            inv_state,
            policy,
            win_model,
            gas_profile=gas_profile,
            revert_cost_wei=revert_cost_wei,
            use_lower_bound=use_lower_bound,
            py_decision=decision,
            has_bribe_model=bribe_model is not None,
        )
    return (
        IdleCollateralEvaluation(
            reth_total_collateral_wei=observation.reth_total_collateral_wei,
            burnable_reth_wei=burnable_reth_wei,
            engine_mode=decision.mode,
            inventory_ev_wei=decision.inventory_ev_wei,
            atomic_ev_wei=decision.atomic_ev_wei,
            recommended_inventory_reth_wei=decision.recommended_inventory_reth_wei,
            recommended_atomic_reth_wei=decision.recommended_atomic_reth_wei,
            recommended_bribe_wei=decision.recommended_bribe_wei,
            reasons=decision.reasons,
            decision=decision,
            rust_mode=None if audit is None else audit.rust_mode,
            rust_latency_us=None if audit is None else audit.rust_latency_us,
            rust_parity_ok=None if audit is None else audit.parity_ok,
            rust_parity_scope=None if audit is None else audit.parity_scope,
            rust_parity_diffs=() if audit is None else audit.parity_diffs,
            pricing_mode_used=dex_quote.pricing_mode_used,
            quoted_dex_venue=dex_quote.dex_venue,
            quoted_dex_effective_cost_wad=dex_quote.dex_cost_wad,
            quoted_price_impact_bps=dex_quote.price_impact_bps,
            quoted_max_in_tick_reth_wei=dex_quote.max_in_tick_reth_wei,
            quoted_active_tick_fill_bps=dex_quote.active_tick_fill_bps,
            quoted_crosses_active_tick=dex_quote.crosses_active_tick,
            quoted_all_venues_cross_tick=dex_quote.all_venues_cross_tick,
            depth_overrode_marginal=dex_quote.depth_overrode_marginal,
        ),
        audit,
    )


def evaluate_inventory_probe(
    observation: BlockObservation,
    ledger: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    win_model: BurnWinModel,
    *,
    size: int,
    panel_end: int,
    gas_profile: GasProfile,
    minipool_count: int,
    eth_price_usd_micros: int,
    size_aware_pricing: bool,
    bribe_model: BribeModel | None,
    bribe_quantile: BribeQuantile | str,
    rust_bridge: RethBurnKernelBridge | None,
) -> tuple[InventoryProbe, bool]:
    """Test the configured lot against opening inventory, without reading the observed burns.

    The second return value records kernel disagreement. A successful diagnostic never
    contributes to balances. Charge a full inventory gas payment on a lost attempt.
    """
    _check_positive_int(size, "probe_size_reth_wei")
    if (
        not size_aware_pricing
        or not observation.pools
        or panel_end >= observation.block_number
        or observation.pricing_block_number != observation.block_number - 1
        or observation.best_dex_liquidity <= 0
        or observation.best_dex_effective_cost_wad is None
        or (bribe_model is not None and bribe_model.partial_dataset)
    ):
        return InventoryProbe(), False
    mark = observation.exchange_rate_wad
    gas = gas_profile.inventory_gas * observation.base_fee_wei
    dust = max(ledger.min_dust_sentinel_wei, policy.min_dust_sentinel_wei)
    if (
        size * mark > observation.reth_total_collateral_wei * WAD
        or size + dust > ledger.reth_balance_wei
        or gas + dust > ledger.eth_balance_wei
        or ledger.reth_balance_wei * mark > policy.max_inventory_eth_wei * WAD
        or ledger.unrebalanced_fill_count >= policy.max_unrebalanced_fills
    ):
        return InventoryProbe("insufficient_capacity", size), False
    sample, audit = _evaluate_idle_collateral(
        observation,
        ledger,
        policy,
        win_model,
        gas_profile=gas_profile,
        minipool_count=minipool_count,
        eth_price_usd_micros=eth_price_usd_micros,
        revert_cost_wei=gas,
        use_lower_bound=True,
        bribe_model=bribe_model,
        bribe_quantile=bribe_quantile,
        rust_bridge=rust_bridge,
        probe_size=size,
    )
    if audit is not None and not audit.parity_ok:
        return InventoryProbe(), True
    if sample is None or sample.decision is None or sample.quoted_dex_effective_cost_wad is None:
        return InventoryProbe("insufficient_capacity", size), False
    decision = sample.decision
    if (
        decision.inventory_win_level in (WinLevel.PRIOR, WinLevel.NOT_EVALUATED)
        or "regime_net_mismatch" in decision.reasons
    ):
        return InventoryProbe(), False
    ev, net = decision.inventory_ev_wei, decision.inventory_net_wei
    if ev <= 0 or net < policy.min_net_profit_wei:
        return InventoryProbe("unprofitable", size, ev, net), False
    if (
        decision.mode is not ExecutionMode.LIGHT_INVENTORY
        or decision.recommended_inventory_reth_wei != size
        or decision.recommended_atomic_reth_wei
        or decision.inventory_win_used_ppm != decision.inventory_lower_ppm
        or sample.quoted_crosses_active_tick
        or sample.quoted_all_venues_cross_tick
    ):
        return InventoryProbe(), False
    replacement = (size * sample.quoted_dex_effective_cost_wad + WAD - 1) // WAD
    after_cost = size * mark // WAD - replacement - gas - decision.recommended_bribe_wei
    if after_cost < max(1, policy.min_net_profit_wei):
        return InventoryProbe("unprofitable", size, ev, net), False
    return InventoryProbe("verified", size, ev, net), False


def _speedup_bps(python_ns: int | None, rust_ns: int | None) -> int | None:
    """Return ``python_ns * 10_000 // rust_ns`` (pure integer bps) when both are positive."""
    if python_ns is None or rust_ns is None or python_ns <= 0 or rust_ns <= 0:
        return None
    return (python_ns * _SPEEDUP_BPS_SCALE) // rust_ns


_RUST_SPLIT_PLAN_PARITY_FIELDS: Final[tuple[str, ...]] = (
    "feasible",
    "is_split",
    "best_single_venue",
    "best_single_all_in_cost_wei",
    "total_reth_out_wei",
    "total_eth_in_wei",
    "total_extra_gas_wei",
    "total_all_in_cost_wei",
    "savings_vs_best_single_wei",
    "effective_cost_wad",
    "spread_bps",
)
_RUST_SPLIT_LEG_PARITY_FIELDS: Final[tuple[str, ...]] = (
    "venue",
    "protocol",
    "reth_out_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "marginal_gas_wei",
    "ticks_crossed",
)
_RUST_SPLIT_ERROR_DETAIL_MAX_CHARS: Final[int] = 200


def _fold_univ4_protocol_fee_into_rust_pool(
    pool: Mapping[str, Any],
    projected: dict[str, Any],
) -> None:
    """Fold active UniV4 ``protocol_fee`` into ``projected['fee_pips']`` without double-counting.

    ``_RUST_SPLIT_POOL_KEYS`` intentionally omits ``protocol_fee`` so passing the effective swap
    fee in ``fee_pips`` achieves exact 0-wei Rust/Python parity both with the existing compiled
    ``liboasis_core`` binary and after Rust adds optional ``protocol_fee`` support.
    """
    venue = projected.get("venue")
    if not isinstance(venue, str) or not venue:
        return
    is_ekubo = (
        "fixed_sqrt_ratio_x128" in projected
        or "fee_u64" in projected
        or "sqrt_ratio_raw" in projected
        or "ekubo_state_word_hex" in projected
        or venue.startswith("ekubo")
    )
    raw_protocol = projected.get("protocol")
    if raw_protocol is not None:
        if not isinstance(raw_protocol, str) or raw_protocol not in ("ekubo", "univ4", "univ3"):
            raise ValueError(f"invalid protocol {raw_protocol!r} for venue {venue!r}")
        protocol = raw_protocol
    elif is_ekubo:
        protocol = "ekubo"
    elif venue.startswith("univ3"):
        protocol = "univ3"
    else:
        protocol = "univ4"

    protocol_fee = parse_optional_univ4_protocol_fee(
        pool.get("protocol_fee"), f"{venue}.protocol_fee"
    )
    if protocol_fee == 0:
        return
    if protocol != "univ4":
        raise ValueError(f"{venue}.protocol_fee is only supported for univ4 pools")
    lp_fee = projected.get("fee_pips")
    if type(lp_fee) is not int:
        return
    raw_orientation = projected.get("orientation", DEFAULT_VENUE_ORIENTATIONS.get(venue))
    if not isinstance(raw_orientation, str) or raw_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError(f"invalid orientation {raw_orientation!r} for venue {venue!r}")
    projected["fee_pips"] = resolve_univ4_pool_swap_fee_pips(
        venue=venue,
        protocol=protocol,
        orientation=raw_orientation,
        lp_fee_pips=lp_fee,
        protocol_fee=protocol_fee,
    )


def build_rust_cl_split_request(
    pools: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    base_fee_wei: int,
    *,
    probe_sizes_reth_wei: Sequence[int],
    incremental_leg_gas: int,
    route_gas: SplitRouteGas | None = None,
    preserve_protocol_fee: bool = False,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    max_legs: int = DEFAULT_MAX_LEGS,
    grid_chunks: int = DEFAULT_GRID_CHUNKS,
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
) -> dict[str, Any]:
    """Project live pool snapshots onto the strict Rust ``oasis_optimize_cl_split_json`` request.

    Monitor-only metadata (``address``, ``status``, ``token0``, ``spot_rate_wad``, ...) is dropped
    because the Rust schema is ``deny_unknown_fields``; ``None`` values are omitted so optional
    Rust fields take the same defaults the Python router applies to missing keys. The request
    carries identical pools, tick deltas, base fee, exchange rate, probe sizes, and
    ``incremental_leg_gas`` (or Wave 18 ``route_gas``) as the Python
    :func:`build_multivenue_split_ladder` call.
    """
    rate = _check_positive_int(exchange_rate_wad, "exchange_rate_wad")
    fee = _check_strict_int(base_fee_wei, "base_fee_wei", non_negative=True)
    leg_gas = _check_strict_int(incremental_leg_gas, "incremental_leg_gas", non_negative=True)
    if route_gas is not None and not isinstance(route_gas, SplitRouteGas):
        raise TypeError("route_gas must be a SplitRouteGas or None")
    if not isinstance(preserve_protocol_fee, bool):
        raise TypeError("preserve_protocol_fee must be a bool")
    if isinstance(probe_sizes_reth_wei, (str, bytes)) or not isinstance(
        probe_sizes_reth_wei, Sequence
    ):
        raise TypeError("probe_sizes_reth_wei must be a sequence of strict ints")
    sizes = [
        _check_positive_int(size, f"probe_sizes_reth_wei[{idx}]")
        for idx, size in enumerate(probe_sizes_reth_wei)
    ]
    if not sizes:
        raise ValueError("probe_sizes_reth_wei must be non-empty")
    rust_pools: list[dict[str, Any]] = []
    for idx, pool in enumerate(pools):
        if not isinstance(pool, Mapping):
            raise TypeError(f"pools[{idx}] must be a Mapping")
        usable = pool.get("usable", False)
        if not isinstance(usable, bool):
            raise TypeError(f"pools[{idx}].usable must be a bool")
        projected: dict[str, Any] = {"usable": usable}
        for key in _RUST_SPLIT_POOL_KEYS:
            value = pool.get(key)
            if value is not None:
                projected[key] = value
        if usable:
            if preserve_protocol_fee:
                raw_pf = pool.get("protocol_fee")
                if raw_pf is not None:
                    projected["protocol_fee"] = raw_pf
            else:
                _fold_univ4_protocol_fee_into_rust_pool(pool, projected)
        rust_pools.append(projected)
    request: dict[str, Any] = {
        "exchange_rate_wad": rate,
        "base_fee_wei": fee,
        "pools": rust_pools,
        "probe_sizes_reth_wei": sizes,
        "incremental_leg_gas": leg_gas,
        "max_legs": _check_positive_int(max_legs, "max_legs"),
        "grid_chunks": _check_positive_int(grid_chunks, "grid_chunks"),
        "max_tick_steps": _check_strict_int(max_tick_steps, "max_tick_steps", non_negative=True),
    }
    if route_gas is not None:
        request["route_gas"] = {
            "single": route_gas.single,
            "ekubo_single": route_gas.ekubo_single,
            "dual": route_gas.dual,
            "tri": route_gas.tri,
        }
    if tick_deltas_by_venue:
        deltas_json: dict[str, list[dict[str, Any]]] = {}
        for venue, deltas in sorted(tick_deltas_by_venue.items()):
            if not isinstance(venue, str) or not venue:
                raise ValueError("tick_deltas_by_venue keys must be non-empty strings")
            entries: list[dict[str, Any]] = []
            for delta in deltas:
                if not isinstance(delta, TickLiquidityDelta):
                    raise TypeError(f"tick_deltas_by_venue[{venue!r}] must hold TickLiquidityDelta")
                entries.append(delta.to_dict())
            deltas_json[venue] = entries
        request["tick_deltas_by_venue"] = deltas_json
    return request


def _rust_strict_int(raw: Mapping[str, Any], key: str, prefix: str) -> int:
    value = raw.get(key)
    if type(value) is not int:
        raise ValueError(f"rust split {prefix}.{key} must be a strict int")
    return value


def _rust_opt_int(raw: Mapping[str, Any], key: str, prefix: str) -> int | None:
    if raw.get(key) is None:
        return None
    return _rust_strict_int(raw, key, prefix)


def _rust_strict_bool(raw: Mapping[str, Any], key: str, prefix: str) -> bool:
    value = raw.get(key)
    if type(value) is not bool:
        raise ValueError(f"rust split {prefix}.{key} must be a strict bool")
    return value


def _rust_strict_str(raw: Mapping[str, Any], key: str, prefix: str) -> str:
    value = raw.get(key)
    if type(value) is not str or not value:
        raise ValueError(f"rust split {prefix}.{key} must be a non-empty str")
    return value


def rust_split_plan_from_dict(raw: object, *, idx: int = 0) -> MultiVenueSplitPlan:
    """Convert one decoded Rust ``MultiVenueSplitPlan`` dict into the canonical Python plan.

    Every integer must be a strict ``int`` (never ``bool``/``float``/``str``), the shadow-only
    flags must be ``False``, and :class:`MultiVenueSplitPlan` re-validates the accounting
    invariants (leg sums, ``all_in = eth_in + extra_gas``, positive split savings) fail-closed.
    """
    prefix = f"ladder[{idx}]"
    if not isinstance(raw, Mapping):
        raise ValueError(f"rust split {prefix} must be a mapping")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise ValueError(f"rust split {prefix} violated shadow-only safety flags")
    raw_legs = raw.get("legs")
    if not isinstance(raw_legs, list):
        raise ValueError(f"rust split {prefix}.legs must be a list")
    legs: list[VenueSplitLeg] = []
    for leg_idx, raw_leg in enumerate(raw_legs):
        leg_prefix = f"{prefix}.legs[{leg_idx}]"
        if not isinstance(raw_leg, Mapping):
            raise ValueError(f"rust split {leg_prefix} must be a mapping")
        legs.append(
            VenueSplitLeg(
                venue=_rust_strict_str(raw_leg, "venue", leg_prefix),
                protocol=_rust_strict_str(raw_leg, "protocol", leg_prefix),
                reth_out_wei=_rust_strict_int(raw_leg, "reth_out_wei", leg_prefix),
                eth_in_wei=_rust_strict_int(raw_leg, "eth_in_wei", leg_prefix),
                effective_cost_wad=_rust_strict_int(raw_leg, "effective_cost_wad", leg_prefix),
                marginal_gas_wei=_rust_strict_int(raw_leg, "marginal_gas_wei", leg_prefix),
                ticks_crossed=_rust_strict_int(raw_leg, "ticks_crossed", leg_prefix),
            )
        )
    raw_reasons = raw.get("reasons")
    if not isinstance(raw_reasons, list) or not all(type(r) is str for r in raw_reasons):
        raise ValueError(f"rust split {prefix}.reasons must be a list of str")
    best_single_venue = (
        None
        if raw.get("best_single_venue") is None
        else _rust_strict_str(raw, "best_single_venue", prefix)
    )
    return MultiVenueSplitPlan(
        total_reth_out_wei=_rust_strict_int(raw, "total_reth_out_wei", prefix),
        total_eth_in_wei=_rust_opt_int(raw, "total_eth_in_wei", prefix),
        total_extra_gas_wei=_rust_strict_int(raw, "total_extra_gas_wei", prefix),
        total_all_in_cost_wei=_rust_opt_int(raw, "total_all_in_cost_wei", prefix),
        effective_cost_wad=_rust_opt_int(raw, "effective_cost_wad", prefix),
        spread_bps=_rust_opt_int(raw, "spread_bps", prefix),
        legs=tuple(legs),
        best_single_venue=best_single_venue,
        best_single_all_in_cost_wei=_rust_opt_int(raw, "best_single_all_in_cost_wei", prefix),
        savings_vs_best_single_wei=_rust_strict_int(raw, "savings_vs_best_single_wei", prefix),
        is_split=_rust_strict_bool(raw, "is_split", prefix),
        feasible=_rust_strict_bool(raw, "feasible", prefix),
        reasons=tuple(raw_reasons),
    )


def _rust_split_ladder_entries(response: object) -> list[object]:
    if not isinstance(response, Mapping):
        raise ValueError("rust split response must be a mapping")
    if (
        response.get("execution_eligible") is not False
        or response.get("release_permitted") is not False
    ):
        raise ValueError("rust split response violated shadow-only safety flags")
    ladder = response.get("ladder")
    if not isinstance(ladder, list):
        raise ValueError("rust split response ladder must be a list")
    return ladder


def rust_split_ladder_from_response(
    response: object, probe_sizes_reth_wei: Sequence[int]
) -> tuple[MultiVenueSplitPlan, ...]:
    """Convert a Rust ``optimize_cl_split`` response into the canonical ``split_routing_ladder``.

    The ladder must contain exactly one plan per requested probe size, in request order.
    """
    entries = _rust_split_ladder_entries(response)
    if len(entries) != len(probe_sizes_reth_wei):
        raise ValueError(
            f"rust split ladder length {len(entries)} != probe sizes {len(probe_sizes_reth_wei)}"
        )
    plans: list[MultiVenueSplitPlan] = []
    for idx, (entry, size) in enumerate(zip(entries, probe_sizes_reth_wei, strict=True)):
        plan = rust_split_plan_from_dict(entry, idx=idx)
        if plan.total_reth_out_wei != size:
            raise ValueError(f"rust split ladder[{idx}].total_reth_out_wei != probe size {size}")
        plans.append(plan)
    return tuple(plans)


def supports_batched_split_ladder(bridge: object) -> bool:
    """Return ``True`` when ``bridge`` exposes Wave 16 single-FFI ``optimize_cl_split_ladder``."""
    if not hasattr(bridge, "optimize_cl_split_ladder") or not callable(
        getattr(bridge, "optimize_cl_split_ladder", None)
    ):
        return False
    if isinstance(bridge, FastpathBridge):
        return getattr(bridge, "_optimize_cl_split_ladder_fn", None) is not None
    return True


def supports_rust_bitmap_scan(bridge: object) -> bool:
    """Return ``True`` when ``bridge`` exposes Wave 16 compiled ``scan_tick_bitmaps``."""
    if not hasattr(bridge, "scan_tick_bitmaps") or not callable(
        getattr(bridge, "scan_tick_bitmaps", None)
    ):
        return False
    if isinstance(bridge, FastpathBridge):
        return getattr(bridge, "_scan_tick_bitmaps_fn", None) is not None
    return True


def supports_unified_reth_block(bridge: object) -> bool:
    """Return ``True`` when ``bridge`` exposes Wave 21 unified ``evaluate_reth_block``."""
    if not hasattr(bridge, "evaluate_reth_block") or not callable(
        getattr(bridge, "evaluate_reth_block", None)
    ):
        return False
    if isinstance(bridge, FastpathBridge):
        return getattr(bridge, "_eval_reth_block_fn", None) is not None
    return True


def _serialize_bribe_cell_for_rust(cell: BribeCell) -> dict[str, Any]:
    return {
        "burner_class": cell.burner_class,
        "base_fee_band": cell.base_fee_band,
        "n": cell.n,
        "total_builder_payment_wei": {
            "p25": cell.total_builder_payment_wei.p25,
            "p50": cell.total_builder_payment_wei.p50,
            "p75": cell.total_builder_payment_wei.p75,
            "p90": cell.total_builder_payment_wei.p90,
        },
        "builder_payment_bps_of_eth_redeemed": {
            "p25": cell.builder_payment_bps_of_eth_redeemed.p25,
            "p50": cell.builder_payment_bps_of_eth_redeemed.p50,
            "p75": cell.builder_payment_bps_of_eth_redeemed.p75,
            "p90": cell.builder_payment_bps_of_eth_redeemed.p90,
        },
    }


def serialize_win_model_for_rust(win_model: BurnWinModel) -> dict[str, Any]:
    """Serialize :class:`BurnWinModel` to strict-integer JSON for ``RethBlockWinModel``."""
    if not isinstance(win_model, BurnWinModel):
        raise TypeError("win_model must be a BurnWinModel")
    return {
        "prior_wins_ppm": win_model.prior_wins_ppm,
        "prior_strength": win_model.prior_strength,
        "min_trials": win_model.min_trials,
        "cells": [
            {
                "size_bucket": cell.size_bucket,
                "base_fee_band": cell.base_fee_band,
                "burner_class": cell.burner_class.value,
                "wins": cell.wins,
                "trials": cell.trials,
            }
            for cell in win_model.cells
        ],
        "size_marginals": [
            {
                "size_bucket": cell.size_bucket,
                "base_fee_band": cell.base_fee_band,
                "burner_class": cell.burner_class.value,
                "wins": cell.wins,
                "trials": cell.trials,
            }
            for cell in win_model.size_marginals
        ],
        "global_cells": [
            {
                "size_bucket": cell.size_bucket,
                "base_fee_band": cell.base_fee_band,
                "burner_class": cell.burner_class.value,
                "wins": cell.wins,
                "trials": cell.trials,
            }
            for cell in win_model.global_cells
        ],
    }


def serialize_bribe_model_for_rust(
    bribe_model: BribeModel,
    *,
    quantile: BribeQuantile | str = BribeQuantile.P50,
) -> dict[str, Any]:
    """Serialize 6-band :class:`BribeModel` to strict-integer JSON for ``RethBlockBribeModel``."""
    if not isinstance(bribe_model, BribeModel):
        raise TypeError("bribe_model must be a BribeModel")
    if isinstance(quantile, BribeQuantile):
        q_label = quantile.value
    elif isinstance(quantile, str):
        try:
            q_label = BribeQuantile(quantile).value
        except ValueError as exc:
            raise ValueError(
                f"invalid bribe_quantile {quantile!r}; expected p25/p50/p75/p90"
            ) from exc
    else:
        raise TypeError("quantile must be a BribeQuantile or str")
    return {
        "min_samples": bribe_model.min_samples,
        "quantile": q_label,
        "cells": [_serialize_bribe_cell_for_rust(cell) for cell in bribe_model.cells],
        "class_marginals": [
            _serialize_bribe_cell_for_rust(cell) for cell in bribe_model.class_marginals
        ],
        "global_cell": _serialize_bribe_cell_for_rust(bribe_model.global_cell),
    }


def build_rust_reth_block_request(
    *,
    block_number: int,
    base_fee_wei: int,
    protocol_rate_wad: int,
    pools: Sequence[Mapping[str, Any]],
    probe_sizes_reth_wei: Sequence[int],
    incremental_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
    route_gas: SplitRouteGas | None = None,
    preserve_protocol_fee: bool = True,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    max_legs: int = DEFAULT_MAX_LEGS,
    grid_chunks: int = DEFAULT_GRID_CHUNKS,
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
    bitmap_discovery: Mapping[str, VenueBitmapDiscovery] | None = None,
    bitmap_max_ticks_per_venue: int = DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
    inventory_state: InventoryState | None = None,
    risk_policy: InventoryRiskPolicy | None = None,
    win_model: BurnWinModel | None = None,
    bribe_model: BribeModel | None = None,
    bribe_quantile: BribeQuantile | str = BribeQuantile.P50,
    gas_profile: GasProfile | None = None,
    chain_id: int = MAINNET_CHAIN_ID,
    minipool_count: int = 1,
    eth_price_usd_micros: int = DEFAULT_ETH_PRICE_USD_MICROS,
    expected_fills_per_rebalance: int = 8,
    expected_hold_seconds: int = 3_600,
    competitor_bribe_share_bps: int = 8_500,
    use_lower_bound: bool = True,
    revert_cost_wei: int = 0,
    opportunity_cost_wei: int = 0,
) -> dict[str, Any]:
    """Build the strict-integer ``RethBlockEvalRequest`` for ONE unified Rust FFI call."""
    checked_block = _check_strict_int(block_number, "block_number", non_negative=True)
    checked_fee = _check_strict_int(base_fee_wei, "base_fee_wei", non_negative=True)
    checked_rate = _check_positive_int(protocol_rate_wad, "protocol_rate_wad")

    ladder_req = build_rust_cl_split_request(
        pools,
        checked_rate,
        checked_fee,
        probe_sizes_reth_wei=probe_sizes_reth_wei,
        incremental_leg_gas=incremental_leg_gas,
        route_gas=route_gas,
        preserve_protocol_fee=preserve_protocol_fee,
        tick_deltas_by_venue=tick_deltas_by_venue,
        max_legs=max_legs,
        grid_chunks=grid_chunks,
        max_tick_steps=max_tick_steps,
    )
    request: dict[str, Any] = {
        "block_number": checked_block,
        "base_fee_wei": checked_fee,
        "protocol_rate_wad": checked_rate,
        "ladder": ladder_req,
    }
    if bitmap_discovery is not None:
        bm_req = build_rust_tick_bitmap_scan_request(
            bitmap_discovery, max_ticks_per_venue=bitmap_max_ticks_per_venue
        )
        if bm_req["venues"]:
            request["bitmap_scan"] = bm_req

    if inventory_state is not None or risk_policy is not None:
        if not isinstance(inventory_state, InventoryState):
            raise TypeError("inventory_state must be an InventoryState when ev_config is enabled")
        if not isinstance(risk_policy, InventoryRiskPolicy):
            raise TypeError("risk_policy must be an InventoryRiskPolicy when ev_config is enabled")
        if not isinstance(use_lower_bound, bool):
            raise TypeError("use_lower_bound must be a bool")
        ev_cfg: dict[str, Any] = {
            "inventory_state": {
                "reth_balance_wei": inventory_state.reth_balance_wei,
                "eth_balance_wei": inventory_state.eth_balance_wei,
                "cumulative_burned_reth_wei": inventory_state.cumulative_burned_reth_wei,
                "unrebalanced_fill_count": inventory_state.unrebalanced_fill_count,
                "last_rebal_timestamp_s": inventory_state.last_rebal_timestamp_s,
            },
            "risk_policy": {
                "max_inventory_eth_wei": risk_policy.max_inventory_eth_wei,
                "min_dust_sentinel_wei": risk_policy.min_dust_sentinel_wei,
                "max_basis_stress_bps": risk_policy.max_basis_stress_bps,
                "max_unrebalanced_fills": risk_policy.max_unrebalanced_fills,
                "target_rebal_base_fee_wei": risk_policy.target_rebal_base_fee_wei,
                "annual_staking_carry_bps": risk_policy.annual_staking_carry_bps,
                "annual_capital_cost_bps": risk_policy.annual_capital_cost_bps,
                "min_net_profit_wei": risk_policy.min_net_profit_wei,
                "max_bribe_share_bps": risk_policy.max_bribe_share_bps,
            },
            "chain_id": _check_positive_int(chain_id, "chain_id"),
            "minipool_count": _check_strict_int(
                minipool_count, "minipool_count", non_negative=True
            ),
            "eth_price_usd_micros": _check_positive_int(
                eth_price_usd_micros, "eth_price_usd_micros"
            ),
            "expected_fills_per_rebalance": _check_positive_int(
                expected_fills_per_rebalance, "expected_fills_per_rebalance"
            ),
            "expected_hold_seconds": _check_strict_int(
                expected_hold_seconds, "expected_hold_seconds", non_negative=True
            ),
            "competitor_bribe_share_bps": _check_strict_int(
                competitor_bribe_share_bps, "competitor_bribe_share_bps", non_negative=True
            ),
            "use_lower_bound": use_lower_bound,
            "revert_cost_wei": _check_strict_int(
                revert_cost_wei, "revert_cost_wei", non_negative=True
            ),
            "opportunity_cost_wei": _check_strict_int(
                opportunity_cost_wei, "opportunity_cost_wei", non_negative=True
            ),
        }
        if gas_profile is not None:
            if not isinstance(gas_profile, GasProfile):
                raise TypeError("gas_profile must be a GasProfile or None")
            ev_cfg["gas_profile"] = {
                "atomic_gas": gas_profile.atomic_gas,
                "inventory_gas": gas_profile.inventory_gas,
                "replenish_swap_gas": gas_profile.replenish_swap_gas,
                "dust_sentinel_saved_gas": gas_profile.dust_sentinel_saved_gas,
            }
        if win_model is not None:
            ev_cfg["win_model"] = serialize_win_model_for_rust(win_model)
        if bribe_model is not None:
            ev_cfg["bribe_model"] = serialize_bribe_model_for_rust(
                bribe_model, quantile=bribe_quantile
            )
        request["ev_config"] = ev_cfg

    return request


def _selected_ev_from_py_decision(decision: ExpectedValueDecision) -> int:
    if decision.mode is ExecutionMode.PURE_ATOMIC:
        return decision.atomic_ev_wei
    if decision.mode in (ExecutionMode.LIGHT_INVENTORY, ExecutionMode.HYBRID_SPLIT):
        return decision.inventory_ev_wei
    return 0


def evaluate_reth_block_python_reference(
    *,
    block_number: int,
    base_fee_wei: int,
    protocol_rate_wad: int,
    pools: Sequence[Mapping[str, Any]],
    probe_sizes_reth_wei: Sequence[int],
    incremental_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
    route_gas: SplitRouteGas | None = None,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    max_legs: int = DEFAULT_MAX_LEGS,
    grid_chunks: int = DEFAULT_GRID_CHUNKS,
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
    py_ladder: Sequence[MultiVenueSplitPlan] | None = None,
    inventory_state: InventoryState | None = None,
    risk_policy: InventoryRiskPolicy | None = None,
    win_model: BurnWinModel | None = None,
    bribe_model: BribeModel | None = None,
    bribe_quantile: BribeQuantile | str = BribeQuantile.P50,
    gas_profile: GasProfile | None = None,
    chain_id: int = MAINNET_CHAIN_ID,
    minipool_count: int = 1,
    eth_price_usd_micros: int = DEFAULT_ETH_PRICE_USD_MICROS,
    expected_fills_per_rebalance: int = 8,
    expected_hold_seconds: int = 3_600,
    competitor_bribe_share_bps: int = 8_500,
    use_lower_bound: bool = True,
    revert_cost_wei: int = 0,
    opportunity_cost_wei: int = 0,
) -> dict[str, Any]:
    """Independent pure-Python reference for unified full-block split ladder + EV evaluation."""
    ladder = (
        tuple(py_ladder)
        if py_ladder is not None
        else build_multivenue_split_ladder(
            pools,
            protocol_rate_wad,
            base_fee_wei,
            probe_sizes_reth_wei=probe_sizes_reth_wei,
            incremental_leg_gas=incremental_leg_gas,
            route_gas=route_gas,
            max_legs=max_legs,
            grid_chunks=grid_chunks,
            max_tick_steps=max_tick_steps,
            tick_deltas_by_venue=tick_deltas_by_venue,
        )
    )
    has_ev = inventory_state is not None and risk_policy is not None and win_model is not None
    base_gp = calibrated_reth_gas_profile(minipool_count) if gas_profile is None else gas_profile

    size_decisions: list[dict[str, Any]] = []
    best_size: int | None = None
    best_mode = "skip"
    best_ev = 0

    for plan in ladder:
        if not plan.feasible or plan.total_eth_in_wei is None or not plan.legs:
            size_decisions.append(
                {
                    "reth_out_wei": plan.total_reth_out_wei,
                    "feasible": plan.feasible,
                    "leg_count": len(plan.legs),
                    "atomic_gas": None,
                    "dex_rate_wad": None,
                    "spread_bps": None,
                    "selected_ev_wei": 0,
                    "decision": None,
                }
            )
            continue

        dex_rate_wad = _ceil_div(plan.total_eth_in_wei * WAD, plan.total_reth_out_wei)
        spread_bps = _compute_spread_bps(protocol_rate_wad, dex_rate_wad)
        if not has_ev or inventory_state is None or risk_policy is None or win_model is None:
            size_decisions.append(
                {
                    "reth_out_wei": plan.total_reth_out_wei,
                    "feasible": True,
                    "leg_count": len(plan.legs),
                    "atomic_gas": None,
                    "dex_rate_wad": dex_rate_wad,
                    "spread_bps": spread_bps,
                    "selected_ev_wei": 0,
                    "decision": None,
                }
            )
            continue

        plan_atomic_gas = (
            route_gas.units(len(plan.legs), plan.legs[0].protocol)
            if route_gas is not None
            else base_gp.atomic_gas + (len(plan.legs) - 1) * incremental_leg_gas
        )
        plan_gp = GasProfile(
            atomic_gas=plan_atomic_gas,
            inventory_gas=base_gp.inventory_gas,
            replenish_swap_gas=base_gp.replenish_swap_gas,
            dust_sentinel_saved_gas=base_gp.dust_sentinel_saved_gas,
        )
        opp = RethBurnOpportunity(
            chain_id=chain_id,
            block_number=block_number,
            base_fee_wei=base_fee_wei,
            minipool_count=minipool_count,
            reth_burn_amount_wei=plan.total_reth_out_wei,
            protocol_exchange_rate_wad=protocol_rate_wad,
            secondary_dex_rate_wad=dex_rate_wad,
            eth_price_usd_micros=eth_price_usd_micros,
            expected_fills_per_rebalance=expected_fills_per_rebalance,
            expected_hold_seconds=expected_hold_seconds,
            competitor_bribe_share_bps=competitor_bribe_share_bps,
        )
        decision = decide_with_win_model(
            opp,
            inventory_state,
            risk_policy,
            win_model,
            gas_profile=plan_gp,
            revert_cost_wei=revert_cost_wei,
            opportunity_cost_wei=opportunity_cost_wei,
            use_lower_bound=use_lower_bound,
            bribe_model=bribe_model,
            bribe_quantile=bribe_quantile,
        )
        selected_ev = _selected_ev_from_py_decision(decision)
        if (
            decision.mode is not ExecutionMode.REJECT
            and selected_ev > 0
            and (
                best_size is None
                or selected_ev > best_ev
                or (selected_ev == best_ev and plan.total_reth_out_wei < best_size)
            )
        ):
            best_size = plan.total_reth_out_wei
            best_mode = decision.mode.value
            best_ev = selected_ev

        size_decisions.append(
            {
                "reth_out_wei": plan.total_reth_out_wei,
                "feasible": True,
                "leg_count": len(plan.legs),
                "atomic_gas": plan_atomic_gas,
                "dex_rate_wad": dex_rate_wad,
                "spread_bps": spread_bps,
                "selected_ev_wei": selected_ev,
                "decision": decision,
            }
        )

    return {
        "block_number": block_number,
        "base_fee_wei": base_fee_wei,
        "protocol_rate_wad": protocol_rate_wad,
        "ladder": ladder,
        "size_decisions": size_decisions,
        "best_size_reth_wei": best_size,
        "best_mode": best_mode,
        "best_ev_wei": best_ev,
    }


def _diff_rust_block_decision(
    rust_dec: object, py_dec: ExpectedValueDecision, prefix: str
) -> list[str]:
    if not isinstance(rust_dec, Mapping):
        return [f"{prefix}:not_a_mapping"]
    diffs = [
        f"{prefix}.{field_name}"
        for field_name in _diff_rust_vs_python(rust_dec, py_dec, check_full_ev=True)
    ]
    if not _strict_equal(rust_dec.get("bribe_source"), py_dec.bribe_source):
        diffs.append(f"{prefix}.bribe_source")
    if not _strict_equal(
        rust_dec.get("empirical_inventory_bribe_wei"), py_dec.empirical_inventory_bribe_wei
    ):
        diffs.append(f"{prefix}.empirical_inventory_bribe_wei")
    if not _strict_equal(
        rust_dec.get("empirical_atomic_bribe_wei"), py_dec.empirical_atomic_bribe_wei
    ):
        diffs.append(f"{prefix}.empirical_atomic_bribe_wei")
    return diffs


def diff_rust_reth_block_eval(
    response: object,
    py_reference: Mapping[str, Any],
    *,
    bitmap_discovery: Mapping[str, VenueBitmapDiscovery] | None = None,
    bitmap_ticks: Mapping[str, Sequence[int]] | None = None,
) -> tuple[int, tuple[str, ...]]:
    """Strict 0-wei / 0-bps / 0-tick comparison of unified Rust block eval vs Python reference."""
    if not isinstance(response, Mapping):
        return 1, ("response:not_a_mapping",)
    diffs: list[str] = []
    if response.get("execution_eligible") is not False:
        diffs.append("execution_eligible")
    if response.get("release_permitted") is not False:
        diffs.append("release_permitted")
    if response.get("schema") != "oasis.rust-reth-block-eval.v1":
        diffs.append("schema")
    diffs.extend(
        key
        for key in (
            "block_number",
            "base_fee_wei",
            "protocol_rate_wad",
            "best_size_reth_wei",
            "best_mode",
            "best_ev_wei",
        )
        if not _strict_equal(response.get(key), py_reference.get(key))
    )

    if bitmap_discovery is not None and bitmap_ticks is not None:
        bm_mismatches, bm_diffs = diff_rust_tick_bitmap_scan(
            response.get("bitmap_scan"), bitmap_discovery, bitmap_ticks
        )
        if bm_mismatches > 0:
            diffs.extend(f"bitmap_scan.{item}" for item in bm_diffs)

    py_ladder = py_reference["ladder"]
    lad_mismatches, lad_diffs = diff_rust_split_ladder(response.get("ladder"), py_ladder)
    if lad_mismatches > 0:
        diffs.extend(f"ladder.{item}" for item in lad_diffs)

    raw_sd = response.get("size_decisions")
    py_sd = py_reference["size_decisions"]
    if not isinstance(raw_sd, list) or len(raw_sd) != len(py_sd):
        diffs.append("size_decisions.length")
    else:
        for idx, (r_entry, p_entry) in enumerate(zip(raw_sd, py_sd, strict=True)):
            prefix = f"size_decisions[{idx}]"
            if not isinstance(r_entry, Mapping):
                diffs.append(f"{prefix}:not_a_mapping")
                continue
            diffs.extend(
                f"{prefix}.{key}"
                for key in (
                    "reth_out_wei",
                    "feasible",
                    "leg_count",
                    "atomic_gas",
                    "dex_rate_wad",
                    "spread_bps",
                    "selected_ev_wei",
                )
                if not _strict_equal(r_entry.get(key), p_entry.get(key))
            )
            p_dec = p_entry.get("decision")
            r_dec = r_entry.get("decision")
            if p_dec is None:
                if r_dec is not None:
                    diffs.append(f"{prefix}.decision")
            else:
                diffs.extend(_diff_rust_block_decision(r_dec, p_dec, f"{prefix}.decision"))

    return len(diffs), tuple(diffs)


def preflight_rust_split_bridge(bridge: ClSplitKernelBridge) -> None:
    """Fail closed before any RPC I/O unless the split kernel evaluates canonical no-pool probes.

    Always verifies ``optimize_cl_split``. When ``bridge`` also exposes Wave 16's single-FFI
    ``optimize_cl_split_ladder``, preflights it alongside ``optimize_cl_split`` with a multi-size
    probe so broken or missing exports fail closed before any RPC budget is spent.
    """
    if not callable(getattr(bridge, "optimize_cl_split", None)):
        raise TypeError("rust split bridge must provide a callable optimize_cl_split method")
    probe_sizes = (1,)
    request = build_rust_cl_split_request(
        ({"venue": "preflight_unusable", "usable": False},),
        WAD,
        0,
        probe_sizes_reth_wei=probe_sizes,
        incremental_leg_gas=0,
    )
    try:
        ladder = rust_split_ladder_from_response(bridge.optimize_cl_split(request), probe_sizes)
    except (TypeError, ValueError) as exc:
        raise FastpathCallError(f"rust split preflight returned malformed output: {exc}") from exc
    if ladder[0].feasible or ladder[0].reasons != ("no_liquid_dex_pool",):
        raise FastpathCallError("rust split preflight did not return no_liquid_dex_pool")

    if supports_batched_split_ladder(bridge):
        batched_probe_sizes = (1, 2)
        batched_request = build_rust_cl_split_request(
            ({"venue": "preflight_unusable", "usable": False},),
            WAD,
            0,
            probe_sizes_reth_wei=batched_probe_sizes,
            incremental_leg_gas=0,
        )
        batched_fn = cast(Any, bridge).optimize_cl_split_ladder
        try:
            batched_ladder = rust_split_ladder_from_response(
                batched_fn(batched_request), batched_probe_sizes
            )
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(
                f"rust split ladder preflight returned malformed output: {exc}"
            ) from exc
        if any(plan.feasible or plan.reasons != ("no_liquid_dex_pool",) for plan in batched_ladder):
            raise FastpathCallError("rust split ladder preflight did not return no_liquid_dex_pool")


def _evaluate_rust_split_ladder(
    bridge: ClSplitKernelBridge,
    pools: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    base_fee_wei: int,
    *,
    probe_sizes_reth_wei: Sequence[int],
    incremental_leg_gas: int,
    route_gas: SplitRouteGas | None = None,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None,
    mode: RustSplitMode,
    py_ladder: tuple[MultiVenueSplitPlan, ...],
) -> tuple[
    tuple[MultiVenueSplitPlan, ...],
    int,
    int,
    int,
    tuple[str, ...],
    int,
]:
    """Solve the multi-size split ladder in ONE single-FFI ``optimize_cl_split_ladder`` call.

    Falls back to legacy ``optimize_cl_split`` only when ``bridge`` lacks
    ``optimize_cl_split_ladder``. Returns ``(ladder, evaluated_count, batched_calls,
    parity_mismatches, parity_diffs, latency_ns)``.
    """
    use_batched = supports_batched_split_ladder(bridge)
    batched_calls = 1 if use_batched else 0
    rust_start_ns = time.perf_counter_ns()
    rust_request = build_rust_cl_split_request(
        pools,
        exchange_rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=probe_sizes_reth_wei,
        incremental_leg_gas=incremental_leg_gas,
        route_gas=route_gas,
        tick_deltas_by_venue=tick_deltas_by_venue,
    )

    def _invoke() -> dict[str, Any]:
        if use_batched:
            return cast(dict[str, Any], cast(Any, bridge).optimize_cl_split_ladder(rust_request))
        return bridge.optimize_cl_split(rust_request)

    if mode == RUST_SPLIT_MODE_PRIMARY:
        # Primary: Rust output is the ladder; any FFI or schema failure fails closed.
        rust_response = _invoke()
        latency_ns = time.perf_counter_ns() - rust_start_ns
        rust_ladder = rust_split_ladder_from_response(rust_response, probe_sizes_reth_wei)
        return rust_ladder, len(rust_ladder), batched_calls, 0, (), latency_ns

    # Parity: a Rust rejection of inputs Python accepted is a recorded divergence.
    evaluated_count = len(py_ladder)
    try:
        rust_response = _invoke()
    except (FastpathCallError, ValueError, TypeError) as exc:
        latency_ns = time.perf_counter_ns() - rust_start_ns
        mismatches = max(1, evaluated_count)
        detail = f"{type(exc).__name__}: {exc}"[:_RUST_SPLIT_ERROR_DETAIL_MAX_CHARS]
        return (
            py_ladder,
            evaluated_count,
            batched_calls,
            mismatches,
            (f"rust_error:{detail}",),
            latency_ns,
        )
    latency_ns = time.perf_counter_ns() - rust_start_ns
    mismatches, diffs = diff_rust_split_ladder(rust_response, py_ladder)
    return py_ladder, evaluated_count, batched_calls, mismatches, diffs, latency_ns


def build_rust_tick_bitmap_scan_request(
    discovery: Mapping[str, VenueBitmapDiscovery],
    *,
    max_ticks_per_venue: int,
) -> dict[str, Any]:
    """Project decoded Pass-2 bitmap words onto the strict Rust ``scan_tick_bitmaps`` request."""
    if not isinstance(discovery, Mapping):
        raise TypeError("discovery must be a Mapping of venue -> VenueBitmapDiscovery")
    checked_max_ticks = _check_bounded_int(
        max_ticks_per_venue,
        "max_ticks_per_venue",
        MIN_MAX_TICKS_PER_VENUE,
        MAX_MAX_TICKS_PER_VENUE,
    )
    venues: list[dict[str, Any]] = []
    for venue, item in discovery.items():
        if not isinstance(item, VenueBitmapDiscovery):
            raise TypeError(f"discovery[{venue!r}] must be a VenueBitmapDiscovery")
        if item.status in _BITMAP_DISCOVERY_DROP_STATUSES:
            continue
        venues.append(
            {
                "venue": item.venue,
                "orientation": item.orientation,
                "tick": item.active_tick,
                "tick_spacing": item.tick_spacing,
                "words": [
                    {"word_pos": word_pos, "word": word}
                    for word_pos, word in zip(
                        item.word_positions[: len(item.bitmap_words)],
                        item.bitmap_words,
                        strict=True,
                    )
                ],
            }
        )
    return {"max_ticks_per_venue": checked_max_ticks, "venues": venues}


def diff_rust_tick_bitmap_scan(
    response: object,
    discovery: Mapping[str, VenueBitmapDiscovery],
    py_initialized_ticks: Mapping[str, Sequence[int]],
) -> tuple[int, tuple[str, ...]]:
    """Strict 0-tick comparison of Rust ``scan_tick_bitmaps`` against Python bitmap discovery.

    Returns ``(mismatched_venue_count, diff_paths)``. Every venue's ``initialized_ticks``,
    ``total_initialized_ticks_in_window``, window bounds, word count, and safety flags must match
    with exact type and integer equality.
    """
    expected_venues = [
        venue
        for venue, item in discovery.items()
        if item.status not in _BITMAP_DISCOVERY_DROP_STATUSES
    ]
    if not isinstance(response, Mapping):
        return max(1, len(expected_venues)), ("response:not_a_mapping",)
    if (
        response.get("execution_eligible") is not False
        or response.get("release_permitted") is not False
    ):
        return max(1, len(expected_venues)), ("response:unsafe_flags",)
    raw_results = response.get("results")
    if not isinstance(raw_results, list):
        return max(1, len(expected_venues)), ("response:results_not_a_list",)

    rust_by_venue: dict[str, Mapping[str, Any]] = {}
    mismatched = 0
    diffs: list[str] = []
    for idx, entry in enumerate(raw_results):
        if not isinstance(entry, Mapping):
            mismatched += 1
            diffs.append(f"results[{idx}]:not_a_mapping")
            continue
        venue = entry.get("venue")
        if type(venue) is not str or not venue:
            mismatched += 1
            diffs.append(f"results[{idx}].venue:invalid")
            continue
        if venue in rust_by_venue:
            mismatched += 1
            diffs.append(f"{venue}:duplicate_venue")
            continue
        rust_by_venue[venue] = entry

    expected_set = set(expected_venues)
    for extra_venue in sorted(set(rust_by_venue) - expected_set):
        mismatched += 1
        diffs.append(f"{extra_venue}:unexpected_venue")

    for venue in expected_venues:
        py_item = discovery[venue]
        r_item = rust_by_venue.get(venue)
        if r_item is None:
            mismatched += 1
            diffs.append(f"{venue}:missing_venue")
            continue
        venue_diffs: list[str] = []
        if r_item.get("execution_eligible") is not False:
            venue_diffs.append(f"{venue}.execution_eligible")
        if r_item.get("release_permitted") is not False:
            venue_diffs.append(f"{venue}.release_permitted")
        if not _strict_equal(r_item.get("orientation"), py_item.orientation):
            venue_diffs.append(f"{venue}.orientation")
        if not _strict_equal(r_item.get("tick"), py_item.active_tick):
            venue_diffs.append(f"{venue}.tick")
        if not _strict_equal(r_item.get("tick_spacing"), py_item.tick_spacing):
            venue_diffs.append(f"{venue}.tick_spacing")
        if not _strict_equal(r_item.get("words_scanned"), py_item.words_decoded):
            venue_diffs.append(f"{venue}.words_scanned")
        py_ticks = py_initialized_ticks.get(venue)
        expected_ticks = list(py_item.initialized_ticks)
        if py_ticks is None or list(py_ticks) != expected_ticks:
            venue_diffs.append(f"{venue}.python_ticks_mismatch")
        r_ticks = r_item.get("initialized_ticks")
        if (
            not isinstance(r_ticks, list)
            or len(r_ticks) != len(expected_ticks)
            or any(
                not _strict_equal(left, right)
                for left, right in zip(r_ticks, expected_ticks, strict=True)
            )
        ):
            venue_diffs.append(f"{venue}.initialized_ticks")
        if not _strict_equal(
            r_item.get("total_initialized_ticks_in_window"),
            py_item.total_initialized_ticks_in_window,
        ):
            venue_diffs.append(f"{venue}.total_initialized_ticks_in_window")
        if not _strict_equal(r_item.get("window_start_tick"), py_item.window_start_tick):
            venue_diffs.append(f"{venue}.window_start_tick")
        if not _strict_equal(r_item.get("window_end_tick"), py_item.window_end_tick):
            venue_diffs.append(f"{venue}.window_end_tick")
        if venue_diffs:
            mismatched += 1
            diffs.extend(venue_diffs)

    return mismatched, tuple(diffs)


def cross_check_rust_tick_bitmaps(
    bridge: TickBitmapKernelBridge,
    plan: TickBitmapPlan,
    raw_results: Sequence[tuple[bool, bytes]],
    *,
    max_ticks_per_venue: int,
    discovery: Mapping[str, VenueBitmapDiscovery] | None = None,
) -> RustBitmapScanAudit | None:
    """Run BOTH Python ``extract_initialized_ticks_from_bitmaps`` and Rust ``scan_tick_bitmaps``.

    Returns ``None`` when no non-dropped venues exist in ``discovery`` to scan; otherwise returns a
    strict pure-integer :class:`RustBitmapScanAudit` with 0-tick parity counts and timing.
    """
    py_discovery = (
        extract_tick_bitmap_discovery(plan, raw_results, max_ticks_per_venue=max_ticks_per_venue)
        if discovery is None
        else discovery
    )
    py_initialized_ticks = extract_initialized_ticks_from_bitmaps(
        plan, raw_results, max_ticks_per_venue=max_ticks_per_venue
    )
    request = build_rust_tick_bitmap_scan_request(
        py_discovery, max_ticks_per_venue=max_ticks_per_venue
    )
    if not request["venues"]:
        return None
    start_ns = time.perf_counter_ns()
    try:
        rust_response = bridge.scan_tick_bitmaps(request)
    except (FastpathCallError, ValueError, TypeError) as exc:
        latency_ns = time.perf_counter_ns() - start_ns
        detail = f"{type(exc).__name__}: {exc}"[:_RUST_SPLIT_ERROR_DETAIL_MAX_CHARS]
        return RustBitmapScanAudit(
            rust_bitmap_scans=1,
            rust_bitmap_parity_mismatches=max(1, len(request["venues"])),
            rust_bitmap_latency_ns=latency_ns,
            rust_bitmap_parity_diffs=(f"rust_error:{detail}",),
        )
    latency_ns = time.perf_counter_ns() - start_ns
    mismatches, diffs = diff_rust_tick_bitmap_scan(
        rust_response, py_discovery, py_initialized_ticks
    )
    return RustBitmapScanAudit(
        rust_bitmap_scans=1,
        rust_bitmap_parity_mismatches=mismatches,
        rust_bitmap_latency_ns=latency_ns,
        rust_bitmap_parity_diffs=diffs,
    )


def _strict_equal(left: object, right: object) -> bool:
    return type(left) is type(right) and left == right


def _diff_rust_split_plan(rust_plan: object, py_plan: MultiVenueSplitPlan, idx: int) -> list[str]:
    prefix = f"ladder[{idx}]"
    if not isinstance(rust_plan, Mapping):
        return [f"{prefix}:not_a_mapping"]
    diffs = [
        f"{prefix}.{key}"
        for key in _RUST_SPLIT_PLAN_PARITY_FIELDS
        if not _strict_equal(rust_plan.get(key), getattr(py_plan, key))
    ]
    if not _strict_equal(rust_plan.get("reasons"), list(py_plan.reasons)):
        diffs.append(f"{prefix}.reasons")
    if rust_plan.get("execution_eligible") is not False:
        diffs.append(f"{prefix}.execution_eligible")
    if rust_plan.get("release_permitted") is not False:
        diffs.append(f"{prefix}.release_permitted")
    rust_legs = rust_plan.get("legs")
    if not isinstance(rust_legs, list) or len(rust_legs) != len(py_plan.legs):
        diffs.append(f"{prefix}.legs.length")
        return diffs
    for leg_idx, (rust_leg, py_leg) in enumerate(zip(rust_legs, py_plan.legs, strict=True)):
        leg_prefix = f"{prefix}.legs[{leg_idx}]"
        if not isinstance(rust_leg, Mapping):
            diffs.append(f"{leg_prefix}:not_a_mapping")
            continue
        diffs.extend(
            f"{leg_prefix}.{key}"
            for key in _RUST_SPLIT_LEG_PARITY_FIELDS
            if not _strict_equal(rust_leg.get(key), getattr(py_leg, key))
        )
    return diffs


def diff_rust_split_ladder(
    response: object, py_ladder: Sequence[MultiVenueSplitPlan]
) -> tuple[int, tuple[str, ...]]:
    """Strict 0-wei comparison of a Rust split response against the Python split ladder.

    Returns ``(mismatched_plan_count, diff_paths)``. Every plan field and every leg field is
    compared with exact type and value equality; a malformed response or a ladder-length
    divergence counts every unmatched plan as a mismatch.
    """
    try:
        entries = _rust_split_ladder_entries(response)
    except ValueError as exc:
        return max(1, len(py_ladder)), (f"response:{exc}",)
    diffs: list[str] = []
    mismatched = 0
    for idx, (rust_plan, py_plan) in enumerate(zip(entries, py_ladder, strict=False)):
        plan_diffs = _diff_rust_split_plan(rust_plan, py_plan, idx)
        if plan_diffs:
            mismatched += 1
            diffs.extend(plan_diffs)
    if len(entries) != len(py_ladder):
        mismatched += abs(len(entries) - len(py_ladder))
        diffs.append("ladder.length")
    return mismatched, tuple(diffs)


def evaluate_live_block(
    observation: BlockObservation,
    ledger: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    win_model: BurnWinModel,
    *,
    gas_profile: GasProfile | None = None,
    minipool_count: int = 1,
    eth_price_usd_micros: int = DEFAULT_ETH_PRICE_USD_MICROS,
    tracked_burner: str = TRACKED_BURNER_ADDRESS,
    small_burn_threshold_reth_wei: int = DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI,
    rebalance_gas: int = DEFAULT_REBALANCE_GAS,
    revert_cost_wei: int = 0,
    use_lower_bound: bool = True,
    bribe_model: BribeModel | None = None,
    bribe_quantile: BribeQuantile | str = BribeQuantile.P50,
    use_rust_kernel: bool = False,
    rust_bridge: RethBurnKernelBridge | None = None,
    size_aware_pricing: bool = True,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    enable_split_routing: bool = True,
    incremental_leg_gas: int | None = None,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    split_extra_leg_gas: int | None = None,
    rust_split_mode: str = RUST_SPLIT_MODE_OFF,
    rust_split_bridge: ClSplitKernelBridge | None = None,
    bitmap_refresh_blocks: int = DEFAULT_BITMAP_REFRESH_BLOCKS,
    bitmap_refresh_count: int = 0,
    bitmap_cached_hit_blocks: int = 0,
    bitmap_refresh_reason: str | None = None,
    bitmap_extra_rpc_calls: int = 0,
    bitmap_initialized_ticks_discovered: int = 0,
    bitmap_liquidity_cliffs: Mapping[str, int | None] | None = None,
    bitmap_initialized_ticks_by_venue: Mapping[str, Sequence[int]] | None = None,
    rust_bitmap_scans: int = 0,
    rust_bitmap_parity_mismatches: int = 0,
    rust_bitmap_parity_diffs: Sequence[str] | None = None,
    rust_bitmap_latency_ns: int | None = None,
    use_unified_rust_block: bool = False,
    rust_block_bridge: RethBlockKernelBridge | None = None,
    route_gas: SplitRouteGas | None = None,
    bitmap_plan: TickBitmapPlan | None = None,
    bitmap_raw_results: Sequence[tuple[bool, bytes]] | None = None,
    bitmap_max_ticks_per_venue: int = DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
) -> BlockShadowEvaluation:
    """Evaluate one observed live block against the win-model + inventory engine.

    Processes all observed ``TokensBurned`` logs in ``(tx_index, log_index)`` order, applying
    counterfactual ``shadow_only`` fills to the virtual ledger ONLY when the decision mode is
    ``light_inventory`` or ``hybrid_split`` and ``recommended_inventory_reth_wei > 0``.
    Also evaluates idle protocol collateral (read-only, without mutating the ledger) and checks
    whether a low-baseFee virtual rebalance executes at block end.

    ``split_extra_leg_gas`` (legacy alias ``incremental_leg_gas``) is the per-extra-leg gas
    charged by split routing (default :data:`DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS`).
    ``rust_split_mode`` selects the compiled Rust split optimizer: ``off`` (Python only),
    ``parity`` (Python ladder plus strict 0-wei Rust cross-check on identical inputs), or
    ``primary`` (Rust builds the ladder; Python optimization is skipped).
    """
    if not isinstance(observation, BlockObservation):
        raise TypeError("observation must be a BlockObservation")
    if not isinstance(ledger, VirtualInventoryLedger):
        raise TypeError("ledger must be a VirtualInventoryLedger")
    if not isinstance(policy, InventoryRiskPolicy):
        raise TypeError("policy must be an InventoryRiskPolicy")
    if not isinstance(win_model, BurnWinModel):
        raise TypeError("win_model must be a BurnWinModel")
    if bribe_model is not None and not isinstance(bribe_model, BribeModel):
        raise TypeError("bribe_model must be a BribeModel or None")
    if isinstance(bribe_quantile, BribeQuantile):
        checked_quantile = bribe_quantile
    elif isinstance(bribe_quantile, str):
        try:
            checked_quantile = BribeQuantile(bribe_quantile)
        except ValueError as exc:
            raise ValueError(
                f"invalid bribe_quantile {bribe_quantile!r}; expected p25/p50/p75/p90"
            ) from exc
    else:
        raise TypeError("bribe_quantile must be a BribeQuantile or string")
    _check_positive_int(eth_price_usd_micros, "eth_price_usd_micros")
    _check_positive_int(small_burn_threshold_reth_wei, "small_burn_threshold_reth_wei")
    _check_strict_int(rebalance_gas, "rebalance_gas", non_negative=True)
    _check_strict_int(revert_cost_wei, "revert_cost_wei", non_negative=True)
    if not isinstance(use_lower_bound, bool):
        raise TypeError("use_lower_bound must be a bool")
    if not isinstance(use_rust_kernel, bool):
        raise TypeError("use_rust_kernel must be a bool")
    if not isinstance(size_aware_pricing, bool):
        raise TypeError("size_aware_pricing must be a bool")
    checked_probe_size = _check_positive_int(probe_size_reth_wei, "probe_size_reth_wei")
    if not isinstance(enable_split_routing, bool):
        raise TypeError("enable_split_routing must be a bool")
    checked_incremental_leg_gas = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS
    if split_extra_leg_gas is not None:
        checked_incremental_leg_gas = _check_strict_int(
            split_extra_leg_gas, "split_extra_leg_gas", non_negative=True
        )
    if incremental_leg_gas is not None:
        legacy_leg_gas = _check_strict_int(
            incremental_leg_gas, "incremental_leg_gas", non_negative=True
        )
        if split_extra_leg_gas is not None and legacy_leg_gas != checked_incremental_leg_gas:
            raise ValueError("conflicting split_extra_leg_gas and incremental_leg_gas values")
        checked_incremental_leg_gas = legacy_leg_gas
    checked_rust_split_mode = parse_rust_split_mode(rust_split_mode)
    if checked_rust_split_mode != RUST_SPLIT_MODE_OFF and not enable_split_routing:
        raise ValueError(
            f"rust_split_mode={checked_rust_split_mode!r} requires enable_split_routing=True"
        )
    if rust_split_bridge is not None and not callable(
        getattr(rust_split_bridge, "optimize_cl_split", None)
    ):
        raise TypeError("rust_split_bridge must provide a callable optimize_cl_split method")
    if not isinstance(use_unified_rust_block, bool):
        raise TypeError("use_unified_rust_block must be a bool")
    if use_unified_rust_block and not enable_split_routing:
        raise ValueError("use_unified_rust_block=True requires enable_split_routing=True")
    if rust_block_bridge is not None and not callable(
        getattr(rust_block_bridge, "evaluate_reth_block", None)
    ):
        raise TypeError("rust_block_bridge must provide a callable evaluate_reth_block method")
    if route_gas is not None and not isinstance(route_gas, SplitRouteGas):
        raise TypeError("route_gas must be a SplitRouteGas or None")
    if (bitmap_plan is None) != (bitmap_raw_results is None):
        raise ValueError("bitmap_plan and bitmap_raw_results must be provided together")
    checked_bitmap_max_ticks = _check_bounded_int(
        bitmap_max_ticks_per_venue,
        "bitmap_max_ticks_per_venue",
        MIN_MAX_TICKS_PER_VENUE,
        MAX_MAX_TICKS_PER_VENUE,
    )
    checked_bitmap_refresh_blocks = _check_strict_int(
        bitmap_refresh_blocks, "bitmap_refresh_blocks", non_negative=True
    )
    checked_bitmap_refresh_count = _check_bounded_int(
        bitmap_refresh_count, "bitmap_refresh_count", 0, 1
    )
    checked_bitmap_cached_hit_blocks = _check_bounded_int(
        bitmap_cached_hit_blocks, "bitmap_cached_hit_blocks", 0, 1
    )
    checked_bitmap_extra_rpc_calls = _check_bounded_int(
        bitmap_extra_rpc_calls, "bitmap_extra_rpc_calls", 0, BITMAP_REFRESH_RPC_CALLS
    )
    checked_bitmap_ticks_discovered = _check_strict_int(
        bitmap_initialized_ticks_discovered,
        "bitmap_initialized_ticks_discovered",
        non_negative=True,
    )
    checked_rust_bitmap_scans = _check_strict_int(
        rust_bitmap_scans, "rust_bitmap_scans", non_negative=True
    )
    checked_rust_bitmap_parity_mismatches = _check_strict_int(
        rust_bitmap_parity_mismatches, "rust_bitmap_parity_mismatches", non_negative=True
    )
    checked_rust_bitmap_parity_diffs: tuple[str, ...] = ()
    if rust_bitmap_parity_diffs is not None:
        if isinstance(rust_bitmap_parity_diffs, (str, bytes, bytearray)) or not isinstance(
            rust_bitmap_parity_diffs, Sequence
        ):
            raise TypeError("rust_bitmap_parity_diffs must be a Sequence of str or None")
        if not all(isinstance(item, str) for item in rust_bitmap_parity_diffs):
            raise TypeError("rust_bitmap_parity_diffs entries must be str")
        checked_rust_bitmap_parity_diffs = tuple(rust_bitmap_parity_diffs)
    if rust_bitmap_latency_ns is not None:
        _check_strict_int(rust_bitmap_latency_ns, "rust_bitmap_latency_ns", non_negative=True)
    bitmap_cliffs_items: tuple[tuple[str, int | None], ...] = ()
    if bitmap_liquidity_cliffs is not None:
        if not isinstance(bitmap_liquidity_cliffs, Mapping):
            raise TypeError("bitmap_liquidity_cliffs must be a Mapping or None")
        clean_cliffs: list[tuple[str, int | None]] = []
        for venue_key, cliff in sorted(bitmap_liquidity_cliffs.items()):
            if not isinstance(venue_key, str) or not venue_key:
                raise ValueError("bitmap_liquidity_cliffs keys must be non-empty strings")
            if cliff is not None:
                _check_strict_int(cliff, f"bitmap_liquidity_cliffs[{venue_key!r}]")
            clean_cliffs.append((venue_key, cliff))
        bitmap_cliffs_items = tuple(clean_cliffs)
    bitmap_ticks_items: tuple[tuple[str, tuple[int, ...]], ...] = ()
    if bitmap_initialized_ticks_by_venue is not None:
        if not isinstance(bitmap_initialized_ticks_by_venue, Mapping):
            raise TypeError("bitmap_initialized_ticks_by_venue must be a Mapping or None")
        clean_ticks: list[tuple[str, tuple[int, ...]]] = []
        for venue_key, raw_ticks in sorted(bitmap_initialized_ticks_by_venue.items()):
            if not isinstance(venue_key, str) or not venue_key:
                raise ValueError("bitmap_initialized_ticks_by_venue keys must be non-empty strings")
            if isinstance(raw_ticks, (str, bytes, bytearray)) or not isinstance(
                raw_ticks, Sequence
            ):
                raise TypeError(
                    f"bitmap_initialized_ticks_by_venue[{venue_key!r}] must be a Sequence of ints"
                )
            checked_ticks = tuple(
                _check_strict_int(tick, f"bitmap_initialized_ticks_by_venue[{venue_key!r}][{idx}]")
                for idx, tick in enumerate(raw_ticks)
            )
            clean_ticks.append((venue_key, checked_ticks))
        bitmap_ticks_items = tuple(clean_ticks)
    normalized_tick_deltas: dict[str, tuple[TickLiquidityDelta, ...]] | None = None
    multitick_loaded_venues: tuple[str, ...] = ()
    multitick_ticks_loaded = 0
    multitick_deltas_items: tuple[tuple[str, tuple[TickLiquidityDelta, ...]], ...] = ()
    if tick_deltas_by_venue is not None:
        if not isinstance(tick_deltas_by_venue, Mapping):
            raise TypeError("tick_deltas_by_venue must be a Mapping or None")
        clean_map: dict[str, tuple[TickLiquidityDelta, ...]] = {}
        for venue_key, raw_deltas in sorted(tick_deltas_by_venue.items()):
            if not isinstance(venue_key, str) or not venue_key:
                raise ValueError("tick_deltas_by_venue keys must be non-empty strings")
            if isinstance(raw_deltas, (str, bytes, bytearray)) or not isinstance(
                raw_deltas, Sequence
            ):
                raise TypeError(
                    f"tick_deltas_by_venue[{venue_key!r}] must be a Sequence of TickLiquidityDelta"
                )
            checked_deltas: list[TickLiquidityDelta] = []
            for idx, entry in enumerate(raw_deltas):
                if not isinstance(entry, TickLiquidityDelta):
                    raise TypeError(
                        f"tick_deltas_by_venue[{venue_key!r}][{idx}] must be a TickLiquidityDelta"
                    )
                checked_deltas.append(entry)
            if checked_deltas:
                clean_map[venue_key] = tuple(checked_deltas)
        if clean_map:
            normalized_tick_deltas = clean_map
            multitick_loaded_venues = tuple(clean_map.keys())
            multitick_ticks_loaded = sum(len(deltas) for deltas in clean_map.values())
            multitick_deltas_items = tuple(clean_map.items())
    if rust_bridge is not None and not callable(getattr(rust_bridge, "evaluate_reth_burn", None)):
        raise TypeError("rust_bridge must provide a callable evaluate_reth_burn method")
    active_bridge: RethBurnKernelBridge | None = None
    if use_rust_kernel:
        active_bridge = FastpathBridge() if rust_bridge is None else rust_bridge
    active_split_bridge: ClSplitKernelBridge | None = None
    if checked_rust_split_mode != RUST_SPLIT_MODE_OFF:
        if rust_split_bridge is not None:
            active_split_bridge = rust_split_bridge
        elif active_bridge is not None and callable(
            getattr(active_bridge, "optimize_cl_split", None)
        ):
            active_split_bridge = cast(ClSplitKernelBridge, active_bridge)
        else:
            # Fail closed: raises FastpathUnavailableError when the native library is absent.
            active_split_bridge = FastpathBridge()
    active_block_bridge: RethBlockKernelBridge | None = None
    if use_unified_rust_block:
        if rust_block_bridge is not None:
            active_block_bridge = rust_block_bridge
        elif active_split_bridge is not None and supports_unified_reth_block(active_split_bridge):
            active_block_bridge = cast(RethBlockKernelBridge, active_split_bridge)
        elif active_bridge is not None and supports_unified_reth_block(active_bridge):
            active_block_bridge = cast(RethBlockKernelBridge, active_bridge)
        else:
            active_block_bridge = FastpathBridge()
    tracked = _normalize_address(tracked_burner, "tracked_burner")
    gp = calibrated_reth_gas_profile(minipool_count) if gas_profile is None else gas_profile
    if not isinstance(gp, GasProfile):
        raise TypeError("gas_profile must be a GasProfile or None")

    base_fee_band = BASE_FEE_BAND_LABELS[assign_base_fee_band(observation.base_fee_wei)]
    ordered_burns = sorted(observation.observed_burns, key=lambda b: (b.tx_index, b.log_index))

    venue_size_ladder: tuple[VenueSelectionForSize, ...] = ()
    probe_selection: VenueSelectionForSize | None = None
    if observation.pools:
        ladder_sizes = tuple(sorted({*DEFAULT_LADDER_PROBE_SIZES_RETH_WEI, checked_probe_size}))
        venue_size_ladder = build_venue_size_ladder(
            observation.pools, observation.exchange_rate_wad, ladder_sizes
        )
        probe_selection = next(
            entry for entry in venue_size_ladder if entry.reth_out_wei == checked_probe_size
        )

    split_routing_ladder: tuple[MultiVenueSplitPlan, ...] = ()
    split_beats_single_blocks = 0
    split_rescued_unfillable_count = 0
    rust_split_evaluated_count = 0
    rust_split_batched_calls = 0
    rust_split_parity_mismatches = 0
    rust_split_parity_diffs: tuple[str, ...] = ()
    rust_split_latency_ns: int | None = None
    python_split_latency_ns: int | None = None
    unified_rust_block_audit: RustUnifiedBlockAudit | None = None
    if enable_split_routing and observation.pools:
        split_ladder_sizes = tuple(
            sorted({*DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI, checked_probe_size})
        )
        if checked_rust_split_mode != RUST_SPLIT_MODE_PRIMARY:
            python_start_ns = time.perf_counter_ns()
            split_routing_ladder = build_multivenue_split_ladder(
                observation.pools,
                observation.exchange_rate_wad,
                observation.base_fee_wei,
                probe_sizes_reth_wei=split_ladder_sizes,
                incremental_leg_gas=checked_incremental_leg_gas,
                route_gas=route_gas,
                tick_deltas_by_venue=normalized_tick_deltas,
            )
            python_split_latency_ns = time.perf_counter_ns() - python_start_ns
        if active_block_bridge is not None:
            py_bm_discovery: Mapping[str, VenueBitmapDiscovery] | None = None
            py_bm_ticks: Mapping[str, Sequence[int]] | None = None
            if bitmap_plan is not None and bitmap_raw_results is not None:
                py_bm_discovery = extract_tick_bitmap_discovery(
                    bitmap_plan,
                    bitmap_raw_results,
                    max_ticks_per_venue=checked_bitmap_max_ticks,
                )
                py_bm_ticks = extract_initialized_ticks_from_bitmaps(
                    bitmap_plan,
                    bitmap_raw_results,
                    max_ticks_per_venue=checked_bitmap_max_ticks,
                )
            block_request = build_rust_reth_block_request(
                block_number=observation.block_number,
                base_fee_wei=observation.base_fee_wei,
                protocol_rate_wad=observation.exchange_rate_wad,
                pools=observation.pools,
                probe_sizes_reth_wei=split_ladder_sizes,
                incremental_leg_gas=checked_incremental_leg_gas,
                route_gas=route_gas,
                preserve_protocol_fee=True,
                tick_deltas_by_venue=normalized_tick_deltas,
                bitmap_discovery=py_bm_discovery,
                bitmap_max_ticks_per_venue=checked_bitmap_max_ticks,
                inventory_state=ledger.to_inventory_state(),
                risk_policy=policy,
                win_model=win_model,
                bribe_model=bribe_model,
                bribe_quantile=checked_quantile,
                gas_profile=gp,
                chain_id=observation.chain_id,
                minipool_count=minipool_count,
                eth_price_usd_micros=eth_price_usd_micros,
                use_lower_bound=use_lower_bound,
                revert_cost_wei=revert_cost_wei,
            )
            unified_start_ns = time.perf_counter_ns()
            if checked_rust_split_mode == RUST_SPLIT_MODE_PRIMARY:
                unified_resp = active_block_bridge.evaluate_reth_block(block_request)
                unified_latency_ns = time.perf_counter_ns() - unified_start_ns
                split_routing_ladder = rust_split_ladder_from_response(
                    unified_resp["ladder"], split_ladder_sizes
                )
                rust_split_evaluated_count = len(split_routing_ladder)
                rust_split_batched_calls = 1
                rust_split_latency_ns = unified_latency_ns
                if "bitmap_scan" in block_request:
                    checked_rust_bitmap_scans += 1
                    rust_bitmap_latency_ns = unified_latency_ns
                unified_rust_block_audit = RustUnifiedBlockAudit(
                    unified_calls=1,
                    parity_mismatches=0,
                    latency_ns=unified_latency_ns,
                    best_size_reth_wei=unified_resp["best_size_reth_wei"],
                    best_mode=str(unified_resp["best_mode"]),
                    best_ev_wei=unified_resp["best_ev_wei"],
                )
            else:
                try:
                    unified_resp = active_block_bridge.evaluate_reth_block(block_request)
                    unified_latency_ns = time.perf_counter_ns() - unified_start_ns
                except (FastpathCallError, ValueError, TypeError) as exc:
                    unified_latency_ns = time.perf_counter_ns() - unified_start_ns
                    detail = f"{type(exc).__name__}: {exc}"[:_RUST_SPLIT_ERROR_DETAIL_MAX_CHARS]
                    rust_split_evaluated_count = len(split_routing_ladder)
                    rust_split_batched_calls = 1
                    rust_split_parity_mismatches = max(1, len(split_routing_ladder))
                    rust_split_parity_diffs = (f"rust_error:{detail}",)
                    rust_split_latency_ns = unified_latency_ns
                    unified_rust_block_audit = RustUnifiedBlockAudit(
                        unified_calls=1,
                        parity_mismatches=max(1, len(split_routing_ladder)),
                        latency_ns=unified_latency_ns,
                        best_size_reth_wei=None,
                        best_mode="skip",
                        best_ev_wei=0,
                        parity_diffs=(f"rust_error:{detail}",),
                    )
                else:
                    py_ref = evaluate_reth_block_python_reference(
                        block_number=observation.block_number,
                        base_fee_wei=observation.base_fee_wei,
                        protocol_rate_wad=observation.exchange_rate_wad,
                        pools=observation.pools,
                        probe_sizes_reth_wei=split_ladder_sizes,
                        incremental_leg_gas=checked_incremental_leg_gas,
                        route_gas=route_gas,
                        tick_deltas_by_venue=normalized_tick_deltas,
                        py_ladder=split_routing_ladder,
                        inventory_state=ledger.to_inventory_state(),
                        risk_policy=policy,
                        win_model=win_model,
                        bribe_model=bribe_model,
                        bribe_quantile=checked_quantile,
                        gas_profile=gp,
                        chain_id=observation.chain_id,
                        minipool_count=minipool_count,
                        eth_price_usd_micros=eth_price_usd_micros,
                        use_lower_bound=use_lower_bound,
                        revert_cost_wei=revert_cost_wei,
                    )
                    u_mismatches, u_diffs = diff_rust_reth_block_eval(
                        unified_resp,
                        py_ref,
                        bitmap_discovery=py_bm_discovery,
                        bitmap_ticks=py_bm_ticks,
                    )
                    lad_mm, lad_diffs = diff_rust_split_ladder(
                        unified_resp.get("ladder"), split_routing_ladder
                    )
                    rust_split_evaluated_count = len(split_routing_ladder)
                    rust_split_batched_calls = 1
                    rust_split_parity_mismatches = lad_mm
                    rust_split_parity_diffs = lad_diffs
                    rust_split_latency_ns = unified_latency_ns
                    if (
                        "bitmap_scan" in block_request
                        and py_bm_discovery is not None
                        and py_bm_ticks is not None
                    ):
                        bm_mm, bm_diffs = diff_rust_tick_bitmap_scan(
                            unified_resp.get("bitmap_scan"), py_bm_discovery, py_bm_ticks
                        )
                        checked_rust_bitmap_scans += 1
                        checked_rust_bitmap_parity_mismatches += bm_mm
                        checked_rust_bitmap_parity_diffs = (
                            *checked_rust_bitmap_parity_diffs,
                            *bm_diffs,
                        )
                        rust_bitmap_latency_ns = unified_latency_ns
                    unified_rust_block_audit = RustUnifiedBlockAudit(
                        unified_calls=1,
                        parity_mismatches=u_mismatches,
                        latency_ns=unified_latency_ns,
                        best_size_reth_wei=unified_resp["best_size_reth_wei"],
                        best_mode=str(unified_resp["best_mode"]),
                        best_ev_wei=unified_resp["best_ev_wei"],
                        parity_diffs=u_diffs,
                    )
        elif active_split_bridge is not None:
            (
                split_routing_ladder,
                rust_split_evaluated_count,
                rust_split_batched_calls,
                rust_split_parity_mismatches,
                rust_split_parity_diffs,
                rust_split_latency_ns,
            ) = _evaluate_rust_split_ladder(
                active_split_bridge,
                observation.pools,
                observation.exchange_rate_wad,
                observation.base_fee_wei,
                probe_sizes_reth_wei=split_ladder_sizes,
                incremental_leg_gas=checked_incremental_leg_gas,
                route_gas=route_gas,
                tick_deltas_by_venue=normalized_tick_deltas,
                mode=checked_rust_split_mode,
                py_ladder=split_routing_ladder,
            )
        if any(
            plan.feasible
            and plan.is_split
            and plan.best_single_all_in_cost_wei is not None
            and plan.savings_vs_best_single_wei > 0
            for plan in split_routing_ladder
        ):
            split_beats_single_blocks = 1
        split_rescued_unfillable_count = sum(
            1
            for plan in split_routing_ladder
            if plan.feasible and plan.is_split and plan.best_single_venue is None
        )

    marginal_venue = (
        observation.best_dex_venue
        if observation.best_dex_venue is not None
        else (None if probe_selection is None else probe_selection.marginal_best_venue)
    )
    marginal_cost = (
        observation.best_dex_effective_cost_wad
        if observation.best_dex_effective_cost_wad is not None
        else (None if probe_selection is None else probe_selection.marginal_best_effective_cost_wad)
    )
    marginal_spread = _compute_spread_bps(observation.exchange_rate_wad, marginal_cost)

    depth_venue = None if probe_selection is None else probe_selection.selected_venue
    depth_cost = None if probe_selection is None else probe_selection.effective_cost_wad
    depth_liquidity = 0 if probe_selection is None else probe_selection.liquidity
    depth_spread = None if probe_selection is None else probe_selection.spread_bps
    depth_impact = (
        None
        if (probe_selection is None or probe_selection.selected_quote is None)
        else probe_selection.selected_quote.price_impact_bps
    )
    depth_all_cross = False if probe_selection is None else probe_selection.all_venues_cross_tick
    depth_overrode_marginal = (
        marginal_venue is not None and depth_venue is not None and depth_venue != marginal_venue
    )

    use_depth_block_summary = size_aware_pricing and probe_selection is not None
    block_best_venue = depth_venue if use_depth_block_summary else marginal_venue
    block_best_cost = depth_cost if use_depth_block_summary else marginal_cost
    block_best_liquidity = (
        depth_liquidity if use_depth_block_summary else observation.best_dex_liquidity
    )
    block_spread_bps = depth_spread if use_depth_block_summary else marginal_spread

    current_ledger = ledger
    comparisons: list[BurnShadowComparison] = []
    marginal_liquid = marginal_cost is not None and observation.best_dex_liquidity > 0
    rust_eval_count = 0
    rust_mismatch_count = 0
    rust_max_latency_us: int | None = None
    rust_total_latency_us = 0

    for burn in ordered_burns:
        size_bucket = SIZE_BUCKET_LABELS[assign_size_bucket(burn.reth_wei)]
        winner_kind = "tracked_burner" if burn.burner == tracked else "other"
        is_small = burn.reth_wei < small_burn_threshold_reth_wei

        burn_quote = _resolve_opportunity_dex_quote(
            observation,
            burn.reth_wei,
            size_aware_pricing=size_aware_pricing,
        )
        if burn_quote.dex_cost_wad is None:
            comparisons.append(
                BurnShadowComparison(
                    block_number=observation.block_number,
                    tx_hash=burn.tx_hash,
                    tx_index=burn.tx_index,
                    log_index=burn.log_index,
                    actual_burner=burn.burner,
                    actual_winner_kind=winner_kind,
                    reth_wei=burn.reth_wei,
                    eth_wei=burn.eth_wei,
                    size_bucket=size_bucket,
                    base_fee_band=base_fee_band,
                    is_small_burn=is_small,
                    engine_mode=ExecutionMode.REJECT,
                    inventory_ev_wei=0,
                    atomic_ev_wei=0,
                    recommended_inventory_reth_wei=0,
                    recommended_atomic_reth_wei=0,
                    recommended_bribe_wei=0,
                    expected_net_profit_wei=0,
                    inventory_win_used_ppm=0,
                    inventory_win_level=WinLevel.NOT_EVALUATED,
                    atomic_win_ppm=0,
                    atomic_win_level=WinLevel.NOT_EVALUATED,
                    reasons=(burn_quote.reject_reason or "no_liquid_dex_pool",),
                    virtual_fill_applied=False,
                    virtual_fill_status=NOT_APPLIED_FILL_STATUS,
                    virtual_fill_reth_wei=0,
                    virtual_fill_eth_received_wei=0,
                    virtual_fill_replacement_cost_wei=0,
                    virtual_fill_gas_cost_wei=0,
                    virtual_fill_bribe_wei=0,
                    virtual_fill_profit_wei=0,
                    decision=None,
                    pricing_mode_used=burn_quote.pricing_mode_used,
                    quoted_dex_venue=burn_quote.dex_venue,
                    quoted_dex_effective_cost_wad=None,
                    quoted_price_impact_bps=None,
                    quoted_max_in_tick_reth_wei=burn_quote.max_in_tick_reth_wei,
                    quoted_active_tick_fill_bps=burn_quote.active_tick_fill_bps,
                    quoted_crosses_active_tick=burn_quote.crosses_active_tick,
                    quoted_all_venues_cross_tick=burn_quote.all_venues_cross_tick,
                    depth_overrode_marginal=burn_quote.depth_overrode_marginal,
                )
            )
            continue

        burn_dex_cost = burn_quote.dex_cost_wad
        opp = RethBurnOpportunity(
            chain_id=observation.chain_id,
            block_number=observation.block_number,
            base_fee_wei=observation.base_fee_wei,
            minipool_count=minipool_count,
            reth_burn_amount_wei=burn.reth_wei,
            protocol_exchange_rate_wad=observation.exchange_rate_wad,
            secondary_dex_rate_wad=burn_dex_cost,
            eth_price_usd_micros=eth_price_usd_micros,
        )
        inv_state = current_ledger.to_inventory_state()
        decision = decide_with_win_model(
            opp,
            inv_state,
            policy,
            win_model,
            gas_profile=gp,
            revert_cost_wei=revert_cost_wei,
            use_lower_bound=use_lower_bound,
            bribe_model=bribe_model,
            bribe_quantile=checked_quantile,
        )
        burn_audit: RustKernelAudit | None = None
        if active_bridge is not None:
            burn_audit = _cross_check_rust_kernel(
                active_bridge,
                opp,
                inv_state,
                policy,
                win_model,
                gas_profile=gp,
                revert_cost_wei=revert_cost_wei,
                use_lower_bound=use_lower_bound,
                py_decision=decision,
                has_bribe_model=bribe_model is not None,
            )
            rust_eval_count += 1
            if not burn_audit.parity_ok:
                rust_mismatch_count += 1
            rust_total_latency_us += burn_audit.rust_latency_us
            rust_max_latency_us = (
                burn_audit.rust_latency_us
                if rust_max_latency_us is None
                else max(rust_max_latency_us, burn_audit.rust_latency_us)
            )

        fill_applied = False
        fill_status = NOT_APPLIED_FILL_STATUS
        fill_reth = 0
        fill_eth = 0
        fill_replacement = 0
        fill_gas = 0
        fill_bribe = 0
        fill_profit = 0
        reasons = list(decision.reasons)

        if (
            decision.mode in (ExecutionMode.LIGHT_INVENTORY, ExecutionMode.HYBRID_SPLIT)
            and decision.recommended_inventory_reth_wei > 0
            and burn.reth_wei > 0
        ):
            inv_reth = decision.recommended_inventory_reth_wei
            if inv_reth == burn.reth_wei:
                inv_eth = burn.eth_wei
                inv_bribe = decision.recommended_bribe_wei
            else:
                inv_eth = (burn.eth_wei * inv_reth) // burn.reth_wei
                inv_bribe = _ceil_div(decision.recommended_bribe_wei * inv_reth, burn.reth_wei)
            inv_gas = decision.regime.inventory_gas_cost_wei
            inv_replacement = _ceil_div(inv_reth * burn_dex_cost, WAD)

            reth_ok = current_ledger.reth_balance_wei - inv_reth >= (
                current_ledger.min_dust_sentinel_wei
            )
            eth_ok = current_ledger.eth_balance_wei + inv_eth - inv_gas - inv_bribe >= (
                current_ledger.min_dust_sentinel_wei
            )
            if reth_ok and eth_ok:
                prev_profit = current_ledger.cumulative_realized_virtual_profit_wei
                current_ledger = current_ledger.apply_virtual_burn(
                    inv_reth,
                    inv_eth,
                    inv_gas,
                    inv_bribe,
                    replacement_cost_wei=inv_replacement,
                )
                fill_applied = True
                fill_status = SHADOW_ONLY_FILL_STATUS
                fill_reth = inv_reth
                fill_eth = inv_eth
                fill_replacement = inv_replacement
                fill_gas = inv_gas
                fill_bribe = inv_bribe
                fill_profit = current_ledger.cumulative_realized_virtual_profit_wei - prev_profit
            else:
                fill_status = "skipped_dust_sentinel_guard"
                reasons.append("virtual_ledger_dust_sentinel_guard")

        comparisons.append(
            BurnShadowComparison(
                block_number=observation.block_number,
                tx_hash=burn.tx_hash,
                tx_index=burn.tx_index,
                log_index=burn.log_index,
                actual_burner=burn.burner,
                actual_winner_kind=winner_kind,
                reth_wei=burn.reth_wei,
                eth_wei=burn.eth_wei,
                size_bucket=size_bucket,
                base_fee_band=base_fee_band,
                is_small_burn=is_small,
                engine_mode=decision.mode,
                inventory_ev_wei=decision.inventory_ev_wei,
                atomic_ev_wei=decision.atomic_ev_wei,
                recommended_inventory_reth_wei=decision.recommended_inventory_reth_wei,
                recommended_atomic_reth_wei=decision.recommended_atomic_reth_wei,
                recommended_bribe_wei=decision.recommended_bribe_wei,
                expected_net_profit_wei=decision.expected_net_profit_wei,
                inventory_win_used_ppm=decision.inventory_win_used_ppm,
                inventory_win_level=decision.inventory_win_level,
                atomic_win_ppm=decision.atomic_win_ppm,
                atomic_win_level=decision.atomic_win_level,
                reasons=tuple(reasons),
                virtual_fill_applied=fill_applied,
                virtual_fill_status=fill_status,
                virtual_fill_reth_wei=fill_reth,
                virtual_fill_eth_received_wei=fill_eth,
                virtual_fill_replacement_cost_wei=fill_replacement,
                virtual_fill_gas_cost_wei=fill_gas,
                virtual_fill_bribe_wei=fill_bribe,
                virtual_fill_profit_wei=fill_profit,
                decision=decision,
                rust_mode=None if burn_audit is None else burn_audit.rust_mode,
                rust_latency_us=None if burn_audit is None else burn_audit.rust_latency_us,
                rust_parity_ok=None if burn_audit is None else burn_audit.parity_ok,
                rust_parity_scope=None if burn_audit is None else burn_audit.parity_scope,
                rust_parity_diffs=() if burn_audit is None else burn_audit.parity_diffs,
                pricing_mode_used=burn_quote.pricing_mode_used,
                quoted_dex_venue=burn_quote.dex_venue,
                quoted_dex_effective_cost_wad=burn_dex_cost,
                quoted_price_impact_bps=burn_quote.price_impact_bps,
                quoted_max_in_tick_reth_wei=burn_quote.max_in_tick_reth_wei,
                quoted_active_tick_fill_bps=burn_quote.active_tick_fill_bps,
                quoted_crosses_active_tick=burn_quote.crosses_active_tick,
                quoted_all_venues_cross_tick=burn_quote.all_venues_cross_tick,
                depth_overrode_marginal=burn_quote.depth_overrode_marginal,
            )
        )

    idle_eval, idle_audit = _evaluate_idle_collateral(
        observation,
        current_ledger,
        policy,
        win_model,
        gas_profile=gp,
        minipool_count=minipool_count,
        eth_price_usd_micros=eth_price_usd_micros,
        revert_cost_wei=revert_cost_wei,
        use_lower_bound=use_lower_bound,
        size_aware_pricing=size_aware_pricing,
        bribe_model=bribe_model,
        bribe_quantile=checked_quantile,
        rust_bridge=active_bridge,
    )
    if idle_audit is not None:
        rust_eval_count += 1
        if not idle_audit.parity_ok:
            rust_mismatch_count += 1
        rust_total_latency_us += idle_audit.rust_latency_us
        rust_max_latency_us = (
            idle_audit.rust_latency_us
            if rust_max_latency_us is None
            else max(rust_max_latency_us, idle_audit.rust_latency_us)
        )

    pre_rebal = current_ledger
    # Price only the ETH that remains after funding the next inventory burn.
    # Recheck the actual gas requirement at each subsequent observation.
    # A low-fee replenishment must not strand the next burn at a previously paid fee.
    next_burn_reserve = max(
        current_ledger.peak_burn_gas_wei,
        gp.inventory_gas
        * max(
            policy.target_rebal_base_fee_wei,
            current_ledger.rebalance_base_fee_ceiling_wei,
            observation.base_fee_wei,
        ),
    )
    rebal_cost: int | None = None
    if marginal_liquid and marginal_cost is not None:
        if size_aware_pricing and observation.pools:
            rebal_gas_cost = rebalance_gas * observation.base_fee_wei
            avail_eth = (
                current_ledger.eth_balance_wei
                - current_ledger.min_dust_sentinel_wei
                - rebal_gas_cost
                - next_burn_reserve
            )
            if (
                (
                    current_ledger.reth_balance_wei < current_ledger.rebalance_trigger_reth_wei
                    or current_ledger.unrebalanced_fill_count >= policy.max_unrebalanced_fills
                )
                and observation.base_fee_wei <= current_ledger.rebalance_base_fee_ceiling_wei
                and avail_eth > 0
            ):
                est_reth = (avail_eth * WAD) // marginal_cost
                if est_reth > 0:
                    rebal_sel = select_best_venue_for_size(
                        observation.pools, est_reth, observation.exchange_rate_wad
                    )
                    rebal_cost = rebal_sel.effective_cost_wad
        else:
            rebal_cost = marginal_cost
    if rebal_cost is not None:
        current_ledger = current_ledger.maybe_virtual_rebalance(
            observation.base_fee_wei,
            rebal_cost,
            rebalance_gas=rebalance_gas,
            timestamp_s=observation.timestamp,
            next_burn_reserve_wei=next_burn_reserve,
            fill_limit=policy.max_unrebalanced_fills,
        )
    rebal_executed = current_ledger.virtual_rebalances_count > pre_rebal.virtual_rebalances_count
    rebalance = VirtualRebalanceDelta(
        executed=rebal_executed,
        eth_spent_wei=(
            current_ledger.cumulative_rebalance_eth_spent_wei
            - pre_rebal.cumulative_rebalance_eth_spent_wei
        ),
        reth_acquired_wei=(
            current_ledger.cumulative_rebalance_reth_acquired_wei
            - pre_rebal.cumulative_rebalance_reth_acquired_wei
        ),
        gas_cost_wei=(
            current_ledger.cumulative_rebalance_gas_spent_wei
            - pre_rebal.cumulative_rebalance_gas_spent_wei
        ),
        status=SHADOW_ONLY_FILL_STATUS if rebal_executed else NOT_APPLIED_FILL_STATUS,
    )

    return BlockShadowEvaluation(
        block_number=observation.block_number,
        block_hash=observation.block_hash,
        pricing_block_number=observation.pricing_block_number,
        timestamp=observation.timestamp,
        base_fee_wei=observation.base_fee_wei,
        base_fee_band=base_fee_band,
        exchange_rate_wad=observation.exchange_rate_wad,
        reth_total_collateral_wei=observation.reth_total_collateral_wei,
        best_dex_venue=block_best_venue,
        best_dex_effective_cost_wad=block_best_cost,
        best_dex_liquidity=block_best_liquidity,
        spread_bps=block_spread_bps,
        burn_comparisons=tuple(comparisons),
        idle_collateral=idle_eval,
        rebalance=rebalance,
        ledger_before=ledger,
        ledger_after=current_ledger,
        next_burn_reserve_wei=next_burn_reserve,
        inventory_gas_units=gp.inventory_gas,
        rust_kernel_evaluated_count=rust_eval_count,
        rust_parity_mismatches=rust_mismatch_count,
        rust_max_latency_us=rust_max_latency_us,
        rust_total_latency_us=rust_total_latency_us,
        size_aware_pricing=size_aware_pricing,
        probe_size_reth_wei=checked_probe_size,
        marginal_best_dex_venue=marginal_venue,
        marginal_best_dex_effective_cost_wad=marginal_cost,
        marginal_spread_bps=marginal_spread,
        depth_best_dex_venue=depth_venue,
        depth_best_dex_effective_cost_wad=depth_cost,
        depth_best_dex_liquidity=depth_liquidity,
        depth_spread_bps=depth_spread,
        depth_price_impact_bps=depth_impact,
        depth_all_venues_cross_tick=depth_all_cross,
        depth_venue_overrode_marginal=depth_overrode_marginal,
        venue_size_ladder=venue_size_ladder,
        enable_split_routing=enable_split_routing,
        split_routing_ladder=split_routing_ladder,
        split_beats_single_blocks=split_beats_single_blocks,
        split_rescued_unfillable_count=split_rescued_unfillable_count,
        multitick_depth_loaded_venues=multitick_loaded_venues,
        multitick_ticks_loaded=multitick_ticks_loaded,
        multitick_deltas_by_venue=multitick_deltas_items,
        split_extra_leg_gas=checked_incremental_leg_gas,
        rust_split_mode=checked_rust_split_mode,
        rust_split_evaluated_count=rust_split_evaluated_count,
        rust_split_batched_calls=rust_split_batched_calls,
        rust_split_parity_mismatches=rust_split_parity_mismatches,
        rust_split_parity_diffs=rust_split_parity_diffs,
        rust_split_latency_ns=rust_split_latency_ns,
        python_split_latency_ns=python_split_latency_ns,
        bitmap_refresh_blocks=checked_bitmap_refresh_blocks,
        bitmap_refresh_count=checked_bitmap_refresh_count,
        bitmap_cached_hit_blocks=checked_bitmap_cached_hit_blocks,
        bitmap_refresh_reason=bitmap_refresh_reason,
        bitmap_extra_rpc_calls=checked_bitmap_extra_rpc_calls,
        bitmap_initialized_ticks_discovered=checked_bitmap_ticks_discovered,
        bitmap_liquidity_cliffs=bitmap_cliffs_items,
        bitmap_initialized_ticks_by_venue=bitmap_ticks_items,
        rust_bitmap_scans=checked_rust_bitmap_scans,
        rust_bitmap_parity_mismatches=checked_rust_bitmap_parity_mismatches,
        rust_bitmap_parity_diffs=checked_rust_bitmap_parity_diffs,
        rust_bitmap_latency_ns=rust_bitmap_latency_ns,
        unified_rust_block_audit=unified_rust_block_audit,
    )


def shadow_ledger_summary(
    start_ledger: VirtualInventoryLedger, end_ledger: VirtualInventoryLedger, final_rate: int | None
) -> dict[str, object]:
    """Integer changes over this window, valued at its final exchange rate."""
    nav_delta_vs_hodl: str | None = None
    if final_rate is not None:
        nav_delta_vs_hodl = str(
            end_ledger.nav_eth_wei(final_rate) - start_ledger.nav_eth_wei(final_rate)
        )

    return {
        "virtual_ledger_start": start_ledger.to_dict(),
        "virtual_ledger_end": end_ledger.to_dict(),
        "counterfactual_net_eth_delta_wei": str(
            end_ledger.eth_balance_wei - start_ledger.eth_balance_wei
        ),
        "counterfactual_net_reth_delta_wei": str(
            end_ledger.reth_balance_wei - start_ledger.reth_balance_wei
        ),
        "counterfactual_realized_virtual_profit_wei": str(
            end_ledger.cumulative_realized_virtual_profit_wei
            - start_ledger.cumulative_realized_virtual_profit_wei
        ),
        "counterfactual_nav_delta_vs_hodl_wei": nav_delta_vs_hodl,
        "virtual_rebalances_count": (
            end_ledger.virtual_rebalances_count - start_ledger.virtual_rebalances_count
        ),
    }


def summarize_shadow_evaluations(
    evaluations: Sequence[BlockShadowEvaluation],
    *,
    start_ledger: VirtualInventoryLedger,
    end_ledger: VirtualInventoryLedger,
    tracked_burner: str = TRACKED_BURNER_ADDRESS,
    small_burn_threshold_reth_wei: int = DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI,
    split_extra_leg_gas: int | None = None,
    rust_split_mode: str | None = None,
    bitmap_refresh_blocks: int | None = None,
) -> dict[str, Any]:
    """Compute pure-integer aggregate summary metrics over evaluated shadow blocks.

    ``split_extra_leg_gas`` / ``rust_split_mode`` record the run configuration; when omitted
    they are taken from the latest evaluated block (or the shadow defaults without blocks).
    """
    if not isinstance(start_ledger, VirtualInventoryLedger):
        raise TypeError("start_ledger must be a VirtualInventoryLedger")
    if not isinstance(end_ledger, VirtualInventoryLedger):
        raise TypeError("end_ledger must be a VirtualInventoryLedger")
    tracked = _normalize_address(tracked_burner, "tracked_burner")
    _check_positive_int(small_burn_threshold_reth_wei, "small_burn_threshold_reth_wei")
    if split_extra_leg_gas is not None:
        _check_strict_int(split_extra_leg_gas, "split_extra_leg_gas", non_negative=True)
    summary_rust_split_mode: RustSplitMode | None = (
        None if rust_split_mode is None else parse_rust_split_mode(rust_split_mode)
    )
    if bitmap_refresh_blocks is not None:
        _check_strict_int(bitmap_refresh_blocks, "bitmap_refresh_blocks", non_negative=True)
    bitmap_refresh_count = 0
    bitmap_cached_hit_blocks = 0
    bitmap_extra_rpc_calls = 0
    bitmap_initialized_ticks_discovered = 0
    latest_bitmap_cliffs: dict[str, int | None] = {}
    rust_bitmap_scans = 0
    rust_bitmap_parity_mismatches = 0
    rust_bitmap_latency_samples = 0
    rust_bitmap_total_ns = 0
    rust_bitmap_max_ns: int | None = None
    rust_split_evaluated_count = 0
    rust_split_batched_calls = 0
    rust_split_parity_mismatches = 0
    rust_split_calls = 0
    rust_split_total_ns = 0
    rust_split_max_ns: int | None = None
    python_split_calls = 0
    python_split_total_ns = 0
    paired_python_ns = 0
    paired_rust_ns = 0

    mode_counts: dict[str, int] = {
        ExecutionMode.LIGHT_INVENTORY.value: 0,
        ExecutionMode.PURE_ATOMIC.value: 0,
        ExecutionMode.HYBRID_SPLIT.value: 0,
        ExecutionMode.REJECT.value: 0,
    }
    idle_mode_counts: dict[str, int] = {
        ExecutionMode.LIGHT_INVENTORY.value: 0,
        ExecutionMode.PURE_ATOMIC.value: 0,
        ExecutionMode.HYBRID_SPLIT.value: 0,
        ExecutionMode.REJECT.value: 0,
    }
    burns_observed = 0
    tracked_wins = 0
    other_wins = 0
    small_burns_observed = 0
    tracked_small_burns = 0
    tracked_small_agreed = 0
    directional_small_agreed = 0
    virtual_fills_applied = 0
    rust_kernel_evaluated_count = 0
    rust_parity_mismatches = 0
    rust_max_latency_us: int | None = None
    rust_total_latency_us = 0
    depth_venue_override_count = 0
    burn_depth_venue_override_count = 0
    blocks_all_venues_cross_tick_at_probe = 0
    split_beats_single_blocks = 0
    split_rescued_unfillable_count = 0
    split_max_savings_vs_single_wei = 0
    multitick_venues_seen: set[str] = set()
    multitick_ticks_loaded_total = 0
    multitick_blocks_with_depth = 0
    multitick_venue_block_counts: dict[str, int] = {}
    marginal_venue_counts: dict[str, int] = {}
    depth_venue_counts: dict[str, int] = {}

    for block_eval in evaluations:
        if not isinstance(block_eval, BlockShadowEvaluation):
            raise TypeError("every evaluation must be a BlockShadowEvaluation")
        rust_kernel_evaluated_count += block_eval.rust_kernel_evaluated_count
        rust_parity_mismatches += block_eval.rust_parity_mismatches
        rust_total_latency_us += block_eval.rust_total_latency_us
        if block_eval.rust_max_latency_us is not None:
            rust_max_latency_us = (
                block_eval.rust_max_latency_us
                if rust_max_latency_us is None
                else max(rust_max_latency_us, block_eval.rust_max_latency_us)
            )
        if block_eval.depth_venue_overrode_marginal:
            depth_venue_override_count += 1
        if block_eval.depth_all_venues_cross_tick:
            blocks_all_venues_cross_tick_at_probe += 1
        split_beats_single_blocks += block_eval.split_beats_single_blocks
        split_rescued_unfillable_count += block_eval.split_rescued_unfillable_count
        bitmap_refresh_count += block_eval.bitmap_refresh_count
        bitmap_cached_hit_blocks += block_eval.bitmap_cached_hit_blocks
        bitmap_extra_rpc_calls += block_eval.bitmap_extra_rpc_calls
        bitmap_initialized_ticks_discovered = block_eval.bitmap_initialized_ticks_discovered
        latest_bitmap_cliffs.update(block_eval.bitmap_liquidity_cliffs)
        rust_bitmap_scans += block_eval.rust_bitmap_scans
        rust_bitmap_parity_mismatches += block_eval.rust_bitmap_parity_mismatches
        block_rust_bitmap_ns = block_eval.rust_bitmap_latency_ns
        if block_rust_bitmap_ns is not None:
            rust_bitmap_latency_samples += 1
            rust_bitmap_total_ns += block_rust_bitmap_ns
            rust_bitmap_max_ns = (
                block_rust_bitmap_ns
                if rust_bitmap_max_ns is None
                else max(rust_bitmap_max_ns, block_rust_bitmap_ns)
            )
        rust_split_evaluated_count += block_eval.rust_split_evaluated_count
        rust_split_batched_calls += block_eval.rust_split_batched_calls
        rust_split_parity_mismatches += block_eval.rust_split_parity_mismatches
        block_rust_ns = block_eval.rust_split_latency_ns
        block_python_ns = block_eval.python_split_latency_ns
        if block_rust_ns is not None:
            rust_split_calls += 1
            rust_split_total_ns += block_rust_ns
            rust_split_max_ns = (
                block_rust_ns
                if rust_split_max_ns is None
                else max(rust_split_max_ns, block_rust_ns)
            )
        if block_python_ns is not None:
            python_split_calls += 1
            python_split_total_ns += block_python_ns
        if block_rust_ns is not None and block_python_ns is not None:
            paired_rust_ns += block_rust_ns
            paired_python_ns += block_python_ns
        multitick_ticks_loaded_total += block_eval.multitick_ticks_loaded
        if block_eval.multitick_ticks_loaded > 0:
            multitick_blocks_with_depth += 1
        for venue in block_eval.multitick_depth_loaded_venues:
            multitick_venues_seen.add(venue)
            multitick_venue_block_counts[venue] = multitick_venue_block_counts.get(venue, 0) + 1
        for plan in block_eval.split_routing_ladder:
            if plan.savings_vs_best_single_wei > split_max_savings_vs_single_wei:
                split_max_savings_vs_single_wei = plan.savings_vs_best_single_wei
        if block_eval.marginal_best_dex_venue is not None:
            marginal_venue_counts[block_eval.marginal_best_dex_venue] = (
                marginal_venue_counts.get(block_eval.marginal_best_dex_venue, 0) + 1
            )
        if block_eval.depth_best_dex_venue is not None:
            depth_venue_counts[block_eval.depth_best_dex_venue] = (
                depth_venue_counts.get(block_eval.depth_best_dex_venue, 0) + 1
            )
        if block_eval.idle_collateral is not None:
            idle_mode_counts[block_eval.idle_collateral.engine_mode.value] += 1
        for comp in block_eval.burn_comparisons:
            burns_observed += 1
            mode_counts[comp.engine_mode.value] += 1
            if comp.virtual_fill_applied:
                virtual_fills_applied += 1
            if comp.depth_overrode_marginal:
                burn_depth_venue_override_count += 1
            is_tracked = comp.actual_burner == tracked
            if is_tracked:
                tracked_wins += 1
            else:
                other_wins += 1
            if comp.reth_wei < small_burn_threshold_reth_wei:
                small_burns_observed += 1
                chose_inventory = comp.engine_mode in (
                    ExecutionMode.LIGHT_INVENTORY,
                    ExecutionMode.HYBRID_SPLIT,
                )
                if is_tracked:
                    tracked_small_burns += 1
                    if chose_inventory:
                        tracked_small_agreed += 1
                if chose_inventory == is_tracked:
                    directional_small_agreed += 1

    tracked_small_bps = (
        (tracked_small_agreed * BPS_SCALE) // tracked_small_burns
        if tracked_small_burns > 0
        else None
    )
    directional_small_bps = (
        (directional_small_agreed * BPS_SCALE) // small_burns_observed
        if small_burns_observed > 0
        else None
    )

    return {
        "blocks_observed": len(evaluations),
        "burns_observed": burns_observed,
        "tracked_burner": tracked,
        "tracked_burner_wins_observed": tracked_wins,
        "other_burner_wins_observed": other_wins,
        "engine_mode_breakdown": mode_counts,
        "idle_collateral_mode_breakdown": idle_mode_counts,
        "virtual_fills_applied": virtual_fills_applied,
        "agreement_with_tracked_on_small_burns": {
            "small_burn_threshold_reth_wei": str(small_burn_threshold_reth_wei),
            "small_burns_observed": small_burns_observed,
            "tracked_small_burns_observed": tracked_small_burns,
            "tracked_small_burns_engine_inventory": tracked_small_agreed,
            "tracked_small_burn_agreement_bps": tracked_small_bps,
            "directional_small_burn_agreements": directional_small_agreed,
            "directional_small_burn_agreement_bps": directional_small_bps,
        },
        **shadow_ledger_summary(
            start_ledger, end_ledger, evaluations[-1].exchange_rate_wad if evaluations else None
        ),
        "rust_kernel_evaluated_count": rust_kernel_evaluated_count,
        "rust_parity_mismatches": rust_parity_mismatches,
        "rust_max_latency_us": rust_max_latency_us,
        "rust_mean_latency_us": (
            rust_total_latency_us // rust_kernel_evaluated_count
            if rust_kernel_evaluated_count > 0
            else None
        ),
        "depth_venue_override_count": depth_venue_override_count,
        "burn_depth_venue_override_count": burn_depth_venue_override_count,
        "blocks_all_venues_cross_tick_at_probe": blocks_all_venues_cross_tick_at_probe,
        "split_beats_single_blocks": split_beats_single_blocks,
        "split_rescued_unfillable_count": split_rescued_unfillable_count,
        "split_max_savings_vs_single_wei": str(split_max_savings_vs_single_wei),
        "split_extra_leg_gas": (
            split_extra_leg_gas
            if split_extra_leg_gas is not None
            else (
                evaluations[-1].split_extra_leg_gas
                if evaluations
                else DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS
            )
        ),
        "rust_split_mode": (
            summary_rust_split_mode
            if summary_rust_split_mode is not None
            else (evaluations[-1].rust_split_mode if evaluations else RUST_SPLIT_MODE_OFF)
        ),
        "rust_split_evaluated_count": rust_split_evaluated_count,
        "rust_split_batched_calls": rust_split_batched_calls,
        "rust_split_parity_mismatches": rust_split_parity_mismatches,
        "rust_split_calls": rust_split_calls,
        "rust_split_total_latency_ns": rust_split_total_ns,
        "rust_split_mean_latency_us": (
            rust_split_total_ns // rust_split_calls // _NS_PER_US if rust_split_calls > 0 else None
        ),
        "rust_split_max_latency_us": (
            None if rust_split_max_ns is None else rust_split_max_ns // _NS_PER_US
        ),
        "python_split_calls": python_split_calls,
        "python_split_total_latency_ns": python_split_total_ns,
        "python_split_mean_latency_us": (
            python_split_total_ns // python_split_calls // _NS_PER_US
            if python_split_calls > 0
            else None
        ),
        "rust_split_speedup_bps": _speedup_bps(paired_python_ns, paired_rust_ns),
        "bitmap_refresh_blocks": (
            bitmap_refresh_blocks
            if bitmap_refresh_blocks is not None
            else (
                evaluations[-1].bitmap_refresh_blocks
                if evaluations
                else DEFAULT_BITMAP_REFRESH_BLOCKS
            )
        ),
        "bitmap_refresh_count": bitmap_refresh_count,
        "bitmap_cached_hit_blocks": bitmap_cached_hit_blocks,
        "bitmap_extra_rpc_calls": bitmap_extra_rpc_calls,
        "bitmap_initialized_ticks_discovered": bitmap_initialized_ticks_discovered,
        "bitmap_liquidity_cliffs": dict(sorted(latest_bitmap_cliffs.items())),
        "rust_bitmap_scans": rust_bitmap_scans,
        "rust_bitmap_parity_mismatches": rust_bitmap_parity_mismatches,
        "rust_bitmap_total_latency_ns": rust_bitmap_total_ns,
        "rust_bitmap_mean_latency_us": (
            rust_bitmap_total_ns // rust_bitmap_latency_samples // _NS_PER_US
            if rust_bitmap_latency_samples > 0
            else None
        ),
        "rust_bitmap_max_latency_us": (
            None if rust_bitmap_max_ns is None else rust_bitmap_max_ns // _NS_PER_US
        ),
        "multitick_depth_loaded_venues": sorted(multitick_venues_seen),
        "multitick_ticks_loaded": multitick_ticks_loaded_total,
        "multitick_blocks_with_depth": multitick_blocks_with_depth,
        "multitick_venue_block_counts": dict(sorted(multitick_venue_block_counts.items())),
        "multitick_deltas_by_venue": (
            {
                venue: [delta.to_dict() for delta in deltas]
                for venue, deltas in evaluations[-1].multitick_deltas_by_venue
            }
            if evaluations
            else {}
        ),
        "marginal_venue_counts": dict(sorted(marginal_venue_counts.items())),
        "depth_venue_counts": dict(sorted(depth_venue_counts.items())),
        "latest_marginal_best_dex_venue": (
            evaluations[-1].marginal_best_dex_venue if evaluations else None
        ),
        "latest_depth_best_dex_venue": (
            evaluations[-1].depth_best_dex_venue if evaluations else None
        ),
        "latest_probe_size_reth_wei": (
            str(evaluations[-1].probe_size_reth_wei) if evaluations else None
        ),
        "shadow_only_disclaimer": SHADOW_ONLY_DISCLAIMER,
    }


def build_shadow_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sealed shadow report with deterministic ``report_sha256``."""
    report = {key: value for key, value in fields.items() if key != "report_sha256"}
    report["schema"] = SHADOW_REPORT_SCHEMA
    report["execution_eligible"] = False
    report["release_permitted"] = False
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report
