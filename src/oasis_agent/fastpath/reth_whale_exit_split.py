"""Pure-integer, zero-RPC 0d whale minipool full-exit split backrun & capital-efficiency analyzer.

Wave 47's 6,000-block Ethereum Mainnet ``EtherDeposited`` taxonomy probe proved that ~97.60% of
all Rocket Pool rETH burn collateral volume arrives via ``minipool_full_exit`` (``>= 8 ETH``,
~``24 ETH`` per exit) events captured by non-bundled ``0d`` same-block ``H+0`` backruns. At
``exchange_rate_wad ~ 1.178845e18``, a single ``24 ETH`` exit unlocks ~``20.36 rETH`` of instant
burn capacity -- far beyond single-tick liquidity of any single direct ETH/rETH pool or a light
~1.23 rETH pre-held inventory.

This module compares five deterministic ``0d`` execution strategies across every modeled whale
exit event and ``(base_fee_wei, inventory_cap_reth_wei)`` sweep cell using ONE frozen multi-venue
concentrated-liquidity orderbook from a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` report and
optional verified ``wstETH`` two-hop quotes:

1. ``single_venue_direct``: best single direct ETH/rETH CL pool (Ekubo ``192,718`` gas, V3/V4
   ``215,320`` gas; multi-tick depth via :mod:`oasis_agent.fastpath.cl_multitick_router`).
2. ``multivenue_cl_split``: gas-aware multi-venue CL split across Ekubo + UniV3 + UniV4
   (``build_multivenue_split_ladder`` with calibrated ``0d`` base gas + ``48,500`` incremental leg
   gas), searching optimal burn size ``q <= max_burnable_reth_wei``.
3. ``wsteth_two_hop_atomic``: optional atomic ETH -> wstETH -> rETH two-hop backrun
   (Wave 47 Osaka ``0d`` gas ``264,322``) when a sealed ``oasis.reth-wsteth-forward-shadow.v1``,
   ``reth_wsteth_two_hop_ladder.v1``, or ``oasis.reth-wsteth-quote-table.v1`` input is supplied.
4. ``light_inventory_0d``: ``0d`` ``raw_fallback`` inventory burn (Wave 47 Osaka gas ``147,104``),
   capped at ``inventory_cap_reth_wei``, priced with multi-venue CL refill cost plus optional
   ``inventory_refill_cost_bps`` surcharge.
5. ``hybrid_inventory_plus_split``: two sequential ``0d`` backrun legs -- an inventory burn of
   ``q_inv <= min(inventory_cap_reth_wei, max_burnable_reth_wei)`` at ``147,104`` gas PLUS a
   residual atomic backrun leg (best of ``multivenue_cl_split`` under conservative shared-book
   no-double-counting accounting or disjoint ``wsteth_two_hop_atomic``) on ``q_res <=
   max_burnable_reth_wei - q_inv``.

Hard invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``).
- Zero network, zero RPC (``rpc_cost_usd_micros: 0``), zero keys, zero signing, zero broadcasts.
- Every report carries ``shadow_only: True`` and all 4 locked non-authority flags
  (``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``) sealed with canonical ``report_sha256``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_MAX_LEGS,
    UINT256_MAX,
    MultiVenueSplitPlan,
    SplitRouteGas,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.reth_split_backtest import (
    DEFAULT_INCREMENTAL_LEG_GAS as BACKTEST_INCREMENTAL_LEG_GAS,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    FrozenOrderbook,
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    ETH_IN_UNIT,
    RETH_AMOUNT_UNIT,
    WSTETH_AMOUNT_UNIT,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    EKUBO_ETH_WSTETH_VENUE,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    WSTETH_TWO_HOP_LADDER_SCHEMA,
    evaluate_frozen_two_hop_curve,
    wsteth_two_hop_ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex

REPORT_SCHEMA: Final[str] = "oasis.reth-whale-exit-split-analysis.v1"
INFLOW_TAXONOMY_SCHEMA: Final[str] = "oasis.reth-inflow-taxonomy-probe.v1"
PBS_DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
WSTETH_FORWARD_SHADOW_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-shadow.v1"
WSTETH_QUOTE_TABLE_SCHEMA: Final[str] = "oasis.reth-wsteth-quote-table.v1"

WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_SCALE: Final[int] = 10_000
REWARDS_SWEEP_MAX_ETH_WEI: Final[int] = 8 * WAD

# Wave 47 Osaka Anvil measured 0d gas profile.
DEFAULT_INVENTORY_0D_GAS: Final[int] = 147_104
DEFAULT_EKUBO_0D_GAS: Final[int] = 192_718
DEFAULT_DIRECT_V3V4_0D_GAS: Final[int] = 215_320
DEFAULT_INCREMENTAL_LEG_GAS: Final[int] = BACKTEST_INCREMENTAL_LEG_GAS  # 48_500
DEFAULT_WSTETH_0D_GAS: Final[int] = 264_322

DEFAULT_BASE_FEES_GWEI_STR: Final[str] = "0.05,0.2,0.5,1.0,2.0"
DEFAULT_INVENTORY_CAPS_RETH_STR: Final[str] = "1.23,5,10,25"
DEFAULT_BASE_FEES_WEI: Final[tuple[int, ...]] = (
    50_000_000,
    200_000_000,
    500_000_000,
    1_000_000_000,
    2_000_000_000,
)
DEFAULT_INVENTORY_CAPS_RETH_WEI: Final[tuple[int, ...]] = (
    1_230_000_000_000_000_000,
    5 * WAD,
    10 * WAD,
    25 * WAD,
)
DEFAULT_BRIBE_SHARE_BPS: Final[int] = 9_000
DEFAULT_MIN_NET_PROFIT_WEI: Final[int] = 1
DEFAULT_INVENTORY_REFILL_COST_BPS: Final[int] = 0
DEFAULT_MAX_EXIT_EVENTS: Final[int] = 256
MIN_TX_GAS: Final[int] = 21_000

STRATEGY_SINGLE_VENUE_DIRECT: Final[str] = "single_venue_direct"
STRATEGY_MULTIVENUE_CL_SPLIT: Final[str] = "multivenue_cl_split"
STRATEGY_WSTETH_TWO_HOP_ATOMIC: Final[str] = "wsteth_two_hop_atomic"
STRATEGY_LIGHT_INVENTORY_0D: Final[str] = "light_inventory_0d"
STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT: Final[str] = "hybrid_inventory_plus_split"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_SINGLE_VENUE_DIRECT,
    STRATEGY_MULTIVENUE_CL_SPLIT,
    STRATEGY_WSTETH_TWO_HOP_ATOMIC,
    STRATEGY_LIGHT_INVENTORY_0D,
    STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT,
)
_STRATEGY_SET: Final[frozenset[str]] = frozenset(STRATEGIES)
_WINNER_SET: Final[frozenset[str]] = frozenset((*STRATEGIES, WINNER_NONE_PROFITABLE))

# Deterministic tie-break preference on identical net_profit_wei (higher wins):
# prefer capital-free single-tx routes over splits, and atomic over held inventory.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_SINGLE_VENUE_DIRECT: 5,
    STRATEGY_MULTIVENUE_CL_SPLIT: 4,
    STRATEGY_WSTETH_TWO_HOP_ATOMIC: 3,
    STRATEGY_LIGHT_INVENTORY_0D: 2,
    STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT: 1,
}

# Shared canonical rETH burn size anchors (in rETH wei) reused across events and base fees.
_CANONICAL_RETH_ANCHORS_WEI: Final[tuple[int, ...]] = (
    25 * 10**16,  # 0.25 rETH
    5 * 10**17,  # 0.5 rETH
    WAD,  # 1.0 rETH
    1_230_000_000_000_000_000,  # 1.23 rETH
    2 * WAD,
    5 * WAD,
    8 * WAD,
    11 * WAD,
    15 * WAD,
    20 * WAD,
    25 * WAD,
    40 * WAD,
)

_V4_VENUE_BY_POOL_ID: Final[dict[str, str]] = {
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: UNIV4_WSTETH_RETH_SECONDARY_VENUE,
}

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_DECIMAL_STR_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.([0-9]+))?$")

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Frozen-orderbook counterfactual 0d whale exit split analysis: every modeled minipool full "
    "exit is evaluated against ONE frozen multi-venue CL orderbook snapshot (and optional frozen "
    "wstETH two-hop quote curve) with calibrated Osaka 0d gas schedules. Hybrid direct-CL splits "
    "enforce shared-book no-double-counting accounting while wstETH two-hop residuals use "
    "disjoint pools. This measures structural routing, capacity utilization, and capital "
    "efficiency; it is NOT realized PnL, makes no claim of edge, and grants zero signing, "
    "broadcast, or release authority."
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "rpc_cost_usd_micros",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "provenance",
        "parameters",
        "evaluation_scope",
        "per_event_results",
        "regime_matrix",
        "summary",
        "report_sha256",
    }
)
_STANDARD_STRATEGY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy",
        "available",
        "feasible",
        "profitable",
        "optimal_burn_size_reth_wei",
        "capacity_utilization_bps",
        "eth_redeemed_wei",
        "swap_cost_eth_wei",
        "gross_profit_wei",
        "gas_used",
        "gas_cost_wei",
        "net_profit_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
        "legs_used",
        "venues",
        "reason",
    }
)
_HYBRID_STRATEGY_KEYS: Final[frozenset[str]] = _STANDARD_STRATEGY_KEYS | frozenset(
    {
        "inventory_leg_reth_wei",
        "residual_leg_reth_wei",
        "residual_strategy",
    }
)
_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "event_id",
        "source_class",
        "sender_address",
        "source_provenance",
        "deposit_eth_wei",
        "max_burnable_reth_wei",
        "events_count",
        "same_tx_burn_bundled_count",
        "regimes",
    }
)
_EVENT_REGIME_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "inventory_cap_reth_wei",
        "winner_strategy",
        "winner_net_profit_wei",
        "winner_policy_max_bribe_wei",
        "multivenue_split_gain_vs_single_wei",
        "hybrid_gain_vs_inventory_only_wei",
        "strategies",
    }
)


# ---------------------------------------------------------------------------
# Pure-integer scalar, string, and authority validation helpers
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, bool]:
    return dict.fromkeys(_AUTHORITY_FLAG_KEYS, False)


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _AUTHORITY_FLAG_KEYS and v is not False:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _require_mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping, got {type(value).__name__}")
    return value


def _strict_int(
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


def _decimal_int(
    value: object,
    name: str,
    *,
    signed: bool = False,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is str:
        pattern = _SIGNED_DEC_RE if signed else _NONNEG_DEC_RE
        if pattern.fullmatch(value) is None:
            raise ValueError(f"{name} must be a canonical base-10 integer string, got {value!r}")
        parsed = int(value, 10)
    elif type(value) is int:
        parsed = value
    else:
        raise TypeError(f"{name} must be int or decimal string, got {type(value).__name__}")
    if not signed and parsed < 0:
        raise ValueError(f"{name} must be >= 0, got {parsed}")
    if low is not None and parsed < low:
        raise ValueError(f"{name} must be >= {low}, got {parsed}")
    if high is not None and parsed > high:
        raise ValueError(f"{name} must be <= {high}, got {parsed}")
    return parsed


def _require_sha256(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-char lowercase hex SHA-256")
    return value


def _require_authority_locked(doc: Mapping[str, Any], name: str) -> None:
    for key in _AUTHORITY_FLAG_KEYS:
        if doc.get(key) is not False:
            raise ValueError(f"{name}.{key} must be strictly False")
    if _has_unlocked_nested_authority(doc):
        raise ValueError(f"{name} contains an unlocked nested authority flag")


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def parse_decimal_scaled_int(text: str, *, decimals: int, name: str) -> int:
    """Parse a non-negative ASCII decimal string into scaled exact integer units (zero floats).

    Example: ``parse_decimal_scaled_int("0.05", decimals=9, name="base_fee") == 50_000_000``.
    """
    if type(text) is not str:
        raise TypeError(f"{name} must be a string")
    checked_decimals = _strict_int(decimals, "decimals", low=0, high=36)
    stripped = text.strip()
    if not stripped or not stripped.isascii():
        raise ValueError(f"{name} must be a non-empty ASCII decimal string")
    match = _DECIMAL_STR_RE.fullmatch(stripped)
    if match is None:
        raise ValueError(f"{name} invalid decimal literal: {text!r}")
    frac = match.group(1) or ""
    if len(frac) > checked_decimals:
        raise ValueError(
            f"{name} has {len(frac)} fractional digits exceeding max precision {checked_decimals}"
        )
    whole_str = stripped.split(".", maxsplit=1)[0]
    whole = int(whole_str, 10)
    scale: int = 10**checked_decimals
    frac_scaled = int(frac.ljust(checked_decimals, "0"), 10) if checked_decimals > 0 else 0
    result = whole * scale + frac_scaled
    if result > UINT256_MAX:
        raise ValueError(f"{name} exceeds uint256 range")
    return result


def parse_decimal_sweep(text: str, *, decimals: int, name: str) -> tuple[int, ...]:
    """Parse a comma-separated decimal sweep into strictly sorted unique scaled ints."""
    if type(text) is not str or not text.strip():
        raise ValueError(f"{name} must be a non-empty comma-separated list")
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"{name} contains an empty item: {text!r}")
    values = [
        parse_decimal_scaled_int(part, decimals=decimals, name=f"{name}[{idx}]")
        for idx, part in enumerate(parts)
    ]
    if len(set(values)) != len(values):
        raise ValueError(f"{name} contains duplicate values")
    return tuple(sorted(values))


def parse_uint_wei_list(text: str, *, name: str) -> tuple[int, ...]:
    """Parse a comma-separated list of strictly positive base-10 integer wei strings."""
    if type(text) is not str or not text.strip():
        raise ValueError(f"{name} must be a non-empty comma-separated list of positive wei ints")
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"{name} contains an empty item")
    out: list[int] = []
    for idx, part in enumerate(parts):
        if _POS_DEC_RE.fullmatch(part) is None:
            raise ValueError(f"{name}[{idx}] must be a positive base-10 integer, got {part!r}")
        val = int(part, 10)
        if val > UINT256_MAX:
            raise ValueError(f"{name}[{idx}] exceeds uint256 range")
        out.append(val)
    if len(out) > DEFAULT_MAX_EXIT_EVENTS:
        raise ValueError(f"{name} exceeds max exit events ({DEFAULT_MAX_EXIT_EVENTS})")
    return tuple(out)


# ---------------------------------------------------------------------------
# Immutable domain records & fail-closed input parsers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WhaleExitEvent:
    """One modeled Rocket Pool whale full-exit collateral deposit event."""

    event_id: str
    source_class: str
    sender_address: str | None
    deposit_eth_wei: int
    events_count: int
    same_tx_burn_bundled_count: int
    source_provenance: str

    def __post_init__(self) -> None:
        if type(self.event_id) is not str or not self.event_id:
            raise ValueError("event_id must be a non-empty string")
        if self.source_class not in ("minipool_full_exit", "explicit_exit_deposit"):
            raise ValueError(f"unsupported source_class: {self.source_class!r}")
        if self.sender_address is not None and (
            type(self.sender_address) is not str
            or _LOWER_ADDR_RE.fullmatch(self.sender_address) is None
        ):
            raise ValueError("sender_address must be None or lowercase 0x-hex address")
        _strict_int(self.deposit_eth_wei, "deposit_eth_wei", low=1, high=UINT256_MAX)
        _strict_int(self.events_count, "events_count", low=1)
        _strict_int(
            self.same_tx_burn_bundled_count,
            "same_tx_burn_bundled_count",
            low=0,
            high=self.events_count,
        )
        if self.source_provenance not in (
            "taxonomy_top_sender",
            "taxonomy_class_residual_synthetic",
            "explicit_cli",
        ):
            raise ValueError(f"invalid source_provenance: {self.source_provenance!r}")


@dataclass(frozen=True, slots=True)
class ParsedInflowTaxonomy:
    """Verified ``minipool_full_exit`` batch extracted from an inflow taxonomy probe report."""

    events: tuple[WhaleExitEvent, ...]
    report_sha256: str
    from_block: int
    to_block: int
    to_block_hash: str
    class_events_count: int
    class_total_eth_wei: int
    top_sender_events_extracted: int
    residual_synthetic_events_added: int
    exact_full_exit_coverage: bool


def parse_inflow_taxonomy_full_exits(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> ParsedInflowTaxonomy:
    """Fail-closed verify ``oasis.reth-inflow-taxonomy-probe.v1`` and extract full-exit events."""
    raw = _require_mapping(doc, "inflow_taxonomy")
    if _contains_float(raw):
        raise ValueError("inflow_taxonomy contains floats")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    if raw.get("schema") != INFLOW_TAXONOMY_SCHEMA:
        raise ValueError(f"inflow_taxonomy.schema must be {INFLOW_TAXONOMY_SCHEMA!r}")
    _require_authority_locked(raw, "inflow_taxonomy")

    report_sha = _require_sha256(raw.get("report_sha256"), "inflow_taxonomy.report_sha256")
    if verify_report_sha256:
        body = {k: v for k, v in raw.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != report_sha:
            raise ValueError("inflow_taxonomy.report_sha256 does not match canonical content")

    prov = _require_mapping(raw.get("provenance"), "inflow_taxonomy.provenance")
    if _strict_int(prov.get("chain_id"), "inflow_taxonomy.provenance.chain_id") != MAINNET_CHAIN_ID:
        raise ValueError("inflow_taxonomy.provenance.chain_id must be 1")
    from_block = _strict_int(prov.get("from_block"), "inflow_taxonomy.provenance.from_block", low=0)
    to_block = _strict_int(
        prov.get("to_block"), "inflow_taxonomy.provenance.to_block", low=from_block
    )
    to_block_hash = prov.get("to_block_hash")
    if type(to_block_hash) is not str or _HASH32_RE.fullmatch(to_block_hash) is None:
        raise ValueError("inflow_taxonomy.provenance.to_block_hash must be a 32-byte lowercase hex")

    by_cls = _require_mapping(raw.get("by_source_class"), "inflow_taxonomy.by_source_class")
    full_exit_cls = _require_mapping(
        by_cls.get("minipool_full_exit"), "inflow_taxonomy.by_source_class.minipool_full_exit"
    )
    class_events_count = _strict_int(
        full_exit_cls.get("events_count"), "minipool_full_exit.events_count", low=0
    )
    class_total_eth_wei = _decimal_int(
        full_exit_cls.get("total_eth_wei"), "minipool_full_exit.total_eth_wei", low=0
    )
    if class_events_count == 0 or class_total_eth_wei == 0:
        raise ValueError("inflow_taxonomy contains zero minipool_full_exit events")
    if class_events_count > DEFAULT_MAX_EXIT_EVENTS:
        raise ValueError(
            f"inflow_taxonomy minipool_full_exit count {class_events_count} exceeds limit "
            f"{DEFAULT_MAX_EXIT_EVENTS}"
        )

    raw_senders = raw.get("top_senders")
    if not isinstance(raw_senders, list):
        raise TypeError("inflow_taxonomy.top_senders must be a list")

    events: list[WhaleExitEvent] = []
    seen_addrs: set[str] = set()
    extracted_eth_sum = 0
    extracted_events_count = 0

    for idx, item in enumerate(raw_senders):
        row = _require_mapping(item, f"inflow_taxonomy.top_senders[{idx}]")
        if row.get("source_class") != "minipool_full_exit":
            continue
        addr = row.get("address")
        if type(addr) is not str or _LOWER_ADDR_RE.fullmatch(addr) is None:
            raise ValueError(f"top_senders[{idx}].address must be a lowercase 0x address")
        if addr in seen_addrs:
            raise ValueError(f"duplicate sender address {addr} in top_senders")
        seen_addrs.add(addr)

        ev_cnt = _strict_int(row.get("events_count"), f"top_senders[{idx}].events_count", low=1)
        total_eth = _decimal_int(
            row.get("total_eth_wei"),
            f"top_senders[{idx}].total_eth_wei",
            low=REWARDS_SWEEP_MAX_ETH_WEI,
            high=UINT256_MAX,
        )
        max_eth = _decimal_int(
            row.get("max_event_eth_wei"),
            f"top_senders[{idx}].max_event_eth_wei",
            low=REWARDS_SWEEP_MAX_ETH_WEI,
            high=total_eth,
        )
        bundled_cnt = _strict_int(
            row.get("same_tx_burn_bundled_count"),
            f"top_senders[{idx}].same_tx_burn_bundled_count",
            low=0,
            high=ev_cnt,
        )
        # If a minipool only emitted its single full exit (ev_cnt == 1), total_eth == max_eth.
        # If it also emitted smaller prior sweeps, model the full-exit deposit via max_eth.
        exit_eth = total_eth if ev_cnt == 1 else max_eth
        if ev_cnt == 1 and total_eth != max_eth:
            raise ValueError(
                f"top_senders[{idx}] events_count == 1 requires total_eth_wei == max_event_eth_wei"
            )
        extracted_eth_sum += exit_eth
        extracted_events_count += 1
        events.append(
            WhaleExitEvent(
                event_id=f"full_exit_{extracted_events_count:03d}_{addr[2:10]}",
                source_class="minipool_full_exit",
                sender_address=addr,
                deposit_eth_wei=exit_eth,
                events_count=1,
                same_tx_burn_bundled_count=min(bundled_cnt, 1),
                source_provenance="taxonomy_top_sender",
            )
        )

    if extracted_events_count > class_events_count:
        raise ValueError(
            f"extracted {extracted_events_count} minipool_full_exit senders exceeding "
            f"class events_count {class_events_count}"
        )
    if extracted_eth_sum > class_total_eth_wei:
        raise ValueError(
            f"extracted minipool_full_exit ETH ({extracted_eth_sum}) exceeds "
            f"class total_eth_wei ({class_total_eth_wei})"
        )

    residual_count = class_events_count - extracted_events_count
    residual_eth = class_total_eth_wei - extracted_eth_sum
    if residual_count == 0 and residual_eth != 0:
        raise ValueError(
            "all minipool_full_exit events appeared in top_senders but ETH sum disagrees with class"
        )
    if residual_count > 0:
        if residual_eth < residual_count:
            raise ValueError("insufficient residual ETH for remaining minipool_full_exit events")
        base_share = residual_eth // residual_count
        remainder = residual_eth % residual_count
        for jdx in range(residual_count):
            share_wei = base_share + (1 if jdx < remainder else 0)
            events.append(
                WhaleExitEvent(
                    event_id=f"full_exit_residual_{jdx + 1:03d}",
                    source_class="minipool_full_exit",
                    sender_address=None,
                    deposit_eth_wei=share_wei,
                    events_count=1,
                    same_tx_burn_bundled_count=0,
                    source_provenance="taxonomy_class_residual_synthetic",
                )
            )

    return ParsedInflowTaxonomy(
        events=tuple(events),
        report_sha256=report_sha,
        from_block=from_block,
        to_block=to_block,
        to_block_hash=to_block_hash,
        class_events_count=class_events_count,
        class_total_eth_wei=class_total_eth_wei,
        top_sender_events_extracted=extracted_events_count,
        residual_synthetic_events_added=residual_count,
        exact_full_exit_coverage=(residual_count == 0),
    )


def build_explicit_exit_events(deposits_eth_wei: Sequence[int]) -> tuple[WhaleExitEvent, ...]:
    """Validate an explicit sequence of exit collateral deposits (wei) into ``WhaleExitEvent``s."""
    if not deposits_eth_wei:
        raise ValueError("deposits_eth_wei must be non-empty")
    if len(deposits_eth_wei) > DEFAULT_MAX_EXIT_EVENTS:
        raise ValueError(f"deposits_eth_wei exceeds limit ({DEFAULT_MAX_EXIT_EVENTS})")
    events: list[WhaleExitEvent] = []
    for idx, amount in enumerate(deposits_eth_wei):
        wei = _strict_int(amount, f"deposits_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        events.append(
            WhaleExitEvent(
                event_id=f"explicit_exit_{idx + 1:03d}",
                source_class="explicit_exit_deposit",
                sender_address=None,
                deposit_eth_wei=wei,
                events_count=1,
                same_tx_burn_bundled_count=0,
                source_provenance="explicit_cli",
            )
        )
    return tuple(events)


@dataclass(frozen=True, slots=True)
class CalibratedGasProfile:
    """Calibrated Osaka 0d gas parameters extracted from a sealed PBS drill report."""

    report_sha256: str
    hardfork: str
    fork_block_number: int
    inventory_0d_gas: int | None
    ekubo_0d_gas: int | None
    wsteth_0d_gas: int | None
    source_section: str


def _extract_benchmark_zero_d_gas(section: object, label: str) -> int | None:
    if section is None:
        return None
    mapping = _require_mapping(section, label)
    if mapping.get("benchmarked") is not True:
        return None
    if mapping.get("passed") is not True:
        raise ValueError(f"{label}.passed must be True when benchmarked")
    return _strict_int(mapping.get("zero_d_gas"), f"{label}.zero_d_gas", low=MIN_TX_GAS)


def parse_pbs_drill_gas_profile(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> CalibratedGasProfile:
    """Fail-closed verify ``oasis.reth-dynamic-pbs-drill.v1`` and extract 0d Osaka gas."""
    raw = _require_mapping(doc, "pbs_drill")
    if _contains_float(raw):
        raise ValueError("pbs_drill contains floats")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    if raw.get("schema") != PBS_DRILL_SCHEMA:
        raise ValueError(f"pbs_drill.schema must be {PBS_DRILL_SCHEMA!r}")
    _require_authority_locked(raw, "pbs_drill")

    report_sha = _require_sha256(raw.get("report_sha256"), "pbs_drill.report_sha256")
    if verify_report_sha256:
        body = {k: v for k, v in raw.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != report_sha:
            raise ValueError("pbs_drill.report_sha256 does not match canonical content")

    if raw.get("all_scenarios_passed") is not True or raw.get("all_invariants_passed") is not True:
        raise ValueError("refusing PBS drill report whose scenarios or invariants did not pass")

    fork_prov = _require_mapping(raw.get("fork_provenance"), "pbs_drill.fork_provenance")
    hardfork = fork_prov.get("hardfork")
    if type(hardfork) is not str or not hardfork:
        raise ValueError("pbs_drill.fork_provenance.hardfork must be a non-empty string")
    fork_block = _strict_int(
        fork_prov.get("state_block_number"), "pbs_drill.fork_provenance.state_block_number", low=0
    )

    inv_gas: int | None = None
    ekubo_gas: int | None = None
    wsteth_gas: int | None = None
    source_section = "summary"

    bench = raw.get("minipool_gas_benchmark")
    if bench is not None:
        bench_map = _require_mapping(bench, "pbs_drill.minipool_gas_benchmark")
        if bench_map.get("enabled") is True:
            if bench_map.get("passed") is not True:
                raise ValueError("pbs_drill.minipool_gas_benchmark.passed must be True")
            inv_gas = _extract_benchmark_zero_d_gas(
                bench_map.get("inventory"), "pbs_drill.minipool_gas_benchmark.inventory"
            )
            ekubo_gas = _extract_benchmark_zero_d_gas(
                bench_map.get("atomic_ekubo"), "pbs_drill.minipool_gas_benchmark.atomic_ekubo"
            )
            wsteth_gas = _extract_benchmark_zero_d_gas(
                bench_map.get("atomic_wsteth_two_hop"),
                "pbs_drill.minipool_gas_benchmark.atomic_wsteth_two_hop",
            )
            if any(g is not None for g in (inv_gas, ekubo_gas, wsteth_gas)):
                source_section = "minipool_gas_benchmark"

    summary = _require_mapping(raw.get("summary"), "pbs_drill.summary")
    if inv_gas is None and summary.get("executed_inventory_gas_used") is not None:
        inv_gas = _strict_int(
            summary.get("executed_inventory_gas_used"),
            "pbs_drill.summary.executed_inventory_gas_used",
            low=MIN_TX_GAS,
        )
    exec_atomic = summary.get("executed_atomic_gas_used")
    if exec_atomic is not None:
        atomic_map = _require_mapping(exec_atomic, "pbs_drill.summary.executed_atomic_gas_used")
        if ekubo_gas is None and atomic_map.get("atomic_ekubo") is not None:
            ekubo_gas = _strict_int(
                atomic_map.get("atomic_ekubo"),
                "pbs_drill.summary.executed_atomic_gas_used.atomic_ekubo",
                low=MIN_TX_GAS,
            )
        if wsteth_gas is None and atomic_map.get("atomic_wsteth_two_hop") is not None:
            wsteth_gas = _strict_int(
                atomic_map.get("atomic_wsteth_two_hop"),
                "pbs_drill.summary.executed_atomic_gas_used.atomic_wsteth_two_hop",
                low=MIN_TX_GAS,
            )

    if inv_gas is None and ekubo_gas is None and wsteth_gas is None:
        raise ValueError("pbs_drill contains no verified 0d gas measurements")

    return CalibratedGasProfile(
        report_sha256=report_sha,
        hardfork=hardfork,
        fork_block_number=fork_block,
        inventory_0d_gas=inv_gas,
        ekubo_0d_gas=ekubo_gas,
        wsteth_0d_gas=wsteth_gas,
        source_section=source_section,
    )


@dataclass(frozen=True, slots=True)
class WstethQuotePoint:
    """One verified exact-output ETH -> wstETH -> rETH two-hop quote."""

    reth_out_wei: int
    eth_in_wei: int
    wsteth_intermediate_wei: int | None
    leg2_venue: str


@dataclass(frozen=True, slots=True)
class WstethTwoHopQuoteOracle:
    """Deterministic zero-interpolation oracle over verified wstETH two-hop quotes/curves."""

    source_schema: str
    source_sha256: str
    exact_points: Mapping[int, WstethQuotePoint]
    leg1_curve: Mapping[str, Any] | None
    leg2_curves: Mapping[str, Mapping[str, Any]] | None
    curve_bounds_by_pool: Mapping[str, tuple[int, int]]

    def quote_exact_out(self, reth_out_wei: int) -> WstethQuotePoint | None:
        """Return exact verified two-hop quote at ``reth_out_wei``, or ``None`` if out of domain."""
        size = _strict_int(reth_out_wei, "reth_out_wei", low=1)
        best: WstethQuotePoint | None = self.exact_points.get(size)
        if self.leg1_curve is None or self.leg2_curves is None:
            return best
        for pool_id in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            bounds = self.curve_bounds_by_pool.get(pool_id)
            if bounds is None:
                continue
            lower, upper = bounds
            if not (lower < size <= upper):
                continue
            leg2_curve = self.leg2_curves[pool_id]
            try:
                wsteth_in, eth_in = evaluate_frozen_two_hop_curve(
                    pool_id, self.leg1_curve, leg2_curve, size
                )
            except ValueError:
                continue
            cand = WstethQuotePoint(
                reth_out_wei=size,
                eth_in_wei=eth_in,
                wsteth_intermediate_wei=wsteth_in,
                leg2_venue=_V4_VENUE_BY_POOL_ID[pool_id],
            )
            if best is None or (cand.eth_in_wei, cand.leg2_venue) < (
                best.eth_in_wei,
                best.leg2_venue,
            ):
                best = cand
        return best

    def candidate_sizes_up_to(
        self, max_reth_wei: int, extra_sizes: Sequence[int] = ()
    ) -> tuple[int, ...]:
        """Return strictly increasing verified candidate sizes ``<= max_reth_wei``."""
        sizes: set[int] = {s for s in self.exact_points if 0 < s <= max_reth_wei}
        if self.leg1_curve is not None and self.leg2_curves is not None:
            for lower, upper in self.curve_bounds_by_pool.values():
                if 0 < upper <= max_reth_wei:
                    sizes.add(upper)
                if lower < max_reth_wei <= upper:
                    sizes.add(max_reth_wei)
                for candidate in extra_sizes:
                    if 0 < candidate <= max_reth_wei and lower < candidate <= upper:
                        sizes.add(candidate)
        return tuple(sorted(sizes))


def seal_wsteth_quote_table(
    quotes: Sequence[Mapping[str, Any]],
    *,
    source_label: str = "explicit_quote_table",
) -> dict[str, Any]:
    """Construct and SHA-256-seal a verified ``oasis.reth-wsteth-quote-table.v1`` artifact."""
    if not quotes:
        raise ValueError("quotes must be non-empty")
    if type(source_label) is not str or not source_label:
        raise ValueError("source_label must be a non-empty string")
    normalized: list[dict[str, Any]] = []
    prev_out = 0
    prev_eth = 0
    for idx, raw in enumerate(quotes):
        row = _require_mapping(raw, f"quotes[{idx}]")
        if _contains_float(row):
            raise ValueError(f"quotes[{idx}] contains float")
        reth_out = _decimal_int(row.get("reth_out_wei"), f"quotes[{idx}].reth_out_wei", low=1)
        eth_in = _decimal_int(row.get("eth_in_wei"), f"quotes[{idx}].eth_in_wei", low=1)
        raw_wsteth = row.get("wsteth_intermediate_wei")
        wsteth_in = (
            None
            if raw_wsteth is None
            else _decimal_int(raw_wsteth, f"quotes[{idx}].wsteth_intermediate_wei", low=1)
        )
        venue = row.get("leg2_venue", UNIV4_WSTETH_RETH_PRIMARY_VENUE)
        if type(venue) is not str or not venue:
            raise ValueError(f"quotes[{idx}].leg2_venue must be a non-empty string")
        if reth_out <= prev_out:
            raise ValueError("quotes must have strictly increasing reth_out_wei")
        if eth_in < prev_eth:
            raise ValueError("quotes must have monotonically non-decreasing eth_in_wei")
        prev_out = reth_out
        prev_eth = eth_in
        entry: dict[str, Any] = {
            "reth_out_wei": str(reth_out),
            "eth_in_wei": str(eth_in),
            "wsteth_intermediate_wei": None if wsteth_in is None else str(wsteth_in),
            "leg2_venue": venue,
        }
        normalized.append(entry)
    body: dict[str, Any] = {
        "schema": WSTETH_QUOTE_TABLE_SCHEMA,
        "source_label": source_label,
        "eth_in_unit": ETH_IN_UNIT,
        "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
        "reth_amount_unit": RETH_AMOUNT_UNIT,
        "quotes": normalized,
        **_authority_flags(),
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _parse_sealed_wsteth_ladder(
    ladder: Mapping[str, Any],
    *,
    source_schema: str,
    source_sha256: str,
) -> WstethTwoHopQuoteOracle:
    if _contains_float(ladder):
        raise ValueError("wsteth ladder contains floats")
    if ladder.get("schema") != WSTETH_TWO_HOP_LADDER_SCHEMA:
        raise ValueError(f"wsteth ladder.schema must be {WSTETH_TWO_HOP_LADDER_SCHEMA!r}")
    _require_authority_locked(ladder, "wsteth_ladder")
    if (
        ladder.get("eth_in_unit") != ETH_IN_UNIT
        or ladder.get("wsteth_intermediate_unit") != WSTETH_AMOUNT_UNIT
        or ladder.get("reth_out_unit") != RETH_AMOUNT_UNIT
        or ladder.get("leg1_pool_id") != EKUBO_ETH_WSTETH_POOL_ID
        or ladder.get("leg2_pool_ids") != list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS)
    ):
        raise ValueError("wsteth ladder carries invalid unit tags or pool identities")

    digest = _require_sha256(ladder.get("ladder_sha256"), "wsteth_ladder.ladder_sha256")
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        raise ValueError("wsteth ladder_sha256 does not match canonical ladder body")

    levels = ladder.get("levels")
    if not isinstance(levels, list) or not 2 <= len(levels) <= 32:
        raise ValueError("wsteth ladder levels must be a list of length 2..32")
    sizes: list[int] = []
    exact_points: dict[int, WstethQuotePoint] = {}
    for idx, raw_level in enumerate(levels):
        level = _require_mapping(raw_level, f"wsteth_ladder.levels[{idx}]")
        size = _decimal_int(level.get("reth_out_wei"), f"levels[{idx}].reth_out_wei", low=1)
        sizes.append(size)
        quotes = level.get("quotes")
        if not isinstance(quotes, list) or len(quotes) != len(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS):
            raise ValueError(f"levels[{idx}].quotes malformed")
        best_pt: WstethQuotePoint | None = None
        for jdx, raw_q in enumerate(quotes):
            q = _require_mapping(raw_q, f"levels[{idx}].quotes[{jdx}]")
            if q.get("status") != "quoted":
                continue
            eth_in = _decimal_int(
                q.get("eth_in_wei"), f"levels[{idx}].quotes[{jdx}].eth_in_wei", low=1
            )
            wsteth_in = _decimal_int(
                q.get("wsteth_intermediate_wei"),
                f"levels[{idx}].quotes[{jdx}].wsteth_intermediate_wei",
                low=1,
            )
            venue = q.get("leg2_venue")
            if type(venue) is not str or not venue:
                raise ValueError(f"levels[{idx}].quotes[{jdx}].leg2_venue invalid")
            cand = WstethQuotePoint(
                reth_out_wei=size,
                eth_in_wei=eth_in,
                wsteth_intermediate_wei=wsteth_in,
                leg2_venue=venue,
            )
            if best_pt is None or (cand.eth_in_wei, cand.leg2_venue) < (
                best_pt.eth_in_wei,
                best_pt.leg2_venue,
            ):
                best_pt = cand
        if best_pt is not None:
            exact_points[size] = best_pt

    if sorted(set(sizes)) != sizes:
        raise ValueError("wsteth ladder levels must be strictly increasing")
    probe = _decimal_int(ladder.get("probe_size_reth_wei"), "wsteth_ladder.probe_size_reth_wei")
    max_ticks = _strict_int(
        ladder.get("max_ticks_per_pool"),
        "wsteth_ladder.max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    expected_plan = wsteth_two_hop_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)
    if ladder.get("plan_sha256") != expected_plan["plan_sha256"]:
        raise ValueError("wsteth ladder plan_sha256 mismatch")

    leg1_curve = ladder.get("leg1_curve")
    leg2_curves_raw = _require_mapping(ladder.get("leg2_curves"), "wsteth_ladder.leg2_curves")
    if set(leg2_curves_raw) != set(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS):
        raise ValueError("wsteth ladder leg2_curves must match canonical UniV4 pool IDs")

    leg1_map: Mapping[str, Any] | None = (
        None if leg1_curve is None else _require_mapping(leg1_curve, "wsteth_ladder.leg1_curve")
    )
    leg2_maps: dict[str, Mapping[str, Any]] = {}
    curve_bounds: dict[str, tuple[int, int]] = {}
    if leg1_map is not None:
        for pool_id in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            raw_c = leg2_curves_raw[pool_id]
            if raw_c is None:
                continue
            c_map = _require_mapping(raw_c, f"wsteth_ladder.leg2_curves[{pool_id}]")
            lower = _decimal_int(c_map.get("lower_reth_wei"), "leg2_curve.lower_reth_wei", low=1)
            upper = _decimal_int(
                c_map.get("upper_reth_wei"), "leg2_curve.upper_reth_wei", low=lower
            )
            depth_limit = c_map.get("two_hop_depth_limit")
            if depth_limit is not None:
                dl_map = _require_mapping(depth_limit, "leg2_curve.two_hop_depth_limit")
                upper = _decimal_int(dl_map.get("reth_out_wei"), "depth_limit.reth_out_wei", low=1)
            # Probe upper boundary once via evaluate_frozen_two_hop_curve to verify curve integrity.
            if upper > lower:
                evaluate_frozen_two_hop_curve(pool_id, leg1_map, c_map, upper)
                leg2_maps[pool_id] = c_map
                curve_bounds[pool_id] = (lower, upper)

    if not exact_points and not curve_bounds:
        raise ValueError("wsteth ladder carries no quoted levels or valid curves")

    return WstethTwoHopQuoteOracle(
        source_schema=source_schema,
        source_sha256=source_sha256,
        exact_points=exact_points,
        leg1_curve=leg1_map if leg2_maps else None,
        leg2_curves=leg2_maps or None,
        curve_bounds_by_pool=curve_bounds,
    )


def parse_wsteth_two_hop_quotes(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> WstethTwoHopQuoteOracle:
    """Fail-closed verify a wstETH two-hop quote artifact (shadow report, ladder, or table)."""
    raw = _require_mapping(doc, "wsteth_quotes")
    if _contains_float(raw):
        raise ValueError("wsteth_quotes contains floats")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    schema = raw.get("schema")

    if schema == WSTETH_QUOTE_TABLE_SCHEMA:
        _require_authority_locked(raw, "wsteth_quote_table")
        digest = _require_sha256(raw.get("report_sha256"), "wsteth_quote_table.report_sha256")
        if verify_report_sha256:
            body = {k: v for k, v in raw.items() if k != "report_sha256"}
            if sha256_hex(canonical_json(body)) != digest:
                raise ValueError("wsteth_quote_table.report_sha256 mismatch")
        if (
            raw.get("eth_in_unit") != ETH_IN_UNIT
            or raw.get("wsteth_amount_unit") != WSTETH_AMOUNT_UNIT
            or raw.get("reth_amount_unit") != RETH_AMOUNT_UNIT
        ):
            raise ValueError("wsteth_quote_table carries invalid unit tags")
        raw_quotes = raw.get("quotes")
        if not isinstance(raw_quotes, list) or not raw_quotes:
            raise ValueError("wsteth_quote_table.quotes must be a non-empty list")
        exact_points: dict[int, WstethQuotePoint] = {}
        prev_out = 0
        prev_eth = 0
        for idx, item in enumerate(raw_quotes):
            q = _require_mapping(item, f"wsteth_quote_table.quotes[{idx}]")
            reth_out = _decimal_int(q.get("reth_out_wei"), f"quotes[{idx}].reth_out_wei", low=1)
            eth_in = _decimal_int(q.get("eth_in_wei"), f"quotes[{idx}].eth_in_wei", low=1)
            raw_w = q.get("wsteth_intermediate_wei")
            wsteth_in = (
                None
                if raw_w is None
                else _decimal_int(raw_w, f"quotes[{idx}].wsteth_intermediate_wei", low=1)
            )
            venue = q.get("leg2_venue")
            if type(venue) is not str or not venue:
                raise ValueError(f"quotes[{idx}].leg2_venue must be a non-empty string")
            if reth_out <= prev_out:
                raise ValueError("wsteth_quote_table quotes must have strictly increasing sizes")
            if eth_in < prev_eth:
                raise ValueError("wsteth_quote_table eth_in_wei must be non-decreasing")
            prev_out = reth_out
            prev_eth = eth_in
            exact_points[reth_out] = WstethQuotePoint(
                reth_out_wei=reth_out,
                eth_in_wei=eth_in,
                wsteth_intermediate_wei=wsteth_in,
                leg2_venue=venue,
            )
        return WstethTwoHopQuoteOracle(
            source_schema=WSTETH_QUOTE_TABLE_SCHEMA,
            source_sha256=digest,
            exact_points=exact_points,
            leg1_curve=None,
            leg2_curves=None,
            curve_bounds_by_pool={},
        )

    if schema == WSTETH_TWO_HOP_LADDER_SCHEMA:
        digest = _require_sha256(raw.get("ladder_sha256"), "wsteth_ladder.ladder_sha256")
        return _parse_sealed_wsteth_ladder(
            raw, source_schema=WSTETH_TWO_HOP_LADDER_SCHEMA, source_sha256=digest
        )

    if schema == WSTETH_FORWARD_SHADOW_SCHEMA:
        _require_authority_locked(raw, "wsteth_forward_shadow")
        if _strict_int(raw.get("chain_id"), "wsteth_forward_shadow.chain_id") != MAINNET_CHAIN_ID:
            raise ValueError("wsteth_forward_shadow.chain_id must be 1")
        if raw.get("fault") is not None:
            raise ValueError("refusing wsteth_forward_shadow report carrying a fault")
        digest = _require_sha256(raw.get("report_sha256"), "wsteth_forward_shadow.report_sha256")
        if verify_report_sha256:
            body = {k: v for k, v in raw.items() if k != "report_sha256"}
            if sha256_hex(canonical_json(body)) != digest:
                raise ValueError("wsteth_forward_shadow.report_sha256 mismatch")
        blocks = raw.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("wsteth_forward_shadow.blocks must be a non-empty list")
        latest_block = _require_mapping(blocks[-1], "wsteth_forward_shadow.blocks[-1]")
        ladder = _require_mapping(
            latest_block.get("ladder"), "wsteth_forward_shadow.blocks[-1].ladder"
        )
        return _parse_sealed_wsteth_ladder(
            ladder, source_schema=WSTETH_FORWARD_SHADOW_SCHEMA, source_sha256=digest
        )

    raise ValueError(
        f"unsupported wsteth_quotes schema {schema!r}; expected one of "
        f"{WSTETH_FORWARD_SHADOW_SCHEMA!r}, {WSTETH_TWO_HOP_LADDER_SCHEMA!r}, "
        f"or {WSTETH_QUOTE_TABLE_SCHEMA!r}"
    )


# ---------------------------------------------------------------------------
# Gas schedule & memoized CL routing engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GasSchedule0d:
    """Calibrated Wave 47 Osaka 0d gas schedule across all 5 execution strategies."""

    inventory_0d_gas: int = DEFAULT_INVENTORY_0D_GAS
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS
    direct_v3v4_0d_gas: int = DEFAULT_DIRECT_V3V4_0D_GAS
    incremental_leg_gas: int = DEFAULT_INCREMENTAL_LEG_GAS
    wsteth_0d_gas: int = DEFAULT_WSTETH_0D_GAS

    def __post_init__(self) -> None:
        _strict_int(self.inventory_0d_gas, "inventory_0d_gas", low=MIN_TX_GAS)
        _strict_int(self.ekubo_0d_gas, "ekubo_0d_gas", low=MIN_TX_GAS)
        _strict_int(self.direct_v3v4_0d_gas, "direct_v3v4_0d_gas", low=MIN_TX_GAS)
        _strict_int(self.incremental_leg_gas, "incremental_leg_gas", low=0)
        _strict_int(self.wsteth_0d_gas, "wsteth_0d_gas", low=MIN_TX_GAS)

    def route_gas(self) -> SplitRouteGas:
        return SplitRouteGas(
            single=self.direct_v3v4_0d_gas,
            ekubo_single=self.ekubo_0d_gas,
            dual=self.direct_v3v4_0d_gas + self.incremental_leg_gas,
            tri=self.direct_v3v4_0d_gas + 2 * self.incremental_leg_gas,
        )

    def to_dict(self) -> dict[str, int]:
        rg = self.route_gas()
        return {
            "inventory_0d_gas": self.inventory_0d_gas,
            "ekubo_0d_gas": self.ekubo_0d_gas,
            "direct_v3v4_0d_gas": self.direct_v3v4_0d_gas,
            "incremental_leg_gas": self.incremental_leg_gas,
            "dual_split_0d_gas": rg.dual,
            "tri_split_0d_gas": rg.tri,
            "wsteth_0d_gas": self.wsteth_0d_gas,
        }


class _ClRouteCache:
    """Memoizes ``build_multivenue_split_ladder`` using base-fee-invariant Pareto leg caching.

    Because ``route_gas.units(k)`` is identical for every 2-leg split (``dual``) and every 3-leg
    split (``tri``), the minimum-swap-cost 2-leg and 3-leg splits are invariant to
    ``base_fee_wei``. Solving ``max_legs=2`` and ``max_legs=3`` ONCE at ``base_fee_wei=0`` per
    size and combining with exact per-``base_fee_wei`` 1-leg evaluation (Ekubo vs V3/V4 gas)
    reproduces the exact gas-aware optimum across all base fees with zero approximation error.
    """

    def __init__(
        self,
        book: FrozenOrderbook,
        *,
        exchange_rate_wad: int,
        route_gas: SplitRouteGas,
        max_legs: int,
    ) -> None:
        self._pools = [dict(pool) for pool in book.pools]
        self._deltas = book.tick_deltas_by_venue
        self._exchange_rate_wad = exchange_rate_wad
        self._route_gas = route_gas
        self._max_legs = max_legs
        self._single_cache: dict[tuple[int, int], MultiVenueSplitPlan] = {}
        self._pareto_2_cache: dict[int, MultiVenueSplitPlan] = {}
        self._pareto_3_cache: dict[int, MultiVenueSplitPlan] = {}

    def prefetch_atomic(self, base_fee_wei: int, sizes: Sequence[int]) -> None:
        missing_single = sorted(
            {s for s in sizes if s > 0 and (s, base_fee_wei) not in self._single_cache}
        )
        if missing_single:
            plans = build_multivenue_split_ladder(
                self._pools,
                self._exchange_rate_wad,
                base_fee_wei,
                probe_sizes_reth_wei=missing_single,
                route_gas=self._route_gas,
                max_legs=1,
                tick_deltas_by_venue=self._deltas,
            )
            for size, plan in zip(missing_single, plans, strict=True):
                self._single_cache[(size, base_fee_wei)] = plan

        if self._max_legs >= 2:
            missing_2 = sorted({s for s in sizes if s > 0 and s not in self._pareto_2_cache})
            if missing_2:
                plans_2 = build_multivenue_split_ladder(
                    self._pools,
                    self._exchange_rate_wad,
                    0,
                    probe_sizes_reth_wei=missing_2,
                    incremental_leg_gas=0,
                    route_gas=None,
                    max_legs=2,
                    tick_deltas_by_venue=self._deltas,
                )
                for size, plan in zip(missing_2, plans_2, strict=True):
                    self._pareto_2_cache[size] = plan

        if self._max_legs >= 3:
            missing_3 = sorted({s for s in sizes if s > 0 and s not in self._pareto_3_cache})
            if missing_3:
                plans_3 = build_multivenue_split_ladder(
                    self._pools,
                    self._exchange_rate_wad,
                    0,
                    probe_sizes_reth_wei=missing_3,
                    incremental_leg_gas=0,
                    route_gas=None,
                    max_legs=3,
                    tick_deltas_by_venue=self._deltas,
                )
                for size, plan in zip(missing_3, plans_3, strict=True):
                    self._pareto_3_cache[size] = plan

    def prefetch_pure_swap(self, sizes: Sequence[int]) -> None:
        if self._max_legs == 1:
            self.prefetch_atomic(0, sizes)
            return
        target = self._pareto_3_cache if self._max_legs >= 3 else self._pareto_2_cache
        missing = sorted({s for s in sizes if s > 0 and s not in target})
        if not missing:
            return
        plans = build_multivenue_split_ladder(
            self._pools,
            self._exchange_rate_wad,
            0,
            probe_sizes_reth_wei=missing,
            incremental_leg_gas=0,
            route_gas=None,
            max_legs=self._max_legs,
            tick_deltas_by_venue=self._deltas,
        )
        for size, plan in zip(missing, plans, strict=True):
            target[size] = plan

    def get_single(self, size: int, base_fee_wei: int) -> MultiVenueSplitPlan:
        key = (size, base_fee_wei)
        if key not in self._single_cache:
            self.prefetch_atomic(base_fee_wei, (size,))
        return self._single_cache[key]

    def get_split_best(
        self, size: int, base_fee_wei: int
    ) -> tuple[int, int, int, tuple[str, ...]] | None:
        """Return ``(swap_eth_in_wei, gas_used, legs_used, venues)`` of optimal CL route."""
        self.prefetch_atomic(base_fee_wei, (size,))
        candidates: list[MultiVenueSplitPlan] = [self._single_cache[(size, base_fee_wei)]]
        if self._max_legs >= 2:
            candidates.append(self._pareto_2_cache[size])
        if self._max_legs >= 3:
            candidates.append(self._pareto_3_cache[size])

        best_key: tuple[int, int, tuple[str, ...]] | None = None
        best_val: tuple[int, int, int, tuple[str, ...]] | None = None
        for plan in candidates:
            if not plan.feasible or plan.total_eth_in_wei is None:
                continue
            legs_used = len(plan.legs)
            gas_used = self._route_gas.units(legs_used, plan.legs[0].protocol)
            all_in = plan.total_eth_in_wei + gas_used * base_fee_wei
            venues = tuple(leg.venue for leg in plan.legs)
            rank = (all_in, legs_used, venues)
            if best_key is None or rank < best_key:
                best_key = rank
                best_val = (plan.total_eth_in_wei, gas_used, legs_used, venues)
        return best_val

    def get_pure_swap(self, size: int) -> MultiVenueSplitPlan:
        self.prefetch_pure_swap((size,))
        if self._max_legs >= 3:
            return self._pareto_3_cache[size]
        if self._max_legs == 2:
            return self._pareto_2_cache[size]
        return self._single_cache[(size, 0)]


# ---------------------------------------------------------------------------
# Strategy economics & exact multi-size search
# ---------------------------------------------------------------------------


def _compute_policy_max_bribe_wei(
    *,
    profitable: bool,
    net_profit_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> int:
    if not profitable or net_profit_wei <= 0:
        return 0
    raw_cap = max(0, net_profit_wei - min_net_profit_wei)
    share_cap = (net_profit_wei * bribe_share_bps) // BPS_SCALE
    return min(raw_cap, share_cap)


def _compute_breakeven_base_fee_wei(
    *,
    feasible: bool,
    gross_profit_wei: int,
    gas_used: int,
    min_net_profit_wei: int,
) -> int:
    if not feasible or gas_used <= 0 or gross_profit_wei < min_net_profit_wei:
        return 0
    return (gross_profit_wei - min_net_profit_wei) // gas_used


def _build_strategy_result(
    *,
    strategy: str,
    available: bool,
    feasible: bool,
    optimal_burn_size_reth_wei: int,
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    swap_cost_eth_wei: int,
    gas_used: int,
    base_fee_wei: int,
    legs_used: int,
    venues: Sequence[str],
    bribe_share_bps: int,
    min_net_profit_wei: int,
    reason: str,
    hybrid_extra: tuple[int, int, str] | None = None,
) -> dict[str, Any]:
    if not feasible:
        out: dict[str, Any] = {
            "strategy": strategy,
            "available": available,
            "feasible": False,
            "profitable": False,
            "optimal_burn_size_reth_wei": "0",
            "capacity_utilization_bps": 0,
            "eth_redeemed_wei": "0",
            "swap_cost_eth_wei": "0",
            "gross_profit_wei": "0",
            "gas_used": 0,
            "gas_cost_wei": "0",
            "net_profit_wei": "0",
            "policy_max_bribe_wei": "0",
            "breakeven_base_fee_wei": "0",
            "legs_used": 0,
            "venues": [],
            "reason": reason,
        }
        if hybrid_extra is not None:
            out["inventory_leg_reth_wei"] = "0"
            out["residual_leg_reth_wei"] = "0"
            out["residual_strategy"] = "none"
        return out

    eth_redeemed_wei = (optimal_burn_size_reth_wei * exchange_rate_wad) // WAD
    gross_profit_wei = eth_redeemed_wei - swap_cost_eth_wei
    gas_cost_wei = gas_used * base_fee_wei
    net_profit_wei = gross_profit_wei - gas_cost_wei
    profitable = net_profit_wei >= min_net_profit_wei
    policy_max_bribe_wei = _compute_policy_max_bribe_wei(
        profitable=profitable,
        net_profit_wei=net_profit_wei,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    breakeven_base_fee_wei = _compute_breakeven_base_fee_wei(
        feasible=True,
        gross_profit_wei=gross_profit_wei,
        gas_used=gas_used,
        min_net_profit_wei=min_net_profit_wei,
    )
    util_bps = (optimal_burn_size_reth_wei * BPS_SCALE) // max_burnable_reth_wei
    out = {
        "strategy": strategy,
        "available": available,
        "feasible": True,
        "profitable": profitable,
        "optimal_burn_size_reth_wei": str(optimal_burn_size_reth_wei),
        "capacity_utilization_bps": util_bps,
        "eth_redeemed_wei": str(eth_redeemed_wei),
        "swap_cost_eth_wei": str(swap_cost_eth_wei),
        "gross_profit_wei": str(gross_profit_wei),
        "gas_used": gas_used,
        "gas_cost_wei": str(gas_cost_wei),
        "net_profit_wei": str(net_profit_wei),
        "policy_max_bribe_wei": str(policy_max_bribe_wei),
        "breakeven_base_fee_wei": str(breakeven_base_fee_wei),
        "legs_used": legs_used,
        "venues": list(venues),
        "reason": reason,
    }
    if hybrid_extra is not None:
        inv_leg, res_leg, res_strat = hybrid_extra
        out["inventory_leg_reth_wei"] = str(inv_leg)
        out["residual_leg_reth_wei"] = str(res_leg)
        out["residual_strategy"] = res_strat
    return out


def _build_shared_anchor_grid(
    max_global_burnable_wei: int,
    inventory_caps_reth_wei: Sequence[int],
) -> tuple[int, ...]:
    """Build a deterministic shared size grid up to ``max_global_burnable_wei``."""
    sizes: set[int] = set()
    for anchor in _CANONICAL_RETH_ANCHORS_WEI:
        if 0 < anchor <= max_global_burnable_wei:
            sizes.add(anchor)
    for cap in inventory_caps_reth_wei:
        if 0 < cap <= max_global_burnable_wei:
            sizes.add(cap)
    # Add proportional deciles if the deposit range is smaller or larger than canonical anchors.
    if len(sizes) < 10 or max_global_burnable_wei > _CANONICAL_RETH_ANCHORS_WEI[-1]:
        for k in range(1, 11):
            frac = (k * max_global_burnable_wei) // 10
            if frac > 0:
                sizes.add(frac)
    if max_global_burnable_wei > 0:
        sizes.add(max_global_burnable_wei)
    return tuple(sorted(sizes))


def _event_candidate_sizes(
    max_burnable_reth_wei: int,
    shared_sizes: Sequence[int],
    inventory_caps_reth_wei: Sequence[int],
) -> tuple[int, ...]:
    """Return sorted candidate burn sizes in ``(0, max_burnable_reth_wei]`` for one event."""
    sizes: set[int] = {s for s in shared_sizes if 0 < s <= max_burnable_reth_wei}
    sizes.add(max_burnable_reth_wei)
    for cap in inventory_caps_reth_wei:
        if 0 < cap < max_burnable_reth_wei:
            sizes.add(cap)
            sizes.add(max_burnable_reth_wei - cap)
    if len(sizes) < 6:
        for k in range(1, 11):
            frac = (k * max_burnable_reth_wei) // 10
            if frac > 0:
                sizes.add(frac)
    return tuple(sorted(sizes))


def _refine_cl_peak_sizes(
    cache: _ClRouteCache,
    *,
    base_fee_wei: int,
    exchange_rate_wad: int,
    coarse_sizes: Sequence[int],
    use_split: bool,
) -> tuple[int, ...]:
    """Return local bisection refinement sizes around the coarse CL net-profit peak."""
    if len(coarse_sizes) < 2:
        return ()
    best_idx = -1
    best_net: int | None = None
    for idx, size in enumerate(coarse_sizes):
        if use_split:
            solved = cache.get_split_best(size, base_fee_wei)
            if solved is None:
                continue
            swap_wei, gas_used, _legs, _venues = solved
            all_in = swap_wei + gas_used * base_fee_wei
        else:
            plan = cache.get_single(size, base_fee_wei)
            if not plan.feasible or plan.total_all_in_cost_wei is None:
                continue
            all_in = plan.total_all_in_cost_wei
        eth_red = (size * exchange_rate_wad) // WAD
        net = eth_red - all_in
        if best_net is None or net > best_net:
            best_net = net
            best_idx = idx
    if best_idx < 0:
        return ()
    lo = coarse_sizes[max(0, best_idx - 1)]
    hi = coarse_sizes[min(len(coarse_sizes) - 1, best_idx + 1)]
    if hi - lo <= 1:
        return ()
    refined: set[int] = set()
    for step in (1, 2, 3):
        cand = lo + ((hi - lo) * step) // 4
        if lo < cand < hi:
            refined.add(cand)
    return tuple(sorted(refined))


def _evaluate_cl_atomic_strategy(
    *,
    strategy: str,
    candidate_sizes: Sequence[int],
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    cache: _ClRouteCache,
    route_gas: SplitRouteGas,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> dict[str, Any]:
    use_split = strategy == STRATEGY_MULTIVENUE_CL_SPLIT
    best_key: tuple[int, int, int, tuple[str, ...]] | None = None
    best_payload: tuple[int, int, int, int, tuple[str, ...], str] | None = None

    for size in candidate_sizes:
        if use_split:
            solved = cache.get_split_best(size, base_fee_wei)
            if solved is None:
                continue
            swap_wei, gas_used, legs_used, venues = solved
        else:
            plan = cache.get_single(size, base_fee_wei)
            if not plan.feasible or plan.total_eth_in_wei is None:
                continue
            swap_wei = plan.total_eth_in_wei
            legs_used = len(plan.legs)
            gas_used = route_gas.units(legs_used, plan.legs[0].protocol)
            venues = tuple(leg.venue for leg in plan.legs)
        eth_redeemed = (size * exchange_rate_wad) // WAD
        net = eth_redeemed - swap_wei - gas_used * base_fee_wei
        # Higher net wins; tie-break: higher burn size, lower gas, smaller venue tuple.
        if best_key is None or (
            (net, size, -gas_used) > (best_key[0], best_key[1], best_key[2])
            or (
                (net, size, -gas_used) == (best_key[0], best_key[1], best_key[2])
                and venues < best_key[3]
            )
        ):
            best_key = (net, size, -gas_used, venues)
            reason = (
                "profitable_multivenue_split"
                if (use_split and legs_used > 1 and net >= min_net_profit_wei)
                else (
                    "profitable_single_direct"
                    if net >= min_net_profit_wei
                    else "unprofitable_after_gas_or_impact"
                )
            )
            best_payload = (size, swap_wei, gas_used, legs_used, venues, reason)

    if best_payload is None:
        return _build_strategy_result(
            strategy=strategy,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="no_feasible_cl_depth",
        )

    opt_size, swap_cost, gas_used, legs_used, venues, reason = best_payload
    return _build_strategy_result(
        strategy=strategy,
        available=True,
        feasible=True,
        optimal_burn_size_reth_wei=opt_size,
        max_burnable_reth_wei=max_burnable_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        swap_cost_eth_wei=swap_cost,
        gas_used=gas_used,
        base_fee_wei=base_fee_wei,
        legs_used=legs_used,
        venues=venues,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
        reason=reason,
    )


def _evaluate_wsteth_strategy(
    *,
    wsteth_oracle: WstethTwoHopQuoteOracle | None,
    candidate_sizes: Sequence[int],
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    wsteth_0d_gas: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> dict[str, Any]:
    if wsteth_oracle is None:
        return _build_strategy_result(
            strategy=STRATEGY_WSTETH_TWO_HOP_ATOMIC,
            available=False,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="wsteth_quotes_not_provided",
        )

    eval_sizes = wsteth_oracle.candidate_sizes_up_to(max_burnable_reth_wei, candidate_sizes)
    best_tuple: tuple[int, int, str, int] | None = None
    for size in eval_sizes:
        pt = wsteth_oracle.quote_exact_out(size)
        if pt is None:
            continue
        eth_red = (size * exchange_rate_wad) // WAD
        net = eth_red - pt.eth_in_wei - wsteth_0d_gas * base_fee_wei
        if best_tuple is None or (
            (net, size) > (best_tuple[0], best_tuple[1])
            or ((net, size) == (best_tuple[0], best_tuple[1]) and pt.leg2_venue < best_tuple[2])
        ):
            best_tuple = (net, size, pt.leg2_venue, pt.eth_in_wei)

    if best_tuple is None:
        return _build_strategy_result(
            strategy=STRATEGY_WSTETH_TWO_HOP_ATOMIC,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="no_verified_wsteth_quote_in_capacity",
        )

    net, opt_size, leg2_venue, eth_in = best_tuple
    reason = (
        "profitable_wsteth_two_hop"
        if net >= min_net_profit_wei
        else "unprofitable_after_gas_or_impact"
    )
    return _build_strategy_result(
        strategy=STRATEGY_WSTETH_TWO_HOP_ATOMIC,
        available=True,
        feasible=True,
        optimal_burn_size_reth_wei=opt_size,
        max_burnable_reth_wei=max_burnable_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        swap_cost_eth_wei=eth_in,
        gas_used=wsteth_0d_gas,
        base_fee_wei=base_fee_wei,
        legs_used=2,
        venues=(EKUBO_ETH_WSTETH_VENUE, leg2_venue),
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
        reason=reason,
    )


def _inventory_refill_cost_wei(
    base_swap_eth_wei: int,
    inventory_refill_cost_bps: int,
) -> int:
    if inventory_refill_cost_bps == 0:
        return base_swap_eth_wei
    return base_swap_eth_wei + _ceil_div(base_swap_eth_wei * inventory_refill_cost_bps, BPS_SCALE)


def _evaluate_light_inventory_strategy(
    *,
    inventory_cap_reth_wei: int,
    candidate_sizes: Sequence[int],
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_0d_gas: int,
    inventory_refill_cost_bps: int,
    cache: _ClRouteCache,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> dict[str, Any]:
    inv_upper = min(inventory_cap_reth_wei, max_burnable_reth_wei)
    if inv_upper <= 0:
        return _build_strategy_result(
            strategy=STRATEGY_LIGHT_INVENTORY_0D,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="zero_inventory_cap",
        )

    inv_sizes = sorted({*(s for s in candidate_sizes if 0 < s <= inv_upper), inv_upper})
    cache.prefetch_pure_swap(inv_sizes)

    best: tuple[int, int, int, tuple[str, ...]] | None = None
    for size in inv_sizes:
        refill_plan = cache.get_pure_swap(size)
        if not refill_plan.feasible or refill_plan.total_eth_in_wei is None:
            continue
        swap_cost = _inventory_refill_cost_wei(
            refill_plan.total_eth_in_wei, inventory_refill_cost_bps
        )
        eth_red = (size * exchange_rate_wad) // WAD
        net = eth_red - swap_cost - inventory_0d_gas * base_fee_wei
        venues = tuple(leg.venue for leg in refill_plan.legs)
        if best is None or (net, size) > (best[0], best[1]):
            best = (net, size, swap_cost, venues)

    if best is None:
        return _build_strategy_result(
            strategy=STRATEGY_LIGHT_INVENTORY_0D,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="no_feasible_cl_refill_depth",
        )

    net, opt_size, swap_cost, refill_venues = best
    reason = (
        "profitable_light_inventory_0d"
        if net >= min_net_profit_wei
        else "unprofitable_after_gas_or_refill"
    )
    return _build_strategy_result(
        strategy=STRATEGY_LIGHT_INVENTORY_0D,
        available=True,
        feasible=True,
        optimal_burn_size_reth_wei=opt_size,
        max_burnable_reth_wei=max_burnable_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        swap_cost_eth_wei=swap_cost,
        gas_used=inventory_0d_gas,
        base_fee_wei=base_fee_wei,
        legs_used=1,
        venues=("light_inventory_0d", *refill_venues),
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
        reason=reason,
    )


def _evaluate_hybrid_strategy(
    *,
    inventory_cap_reth_wei: int,
    shared_sizes: Sequence[int],
    candidate_sizes: Sequence[int],
    cl_split_optimal_size: int,
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    gas: GasSchedule0d,
    route_gas: SplitRouteGas,
    inventory_refill_cost_bps: int,
    cache: _ClRouteCache,
    wsteth_oracle: WstethTwoHopQuoteOracle | None,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> dict[str, Any]:
    """Evaluate strict two-tx 0d hybrid: inventory leg + residual atomic split or wstETH 2-hop.

    Accounting conservation:
    - When the residual leg uses direct CL pools (``multivenue_cl_split``), total direct-CL
      swap cost for ``q_inv + q_res`` is evaluated jointly on the frozen CL book so top-of-book
      CL ticks are NEVER double-counted across legs.
    - When the residual leg uses ``wsteth_two_hop_atomic``, the liquidity pools (Ekubo
      ETH/wstETH + UniV4 wstETH/rETH) are disjoint from direct ETH/rETH CL pools, so Leg 1
      direct-CL refill and Leg 2 two-hop execution do not overlap.
    """
    inv_max = min(inventory_cap_reth_wei, max_burnable_reth_wei - 1)
    if inv_max <= 0 or max_burnable_reth_wei < 2:
        return _build_strategy_result(
            strategy=STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="insufficient_capacity_or_zero_inventory_for_hybrid",
            hybrid_extra=(0, 0, "none"),
        )

    # Compact, cache-friendly deterministic q_inv candidate set up to inv_max.
    inv_candidates_set: set[int] = {inv_max}
    for anchor in (
        WAD,
        5 * WAD,
        10 * WAD,
    ):
        if 0 < anchor < inv_max:
            inv_candidates_set.add(anchor)
    inv_candidates = sorted(inv_candidates_set)

    # Candidate fields: (net, q_total, -total_gas, residual_strategy, q_inv, q_res,
    #                    total_swap_cost, total_gas, total_legs, venues)
    best: tuple[int, int, int, str, int, int, int, int, int, tuple[str, ...]] | None = None

    def _consider(
        *,
        net: int,
        q_inv: int,
        q_res: int,
        residual_strategy: str,
        total_swap_cost: int,
        total_gas: int,
        total_legs: int,
        venues: tuple[str, ...],
    ) -> None:
        nonlocal best
        q_total = q_inv + q_res
        cand_key = (net, q_total, -total_gas)
        if best is None or (
            cand_key > (best[0], best[1], best[2])
            or (cand_key == (best[0], best[1], best[2]) and residual_strategy < best[3])
        ):
            best = (
                net,
                q_total,
                -total_gas,
                residual_strategy,
                q_inv,
                q_res,
                total_swap_cost,
                total_gas,
                total_legs,
                venues,
            )

    # Reuse already-cached shared CL sizes plus exact endpoints (rem_cap & CL split peak).
    cl_res_by_inv: dict[int, tuple[int, ...]] = {}
    cl_res_sizes_needed: set[int] = set()
    cl_joint_sizes_needed: set[int] = set(inv_candidates)
    for q_inv in inv_candidates:
        rem = max_burnable_reth_wei - q_inv
        res_set: set[int] = {
            s for s in shared_sizes if 0 < s <= rem and (q_inv + s) in shared_sizes
        }
        res_set.add(rem)
        if cl_split_optimal_size > q_inv:
            res_set.add(min(rem, cl_split_optimal_size - q_inv))
        ordered_res = tuple(sorted(res_set))
        cl_res_by_inv[q_inv] = ordered_res
        for q_res in ordered_res:
            cl_res_sizes_needed.add(q_res)
            cl_joint_sizes_needed.add(q_inv + q_res)
    cache.prefetch_atomic(base_fee_wei, tuple(cl_res_sizes_needed))
    cache.prefetch_pure_swap(tuple(cl_joint_sizes_needed))

    for q_inv in inv_candidates:
        rem_cap = max_burnable_reth_wei - q_inv
        if rem_cap <= 0:
            continue

        # Branch A: Direct CL multi-venue split residual (shared-book no double-counting).
        for q_res in cl_res_by_inv[q_inv]:
            q_total = q_inv + q_res
            res_solved = cache.get_split_best(q_res, base_fee_wei)
            joint_plan = cache.get_pure_swap(q_total)
            if res_solved is None or not joint_plan.feasible or joint_plan.total_eth_in_wei is None:
                continue
            res_swap_wei, res_gas, res_legs, res_venues = res_solved
            combined_cl_swap = max(joint_plan.total_eth_in_wei, res_swap_wei)
            inv_marginal_base = combined_cl_swap - res_swap_wei
            inv_surcharge = (
                0
                if inventory_refill_cost_bps == 0 or inv_marginal_base == 0
                else _ceil_div(inv_marginal_base * inventory_refill_cost_bps, BPS_SCALE)
            )
            total_swap_cost = combined_cl_swap + inv_surcharge
            total_gas = gas.inventory_0d_gas + res_gas
            eth_red = (q_total * exchange_rate_wad) // WAD
            net = eth_red - total_swap_cost - total_gas * base_fee_wei
            venues = ("light_inventory_0d", *res_venues)
            _consider(
                net=net,
                q_inv=q_inv,
                q_res=q_res,
                residual_strategy=STRATEGY_MULTIVENUE_CL_SPLIT,
                total_swap_cost=total_swap_cost,
                total_gas=total_gas,
                total_legs=1 + res_legs,
                venues=venues,
            )

        # Branch B: Disjoint wstETH two-hop residual (zero direct-CL pool overlap).
        if wsteth_oracle is not None:
            inv_refill_plan = cache.get_pure_swap(q_inv)
            if inv_refill_plan.feasible and inv_refill_plan.total_eth_in_wei is not None:
                inv_swap_cost = _inventory_refill_cost_wei(
                    inv_refill_plan.total_eth_in_wei, inventory_refill_cost_bps
                )
                wsteth_res_sizes = wsteth_oracle.candidate_sizes_up_to(rem_cap, candidate_sizes)
                for q_res in wsteth_res_sizes:
                    pt = wsteth_oracle.quote_exact_out(q_res)
                    if pt is None:
                        continue
                    q_total = q_inv + q_res
                    total_swap_cost = inv_swap_cost + pt.eth_in_wei
                    total_gas = gas.inventory_0d_gas + gas.wsteth_0d_gas
                    eth_red = (q_total * exchange_rate_wad) // WAD
                    net = eth_red - total_swap_cost - total_gas * base_fee_wei
                    venues = ("light_inventory_0d", EKUBO_ETH_WSTETH_VENUE, pt.leg2_venue)
                    _consider(
                        net=net,
                        q_inv=q_inv,
                        q_res=q_res,
                        residual_strategy=STRATEGY_WSTETH_TWO_HOP_ATOMIC,
                        total_swap_cost=total_swap_cost,
                        total_gas=total_gas,
                        total_legs=3,
                        venues=venues,
                    )

    if best is None:
        return _build_strategy_result(
            strategy=STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT,
            available=True,
            feasible=False,
            optimal_burn_size_reth_wei=0,
            max_burnable_reth_wei=max_burnable_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            swap_cost_eth_wei=0,
            gas_used=0,
            base_fee_wei=base_fee_wei,
            legs_used=0,
            venues=(),
            bribe_share_bps=bribe_share_bps,
            min_net_profit_wei=min_net_profit_wei,
            reason="no_feasible_hybrid_combination",
            hybrid_extra=(0, 0, "none"),
        )

    (
        net,
        q_total,
        _neg_gas,
        res_strategy,
        q_inv,
        q_res,
        total_swap_cost,
        total_gas,
        total_legs,
        venues,
    ) = best
    reason = (
        f"profitable_hybrid_with_{res_strategy}"
        if net >= min_net_profit_wei
        else "unprofitable_after_gas_or_impact"
    )
    return _build_strategy_result(
        strategy=STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT,
        available=True,
        feasible=True,
        optimal_burn_size_reth_wei=q_total,
        max_burnable_reth_wei=max_burnable_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        swap_cost_eth_wei=total_swap_cost,
        gas_used=total_gas,
        base_fee_wei=base_fee_wei,
        legs_used=total_legs,
        venues=venues,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
        reason=reason,
        hybrid_extra=(q_inv, q_res, res_strategy),
    )


def _select_winner(
    strategies: Mapping[str, Mapping[str, Any]],
) -> tuple[str, int, int]:
    """Deterministically pick winning profitable strategy (or ``none_profitable``)."""
    best_key: tuple[int, int, int, int] | None = None
    best_name = WINNER_NONE_PROFITABLE
    best_net = 0
    best_bribe = 0
    for name in STRATEGIES:
        entry = strategies[name]
        if entry["profitable"] is not True:
            continue
        net = int(entry["net_profit_wei"], 10)
        burn = int(entry["optimal_burn_size_reth_wei"], 10)
        gas_used = int(entry["gas_used"])
        bribe = int(entry["policy_max_bribe_wei"], 10)
        key = (net, _STRATEGY_TIE_RANK[name], -gas_used, burn)
        if best_key is None or key > best_key:
            best_key = key
            best_name = name
            best_net = net
            best_bribe = bribe
    return best_name, best_net, best_bribe


def _actionable_net(strategy_entry: Mapping[str, Any]) -> int:
    return int(strategy_entry["net_profit_wei"], 10) if strategy_entry["profitable"] is True else 0


def _dominant_winner_from_counts(counts: Mapping[str, int]) -> str:
    return max(
        (*STRATEGIES, WINNER_NONE_PROFITABLE),
        key=lambda name: (counts[name], _STRATEGY_TIE_RANK.get(name, 0)),
    )


# ---------------------------------------------------------------------------
# Regime matrix & summary aggregation (shared by builder and fail-closed verifier)
# ---------------------------------------------------------------------------


def _aggregate_regime_matrix_and_summary(
    *,
    per_event_results: Sequence[Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    inventory_caps_reth_wei: Sequence[int],
    exchange_rate_wad: int,
    wsteth_enabled: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    total_eth_collateral = sum(int(ev["deposit_eth_wei"], 10) for ev in per_event_results)
    total_max_burnable = sum(int(ev["max_burnable_reth_wei"], 10) for ev in per_event_results)
    num_events = len(per_event_results)

    regime_matrix: list[dict[str, Any]] = []
    # Map (base_fee_wei, inventory_cap_reth_wei) -> cell index in each event's regimes list.
    cell_pairs = [(fee, cap) for fee in base_fees_wei for cap in inventory_caps_reth_wei]

    total_winner_burn_all_cells = 0
    total_burn_by_strategy_all_cells: dict[str, int] = dict.fromkeys(STRATEGIES, 0)

    for cell_idx, (fee, cap) in enumerate(cell_pairs):
        winner_counts: dict[str, int] = {
            **dict.fromkeys(STRATEGIES, 0),
            WINNER_NONE_PROFITABLE: 0,
        }
        profitable_events_count = 0
        total_net_profit = 0
        total_policy_max_bribe = 0

        strat_acc: dict[str, dict[str, int]] = {
            name: {
                "profitable_events": 0,
                "total_burn_size_reth_wei": 0,
                "total_eth_redeemed_wei": 0,
                "total_swap_cost_eth_wei": 0,
                "total_gross_profit_wei": 0,
                "total_gas_cost_wei": 0,
                "total_net_profit_wei": 0,
                "total_policy_max_bribe_wei": 0,
            }
            for name in STRATEGIES
        }

        for ev in per_event_results:
            reg = ev["regimes"][cell_idx]
            winner = reg["winner_strategy"]
            winner_counts[winner] += 1
            if winner != WINNER_NONE_PROFITABLE:
                profitable_events_count += 1
                total_net_profit += int(reg["winner_net_profit_wei"], 10)
                total_policy_max_bribe += int(reg["winner_policy_max_bribe_wei"], 10)
                win_burn = int(reg["strategies"][winner]["optimal_burn_size_reth_wei"], 10)
                total_winner_burn_all_cells += win_burn

            for name in STRATEGIES:
                s_row = reg["strategies"][name]
                if s_row["profitable"] is True:
                    acc = strat_acc[name]
                    burn_wei = int(s_row["optimal_burn_size_reth_wei"], 10)
                    acc["profitable_events"] += 1
                    acc["total_burn_size_reth_wei"] += burn_wei
                    acc["total_eth_redeemed_wei"] += int(s_row["eth_redeemed_wei"], 10)
                    acc["total_swap_cost_eth_wei"] += int(s_row["swap_cost_eth_wei"], 10)
                    acc["total_gross_profit_wei"] += int(s_row["gross_profit_wei"], 10)
                    acc["total_gas_cost_wei"] += int(s_row["gas_cost_wei"], 10)
                    acc["total_net_profit_wei"] += int(s_row["net_profit_wei"], 10)
                    acc["total_policy_max_bribe_wei"] += int(s_row["policy_max_bribe_wei"], 10)
                    total_burn_by_strategy_all_cells[name] += burn_wei

        per_strategy_totals: dict[str, dict[str, Any]] = {}
        for name in STRATEGIES:
            acc = strat_acc[name]
            avg_util_bps = (
                (acc["total_burn_size_reth_wei"] * BPS_SCALE) // total_max_burnable
                if total_max_burnable > 0
                else 0
            )
            per_strategy_totals[name] = {
                "profitable_events": acc["profitable_events"],
                "total_burn_size_reth_wei": str(acc["total_burn_size_reth_wei"]),
                "total_eth_redeemed_wei": str(acc["total_eth_redeemed_wei"]),
                "total_swap_cost_eth_wei": str(acc["total_swap_cost_eth_wei"]),
                "total_gross_profit_wei": str(acc["total_gross_profit_wei"]),
                "total_gas_cost_wei": str(acc["total_gas_cost_wei"]),
                "total_net_profit_wei": str(acc["total_net_profit_wei"]),
                "total_policy_max_bribe_wei": str(acc["total_policy_max_bribe_wei"]),
                "avg_capacity_utilization_bps": avg_util_bps,
            }

        split_gain = (
            strat_acc[STRATEGY_MULTIVENUE_CL_SPLIT]["total_net_profit_wei"]
            - strat_acc[STRATEGY_SINGLE_VENUE_DIRECT]["total_net_profit_wei"]
        )
        hybrid_gain = (
            strat_acc[STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT]["total_net_profit_wei"]
            - strat_acc[STRATEGY_LIGHT_INVENTORY_0D]["total_net_profit_wei"]
        )
        inv_only_net = strat_acc[STRATEGY_LIGHT_INVENTORY_0D]["total_net_profit_wei"]
        cap_eff_bps = None if cap == 0 else (inv_only_net * BPS_SCALE) // cap
        winner_cap_eff_bps = None if cap == 0 else (total_net_profit * BPS_SCALE) // cap
        inv_eth_equiv = (cap * exchange_rate_wad) // WAD

        regime_matrix.append(
            {
                "base_fee_wei": str(fee),
                "inventory_cap_reth_wei": str(cap),
                "inventory_capital_eth_equivalent_wei": str(inv_eth_equiv),
                "events_analyzed": num_events,
                "profitable_events_count": profitable_events_count,
                "winner_strategy_counts": winner_counts,
                "dominant_strategy": _dominant_winner_from_counts(winner_counts),
                "total_net_profit_wei": str(total_net_profit),
                "total_policy_max_bribe_wei": str(total_policy_max_bribe),
                "multivenue_split_gain_vs_single_wei": str(split_gain),
                "hybrid_gain_vs_inventory_only_wei": str(hybrid_gain),
                "capital_efficiency_bps_per_reth_deployed": cap_eff_bps,
                "winner_capital_efficiency_bps_per_reth_deployed": winner_cap_eff_bps,
                "per_strategy_totals": per_strategy_totals,
            }
        )

    # Summary: dominant 0d strategy per baseFee regime.
    dominant_by_base_fee: list[dict[str, Any]] = []
    for fee in base_fees_wei:
        fee_str = str(fee)
        cells = [cell for cell in regime_matrix if cell["base_fee_wei"] == fee_str]
        # Best cell at this base_fee: highest total_net_profit_wei, tie-break smallest cap.
        best_cell = max(
            cells,
            key=lambda c: (
                int(c["total_net_profit_wei"], 10),
                -int(c["inventory_cap_reth_wei"], 10),
            ),
        )
        dominant_by_base_fee.append(
            {
                "base_fee_wei": fee_str,
                "dominant_strategy": best_cell["dominant_strategy"],
                "dominant_strategy_by_inventory_cap": {
                    cell["inventory_cap_reth_wei"]: cell["dominant_strategy"] for cell in cells
                },
                "best_cell_inventory_cap_reth_wei": best_cell["inventory_cap_reth_wei"],
                "best_cell_total_net_profit_wei": best_cell["total_net_profit_wei"],
                "max_multivenue_split_gain_vs_single_wei": str(
                    max(int(c["multivenue_split_gain_vs_single_wei"], 10) for c in cells)
                ),
                "max_hybrid_gain_vs_inventory_only_wei": str(
                    max(int(c["hybrid_gain_vs_inventory_only_wei"], 10) for c in cells)
                ),
            }
        )

    # Average optimal burn utilization bps across all cells.
    denom_all = len(regime_matrix) * total_max_burnable
    avg_util_all = (total_winner_burn_all_cells * BPS_SCALE) // denom_all if denom_all > 0 else 0
    avg_util_by_strategy = {
        name: (
            (total_burn_by_strategy_all_cells[name] * BPS_SCALE) // denom_all
            if denom_all > 0
            else 0
        )
        for name in STRATEGIES
    }

    # Optimal inventory cap inflection point across sorted inventory_caps_reth_wei.
    agg_winner_net_by_cap: dict[int, int] = dict.fromkeys(inventory_caps_reth_wei, 0)
    agg_inv_net_by_cap: dict[int, int] = dict.fromkeys(inventory_caps_reth_wei, 0)
    for cell in regime_matrix:
        cap = int(cell["inventory_cap_reth_wei"], 10)
        agg_winner_net_by_cap[cap] += int(cell["total_net_profit_wei"], 10)
        agg_inv_net_by_cap[cap] += int(
            cell["per_strategy_totals"][STRATEGY_LIGHT_INVENTORY_0D]["total_net_profit_wei"], 10
        )

    # Smallest inventory cap achieving max aggregate winner net profit.
    max_agg_winner_net = max(agg_winner_net_by_cap.values())
    opt_winner_cap = min(
        cap for cap, val in agg_winner_net_by_cap.items() if val == max_agg_winner_net
    )

    # Inventory-only saturation cap & 95% knee cap.
    max_agg_inv_net = max(agg_inv_net_by_cap.values())
    inv_sat_cap = min(cap for cap, val in agg_inv_net_by_cap.items() if val == max_agg_inv_net)
    knee_threshold = (max_agg_inv_net * 9_500) // BPS_SCALE
    inv_knee_cap = min(cap for cap, val in agg_inv_net_by_cap.items() if val >= knee_threshold)

    inv_dom_cells = sum(
        1 for cell in regime_matrix if cell["dominant_strategy"] == STRATEGY_LIGHT_INVENTORY_0D
    )
    hybrid_beats_inv_cells = sum(
        1 for cell in regime_matrix if int(cell["hybrid_gain_vs_inventory_only_wei"], 10) > 0
    )
    hybrid_beats_all_single_tx_cells = sum(
        1
        for cell in regime_matrix
        if cell["dominant_strategy"] == STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT
    )
    split_beats_single_cells = sum(
        1 for cell in regime_matrix if int(cell["multivenue_split_gain_vs_single_wei"], 10) > 0
    )

    summary: dict[str, Any] = {
        "events_modeled": num_events,
        "total_eth_collateral_modeled_wei": str(total_eth_collateral),
        "total_max_burnable_reth_wei": str(total_max_burnable),
        "wsteth_two_hop_enabled": wsteth_enabled,
        "dominant_strategy_by_base_fee": dominant_by_base_fee,
        "average_optimal_burn_utilization_bps": avg_util_all,
        "average_optimal_burn_utilization_bps_by_strategy": avg_util_by_strategy,
        "optimal_inventory_cap_inflection_point": {
            "optimal_winner_inventory_cap_reth_wei": str(opt_winner_cap),
            "optimal_winner_aggregate_net_profit_wei": str(max_agg_winner_net),
            "inventory_only_saturation_cap_reth_wei": str(inv_sat_cap),
            "inventory_only_95pct_knee_cap_reth_wei": str(inv_knee_cap),
            "inventory_dominates_cells": inv_dom_cells,
            "total_regime_cells": len(regime_matrix),
            "hybrid_beats_inventory_only_cells": hybrid_beats_inv_cells,
            "hybrid_beats_all_single_tx_cells": hybrid_beats_all_single_tx_cells,
            "multivenue_split_beats_single_cells": split_beats_single_cells,
        },
    }
    return regime_matrix, summary


# ---------------------------------------------------------------------------
# Main analyzer entry point & canonical report sealer
# ---------------------------------------------------------------------------


def seal_whale_exit_split_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach locked shadow/non-authority flags and canonical ``report_sha256``."""
    raw = dict(body)
    if _contains_float(raw):
        raise ValueError("refusing to seal report containing floats")
    if _has_unlocked_nested_authority(raw):
        raise ValueError("refusing to seal report containing unlocked nested authority")
    sealed_body: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "disclaimer": DISCLAIMER,
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        **_authority_flags(),
        **{
            k: v
            for k, v in raw.items()
            if k
            not in {
                "schema",
                "disclaimer",
                "shadow_only",
                "rpc_cost_usd_micros",
                "report_sha256",
                *_AUTHORITY_FLAG_KEYS,
            }
        },
    }
    digest = sha256_hex(canonical_json(sealed_body))
    return {**sealed_body, "report_sha256": digest}


def analyze_whale_exit_splits(
    *,
    cl_probe: Mapping[str, Any],
    inflow_taxonomy: Mapping[str, Any] | None = None,
    exit_deposits_eth_wei: Sequence[int] | None = None,
    wsteth_quotes: Mapping[str, Any] | None = None,
    pbs_drill: Mapping[str, Any] | None = None,
    exchange_rate_wad_override: int | None = None,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    inventory_caps_reth_wei: Sequence[int] = DEFAULT_INVENTORY_CAPS_RETH_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    inventory_refill_cost_bps: int = DEFAULT_INVENTORY_REFILL_COST_BPS,
    max_legs: int = DEFAULT_MAX_LEGS,
    inventory_0d_gas_override: int | None = None,
    ekubo_0d_gas_override: int | None = None,
    direct_v3v4_0d_gas_override: int | None = None,
    incremental_leg_gas_override: int | None = None,
    wsteth_0d_gas_override: int | None = None,
    verify_input_sha256: bool = True,
    cl_probe_file_sha256: str | None = None,
    inflow_taxonomy_file_sha256: str | None = None,
    wsteth_file_sha256: str | None = None,
    pbs_drill_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Run deterministic 0d whale exit split & capital-efficiency analysis (zero RPC)."""
    if (inflow_taxonomy is None) == (exit_deposits_eth_wei is None):
        raise ValueError("provide exactly one of inflow_taxonomy or exit_deposits_eth_wei")
    if type(verify_input_sha256) is not bool:
        raise TypeError("verify_input_sha256 must be a bool")

    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    checked_refill_bps = _strict_int(
        inventory_refill_cost_bps, "inventory_refill_cost_bps", low=0, high=BPS_SCALE
    )
    checked_max_legs = _strict_int(max_legs, "max_legs", low=1, high=DEFAULT_MAX_LEGS)

    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")
    checked_fees = tuple(
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    )
    if len(set(checked_fees)) != len(checked_fees):
        raise ValueError("base_fees_wei must contain unique values")
    sorted_fees = tuple(sorted(checked_fees))

    if not inventory_caps_reth_wei:
        raise ValueError("inventory_caps_reth_wei must be non-empty")
    checked_caps = tuple(
        _strict_int(cap, f"inventory_caps_reth_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, cap in enumerate(inventory_caps_reth_wei)
    )
    if len(set(checked_caps)) != len(checked_caps):
        raise ValueError("inventory_caps_reth_wei must contain unique values")
    sorted_caps = tuple(sorted(checked_caps))

    book = parse_probe_orderbook(cl_probe, verify_report_sha256=verify_input_sha256)
    effective_rate = (
        book.exchange_rate_wad
        if exchange_rate_wad_override is None
        else _strict_int(
            exchange_rate_wad_override,
            "exchange_rate_wad_override",
            low=1,
            high=UINT256_MAX,
        )
    )

    parsed_taxonomy: ParsedInflowTaxonomy | None = None
    if inflow_taxonomy is not None:
        parsed_taxonomy = parse_inflow_taxonomy_full_exits(
            inflow_taxonomy, verify_report_sha256=verify_input_sha256
        )
        events = parsed_taxonomy.events
    else:
        # Narrow mypy type after XOR check above.
        if exit_deposits_eth_wei is None:
            raise ValueError("exit_deposits_eth_wei required when inflow_taxonomy is None")
        events = build_explicit_exit_events(exit_deposits_eth_wei)

    wsteth_oracle: WstethTwoHopQuoteOracle | None = None
    if wsteth_quotes is not None:
        wsteth_oracle = parse_wsteth_two_hop_quotes(
            wsteth_quotes, verify_report_sha256=verify_input_sha256
        )

    pbs_profile: CalibratedGasProfile | None = None
    if pbs_drill is not None:
        pbs_profile = parse_pbs_drill_gas_profile(
            pbs_drill, verify_report_sha256=verify_input_sha256
        )

    def _resolve_gas(
        override: int | None,
        drill_val: int | None,
        default_val: int,
        name: str,
        *,
        low: int = MIN_TX_GAS,
    ) -> tuple[int, str]:
        if override is not None:
            return _strict_int(override, name, low=low), "explicit_override"
        if drill_val is not None:
            return _strict_int(drill_val, name, low=low), "pbs_drill_calibrated"
        return default_val, "wave47_osaka_default"

    inv_gas, inv_gas_src = _resolve_gas(
        inventory_0d_gas_override,
        None if pbs_profile is None else pbs_profile.inventory_0d_gas,
        DEFAULT_INVENTORY_0D_GAS,
        "inventory_0d_gas",
    )
    ekubo_gas, ekubo_gas_src = _resolve_gas(
        ekubo_0d_gas_override,
        None if pbs_profile is None else pbs_profile.ekubo_0d_gas,
        DEFAULT_EKUBO_0D_GAS,
        "ekubo_0d_gas",
    )
    direct_v3v4_gas, direct_v3v4_gas_src = _resolve_gas(
        direct_v3v4_0d_gas_override,
        None,
        DEFAULT_DIRECT_V3V4_0D_GAS,
        "direct_v3v4_0d_gas",
    )
    inc_leg_gas, inc_leg_gas_src = _resolve_gas(
        incremental_leg_gas_override,
        None,
        DEFAULT_INCREMENTAL_LEG_GAS,
        "incremental_leg_gas",
        low=0,
    )
    wsteth_gas, wsteth_gas_src = _resolve_gas(
        wsteth_0d_gas_override,
        None if pbs_profile is None else pbs_profile.wsteth_0d_gas,
        DEFAULT_WSTETH_0D_GAS,
        "wsteth_0d_gas",
    )

    gas = GasSchedule0d(
        inventory_0d_gas=inv_gas,
        ekubo_0d_gas=ekubo_gas,
        direct_v3v4_0d_gas=direct_v3v4_gas,
        incremental_leg_gas=inc_leg_gas,
        wsteth_0d_gas=wsteth_gas,
    )
    route_gas = gas.route_gas()

    max_burnables: list[int] = []
    for event in events:
        max_b = (event.deposit_eth_wei * WAD) // effective_rate
        if max_b <= 0:
            raise ValueError(
                f"event {event.event_id} deposit_eth_wei ({event.deposit_eth_wei}) yields "
                f"0 max_burnable_reth_wei at exchange_rate_wad {effective_rate}"
            )
        max_burnables.append(max_b)

    max_global_burnable = max(max_burnables)
    shared_coarse_grid = _build_shared_anchor_grid(max_global_burnable, sorted_caps)

    cache = _ClRouteCache(
        book,
        exchange_rate_wad=effective_rate,
        route_gas=route_gas,
        max_legs=checked_max_legs,
    )

    # Pre-solve shared coarse grid + local peak refinement ONCE per base fee.
    refined_grid_by_fee: dict[int, tuple[int, ...]] = {}
    for fee in sorted_fees:
        cache.prefetch_atomic(fee, shared_coarse_grid)
        ref_single = _refine_cl_peak_sizes(
            cache,
            base_fee_wei=fee,
            exchange_rate_wad=effective_rate,
            coarse_sizes=shared_coarse_grid,
            use_split=False,
        )
        ref_split = _refine_cl_peak_sizes(
            cache,
            base_fee_wei=fee,
            exchange_rate_wad=effective_rate,
            coarse_sizes=shared_coarse_grid,
            use_split=True,
        )
        combined = tuple(sorted({*shared_coarse_grid, *ref_single, *ref_split}))
        cache.prefetch_atomic(fee, combined)
        refined_grid_by_fee[fee] = combined

    per_event_results: list[dict[str, Any]] = []
    for event, max_burnable in zip(events, max_burnables, strict=True):
        event_regimes: list[dict[str, Any]] = []
        for fee in sorted_fees:
            cand_sizes = _event_candidate_sizes(max_burnable, refined_grid_by_fee[fee], sorted_caps)
            cache.prefetch_atomic(fee, cand_sizes)

            # Strategies 1..3 depend only on (event, base_fee_wei).
            single_res = _evaluate_cl_atomic_strategy(
                strategy=STRATEGY_SINGLE_VENUE_DIRECT,
                candidate_sizes=cand_sizes,
                max_burnable_reth_wei=max_burnable,
                exchange_rate_wad=effective_rate,
                base_fee_wei=fee,
                cache=cache,
                route_gas=route_gas,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            split_res = _evaluate_cl_atomic_strategy(
                strategy=STRATEGY_MULTIVENUE_CL_SPLIT,
                candidate_sizes=cand_sizes,
                max_burnable_reth_wei=max_burnable,
                exchange_rate_wad=effective_rate,
                base_fee_wei=fee,
                cache=cache,
                route_gas=route_gas,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            wsteth_res = _evaluate_wsteth_strategy(
                wsteth_oracle=wsteth_oracle,
                candidate_sizes=cand_sizes,
                max_burnable_reth_wei=max_burnable,
                exchange_rate_wad=effective_rate,
                base_fee_wei=fee,
                wsteth_0d_gas=gas.wsteth_0d_gas,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )

            split_gain_ev = _actionable_net(split_res) - _actionable_net(single_res)

            for cap in sorted_caps:
                inv_res = _evaluate_light_inventory_strategy(
                    inventory_cap_reth_wei=cap,
                    candidate_sizes=cand_sizes,
                    max_burnable_reth_wei=max_burnable,
                    exchange_rate_wad=effective_rate,
                    base_fee_wei=fee,
                    inventory_0d_gas=gas.inventory_0d_gas,
                    inventory_refill_cost_bps=checked_refill_bps,
                    cache=cache,
                    bribe_share_bps=checked_bribe_bps,
                    min_net_profit_wei=checked_min_profit,
                )
                hybrid_res = _evaluate_hybrid_strategy(
                    inventory_cap_reth_wei=cap,
                    shared_sizes=shared_coarse_grid,
                    candidate_sizes=cand_sizes,
                    cl_split_optimal_size=int(split_res["optimal_burn_size_reth_wei"], 10),
                    max_burnable_reth_wei=max_burnable,
                    exchange_rate_wad=effective_rate,
                    base_fee_wei=fee,
                    gas=gas,
                    route_gas=route_gas,
                    inventory_refill_cost_bps=checked_refill_bps,
                    cache=cache,
                    wsteth_oracle=wsteth_oracle,
                    bribe_share_bps=checked_bribe_bps,
                    min_net_profit_wei=checked_min_profit,
                )

                strategies_map: dict[str, dict[str, Any]] = {
                    STRATEGY_SINGLE_VENUE_DIRECT: dict(single_res),
                    STRATEGY_MULTIVENUE_CL_SPLIT: dict(split_res),
                    STRATEGY_WSTETH_TWO_HOP_ATOMIC: dict(wsteth_res),
                    STRATEGY_LIGHT_INVENTORY_0D: inv_res,
                    STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT: hybrid_res,
                }
                winner, winner_net, winner_bribe = _select_winner(strategies_map)
                hybrid_gain_ev = _actionable_net(hybrid_res) - _actionable_net(inv_res)
                event_regimes.append(
                    {
                        "base_fee_wei": str(fee),
                        "inventory_cap_reth_wei": str(cap),
                        "winner_strategy": winner,
                        "winner_net_profit_wei": str(winner_net),
                        "winner_policy_max_bribe_wei": str(winner_bribe),
                        "multivenue_split_gain_vs_single_wei": str(split_gain_ev),
                        "hybrid_gain_vs_inventory_only_wei": str(hybrid_gain_ev),
                        "strategies": strategies_map,
                    }
                )

        per_event_results.append(
            {
                "event_id": event.event_id,
                "source_class": event.source_class,
                "sender_address": event.sender_address,
                "source_provenance": event.source_provenance,
                "deposit_eth_wei": str(event.deposit_eth_wei),
                "max_burnable_reth_wei": str(max_burnable),
                "events_count": event.events_count,
                "same_tx_burn_bundled_count": event.same_tx_burn_bundled_count,
                "regimes": event_regimes,
            }
        )

    regime_matrix, summary = _aggregate_regime_matrix_and_summary(
        per_event_results=per_event_results,
        base_fees_wei=sorted_fees,
        inventory_caps_reth_wei=sorted_caps,
        exchange_rate_wad=effective_rate,
        wsteth_enabled=(wsteth_oracle is not None),
    )

    provenance: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "cl_probe_schema": CL_PROBE_SCHEMA,
        "cl_probe_report_sha256": book.report_sha256,
        "cl_probe_report_sha256_verified": book.report_sha256_verified,
        "cl_probe_file_sha256": cl_probe_file_sha256,
        "cl_probe_block_number": book.block_number,
        "cl_probe_block_hash": book.block_hash,
        "cl_probe_venues": list(book.venues),
        "probe_exchange_rate_wad": str(book.exchange_rate_wad),
        "effective_exchange_rate_wad": str(effective_rate),
        "exchange_rate_overridden": exchange_rate_wad_override is not None,
        "exit_input_mode": (
            "inflow_taxonomy_probe" if parsed_taxonomy is not None else "explicit_exit_deposits"
        ),
        "inflow_taxonomy_schema": None if parsed_taxonomy is None else INFLOW_TAXONOMY_SCHEMA,
        "inflow_taxonomy_report_sha256": (
            None if parsed_taxonomy is None else parsed_taxonomy.report_sha256
        ),
        "inflow_taxonomy_file_sha256": inflow_taxonomy_file_sha256,
        "inflow_taxonomy_window": (
            None
            if parsed_taxonomy is None
            else {
                "from_block": parsed_taxonomy.from_block,
                "to_block": parsed_taxonomy.to_block,
                "to_block_hash": parsed_taxonomy.to_block_hash,
                "class_events_count": parsed_taxonomy.class_events_count,
                "class_total_eth_wei": str(parsed_taxonomy.class_total_eth_wei),
                "top_sender_events_extracted": parsed_taxonomy.top_sender_events_extracted,
                "residual_synthetic_events_added": parsed_taxonomy.residual_synthetic_events_added,
                "exact_full_exit_coverage": parsed_taxonomy.exact_full_exit_coverage,
            }
        ),
        "wsteth_source_schema": None if wsteth_oracle is None else wsteth_oracle.source_schema,
        "wsteth_source_sha256": None if wsteth_oracle is None else wsteth_oracle.source_sha256,
        "wsteth_file_sha256": wsteth_file_sha256,
        "pbs_drill_schema": None if pbs_profile is None else PBS_DRILL_SCHEMA,
        "pbs_drill_report_sha256": None if pbs_profile is None else pbs_profile.report_sha256,
        "pbs_drill_file_sha256": pbs_drill_file_sha256,
        "pbs_drill_hardfork": None if pbs_profile is None else pbs_profile.hardfork,
        "pbs_drill_fork_block_number": (
            None if pbs_profile is None else pbs_profile.fork_block_number
        ),
        "pbs_drill_source_section": None if pbs_profile is None else pbs_profile.source_section,
    }

    parameters: dict[str, Any] = {
        "base_fees_wei": [str(f) for f in sorted_fees],
        "inventory_caps_reth_wei": [str(c) for c in sorted_caps],
        "bribe_share_bps": checked_bribe_bps,
        "min_net_profit_wei": str(checked_min_profit),
        "inventory_refill_cost_bps": checked_refill_bps,
        "max_legs": checked_max_legs,
        "gas_schedule_0d": gas.to_dict(),
        "gas_calibration_source": {
            "inventory_0d_gas": inv_gas_src,
            "ekubo_0d_gas": ekubo_gas_src,
            "direct_v3v4_0d_gas": direct_v3v4_gas_src,
            "incremental_leg_gas": inc_leg_gas_src,
            "wsteth_0d_gas": wsteth_gas_src,
        },
    }

    evaluation_scope: dict[str, Any] = {
        "purpose": "frozen_0d_whale_exit_split_comparison",
        "frozen_orderbook_counterfactual": True,
        "hybrid_cl_overlap_mode": "shared_book_no_double_counting",
        "hybrid_wsteth_disjoint_liquidity": True,
        "inventory_carry_modeled": False,
        "replenishment_gas_modeled": False,
        "zero_rpc_offline_replay": True,
    }

    return seal_whale_exit_split_report(
        {
            "provenance": provenance,
            "parameters": parameters,
            "evaluation_scope": evaluation_scope,
            "per_event_results": per_event_results,
            "regime_matrix": regime_matrix,
            "summary": summary,
        }
    )


# ---------------------------------------------------------------------------
# Fail-closed verifier for oasis.reth-whale-exit-split-analysis.v1
# ---------------------------------------------------------------------------


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or (type(value) is str and _SHA256_RE.fullmatch(value) is not None)


def _verify_strategy_entry(
    entry: object,
    *,
    expected_name: str,
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_cap_reth_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
    wsteth_enabled: bool,
) -> bool:
    if not isinstance(entry, Mapping):
        return False
    expected_keys = (
        _HYBRID_STRATEGY_KEYS
        if expected_name == STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT
        else _STANDARD_STRATEGY_KEYS
    )
    if set(entry) != expected_keys:
        return False
    if entry["strategy"] != expected_name:
        return False
    avail = entry["available"]
    feas = entry["feasible"]
    prof = entry["profitable"]
    if type(avail) is not bool or type(feas) is not bool or type(prof) is not bool:
        return False
    if expected_name == STRATEGY_WSTETH_TWO_HOP_ATOMIC and avail is not wsteth_enabled:
        return False
    if expected_name != STRATEGY_WSTETH_TWO_HOP_ATOMIC and avail is not True:
        return False
    if not avail and feas:
        return False
    if not feas and prof:
        return False

    for dec_key in (
        "optimal_burn_size_reth_wei",
        "eth_redeemed_wei",
        "swap_cost_eth_wei",
        "gas_cost_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
    ):
        if not _is_nonneg_dec_str(entry[dec_key]):
            return False
    for s_key in ("gross_profit_wei", "net_profit_wei"):
        if not _is_signed_dec_str(entry[s_key]):
            return False

    opt_burn = int(entry["optimal_burn_size_reth_wei"], 10)
    eth_red = int(entry["eth_redeemed_wei"], 10)
    swap_cost = int(entry["swap_cost_eth_wei"], 10)
    gross = int(entry["gross_profit_wei"], 10)
    gas_used = entry["gas_used"]
    gas_cost = int(entry["gas_cost_wei"], 10)
    net = int(entry["net_profit_wei"], 10)
    bribe = int(entry["policy_max_bribe_wei"], 10)
    breakeven = int(entry["breakeven_base_fee_wei"], 10)
    util_bps = entry["capacity_utilization_bps"]
    legs_used = entry["legs_used"]
    venues = entry["venues"]
    reason = entry["reason"]

    if (
        type(gas_used) is not int
        or gas_used < 0
        or type(util_bps) is not int
        or not 0 <= util_bps <= BPS_SCALE
        or type(legs_used) is not int
        or legs_used < 0
        or not isinstance(venues, list)
        or any(type(v) is not str or not v for v in venues)
        or type(reason) is not str
        or not reason
    ):
        return False

    if not feas:
        if (
            opt_burn != 0
            or util_bps != 0
            or eth_red != 0
            or swap_cost != 0
            or gross != 0
            or gas_used != 0
            or gas_cost != 0
            or net != 0
            or bribe != 0
            or breakeven != 0
            or legs_used != 0
            or venues
        ):
            return False
        return not (
            expected_name == STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT
            and (
                entry["inventory_leg_reth_wei"] != "0"
                or entry["residual_leg_reth_wei"] != "0"
                or entry["residual_strategy"] != "none"
            )
        )

    if not 1 <= opt_burn <= max_burnable_reth_wei:
        return False
    if gas_used < MIN_TX_GAS or legs_used < 1 or not venues:
        return False
    if eth_red != (opt_burn * exchange_rate_wad) // WAD:
        return False
    if util_bps != (opt_burn * BPS_SCALE) // max_burnable_reth_wei:
        return False
    if gross != eth_red - swap_cost:
        return False
    if gas_cost != gas_used * base_fee_wei:
        return False
    if net != gross - gas_cost:
        return False
    if prof is not (net >= min_net_profit_wei):
        return False
    exp_bribe = _compute_policy_max_bribe_wei(
        profitable=prof,
        net_profit_wei=net,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    if bribe != exp_bribe:
        return False
    exp_breakeven = _compute_breakeven_base_fee_wei(
        feasible=True,
        gross_profit_wei=gross,
        gas_used=gas_used,
        min_net_profit_wei=min_net_profit_wei,
    )
    if breakeven != exp_breakeven:
        return False

    if expected_name == STRATEGY_LIGHT_INVENTORY_0D and opt_burn > inventory_cap_reth_wei:
        return False

    if expected_name == STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT:
        inv_s = entry["inventory_leg_reth_wei"]
        res_s = entry["residual_leg_reth_wei"]
        res_strat = entry["residual_strategy"]
        if not _is_nonneg_dec_str(inv_s) or not _is_nonneg_dec_str(res_s):
            return False
        inv_leg = int(inv_s, 10)
        res_leg = int(res_s, 10)
        if (
            inv_leg <= 0
            or res_leg <= 0
            or inv_leg > inventory_cap_reth_wei
            or inv_leg + res_leg != opt_burn
            or res_strat not in (STRATEGY_MULTIVENUE_CL_SPLIT, STRATEGY_WSTETH_TWO_HOP_ATOMIC)
        ):
            return False
        if res_strat == STRATEGY_WSTETH_TWO_HOP_ATOMIC and not wsteth_enabled:
            return False

    return True


def verify_whale_exit_split_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-whale-exit-split-analysis.v1`` reports."""
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload) or _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if payload["schema"] != REPORT_SCHEMA:
        return False
    if payload["shadow_only"] is not True:
        return False
    if type(payload["rpc_cost_usd_micros"]) is not int or payload["rpc_cost_usd_micros"] != 0:
        return False
    if type(payload["disclaimer"]) is not str or not payload["disclaimer"]:
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if payload[flag] is not False:
            return False

    report_sha = payload["report_sha256"]
    if type(report_sha) is not str or _SHA256_RE.fullmatch(report_sha) is None:
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov = payload["provenance"]
    params = payload["parameters"]
    scope = payload["evaluation_scope"]
    if (
        not isinstance(prov, Mapping)
        or not isinstance(params, Mapping)
        or not isinstance(scope, Mapping)
    ):
        return False
    if (
        type(prov.get("chain_id")) is not int
        or prov.get("chain_id") != MAINNET_CHAIN_ID
        or prov.get("cl_probe_schema") != CL_PROBE_SCHEMA
        or type(prov.get("cl_probe_block_number")) is not int
        or prov["cl_probe_block_number"] < 0
        or type(prov.get("cl_probe_block_hash")) is not str
        or _HASH32_RE.fullmatch(prov["cl_probe_block_hash"]) is None
        or not _is_opt_sha256(prov.get("cl_probe_report_sha256"))
        or prov.get("cl_probe_report_sha256") is None
        or not _is_opt_sha256(prov.get("inflow_taxonomy_report_sha256"))
        or not _is_opt_sha256(prov.get("wsteth_source_sha256"))
        or not _is_opt_sha256(prov.get("pbs_drill_report_sha256"))
    ):
        return False
    if not _is_nonneg_dec_str(prov.get("effective_exchange_rate_wad")):
        return False
    exchange_rate_wad = int(prov["effective_exchange_rate_wad"], 10)
    if exchange_rate_wad <= 0:
        return False
    wsteth_enabled = prov.get("wsteth_source_sha256") is not None

    if scope.get("zero_rpc_offline_replay") is not True:
        return False

    raw_fees = params.get("base_fees_wei")
    raw_caps = params.get("inventory_caps_reth_wei")
    bribe_bps = params.get("bribe_share_bps")
    min_profit_s = params.get("min_net_profit_wei")
    refill_bps = params.get("inventory_refill_cost_bps")
    max_legs = params.get("max_legs")
    if (
        not isinstance(raw_fees, list)
        or not raw_fees
        or not all(_is_nonneg_dec_str(f) for f in raw_fees)
        or not isinstance(raw_caps, list)
        or not raw_caps
        or not all(_is_nonneg_dec_str(c) for c in raw_caps)
        or type(bribe_bps) is not int
        or not 0 <= bribe_bps <= BPS_SCALE
        or type(min_profit_s) is not str
        or not _is_nonneg_dec_str(min_profit_s)
        or type(refill_bps) is not int
        or not 0 <= refill_bps <= BPS_SCALE
        or type(max_legs) is not int
        or not 1 <= max_legs <= DEFAULT_MAX_LEGS
    ):
        return False
    fees = [int(f, 10) for f in raw_fees]
    caps = [int(c, 10) for c in raw_caps]
    if fees != sorted(set(fees)) or caps != sorted(set(caps)):
        return False
    min_profit = int(min_profit_s, 10)

    per_events = payload["per_event_results"]
    if not isinstance(per_events, list) or not per_events:
        return False

    expected_pairs = [(f, c) for f in fees for c in caps]
    for ev in per_events:
        if not isinstance(ev, Mapping) or set(ev) != _EVENT_KEYS:
            return False
        if (
            type(ev["event_id"]) is not str
            or not ev["event_id"]
            or ev["source_class"] not in ("minipool_full_exit", "explicit_exit_deposit")
            or not _is_nonneg_dec_str(ev["deposit_eth_wei"])
            or not _is_nonneg_dec_str(ev["max_burnable_reth_wei"])
            or type(ev["events_count"]) is not int
            or ev["events_count"] < 1
            or type(ev["same_tx_burn_bundled_count"]) is not int
            or not 0 <= ev["same_tx_burn_bundled_count"] <= ev["events_count"]
        ):
            return False
        sender = ev["sender_address"]
        if sender is not None and (
            type(sender) is not str or _LOWER_ADDR_RE.fullmatch(sender) is None
        ):
            return False
        dep_wei = int(ev["deposit_eth_wei"], 10)
        max_burn = int(ev["max_burnable_reth_wei"], 10)
        if dep_wei <= 0 or max_burn <= 0 or max_burn != (dep_wei * WAD) // exchange_rate_wad:
            return False

        regimes = ev["regimes"]
        if not isinstance(regimes, list) or len(regimes) != len(expected_pairs):
            return False
        for reg, (exp_fee, exp_cap) in zip(regimes, expected_pairs, strict=True):
            if not isinstance(reg, Mapping) or set(reg) != _EVENT_REGIME_KEYS:
                return False
            if (
                reg["base_fee_wei"] != str(exp_fee)
                or reg["inventory_cap_reth_wei"] != str(exp_cap)
                or reg["winner_strategy"] not in _WINNER_SET
                or not _is_nonneg_dec_str(reg["winner_net_profit_wei"])
                or not _is_nonneg_dec_str(reg["winner_policy_max_bribe_wei"])
                or not _is_signed_dec_str(reg["multivenue_split_gain_vs_single_wei"])
                or not _is_signed_dec_str(reg["hybrid_gain_vs_inventory_only_wei"])
            ):
                return False
            strats = reg["strategies"]
            if not isinstance(strats, Mapping) or set(strats) != _STRATEGY_SET:
                return False
            for s_name in STRATEGIES:
                if not _verify_strategy_entry(
                    strats[s_name],
                    expected_name=s_name,
                    max_burnable_reth_wei=max_burn,
                    exchange_rate_wad=exchange_rate_wad,
                    base_fee_wei=exp_fee,
                    inventory_cap_reth_wei=exp_cap,
                    bribe_share_bps=bribe_bps,
                    min_net_profit_wei=min_profit,
                    wsteth_enabled=wsteth_enabled,
                ):
                    return False

            exp_winner, exp_net, exp_bribe = _select_winner(strats)
            if (
                reg["winner_strategy"] != exp_winner
                or int(reg["winner_net_profit_wei"], 10) != exp_net
                or int(reg["winner_policy_max_bribe_wei"], 10) != exp_bribe
            ):
                return False
            exp_split_gain = _actionable_net(
                strats[STRATEGY_MULTIVENUE_CL_SPLIT]
            ) - _actionable_net(strats[STRATEGY_SINGLE_VENUE_DIRECT])
            if (
                exp_split_gain < 0
                or int(reg["multivenue_split_gain_vs_single_wei"], 10) != exp_split_gain
            ):
                return False
            exp_hyb_gain = _actionable_net(
                strats[STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT]
            ) - _actionable_net(strats[STRATEGY_LIGHT_INVENTORY_0D])
            if int(reg["hybrid_gain_vs_inventory_only_wei"], 10) != exp_hyb_gain:
                return False

    # Recompute regime_matrix and summary independently and require exact match.
    exp_matrix, exp_summary = _aggregate_regime_matrix_and_summary(
        per_event_results=per_events,
        base_fees_wei=fees,
        inventory_caps_reth_wei=caps,
        exchange_rate_wad=exchange_rate_wad,
        wsteth_enabled=wsteth_enabled,
    )
    if payload["regime_matrix"] != exp_matrix:
        return False
    return bool(payload["summary"] == exp_summary)


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown renderer (zero floats)
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, decimals: int, display_decimals: int) -> str:
    sign = "-" if value < 0 else ""
    mag = -value if value < 0 else value
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if display_decimals == 0:
        return f"{sign}{whole}"
    if display_decimals >= decimals:
        frac = str(rem).zfill(decimals).ljust(display_decimals, "0")
    else:
        frac = str(rem // (10 ** (decimals - display_decimals))).zfill(display_decimals)
    return f"{sign}{whole}.{frac}"


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=18, display_decimals=decimals)


def _fmt_wei_gwei(wei_str: str, *, decimals: int = 2) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=9, display_decimals=decimals)


def _fmt_bps_pct(bps: int) -> str:
    return f"{_fmt_scaled_int(bps, decimals=2, display_decimals=2)}%"


def render_whale_exit_split_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown summary for a verified whale exit report."""
    if not verify_whale_exit_split_report(report):
        raise ValueError("refusing to render unverified whale exit split report")

    prov = report["provenance"]
    params = report["parameters"]
    summary = report["summary"]
    gas = params["gas_schedule_0d"]
    inflection = summary["optimal_inventory_cap_inflection_point"]

    gas_src = params["gas_calibration_source"]
    total_eth_fmt = _fmt_wei_eth(summary["total_eth_collateral_modeled_wei"])
    total_reth_fmt = _fmt_wei_eth(summary["total_max_burnable_reth_wei"])
    opt_cap_fmt = _fmt_wei_eth(inflection["optimal_winner_inventory_cap_reth_wei"], decimals=2)
    opt_net_fmt = _fmt_wei_eth(inflection["optimal_winner_aggregate_net_profit_wei"])
    knee_cap_fmt = _fmt_wei_eth(inflection["inventory_only_95pct_knee_cap_reth_wei"], decimals=2)
    sat_cap_fmt = _fmt_wei_eth(inflection["inventory_only_saturation_cap_reth_wei"], decimals=2)

    lines: list[str] = [
        "# Wave 48 · 24-ETH Whale `minipool_full_exit` 0d Split Backrun Analysis",
        "",
        f"- Schema: `{report['schema']}`",
        f"- Report SHA-256: `{report['report_sha256']}`",
        f"- CL Probe Block: `{prov['cl_probe_block_number']}` (`{prov['cl_probe_block_hash']}`)",
        f"- CL Probe SHA-256: `{prov['cl_probe_report_sha256']}`",
        f"- Effective Exchange Rate (WAD): `{prov['effective_exchange_rate_wad']}`",
        f"- Exit Input Mode: `{prov['exit_input_mode']}`"
        + (
            f" (`{prov['inflow_taxonomy_report_sha256']}`)"
            if prov["inflow_taxonomy_report_sha256"] is not None
            else ""
        ),
        f"- wstETH Two-Hop Enabled: `{summary['wsteth_two_hop_enabled']}`"
        + (
            f" (`{prov['wsteth_source_schema']}` / `{prov['wsteth_source_sha256']}`)"
            if prov["wsteth_source_sha256"] is not None
            else ""
        ),
        f"- PBS Drill Calibration: `{prov['pbs_drill_report_sha256'] or 'wave47_osaka_defaults'}`",
        (
            "- Authority & Cost Locks: `shadow_only=true`, `rpc_cost_usd_micros=0`, "
            "`execution_eligible=false`, `release_permitted=false`, "
            "`promotion_evaluated=false`, `counts_toward_direct_5bps_gate=false`"
        ),
        "",
        "## Calibrated 0d Osaka Gas Schedule",
        "",
        "| Strategy / Leg | Gas Used | Calibration Source |",
        "| --- | ---: | --- |",
        (
            f"| `light_inventory_0d` (`raw_fallback`) | `{gas['inventory_0d_gas']:,}` | "
            f"`{gas_src['inventory_0d_gas']}` |"
        ),
        (
            f"| `single_venue_direct` (Ekubo) | `{gas['ekubo_0d_gas']:,}` | "
            f"`{gas_src['ekubo_0d_gas']}` |"
        ),
        (
            f"| `single_venue_direct` (UniV3/UniV4) | `{gas['direct_v3v4_0d_gas']:,}` | "
            f"`{gas_src['direct_v3v4_0d_gas']}` |"
        ),
        (
            f"| `multivenue_cl_split` (2-leg / 3-leg) | `{gas['dual_split_0d_gas']:,}` / "
            f"`{gas['tri_split_0d_gas']:,}` | "
            f"`+{gas['incremental_leg_gas']:,}/leg ({gas_src['incremental_leg_gas']})` |"
        ),
        (
            f"| `wsteth_two_hop_atomic` | `{gas['wsteth_0d_gas']:,}` | "
            f"`{gas_src['wsteth_0d_gas']}` |"
        ),
        "",
        "## Aggregate Summary & Optimal Inventory Inflection Point",
        "",
        f"- Events Modeled: `{summary['events_modeled']}`",
        f"- Total ETH Collateral Modeled: `{total_eth_fmt} ETH`",
        f"- Total Max Burnable rETH: `{total_reth_fmt} rETH`",
        (
            "- Average Optimal Burn Utilization (Winner): "
            f"`{_fmt_bps_pct(summary['average_optimal_burn_utilization_bps'])}`"
        ),
        (
            f"- Optimal Winner Inventory Cap: `{opt_cap_fmt} rETH` "
            f"(aggregate net `{opt_net_fmt} ETH`)"
        ),
        f"- Inventory-Only 95% Knee / Saturation Cap: `{knee_cap_fmt} rETH` / `{sat_cap_fmt} rETH`",
        (
            f"- Regime Cells: `{inflection['total_regime_cells']}` total | "
            f"split beats single: `{inflection['multivenue_split_beats_single_cells']}` | "
            f"hybrid beats inventory-only: `{inflection['hybrid_beats_inventory_only_cells']}` | "
            f"hybrid wins overall: `{inflection['hybrid_beats_all_single_tx_cells']}` | "
            f"inventory wins overall: `{inflection['inventory_dominates_cells']}`"
        ),
        "",
        "## Dominant 0d Strategy by Base Fee",
        "",
        (
            "| Base Fee (Gwei) | Dominant Strategy | Best Cap (rETH) | Best Net (ETH) | "
            "Max Split Gain vs Single (ETH) | Max Hybrid Gain vs Inv-Only (ETH) |"
        ),
        "| ---: | --- | ---: | ---: | ---: | ---: |",
    ]

    lines.extend(
        f"| {_fmt_wei_gwei(row['base_fee_wei'])} | `{row['dominant_strategy']}` | "
        f"{_fmt_wei_eth(row['best_cell_inventory_cap_reth_wei'], decimals=2)} | "
        f"{_fmt_wei_eth(row['best_cell_total_net_profit_wei'])} | "
        f"{_fmt_wei_eth(row['max_multivenue_split_gain_vs_single_wei'])} | "
        f"{_fmt_wei_eth(row['max_hybrid_gain_vs_inventory_only_wei'])} |"
        for row in summary["dominant_strategy_by_base_fee"]
    )

    lines.extend(
        [
            "",
            "## Regime Matrix (`baseFee x inventoryCap`)",
            "",
            (
                "| Base Fee (Gwei) | Inv Cap (rETH) | Dominant | Profitable | Total Net (ETH) | "
                "Policy Max Bribe (ETH) | Split Gain vs Single (ETH) | "
                "Hybrid Gain vs Inv (ETH) | Inv Cap Efficiency (bps/rETH) |"
            ),
            "| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for cell in report["regime_matrix"]:
        cap_eff = cell["capital_efficiency_bps_per_reth_deployed"]
        cap_eff_str = "N/A" if cap_eff is None else str(cap_eff)
        lines.append(
            f"| {_fmt_wei_gwei(cell['base_fee_wei'])} | "
            f"{_fmt_wei_eth(cell['inventory_cap_reth_wei'], decimals=2)} | "
            f"`{cell['dominant_strategy']}` | "
            f"{cell['profitable_events_count']}/{cell['events_analyzed']} | "
            f"{_fmt_wei_eth(cell['total_net_profit_wei'])} | "
            f"{_fmt_wei_eth(cell['total_policy_max_bribe_wei'])} | "
            f"{_fmt_wei_eth(cell['multivenue_split_gain_vs_single_wei'])} | "
            f"{_fmt_wei_eth(cell['hybrid_gain_vs_inventory_only_wei'])} | "
            f"{cap_eff_str} |"
        )

    lines.append("")
    lines.append(f"> {report['disclaimer']}")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "CL_PROBE_SCHEMA",
    "DEFAULT_BASE_FEES_GWEI_STR",
    "DEFAULT_BASE_FEES_WEI",
    "DEFAULT_BRIBE_SHARE_BPS",
    "DEFAULT_DIRECT_V3V4_0D_GAS",
    "DEFAULT_EKUBO_0D_GAS",
    "DEFAULT_INCREMENTAL_LEG_GAS",
    "DEFAULT_INVENTORY_0D_GAS",
    "DEFAULT_INVENTORY_CAPS_RETH_STR",
    "DEFAULT_INVENTORY_CAPS_RETH_WEI",
    "DEFAULT_INVENTORY_REFILL_COST_BPS",
    "DEFAULT_MIN_NET_PROFIT_WEI",
    "DEFAULT_WSTETH_0D_GAS",
    "DISCLAIMER",
    "INFLOW_TAXONOMY_SCHEMA",
    "PBS_DRILL_SCHEMA",
    "REPORT_SCHEMA",
    "STRATEGIES",
    "STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT",
    "STRATEGY_LIGHT_INVENTORY_0D",
    "STRATEGY_MULTIVENUE_CL_SPLIT",
    "STRATEGY_SINGLE_VENUE_DIRECT",
    "STRATEGY_WSTETH_TWO_HOP_ATOMIC",
    "WINNER_NONE_PROFITABLE",
    "WSTETH_FORWARD_SHADOW_SCHEMA",
    "WSTETH_QUOTE_TABLE_SCHEMA",
    "CalibratedGasProfile",
    "GasSchedule0d",
    "ParsedInflowTaxonomy",
    "WhaleExitEvent",
    "WstethQuotePoint",
    "WstethTwoHopQuoteOracle",
    "analyze_whale_exit_splits",
    "build_explicit_exit_events",
    "parse_decimal_scaled_int",
    "parse_decimal_sweep",
    "parse_inflow_taxonomy_full_exits",
    "parse_pbs_drill_gas_profile",
    "parse_uint_wei_list",
    "parse_wsteth_two_hop_quotes",
    "render_whale_exit_split_markdown",
    "seal_whale_exit_split_report",
    "seal_wsteth_quote_table",
    "verify_whale_exit_split_report",
]
