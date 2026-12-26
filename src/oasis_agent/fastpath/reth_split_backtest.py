"""Pure-integer, zero-RPC empirical counterfactual backtester for rETH burn split routing.

Replays every observed Ethereum Mainnet Rocket Pool ``TokensBurned`` event from a retained
``oasis.reth-burn-panel.v1`` panel against ONE frozen multi-venue concentrated-liquidity
orderbook snapshot taken from a retained ``oasis.reth-cl-tick-bitmap-probe.v1`` report, and
compares, burn by burn:

1. ``single_tick``: the gas-aware cross-venue split router restricted to each venue's active
   tick (the pre-bitmap baseline, ``tick_deltas_by_venue=None``).
2. ``bitmap_multitick``: the same router over the exact ``tickBitmap``-discovered initialized
   tick deltas. Both ladders rank every candidate by swap input plus total atomic gas,
   including Ekubo single-venue and calibrated three-leg costs.
3. ``light_inventory``: burning pre-held rETH (only when ``reth_wei <= inventory_cap_reth_wei``
   and the frozen DEX basis spread is within ``max_basis_stress_bps``), charged
   ``inventory_1d_gas * base_fee_wei`` plus the replacement DEX cost of the burned rETH.

Every regime is charged the same empirical builder payment: ``ceil(redeem_eth_wei * bps / 1e4)``
where ``bps`` is the per-``baseFee``-band nearest-rank quantile (default ``p50``) of the
inventory-like ``builder_payment_bps_of_eth_redeemed`` cell fitted from a retained
``oasis.reth-burn-bribe-traces.v1`` artifact (hierarchical ``cell -> class -> global``
fallback), or one explicit static bps value.

Counterfactual semantics: the orderbook, the protocol exchange rate, and therefore the
redemption value are FROZEN at the probe block. Replaying historical burns across a frozen
snapshot measures structural routing and capacity mechanics (feasibility, rescue by multi-tick
depth, split shape, gas-aware savings, regime boundaries). It is NOT realized historical PnL and
carries no claim of edge.

All wei, gas, and bps values are strict ``int`` (never ``bool`` or ``float``). JSON inputs are
parsed strictly (float literals, ``NaN``/``Infinity``, and duplicate keys are rejected). Zero
network, RPC, key, signing, or broadcast authority: every report carries ``shadow_only = True``,
``execution_eligible = False``, ``release_permitted = False``, and ``rpc_cost_usd = "0"``.
An optional compiled Rust kernel (``FastpathBridge.optimize_cl_split_ladder`` /
``FastpathBridge.optimize_cl_split``) may evaluate the routes; its output is verified 0-wei
against the Python router on a deterministic stratified sample and the whole replay falls back
to Python if any sampled route mismatches.
"""

import dataclasses
import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_TRACES_SCHEMA,
    BribeQuantile,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    MAINNET_CHAIN_ID,
    BurnerClass,
    assign_base_fee_band,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_VENUE_ORIENTATIONS,
    UNIV4_PROTOCOL_FEE_MASK,
    parse_optional_univ4_protocol_fee,
    resolve_univ4_pool_swap_fee_pips,
)
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_MAX_LEGS,
    UINT256_MAX,
    MultiVenueSplitPlan,
    SplitRouteGas,
    TickLiquidityDelta,
    VenueSplitLeg,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_probe import CANONICAL_RETH_VENUES
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_FEE_U64
from oasis_agent.models.common import canonical_json, sha256_hex

REPORT_SCHEMA: Final[str] = "oasis.reth-burn-split-backtest.v2"
PROBE_SCHEMA: Final[str] = "oasis.reth-cl-tick-bitmap-probe.v1"

WAD: Final[int] = 10**18
BPS: Final[int] = 10_000
MAX_JSON_BYTES: Final[int] = 64 * 1024 * 1024

# Aleph Osaka Anvil empirically measured gas profiles.
DEFAULT_INCREMENTAL_LEG_GAS: Final[int] = 48_500
DEFAULT_SINGLE_ATOMIC_GAS: Final[int] = 215_320
DEFAULT_EKUBO_ATOMIC_GAS: Final[int] = 326_836
MEASURED_OSAKA_TRI_SPLIT_3LEG_GAS: Final[int] = 406_678
DEFAULT_INVENTORY_1D_GAS: Final[int] = 201_968
DEFAULT_INVENTORY_CAP_RETH_WEI: Final[int] = 1_077_000_000_000_000_000
DEFAULT_MAX_BASIS_STRESS_BPS: Final[int] = 200
# Wave 14 dashboard inventory-like global p50 builder payment (bps of ETH redeemed).
DEFAULT_STATIC_BRIBE_BPS: Final[int] = 59
DEFAULT_BRIBE_QUANTILE: Final[str] = "p50"
TOP_BURNS_LIMIT: Final[int] = 10
PARITY_TOP_LARGEST: Final[int] = 10
MAX_RUST_LADDER_BATCH_SIZE: Final[int] = 32

# Half-open [lower, upper) burn-size buckets in rETH wei; ``None`` is an unbounded upper edge.
SIZE_BUCKETS_WEI: Final[tuple[tuple[int, int | None], ...]] = (
    (0, 10**16),
    (10**16, 10**17),
    (10**17, 10**18),
    (10**18, 5 * 10**18),
    (5 * 10**18, 20 * 10**18),
    (20 * 10**18, None),
)
SIZE_BUCKET_LABELS: Final[tuple[str, ...]] = (
    "0-0.01reth",
    "0.01-0.1reth",
    "0.1-1reth",
    "1-5reth",
    "5-20reth",
    "20reth+",
)

REGIME_LIGHT_INVENTORY: Final[str] = "light_inventory"
REGIME_SINGLE_ATOMIC: Final[str] = "single_atomic"
REGIME_DUAL_SPLIT: Final[str] = "dual_split"
REGIME_TRI_SPLIT: Final[str] = "tri_split"
REGIME_UNPROFITABLE: Final[str] = "unprofitable_or_infeasible"
REGIMES: Final[tuple[str, ...]] = (
    REGIME_LIGHT_INVENTORY,
    REGIME_SINGLE_ATOMIC,
    REGIME_DUAL_SPLIT,
    REGIME_TRI_SPLIT,
    REGIME_UNPROFITABLE,
)
ATOMIC_REGIMES: Final[frozenset[str]] = frozenset(
    {REGIME_SINGLE_ATOMIC, REGIME_DUAL_SPLIT, REGIME_TRI_SPLIT}
)
# Tie-break preference on equal net: capital-free atomic routes before held inventory.
_REGIME_TIE_PREFERENCE: Final[dict[str, int]] = {
    REGIME_SINGLE_ATOMIC: 3,
    REGIME_DUAL_SPLIT: 2,
    REGIME_TRI_SPLIT: 1,
    REGIME_LIGHT_INVENTORY: 0,
}

MODE_SINGLE_TICK: Final[str] = "single_tick"
MODE_BITMAP: Final[str] = "bitmap_multitick"
MODES: Final[tuple[str, ...]] = (MODE_SINGLE_TICK, MODE_BITMAP)

DISCLAIMER: Final[str] = (
    "Frozen-orderbook counterfactual: every historical burn is replayed against ONE multi-venue "
    "CL orderbook, exchange rate, and redemption value frozen at the probe block. This measures "
    "structural routing and capacity mechanics (single-tick vs bitmap multi-tick feasibility, "
    "mega-burn rescue, split shape, gas-aware savings, inventory vs atomic regime boundaries) "
    "under empirical gas and builder-payment calibration. It is NOT realized historical PnL, "
    "makes no claim of edge, and grants no execution, signing, or release authority."
)

# Fields accepted by the router and the Rust ``ClDepthPoolInput``.
_POOL_INT_STR_KEYS: Final[frozenset[str]] = frozenset(
    {"liquidity", "sqrt_price_x96", "fixed_sqrt_ratio_x128", "sqrt_ratio_raw", "fee_u64"}
)
_POOL_STRICT_INT_KEYS: Final[frozenset[str]] = frozenset({"tick", "tick_spacing", "fee_pips"})
_POOL_STR_KEYS: Final[frozenset[str]] = frozenset({"venue", "orientation", "pool_id", "protocol"})
_PROBE_IDENTITIES: Final = {
    venue: (protocol, target, pool_id, spacing)
    for venue, protocol, target, pool_id, spacing in CANONICAL_RETH_VENUES
}
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")
_SIGNED_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|-?[1-9][0-9]*")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{64}")


class StrictJsonError(ValueError):
    """Raised when a JSON document violates the strict integer-only contract."""


class ClSplitKernel(Protocol):
    """Subset of :class:`oasis_agent.fastpath.bridge.FastpathBridge` used by the backtest."""

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class _BatchedClSplitKernel(Protocol):
    """Optional batched multi-size ladder method on :class:`FastpathBridge`."""

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _supports_batched_ladder(kernel: ClSplitKernel) -> bool:
    if not isinstance(kernel, _BatchedClSplitKernel):
        return False
    return not (
        isinstance(kernel, FastpathBridge)
        and getattr(kernel, "_optimize_cl_split_ladder_fn", None) is None
    )


# --------------------------------------------------------------------------- strict JSON


def _reject_json_constant(token: str) -> object:
    raise StrictJsonError(f"non-finite JSON constant {token!r} is not allowed")


def _reject_json_float(token: str) -> object:
    raise StrictJsonError(f"float JSON literal {token!r} is not allowed; use integer units")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJsonError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def loads_strict_json(raw: bytes | str) -> Any:
    """Parse JSON rejecting float literals, ``NaN``/``Infinity``, and duplicate object keys."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_JSON_BYTES:
            raise StrictJsonError(f"JSON document exceeds {MAX_JSON_BYTES} bytes")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StrictJsonError(f"JSON document is not valid UTF-8: {exc}") from exc
    elif isinstance(raw, str):
        if len(raw) > MAX_JSON_BYTES:
            raise StrictJsonError(f"JSON document exceeds {MAX_JSON_BYTES} characters")
        text = raw
    else:
        raise TypeError("raw JSON must be bytes or str")
    try:
        return json.loads(
            text,
            parse_float=_reject_json_float,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except json.JSONDecodeError as exc:
        raise StrictJsonError(f"malformed JSON: {exc}") from exc


def load_strict_json_file(path: str | Path) -> tuple[Any, str]:
    """Read and strictly parse a JSON file; return ``(value, sha256_of_raw_file_bytes)``."""
    file_path = Path(path)
    if file_path.is_symlink():
        raise ValueError(f"refusing symlink input path: {file_path}")
    if not file_path.is_file():
        raise FileNotFoundError(f"input file not found: {file_path}")
    size = file_path.stat().st_size
    if size > MAX_JSON_BYTES:
        raise StrictJsonError(f"{file_path} exceeds {MAX_JSON_BYTES} bytes")
    raw = file_path.read_bytes()
    return loads_strict_json(raw), hashlib.sha256(raw).hexdigest()


def _assert_no_floats(value: object, path: str = "root") -> None:
    if isinstance(value, float):
        raise StrictJsonError(f"{path} contains a float; strict integers only")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise StrictJsonError(f"{path} has a non-string key")
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


# --------------------------------------------------------------------------- integer helpers


def _strict_int(
    value: object, name: str, *, low: int | None = None, high: int | None = None
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _decimal_int(value: object, name: str, *, signed: bool = False) -> int:
    """Accept a strict int or a canonical base-10 decimal string; return a strict int."""
    if type(value) is int:
        if not signed and value < 0:
            raise ValueError(f"{name} must be non-negative")
        return value
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a decimal string or strict int, got {type(value)}")
    pattern = _SIGNED_DECIMAL_RE if signed else _DECIMAL_RE
    if pattern.fullmatch(value) is None:
        raise ValueError(f"{name} must be a canonical base-10 integer string, got {value!r}")
    return int(value)


def _optional_int(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError(f"{name} must not be a bool")
    return _decimal_int(value, name, signed=True)


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _share_bps(numerator: int, denominator: int) -> int:
    return 0 if denominator <= 0 else (numerator * BPS) // denominator


def assign_split_size_bucket(reth_wei: int) -> int:
    """Return the index into :data:`SIZE_BUCKETS_WEI` for a non-negative rETH amount."""
    amount = _strict_int(reth_wei, "reth_wei", low=0)
    for idx, (lower, upper) in enumerate(SIZE_BUCKETS_WEI):
        if amount >= lower and (upper is None or amount < upper):
            return idx
    raise ValueError(f"reth_wei {amount} outside size buckets")  # pragma: no cover


def _require_mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a JSON object")
    return value


def _require_false_flag(doc: Mapping[str, Any], key: str, name: str) -> None:
    if doc.get(key) is not False:
        raise ValueError(f"{name}.{key} must be false")


# --------------------------------------------------------------------------- panel


@dataclass(frozen=True, slots=True)
class ObservedBurn:
    """One observed mainnet ``TokensBurned`` event with integer units."""

    block_number: int
    log_index: int
    tx_hash: str
    burner: str
    reth_wei: int
    eth_wei: int
    base_fee_wei: int


@dataclass(frozen=True, slots=True)
class ParsedPanel:
    """Validated replayable burns plus provenance and skip counters."""

    burns: tuple[ObservedBurn, ...]
    burns_in_panel: int
    burns_skipped_missing_base_fee: int
    burns_skipped_nonpositive_reth: int
    declared_panel_sha256: str | None
    panel_sha256_verified: bool
    canonical_sha256: str
    from_block: int | None
    to_block: int | None


def parse_burn_panel(panel: Mapping[str, Any], *, verify_panel_sha256: bool = True) -> ParsedPanel:
    """Validate an ``oasis.reth-burn-panel.v1`` mapping and extract replayable burns."""
    doc = _require_mapping(panel, "panel")
    _assert_no_floats(doc, "panel")
    if type(verify_panel_sha256) is not bool:
        raise TypeError("verify_panel_sha256 must be a bool")
    if doc.get("fault") is not None:
        raise ValueError("panel carries a fault; refusing a partial replay")
    declared = doc.get("panel_sha256")
    if declared is not None and (
        not isinstance(declared, str) or _SHA256_RE.fullmatch(declared) is None
    ):
        raise ValueError("panel.panel_sha256 must be a lowercase 64-hex digest")
    # Keep the opt-out for in-memory fixtures. Never change the original or claim verification.
    validated = load_burn_panel(
        doc if verify_panel_sha256 else {**doc, "panel_sha256": compute_panel_sha256(doc)}
    )
    burns: list[ObservedBurn] = []
    missing_base_fee = 0
    nonpositive = 0
    seen_logs: set[tuple[int, int]] = set()
    fees: dict[int, int] = {}
    for entry in validated.burns:
        location = (entry.block_number, entry.log_index)
        if location in seen_logs:
            raise ValueError("duplicate block/log_index in burn panel")
        seen_logs.add(location)
        if entry.base_fee_wei is None:
            missing_base_fee += 1
            continue
        if fees.setdefault(entry.block_number, entry.base_fee_wei) != entry.base_fee_wei:
            raise ValueError("conflicting base_fee_wei within one block")
        if max(entry.reth_wei, entry.eth_wei, entry.base_fee_wei) > UINT256_MAX:
            raise ValueError("burn field exceeds uint256")
        if entry.reth_wei <= 0:
            nonpositive += 1
            continue
        burns.append(
            ObservedBurn(
                block_number=entry.block_number,
                log_index=entry.log_index,
                tx_hash=entry.tx_hash,
                burner=entry.burner,
                reth_wei=entry.reth_wei,
                eth_wei=entry.eth_wei,
                base_fee_wei=entry.base_fee_wei,
            )
        )
    burns.sort(key=lambda b: (b.block_number, b.log_index, b.tx_hash))
    return ParsedPanel(
        burns=tuple(burns),
        burns_in_panel=len(validated.burns),
        burns_skipped_missing_base_fee=missing_base_fee,
        burns_skipped_nonpositive_reth=nonpositive,
        declared_panel_sha256=declared,
        panel_sha256_verified=verify_panel_sha256,
        canonical_sha256=sha256_hex(canonical_json(doc)),
        from_block=validated.from_block,
        to_block=validated.to_block,
    )


# --------------------------------------------------------------------------- probe


@dataclass(frozen=True, slots=True)
class Univ4ProtocolFeeInfo:
    """Resolved pure-integer UniV4 LP fee, packed protocolFee, and effective swap fee."""

    venue: str
    lp_fee_pips: int
    protocol_fee: int
    directional_protocol_fee_pips: int
    swap_fee_pips: int

    def to_dict(self) -> dict[str, int]:
        return {
            "lp_fee_pips": self.lp_fee_pips,
            "protocol_fee": self.protocol_fee,
            "directional_protocol_fee_pips": self.directional_protocol_fee_pips,
            "swap_fee_pips": self.swap_fee_pips,
            "protocol_fee_delta_pips": self.swap_fee_pips - self.lp_fee_pips,
        }


@dataclass(frozen=True, slots=True)
class FrozenOrderbook:
    """Frozen multi-venue CL orderbook snapshot extracted from a tick-bitmap probe report."""

    pools: tuple[Mapping[str, Any], ...]
    tick_deltas_by_venue: Mapping[str, tuple[TickLiquidityDelta, ...]]
    exchange_rate_wad: int
    block_number: int
    block_hash: str
    probe_base_fee_wei: int | None
    report_sha256: str
    report_sha256_verified: bool
    univ4_protocol_fees: Mapping[str, Univ4ProtocolFeeInfo] = dataclasses.field(
        default_factory=dict
    )

    @property
    def venues(self) -> tuple[str, ...]:
        return tuple(str(pool["venue"]) for pool in self.pools)

    @property
    def has_active_protocol_fee(self) -> bool:
        return any(
            info.swap_fee_pips != info.lp_fee_pips for info in self.univ4_protocol_fees.values()
        )

    def without_protocol_fees(self) -> FrozenOrderbook:
        """Return an otherwise-identical orderbook with UniV4 ``protocol_fee = 0`` (legacy)."""
        legacy_pools = tuple(
            {k: v for k, v in pool.items() if k != "protocol_fee"} for pool in self.pools
        )
        legacy_fees = {
            venue: Univ4ProtocolFeeInfo(
                venue=info.venue,
                lp_fee_pips=info.lp_fee_pips,
                protocol_fee=0,
                directional_protocol_fee_pips=0,
                swap_fee_pips=info.lp_fee_pips,
            )
            for venue, info in self.univ4_protocol_fees.items()
        }
        return FrozenOrderbook(
            pools=legacy_pools,
            tick_deltas_by_venue=self.tick_deltas_by_venue,
            exchange_rate_wad=self.exchange_rate_wad,
            block_number=self.block_number,
            block_hash=self.block_hash,
            probe_base_fee_wei=self.probe_base_fee_wei,
            report_sha256=self.report_sha256,
            report_sha256_verified=self.report_sha256_verified,
            univ4_protocol_fees=legacy_fees,
        )

    def tick_deltas_json(self) -> dict[str, list[dict[str, Any]]]:
        return {
            venue: [delta.to_dict() for delta in deltas]
            for venue, deltas in sorted(self.tick_deltas_by_venue.items())
        }


def compute_probe_report_sha256(probe: Mapping[str, Any]) -> str:
    """Recompute a probe ``report_sha256`` (canonical JSON of every other field)."""
    return sha256_hex(canonical_json({k: v for k, v in probe.items() if k != "report_sha256"}))


def _parse_probe_pool(
    index: int, raw: object
) -> tuple[dict[str, Any], Univ4ProtocolFeeInfo | None] | None:
    name = f"probe.pools[{index}]"
    pool = _require_mapping(raw, name)
    if pool.get("usable") is not True:
        return None
    out: dict[str, Any] = {"usable": True}
    for key in _POOL_STR_KEYS:
        if key in pool and pool[key] is not None:
            if not isinstance(pool[key], str) or not pool[key]:
                raise ValueError(f"{name}.{key} must be a non-empty string")
            out[key] = pool[key]
    for key in _POOL_STRICT_INT_KEYS:
        if key in pool and pool[key] is not None:
            out[key] = _strict_int(pool[key], f"{name}.{key}")
    for key in _POOL_INT_STR_KEYS:
        if key in pool and pool[key] is not None:
            out[key] = _decimal_int(pool[key], f"{name}.{key}")
    for required in ("venue", "orientation", "tick", "tick_spacing", "liquidity"):
        if required not in out:
            raise ValueError(f"{name} missing required field {required!r}")

    venue = str(out["venue"])
    orientation = str(out["orientation"])
    if venue not in _PROBE_IDENTITIES:
        raise ValueError(f"{name} unknown rETH venue identity")
    resolved_protocol, address, pool_id, spacing = _PROBE_IDENTITIES[venue]
    if (
        pool.get("address") != address
        or out.get("pool_id") != pool_id
        or out.get("protocol", resolved_protocol) != resolved_protocol
        or orientation != DEFAULT_VENUE_ORIENTATIONS[venue]
        or out["tick_spacing"] != spacing
        or (
            resolved_protocol == "univ3"
            and out.get("fee_pips") != int(venue.removeprefix("univ3_"))
        )
        or (resolved_protocol == "ekubo" and out.get("fee_u64") != EKUBO_ETH_RETH_FEE_U64)
    ):
        raise ValueError(f"{name} mismatched rETH venue identity")
    out["protocol"] = resolved_protocol

    protocol_fee = parse_optional_univ4_protocol_fee(
        pool.get("protocol_fee"), f"{name}.protocol_fee"
    )
    if resolved_protocol != "univ4":
        if protocol_fee != 0:
            raise ValueError(f"{name}.protocol_fee is only supported for univ4 pools")
        return out, None

    if "fee_pips" not in out:
        raise ValueError(f"{name} missing required field 'fee_pips'")
    lp_fee = int(out["fee_pips"])
    raw_lp_fee = pool.get("lp_fee_pips")
    if raw_lp_fee is not None:
        declared_lp = _strict_int(raw_lp_fee, f"{name}.lp_fee_pips", low=0)
        if declared_lp != lp_fee:
            raise ValueError(f"{name}.lp_fee_pips ({declared_lp}) != fee_pips ({lp_fee})")
    swap_fee = resolve_univ4_pool_swap_fee_pips(
        venue=venue,
        protocol="univ4",
        orientation=orientation,
        lp_fee_pips=lp_fee,
        protocol_fee=protocol_fee,
    )
    raw_swap_fee = pool.get("swap_fee_pips")
    if raw_swap_fee is not None:
        declared_swap = _strict_int(raw_swap_fee, f"{name}.swap_fee_pips", low=0)
        if declared_swap != swap_fee:
            raise ValueError(
                f"{name}.swap_fee_pips ({declared_swap}) != resolved swap_fee ({swap_fee})"
            )
    if protocol_fee > 0:
        # Keep fee_pips as raw LP fee and pass protocol_fee separately to Python and Rust
        # so both engines apply calculate_univ4_swap_fee once with zero double-counting.
        out["protocol_fee"] = protocol_fee
    dir_proto = (
        protocol_fee & UNIV4_PROTOCOL_FEE_MASK
        if orientation == "eth_reth"
        else (protocol_fee >> 12) & UNIV4_PROTOCOL_FEE_MASK
    )
    return out, Univ4ProtocolFeeInfo(
        venue=venue,
        lp_fee_pips=lp_fee,
        protocol_fee=protocol_fee,
        directional_protocol_fee_pips=dir_proto,
        swap_fee_pips=swap_fee,
    )


def parse_probe_orderbook(
    probe: Mapping[str, Any], *, verify_report_sha256: bool = True
) -> FrozenOrderbook:
    """Validate an ``oasis.reth-cl-tick-bitmap-probe.v1`` report and freeze its orderbook."""
    doc = _require_mapping(probe, "probe")
    _assert_no_floats(doc, "probe")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    if doc.get("schema") != PROBE_SCHEMA:
        raise ValueError(f"probe.schema must be {PROBE_SCHEMA!r}")
    if doc.get("chain_id") != MAINNET_CHAIN_ID or type(doc.get("chain_id")) is not int:
        raise ValueError("probe.chain_id must be Ethereum Mainnet (1)")
    if doc.get("fault") is not None:
        raise ValueError("probe report carries a fault; refusing a partial orderbook")
    _require_false_flag(doc, "execution_eligible", "probe")
    _require_false_flag(doc, "release_permitted", "probe")
    report_sha = doc.get("report_sha256")
    if not isinstance(report_sha, str) or _SHA256_RE.fullmatch(report_sha) is None:
        raise ValueError("probe.report_sha256 must be a lowercase 64-hex digest")
    verified = False
    if verify_report_sha256:
        if compute_probe_report_sha256(doc) != report_sha:
            raise ValueError("probe.report_sha256 does not match canonical report content")
        verified = True
    block = _require_mapping(doc.get("block"), "probe.block")
    block_number = _strict_int(block.get("block_number"), "probe.block.block_number", low=0)
    block_hash = block.get("block_hash")
    if not isinstance(block_hash, str) or _HASH32_RE.fullmatch(block_hash) is None:
        raise ValueError("probe.block.block_hash must be a lowercase 32-byte hash")
    raw_fee = block.get("base_fee_wei")
    probe_fee = None if raw_fee is None else _decimal_int(raw_fee, "probe.block.base_fee_wei")
    rate = _decimal_int(doc.get("exchange_rate_wad"), "probe.exchange_rate_wad")
    _strict_int(rate, "probe.exchange_rate_wad", low=1, high=UINT256_MAX)
    raw_pools = doc.get("pools")
    if not isinstance(raw_pools, list):
        raise TypeError("probe.pools must be a list")
    pools: list[dict[str, Any]] = []
    univ4_protocol_fees: dict[str, Univ4ProtocolFeeInfo] = {}
    seen: set[str] = set()
    for idx, raw_pool in enumerate(raw_pools):
        parsed_item = _parse_probe_pool(idx, raw_pool)
        if parsed_item is None:
            continue
        parsed, proto_info = parsed_item
        venue = str(parsed["venue"])
        if venue in seen:
            raise ValueError(f"duplicate usable probe venue {venue!r}")
        seen.add(venue)
        pools.append(parsed)
        if proto_info is not None:
            univ4_protocol_fees[venue] = proto_info
    if not pools:
        raise ValueError("probe has no usable pools")
    pools.sort(key=lambda pool: str(pool["venue"]))
    raw_deltas = _require_mapping(doc.get("tick_deltas_by_venue"), "probe.tick_deltas_by_venue")
    deltas: dict[str, tuple[TickLiquidityDelta, ...]] = {}
    for venue, items in sorted(raw_deltas.items()):
        if not isinstance(items, list):
            raise TypeError(f"probe.tick_deltas_by_venue[{venue!r}] must be a list")
        parsed_deltas: list[TickLiquidityDelta] = []
        for jdx, raw_delta in enumerate(items):
            name = f"probe.tick_deltas_by_venue[{venue!r}][{jdx}]"
            entry = _require_mapping(raw_delta, name)
            if set(entry) != {"tick", "liquidity_net"}:
                raise ValueError(f"{name} must have exactly 'tick' and 'liquidity_net'")
            parsed_deltas.append(
                TickLiquidityDelta(
                    tick=_strict_int(entry["tick"], f"{name}.tick"),
                    liquidity_net=_decimal_int(
                        entry["liquidity_net"], f"{name}.liquidity_net", signed=True
                    ),
                )
            )
        ticks = [d.tick for d in parsed_deltas]
        if ticks != sorted(set(ticks)):
            raise ValueError(f"probe.tick_deltas_by_venue[{venue!r}] must be strictly ascending")
        deltas[venue] = tuple(parsed_deltas)
    return FrozenOrderbook(
        pools=tuple(pools),
        tick_deltas_by_venue=deltas,
        exchange_rate_wad=rate,
        block_number=block_number,
        block_hash=block_hash,
        probe_base_fee_wei=probe_fee,
        report_sha256=report_sha,
        report_sha256_verified=verified,
        univ4_protocol_fees=dict(sorted(univ4_protocol_fees.items())),
    )


# --------------------------------------------------------------------------- bribe bands


@dataclass(frozen=True, slots=True)
class BribeBands:
    """Per-``baseFee``-band builder payment bps of ETH redeemed (6 canonical bands)."""

    source: str
    quantile: str | None
    bps_by_band: tuple[int, ...]
    samples_by_band: tuple[int, ...]
    levels_by_band: tuple[str, ...]
    trace_sha256: str | None
    traces_used: int
    trace_tx_hashes: frozenset[str] = frozenset()
    trace_last_block: int | None = None

    def __post_init__(self) -> None:
        count = len(BASE_FEE_BAND_LABELS)
        if not (
            len(self.bps_by_band) == len(self.samples_by_band) == len(self.levels_by_band) == count
        ):
            raise ValueError(f"bribe bands must cover exactly {count} baseFee bands")
        for idx, bps in enumerate(self.bps_by_band):
            _strict_int(bps, f"bps_by_band[{idx}]", low=0, high=BPS)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "quantile": self.quantile,
            "trace_sha256": self.trace_sha256,
            "traces_used": self.traces_used,
            "bands": [
                {
                    "base_fee_band": label,
                    "builder_payment_bps": self.bps_by_band[idx],
                    "samples": self.samples_by_band[idx],
                    "level": self.levels_by_band[idx],
                }
                for idx, label in enumerate(BASE_FEE_BAND_LABELS)
            ],
        }


def calibrate_bribe_bands(
    bribe_traces: Mapping[str, Any] | None = None,
    *,
    quantile: str = DEFAULT_BRIBE_QUANTILE,
    static_bribe_bps: int | None = None,
) -> BribeBands:
    """Return 6-band builder payment bps from retained traces, or one static bps value."""
    count = len(BASE_FEE_BAND_LABELS)
    if bribe_traces is not None and static_bribe_bps is not None:
        raise ValueError("pass either bribe_traces or static_bribe_bps, not both")
    if bribe_traces is None:
        bps = DEFAULT_STATIC_BRIBE_BPS if static_bribe_bps is None else static_bribe_bps
        _strict_int(bps, "static_bribe_bps", low=0, high=BPS)
        return BribeBands(
            source="static",
            quantile=None,
            bps_by_band=(bps,) * count,
            samples_by_band=(0,) * count,
            levels_by_band=("static",) * count,
            trace_sha256=None,
            traces_used=0,
        )
    doc = _require_mapping(bribe_traces, "bribe_traces")
    _assert_no_floats(doc, "bribe_traces")
    if doc.get("schema") != BRIBE_TRACES_SCHEMA:
        raise ValueError(f"bribe_traces.schema must be {BRIBE_TRACES_SCHEMA!r}")
    try:
        q = BribeQuantile(quantile)
    except ValueError as exc:
        raise ValueError(f"unsupported bribe quantile {quantile!r}") from exc
    dataset = load_bribe_traces(doc)
    model = fit_bribe_model(dataset, allow_partial=False)
    class_cell = model.find_class_marginal(BurnerClass.INVENTORY_LIKE)
    bps_list: list[int] = []
    samples: list[int] = []
    levels: list[str] = []
    for band in BASE_FEE_BAND_LABELS:
        cell = model.find_cell(BurnerClass.INVENTORY_LIKE, band)
        chosen = None
        for candidate in (cell, class_cell, model.global_cell):
            value = candidate.builder_payment_bps_of_eth_redeemed.quantile(q)
            if value is not None:
                chosen = (value, candidate.n, candidate.level.value)
                break
        if chosen is None:
            raise ValueError("bribe traces contain no builder_payment_bps samples")
        bps_list.append(min(BPS, max(0, chosen[0])))
        samples.append(chosen[1])
        levels.append(chosen[2])
    return BribeBands(
        source="empirical_bribe_traces",
        quantile=q.value,
        bps_by_band=tuple(bps_list),
        samples_by_band=tuple(samples),
        levels_by_band=tuple(levels),
        trace_sha256=dataset.trace_sha256,
        traces_used=len(dataset.traces),
        trace_tx_hashes=frozenset(t.tx_hash for t in dataset.traces),
        trace_last_block=max(t.block_number for t in dataset.traces),
    )


# --------------------------------------------------------------------------- route outcomes


@dataclass(frozen=True, slots=True)
class RouteOutcome(MultiVenueSplitPlan):
    """Reuse the router's accounting invariants for every Python and Rust result."""

    def legs_summary(self) -> list[str]:
        return [f"{leg.venue}:{leg.reth_out_wei}" for leg in self.legs]


def _required_int(value: object, name: str) -> int:
    parsed = _optional_int(value, name)
    if parsed is None:
        raise ValueError(f"{name} must not be null")
    return parsed


def outcome_from_plan_dict(raw: Mapping[str, Any], name: str = "plan") -> RouteOutcome:
    """Normalize a ``MultiVenueSplitPlan.to_dict()`` or decoded Rust plan into a RouteOutcome."""
    plan = _require_mapping(raw, name)
    if plan.get("execution_eligible") is not False or plan.get("release_permitted") is not False:
        raise ValueError(f"{name} violated fail-closed execution flags")
    feasible = plan.get("feasible")
    is_split = plan.get("is_split")
    if not isinstance(feasible, bool) or not isinstance(is_split, bool):
        raise TypeError(f"{name}.feasible and {name}.is_split must be bools")
    raw_legs = plan.get("legs")
    if not isinstance(raw_legs, list):
        raise TypeError(f"{name}.legs must be a list")
    legs: list[VenueSplitLeg] = []
    for idx, raw_leg in enumerate(raw_legs):
        leg = _require_mapping(raw_leg, f"{name}.legs[{idx}]")
        venue = leg.get("venue")
        protocol = leg.get("protocol")
        if not isinstance(venue, str) or not isinstance(protocol, str):
            raise TypeError(f"{name}.legs[{idx}] venue/protocol must be strings")
        legs.append(
            VenueSplitLeg(
                venue=venue,
                protocol=protocol,
                reth_out_wei=_required_int(leg.get("reth_out_wei"), "leg.reth_out_wei"),
                eth_in_wei=_required_int(leg.get("eth_in_wei"), "leg.eth_in_wei"),
                effective_cost_wad=_required_int(
                    leg.get("effective_cost_wad"), "leg.effective_cost_wad"
                ),
                marginal_gas_wei=_required_int(leg.get("marginal_gas_wei"), "leg.marginal_gas"),
                ticks_crossed=_strict_int(leg.get("ticks_crossed"), "leg.ticks_crossed", low=0),
            )
        )
    reasons = plan.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        raise TypeError(f"{name}.reasons must be a list of strings")
    best_venue = plan.get("best_single_venue")
    if best_venue is not None and not isinstance(best_venue, str):
        raise TypeError(f"{name}.best_single_venue must be a string or null")
    spread = plan.get("spread_bps")
    if spread is not None:
        _strict_int(spread, f"{name}.spread_bps")
    outcome = RouteOutcome(
        total_reth_out_wei=_required_int(plan.get("total_reth_out_wei"), "total_reth_out_wei"),
        feasible=feasible,
        legs=tuple(legs),
        total_eth_in_wei=_optional_int(plan.get("total_eth_in_wei"), "total_eth_in_wei"),
        total_extra_gas_wei=_required_int(plan.get("total_extra_gas_wei"), "total_extra_gas"),
        total_all_in_cost_wei=_optional_int(plan.get("total_all_in_cost_wei"), "all_in_cost"),
        effective_cost_wad=_optional_int(plan.get("effective_cost_wad"), "effective_cost_wad"),
        spread_bps=spread,
        best_single_venue=best_venue,
        best_single_all_in_cost_wei=_optional_int(
            plan.get("best_single_all_in_cost_wei"), "best_single_all_in_cost_wei"
        ),
        savings_vs_best_single_wei=_required_int(
            plan.get("savings_vs_best_single_wei"), "savings_vs_best_single_wei"
        ),
        is_split=is_split,
        reasons=tuple(reasons),
    )
    if (best_venue is None) != (outcome.best_single_all_in_cost_wei is None):
        raise ValueError("incomplete single-venue benchmark")
    if (
        outcome.feasible
        and not outcome.is_split
        and (
            best_venue != outcome.legs[0].venue
            or outcome.best_single_all_in_cost_wei != outcome.total_all_in_cost_wei
        )
    ):
        raise ValueError("single-venue plan must equal its benchmark")
    if not outcome.feasible and best_venue is not None:
        raise ValueError("infeasible route has a single-venue benchmark")
    for cost in (outcome.total_all_in_cost_wei, outcome.best_single_all_in_cost_wei):
        if cost is not None:
            _strict_int(cost, "route cost", high=UINT256_MAX)
    return outcome


def outcome_mismatch_fields(left: RouteOutcome, right: RouteOutcome) -> list[str]:
    """Return the names of RouteOutcome fields that differ (empty means 0-wei parity)."""
    return [
        field.name
        for field in dataclasses.fields(RouteOutcome)
        if getattr(left, field.name) != getattr(right, field.name)
    ]


class _RouteEngine:
    """Evaluates single-tick and bitmap multi-tick ladders via Python or the Rust kernel."""

    def __init__(
        self,
        book: FrozenOrderbook,
        *,
        route_gas: SplitRouteGas,
        max_legs: int,
        perf_counter_ns: Callable[[], int],
    ) -> None:
        self.book = book
        self.route_gas = route_gas
        self.max_legs = max_legs
        self.perf_counter_ns = perf_counter_ns
        self._pools = [dict(pool) for pool in book.pools]
        self._deltas_json = book.tick_deltas_json()
        self.python_ns = 0
        self.python_routes = 0
        self.rust_ns = 0
        self.rust_routes = 0
        self.rust_requests = 0
        self.rust_batched_ladder_calls = 0

    def python_ladder(
        self, base_fee_wei: int, sizes: Sequence[int], mode: str
    ) -> tuple[RouteOutcome, ...]:
        deltas = None if mode == MODE_SINGLE_TICK else self.book.tick_deltas_by_venue
        started = self.perf_counter_ns()
        plans = build_multivenue_split_ladder(
            self._pools,
            self.book.exchange_rate_wad,
            base_fee_wei,
            probe_sizes_reth_wei=tuple(sizes),
            route_gas=self.route_gas,
            max_legs=self.max_legs,
            tick_deltas_by_venue=deltas,
        )
        self.python_ns += max(0, self.perf_counter_ns() - started)
        self.python_routes += len(plans)
        return tuple(
            outcome_from_plan_dict(plan.to_dict(), f"python.{mode}[{idx}]")
            for idx, plan in enumerate(plans)
        )

    def rust_ladder(
        self, kernel: ClSplitKernel, base_fee_wei: int, sizes: Sequence[int], mode: str
    ) -> tuple[RouteOutcome, ...]:
        batched_capable = _supports_batched_ladder(kernel)
        tick_deltas = {} if mode == MODE_SINGLE_TICK else self._deltas_json
        outcomes: list[RouteOutcome] = []
        for offset in range(0, len(sizes), MAX_RUST_LADDER_BATCH_SIZE):
            chunk = sizes[offset : offset + MAX_RUST_LADDER_BATCH_SIZE]
            request: dict[str, Any] = {
                "exchange_rate_wad": self.book.exchange_rate_wad,
                "base_fee_wei": base_fee_wei,
                "pools": self._pools,
                "probe_sizes_reth_wei": list(chunk),
                "route_gas": dataclasses.asdict(self.route_gas),
                "tick_deltas_by_venue": tick_deltas,
            }
            if self.max_legs != DEFAULT_MAX_LEGS:
                request["max_legs"] = self.max_legs
            started = self.perf_counter_ns()
            if len(chunk) > 1 and batched_capable and isinstance(kernel, _BatchedClSplitKernel):
                response = kernel.optimize_cl_split_ladder(request)
                self.rust_batched_ladder_calls += 1
            else:
                response = kernel.optimize_cl_split(request)
            self.rust_ns += max(0, self.perf_counter_ns() - started)
            self.rust_requests += 1
            if (
                response.get("execution_eligible") is not False
                or response.get("release_permitted") is not False
                or _required_int(response.get("base_fee_wei"), "base_fee_wei") != base_fee_wei
                or _required_int(response.get("exchange_rate_wad"), "exchange_rate_wad")
                != self.book.exchange_rate_wad
            ):
                raise ValueError("Rust ladder response disagrees with the request")
            ladder = response.get("ladder")
            if not isinstance(ladder, list) or len(ladder) != len(chunk):
                raise ValueError("Rust split kernel returned a malformed ladder")
            self.rust_routes += len(ladder)
            for idx, plan in enumerate(ladder):
                outcome = outcome_from_plan_dict(plan, f"rust.{mode}[{offset + idx}]")
                if outcome.feasible:
                    legs = outcome.legs
                    if len(legs) > self.max_legs or len({leg.venue for leg in legs}) != len(legs):
                        raise ValueError("Rust ladder returned too many or duplicated legs")
                    if (
                        outcome.best_single_venue is not None
                        and outcome.best_single_venue not in self.book.venues
                    ):
                        raise ValueError("Rust ladder returned a foreign single-venue benchmark")
                    if any(
                        leg.venue not in self.book.venues
                        or leg.protocol != _PROBE_IDENTITIES[leg.venue][0]
                        for leg in legs
                    ):
                        raise ValueError("Rust ladder returned a foreign venue or protocol")
                    units = self.route_gas.leg_units(len(legs), legs[0].protocol)
                    if tuple(leg.marginal_gas_wei for leg in legs) != tuple(
                        u * base_fee_wei for u in units
                    ):
                        raise ValueError("Rust ladder returned inconsistent gas charges")
                outcomes.append(outcome)
        return tuple(outcomes)


# --------------------------------------------------------------------------- per-burn replay


@dataclass(frozen=True, slots=True)
class BurnReplay:
    """Counterfactual replay of one observed burn across the frozen orderbook."""

    burn: ObservedBurn
    size_bucket: int
    base_fee_band: int
    redeem_eth_wei: int
    bribe_bps: int
    bribe_wei: int
    single_tick: RouteOutcome
    bitmap: RouteOutcome
    single_tick_net_wei: int | None
    bitmap_net_wei: int | None
    bitmap_atomic_gas: int | None
    inventory_basis_bps: int | None
    inventory_eligible: bool
    inventory_net_wei: int | None
    selected_regime: str
    selected_net_wei: int | None

    @property
    def rescued(self) -> bool:
        return (not self.single_tick.feasible) and self.bitmap.feasible

    @property
    def bitmap_savings_vs_single_tick_wei(self) -> int | None:
        if (
            self.single_tick.total_all_in_cost_wei is None
            or self.bitmap.total_all_in_cost_wei is None
        ):
            return None
        return self.single_tick.total_all_in_cost_wei - self.bitmap.total_all_in_cost_wei

    @property
    def split_beats_single(self) -> bool:
        return (
            self.bitmap.feasible
            and self.bitmap.is_split
            and self.bitmap.best_single_all_in_cost_wei is not None
            and self.bitmap.savings_vs_best_single_wei > 0
        )

    def to_row(self) -> dict[str, Any]:
        savings = self.bitmap_savings_vs_single_tick_wei
        return {
            "block_number": self.burn.block_number,
            "log_index": self.burn.log_index,
            "tx_hash": self.burn.tx_hash,
            "burner": self.burn.burner,
            "reth_wei": str(self.burn.reth_wei),
            "observed_eth_wei": str(self.burn.eth_wei),
            "base_fee_wei": str(self.burn.base_fee_wei),
            "base_fee_band": BASE_FEE_BAND_LABELS[self.base_fee_band],
            "size_bucket": SIZE_BUCKET_LABELS[self.size_bucket],
            "frozen_redeem_eth_wei": str(self.redeem_eth_wei),
            "bribe_bps": self.bribe_bps,
            "bribe_wei": str(self.bribe_wei),
            "single_tick_feasible": self.single_tick.feasible,
            "single_tick_legs": len(self.single_tick.legs),
            "single_tick_eth_in_wei": _opt_str(self.single_tick.total_eth_in_wei),
            "single_tick_gas_cost_wei": (
                str(self.single_tick.total_extra_gas_wei) if self.single_tick.feasible else None
            ),
            "single_tick_all_in_cost_wei": _opt_str(self.single_tick.total_all_in_cost_wei),
            "single_tick_net_wei": _opt_str(self.single_tick_net_wei),
            "bitmap_feasible": self.bitmap.feasible,
            "bitmap_legs": len(self.bitmap.legs),
            "legs_summary": self.bitmap.legs_summary(),
            "bitmap_all_in_cost_wei": _opt_str(self.bitmap.total_all_in_cost_wei),
            "bitmap_eth_in_wei": _opt_str(self.bitmap.total_eth_in_wei),
            "bitmap_gas_cost_wei": (
                str(self.bitmap.total_extra_gas_wei) if self.bitmap.feasible else None
            ),
            "best_single_all_in_cost_wei": _opt_str(self.bitmap.best_single_all_in_cost_wei),
            "inventory_basis_bps": self.inventory_basis_bps,
            "bitmap_spread_bps": self.bitmap.spread_bps,
            "bitmap_atomic_gas": self.bitmap_atomic_gas,
            "bitmap_net_wei": _opt_str(self.bitmap_net_wei),
            "rescued": self.rescued,
            "split_savings_vs_single_wei": str(self.bitmap.savings_vs_best_single_wei),
            "bitmap_savings_vs_single_tick_wei": _opt_str(savings),
            "inventory_eligible": self.inventory_eligible,
            "inventory_net_wei": _opt_str(self.inventory_net_wei),
            "selected_regime": self.selected_regime,
            "selected_net_wei": _opt_str(self.selected_net_wei),
        }


def _opt_str(value: int | None) -> str | None:
    return None if value is None else str(value)


def _regime_for_legs(legs: int) -> str:
    if legs <= 1:
        return REGIME_SINGLE_ATOMIC
    if legs == 2:
        return REGIME_DUAL_SPLIT
    return REGIME_TRI_SPLIT


@dataclass(frozen=True, slots=True)
class GasParams:
    route_gas: SplitRouteGas
    inventory_1d_gas: int
    inventory_cap_reth_wei: int
    max_basis_stress_bps: int


def replay_burn(
    burn: ObservedBurn,
    *,
    single_tick: RouteOutcome,
    bitmap: RouteOutcome,
    exchange_rate_wad: int,
    bands: BribeBands,
    gas: GasParams,
) -> BurnReplay:
    """Compute single-tick, bitmap multi-tick, and light-inventory nets and pick a regime."""
    fee = burn.base_fee_wei
    redeem = _strict_int(
        (burn.reth_wei * exchange_rate_wad) // WAD, "redeem_eth_wei", low=0, high=UINT256_MAX
    )
    band = assign_base_fee_band(fee)
    bribe_bps = bands.bps_by_band[band]
    bribe = _ceil_div(redeem * bribe_bps, BPS)

    def _atomic_net(outcome: RouteOutcome) -> tuple[int | None, int | None]:
        if not outcome.feasible or outcome.total_all_in_cost_wei is None:
            return None, None
        units = gas.route_gas.units(len(outcome.legs), outcome.legs[0].protocol)
        if outcome.total_extra_gas_wei != units * fee:
            raise ValueError("atomic gas charge disagrees with the ranked route")
        cost = _strict_int(outcome.total_all_in_cost_wei + bribe, "atomic cost", high=UINT256_MAX)
        return redeem - cost, units

    single_net, _ = _atomic_net(single_tick)
    bitmap_net, bitmap_gas = _atomic_net(bitmap)

    # The inventory stress limit measures the DEX basis. Atomic gas cannot relax it.
    inventory_basis = None
    if bitmap.feasible and bitmap.total_eth_in_wei is not None:
        value = exchange_rate_wad * burn.reth_wei
        # Ceiling preserves the exact rational comparison against an integer upper bound.
        inventory_basis = _ceil_div((value - bitmap.total_eth_in_wei * WAD) * BPS, value)
    inventory_eligible = (
        burn.reth_wei <= gas.inventory_cap_reth_wei
        and inventory_basis is not None
        and inventory_basis <= gas.max_basis_stress_bps
    )
    inventory_net: int | None = None
    if inventory_eligible and bitmap.total_eth_in_wei is not None:
        cost = bitmap.total_eth_in_wei + gas.inventory_1d_gas * fee + bribe
        inventory_net = redeem - _strict_int(cost, "inventory cost", high=UINT256_MAX)

    candidates: list[tuple[int, int, str]] = []
    if bitmap_net is not None:
        regime = _regime_for_legs(len(bitmap.legs))
        candidates.append((bitmap_net, _REGIME_TIE_PREFERENCE[regime], regime))
    if inventory_net is not None:
        candidates.append(
            (inventory_net, _REGIME_TIE_PREFERENCE[REGIME_LIGHT_INVENTORY], REGIME_LIGHT_INVENTORY)
        )
    selected_regime = REGIME_UNPROFITABLE
    selected_net: int | None = None
    if candidates:
        best_net, _, best_regime = max(candidates)
        selected_net = best_net
        if best_net > 0:
            selected_regime = best_regime
    return BurnReplay(
        burn=burn,
        size_bucket=assign_split_size_bucket(burn.reth_wei),
        base_fee_band=band,
        redeem_eth_wei=redeem,
        bribe_bps=bribe_bps,
        bribe_wei=bribe,
        single_tick=single_tick,
        bitmap=bitmap,
        single_tick_net_wei=single_net,
        bitmap_net_wei=bitmap_net,
        bitmap_atomic_gas=bitmap_gas,
        inventory_basis_bps=inventory_basis,
        inventory_eligible=inventory_eligible,
        inventory_net_wei=inventory_net,
        selected_regime=selected_regime,
        selected_net_wei=selected_net,
    )


# --------------------------------------------------------------------------- aggregation


def _regime_counter_dict(counter: Counter[str]) -> dict[str, int]:
    return {regime: counter.get(regime, 0) for regime in REGIMES}


def _aggregate_core(replays: Sequence[BurnReplay]) -> dict[str, Any]:
    regimes: Counter[str] = Counter(r.selected_regime for r in replays)
    bitmap_savings = 0
    split_savings = 0
    selected_profit = 0
    for r in replays:
        delta = r.bitmap_savings_vs_single_tick_wei
        if delta is not None:
            bitmap_savings += delta
        if r.bitmap.feasible:
            split_savings += r.bitmap.savings_vs_best_single_wei
        if r.selected_regime != REGIME_UNPROFITABLE and r.selected_net_wei is not None:
            selected_profit += r.selected_net_wei
    return {
        "burns": len(replays),
        "total_reth_wei": str(sum(r.burn.reth_wei for r in replays)),
        "single_tick_feasible_burns": sum(1 for r in replays if r.single_tick.feasible),
        "bitmap_feasible_burns": sum(1 for r in replays if r.bitmap.feasible),
        "bitmap_rescued_megaburns": sum(1 for r in replays if r.rescued),
        "split_beats_single_burns": sum(1 for r in replays if r.split_beats_single),
        "dual_split_burns": sum(
            1 for r in replays if r.bitmap.feasible and len(r.bitmap.legs) == 2
        ),
        "tri_split_burns": sum(1 for r in replays if r.bitmap.feasible and len(r.bitmap.legs) >= 3),
        "total_bitmap_cost_savings_wei": str(bitmap_savings),
        "total_split_vs_single_venue_savings_wei": str(split_savings),
        "total_selected_net_profit_wei": str(selected_profit),
        "regime_counts": _regime_counter_dict(regimes),
    }


def _aggregate_totals(replays: Sequence[BurnReplay], parsed: ParsedPanel) -> dict[str, Any]:
    core = _aggregate_core(replays)
    rescued = [r.burn.reth_wei for r in replays if r.rescued]
    return {
        "burns_in_panel": parsed.burns_in_panel,
        "total_burns_replayed": core.pop("burns"),
        "burns_skipped_missing_base_fee": parsed.burns_skipped_missing_base_fee,
        "burns_skipped_nonpositive_reth": parsed.burns_skipped_nonpositive_reth,
        **core,
        "total_rescued_burn_reth_wei": str(sum(rescued)),
        "largest_rescued_burn_reth_wei": str(max(rescued, default=0)),
    }


def _aggregate_by_size(replays: Sequence[BurnReplay]) -> list[dict[str, Any]]:
    grouped: dict[int, list[BurnReplay]] = defaultdict(list)
    for r in replays:
        grouped[r.size_bucket].append(r)
    rows: list[dict[str, Any]] = []
    for idx, label in enumerate(SIZE_BUCKET_LABELS):
        lower, upper = SIZE_BUCKETS_WEI[idx]
        rows.append(
            {
                "size_bucket": label,
                "lower_reth_wei": str(lower),
                "upper_reth_wei": None if upper is None else str(upper),
                **_aggregate_core(grouped.get(idx, [])),
            }
        )
    return rows


def _aggregate_by_band(replays: Sequence[BurnReplay], bands: BribeBands) -> list[dict[str, Any]]:
    grouped: dict[int, list[BurnReplay]] = defaultdict(list)
    for r in replays:
        grouped[r.base_fee_band].append(r)
    rows: list[dict[str, Any]] = []
    for idx, label in enumerate(BASE_FEE_BAND_LABELS):
        items = grouped.get(idx, [])
        core = _aggregate_core(items)
        counts = core["regime_counts"]
        inventory = counts[REGIME_LIGHT_INVENTORY]
        atomic = sum(counts[regime] for regime in ATOMIC_REGIMES)
        rows.append(
            {
                "base_fee_band": label,
                "builder_payment_bps": bands.bps_by_band[idx],
                "bribe_samples": bands.samples_by_band[idx],
                "bribe_level": bands.levels_by_band[idx],
                "light_inventory_burns": inventory,
                "atomic_or_split_burns": atomic,
                "unprofitable_or_infeasible_burns": counts[REGIME_UNPROFITABLE],
                "light_inventory_share_bps": _share_bps(inventory, len(items)),
                "atomic_or_split_share_bps": _share_bps(atomic, len(items)),
                **core,
            }
        )
    return rows


def _top_burn_row(r: BurnReplay) -> dict[str, Any]:
    savings = r.bitmap_savings_vs_single_tick_wei
    return {
        "block_number": r.burn.block_number,
        "tx_hash": r.burn.tx_hash,
        "log_index": r.burn.log_index,
        "burner": r.burn.burner,
        "reth_wei": str(r.burn.reth_wei),
        "base_fee_wei": str(r.burn.base_fee_wei),
        "size_bucket": SIZE_BUCKET_LABELS[r.size_bucket],
        "single_tick_feasible": r.single_tick.feasible,
        "bitmap_feasible": r.bitmap.feasible,
        "rescued": r.rescued,
        "legs_summary": r.bitmap.legs_summary(),
        "split_savings_vs_single_wei": str(r.bitmap.savings_vs_best_single_wei),
        "bitmap_savings_vs_single_tick_wei": _opt_str(savings),
        "selected_regime": r.selected_regime,
        "selected_net_wei": _opt_str(r.selected_net_wei),
    }


def _top_burns(replays: Sequence[BurnReplay]) -> list[dict[str, Any]]:
    ordered = sorted(
        replays,
        key=lambda r: (-r.burn.reth_wei, r.burn.block_number, r.burn.log_index, r.burn.tx_hash),
    )
    return [_top_burn_row(r) for r in ordered[:TOP_BURNS_LIMIT]]


# --------------------------------------------------------------------------- orchestration


def _parity_sample_keys(keys: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Deterministic stratified sample: min+max key per size bucket plus the top largest keys."""
    ordered = sorted(set(keys))
    picked: set[tuple[int, int]] = set()
    by_bucket: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for key in ordered:
        by_bucket[assign_split_size_bucket(key[0])].append(key)
    for items in by_bucket.values():
        picked.add(items[0])
        picked.add(items[-1])
    largest = sorted(ordered, key=lambda k: (-k[0], k[1]))
    picked.update(largest[:PARITY_TOP_LARGEST])
    return sorted(picked)


def seal_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sealed report with forced shadow flags and deterministic ``report_sha256``."""
    report = {key: value for key, value in fields.items() if key != "report_sha256"}
    report["schema"] = REPORT_SCHEMA
    report["frozen_orderbook_counterfactual"] = True
    report["shadow_only"] = True
    report["out_of_sample_eligible"] = False
    report["execution_eligible"] = False
    report["release_permitted"] = False
    report["rpc_cost_usd"] = "0"
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def _aggregate_protocol_fee_impact(
    book: FrozenOrderbook,
    replays: Sequence[BurnReplay],
    legacy_replays: Sequence[BurnReplay],
    totals: Mapping[str, Any],
    legacy_totals: Mapping[str, Any],
) -> dict[str, Any]:
    burns_with_route_change = 0
    burns_with_leg_count_change = 0
    burns_with_regime_change = 0
    burns_with_cost_increase = 0
    total_cost_increase_wei = 0
    max_single_burn_cost_increase_wei = 0
    for cur, leg in zip(replays, legacy_replays, strict=True):
        if (
            cur.bitmap.feasible != leg.bitmap.feasible
            or cur.bitmap.legs_summary() != leg.bitmap.legs_summary()
        ):
            burns_with_route_change += 1
        if cur.bitmap.feasible != leg.bitmap.feasible or len(cur.bitmap.legs) != len(
            leg.bitmap.legs
        ):
            burns_with_leg_count_change += 1
        if cur.selected_regime != leg.selected_regime:
            burns_with_regime_change += 1
        if (
            cur.bitmap.total_all_in_cost_wei is not None
            and leg.bitmap.total_all_in_cost_wei is not None
        ):
            delta_cost = cur.bitmap.total_all_in_cost_wei - leg.bitmap.total_all_in_cost_wei
            total_cost_increase_wei += delta_cost
            if delta_cost > 0:
                burns_with_cost_increase += 1
                if delta_cost > max_single_burn_cost_increase_wei:
                    max_single_burn_cost_increase_wei = delta_cost

    cur_profit = int(totals["total_selected_net_profit_wei"])
    leg_profit = int(legacy_totals["total_selected_net_profit_wei"])
    return {
        "univ4_protocol_fee_pips_by_venue": {
            venue: info.to_dict() for venue, info in sorted(book.univ4_protocol_fees.items())
        },
        "burns_compared": len(replays),
        "burns_with_route_change": burns_with_route_change,
        "burns_with_leg_count_change": burns_with_leg_count_change,
        "burns_with_regime_change": burns_with_regime_change,
        "burns_with_cost_increase": burns_with_cost_increase,
        "total_cost_increase_wei": str(total_cost_increase_wei),
        "max_single_burn_cost_increase_wei": str(max_single_burn_cost_increase_wei),
        "legacy_lp_fee_only_selected_net_profit_wei": str(leg_profit),
        "with_protocol_fee_selected_net_profit_wei": str(cur_profit),
        "selected_net_profit_delta_wei": str(cur_profit - leg_profit),
        "phantom_profit_removed_wei": str(leg_profit - cur_profit),
        "legacy_lp_fee_only_regime_counts": dict(legacy_totals["regime_counts"]),
        "with_protocol_fee_regime_counts": dict(totals["regime_counts"]),
    }


def _solve_orderbook_routes(
    book: FrozenOrderbook,
    keys: Sequence[tuple[int, int]],
    sizes_by_fee: Mapping[int, Sequence[int]],
    *,
    route_gas: SplitRouteGas,
    max_legs: int,
    bridge: ClSplitKernel | None,
    rust_parity_all: bool,
    perf_counter_ns: Callable[[], int],
) -> tuple[dict[tuple[int, int, str], RouteOutcome], str, dict[str, Any]]:
    engine = _RouteEngine(
        book,
        route_gas=route_gas,
        max_legs=max_legs,
        perf_counter_ns=perf_counter_ns,
    )

    def _evaluate_all(use_rust: bool) -> dict[tuple[int, int, str], RouteOutcome]:
        memo_out: dict[tuple[int, int, str], RouteOutcome] = {}
        for fee in sorted(sizes_by_fee):
            sizes = sizes_by_fee[fee]
            for mode in MODES:
                if use_rust and bridge is not None:
                    outcomes = engine.rust_ladder(bridge, fee, sizes, mode)
                else:
                    outcomes = engine.python_ladder(fee, sizes, mode)
                for size, outcome in zip(sizes, outcomes, strict=True):
                    if outcome.total_reth_out_wei != size:
                        raise ValueError("route engine returned a plan for the wrong size")
                    memo_out[(size, fee, mode)] = outcome
        return memo_out

    rust_block: dict[str, Any] = {"status": "not_requested"}
    primary_engine = "python"
    memo: dict[tuple[int, int, str], RouteOutcome] | None = None
    if bridge is not None:
        rust_error: str | None = None
        try:
            memo = _evaluate_all(use_rust=True)
        except Exception as exc:  # noqa: BLE001 - any kernel failure falls back to Python
            rust_error = type(exc).__name__
            memo = None
        if memo is None:
            rust_block = {
                "status": "kernel_error",
                "error_type": rust_error,
                "fallback_to_python": True,
                "parity_ok": False,
                "rust_batched_ladder_calls": engine.rust_batched_ladder_calls,
            }
        else:
            sample = list(keys) if rust_parity_all else _parity_sample_keys(keys)
            mismatches: list[dict[str, Any]] = []
            py_ns_before = engine.python_ns
            py_routes_before = engine.python_routes
            for reth_wei, fee in sample:
                for mode in MODES:
                    py_outcome = engine.python_ladder(fee, (reth_wei,), mode)[0]
                    diff_fields = outcome_mismatch_fields(memo[(reth_wei, fee, mode)], py_outcome)
                    if diff_fields:
                        mismatches.append(
                            {
                                "reth_wei": str(reth_wei),
                                "base_fee_wei": str(fee),
                                "mode": mode,
                                "fields": diff_fields,
                            }
                        )
            parity_routes = engine.python_routes - py_routes_before
            parity_ns = engine.python_ns - py_ns_before
            rust_routes = max(1, engine.rust_routes)
            rust_block = {
                "status": "ok",
                "parity_scope": "all" if rust_parity_all else "stratified_sample",
                "rust_parity_checked": parity_routes,
                "rust_parity_keys_checked": len(sample),
                "rust_parity_mismatches": len(mismatches),
                "mismatch_details": mismatches[:20],
                "parity_ok": not mismatches,
                "fallback_to_python": bool(mismatches),
                "rust_requests": engine.rust_requests,
                "rust_batched_ladder_calls": engine.rust_batched_ladder_calls,
                "rust_routes_evaluated": engine.rust_routes,
                "rust_total_latency_us": engine.rust_ns // 1_000,
                "rust_mean_latency_us": engine.rust_ns // 1_000 // rust_routes,
                "python_parity_mean_latency_us": (
                    parity_ns // 1_000 // parity_routes if parity_routes else None
                ),
            }
            if mismatches:
                memo = None
            else:
                primary_engine = "rust"
    if memo is None:
        memo = _evaluate_all(use_rust=False)
    return memo, primary_engine, rust_block


def run_split_backtest(
    panel: Mapping[str, Any],
    probe: Mapping[str, Any],
    bribe_traces: Mapping[str, Any] | None = None,
    *,
    bribe_share_bps: int | None = None,
    bribe_quantile: str = DEFAULT_BRIBE_QUANTILE,
    incremental_leg_gas: int = DEFAULT_INCREMENTAL_LEG_GAS,
    single_atomic_gas: int = DEFAULT_SINGLE_ATOMIC_GAS,
    ekubo_atomic_gas: int = DEFAULT_EKUBO_ATOMIC_GAS,
    tri_split_3leg_gas: int | None = None,
    inventory_1d_gas: int = DEFAULT_INVENTORY_1D_GAS,
    inventory_cap_reth_wei: int = DEFAULT_INVENTORY_CAP_RETH_WEI,
    max_basis_stress_bps: int = DEFAULT_MAX_BASIS_STRESS_BPS,
    max_legs: int = DEFAULT_MAX_LEGS,
    bridge: ClSplitKernel | None = None,
    rust_parity_all: bool = False,
    compare_legacy_lp_fee: bool = False,
    include_burn_rows: bool = False,
    verify_panel_sha256: bool = True,
    verify_probe_sha256: bool = True,
    panel_file_sha256: str | None = None,
    probe_file_sha256: str | None = None,
    bribe_file_sha256: str | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Replay every observed burn against the frozen orderbook and return a sealed report.

    ``bribe_share_bps`` is an explicit static builder payment (bps of frozen ETH redeemed)
    used only when ``bribe_traces`` is ``None``.
    """
    checked_tri_gas = (
        None
        if tri_split_3leg_gas is None
        else _strict_int(tri_split_3leg_gas, "tri_split_3leg_gas", low=0)
    )
    step = _strict_int(incremental_leg_gas, "incremental_leg_gas", low=0)
    single = _strict_int(single_atomic_gas, "single_atomic_gas", low=0)
    gas = GasParams(
        route_gas=SplitRouteGas(
            single=single,
            ekubo_single=_strict_int(ekubo_atomic_gas, "ekubo_atomic_gas", low=0),
            dual=single + step,
            tri=single + 2 * step if checked_tri_gas is None else checked_tri_gas,
        ),
        inventory_1d_gas=_strict_int(inventory_1d_gas, "inventory_1d_gas", low=0, high=UINT256_MAX),
        inventory_cap_reth_wei=_strict_int(
            inventory_cap_reth_wei, "inventory_cap", low=0, high=UINT256_MAX
        ),
        max_basis_stress_bps=_strict_int(
            max_basis_stress_bps, "max_basis_stress_bps", low=-BPS, high=BPS
        ),
    )
    checked_max_legs = _strict_int(max_legs, "max_legs", low=1, high=DEFAULT_MAX_LEGS)
    if (
        not isinstance(rust_parity_all, bool)
        or not isinstance(include_burn_rows, bool)
        or not isinstance(compare_legacy_lp_fee, bool)
    ):
        raise TypeError(
            "rust_parity_all, include_burn_rows, and compare_legacy_lp_fee must be bools"
        )
    if rust_parity_all and bridge is None:
        raise ValueError("rust_parity_all requires a Rust bridge")

    parsed = parse_burn_panel(panel, verify_panel_sha256=verify_panel_sha256)
    if not parsed.burns:
        raise ValueError("panel has no replayable burns")
    book = parse_probe_orderbook(probe, verify_report_sha256=verify_probe_sha256)
    bands = calibrate_bribe_bands(
        bribe_traces, quantile=bribe_quantile, static_bribe_bps=bribe_share_bps
    )

    # Memoize unique (reth_wei, base_fee_wei) keys and batch them per base fee.
    keys = sorted({(b.reth_wei, b.base_fee_wei) for b in parsed.burns})
    sizes_by_fee: dict[int, list[int]] = defaultdict(list)
    for reth_wei, fee in keys:
        sizes_by_fee[fee].append(reth_wei)

    memo, primary_engine, rust_block = _solve_orderbook_routes(
        book,
        keys,
        sizes_by_fee,
        route_gas=gas.route_gas,
        max_legs=checked_max_legs,
        bridge=bridge,
        rust_parity_all=rust_parity_all,
        perf_counter_ns=perf_counter_ns,
    )

    replays = [
        replay_burn(
            burn,
            single_tick=memo[(burn.reth_wei, burn.base_fee_wei, MODE_SINGLE_TICK)],
            bitmap=memo[(burn.reth_wei, burn.base_fee_wei, MODE_BITMAP)],
            exchange_rate_wad=book.exchange_rate_wad,
            bands=bands,
            gas=gas,
        )
        for burn in parsed.burns
    ]
    totals = _aggregate_totals(replays, parsed)

    legacy_engine: dict[str, Any] | None = None
    protocol_fee_impact: dict[str, Any] | None = None
    if compare_legacy_lp_fee:
        if book.has_active_protocol_fee:
            legacy_book = book.without_protocol_fees()
            legacy_bridge = bridge if primary_engine == "rust" else None
            legacy_memo, legacy_primary, legacy_rust = _solve_orderbook_routes(
                legacy_book,
                keys,
                sizes_by_fee,
                route_gas=gas.route_gas,
                max_legs=checked_max_legs,
                bridge=legacy_bridge,
                rust_parity_all=rust_parity_all and legacy_bridge is not None,
                perf_counter_ns=perf_counter_ns,
            )
            legacy_engine = {"primary": legacy_primary, "rust_kernel": legacy_rust}
            legacy_replays = [
                replay_burn(
                    burn,
                    single_tick=legacy_memo[(burn.reth_wei, burn.base_fee_wei, MODE_SINGLE_TICK)],
                    bitmap=legacy_memo[(burn.reth_wei, burn.base_fee_wei, MODE_BITMAP)],
                    exchange_rate_wad=book.exchange_rate_wad,
                    bands=bands,
                    gas=gas,
                )
                for burn in parsed.burns
            ]
            legacy_totals = _aggregate_totals(legacy_replays, parsed)
        else:
            legacy_replays = replays
            legacy_totals = totals
        protocol_fee_impact = _aggregate_protocol_fee_impact(
            book, replays, legacy_replays, totals, legacy_totals
        )

    replay_txs = {burn.tx_hash for burn in parsed.burns}
    fields: dict[str, Any] = {
        "disclaimer": DISCLAIMER,
        "evaluation_scope": {
            "purpose": "frozen_route_comparison",
            "replayed_transactions": len(replay_txs),
            "burns_at_or_before_probe": sum(
                burn.block_number <= book.block_number for burn in parsed.burns
            ),
            "burns_with_parent_height_probe": sum(
                burn.block_number == book.block_number + 1 for burn in parsed.burns
            ),
            "bribe_trace_last_block": bands.trace_last_block,
            "bribe_trace_overlapping_transactions": (
                len(replay_txs & bands.trace_tx_hashes)
                if bands.trace_last_block is not None
                else None
            ),
            "burns_at_or_before_last_bribe_trace": (
                sum(burn.block_number <= bands.trace_last_block for burn in parsed.burns)
                if bands.trace_last_block is not None
                else None
            ),
            "inventory_carry_modeled": False,
            "replenishment_gas_modeled": False,
            "raw_rpc_bytes_verified": False,
        },
        "provenance": {
            "panel_schema": BURN_PANEL_SCHEMA,
            "panel_sha256": parsed.declared_panel_sha256 or parsed.canonical_sha256,
            "panel_declared_sha256": parsed.declared_panel_sha256,
            "panel_sha256_verified": parsed.panel_sha256_verified,
            "panel_canonical_sha256": parsed.canonical_sha256,
            "panel_file_sha256": panel_file_sha256,
            "panel_from_block": parsed.from_block,
            "panel_to_block": parsed.to_block,
            "probe_schema": PROBE_SCHEMA,
            "probe_report_sha256": book.report_sha256,
            "probe_report_sha256_verified": book.report_sha256_verified,
            "probe_file_sha256": probe_file_sha256,
            "probe_block_number": book.block_number,
            "probe_block_hash": book.block_hash,
            "probe_base_fee_wei": _opt_str(book.probe_base_fee_wei),
            "probe_exchange_rate_wad": str(book.exchange_rate_wad),
            "probe_venues": list(book.venues),
            "probe_univ4_protocol_fees": {
                venue: info.to_dict() for venue, info in sorted(book.univ4_protocol_fees.items())
            },
            "probe_tick_delta_counts": {
                venue: len(deltas) for venue, deltas in sorted(book.tick_deltas_by_venue.items())
            },
            "bribe_trace_sha256": bands.trace_sha256,
            "bribe_file_sha256": bribe_file_sha256,
        },
        "parameters": {
            "incremental_leg_gas": step,
            "single_atomic_gas": single,
            "ekubo_atomic_gas": gas.route_gas.ekubo_single,
            "tri_split_3leg_gas": checked_tri_gas,
            "route_gas_units": dataclasses.asdict(gas.route_gas),
            "all_in_cost_basis": "swap_eth_in_wei + route_gas_units * base_fee_wei",
            "inventory_1d_gas": gas.inventory_1d_gas,
            "inventory_cap_reth_wei": str(gas.inventory_cap_reth_wei),
            "max_basis_stress_bps": gas.max_basis_stress_bps,
            "max_legs": checked_max_legs,
            "compare_legacy_lp_fee": compare_legacy_lp_fee,
            "redeem_value_basis": "frozen_probe_exchange_rate_wad",
            "bribe_basis": "ceil(frozen_redeem_eth_wei * builder_payment_bps / 10000)",
            "inventory_basis": "bitmap_multitick_total_eth_in_wei_replacement_cost",
        },
        "bribe_calibration": bands.to_dict(),
        "route_engine": {
            "primary": primary_engine,
            "unique_route_keys": len(keys),
            "unique_base_fees": len(sizes_by_fee),
            "rust_kernel": rust_block,
            "legacy_lp_fee_only": legacy_engine,
        },
        "totals": totals,
        "by_size_bucket": _aggregate_by_size(replays),
        "by_base_fee_band": _aggregate_by_band(replays, bands),
        "top_largest_burns": _top_burns(replays),
    }
    if protocol_fee_impact is not None:
        fields["protocol_fee_impact"] = protocol_fee_impact
    if include_burn_rows:
        fields["burns"] = [r.to_row() for r in replays]
    return seal_report(fields)


__all__ = [
    "DEFAULT_EKUBO_ATOMIC_GAS",
    "DEFAULT_INCREMENTAL_LEG_GAS",
    "DEFAULT_INVENTORY_1D_GAS",
    "DEFAULT_INVENTORY_CAP_RETH_WEI",
    "DEFAULT_MAX_BASIS_STRESS_BPS",
    "DEFAULT_SINGLE_ATOMIC_GAS",
    "DEFAULT_STATIC_BRIBE_BPS",
    "DISCLAIMER",
    "MAX_RUST_LADDER_BATCH_SIZE",
    "MEASURED_OSAKA_TRI_SPLIT_3LEG_GAS",
    "PROBE_SCHEMA",
    "REGIMES",
    "REPORT_SCHEMA",
    "SIZE_BUCKET_LABELS",
    "BribeBands",
    "BurnReplay",
    "ClSplitKernel",
    "FrozenOrderbook",
    "ObservedBurn",
    "ParsedPanel",
    "RouteOutcome",
    "StrictJsonError",
    "Univ4ProtocolFeeInfo",
    "assign_split_size_bucket",
    "calibrate_bribe_bands",
    "compute_probe_report_sha256",
    "load_strict_json_file",
    "loads_strict_json",
    "outcome_from_plan_dict",
    "outcome_mismatch_fields",
    "parse_burn_panel",
    "parse_probe_orderbook",
    "replay_burn",
    "run_split_backtest",
    "seal_report",
]
