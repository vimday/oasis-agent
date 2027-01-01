"""Pure-integer, zero-RPC disjoint dual-deep-pool whale surge split analyzer.

Wave 49 Proof 2 (real Osaka Anvil Ethereum Mainnet fork block ``26,747,144``) established that
on a ``24 ETH`` (``~20.36 rETH``) whale minipool full-exit, only two Ethereum Mainnet venues
carried deep enough liquidity to fill the entire ``20.36 rETH`` burn:

1. **Ekubo Direct (``ETH -> rETH``)**: ``225,950`` gas (``100 B`` packed calldata), winning
   ``5/5`` base-fee regimes at ``+0.474121 ETH`` net profit.
2. **``wstETH`` Two-Hop (``ETH -> wstETH`` on Ekubo + ``wstETH -> rETH`` on Uniswap v4)**:
   ``334,495`` gas (``164 B`` packed calldata), filling the full ``20.36 rETH`` using **100%
   disjoint liquidity pools** (zero shared ``ETH/rETH`` pool).

Wave 44 observed single-block ``RocketDepositPool`` surges up to ``109.00 ETH`` (``~92.5 rETH``
burnable), and concurrent ``minipool_full_exit`` blocks deliver ``48 / 72 / 96 / 120 ETH``
(``~40..102 rETH`` burnable). This module provides a deterministic, pure-integer, fail-closed
analyzer (``oasis.reth-dual-deep-whale-split.v1``) that answers two engineering questions before
spending any EIP-170 contract bytecode margin on ``OasisAtomicRethBurnExecutor.sol``:

1. At what exact ETH collateral surge (default ``24 / 48 / 72 / 96 / 109 / 120 ETH``) does
   splitting across the two disjoint deep routes (``Ekubo Direct + wstETH Two-Hop``) strictly
   beat single-venue ``Ekubo Direct`` (and ``wstETH Two-Hop``) on net ETH profit?
2. When dual-deep splitting wins, how much extra profit would a counterfactual combined 1-tx
   Solidity entrypoint (default ``395,000`` gas, explicitly flagged ``counterfactual_only: True``)
   earn over executing two sequential bundle transactions today with deployed Wave 47/49
   contracts (``225,950 + 334,495 = 560,445`` gas)?

Hard invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``).
- Zero network, zero RPC (``rpc_cost_usd_micros: 0``), zero keys, zero signing, zero broadcasts.
- Reuses exact pure-integer multi-tick pool quoters from :mod:`cl_multitick_router` and
  :mod:`reth_wsteth_quoter` with zero duplicated concentrated-liquidity math.
- Every report carries ``shadow_only: True`` and all 4 locked non-authority flags
  (``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``) sealed with canonical ``report_sha256``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_MAX_TICK_STEPS,
    UINT256_MAX,
    ClMultiTickQuote,
    TickLiquidityDelta,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    FrozenOrderbook,
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    WSTETH_FORWARD_SHADOW_SCHEMA,
    WSTETH_QUOTE_TABLE_SCHEMA,
    WstethQuotePoint,
    WstethTwoHopQuoteOracle,
    parse_decimal_scaled_int,
    parse_decimal_sweep,
    parse_wsteth_two_hop_quotes,
    seal_wsteth_quote_table,
)
from oasis_agent.fastpath.reth_wsteth_hop import ROUTE_CLASS_WSTETH_TWO_HOP
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    WSTETH_TWO_HOP_LADDER_SCHEMA,
    select_best_wsteth_two_hop_quote,
)
from oasis_agent.models.common import canonical_json, sha256_hex

REPORT_SCHEMA: Final[str] = "oasis.reth-dual-deep-whale-split.v1"
RUST_DUAL_DEEP_2TX_SCHEMA: Final[str] = "oasis.rust-reth-dual-deep-2tx.v1"
DUAL_DEEP_2TX_PLAN_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-plan.v1"
EXTERNAL_SINGLE_TX_INCUMBENT: Final[str] = "external_single_tx_incumbent"
MAX_RUST_DUAL_DEEP_SURGES: Final[int] = 32
MAX_RUST_DUAL_DEEP_BASE_FEES: Final[int] = 16
OSAKA_WHALE_DRILL_SCHEMA: Final[str] = "oasis.reth-whale-exit-osaka-drill.v1"
WSTETH_FORWARD_REPLAY_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-replay.v1"
WSTETH_POOLS_SNAPSHOT_SCHEMA: Final[str] = "oasis.reth-wsteth-pools-snapshot.v1"

CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT: Final[str] = "explicit_pool_snapshot"
CURVE_SOURCE_QUOTE_TABLE: Final[str] = "quote_table"
CURVE_SOURCE_OSAKA_DRILL_ANCHORED: Final[str] = "osaka_drill_anchored_constant_product"
VALID_WSTETH_CURVE_SOURCES: Final[frozenset[str]] = frozenset(
    {
        CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
        CURVE_SOURCE_QUOTE_TABLE,
        CURVE_SOURCE_OSAKA_DRILL_ANCHORED,
    }
)

WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_SCALE: Final[int] = 10_000
MIN_TX_GAS: Final[int] = 21_000

# Wave 49 Proof 2 (Osaka Anvil block 26,747,144) empirically measured gas profile.
DEFAULT_EKUBO_0D_GAS: Final[int] = 225_950
DEFAULT_WSTETH_TWO_HOP_0D_GAS: Final[int] = 334_495
DEFAULT_SEQUENTIAL_2TX_GAS: Final[int] = DEFAULT_EKUBO_0D_GAS + DEFAULT_WSTETH_TWO_HOP_0D_GAS
DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS: Final[int] = 395_000
DEFAULT_EKUBO_PER_CROSSED_TICK_GAS: Final[int] = 0
DEFAULT_WSTETH_PER_CROSSED_TICK_GAS: Final[int] = 0
MAX_PER_CROSSED_TICK_GAS: Final[int] = 200_000
DEFAULT_MIN_DUAL_LEG_RETH_WEI: Final[int] = 0
RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI: Final[int] = 100_000_000_000_000_000
MAX_MIN_DUAL_LEG_RETH_WEI: Final[int] = 100 * WAD

DEFAULT_SURGE_DEPOSITS_ETH_STR: Final[str] = "24,48,72,96,109,120"
DEFAULT_SURGE_DEPOSITS_ETH_WEI: Final[tuple[int, ...]] = (
    24 * WAD,
    48 * WAD,
    72 * WAD,
    96 * WAD,
    109 * WAD,
    120 * WAD,
)
DEFAULT_BASE_FEES_GWEI_STR: Final[str] = "0.05,0.2,0.5,1.0,2.0"
DEFAULT_BASE_FEES_WEI: Final[tuple[int, ...]] = (
    50_000_000,
    200_000_000,
    500_000_000,
    1_000_000_000,
    2_000_000_000,
)
DEFAULT_BRIBE_SHARE_BPS: Final[int] = 9_000
DEFAULT_SPLIT_GRID_STEPS: Final[int] = 40
MIN_SPLIT_GRID_STEPS: Final[int] = 4
MAX_SPLIT_GRID_STEPS: Final[int] = 100
DEFAULT_MIN_NET_PROFIT_WEI: Final[int] = 1
DEFAULT_OSAKA_ANCHOR_IMPACT_BPS: Final[int] = 50
MIN_OSAKA_ANCHOR_IMPACT_BPS: Final[int] = 1
MAX_OSAKA_ANCHOR_IMPACT_BPS: Final[int] = 5_000
DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI: Final[int] = 10**15  # 0.001 ETH

STRATEGY_EKUBO_DIRECT_ONLY: Final[str] = "ekubo_direct_only"
STRATEGY_WSTETH_TWO_HOP_ONLY: Final[str] = "wsteth_two_hop_only"
STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: Final[str] = "dual_deep_sequential_2tx"
STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: Final[str] = "dual_deep_atomic_1tx_counterfactual"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

DEPLOYABLE_STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
)
ALL_STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
)
SINGLE_VENUES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
)
DEPLOYABLE_WINNERS: Final[tuple[str, ...]] = (
    *DEPLOYABLE_STRATEGIES,
    WINNER_NONE_PROFITABLE,
)
COUNTERFACTUAL_WINNERS: Final[tuple[str, ...]] = (
    *ALL_STRATEGIES,
    WINNER_NONE_PROFITABLE,
)
_DEPLOYABLE_WINNER_SET: Final[frozenset[str]] = frozenset(DEPLOYABLE_WINNERS)
_COUNTERFACTUAL_WINNER_SET: Final[frozenset[str]] = frozenset(COUNTERFACTUAL_WINNERS)
_SINGLE_WINNER_SET: Final[frozenset[str]] = frozenset((*SINGLE_VENUES, WINNER_NONE_PROFITABLE))
_ALL_STRATEGY_SET: Final[frozenset[str]] = frozenset(ALL_STRATEGIES)

# Deterministic tie-break rank on equal net_profit_wei (higher wins):
# Dual-deep routes must STRICTLY beat single venues to overtake them.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: 4,
    STRATEGY_WSTETH_TWO_HOP_ONLY: 3,
    STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}

_V4_VENUE_BY_POOL_ID: Final[dict[str, str]] = {
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: UNIV4_WSTETH_RETH_SECONDARY_VENUE,
}

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Frozen-orderbook counterfactual disjoint dual-deep-pool whale surge analysis: Ekubo Direct "
    "(ETH/rETH) multi-tick depth is evaluated against a frozen CL tick-bitmap probe and paired "
    "with 100% disjoint wstETH Two-Hop (ETH/wstETH + wstETH/rETH) liquidity from either an "
    "explicit multi-tick pool snapshot, a sealed quote table/replay, or a conservative "
    "Osaka-drill-anchored constant-product curve. The combined 1-tx entrypoint gas schedule is "
    "explicitly counterfactual_only and NOT deployed bytecode. This measures structural crossover "
    "economics and gas-savings bounds; it is NOT realized PnL, makes no claim of edge, and grants "
    "zero signing, broadcast, deployment, or release authority."
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "rpc_cost_usd_micros",
        *_AUTHORITY_FLAG_KEYS,
        "provenance",
        "evaluation_scope",
        "parameters",
        "capacity_diagnostics",
        "per_surge_results",
        "summary",
        "report_sha256",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "cl_probe_schema",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "cl_probe_exchange_rate_wad",
        "effective_exchange_rate_wad",
        "exchange_rate_overridden",
        "ekubo_direct_venue",
        "ekubo_direct_pool_id",
        "ekubo_direct_ticks_available",
        "wsteth_curve_source",
        "wsteth_source_schema",
        "wsteth_source_sha256",
        "wsteth_source_file_sha256",
        "osaka_whale_drill_report_sha256",
        "osaka_whale_drill_file_sha256",
        "osaka_whale_drill_block_number",
        "osaka_whale_drill_block_hash",
        "osaka_anchor_calibration",
        "gas_calibration_source",
    }
)
_EVAL_SCOPE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "zero_rpc_offline_analysis",
        "disjoint_liquidity_pools",
        "ekubo_direct_pool_pair",
        "wsteth_two_hop_pool_pairs",
        "shared_pool_count",
        "wsteth_curve_source",
        "atomic_1tx_counterfactual_only",
        "surge_count",
        "base_fee_count",
        "total_cells",
    }
)
_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "atomic_1tx_counterfactual_gas",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "osaka_anchor_impact_bps",
        "recommend_1tx_savings_threshold_wei",
    }
)
_PARAMETERS_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = _PARAMETERS_KEYS | {
    "ekubo_per_crossed_tick_gas",
    "wsteth_per_crossed_tick_gas",
}
_PARAMETERS_KEYS_MIN_DUAL_LEG: Final[frozenset[str]] = _PARAMETERS_KEYS | {
    "min_dual_leg_reth_wei",
}
_PARAMETERS_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG: Final[frozenset[str]] = (
    _PARAMETERS_KEYS_DYNAMIC_TICK_GAS | {"min_dual_leg_reth_wei"}
)
_VALID_PARAMETERS_KEY_SETS: Final[tuple[frozenset[str], ...]] = (
    _PARAMETERS_KEYS,
    _PARAMETERS_KEYS_DYNAMIC_TICK_GAS,
    _PARAMETERS_KEYS_MIN_DUAL_LEG,
    _PARAMETERS_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG,
)
_GAS_CAL_SRC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "atomic_1tx_counterfactual_gas",
    }
)
_GAS_CAL_SRC_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = _GAS_CAL_SRC_KEYS | {
    "ekubo_per_crossed_tick_gas",
    "wsteth_per_crossed_tick_gas",
}
_CAPACITY_DIAG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "combined_disjoint_max_fillable_reth_wei",
    }
)
_SURGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "max_burnable_reth_wei",
        "regimes",
    }
)
_REGIME_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "strategies",
        "best_single_venue",
        "best_single_net_profit_wei",
        "dual_2tx_gain_vs_best_single_wei",
        "dual_1tx_gain_vs_best_single_wei",
        "atomic_1tx_vs_2tx_gas_savings_wei",
        "atomic_1tx_vs_2tx_actionable_net_gain_wei",
        "winner_deployable_today",
        "winner_deployable_today_net_profit_wei",
        "winner_deployable_today_policy_max_bribe_wei",
        "winner_with_counterfactual_1tx",
        "winner_with_counterfactual_1tx_net_profit_wei",
        "winner_with_counterfactual_1tx_policy_max_bribe_wei",
        "counterfactual_1tx_flips_winner",
    }
)
_STRATEGY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy",
        "deployable_today",
        "counterfactual_only",
        "tx_count",
        "feasible",
        "profitable",
        "infeasible_reason",
        "ekubo_reth_burned_wei",
        "wsteth_reth_burned_wei",
        "total_reth_burned_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "capacity_utilization_bps",
        "ekubo_eth_in_wei",
        "wsteth_eth_in_wei",
        "wsteth_intermediate_wei",
        "wsteth_leg2_venue",
        "total_eth_in_wei",
        "eth_redeemed_wei",
        "gross_profit_wei",
        "gas_used",
        "gas_cost_wei",
        "net_profit_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
        "ekubo_ticks_crossed",
    }
)
_STRATEGY_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = _STRATEGY_KEYS | {
    "wsteth_ticks_crossed",
}


# ---------------------------------------------------------------------------
# Strict pure-integer validation helpers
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
        for key, value in obj.items():
            if key in _AUTHORITY_FLAG_KEYS and value is not False:
                return True
            if _has_unlocked_nested_authority(value):
                return True
    elif isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _require_mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a JSON object")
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
    low: int | None = 0,
    high: int | None = UINT256_MAX,
    signed: bool = False,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str:
        pat = _SIGNED_DEC_RE if signed else _NONNEG_DEC_RE
        if pat.fullmatch(value) is None:
            raise ValueError(f"{name} must be a canonical base-10 integer string, got {value!r}")
        parsed = int(value, 10)
    else:
        raise TypeError(f"{name} must be int or decimal string, got {type(value).__name__}")
    if low is not None and parsed < low:
        raise ValueError(f"{name} must be >= {low}, got {parsed}")
    if high is not None and parsed > high:
        raise ValueError(f"{name} must be <= {high}, got {parsed}")
    return parsed


def _require_sha256(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase 64-hex SHA-256 digest")
    return value


def _require_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase 0x-prefixed 32-byte hex hash")
    return value


def _require_authority_locked(doc: Mapping[str, Any], name: str) -> None:
    if _has_unlocked_nested_authority(doc):
        raise ValueError(f"{name} contains an unlocked authority flag")
    for flag in ("execution_eligible", "release_permitted"):
        if doc.get(flag) is not False:
            raise ValueError(f"{name}.{flag} must be false")


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or (type(value) is str and _SHA256_RE.fullmatch(value) is not None)


def parse_surge_deposits_eth(text: str) -> tuple[int, ...]:
    """Parse comma-separated positive decimal ETH surge deposits strictly to sorted unique wei."""
    values = parse_decimal_sweep(text, decimals=18, name="--surge-deposits-eth")
    for idx, val in enumerate(values):
        if val <= 0:
            raise ValueError(f"--surge-deposits-eth[{idx}] must be > 0, got {val}")
    return values


# ---------------------------------------------------------------------------
# Osaka whale drill parser (gas calibration + anchored constant-product model)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedOsakaWhaleDrill:
    """Verified Osaka whale drill measurements for gas calibration and anchored wstETH pricing."""

    report_sha256: str
    fork_block_number: int
    fork_block_hash: str
    exchange_rate_wad: int
    ekubo_0d_gas: int
    ekubo_reth_burned_wei: int
    ekubo_eth_spent_wei: int
    wsteth_two_hop_0d_gas: int
    wsteth_reth_burned_wei: int
    wsteth_eth_spent_wei: int
    wsteth_eth_redeemed_wei: int
    wsteth_intermediate_wei: int | None
    wsteth_leg2_venue: str


def parse_osaka_whale_drill(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> ParsedOsakaWhaleDrill:
    """Fail-closed verify a Wave 49 ``oasis.reth-whale-exit-osaka-drill.v1`` report."""
    raw = _require_mapping(doc, "osaka_whale_drill")
    if _contains_float(raw):
        raise ValueError("osaka_whale_drill contains floats")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    if raw.get("schema") != OSAKA_WHALE_DRILL_SCHEMA:
        raise ValueError(f"osaka_whale_drill.schema must be {OSAKA_WHALE_DRILL_SCHEMA!r}")
    if raw.get("shadow_only") is not True:
        raise ValueError("osaka_whale_drill.shadow_only must be true")
    if raw.get("raw_signed_tx_redacted") is not True:
        raise ValueError("osaka_whale_drill.raw_signed_tx_redacted must be true")
    _require_authority_locked(raw, "osaka_whale_drill")
    for flag in _AUTHORITY_FLAG_KEYS:
        if raw.get(flag) is not False:
            raise ValueError(f"osaka_whale_drill.{flag} must be false")

    digest = _require_sha256(raw.get("report_sha256"), "osaka_whale_drill.report_sha256")
    if verify_report_sha256:
        body = {k: v for k, v in raw.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != digest:
            raise ValueError("osaka_whale_drill.report_sha256 mismatch")

    prov = _require_mapping(raw.get("fork_provenance"), "osaka_whale_drill.fork_provenance")
    if _strict_int(prov.get("chain_id"), "fork_provenance.chain_id") != MAINNET_CHAIN_ID:
        raise ValueError("osaka_whale_drill.fork_provenance.chain_id must be 1")
    block_number = _strict_int(
        prov.get("fork_block_number"), "fork_provenance.fork_block_number", low=1
    )
    block_hash = _require_hash32(prov.get("fork_block_hash"), "fork_provenance.fork_block_hash")
    exchange_rate_wad = _decimal_int(
        prov.get("exchange_rate_wad"), "fork_provenance.exchange_rate_wad", low=1
    )

    strategies = _require_mapping(raw.get("strategies"), "osaka_whale_drill.strategies")

    def _parse_atomic(key: str) -> tuple[int, int, int, int, Mapping[str, Any]]:
        rec = _require_mapping(strategies.get(key), f"osaka_whale_drill.strategies.{key}")
        if rec.get("executed_on_fork") is not True or rec.get("passed") is not True:
            raise ValueError(f"osaka_whale_drill.strategies.{key} did not execute and pass on fork")
        if _strict_int(rec.get("status"), f"{key}.status") != 1:
            raise ValueError(f"osaka_whale_drill.strategies.{key}.status must be 1")
        if rec.get("zero_wei_residuals") is not True:
            raise ValueError(f"osaka_whale_drill.strategies.{key}.zero_wei_residuals must be true")
        gas_used = _strict_int(rec.get("gas_used"), f"{key}.gas_used", low=MIN_TX_GAS)
        reth_burned = _decimal_int(rec.get("reth_burned_wei"), f"{key}.reth_burned_wei", low=1)
        eth_spent = _decimal_int(rec.get("eth_owed_wei"), f"{key}.eth_owed_wei", low=1)
        eth_redeemed = _decimal_int(rec.get("eth_redeemed_wei"), f"{key}.eth_redeemed_wei", low=1)
        gross_profit = _decimal_int(
            rec.get("gross_profit_wei"), f"{key}.gross_profit_wei", low=None, signed=True
        )
        if gross_profit != eth_redeemed - eth_spent:
            raise ValueError(
                f"osaka_whale_drill.strategies.{key}.gross_profit_wei accounting mismatch"
            )
        return gas_used, reth_burned, eth_spent, eth_redeemed, rec

    ek_gas, ek_reth, ek_eth, _, _ = _parse_atomic("atomic_ekubo_single_0d")
    ws_gas, ws_reth, ws_eth, ws_redeemed, ws_rec = _parse_atomic("atomic_wsteth_two_hop_0d")

    wsteth_inter: int | None = None
    two_hop_cons = ws_rec.get("two_hop_conservation")
    if isinstance(two_hop_cons, Mapping):
        raw_inter = two_hop_cons.get("univ4_wsteth_in_wei")
        if raw_inter is not None:
            wsteth_inter = _decimal_int(
                raw_inter,
                "atomic_wsteth_two_hop_0d.two_hop_conservation.univ4_wsteth_in_wei",
                low=1,
            )

    leg2_venue = UNIV4_WSTETH_RETH_PRIMARY_VENUE
    venue_legs = ws_rec.get("venue_legs")
    if isinstance(venue_legs, Mapping):
        raw_v4_pid = venue_legs.get("univ4_pool_id")
        if type(raw_v4_pid) is str and raw_v4_pid in _V4_VENUE_BY_POOL_ID:
            leg2_venue = _V4_VENUE_BY_POOL_ID[raw_v4_pid]

    return ParsedOsakaWhaleDrill(
        report_sha256=digest,
        fork_block_number=block_number,
        fork_block_hash=block_hash,
        exchange_rate_wad=exchange_rate_wad,
        ekubo_0d_gas=ek_gas,
        ekubo_reth_burned_wei=ek_reth,
        ekubo_eth_spent_wei=ek_eth,
        wsteth_two_hop_0d_gas=ws_gas,
        wsteth_reth_burned_wei=ws_reth,
        wsteth_eth_spent_wei=ws_eth,
        wsteth_eth_redeemed_wei=ws_redeemed,
        wsteth_intermediate_wei=wsteth_inter,
        wsteth_leg2_venue=leg2_venue,
    )


# ---------------------------------------------------------------------------
# Explicit wstETH multi-tick pool snapshot helper & unified wstETH oracle
# ---------------------------------------------------------------------------


_EKUBO_WSTETH_INT_KEYS: Final[frozenset[str]] = frozenset(
    {"liquidity", "sqrt_ratio_raw", "fixed_sqrt_ratio_x128", "fee_u64", "tick_spacing"}
)
_UNIV4_WSTETH_INT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "liquidity",
        "sqrt_price_x96",
        "lp_fee_pips",
        "fee_pips",
        "lp_fee",
        "protocol_fee",
        "swap_fee_pips",
        "tick_spacing",
    }
)


def _normalize_wsteth_pool_state(
    raw_pool: object,
    name: str,
    *,
    is_ekubo: bool,
) -> dict[str, Any]:
    """Normalize decimal-string integer fields into strict ``int`` for ``reth_wsteth_quoter``."""
    pool = dict(_require_mapping(raw_pool, name))
    nonneg_keys = _EKUBO_WSTETH_INT_KEYS if is_ekubo else _UNIV4_WSTETH_INT_KEYS
    for key in nonneg_keys:
        if key in pool and pool[key] is not None:
            pool[key] = _decimal_int(pool[key], f"{name}.{key}", low=0)
    if "tick" in pool and pool["tick"] is not None:
        pool["tick"] = _decimal_int(pool["tick"], f"{name}.tick", low=None, signed=True)
    return pool


def _normalize_pool_ticks(
    raw_ticks: object,
    name: str,
    *,
    is_ekubo: bool,
) -> tuple[dict[str, Any], ...]:
    if raw_ticks is None:
        return ()
    if isinstance(raw_ticks, str | bytes | bytearray) or not isinstance(raw_ticks, Sequence):
        raise TypeError(f"{name} must be a sequence of tick mappings")
    if len(raw_ticks) > MAX_TICKS_PER_POOL:
        raise ValueError(f"{name} length exceeds MAX_TICKS_PER_POOL ({MAX_TICKS_PER_POOL})")
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_ticks):
        if isinstance(entry, TickLiquidityDelta):
            normalized.append(
                {"tick": entry.tick, "liquidity_net": entry.liquidity_net, "initialized": True}
            )
            continue
        item = _require_mapping(entry, f"{name}[{idx}]")
        tick_val = _strict_int(item.get("tick"), f"{name}[{idx}].tick")
        liq_net = _decimal_int(
            item.get("liquidity_net"), f"{name}[{idx}].liquidity_net", low=None, signed=True
        )
        init_flag = item.get("initialized", True)
        if type(init_flag) is not bool:
            raise TypeError(f"{name}[{idx}].initialized must be a bool")
        if not init_flag and not is_ekubo:
            raise ValueError(f"{name}[{idx}].initialized must be true for UniV4 ticks")
        rec: dict[str, Any] = {
            "tick": tick_val,
            "liquidity_net": liq_net,
            "initialized": init_flag,
        }
        if "liquidity_gross" in item and item["liquidity_gross"] is not None:
            rec["liquidity_gross"] = _decimal_int(
                item["liquidity_gross"], f"{name}[{idx}].liquidity_gross", low=0
            )
        normalized.append(rec)
    return tuple(normalized)


def seal_wsteth_pools_snapshot(
    *,
    ekubo_eth_wsteth_pool: Mapping[str, Any],
    univ4_wsteth_reth_pool: Mapping[str, Any] | None = None,
    univ4_wsteth_reth_pools: Sequence[Mapping[str, Any]] | None = None,
    ekubo_eth_wsteth_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    univ4_wsteth_reth_ticks: Sequence[TickLiquidityDelta | Mapping[str, Any]] = (),
    univ4_wsteth_reth_ticks_by_pool: Mapping[str, Sequence[TickLiquidityDelta | Mapping[str, Any]]]
    | None = None,
    block_number: int = 1,
    block_hash: str = "0x" + "00" * 32,
    max_ticks_per_pool: int = MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Construct and SHA-256-seal an ``oasis.reth-wsteth-pools-snapshot.v1`` artifact."""
    if (univ4_wsteth_reth_pool is None) == (univ4_wsteth_reth_pools is None):
        raise ValueError("provide exactly one of univ4_wsteth_reth_pool or univ4_wsteth_reth_pools")
    _strict_int(block_number, "block_number", low=1)
    _require_hash32(block_hash, "block_hash")
    checked_max_ticks = _strict_int(
        max_ticks_per_pool,
        "max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    ek_pool = dict(_require_mapping(ekubo_eth_wsteth_pool, "ekubo_eth_wsteth_pool"))
    ek_ticks = [
        {
            "tick": t["tick"],
            "liquidity_net": str(t["liquidity_net"]),
            "initialized": t["initialized"],
        }
        for t in _normalize_pool_ticks(
            ekubo_eth_wsteth_ticks, "ekubo_eth_wsteth_ticks", is_ekubo=True
        )
    ]

    body: dict[str, Any] = {
        "schema": WSTETH_POOLS_SNAPSHOT_SCHEMA,
        "chain_id": MAINNET_CHAIN_ID,
        "shadow_only": True,
        "block_number": block_number,
        "block_hash": block_hash,
        "max_ticks_per_pool": checked_max_ticks,
        "ekubo_eth_wsteth_pool": ek_pool,
        "ekubo_eth_wsteth_ticks": ek_ticks,
        **_authority_flags(),
    }
    if univ4_wsteth_reth_pool is not None:
        v4_pool = dict(_require_mapping(univ4_wsteth_reth_pool, "univ4_wsteth_reth_pool"))
        v4_ticks = [
            {"tick": t["tick"], "liquidity_net": str(t["liquidity_net"]), "initialized": True}
            for t in _normalize_pool_ticks(
                univ4_wsteth_reth_ticks, "univ4_wsteth_reth_ticks", is_ekubo=False
            )
        ]
        body["univ4_wsteth_reth_pool"] = v4_pool
        body["univ4_wsteth_reth_ticks"] = v4_ticks
    else:
        assert_pools = univ4_wsteth_reth_pools
        if assert_pools is None or not assert_pools:
            raise ValueError("univ4_wsteth_reth_pools must be non-empty")
        v4_pools_list = [
            dict(_require_mapping(p, f"univ4_wsteth_reth_pools[{i}]"))
            for i, p in enumerate(assert_pools)
        ]
        body["univ4_wsteth_reth_pools"] = v4_pools_list
        ticks_out: dict[str, list[dict[str, Any]]] = {}
        if univ4_wsteth_reth_ticks_by_pool is not None:
            for pid, raw_t in sorted(univ4_wsteth_reth_ticks_by_pool.items()):
                ticks_out[pid] = [
                    {
                        "tick": t["tick"],
                        "liquidity_net": str(t["liquidity_net"]),
                        "initialized": True,
                    }
                    for t in _normalize_pool_ticks(
                        raw_t, f"univ4_wsteth_reth_ticks_by_pool[{pid}]", is_ekubo=False
                    )
                ]
        body["univ4_wsteth_reth_ticks_by_pool"] = ticks_out

    if _contains_float(body):
        raise ValueError("wsteth pools snapshot contains floats")
    sealed = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    # Self-verify immediately via parser so callers never seal corrupt pool states.
    parse_wsteth_pools_snapshot(sealed, verify_report_sha256=True)
    return sealed


@dataclass(frozen=True, slots=True)
class OsakaAnchorCalibration:
    """Pure-integer constant-product calibration anchored to a verified Osaka drill execution."""

    anchor_reth_burned_wei: int
    anchor_eth_spent_wei: int
    anchor_eth_redeemed_wei: int
    anchor_impact_bps: int
    virtual_reth_reserve_wei: int
    leg2_venue: str

    def quote_eth_in_wei(self, reth_out_wei: int) -> int | None:
        """Exact constant-product ``ceil`` ETH cost; exact 0-wei match at ``anchor_reth_burned``."""
        size = _strict_int(reth_out_wei, "reth_out_wei", low=1)
        if size >= self.virtual_reth_reserve_wei:
            return None
        num = (
            self.anchor_eth_spent_wei
            * (self.virtual_reth_reserve_wei - self.anchor_reth_burned_wei)
            * size
        )
        den = self.anchor_reth_burned_wei * (self.virtual_reth_reserve_wei - size)
        return _ceil_div(num, den)

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchor_reth_burned_wei": str(self.anchor_reth_burned_wei),
            "anchor_eth_spent_wei": str(self.anchor_eth_spent_wei),
            "anchor_eth_redeemed_wei": str(self.anchor_eth_redeemed_wei),
            "anchor_impact_bps": self.anchor_impact_bps,
            "virtual_reth_reserve_wei": str(self.virtual_reth_reserve_wei),
            "leg2_venue": self.leg2_venue,
        }


class WstethDeepOracle:
    """Unified, memoized, pure-integer oracle over all supported ``wstETH`` two-hop sources."""

    def __init__(
        self,
        *,
        curve_source: str,
        source_schema: str,
        source_sha256: str,
        is_continuous: bool,
        forward_oracle: WstethTwoHopQuoteOracle | None = None,
        ekubo_pool: Mapping[str, Any] | None = None,
        ekubo_ticks: Sequence[Mapping[str, Any]] = (),
        v4_pools: Sequence[Mapping[str, Any]] = (),
        v4_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        max_ticks_per_pool: int = MAX_TICKS_PER_POOL,
        osaka_anchor: OsakaAnchorCalibration | None = None,
    ) -> None:
        if curve_source not in VALID_WSTETH_CURVE_SOURCES:
            raise ValueError(f"invalid wsteth_curve_source: {curve_source!r}")
        self.curve_source = curve_source
        self.source_schema = source_schema
        self.source_sha256 = source_sha256
        self.is_continuous = is_continuous
        self._forward_oracle = forward_oracle
        self._ekubo_pool = ekubo_pool
        self._ekubo_ticks = tuple(ekubo_ticks)
        self._v4_pools = tuple(v4_pools)
        self._v4_ticks_by_pool = (
            None
            if v4_ticks_by_pool is None
            else {pid: tuple(t) for pid, t in v4_ticks_by_pool.items()}
        )
        self._max_ticks_per_pool = max_ticks_per_pool
        self.osaka_anchor = osaka_anchor
        self._cache: dict[int, WstethQuotePoint | None] = {}
        self._ticks_cache: dict[int, int] = {}

    def quote_exact_out(self, reth_out_wei: int) -> WstethQuotePoint | None:
        size = _strict_int(reth_out_wei, "reth_out_wei", low=1)
        if size in self._cache:
            return self._cache[size]

        result: WstethQuotePoint | None = None
        ticks_crossed = 0
        if self._ekubo_pool is not None:
            sel = select_best_wsteth_two_hop_quote(
                self._ekubo_pool,
                self._v4_pools,
                size,
                ekubo_ticks=self._ekubo_ticks,
                v4_ticks_by_pool=self._v4_ticks_by_pool,
                max_ticks=self._max_ticks_per_pool,
            )
            if sel.get("status") == "quoted" and type(sel.get("eth_in_wei")) is int:
                raw_inter = sel.get("wsteth_intermediate_wei")
                inter_val = raw_inter if type(raw_inter) is int else None
                raw_venue = sel.get("selected_v4_venue")
                venue_str = (
                    raw_venue
                    if type(raw_venue) is str and raw_venue
                    else UNIV4_WSTETH_RETH_PRIMARY_VENUE
                )
                sel_quote = sel.get("selected_quote")
                if isinstance(sel_quote, Mapping):
                    raw_ticks = sel_quote.get("total_ticks_crossed")
                    if type(raw_ticks) is int and raw_ticks >= 0:
                        ticks_crossed = raw_ticks
                result = WstethQuotePoint(
                    reth_out_wei=size,
                    eth_in_wei=sel["eth_in_wei"],
                    wsteth_intermediate_wei=inter_val,
                    leg2_venue=venue_str,
                )
        elif self._forward_oracle is not None:
            result = self._forward_oracle.quote_exact_out(size)
        elif self.osaka_anchor is not None:
            eth_in = self.osaka_anchor.quote_eth_in_wei(size)
            if eth_in is not None:
                result = WstethQuotePoint(
                    reth_out_wei=size,
                    eth_in_wei=eth_in,
                    wsteth_intermediate_wei=None,
                    leg2_venue=self.osaka_anchor.leg2_venue,
                )

        self._cache[size] = result
        self._ticks_cache[size] = ticks_crossed
        return result

    def quote_exact_out_with_ticks(self, reth_out_wei: int) -> tuple[WstethQuotePoint, int] | None:
        pt = self.quote_exact_out(reth_out_wei)
        if pt is None:
            return None
        return pt, self._ticks_cache.get(pt.reth_out_wei, 0)

    def discrete_sizes_up_to(self, max_reth_wei: int) -> tuple[int, ...]:
        if self._forward_oracle is None:
            return ()
        return tuple(sorted(s for s in self._forward_oracle.exact_points if 0 < s <= max_reth_wei))

    def max_fillable_up_to(self, max_reth_wei: int) -> int:
        cap = _strict_int(max_reth_wei, "max_reth_wei", low=1)
        if not self.is_continuous:
            sizes = self.discrete_sizes_up_to(cap)
            return 0 if not sizes else sizes[-1]
        if self.osaka_anchor is not None:
            return min(cap, self.osaka_anchor.virtual_reth_reserve_wei - 1)
        if self._forward_oracle is not None and self._forward_oracle.curve_bounds_by_pool:
            curve_max = max(
                upper for _, upper in self._forward_oracle.curve_bounds_by_pool.values()
            )
            exact_max = max(self._forward_oracle.exact_points, default=0)
            upper_cand = min(cap, max(curve_max, exact_max))
            if upper_cand > 0 and self.quote_exact_out(upper_cand) is not None:
                return upper_cand
            valid_points = [s for s in self._forward_oracle.exact_points if 0 < s <= cap]
            for lower, upper in self._forward_oracle.curve_bounds_by_pool.values():
                if lower < cap:
                    probe_lo = min(cap, lower + 1)
                    if probe_lo <= upper and self.quote_exact_out(probe_lo) is not None:
                        valid_points.append(probe_lo)
            if not valid_points:
                return 0
            lo = max(valid_points)
            hi = min(cap, max(curve_max, exact_max))
            if hi <= lo:
                return lo
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if self.quote_exact_out(mid) is not None:
                    lo = mid
                else:
                    hi = mid
            return lo

        if self.quote_exact_out(cap) is not None:
            return cap
        if self.quote_exact_out(1) is None:
            return 0
        lo = 1
        hi = cap
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.quote_exact_out(mid) is not None:
                lo = mid
            else:
                hi = mid
        return lo


def parse_wsteth_pools_snapshot(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> WstethDeepOracle:
    """Fail-closed verify an ``oasis.reth-wsteth-pools-snapshot.v1`` multi-tick pool snapshot."""
    raw = _require_mapping(doc, "wsteth_pools")
    if _contains_float(raw):
        raise ValueError("wsteth_pools contains floats")
    if type(verify_report_sha256) is not bool:
        raise TypeError("verify_report_sha256 must be a bool")
    if raw.get("schema") != WSTETH_POOLS_SNAPSHOT_SCHEMA:
        raise ValueError(f"wsteth_pools.schema must be {WSTETH_POOLS_SNAPSHOT_SCHEMA!r}")
    if _strict_int(raw.get("chain_id"), "wsteth_pools.chain_id") != MAINNET_CHAIN_ID:
        raise ValueError("wsteth_pools.chain_id must be 1")
    if raw.get("shadow_only") is not True:
        raise ValueError("wsteth_pools.shadow_only must be true")
    _require_authority_locked(raw, "wsteth_pools")
    for flag in _AUTHORITY_FLAG_KEYS:
        if raw.get(flag) is not False:
            raise ValueError(f"wsteth_pools.{flag} must be false")

    digest = _require_sha256(raw.get("report_sha256"), "wsteth_pools.report_sha256")
    if verify_report_sha256:
        body = {k: v for k, v in raw.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != digest:
            raise ValueError("wsteth_pools.report_sha256 mismatch")

    max_ticks = _strict_int(
        raw.get("max_ticks_per_pool", MAX_TICKS_PER_POOL),
        "wsteth_pools.max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    ek_pool = _normalize_wsteth_pool_state(
        raw.get("ekubo_eth_wsteth_pool"), "wsteth_pools.ekubo_eth_wsteth_pool", is_ekubo=True
    )
    ek_ticks = _normalize_pool_ticks(
        raw.get("ekubo_eth_wsteth_ticks"),
        "wsteth_pools.ekubo_eth_wsteth_ticks",
        is_ekubo=True,
    )

    has_single_v4 = "univ4_wsteth_reth_pool" in raw and raw["univ4_wsteth_reth_pool"] is not None
    has_multi_v4 = "univ4_wsteth_reth_pools" in raw and raw["univ4_wsteth_reth_pools"] is not None
    if has_single_v4 == has_multi_v4:
        raise ValueError(
            "wsteth_pools must provide exactly one of univ4_wsteth_reth_pool "
            "or univ4_wsteth_reth_pools"
        )

    v4_pools: list[Mapping[str, Any]] = []
    v4_ticks_by_pool: dict[str, tuple[dict[str, Any], ...]] = {}
    if has_single_v4:
        single_v4 = _normalize_wsteth_pool_state(
            raw["univ4_wsteth_reth_pool"], "wsteth_pools.univ4_wsteth_reth_pool", is_ekubo=False
        )
        v4_pools.append(single_v4)
        pid = single_v4.get("pool_id")
        if type(pid) is not str or pid not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            raise ValueError("wsteth_pools.univ4_wsteth_reth_pool has non-canonical pool_id")
        v4_ticks_by_pool[pid] = _normalize_pool_ticks(
            raw.get("univ4_wsteth_reth_ticks"),
            "wsteth_pools.univ4_wsteth_reth_ticks",
            is_ekubo=False,
        )
    else:
        raw_v4_list = raw["univ4_wsteth_reth_pools"]
        if not isinstance(raw_v4_list, list) or not raw_v4_list:
            raise ValueError("wsteth_pools.univ4_wsteth_reth_pools must be a non-empty list")
        for idx, item in enumerate(raw_v4_list):
            v4_pools.append(
                _normalize_wsteth_pool_state(
                    item, f"wsteth_pools.univ4_wsteth_reth_pools[{idx}]", is_ekubo=False
                )
            )
        raw_ticks_map = raw.get("univ4_wsteth_reth_ticks_by_pool")
        if raw_ticks_map is not None:
            t_map = _require_mapping(raw_ticks_map, "wsteth_pools.univ4_wsteth_reth_ticks_by_pool")
            for pid, raw_t in t_map.items():
                if pid not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
                    raise ValueError(
                        f"wsteth_pools.univ4_wsteth_reth_ticks_by_pool unknown pool_id {pid!r}"
                    )
                v4_ticks_by_pool[pid] = _normalize_pool_ticks(
                    raw_t,
                    f"wsteth_pools.univ4_wsteth_reth_ticks_by_pool[{pid}]",
                    is_ekubo=False,
                )

    # Probe once at 10^15 wei (0.001 rETH) via canonical reth_wsteth_quoter to fail closed on any
    # corrupt pool state, wrong orientation, non-aligned ticks, or invalid liquidity transitions.
    probe = select_best_wsteth_two_hop_quote(
        ek_pool,
        v4_pools,
        10**15,
        ekubo_ticks=ek_ticks,
        v4_ticks_by_pool=v4_ticks_by_pool,
        max_ticks=max_ticks,
    )
    if probe.get("status") != "quoted":
        raise ValueError(
            f"wsteth_pools failed canonical two-hop sanity quote: status={probe.get('status')!r}"
        )

    return WstethDeepOracle(
        curve_source=CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
        source_schema=WSTETH_POOLS_SNAPSHOT_SCHEMA,
        source_sha256=digest,
        is_continuous=True,
        ekubo_pool=ek_pool,
        ekubo_ticks=ek_ticks,
        v4_pools=v4_pools,
        v4_ticks_by_pool=v4_ticks_by_pool,
        max_ticks_per_pool=max_ticks,
    )


def _parse_wsteth_forward_replay(
    raw: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> WstethDeepOracle:
    """Fail-closed verify ``oasis.reth-wsteth-forward-replay.v1`` and build a quote-table oracle."""
    if _contains_float(raw):
        raise ValueError("wsteth_forward_replay contains floats")
    if _strict_int(raw.get("chain_id"), "wsteth_forward_replay.chain_id") != MAINNET_CHAIN_ID:
        raise ValueError("wsteth_forward_replay.chain_id must be 1")
    _require_authority_locked(raw, "wsteth_forward_replay")
    for flag in _AUTHORITY_FLAG_KEYS:
        if raw.get(flag) is not False:
            raise ValueError(f"wsteth_forward_replay.{flag} must be false")

    digest = _require_sha256(raw.get("report_sha256"), "wsteth_forward_replay.report_sha256")
    if verify_report_sha256:
        body = {k: v for k, v in raw.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != digest:
            raise ValueError("wsteth_forward_replay.report_sha256 mismatch")

    two_hop = _require_mapping(
        raw.get("two_hop_validation"), "wsteth_forward_replay.two_hop_validation"
    )
    comparisons = two_hop.get("comparisons")
    if not isinstance(comparisons, list) or not comparisons:
        raise ValueError("wsteth_forward_replay.two_hop_validation.comparisons must be non-empty")

    by_size: dict[int, WstethQuotePoint] = {}
    for idx, entry in enumerate(comparisons):
        row = _require_mapping(entry, f"comparisons[{idx}]")
        if row.get("route_class") != ROUTE_CLASS_WSTETH_TWO_HOP:
            raise ValueError(
                f"comparisons[{idx}].route_class must be {ROUTE_CLASS_WSTETH_TWO_HOP!r}"
            )
        if row.get("leg1_pool_id") != EKUBO_ETH_WSTETH_POOL_ID:
            raise ValueError(f"comparisons[{idx}].leg1_pool_id must match canonical Ekubo pool")
        leg2_pid = row.get("leg2_pool_id")
        if type(leg2_pid) is not str or leg2_pid not in _V4_VENUE_BY_POOL_ID:
            raise ValueError(f"comparisons[{idx}].leg2_pool_id is not a canonical UniV4 pool")
        reth_out = _decimal_int(row.get("reth_out_wei"), f"comparisons[{idx}].reth_out_wei", low=1)
        raw_eth = row.get("quoted_leg1_eth_in_wei")
        if raw_eth is None:
            raw_eth = row.get("realized_leg1_eth_in_wei")
        eth_in = _decimal_int(raw_eth, f"comparisons[{idx}].eth_in_wei", low=1)
        raw_ws = row.get("quoted_leg2_wsteth_in_wei")
        if raw_ws is None:
            raw_ws = row.get("realized_leg2_wsteth_in_wei")
        wsteth_in = (
            None
            if raw_ws is None
            else _decimal_int(raw_ws, f"comparisons[{idx}].wsteth_in_wei", low=1)
        )
        venue = _V4_VENUE_BY_POOL_ID[leg2_pid]
        cand = WstethQuotePoint(
            reth_out_wei=reth_out,
            eth_in_wei=eth_in,
            wsteth_intermediate_wei=wsteth_in,
            leg2_venue=venue,
        )
        prev = by_size.get(reth_out)
        # Keep conservative (highest eth_in_wei) point when duplicate sizes appear across blocks.
        if prev is None or (cand.eth_in_wei, cand.leg2_venue) > (prev.eth_in_wei, prev.leg2_venue):
            by_size[reth_out] = cand

    sorted_points: dict[int, WstethQuotePoint] = {}
    prev_eth = 0
    for size in sorted(by_size):
        pt = by_size[size]
        if pt.eth_in_wei < prev_eth:
            raise ValueError(
                "wsteth_forward_replay extracted points have non-monotonic eth_in_wei across sizes"
            )
        prev_eth = pt.eth_in_wei
        sorted_points[size] = pt

    forward_oracle = WstethTwoHopQuoteOracle(
        source_schema=WSTETH_FORWARD_REPLAY_SCHEMA,
        source_sha256=digest,
        exact_points=sorted_points,
        leg1_curve=None,
        leg2_curves=None,
        curve_bounds_by_pool={},
    )
    return WstethDeepOracle(
        curve_source=CURVE_SOURCE_QUOTE_TABLE,
        source_schema=WSTETH_FORWARD_REPLAY_SCHEMA,
        source_sha256=digest,
        is_continuous=False,
        forward_oracle=forward_oracle,
    )


def parse_wsteth_forward_source(
    doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool = True,
) -> WstethDeepOracle:
    """Parse any supported ``--wsteth-forward-json`` artifact into a unified oracle."""
    raw = _require_mapping(doc, "wsteth_forward")
    if _contains_float(raw):
        raise ValueError("wsteth_forward contains floats")
    schema = raw.get("schema")
    if schema == WSTETH_FORWARD_REPLAY_SCHEMA:
        return _parse_wsteth_forward_replay(raw, verify_report_sha256=verify_report_sha256)
    if schema in (
        WSTETH_FORWARD_SHADOW_SCHEMA,
        WSTETH_TWO_HOP_LADDER_SCHEMA,
        WSTETH_QUOTE_TABLE_SCHEMA,
    ):
        oracle = parse_wsteth_two_hop_quotes(raw, verify_report_sha256=verify_report_sha256)
        has_curves = (
            oracle.leg1_curve is not None
            and oracle.leg2_curves is not None
            and bool(oracle.curve_bounds_by_pool)
        )
        return WstethDeepOracle(
            curve_source=(
                CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT if has_curves else CURVE_SOURCE_QUOTE_TABLE
            ),
            source_schema=oracle.source_schema,
            source_sha256=oracle.source_sha256,
            is_continuous=has_curves,
            forward_oracle=oracle,
        )
    raise ValueError(
        f"unsupported wsteth_forward schema {schema!r}; expected one of "
        f"{WSTETH_FORWARD_SHADOW_SCHEMA!r}, {WSTETH_TWO_HOP_LADDER_SCHEMA!r}, "
        f"{WSTETH_QUOTE_TABLE_SCHEMA!r}, or {WSTETH_FORWARD_REPLAY_SCHEMA!r}"
    )


def build_osaka_anchored_wsteth_oracle(
    drill: ParsedOsakaWhaleDrill,
    *,
    anchor_impact_bps: int = DEFAULT_OSAKA_ANCHOR_IMPACT_BPS,
) -> WstethDeepOracle:
    """Build a conservative pure-integer constant-product wstETH curve anchored to Osaka drill."""
    checked_bps = _strict_int(
        anchor_impact_bps,
        "osaka_anchor_impact_bps",
        low=MIN_OSAKA_ANCHOR_IMPACT_BPS,
        high=MAX_OSAKA_ANCHOR_IMPACT_BPS,
    )
    virtual_reserve = (drill.wsteth_reth_burned_wei * BPS_SCALE) // checked_bps
    if virtual_reserve <= drill.wsteth_reth_burned_wei:
        raise ValueError("anchor_impact_bps yields virtual_reth_reserve_wei <= anchor_reth_burned")
    calibration = OsakaAnchorCalibration(
        anchor_reth_burned_wei=drill.wsteth_reth_burned_wei,
        anchor_eth_spent_wei=drill.wsteth_eth_spent_wei,
        anchor_eth_redeemed_wei=drill.wsteth_eth_redeemed_wei,
        anchor_impact_bps=checked_bps,
        virtual_reth_reserve_wei=virtual_reserve,
        leg2_venue=drill.wsteth_leg2_venue,
    )
    return WstethDeepOracle(
        curve_source=CURVE_SOURCE_OSAKA_DRILL_ANCHORED,
        source_schema=OSAKA_WHALE_DRILL_SCHEMA,
        source_sha256=drill.report_sha256,
        is_continuous=True,
        osaka_anchor=calibration,
    )


# ---------------------------------------------------------------------------
# Memoized Ekubo Direct multi-tick oracle (reusing cl_multitick_router)
# ---------------------------------------------------------------------------


class _EkuboDirectOracle:
    """Memoized exact pure-integer multi-tick quoter for Ekubo Direct ``ETH -> rETH``."""

    def __init__(
        self,
        book: FrozenOrderbook,
        *,
        exchange_rate_wad: int,
    ) -> None:
        ekubo_pools = [p for p in book.pools if p.get("venue") == EKUBO_ETH_RETH_VENUE]
        if len(ekubo_pools) != 1:
            raise ValueError(
                f"cl_probe must contain exactly one usable {EKUBO_ETH_RETH_VENUE!r} pool"
            )
        self._pool = dict(ekubo_pools[0])
        self._deltas: tuple[TickLiquidityDelta, ...] = book.tick_deltas_by_venue.get(
            EKUBO_ETH_RETH_VENUE, ()
        )
        self._exchange_rate_wad = exchange_rate_wad
        self._max_tick_steps = max(DEFAULT_MAX_TICK_STEPS, len(self._deltas) + 1)
        self._cache: dict[int, ClMultiTickQuote | None] = {}
        self.pool_id = str(self._pool["pool_id"])
        self.ticks_available = len(self._deltas)

    def quote_raw(self, reth_out_wei: int) -> ClMultiTickQuote | None:
        size = _strict_int(reth_out_wei, "reth_out_wei", low=1)
        if size not in self._cache:
            self._cache[size] = quote_pool_multitick_exact_out(
                self._pool,
                size,
                tick_deltas=self._deltas,
                max_tick_steps=self._max_tick_steps,
                exchange_rate_wad=self._exchange_rate_wad,
            )
        return self._cache[size]

    def quote_filled(self, reth_out_wei: int) -> ClMultiTickQuote | None:
        q = self.quote_raw(reth_out_wei)
        if q is None or not q.fully_filled:
            return None
        return q

    def max_fillable_up_to(self, max_reth_wei: int) -> int:
        cap = _strict_int(max_reth_wei, "max_reth_wei", low=1)
        probe = self.quote_raw(cap)
        if probe is None or probe.filled_reth_wei <= 0:
            return 0
        if probe.fully_filled:
            return cap
        filled = probe.filled_reth_wei
        if self.quote_filled(filled) is not None:
            return filled
        # Defensive exact binary search if tick-boundary rounding left filled 1-2 wei above fill.
        lo = 0
        hi = filled
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.quote_filled(mid) is not None:
                lo = mid
            else:
                hi = mid
        return lo


# ---------------------------------------------------------------------------
# Pure-integer optimization for single venues & disjoint dual-deep split
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _RawAllocation:
    """Optimal allocation maximizing gross profit minus dynamic cross-tick gas cost."""

    feasible: bool
    infeasible_reason: str | None
    ekubo_reth_burned_wei: int
    wsteth_reth_burned_wei: int
    ekubo_eth_in_wei: int
    wsteth_eth_in_wei: int
    wsteth_intermediate_wei: int | None
    wsteth_leg2_venue: str | None
    eth_redeemed_wei: int
    gross_profit_wei: int
    objective_wei: int
    ekubo_ticks_crossed: int
    wsteth_ticks_crossed: int

    @property
    def total_reth_burned_wei(self) -> int:
        return self.ekubo_reth_burned_wei + self.wsteth_reth_burned_wei

    @property
    def total_eth_in_wei(self) -> int:
        return self.ekubo_eth_in_wei + self.wsteth_eth_in_wei


def _infeasible_allocation(reason: str) -> _RawAllocation:
    return _RawAllocation(
        feasible=False,
        infeasible_reason=reason,
        ekubo_reth_burned_wei=0,
        wsteth_reth_burned_wei=0,
        ekubo_eth_in_wei=0,
        wsteth_eth_in_wei=0,
        wsteth_intermediate_wei=None,
        wsteth_leg2_venue=None,
        eth_redeemed_wei=0,
        gross_profit_wei=0,
        objective_wei=0,
        ekubo_ticks_crossed=0,
        wsteth_ticks_crossed=0,
    )


def _alloc_rank(alloc: _RawAllocation) -> tuple[int, int, int]:
    """Deterministic ranking: max objective_wei, then smaller total volume, then larger Ekubo."""
    return (alloc.objective_wei, -alloc.total_reth_burned_wei, alloc.ekubo_reth_burned_wei)


def _optimize_ekubo_single(
    ekubo: _EkuboDirectOracle,
    *,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int = 0,
    base_fee_wei: int = 0,
) -> _RawAllocation:
    cap = min(max_burnable_reth_wei, ekubo_max_fillable_wei)
    if cap <= 0:
        return _infeasible_allocation("ekubo_direct_zero_fillable_depth")

    def _eval(q_e: int) -> _RawAllocation | None:
        quote = ekubo.quote_filled(q_e)
        if quote is None:
            return None
        redeemed = (q_e * exchange_rate_wad) // WAD
        gross = redeemed - quote.eth_in_wei
        extra_cost = quote.ticks_crossed * ekubo_per_crossed_tick_gas * base_fee_wei
        return _RawAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_reth_burned_wei=q_e,
            wsteth_reth_burned_wei=0,
            ekubo_eth_in_wei=quote.eth_in_wei,
            wsteth_eth_in_wei=0,
            wsteth_intermediate_wei=None,
            wsteth_leg2_venue=None,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_cost,
            ekubo_ticks_crossed=quote.ticks_crossed,
            wsteth_ticks_crossed=0,
        )

    grid: list[int] = sorted(
        {
            *(
                (cap * k) // grid_steps
                for k in range(1, grid_steps + 1)
                if (cap * k) // grid_steps >= 1
            ),
            1,
            cap,
        }
    )
    best: _RawAllocation | None = None
    best_idx = 0
    evaluated: list[tuple[int, _RawAllocation]] = []
    for q_e in grid:
        cand = _eval(q_e)
        if cand is None:
            continue
        evaluated.append((q_e, cand))
        if best is None or _alloc_rank(cand) > _alloc_rank(best):
            best = cand
            best_idx = len(evaluated) - 1

    if best is None:
        return _infeasible_allocation("ekubo_direct_unfillable")

    lo = evaluated[max(0, best_idx - 1)][0] if best_idx > 0 else 1
    hi = evaluated[min(len(evaluated) - 1, best_idx + 1)][0]
    tol = max(1, cap // 10_000)
    while hi - lo > tol:
        m1 = lo + (hi - lo) // 3
        m2 = hi - (hi - lo) // 3
        c1 = _eval(m1)
        c2 = _eval(m2)
        if c1 is not None and _alloc_rank(c1) > _alloc_rank(best):
            best = c1
        if c2 is not None and _alloc_rank(c2) > _alloc_rank(best):
            best = c2
        if c1 is None and c2 is None:
            break
        if c2 is None or (c1 is not None and _alloc_rank(c1) >= _alloc_rank(c2)):
            hi = m2
        else:
            lo = m1

    # Check exact midpoint & endpoints after ternary shrink.
    for edge in (lo, (lo + hi) // 2, hi):
        if 1 <= edge <= cap:
            cand = _eval(edge)
            if cand is not None and _alloc_rank(cand) > _alloc_rank(best):
                best = cand
    return best


def _optimize_wsteth_single(
    wsteth: WstethDeepOracle,
    *,
    max_burnable_reth_wei: int,
    wsteth_max_fillable_wei: int,
    exchange_rate_wad: int,
    grid_steps: int,
    wsteth_per_crossed_tick_gas: int = 0,
    base_fee_wei: int = 0,
) -> _RawAllocation:
    cap = min(max_burnable_reth_wei, wsteth_max_fillable_wei)
    if cap <= 0:
        return _infeasible_allocation("wsteth_two_hop_zero_fillable_depth")

    def _eval(q_w: int) -> _RawAllocation | None:
        quoted = wsteth.quote_exact_out_with_ticks(q_w)
        if quoted is None:
            return None
        pt, ws_ticks = quoted
        redeemed = (q_w * exchange_rate_wad) // WAD
        gross = redeemed - pt.eth_in_wei
        extra_cost = ws_ticks * wsteth_per_crossed_tick_gas * base_fee_wei
        return _RawAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_reth_burned_wei=0,
            wsteth_reth_burned_wei=q_w,
            ekubo_eth_in_wei=0,
            wsteth_eth_in_wei=pt.eth_in_wei,
            wsteth_intermediate_wei=pt.wsteth_intermediate_wei,
            wsteth_leg2_venue=pt.leg2_venue,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_cost,
            ekubo_ticks_crossed=0,
            wsteth_ticks_crossed=ws_ticks,
        )

    if not wsteth.is_continuous:
        best_disc: _RawAllocation | None = None
        for q_w in wsteth.discrete_sizes_up_to(cap):
            cand = _eval(q_w)
            if cand is not None and (
                best_disc is None or _alloc_rank(cand) > _alloc_rank(best_disc)
            ):
                best_disc = cand
        if best_disc is None:
            return _infeasible_allocation("wsteth_two_hop_no_verified_quote_within_capacity")
        return best_disc

    grid_set: set[int] = {
        *(
            (cap * k) // grid_steps
            for k in range(1, grid_steps + 1)
            if (cap * k) // grid_steps >= 1
        ),
        1,
        cap,
    }
    for s in wsteth.discrete_sizes_up_to(cap):
        grid_set.add(s)
    if wsteth.osaka_anchor is not None and 1 <= wsteth.osaka_anchor.anchor_reth_burned_wei <= cap:
        grid_set.add(wsteth.osaka_anchor.anchor_reth_burned_wei)
    grid = sorted(grid_set)

    best: _RawAllocation | None = None
    best_idx = 0
    evaluated: list[tuple[int, _RawAllocation]] = []
    for q_w in grid:
        cand = _eval(q_w)
        if cand is None:
            continue
        evaluated.append((q_w, cand))
        if best is None or _alloc_rank(cand) > _alloc_rank(best):
            best = cand
            best_idx = len(evaluated) - 1

    if best is None:
        return _infeasible_allocation("wsteth_two_hop_unfillable")

    lo = evaluated[max(0, best_idx - 1)][0] if best_idx > 0 else 1
    hi = evaluated[min(len(evaluated) - 1, best_idx + 1)][0]
    tol = max(1, cap // 10_000)
    while hi - lo > tol:
        m1 = lo + (hi - lo) // 3
        m2 = hi - (hi - lo) // 3
        c1 = _eval(m1)
        c2 = _eval(m2)
        if c1 is not None and _alloc_rank(c1) > _alloc_rank(best):
            best = c1
        if c2 is not None and _alloc_rank(c2) > _alloc_rank(best):
            best = c2
        if c1 is None and c2 is None:
            break
        if c2 is None or (c1 is not None and _alloc_rank(c1) >= _alloc_rank(c2)):
            hi = m2
        else:
            lo = m1

    for edge in (lo, (lo + hi) // 2, hi):
        if 1 <= edge <= cap:
            cand = _eval(edge)
            if cand is not None and _alloc_rank(cand) > _alloc_rank(best):
                best = cand
    return best


def _optimize_dual_disjoint_split(
    ekubo: _EkuboDirectOracle,
    wsteth: WstethDeepOracle,
    *,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    wsteth_max_fillable_wei: int,
    ekubo_single_opt: _RawAllocation,
    wsteth_single_opt: _RawAllocation,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
    base_fee_wei: int = 0,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
) -> _RawAllocation:
    """Exact pure-integer optimization over disjoint ``(q_e, q_w >= floor, q_e + q_w <= max)``."""
    has_floor = min_dual_leg_reth_wei > 0
    min_leg = min_dual_leg_reth_wei if has_floor else 1
    two_min_leg = 2 * min_leg
    if max_burnable_reth_wei < two_min_leg:
        return _infeasible_allocation(
            "max_burnable_below_min_dual_leg_floor"
            if has_floor
            else "max_burnable_too_small_for_dual_split"
        )
    if ekubo_max_fillable_wei < 1 or wsteth_max_fillable_wei < 1:
        return _infeasible_allocation("one_or_both_venues_zero_fillable_depth")
    cap_e = min(max_burnable_reth_wei - min_leg, ekubo_max_fillable_wei)
    cap_w = min(max_burnable_reth_wei - min_leg, wsteth_max_fillable_wei)
    if cap_e < min_leg or cap_w < min_leg:
        return _infeasible_allocation("venue_fillable_depth_below_min_dual_leg_floor")

    def _eval_pair(q_e: int, q_w: int) -> _RawAllocation | None:
        if (
            q_e < min_leg
            or q_w < min_leg
            or q_e > cap_e
            or q_w > cap_w
            or q_e + q_w > max_burnable_reth_wei
        ):
            return None
        eq = ekubo.quote_filled(q_e)
        if eq is None:
            return None
        wq_pair = wsteth.quote_exact_out_with_ticks(q_w)
        if wq_pair is None:
            return None
        wq, ws_ticks = wq_pair
        total_reth = q_e + q_w
        redeemed = (total_reth * exchange_rate_wad) // WAD
        total_eth_in = eq.eth_in_wei + wq.eth_in_wei
        gross = redeemed - total_eth_in
        extra_tick_gas = (
            eq.ticks_crossed * ekubo_per_crossed_tick_gas + ws_ticks * wsteth_per_crossed_tick_gas
        )
        return _RawAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_reth_burned_wei=q_e,
            wsteth_reth_burned_wei=q_w,
            ekubo_eth_in_wei=eq.eth_in_wei,
            wsteth_eth_in_wei=wq.eth_in_wei,
            wsteth_intermediate_wei=wq.wsteth_intermediate_wei,
            wsteth_leg2_venue=wq.leg2_venue,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_tick_gas * base_fee_wei,
            ekubo_ticks_crossed=eq.ticks_crossed,
            wsteth_ticks_crossed=ws_ticks,
        )

    best: _RawAllocation | None = None

    def _consider(cand: _RawAllocation | None) -> None:
        nonlocal best
        if cand is not None and (best is None or _alloc_rank(cand) > _alloc_rank(best)):
            best = cand

    # Discrete wstETH quote-table path: zero interpolation on wstETH; exact Ekubo partner search.
    if not wsteth.is_continuous:
        ws_sizes = [q_w for q_w in wsteth.discrete_sizes_up_to(cap_w) if q_w >= min_leg]
        if not ws_sizes:
            return _infeasible_allocation("wsteth_two_hop_no_verified_quote_within_split_capacity")
        for q_w in ws_sizes:
            rem_e = min(cap_e, max_burnable_reth_wei - q_w)
            if rem_e < min_leg:
                continue
            ek_partner = _optimize_ekubo_single(
                ekubo,
                max_burnable_reth_wei=rem_e,
                ekubo_max_fillable_wei=cap_e,
                exchange_rate_wad=exchange_rate_wad,
                grid_steps=grid_steps,
                ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                base_fee_wei=base_fee_wei,
            )
            if ek_partner.feasible:
                _consider(_eval_pair(ek_partner.ekubo_reth_burned_wei, q_w))
            if has_floor:
                _consider(_eval_pair(min_leg, q_w))
            _consider(_eval_pair(rem_e, q_w))
        if best is None:
            return _infeasible_allocation("dual_split_no_feasible_pair")
        return best

    if has_floor:
        surplus = max_burnable_reth_wei - two_min_leg
        if surplus == 0:
            only_cand = _eval_pair(min_leg, min_leg)
            if only_cand is None:
                return _infeasible_allocation("dual_split_no_feasible_pair")
            return only_cand

        step = max(1, surplus // grid_steps)
        max_k = min(grid_steps, surplus // step)

        q_by_k: list[int] = []
        tot_by_k: list[int] = []
        redeemed_by_k: list[int] = []
        floor_ek_grid: dict[int, ClMultiTickQuote] = {}
        floor_ws_grid: dict[int, tuple[WstethQuotePoint, int]] = {}
        for k in range(max_k + 1):
            offset = k * step
            q = min_leg + offset
            tot = two_min_leg + offset
            q_by_k.append(q)
            tot_by_k.append(tot)
            redeemed_by_k.append(
                (tot * exchange_rate_wad) // WAD if tot <= max_burnable_reth_wei else 0
            )
            if q <= cap_e:
                eq = ekubo.quote_filled(q)
                if eq is not None:
                    floor_ek_grid[k] = eq
            if q <= cap_w:
                wq_pair = wsteth.quote_exact_out_with_ticks(q)
                if wq_pair is not None:
                    floor_ws_grid[k] = wq_pair

        # 1a. Exact 2D grid scan over `0 <= k_e, k_w, k_e + k_w <= max_k`.
        floor_best_grid_pair: tuple[int, int] | None = None
        floor_best_grid_rank: tuple[int, int, int] | None = None
        for k_e, eq in floor_ek_grid.items():
            q_e = q_by_k[k_e]
            max_kw = max_k - k_e
            for k_w, (wq, ws_ticks) in floor_ws_grid.items():
                if k_w > max_kw:
                    break
                k_tot = k_e + k_w
                total_q = tot_by_k[k_tot]
                if total_q > max_burnable_reth_wei:
                    break
                redeemed = redeemed_by_k[k_tot]
                gross = redeemed - eq.eth_in_wei - wq.eth_in_wei
                extra_tick_gas = (
                    eq.ticks_crossed * ekubo_per_crossed_tick_gas
                    + ws_ticks * wsteth_per_crossed_tick_gas
                )
                objective = gross - extra_tick_gas * base_fee_wei
                rank = (objective, -total_q, q_e)
                if floor_best_grid_rank is None or rank > floor_best_grid_rank:
                    floor_best_grid_rank = rank
                    floor_best_grid_pair = (q_e, q_by_k[k_w])

        if floor_best_grid_pair is not None:
            _consider(_eval_pair(floor_best_grid_pair[0], floor_best_grid_pair[1]))

        # 1b. Exact discrete marginal-cost water-fill starting at `(min_leg, min_leg)`.
        if 0 in floor_ek_grid and 0 in floor_ws_grid:
            k_e = 0
            k_w = 0
            _consider(_eval_pair(q_by_k[0], q_by_k[0]))
            while k_e + k_w < max_k:
                cand_e = (k_e + 1) in floor_ek_grid
                cand_w = (k_w + 1) in floor_ws_grid
                if not cand_e and not cand_w:
                    break
                if cand_e:
                    e_next = floor_ek_grid[k_e + 1]
                    e_cur = floor_ek_grid[k_e]
                    floor_mc_e: int | None = (
                        e_next.eth_in_wei
                        + e_next.ticks_crossed * ekubo_per_crossed_tick_gas * base_fee_wei
                    ) - (
                        e_cur.eth_in_wei
                        + e_cur.ticks_crossed * ekubo_per_crossed_tick_gas * base_fee_wei
                    )
                else:
                    floor_mc_e = None
                if cand_w:
                    w_next_pt, w_next_ticks = floor_ws_grid[k_w + 1]
                    w_cur_pt, w_cur_ticks = floor_ws_grid[k_w]
                    floor_mc_w: int | None = (
                        w_next_pt.eth_in_wei
                        + w_next_ticks * wsteth_per_crossed_tick_gas * base_fee_wei
                    ) - (
                        w_cur_pt.eth_in_wei
                        + w_cur_ticks * wsteth_per_crossed_tick_gas * base_fee_wei
                    )
                else:
                    floor_mc_w = None
                k_tot = k_e + k_w
                next_tot = tot_by_k[k_tot + 1]
                if next_tot > max_burnable_reth_wei:
                    break
                mv = redeemed_by_k[k_tot + 1] - redeemed_by_k[k_tot]
                if floor_mc_e is not None and (floor_mc_w is None or floor_mc_e <= floor_mc_w):
                    if floor_mc_e >= mv:
                        break
                    k_e += 1
                elif floor_mc_w is not None:
                    if floor_mc_w >= mv:
                        break
                    k_w += 1
                else:
                    break
                _consider(_eval_pair(q_by_k[k_e], q_by_k[k_w]))
            rem = max_burnable_reth_wei - tot_by_k[k_e + k_w]
            if rem > 0:
                _consider(_eval_pair(q_by_k[k_e] + rem, q_by_k[k_w]))
                _consider(_eval_pair(q_by_k[k_e], q_by_k[k_w] + rem))

        # 1c. Floor boundary, capacity-wall, and single-venue peak seed pairs.
        floor_boundary_candidates: list[tuple[int, int]] = [
            (min_leg, min_leg),
            (cap_e, min_leg),
            (min_leg, cap_w),
            (cap_e, min(cap_w, max_burnable_reth_wei - cap_e)),
            (min(cap_e, max_burnable_reth_wei - cap_w), cap_w),
        ]
        for k_w in floor_ws_grid:
            q_w = q_by_k[k_w]
            if cap_e + q_w <= max_burnable_reth_wei:
                floor_boundary_candidates.append((cap_e, q_w))
        for k_e in floor_ek_grid:
            q_e = q_by_k[k_e]
            if q_e + cap_w <= max_burnable_reth_wei:
                floor_boundary_candidates.append((q_e, cap_w))

        if ekubo_single_opt.feasible and wsteth_single_opt.feasible:
            pe = max(min_leg, min(cap_e, ekubo_single_opt.ekubo_reth_burned_wei))
            pw = max(min_leg, min(cap_w, wsteth_single_opt.wsteth_reth_burned_wei))
            floor_boundary_candidates.append((pe, min_leg))
            floor_boundary_candidates.append((min_leg, pw))
            if pe + pw <= max_burnable_reth_wei:
                floor_boundary_candidates.append((pe, pw))
            else:
                floor_boundary_candidates.append((pe, min(cap_w, max_burnable_reth_wei - pe)))
                floor_boundary_candidates.append((min(cap_e, max_burnable_reth_wei - pw), pw))
        elif ekubo_single_opt.feasible:
            pe = max(min_leg, min(cap_e, ekubo_single_opt.ekubo_reth_burned_wei))
            floor_boundary_candidates.append((pe, min_leg))
            floor_boundary_candidates.append((pe, min(cap_w, max_burnable_reth_wei - pe)))
        elif wsteth_single_opt.feasible:
            pw = max(min_leg, min(cap_w, wsteth_single_opt.wsteth_reth_burned_wei))
            floor_boundary_candidates.append((min_leg, pw))
            floor_boundary_candidates.append((min(cap_e, max_burnable_reth_wei - pw), pw))

        for b_e, b_w in floor_boundary_candidates:
            _consider(_eval_pair(b_e, b_w))

        if best is None:
            return _infeasible_allocation("dual_split_no_feasible_pair")

        # Stage 2: Exact pure-integer 2D coordinate & transfer refinement with floor clamping.
        delta = max(1, step // 2)
        min_delta = max(1, surplus // BPS_SCALE)
        refine_iters = 0
        max_refine_iters = 128
        while refine_iters < max_refine_iters:
            refine_iters += 1
            cur_e = best.ekubo_reth_burned_wei
            cur_w = best.wsteth_reth_burned_wei
            shift_e = min(delta, cur_e - min_leg) if cur_e > min_leg else 0
            shift_w = min(delta, cur_w - min_leg) if cur_w > min_leg else 0
            floor_neighbors: list[tuple[int, int]] = [(cur_e + delta, cur_w)]
            if shift_e > 0:
                floor_neighbors.append((cur_e - shift_e, cur_w))
            floor_neighbors.append((cur_e, cur_w + delta))
            if shift_w > 0:
                floor_neighbors.append((cur_e, cur_w - shift_w))
                floor_neighbors.append((cur_e + shift_w, cur_w - shift_w))
            if shift_e > 0:
                floor_neighbors.append((cur_e - shift_e, cur_w + shift_e))
            floor_neighbors.append((cur_e, min(cap_w, max_burnable_reth_wei - cur_e)))
            floor_neighbors.append((min(cap_e, max_burnable_reth_wei - cur_w), cur_w))
            improved = False
            for n_e, n_w in floor_neighbors:
                if n_e == cur_e and n_w == cur_w:
                    continue
                cand = _eval_pair(n_e, n_w)
                if cand is not None and _alloc_rank(cand) > _alloc_rank(best):
                    best = cand
                    improved = True
            if improved:
                continue
            if delta <= min_delta:
                break
            delta = max(min_delta, delta // 2)

        return best

    # Continuous path: Stage 1 precomputes O(N) Ekubo & wstETH arrays + exact marginal-cost
    # water-fill + full O(N^2) grid scan (zero extra pool calls) + exact boundary & peak pairs.
    step = max(1, max_burnable_reth_wei // grid_steps)
    max_k = min(grid_steps, max_burnable_reth_wei // step)

    ek_grid: dict[int, ClMultiTickQuote] = {}
    ws_grid: dict[int, tuple[WstethQuotePoint, int]] = {}
    for k in range(1, max_k):
        q = k * step
        if q <= cap_e:
            eq = ekubo.quote_filled(q)
            if eq is not None:
                ek_grid[k] = eq
        if q <= cap_w:
            wq_pair = wsteth.quote_exact_out_with_ticks(q)
            if wq_pair is not None:
                ws_grid[k] = wq_pair

    # 1a. Full (k_e, k_w) grid scan over precomputed O(N) cost tables (pure int arithmetic).
    best_grid_pair: tuple[int, int] | None = None
    best_grid_rank: tuple[int, int, int] | None = None
    for k_e, eq in ek_grid.items():
        q_e = k_e * step
        for k_w, (wq, ws_ticks) in ws_grid.items():
            if k_e + k_w > max_k:
                break
            q_w = k_w * step
            total_q = q_e + q_w
            if total_q > max_burnable_reth_wei:
                break
            redeemed = (total_q * exchange_rate_wad) // WAD
            gross = redeemed - eq.eth_in_wei - wq.eth_in_wei
            extra_tick_gas = (
                eq.ticks_crossed * ekubo_per_crossed_tick_gas
                + ws_ticks * wsteth_per_crossed_tick_gas
            )
            objective = gross - extra_tick_gas * base_fee_wei
            rank = (objective, -total_q, q_e)
            if best_grid_rank is None or rank > best_grid_rank:
                best_grid_rank = rank
                best_grid_pair = (q_e, q_w)

    if best_grid_pair is not None:
        _consider(_eval_pair(best_grid_pair[0], best_grid_pair[1]))

    # 1b. Exact discrete marginal-cost water-fill across steps.
    if 1 in ek_grid and 1 in ws_grid and 2 * step <= max_burnable_reth_wei:
        k_e = 1
        k_w = 1
        _consider(_eval_pair(k_e * step, k_w * step))
        while k_e + k_w < max_k:
            cand_e = (k_e + 1) in ek_grid
            cand_w = (k_w + 1) in ws_grid
            if not cand_e and not cand_w:
                break
            if cand_e:
                e_next = ek_grid[k_e + 1]
                e_cur = ek_grid[k_e]
                mc_e: int | None = (
                    e_next.eth_in_wei
                    + e_next.ticks_crossed * ekubo_per_crossed_tick_gas * base_fee_wei
                ) - (
                    e_cur.eth_in_wei
                    + e_cur.ticks_crossed * ekubo_per_crossed_tick_gas * base_fee_wei
                )
            else:
                mc_e = None
            if cand_w:
                w_next_pt, w_next_ticks = ws_grid[k_w + 1]
                w_cur_pt, w_cur_ticks = ws_grid[k_w]
                mc_w: int | None = (
                    w_next_pt.eth_in_wei + w_next_ticks * wsteth_per_crossed_tick_gas * base_fee_wei
                ) - (w_cur_pt.eth_in_wei + w_cur_ticks * wsteth_per_crossed_tick_gas * base_fee_wei)
            else:
                mc_w = None
            cur_tot = (k_e + k_w) * step
            next_tot = cur_tot + step
            if next_tot > max_burnable_reth_wei:
                break
            mv = ((next_tot * exchange_rate_wad) // WAD) - ((cur_tot * exchange_rate_wad) // WAD)
            if mc_e is not None and (mc_w is None or mc_e <= mc_w):
                if mc_e >= mv:
                    break
                k_e += 1
            elif mc_w is not None:
                if mc_w >= mv:
                    break
                k_w += 1
            else:
                break
            _consider(_eval_pair(k_e * step, k_w * step))
        rem = max_burnable_reth_wei - (k_e + k_w) * step
        if rem > 0:
            _consider(_eval_pair(k_e * step + rem, k_w * step))
            _consider(_eval_pair(k_e * step, k_w * step + rem))

    # 1c. Exact capacity-wall boundary pairs & decoupled single-venue peak pairs.
    boundary_candidates: list[tuple[int, int]] = [
        (cap_e, min(cap_w, max_burnable_reth_wei - cap_e)),
        (min(cap_e, max_burnable_reth_wei - cap_w), cap_w),
    ]
    for k_w in ws_grid:
        q_w = k_w * step
        if cap_e + q_w <= max_burnable_reth_wei:
            boundary_candidates.append((cap_e, q_w))
    for k_e in ek_grid:
        q_e = k_e * step
        if q_e + cap_w <= max_burnable_reth_wei:
            boundary_candidates.append((q_e, cap_w))

    if ekubo_single_opt.feasible and wsteth_single_opt.feasible:
        pe = min(cap_e, ekubo_single_opt.ekubo_reth_burned_wei)
        pw = min(cap_w, wsteth_single_opt.wsteth_reth_burned_wei)
        if pe + pw <= max_burnable_reth_wei:
            boundary_candidates.append((pe, pw))
        else:
            boundary_candidates.append((pe, min(cap_w, max_burnable_reth_wei - pe)))
            boundary_candidates.append((min(cap_e, max_burnable_reth_wei - pw), pw))
    elif ekubo_single_opt.feasible:
        pe = min(cap_e, ekubo_single_opt.ekubo_reth_burned_wei)
        boundary_candidates.append((pe, min(cap_w, max_burnable_reth_wei - pe)))
    elif wsteth_single_opt.feasible:
        pw = min(cap_w, wsteth_single_opt.wsteth_reth_burned_wei)
        boundary_candidates.append((min(cap_e, max_burnable_reth_wei - pw), pw))

    for b_e, b_w in boundary_candidates:
        _consider(_eval_pair(b_e, b_w))

    if best is None:
        return _infeasible_allocation("dual_split_no_feasible_pair")

    # Stage 2: Exact pure-integer 2D coordinate & transfer refinement around best point.
    delta = max(1, step // 2)
    min_delta = max(1, max_burnable_reth_wei // 10_000)
    refine_iters = 0
    max_refine_iters = 128
    while refine_iters < max_refine_iters:
        refine_iters += 1
        cur_e = best.ekubo_reth_burned_wei
        cur_w = best.wsteth_reth_burned_wei
        neighbors = (
            (cur_e + delta, cur_w),
            (cur_e - delta, cur_w),
            (cur_e, cur_w + delta),
            (cur_e, cur_w - delta),
            (cur_e + delta, cur_w - delta),
            (cur_e - delta, cur_w + delta),
            (cur_e, min(cap_w, max_burnable_reth_wei - cur_e)),
            (min(cap_e, max_burnable_reth_wei - cur_w), cur_w),
        )
        improved = False
        for n_e, n_w in neighbors:
            if n_e == cur_e and n_w == cur_w:
                continue
            cand = _eval_pair(n_e, n_w)
            if cand is not None and _alloc_rank(cand) > _alloc_rank(best):
                best = cand
                improved = True
        if improved:
            continue
        if delta <= min_delta:
            break
        delta = max(min_delta, delta // 2)

    return best


# ---------------------------------------------------------------------------
# Strategy serialization, winner selection, aggregation & report sealing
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


def _compute_shares_bps(ekubo_reth: int, wsteth_reth: int) -> tuple[int, int]:
    total = ekubo_reth + wsteth_reth
    if total <= 0:
        return 0, 0
    if wsteth_reth == 0:
        return BPS_SCALE, 0
    if ekubo_reth == 0:
        return 0, BPS_SCALE
    ek_bps = (ekubo_reth * BPS_SCALE) // total
    return ek_bps, BPS_SCALE - ek_bps


def _build_strategy_entry(
    *,
    strategy: str,
    alloc: _RawAllocation,
    max_burnable_reth_wei: int,
    gas_used: int,
    base_fee_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
    include_wsteth_ticks_crossed: bool = False,
) -> dict[str, Any]:
    counterfactual_only = strategy == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    deployable_today = not counterfactual_only
    tx_count = 2 if strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX else 1

    gas_cost_wei = gas_used * base_fee_wei
    if alloc.feasible:
        net_profit_wei = alloc.gross_profit_wei - gas_cost_wei
        profitable = net_profit_wei >= min_net_profit_wei
        ek_bps, ws_bps = _compute_shares_bps(
            alloc.ekubo_reth_burned_wei, alloc.wsteth_reth_burned_wei
        )
        util_bps = (alloc.total_reth_burned_wei * BPS_SCALE) // max_burnable_reth_wei
    else:
        net_profit_wei = -gas_cost_wei
        profitable = False
        ek_bps, ws_bps = 0, 0
        util_bps = 0

    max_bribe = _compute_policy_max_bribe_wei(
        profitable=profitable,
        net_profit_wei=net_profit_wei,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    breakeven_bf = _compute_breakeven_base_fee_wei(
        feasible=alloc.feasible,
        gross_profit_wei=alloc.gross_profit_wei,
        gas_used=gas_used,
        min_net_profit_wei=min_net_profit_wei,
    )

    entry: dict[str, Any] = {
        "strategy": strategy,
        "deployable_today": deployable_today,
        "counterfactual_only": counterfactual_only,
        "tx_count": tx_count,
        "feasible": alloc.feasible,
        "profitable": profitable,
        "infeasible_reason": alloc.infeasible_reason,
        "ekubo_reth_burned_wei": str(alloc.ekubo_reth_burned_wei),
        "wsteth_reth_burned_wei": str(alloc.wsteth_reth_burned_wei),
        "total_reth_burned_wei": str(alloc.total_reth_burned_wei),
        "ekubo_share_bps": ek_bps,
        "wsteth_share_bps": ws_bps,
        "capacity_utilization_bps": util_bps,
        "ekubo_eth_in_wei": str(alloc.ekubo_eth_in_wei),
        "wsteth_eth_in_wei": str(alloc.wsteth_eth_in_wei),
        "wsteth_intermediate_wei": (
            None if alloc.wsteth_intermediate_wei is None else str(alloc.wsteth_intermediate_wei)
        ),
        "wsteth_leg2_venue": alloc.wsteth_leg2_venue,
        "total_eth_in_wei": str(alloc.total_eth_in_wei),
        "eth_redeemed_wei": str(alloc.eth_redeemed_wei),
        "gross_profit_wei": str(alloc.gross_profit_wei),
        "gas_used": gas_used,
        "gas_cost_wei": str(gas_cost_wei),
        "net_profit_wei": str(net_profit_wei),
        "policy_max_bribe_wei": str(max_bribe),
        "breakeven_base_fee_wei": str(breakeven_bf),
        "ekubo_ticks_crossed": alloc.ekubo_ticks_crossed,
    }
    if include_wsteth_ticks_crossed:
        entry["wsteth_ticks_crossed"] = alloc.wsteth_ticks_crossed
    return entry


def _actionable_net(entry: Mapping[str, Any]) -> int:
    return int(entry["net_profit_wei"], 10) if entry["profitable"] is True else 0


def _select_winner(
    strategies: Mapping[str, Mapping[str, Any]],
    candidate_names: Sequence[str],
) -> tuple[str, int, int]:
    best_name = WINNER_NONE_PROFITABLE
    best_rank: tuple[int, int] | None = None
    best_net = 0
    best_bribe = 0
    for name in candidate_names:
        entry = strategies[name]
        if entry["profitable"] is not True:
            continue
        net = int(entry["net_profit_wei"], 10)
        rank = (net, _STRATEGY_TIE_RANK[name])
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_name = name
            best_net = net
            best_bribe = int(entry["policy_max_bribe_wei"], 10)
    return best_name, best_net, best_bribe


def _compute_summary(
    *,
    per_surge_results: Sequence[Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    wsteth_curve_source: str,
    recommend_1tx_savings_threshold_wei: int,
) -> dict[str, Any]:
    deployable_counts = dict.fromkeys(DEPLOYABLE_WINNERS, 0)
    counterfactual_counts = dict.fromkeys(COUNTERFACTUAL_WINNERS, 0)
    first_crossover_2tx: dict[str, str | None] = {str(bf): None for bf in base_fees_wei}
    first_crossover_1tx: dict[str, str | None] = {str(bf): None for bf in base_fees_wei}

    dual_2tx_wins = 0
    dual_1tx_wins = 0
    flips_by_1tx = 0
    max_dual_2tx_gain = 0
    max_dual_1tx_gain = 0
    max_winning_1tx_savings = 0
    max_feasible_1tx_savings = 0
    best_dual_2tx_cell: dict[str, Any] | None = None
    total_cells = 0

    for surge in per_surge_results:
        dep_str = str(surge["surge_deposit_eth_wei"])
        for reg in surge["regimes"]:
            total_cells += 1
            bf_str = str(reg["base_fee_wei"])
            w_dep = str(reg["winner_deployable_today"])
            w_cf = str(reg["winner_with_counterfactual_1tx"])
            deployable_counts[w_dep] += 1
            counterfactual_counts[w_cf] += 1

            g_2tx = int(reg["dual_2tx_gain_vs_best_single_wei"], 10)
            g_1tx = int(reg["dual_1tx_gain_vs_best_single_wei"], 10)
            sav_1tx = int(reg["atomic_1tx_vs_2tx_gas_savings_wei"], 10)
            if sav_1tx > max_feasible_1tx_savings:
                max_feasible_1tx_savings = sav_1tx

            if g_2tx > max_dual_2tx_gain:
                max_dual_2tx_gain = g_2tx
                s2 = reg["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
                best_dual_2tx_cell = {
                    "surge_deposit_eth_wei": dep_str,
                    "base_fee_wei": bf_str,
                    "dual_2tx_gain_vs_best_single_wei": str(g_2tx),
                    "net_profit_wei": str(s2["net_profit_wei"]),
                    "ekubo_share_bps": int(s2["ekubo_share_bps"]),
                    "wsteth_share_bps": int(s2["wsteth_share_bps"]),
                }
            if g_1tx > max_dual_1tx_gain:
                max_dual_1tx_gain = g_1tx

            if w_dep == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                dual_2tx_wins += 1
                if first_crossover_2tx[bf_str] is None:
                    first_crossover_2tx[bf_str] = dep_str

            if w_cf == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL:
                dual_1tx_wins += 1
                if first_crossover_1tx[bf_str] is None:
                    first_crossover_1tx[bf_str] = dep_str
                if sav_1tx > max_winning_1tx_savings:
                    max_winning_1tx_savings = sav_1tx

            if reg["counterfactual_1tx_flips_winner"] is True:
                flips_by_1tx += 1

    recommend_1tx = bool(
        max_winning_1tx_savings > 0
        and (flips_by_1tx > 0 or max_winning_1tx_savings >= recommend_1tx_savings_threshold_wei)
    )

    if dual_1tx_wins == 0:
        rationale = (
            "Counterfactual 1-tx dual-deep split wins 0 cells; keep existing single-venue "
            "deployed contracts and preserve EIP-170 headroom."
        )
    elif recommend_1tx:
        rationale = (
            f"Counterfactual 1-tx dual-deep split wins {dual_1tx_wins}/{total_cells} cells, "
            f"flips {flips_by_1tx} winner cells, and saves up to "
            f"{_fmt_wei_eth(str(max_winning_1tx_savings))} ETH vs 2-tx sequential bundle "
            f"(threshold {_fmt_wei_eth(str(recommend_1tx_savings_threshold_wei))} ETH)."
        )
    else:
        rationale = (
            f"2-tx sequential bundle already captures dual-deep wins "
            f"({dual_2tx_wins}/{total_cells} cells, 0 winner flips by 1-tx); counterfactual 1-tx "
            f"saves at most {_fmt_wei_eth(str(max_winning_1tx_savings))} ETH (< threshold "
            f"{_fmt_wei_eth(str(recommend_1tx_savings_threshold_wei))} ETH), so preserve EIP-170 "
            "margin on OasisAtomicRethBurnExecutor.sol."
        )

    return {
        "shadow_only": True,
        **_authority_flags(),
        "wsteth_curve_source": wsteth_curve_source,
        "surge_count": len(per_surge_results),
        "base_fee_count": len(base_fees_wei),
        "total_cells": total_cells,
        "winner_deployable_today_counts": deployable_counts,
        "winner_with_counterfactual_1tx_counts": counterfactual_counts,
        "first_crossover_surge_eth_wei_by_base_fee": first_crossover_2tx,
        "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee": first_crossover_1tx,
        "dual_2tx_wins_count": dual_2tx_wins,
        "dual_1tx_wins_count": dual_1tx_wins,
        "counterfactual_1tx_winner_flip_count": flips_by_1tx,
        "max_dual_2tx_gain_vs_single_wei": str(max_dual_2tx_gain),
        "max_dual_1tx_gain_vs_single_wei": str(max_dual_1tx_gain),
        "max_atomic_1tx_gas_savings_wei": str(max_winning_1tx_savings),
        "max_feasible_1tx_gas_savings_wei": str(max_feasible_1tx_savings),
        "best_dual_2tx_cell": best_dual_2tx_cell,
        "recommend_1tx_savings_threshold_wei": str(recommend_1tx_savings_threshold_wei),
        "recommend_new_1tx_contract_entrypoint": recommend_1tx,
        "recommendation_rationale": rationale,
    }


def seal_dual_deep_whale_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a float-free, authority-locked report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report body containing floats")
    if _has_unlocked_nested_authority(body):
        raise ValueError("cannot seal report body with unlocked authority flags")
    clean = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean, "report_sha256": sha256_hex(canonical_json(clean))}


# ---------------------------------------------------------------------------
# Main analysis entry point
# ---------------------------------------------------------------------------


def analyze_dual_deep_whale_splits(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_forward: Mapping[str, Any] | None = None,
    wsteth_pools: Mapping[str, Any] | None = None,
    osaka_whale_drill: Mapping[str, Any] | None = None,
    exchange_rate_wad_override: int | None = None,
    surge_deposits_eth_wei: Sequence[int] = DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    atomic_1tx_counterfactual_gas: int = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    osaka_anchor_impact_bps: int = DEFAULT_OSAKA_ANCHOR_IMPACT_BPS,
    recommend_1tx_savings_threshold_wei: int = DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    verify_input_sha256: bool = True,
    cl_probe_file_sha256: str | None = None,
    wsteth_source_file_sha256: str | None = None,
    osaka_whale_drill_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Run pure-integer, zero-RPC disjoint dual-deep-pool whale surge split analysis."""
    if type(verify_input_sha256) is not bool:
        raise TypeError("verify_input_sha256 must be a bool")
    if wsteth_forward is not None and wsteth_pools is not None:
        raise ValueError("provide at most one of wsteth_forward or wsteth_pools")
    if wsteth_forward is None and wsteth_pools is None and osaka_whale_drill is None:
        raise ValueError(
            "must provide at least one wstETH liquidity source: "
            "wsteth_pools, wsteth_forward, or osaka_whale_drill"
        )

    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_grid_steps = _strict_int(
        split_grid_steps,
        "split_grid_steps",
        low=MIN_SPLIT_GRID_STEPS,
        high=MAX_SPLIT_GRID_STEPS,
    )
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    checked_rec_thresh = _strict_int(
        recommend_1tx_savings_threshold_wei,
        "recommend_1tx_savings_threshold_wei",
        low=1,
        high=UINT256_MAX,
    )
    checked_1tx_gas = _strict_int(
        atomic_1tx_counterfactual_gas,
        "atomic_1tx_counterfactual_gas",
        low=MIN_TX_GAS,
    )
    checked_ek_tick_gas = _strict_int(
        ekubo_per_crossed_tick_gas,
        "ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_ws_tick_gas = _strict_int(
        wsteth_per_crossed_tick_gas,
        "wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    dynamic_tick_gas = checked_ek_tick_gas > 0 or checked_ws_tick_gas > 0

    if not surge_deposits_eth_wei:
        raise ValueError("surge_deposits_eth_wei must be non-empty")
    checked_surges = tuple(
        _strict_int(dep, f"surge_deposits_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        for idx, dep in enumerate(surge_deposits_eth_wei)
    )
    if len(set(checked_surges)) != len(checked_surges):
        raise ValueError("surge_deposits_eth_wei must contain unique values")
    sorted_surges = tuple(sorted(checked_surges))

    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")
    checked_fees = tuple(
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    )
    if len(set(checked_fees)) != len(checked_fees):
        raise ValueError("base_fees_wei must contain unique values")
    sorted_fees = tuple(sorted(checked_fees))

    for file_sha_val, label in (
        (cl_probe_file_sha256, "cl_probe_file_sha256"),
        (wsteth_source_file_sha256, "wsteth_source_file_sha256"),
        (osaka_whale_drill_file_sha256, "osaka_whale_drill_file_sha256"),
    ):
        if file_sha_val is not None:
            _require_sha256(file_sha_val, label)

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

    parsed_drill: ParsedOsakaWhaleDrill | None = None
    if osaka_whale_drill is not None:
        parsed_drill = parse_osaka_whale_drill(
            osaka_whale_drill, verify_report_sha256=verify_input_sha256
        )

    effective_wsteth_file_sha = wsteth_source_file_sha256
    used_anchor_impact_bps: int | None = None
    if wsteth_pools is not None:
        wsteth_oracle = parse_wsteth_pools_snapshot(
            wsteth_pools, verify_report_sha256=verify_input_sha256
        )
    elif wsteth_forward is not None:
        wsteth_oracle = parse_wsteth_forward_source(
            wsteth_forward, verify_report_sha256=verify_input_sha256
        )
    else:
        if parsed_drill is None:
            raise ValueError("osaka_whale_drill required when no other wstETH source is provided")
        used_anchor_impact_bps = _strict_int(
            osaka_anchor_impact_bps,
            "osaka_anchor_impact_bps",
            low=MIN_OSAKA_ANCHOR_IMPACT_BPS,
            high=MAX_OSAKA_ANCHOR_IMPACT_BPS,
        )
        wsteth_oracle = build_osaka_anchored_wsteth_oracle(
            parsed_drill, anchor_impact_bps=used_anchor_impact_bps
        )
        if effective_wsteth_file_sha is None:
            effective_wsteth_file_sha = osaka_whale_drill_file_sha256

    # Resolve gas schedule with exact provenance.
    if ekubo_0d_gas_override is not None:
        ekubo_gas = _strict_int(ekubo_0d_gas_override, "ekubo_0d_gas_override", low=MIN_TX_GAS)
        ekubo_gas_src = "explicit_override"
    elif parsed_drill is not None:
        ekubo_gas = parsed_drill.ekubo_0d_gas
        ekubo_gas_src = "osaka_whale_drill_calibrated"
    else:
        ekubo_gas = DEFAULT_EKUBO_0D_GAS
        ekubo_gas_src = "wave49_osaka_default"

    if wsteth_two_hop_0d_gas_override is not None:
        wsteth_gas = _strict_int(
            wsteth_two_hop_0d_gas_override, "wsteth_two_hop_0d_gas_override", low=MIN_TX_GAS
        )
        wsteth_gas_src = "explicit_override"
    elif parsed_drill is not None:
        wsteth_gas = parsed_drill.wsteth_two_hop_0d_gas
        wsteth_gas_src = "osaka_whale_drill_calibrated"
    else:
        wsteth_gas = DEFAULT_WSTETH_TWO_HOP_0D_GAS
        wsteth_gas_src = "wave49_osaka_default"

    if sequential_2tx_gas_override is not None:
        seq_2tx_gas = _strict_int(
            sequential_2tx_gas_override, "sequential_2tx_gas_override", low=2 * MIN_TX_GAS
        )
        seq_2tx_gas_src = "explicit_override"
    else:
        seq_2tx_gas = ekubo_gas + wsteth_gas
        seq_2tx_gas_src = "sum_of_single_venue_0d_gas"

    atomic_1tx_gas_src = (
        "counterfactual_default"
        if checked_1tx_gas == DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
        else "counterfactual_explicit_override"
    )

    ekubo_oracle = _EkuboDirectOracle(book, exchange_rate_wad=effective_rate)

    max_burnables: list[int] = []
    for dep in sorted_surges:
        max_b = (dep * WAD) // effective_rate
        if max_b <= 0:
            raise ValueError(
                f"surge deposit {dep} yields 0 max_burnable_reth_wei at rate {effective_rate}"
            )
        max_burnables.append(max_b)

    max_global_burnable = max(max_burnables)
    ekubo_max_fillable = ekubo_oracle.max_fillable_up_to(max_global_burnable)
    wsteth_max_fillable = wsteth_oracle.max_fillable_up_to(max_global_burnable)

    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, max_burn) in enumerate(zip(sorted_surges, max_burnables, strict=True), 1):
        # When both per-crossed-tick gas params are 0, optimal allocations are base-fee-invariant;
        # solve ONCE per surge. Otherwise re-optimize tick-gas-aware allocations per base_fee!
        static_allocs: tuple[_RawAllocation, _RawAllocation, _RawAllocation] | None = None
        ek_opt_const: _RawAllocation | None = None
        ws_opt_const: _RawAllocation | None = None
        if not dynamic_tick_gas:
            ek_s = _optimize_ekubo_single(
                ekubo_oracle,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
            )
            ws_s = _optimize_wsteth_single(
                wsteth_oracle,
                max_burnable_reth_wei=max_burn,
                wsteth_max_fillable_wei=wsteth_max_fillable,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
            )
            dual_s = _optimize_dual_disjoint_split(
                ekubo_oracle,
                wsteth_oracle,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                wsteth_max_fillable_wei=wsteth_max_fillable,
                ekubo_single_opt=ek_s,
                wsteth_single_opt=ws_s,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
                min_dual_leg_reth_wei=checked_min_dual_leg,
            )
            static_allocs = (ek_s, ws_s, dual_s)
        else:
            if checked_ek_tick_gas == 0:
                ek_opt_const = _optimize_ekubo_single(
                    ekubo_oracle,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                )
            if checked_ws_tick_gas == 0:
                ws_opt_const = _optimize_wsteth_single(
                    wsteth_oracle,
                    max_burnable_reth_wei=max_burn,
                    wsteth_max_fillable_wei=wsteth_max_fillable,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                )

        regimes: list[dict[str, Any]] = []
        for fee in sorted_fees:
            if static_allocs is not None:
                ek_opt, ws_opt, dual_opt = static_allocs
                ek_eff_gas = ekubo_gas
                ws_eff_gas = wsteth_gas
                dual_2tx_eff_gas = seq_2tx_gas
                dual_1tx_eff_gas = checked_1tx_gas
            else:
                ek_opt = (
                    ek_opt_const
                    if ek_opt_const is not None
                    else _optimize_ekubo_single(
                        ekubo_oracle,
                        max_burnable_reth_wei=max_burn,
                        ekubo_max_fillable_wei=ekubo_max_fillable,
                        exchange_rate_wad=effective_rate,
                        grid_steps=checked_grid_steps,
                        ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                        base_fee_wei=fee,
                    )
                )
                ws_opt = (
                    ws_opt_const
                    if ws_opt_const is not None
                    else _optimize_wsteth_single(
                        wsteth_oracle,
                        max_burnable_reth_wei=max_burn,
                        wsteth_max_fillable_wei=wsteth_max_fillable,
                        exchange_rate_wad=effective_rate,
                        grid_steps=checked_grid_steps,
                        wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                        base_fee_wei=fee,
                    )
                )
                dual_opt = _optimize_dual_disjoint_split(
                    ekubo_oracle,
                    wsteth_oracle,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    wsteth_max_fillable_wei=wsteth_max_fillable,
                    ekubo_single_opt=ek_opt,
                    wsteth_single_opt=ws_opt,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                    ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                    wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                    base_fee_wei=fee,
                    min_dual_leg_reth_wei=checked_min_dual_leg,
                )
                ek_eff_gas = ekubo_gas + ek_opt.ekubo_ticks_crossed * checked_ek_tick_gas
                ws_eff_gas = wsteth_gas + ws_opt.wsteth_ticks_crossed * checked_ws_tick_gas
                dual_extra_gas = (
                    dual_opt.ekubo_ticks_crossed * checked_ek_tick_gas
                    + dual_opt.wsteth_ticks_crossed * checked_ws_tick_gas
                )
                dual_2tx_eff_gas = seq_2tx_gas + dual_extra_gas
                dual_1tx_eff_gas = checked_1tx_gas + dual_extra_gas

            s_ek = _build_strategy_entry(
                strategy=STRATEGY_EKUBO_DIRECT_ONLY,
                alloc=ek_opt,
                max_burnable_reth_wei=max_burn,
                gas_used=ek_eff_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
                include_wsteth_ticks_crossed=dynamic_tick_gas,
            )
            s_ws = _build_strategy_entry(
                strategy=STRATEGY_WSTETH_TWO_HOP_ONLY,
                alloc=ws_opt,
                max_burnable_reth_wei=max_burn,
                gas_used=ws_eff_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
                include_wsteth_ticks_crossed=dynamic_tick_gas,
            )
            s_2tx = _build_strategy_entry(
                strategy=STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                alloc=dual_opt,
                max_burnable_reth_wei=max_burn,
                gas_used=dual_2tx_eff_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
                include_wsteth_ticks_crossed=dynamic_tick_gas,
            )
            s_1tx = _build_strategy_entry(
                strategy=STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
                alloc=dual_opt,
                max_burnable_reth_wei=max_burn,
                gas_used=dual_1tx_eff_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
                include_wsteth_ticks_crossed=dynamic_tick_gas,
            )
            strats: dict[str, dict[str, Any]] = {
                STRATEGY_EKUBO_DIRECT_ONLY: s_ek,
                STRATEGY_WSTETH_TWO_HOP_ONLY: s_ws,
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: s_2tx,
                STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: s_1tx,
            }

            best_single_name, best_single_net, _ = _select_winner(strats, SINGLE_VENUES)
            w_dep, w_dep_net, w_dep_bribe = _select_winner(strats, DEPLOYABLE_STRATEGIES)
            w_cf, w_cf_net, w_cf_bribe = _select_winner(strats, ALL_STRATEGIES)

            act_2tx = _actionable_net(s_2tx)
            act_1tx = _actionable_net(s_1tx)
            dual_2tx_gain = act_2tx - best_single_net
            dual_1tx_gain = act_1tx - best_single_net
            gas_savings_1tx = (
                int(s_2tx["gas_cost_wei"], 10) - int(s_1tx["gas_cost_wei"], 10)
                if dual_opt.feasible
                else 0
            )
            actionable_1tx_gain = act_1tx - act_2tx
            flips = bool(
                w_dep != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
                and w_cf == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
            )

            regimes.append(
                {
                    "base_fee_wei": str(fee),
                    "strategies": strats,
                    "best_single_venue": best_single_name,
                    "best_single_net_profit_wei": str(best_single_net),
                    "dual_2tx_gain_vs_best_single_wei": str(dual_2tx_gain),
                    "dual_1tx_gain_vs_best_single_wei": str(dual_1tx_gain),
                    "atomic_1tx_vs_2tx_gas_savings_wei": str(gas_savings_1tx),
                    "atomic_1tx_vs_2tx_actionable_net_gain_wei": str(actionable_1tx_gain),
                    "winner_deployable_today": w_dep,
                    "winner_deployable_today_net_profit_wei": str(w_dep_net),
                    "winner_deployable_today_policy_max_bribe_wei": str(w_dep_bribe),
                    "winner_with_counterfactual_1tx": w_cf,
                    "winner_with_counterfactual_1tx_net_profit_wei": str(w_cf_net),
                    "winner_with_counterfactual_1tx_policy_max_bribe_wei": str(w_cf_bribe),
                    "counterfactual_1tx_flips_winner": flips,
                }
            )

        per_surge_results.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "surge_deposit_eth_wei": str(dep_wei),
                "max_burnable_reth_wei": str(max_burn),
                "regimes": regimes,
            }
        )

    summary = _compute_summary(
        per_surge_results=per_surge_results,
        base_fees_wei=sorted_fees,
        wsteth_curve_source=wsteth_oracle.curve_source,
        recommend_1tx_savings_threshold_wei=checked_rec_thresh,
    )

    gas_cal_src: dict[str, str] = {
        "ekubo_0d_gas": ekubo_gas_src,
        "wsteth_two_hop_0d_gas": wsteth_gas_src,
        "sequential_2tx_gas": seq_2tx_gas_src,
        "atomic_1tx_counterfactual_gas": atomic_1tx_gas_src,
    }
    params_doc: dict[str, Any] = {
        "surge_deposits_eth_wei": [str(d) for d in sorted_surges],
        "base_fees_wei": [str(f) for f in sorted_fees],
        "ekubo_0d_gas": ekubo_gas,
        "wsteth_two_hop_0d_gas": wsteth_gas,
        "sequential_2tx_gas": seq_2tx_gas,
        "atomic_1tx_counterfactual_gas": checked_1tx_gas,
        "bribe_share_bps": checked_bribe_bps,
        "split_grid_steps": checked_grid_steps,
        "min_net_profit_wei": str(checked_min_profit),
        "osaka_anchor_impact_bps": used_anchor_impact_bps,
        "recommend_1tx_savings_threshold_wei": str(checked_rec_thresh),
    }
    if dynamic_tick_gas:
        gas_cal_src["ekubo_per_crossed_tick_gas"] = (
            "explicit_per_tick_calibration" if checked_ek_tick_gas > 0 else "disabled_zero"
        )
        gas_cal_src["wsteth_per_crossed_tick_gas"] = (
            "explicit_per_tick_calibration" if checked_ws_tick_gas > 0 else "disabled_zero"
        )
        params_doc["ekubo_per_crossed_tick_gas"] = checked_ek_tick_gas
        params_doc["wsteth_per_crossed_tick_gas"] = checked_ws_tick_gas
    if checked_min_dual_leg > 0:
        params_doc["min_dual_leg_reth_wei"] = str(checked_min_dual_leg)

    body: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "disclaimer": DISCLAIMER,
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        **_authority_flags(),
        "provenance": {
            "chain_id": MAINNET_CHAIN_ID,
            "cl_probe_schema": CL_PROBE_SCHEMA,
            "cl_probe_block_number": book.block_number,
            "cl_probe_block_hash": book.block_hash,
            "cl_probe_report_sha256": book.report_sha256,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "cl_probe_exchange_rate_wad": str(book.exchange_rate_wad),
            "effective_exchange_rate_wad": str(effective_rate),
            "exchange_rate_overridden": exchange_rate_wad_override is not None,
            "ekubo_direct_venue": EKUBO_ETH_RETH_VENUE,
            "ekubo_direct_pool_id": ekubo_oracle.pool_id,
            "ekubo_direct_ticks_available": ekubo_oracle.ticks_available,
            "wsteth_curve_source": wsteth_oracle.curve_source,
            "wsteth_source_schema": wsteth_oracle.source_schema,
            "wsteth_source_sha256": wsteth_oracle.source_sha256,
            "wsteth_source_file_sha256": effective_wsteth_file_sha,
            "osaka_whale_drill_report_sha256": (
                None if parsed_drill is None else parsed_drill.report_sha256
            ),
            "osaka_whale_drill_file_sha256": osaka_whale_drill_file_sha256,
            "osaka_whale_drill_block_number": (
                None if parsed_drill is None else parsed_drill.fork_block_number
            ),
            "osaka_whale_drill_block_hash": (
                None if parsed_drill is None else parsed_drill.fork_block_hash
            ),
            "osaka_anchor_calibration": (
                None if wsteth_oracle.osaka_anchor is None else wsteth_oracle.osaka_anchor.to_dict()
            ),
            "gas_calibration_source": gas_cal_src,
        },
        "evaluation_scope": {
            "zero_rpc_offline_analysis": True,
            "disjoint_liquidity_pools": True,
            "ekubo_direct_pool_pair": "ETH/rETH",
            "wsteth_two_hop_pool_pairs": ["ETH/wstETH (Ekubo)", "wstETH/rETH (Uniswap v4)"],
            "shared_pool_count": 0,
            "wsteth_curve_source": wsteth_oracle.curve_source,
            "atomic_1tx_counterfactual_only": True,
            "surge_count": len(sorted_surges),
            "base_fee_count": len(sorted_fees),
            "total_cells": len(sorted_surges) * len(sorted_fees),
        },
        "parameters": params_doc,
        "capacity_diagnostics": {
            "max_surge_deposit_eth_wei": str(sorted_surges[-1]),
            "max_surge_burnable_reth_wei": str(max_global_burnable),
            "ekubo_direct_max_fillable_reth_wei": str(ekubo_max_fillable),
            "wsteth_two_hop_max_fillable_reth_wei": str(wsteth_max_fillable),
            "combined_disjoint_max_fillable_reth_wei": str(
                ekubo_max_fillable + wsteth_max_fillable
            ),
        },
        "per_surge_results": per_surge_results,
        "summary": summary,
    }
    return seal_dual_deep_whale_report(body)


# ---------------------------------------------------------------------------
# Fail-closed report verifier
# ---------------------------------------------------------------------------


def _verify_strategy_entry(
    entry: object,
    *,
    expected_strategy: str,
    expected_gas: int,
    max_burnable_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
    expect_dynamic_tick_gas: bool = False,
    min_dual_leg_reth_wei: int = 0,
) -> bool:
    expected_keys = _STRATEGY_KEYS_DYNAMIC_TICK_GAS if expect_dynamic_tick_gas else _STRATEGY_KEYS
    if not isinstance(entry, Mapping) or set(entry) != expected_keys:
        return False
    if entry["strategy"] != expected_strategy:
        return False
    expected_cf = expected_strategy == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    expected_tx_count = 2 if expected_strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX else 1
    if (
        entry["counterfactual_only"] is not expected_cf
        or entry["deployable_today"] is not (not expected_cf)
        or type(entry["tx_count"]) is not int
        or entry["tx_count"] != expected_tx_count
    ):
        return False
    if type(entry["feasible"]) is not bool or type(entry["profitable"]) is not bool:
        return False
    feasible = entry["feasible"]
    profitable = entry["profitable"]
    reason = entry["infeasible_reason"]
    if feasible and reason is not None:
        return False
    if not feasible and (type(reason) is not str or not reason):
        return False

    for nonneg_key in (
        "ekubo_reth_burned_wei",
        "wsteth_reth_burned_wei",
        "total_reth_burned_wei",
        "ekubo_eth_in_wei",
        "wsteth_eth_in_wei",
        "total_eth_in_wei",
        "eth_redeemed_wei",
        "gas_cost_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
    ):
        if not _is_nonneg_dec_str(entry[nonneg_key]):
            return False
    for signed_key in ("gross_profit_wei", "net_profit_wei"):
        if not _is_signed_dec_str(entry[signed_key]):
            return False

    raw_inter = entry["wsteth_intermediate_wei"]
    if raw_inter is not None and not _is_pos_dec_str(raw_inter):
        return False
    raw_venue = entry["wsteth_leg2_venue"]
    if raw_venue is not None and (type(raw_venue) is not str or not raw_venue):
        return False

    for int_key in (
        "ekubo_share_bps",
        "wsteth_share_bps",
        "capacity_utilization_bps",
        "gas_used",
        "ekubo_ticks_crossed",
    ):
        if type(entry[int_key]) is not int:
            return False

    ek_ticks = entry["ekubo_ticks_crossed"]
    if ek_ticks < 0:
        return False

    ws_ticks = 0
    if expect_dynamic_tick_gas:
        raw_ws_ticks = entry["wsteth_ticks_crossed"]
        if type(raw_ws_ticks) is not int or raw_ws_ticks < 0:
            return False
        ws_ticks = raw_ws_ticks

    if expected_strategy == STRATEGY_EKUBO_DIRECT_ONLY and ws_ticks != 0:
        return False
    if expected_strategy == STRATEGY_WSTETH_TWO_HOP_ONLY and ek_ticks != 0:
        return False
    if not feasible and (ek_ticks != 0 or ws_ticks != 0):
        return False

    effective_expected_gas = expected_gas
    if expect_dynamic_tick_gas:
        if expected_strategy == STRATEGY_EKUBO_DIRECT_ONLY:
            effective_expected_gas = expected_gas + ek_ticks * ekubo_per_crossed_tick_gas
        elif expected_strategy == STRATEGY_WSTETH_TWO_HOP_ONLY:
            effective_expected_gas = expected_gas + ws_ticks * wsteth_per_crossed_tick_gas
        else:
            effective_expected_gas = (
                expected_gas
                + ek_ticks * ekubo_per_crossed_tick_gas
                + ws_ticks * wsteth_per_crossed_tick_gas
            )

    if entry["gas_used"] != effective_expected_gas:
        return False

    q_e = int(entry["ekubo_reth_burned_wei"], 10)
    q_w = int(entry["wsteth_reth_burned_wei"], 10)
    q_tot = int(entry["total_reth_burned_wei"], 10)
    e_e = int(entry["ekubo_eth_in_wei"], 10)
    e_w = int(entry["wsteth_eth_in_wei"], 10)
    e_tot = int(entry["total_eth_in_wei"], 10)
    redeemed = int(entry["eth_redeemed_wei"], 10)
    gross = int(entry["gross_profit_wei"], 10)
    gas_cost = int(entry["gas_cost_wei"], 10)
    net = int(entry["net_profit_wei"], 10)
    bribe = int(entry["policy_max_bribe_wei"], 10)
    be_bf = int(entry["breakeven_base_fee_wei"], 10)

    if q_tot != q_e + q_w or q_tot > max_burnable_reth_wei:
        return False
    if e_tot != e_e + e_w:
        return False
    if gas_cost != effective_expected_gas * base_fee_wei:
        return False

    if expected_strategy == STRATEGY_EKUBO_DIRECT_ONLY and (q_w != 0 or e_w != 0):
        return False
    if expected_strategy == STRATEGY_WSTETH_TWO_HOP_ONLY and (q_e != 0 or e_e != 0):
        return False

    if feasible:
        if expected_strategy == STRATEGY_EKUBO_DIRECT_ONLY and (q_e <= 0 or e_e <= 0):
            return False
        if expected_strategy == STRATEGY_WSTETH_TWO_HOP_ONLY and (q_w <= 0 or e_w <= 0):
            return False
        if expected_strategy in (
            STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
            STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
        ) and (
            q_e <= 0
            or q_w <= 0
            or e_e <= 0
            or e_w <= 0
            or (
                min_dual_leg_reth_wei > 0
                and (q_e < min_dual_leg_reth_wei or q_w < min_dual_leg_reth_wei)
            )
        ):
            return False
        if redeemed != (q_tot * exchange_rate_wad) // WAD:
            return False
        if gross != redeemed - e_tot:
            return False
        if net != gross - gas_cost:
            return False
        if profitable is not (net >= min_net_profit_wei):
            return False
        exp_ek_bps, exp_ws_bps = _compute_shares_bps(q_e, q_w)
        if entry["ekubo_share_bps"] != exp_ek_bps or entry["wsteth_share_bps"] != exp_ws_bps:
            return False
        if exp_ek_bps + exp_ws_bps != BPS_SCALE:
            return False
        if entry["capacity_utilization_bps"] != (q_tot * BPS_SCALE) // max_burnable_reth_wei:
            return False
    else:
        if (
            profitable
            or q_tot != 0
            or e_tot != 0
            or redeemed != 0
            or gross != 0
            or net != -gas_cost
            or entry["ekubo_share_bps"] != 0
            or entry["wsteth_share_bps"] != 0
            or entry["capacity_utilization_bps"] != 0
        ):
            return False

    exp_bribe = _compute_policy_max_bribe_wei(
        profitable=profitable,
        net_profit_wei=net,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    exp_be = _compute_breakeven_base_fee_wei(
        feasible=feasible,
        gross_profit_wei=gross,
        gas_used=effective_expected_gas,
        min_net_profit_wei=min_net_profit_wei,
    )
    return bribe == exp_bribe and be_bf == exp_be


def verify_dual_deep_whale_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-whale-split.v1`` reports."""
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload) or _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if payload["schema"] != REPORT_SCHEMA or payload["shadow_only"] is not True:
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
    scope = payload["evaluation_scope"]
    params = payload["parameters"]
    cap_diag = payload["capacity_diagnostics"]
    if (
        not isinstance(prov, Mapping)
        or set(prov) != _PROVENANCE_KEYS
        or not isinstance(scope, Mapping)
        or set(scope) != _EVAL_SCOPE_KEYS
        or not isinstance(params, Mapping)
        or set(params) not in _VALID_PARAMETERS_KEY_SETS
        or not isinstance(cap_diag, Mapping)
        or set(cap_diag) != _CAPACITY_DIAG_KEYS
    ):
        return False
    dynamic_tick_gas = "ekubo_per_crossed_tick_gas" in params
    has_min_dual_leg = "min_dual_leg_reth_wei" in params

    curve_source = prov["wsteth_curve_source"]
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != MAINNET_CHAIN_ID
        or prov["cl_probe_schema"] != CL_PROBE_SCHEMA
        or type(prov["cl_probe_block_number"]) is not int
        or prov["cl_probe_block_number"] < 0
        or type(prov["cl_probe_block_hash"]) is not str
        or _HASH32_RE.fullmatch(prov["cl_probe_block_hash"]) is None
        or not _is_opt_sha256(prov["cl_probe_report_sha256"])
        or prov["cl_probe_report_sha256"] is None
        or not _is_opt_sha256(prov["cl_probe_file_sha256"])
        or not _is_pos_dec_str(prov["cl_probe_exchange_rate_wad"])
        or not _is_pos_dec_str(prov["effective_exchange_rate_wad"])
        or type(prov["exchange_rate_overridden"]) is not bool
        or prov["ekubo_direct_venue"] != EKUBO_ETH_RETH_VENUE
        or type(prov["ekubo_direct_pool_id"]) is not str
        or _HASH32_RE.fullmatch(prov["ekubo_direct_pool_id"]) is None
        or type(prov["ekubo_direct_ticks_available"]) is not int
        or prov["ekubo_direct_ticks_available"] < 0
        or type(curve_source) is not str
        or curve_source not in VALID_WSTETH_CURVE_SOURCES
        or type(prov["wsteth_source_schema"]) is not str
        or not prov["wsteth_source_schema"]
        or not _is_opt_sha256(prov["wsteth_source_sha256"])
        or prov["wsteth_source_sha256"] is None
        or not _is_opt_sha256(prov["wsteth_source_file_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_report_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_file_sha256"])
    ):
        return False

    drill_blk = prov["osaka_whale_drill_block_number"]
    drill_hash = prov["osaka_whale_drill_block_hash"]
    if prov["osaka_whale_drill_report_sha256"] is None:
        if drill_blk is not None or drill_hash is not None:
            return False
    elif (
        type(drill_blk) is not int
        or drill_blk < 1
        or type(drill_hash) is not str
        or _HASH32_RE.fullmatch(drill_hash) is None
    ):
        return False

    anchor_cal = prov["osaka_anchor_calibration"]
    if curve_source == CURVE_SOURCE_OSAKA_DRILL_ANCHORED:
        if (
            not isinstance(anchor_cal, Mapping)
            or prov["wsteth_source_schema"] != OSAKA_WHALE_DRILL_SCHEMA
            or prov["osaka_whale_drill_report_sha256"] != prov["wsteth_source_sha256"]
        ):
            return False
        if (
            not _is_pos_dec_str(anchor_cal.get("anchor_reth_burned_wei"))
            or not _is_pos_dec_str(anchor_cal.get("anchor_eth_spent_wei"))
            or not _is_pos_dec_str(anchor_cal.get("anchor_eth_redeemed_wei"))
            or type(anchor_cal.get("anchor_impact_bps")) is not int
            or not (
                MIN_OSAKA_ANCHOR_IMPACT_BPS
                <= anchor_cal["anchor_impact_bps"]
                <= MAX_OSAKA_ANCHOR_IMPACT_BPS
            )
            or not _is_pos_dec_str(anchor_cal.get("virtual_reth_reserve_wei"))
            or type(anchor_cal.get("leg2_venue")) is not str
            or not anchor_cal["leg2_venue"]
        ):
            return False
        a_reth = int(anchor_cal["anchor_reth_burned_wei"], 10)
        a_bps = anchor_cal["anchor_impact_bps"]
        v_res = int(anchor_cal["virtual_reth_reserve_wei"], 10)
        if v_res != (a_reth * BPS_SCALE) // a_bps or v_res <= a_reth:
            return False
        if params["osaka_anchor_impact_bps"] != a_bps:
            return False
    elif anchor_cal is not None or params["osaka_anchor_impact_bps"] is not None:
        return False

    gas_src = prov["gas_calibration_source"]
    expected_gas_src_keys = (
        _GAS_CAL_SRC_KEYS_DYNAMIC_TICK_GAS if dynamic_tick_gas else _GAS_CAL_SRC_KEYS
    )
    if not isinstance(gas_src, Mapping) or set(gas_src) != expected_gas_src_keys:
        return False
    if any(type(v) is not str or not v for v in gas_src.values()):
        return False

    ek_tick_gas = 0
    ws_tick_gas = 0
    if dynamic_tick_gas:
        raw_ek_tg = params["ekubo_per_crossed_tick_gas"]
        raw_ws_tg = params["wsteth_per_crossed_tick_gas"]
        if (
            type(raw_ek_tg) is not int
            or not 0 <= raw_ek_tg <= MAX_PER_CROSSED_TICK_GAS
            or type(raw_ws_tg) is not int
            or not 0 <= raw_ws_tg <= MAX_PER_CROSSED_TICK_GAS
            or (raw_ek_tg == 0 and raw_ws_tg == 0)
        ):
            return False
        ek_tick_gas = raw_ek_tg
        ws_tick_gas = raw_ws_tg

    min_dual_leg = 0
    if has_min_dual_leg:
        raw_min_leg = params["min_dual_leg_reth_wei"]
        if not _is_pos_dec_str(raw_min_leg):
            return False
        min_dual_leg = int(raw_min_leg, 10)
        if not 1 <= min_dual_leg <= MAX_MIN_DUAL_LEG_RETH_WEI:
            return False

    effective_rate = int(prov["effective_exchange_rate_wad"], 10)

    raw_surges = params["surge_deposits_eth_wei"]
    raw_fees = params["base_fees_wei"]
    ek_gas = params["ekubo_0d_gas"]
    ws_gas = params["wsteth_two_hop_0d_gas"]
    seq_gas = params["sequential_2tx_gas"]
    cf_1tx_gas = params["atomic_1tx_counterfactual_gas"]
    bribe_bps = params["bribe_share_bps"]
    grid_steps = params["split_grid_steps"]
    min_profit_s = params["min_net_profit_wei"]
    rec_thresh_s = params["recommend_1tx_savings_threshold_wei"]

    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or not all(_is_pos_dec_str(s) for s in raw_surges)
        or not isinstance(raw_fees, list)
        or not raw_fees
        or not all(_is_nonneg_dec_str(f) for f in raw_fees)
        or type(ek_gas) is not int
        or ek_gas < MIN_TX_GAS
        or type(ws_gas) is not int
        or ws_gas < MIN_TX_GAS
        or type(seq_gas) is not int
        or seq_gas < 2 * MIN_TX_GAS
        or type(cf_1tx_gas) is not int
        or cf_1tx_gas < MIN_TX_GAS
        or type(bribe_bps) is not int
        or not 0 <= bribe_bps <= BPS_SCALE
        or type(grid_steps) is not int
        or not MIN_SPLIT_GRID_STEPS <= grid_steps <= MAX_SPLIT_GRID_STEPS
        or not _is_nonneg_dec_str(min_profit_s)
        or not _is_pos_dec_str(rec_thresh_s)
    ):
        return False

    surges = [int(s, 10) for s in raw_surges]
    fees = [int(f, 10) for f in raw_fees]
    if surges != sorted(set(surges)) or fees != sorted(set(fees)):
        return False
    min_profit = int(min_profit_s, 10)
    rec_thresh = int(rec_thresh_s, 10)

    if (
        scope["zero_rpc_offline_analysis"] is not True
        or scope["disjoint_liquidity_pools"] is not True
        or scope["shared_pool_count"] != 0
        or type(scope["shared_pool_count"]) is not int
        or scope["wsteth_curve_source"] != curve_source
        or scope["atomic_1tx_counterfactual_only"] is not True
        or scope["surge_count"] != len(surges)
        or scope["base_fee_count"] != len(fees)
        or scope["total_cells"] != len(surges) * len(fees)
    ):
        return False

    max_surge_burn = (surges[-1] * WAD) // effective_rate
    if (
        not _is_pos_dec_str(cap_diag["max_surge_deposit_eth_wei"])
        or int(cap_diag["max_surge_deposit_eth_wei"], 10) != surges[-1]
        or not _is_pos_dec_str(cap_diag["max_surge_burnable_reth_wei"])
        or int(cap_diag["max_surge_burnable_reth_wei"], 10) != max_surge_burn
        or not _is_nonneg_dec_str(cap_diag["ekubo_direct_max_fillable_reth_wei"])
        or not _is_nonneg_dec_str(cap_diag["wsteth_two_hop_max_fillable_reth_wei"])
        or not _is_nonneg_dec_str(cap_diag["combined_disjoint_max_fillable_reth_wei"])
    ):
        return False
    if int(cap_diag["combined_disjoint_max_fillable_reth_wei"], 10) != int(
        cap_diag["ekubo_direct_max_fillable_reth_wei"], 10
    ) + int(cap_diag["wsteth_two_hop_max_fillable_reth_wei"], 10):
        return False

    per_surges = payload["per_surge_results"]
    if not isinstance(per_surges, list) or len(per_surges) != len(surges):
        return False

    gas_by_strategy = {
        STRATEGY_EKUBO_DIRECT_ONLY: ek_gas,
        STRATEGY_WSTETH_TWO_HOP_ONLY: ws_gas,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: seq_gas,
        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: cf_1tx_gas,
    }

    for surge_rec, exp_dep in zip(per_surges, surges, strict=True):
        if not isinstance(surge_rec, Mapping) or set(surge_rec) != _SURGE_KEYS:
            return False
        if type(surge_rec["surge_id"]) is not str or not surge_rec["surge_id"]:
            return False
        if (
            not _is_pos_dec_str(surge_rec["surge_deposit_eth_wei"])
            or int(surge_rec["surge_deposit_eth_wei"], 10) != exp_dep
            or not _is_pos_dec_str(surge_rec["max_burnable_reth_wei"])
        ):
            return False
        exp_max_burn = (exp_dep * WAD) // effective_rate
        if exp_max_burn <= 0 or int(surge_rec["max_burnable_reth_wei"], 10) != exp_max_burn:
            return False

        regimes = surge_rec["regimes"]
        if not isinstance(regimes, list) or len(regimes) != len(fees):
            return False
        for reg, exp_fee in zip(regimes, fees, strict=True):
            if not isinstance(reg, Mapping) or set(reg) != _REGIME_KEYS:
                return False
            if reg["base_fee_wei"] != str(exp_fee):
                return False
            if (
                reg["best_single_venue"] not in _SINGLE_WINNER_SET
                or reg["winner_deployable_today"] not in _DEPLOYABLE_WINNER_SET
                or reg["winner_with_counterfactual_1tx"] not in _COUNTERFACTUAL_WINNER_SET
                or type(reg["counterfactual_1tx_flips_winner"]) is not bool
            ):
                return False
            for nn_k in (
                "best_single_net_profit_wei",
                "winner_deployable_today_net_profit_wei",
                "winner_deployable_today_policy_max_bribe_wei",
                "winner_with_counterfactual_1tx_net_profit_wei",
                "winner_with_counterfactual_1tx_policy_max_bribe_wei",
            ):
                if not _is_nonneg_dec_str(reg[nn_k]):
                    return False
            for sg_k in (
                "dual_2tx_gain_vs_best_single_wei",
                "dual_1tx_gain_vs_best_single_wei",
                "atomic_1tx_vs_2tx_gas_savings_wei",
                "atomic_1tx_vs_2tx_actionable_net_gain_wei",
            ):
                if not _is_signed_dec_str(reg[sg_k]):
                    return False

            strats = reg["strategies"]
            if not isinstance(strats, Mapping) or set(strats) != _ALL_STRATEGY_SET:
                return False
            for s_name in ALL_STRATEGIES:
                if not _verify_strategy_entry(
                    strats[s_name],
                    expected_strategy=s_name,
                    expected_gas=gas_by_strategy[s_name],
                    max_burnable_reth_wei=exp_max_burn,
                    exchange_rate_wad=effective_rate,
                    base_fee_wei=exp_fee,
                    bribe_share_bps=bribe_bps,
                    min_net_profit_wei=min_profit,
                    ekubo_per_crossed_tick_gas=ek_tick_gas,
                    wsteth_per_crossed_tick_gas=ws_tick_gas,
                    expect_dynamic_tick_gas=dynamic_tick_gas,
                    min_dual_leg_reth_wei=min_dual_leg,
                ):
                    return False

            # Dual 2-tx and counterfactual 1-tx share exact underlying disjoint split allocation.
            s2 = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            s1 = strats[STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL]
            shared_keys: tuple[str, ...] = (
                "feasible",
                "ekubo_reth_burned_wei",
                "wsteth_reth_burned_wei",
                "ekubo_eth_in_wei",
                "wsteth_eth_in_wei",
                "gross_profit_wei",
                "ekubo_ticks_crossed",
                *(("wsteth_ticks_crossed",) if dynamic_tick_gas else ()),
            )
            for shared_key in shared_keys:
                if s2[shared_key] != s1[shared_key]:
                    return False

            exp_bs, exp_bs_net, _ = _select_winner(strats, SINGLE_VENUES)
            exp_wd, exp_wd_net, exp_wd_br = _select_winner(strats, DEPLOYABLE_STRATEGIES)
            exp_wc, exp_wc_net, exp_wc_br = _select_winner(strats, ALL_STRATEGIES)
            exp_g2 = _actionable_net(s2) - exp_bs_net
            exp_g1 = _actionable_net(s1) - exp_bs_net
            exp_sav = (
                int(s2["gas_cost_wei"], 10) - int(s1["gas_cost_wei"], 10)
                if s2["feasible"] is True
                else 0
            )
            exp_act_1tx = _actionable_net(s1) - _actionable_net(s2)
            exp_flips = bool(
                exp_wd != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
                and exp_wc == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
            )
            if (
                reg["best_single_venue"] != exp_bs
                or int(reg["best_single_net_profit_wei"], 10) != exp_bs_net
                or int(reg["dual_2tx_gain_vs_best_single_wei"], 10) != exp_g2
                or int(reg["dual_1tx_gain_vs_best_single_wei"], 10) != exp_g1
                or int(reg["atomic_1tx_vs_2tx_gas_savings_wei"], 10) != exp_sav
                or int(reg["atomic_1tx_vs_2tx_actionable_net_gain_wei"], 10) != exp_act_1tx
                or reg["winner_deployable_today"] != exp_wd
                or int(reg["winner_deployable_today_net_profit_wei"], 10) != exp_wd_net
                or int(reg["winner_deployable_today_policy_max_bribe_wei"], 10) != exp_wd_br
                or reg["winner_with_counterfactual_1tx"] != exp_wc
                or int(reg["winner_with_counterfactual_1tx_net_profit_wei"], 10) != exp_wc_net
                or int(reg["winner_with_counterfactual_1tx_policy_max_bribe_wei"], 10) != exp_wc_br
                or reg["counterfactual_1tx_flips_winner"] is not exp_flips
            ):
                return False

    expected_summary = _compute_summary(
        per_surge_results=per_surges,
        base_fees_wei=fees,
        wsteth_curve_source=curve_source,
        recommend_1tx_savings_threshold_wei=rec_thresh,
    )
    return bool(payload["summary"] == expected_summary)


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown renderer (zero floats)
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, decimals: int, display_decimals: int) -> str:
    sign = "-" if value < 0 else ""
    mag = -value if value < 0 else value
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if display_decimals <= 0:
        return f"{sign}{whole}"
    if display_decimals < decimals:
        divisor = 10 ** (decimals - display_decimals)
        frac = rem // divisor
    else:
        frac = rem * (10 ** (display_decimals - decimals))
    return f"{sign}{whole}.{frac:0{display_decimals}d}"


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=18, display_decimals=decimals)


def _fmt_wei_gwei(wei_str: str, *, decimals: int = 2) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=9, display_decimals=decimals)


def _fmt_bps_pct(bps: int) -> str:
    return _fmt_scaled_int(bps, decimals=2, display_decimals=2) + "%"


def render_dual_deep_whale_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic pure-integer Markdown summary of a verified dual-deep whale report."""
    if not verify_dual_deep_whale_report(report):
        raise ValueError("cannot render unverified or tampered dual-deep whale split report")

    prov = report["provenance"]
    params = report["parameters"]
    cap = report["capacity_diagnostics"]
    summary = report["summary"]

    lines: list[str] = [
        "# Multi-Exit Whale Surge Disjoint Dual-Deep-Pool Split Analysis",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        (
            f"- **Shadow Only**: `{report['shadow_only']}` | "
            f"**RPC Cost (USD micros)**: `{report['rpc_cost_usd_micros']}`"
        ),
        (
            f"- **Authority Locks**: `execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`"
        ),
        (
            f"- **CL Probe Block**: `{prov['cl_probe_block_number']}` "
            f"(`{prov['cl_probe_block_hash']}`)"
        ),
        (
            f"- **Effective rETH Rate**: "
            f"`{_fmt_wei_eth(prov['effective_exchange_rate_wad'])} ETH/rETH`"
        ),
        (
            f"- **wstETH Curve Source**: `{prov['wsteth_curve_source']}` "
            f"(schema `{prov['wsteth_source_schema']}`)"
        ),
        (
            f"- **Gas Schedule**: Ekubo Direct `{params['ekubo_0d_gas']:,}` | "
            f"wstETH Two-Hop `{params['wsteth_two_hop_0d_gas']:,}` | "
            f"Sequential 2-tx `{params['sequential_2tx_gas']:,}` | "
            f"Counterfactual 1-tx `{params['atomic_1tx_counterfactual_gas']:,}` "
            "(`counterfactual_only`)"
            + (
                f" | Per-Crossed-Tick Gas: Ekubo `+{params['ekubo_per_crossed_tick_gas']:,}`, "
                f"wstETH `+{params['wsteth_per_crossed_tick_gas']:,}`"
                if "ekubo_per_crossed_tick_gas" in params
                else ""
            )
            + (
                f" | Min Dual-Leg Floor: "
                f"`{_fmt_wei_eth(params['min_dual_leg_reth_wei'], decimals=4)} rETH` "
                f"(`{params['min_dual_leg_reth_wei']}` wei)"
                if "min_dual_leg_reth_wei" in params
                else ""
            )
        ),
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Disjoint Pool Capacity Diagnostics",
        "",
        "| Metric | rETH Amount |",
        "| --- | ---: |",
        (
            f"| Max Surge Burnable "
            f"({_fmt_wei_eth(cap['max_surge_deposit_eth_wei'], decimals=2)} ETH) "
            f"| `{_fmt_wei_eth(cap['max_surge_burnable_reth_wei'], decimals=4)} rETH` |"
        ),
        (
            "| Ekubo Direct (`ETH/rETH`) Max Fillable "
            f"| `{_fmt_wei_eth(cap['ekubo_direct_max_fillable_reth_wei'], decimals=4)} rETH` |"
        ),
        (
            "| wstETH Two-Hop (`ETH/wstETH` + `wstETH/rETH`) Max Fillable "
            f"| `{_fmt_wei_eth(cap['wsteth_two_hop_max_fillable_reth_wei'], decimals=4)} rETH` |"
        ),
        (
            "| Combined Disjoint Max Fillable "
            f"| `{_fmt_wei_eth(cap['combined_disjoint_max_fillable_reth_wei'], decimals=4)} rETH` |"
        ),
        "",
        "## Crossover & 1-tx Contract Entrypoint Decision",
        "",
        (
            f"- **Dual 2-tx Deployable Wins**: `{summary['dual_2tx_wins_count']}` / "
            f"`{summary['total_cells']}` cells"
        ),
        (
            f"- **Dual 1-tx Counterfactual Wins**: `{summary['dual_1tx_wins_count']}` / "
            f"`{summary['total_cells']}` cells "
            f"(winner flips vs 2-tx: `{summary['counterfactual_1tx_winner_flip_count']}`)"
        ),
        (
            "- **Max Dual 2-tx Gain vs Best Single Venue**: "
            f"`+{_fmt_wei_eth(summary['max_dual_2tx_gain_vs_single_wei'])} ETH`"
        ),
        (
            "- **Max Counterfactual 1-tx Gas Savings (Winning Cells)**: "
            f"`{_fmt_wei_eth(summary['max_atomic_1tx_gas_savings_wei'])} ETH` "
            f"(threshold `{_fmt_wei_eth(summary['recommend_1tx_savings_threshold_wei'])} ETH`)"
        ),
        (
            "- **Recommend New 1-tx Solidity Entrypoint**: "
            f"`{summary['recommend_new_1tx_contract_entrypoint']}`"
        ),
        f"- **Rationale**: {summary['recommendation_rationale']}",
        "",
        (
            "| Base Fee (Gwei) | First Deployable 2-tx Crossover Surge | "
            "First Counterfactual 1-tx Crossover Surge |"
        ),
        "| ---: | ---: | ---: |",
    ]

    fc_2tx = summary["first_crossover_surge_eth_wei_by_base_fee"]
    fc_1tx = summary["first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee"]
    for bf_str in params["base_fees_wei"]:
        c2 = "none" if fc_2tx[bf_str] is None else f"{_fmt_wei_eth(fc_2tx[bf_str], decimals=2)} ETH"
        c1 = "none" if fc_1tx[bf_str] is None else f"{_fmt_wei_eth(fc_1tx[bf_str], decimals=2)} ETH"
        lines.append(f"| `{_fmt_wei_gwei(bf_str)}` | `{c2}` | `{c1}` |")

    lines.extend(
        [
            "",
            "## Surge x Base-Fee Net Profit & Routing Matrix",
            "",
            (
                "| Surge (ETH) | Max rETH | Base Fee (Gwei) | Ekubo Only (ETH) | "
                "wstETH Only (ETH) | Dual 2-tx (ETH) | Split (Ek/ws) | "
                "Dual 2-tx Gain (ETH) | 1-tx Gas Save (ETH) | Winner (Today) | Winner (1-tx CF) |"
            ),
            "| ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | --- | --- |",
        ]
    )

    for surge in report["per_surge_results"]:
        dep_eth = _fmt_wei_eth(surge["surge_deposit_eth_wei"], decimals=2)
        max_r = _fmt_wei_eth(surge["max_burnable_reth_wei"], decimals=2)
        for reg in surge["regimes"]:
            bf_gwei = _fmt_wei_gwei(reg["base_fee_wei"])
            st = reg["strategies"]
            ek_net = _fmt_wei_eth(st[STRATEGY_EKUBO_DIRECT_ONLY]["net_profit_wei"])
            ws_net = _fmt_wei_eth(st[STRATEGY_WSTETH_TWO_HOP_ONLY]["net_profit_wei"])
            d2 = st[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            d2_net = _fmt_wei_eth(d2["net_profit_wei"])
            split_str = (
                f"{_fmt_bps_pct(d2['ekubo_share_bps'])} / {_fmt_bps_pct(d2['wsteth_share_bps'])}"
                if d2["feasible"]
                else "infeasible"
            )
            g2 = _fmt_wei_eth(reg["dual_2tx_gain_vs_best_single_wei"])
            sav = _fmt_wei_eth(reg["atomic_1tx_vs_2tx_gas_savings_wei"])
            lines.append(
                f"| `{dep_eth}` | `{max_r}` | `{bf_gwei}` | `{ek_net}` | `{ws_net}` | "
                f"`{d2_net}` | `{split_str}` | `{g2}` | `{sav}` | "
                f"`{reg['winner_deployable_today']}` | `{reg['winner_with_counterfactual_1tx']}` |"
            )

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Compiled Rust single-FFI dual-deep 2-tx kernel integration & plan arbitrator
# ---------------------------------------------------------------------------


_CL_DEPTH_POOL_WIRE_KEYS: Final[tuple[str, ...]] = (
    "venue",
    "usable",
    "orientation",
    "protocol",
    "tick",
    "tick_spacing",
    "liquidity",
    "sqrt_price_x96",
    "fee_pips",
    "protocol_fee",
    "fixed_sqrt_ratio_x128",
    "sqrt_ratio_raw",
    "fee_u64",
    "ekubo_state_word_hex",
    "pool_id",
)
_EKUBO_WSTETH_WIRE_KEYS: Final[tuple[str, ...]] = (
    "pool_id",
    "venue",
    "protocol",
    "address",
    "orientation",
    "token0",
    "token1",
    "pool_config",
    "tick_spacing",
    "fee_u64",
    "sqrt_ratio_raw",
    "fixed_sqrt_ratio_x128",
    "tick",
    "liquidity",
    "protocol_fee",
    "usable",
    "status",
)
_UNIV4_WSTETH_WIRE_KEYS: Final[tuple[str, ...]] = (
    "pool_id",
    "venue",
    "protocol",
    "address",
    "orientation",
    "currency0",
    "currency1",
    "token0",
    "token1",
    "hooks",
    "lp_fee_pips",
    "fee_pips",
    "lp_fee",
    "protocol_fee",
    "swap_fee_pips",
    "tick_spacing",
    "sqrt_price_x96",
    "tick",
    "liquidity",
    "usable",
    "status",
)
_RUST_DUAL_DEEP_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "shadow_only",
        *_AUTHORITY_FLAG_KEYS,
        "parameters",
        "capacity_diagnostics",
        "per_surge_results",
        "summary",
        "result_sha256",
    }
)


class RustDualDeep2TxBridge(Protocol):
    """Structural typing contract for ``FastpathBridge.evaluate_reth_dual_deep_2tx``."""

    def evaluate_reth_dual_deep_2tx(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _pick_wire_fields(source: Mapping[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in allowed:
        if key in source and source[key] is not None:
            out[key] = source[key]
    return out


def _serialize_wsteth_tick_wire(tick: Mapping[str, Any]) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "tick": tick["tick"],
        "liquidity_net": str(tick["liquidity_net"]),
        "initialized": tick["initialized"],
    }
    if "liquidity_gross" in tick and tick["liquidity_gross"] is not None:
        rec["liquidity_gross"] = str(tick["liquidity_gross"])
    return rec


def build_rust_dual_deep_2tx_request(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    osaka_whale_drill: Mapping[str, Any] | None = None,
    exchange_rate_wad_override: int | None = None,
    surge_deposits_eth_wei: Sequence[int] = DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    atomic_1tx_counterfactual_gas: int = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    recommend_1tx_savings_threshold_wei: int = DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    verify_input_sha256: bool = True,
) -> dict[str, Any]:
    """Validate snapshot inputs and construct a strict pure-integer Rust FFI request."""
    if type(verify_input_sha256) is not bool:
        raise TypeError("verify_input_sha256 must be a bool")

    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_grid_steps = _strict_int(
        split_grid_steps,
        "split_grid_steps",
        low=MIN_SPLIT_GRID_STEPS,
        high=MAX_SPLIT_GRID_STEPS,
    )
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    checked_rec_thresh = _strict_int(
        recommend_1tx_savings_threshold_wei,
        "recommend_1tx_savings_threshold_wei",
        low=1,
        high=UINT256_MAX,
    )
    checked_1tx_gas = _strict_int(
        atomic_1tx_counterfactual_gas, "atomic_1tx_counterfactual_gas", low=MIN_TX_GAS
    )
    checked_ek_tick_gas = _strict_int(
        ekubo_per_crossed_tick_gas,
        "ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_ws_tick_gas = _strict_int(
        wsteth_per_crossed_tick_gas,
        "wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )

    if not surge_deposits_eth_wei or len(surge_deposits_eth_wei) > MAX_RUST_DUAL_DEEP_SURGES:
        raise ValueError(
            f"surge_deposits_eth_wei must contain 1..={MAX_RUST_DUAL_DEEP_SURGES} entries"
        )
    checked_surges = tuple(
        _strict_int(dep, f"surge_deposits_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        for idx, dep in enumerate(surge_deposits_eth_wei)
    )
    if len(set(checked_surges)) != len(checked_surges):
        raise ValueError("surge_deposits_eth_wei must contain unique values")
    sorted_surges = tuple(sorted(checked_surges))

    if not base_fees_wei or len(base_fees_wei) > MAX_RUST_DUAL_DEEP_BASE_FEES:
        raise ValueError(f"base_fees_wei must contain 1..={MAX_RUST_DUAL_DEEP_BASE_FEES} entries")
    checked_fees = tuple(
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    )
    if len(set(checked_fees)) != len(checked_fees):
        raise ValueError("base_fees_wei must contain unique values")
    sorted_fees = tuple(sorted(checked_fees))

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

    ekubo_pools = [p for p in book.pools if p.get("venue") == EKUBO_ETH_RETH_VENUE]
    if len(ekubo_pools) != 1:
        raise ValueError(f"cl_probe must contain exactly one usable {EKUBO_ETH_RETH_VENUE!r} pool")
    ekubo_direct_pool = _pick_wire_fields(ekubo_pools[0], _CL_DEPTH_POOL_WIRE_KEYS)
    ekubo_direct_deltas = book.tick_deltas_by_venue.get(EKUBO_ETH_RETH_VENUE, ())
    ekubo_direct_ticks = [
        {"tick": d.tick, "liquidity_net": str(d.liquidity_net)} for d in ekubo_direct_deltas
    ]

    wsteth_oracle = parse_wsteth_pools_snapshot(
        wsteth_pools, verify_report_sha256=verify_input_sha256
    )
    ek_ws_pool = wsteth_oracle._ekubo_pool
    if ek_ws_pool is None:
        raise ValueError("wsteth_pools missing ekubo_eth_wsteth_pool")

    parsed_drill = (
        None
        if osaka_whale_drill is None
        else parse_osaka_whale_drill(osaka_whale_drill, verify_report_sha256=verify_input_sha256)
    )

    if ekubo_0d_gas_override is not None:
        ekubo_gas = _strict_int(ekubo_0d_gas_override, "ekubo_0d_gas_override", low=MIN_TX_GAS)
    elif parsed_drill is not None:
        ekubo_gas = parsed_drill.ekubo_0d_gas
    else:
        ekubo_gas = DEFAULT_EKUBO_0D_GAS

    if wsteth_two_hop_0d_gas_override is not None:
        wsteth_gas = _strict_int(
            wsteth_two_hop_0d_gas_override, "wsteth_two_hop_0d_gas_override", low=MIN_TX_GAS
        )
    elif parsed_drill is not None:
        wsteth_gas = parsed_drill.wsteth_two_hop_0d_gas
    else:
        wsteth_gas = DEFAULT_WSTETH_TWO_HOP_0D_GAS

    if sequential_2tx_gas_override is not None:
        seq_2tx_gas = _strict_int(
            sequential_2tx_gas_override, "sequential_2tx_gas_override", low=2 * MIN_TX_GAS
        )
    else:
        seq_2tx_gas = ekubo_gas + wsteth_gas

    v4_ticks_wire: dict[str, list[dict[str, Any]]] = {}
    if wsteth_oracle._v4_ticks_by_pool is not None:
        for pid, ticks in sorted(wsteth_oracle._v4_ticks_by_pool.items()):
            v4_ticks_wire[pid] = [_serialize_wsteth_tick_wire(t) for t in ticks]

    wire: dict[str, Any] = {
        "ekubo_direct_pool": ekubo_direct_pool,
        "ekubo_direct_ticks": ekubo_direct_ticks,
        "ekubo_eth_wsteth_pool": _pick_wire_fields(ek_ws_pool, _EKUBO_WSTETH_WIRE_KEYS),
        "ekubo_eth_wsteth_ticks": [
            _serialize_wsteth_tick_wire(t) for t in wsteth_oracle._ekubo_ticks
        ],
        "univ4_wsteth_reth_pools": [
            _pick_wire_fields(p, _UNIV4_WSTETH_WIRE_KEYS) for p in wsteth_oracle._v4_pools
        ],
        "univ4_wsteth_reth_ticks_by_pool": v4_ticks_wire,
        "max_ticks_per_pool": wsteth_oracle._max_ticks_per_pool,
        "exchange_rate_wad": str(effective_rate),
        "surge_deposits_eth_wei": [str(dep) for dep in sorted_surges],
        "base_fees_wei": [str(fee) for fee in sorted_fees],
        "ekubo_0d_gas": ekubo_gas,
        "wsteth_two_hop_0d_gas": wsteth_gas,
        "sequential_2tx_gas": seq_2tx_gas,
        "atomic_1tx_counterfactual_gas": checked_1tx_gas,
        "bribe_share_bps": checked_bribe_bps,
        "split_grid_steps": checked_grid_steps,
        "min_net_profit_wei": str(checked_min_profit),
        "recommend_1tx_savings_threshold_wei": str(checked_rec_thresh),
    }
    if checked_ek_tick_gas > 0 or checked_ws_tick_gas > 0:
        wire["ekubo_per_crossed_tick_gas"] = checked_ek_tick_gas
        wire["wsteth_per_crossed_tick_gas"] = checked_ws_tick_gas
    if checked_min_dual_leg > 0:
        wire["min_dual_leg_reth_wei"] = str(checked_min_dual_leg)
    return wire


def _verify_rust_dual_deep_2tx_result(
    result: object,
    wire_request: Mapping[str, Any],
) -> dict[str, Any]:
    """Fail-closed verify a Rust ``oasis.rust-reth-dual-deep-2tx.v1`` response."""
    if not isinstance(result, Mapping):
        raise ValueError("rust dual-deep 2-tx response must be a mapping")
    if _contains_float(result) or _has_unlocked_nested_authority(result):
        raise ValueError("rust dual-deep 2-tx response contains floats or unlocked authority flags")
    if set(result) != _RUST_DUAL_DEEP_ROOT_KEYS:
        raise ValueError("rust dual-deep 2-tx response root keys mismatch")
    if result["schema"] != RUST_DUAL_DEEP_2TX_SCHEMA:
        raise ValueError(
            f"rust dual-deep 2-tx schema mismatch: expected {RUST_DUAL_DEEP_2TX_SCHEMA!r}, "
            f"got {result['schema']!r}"
        )
    if result["shadow_only"] is not True:
        raise ValueError("rust dual-deep 2-tx response shadow_only must be True")
    for flag in _AUTHORITY_FLAG_KEYS:
        if result[flag] is not False:
            raise ValueError(f"rust dual-deep 2-tx response {flag} must be False")

    result_sha = _require_sha256(result["result_sha256"], "rust_dual_deep_2tx.result_sha256")
    body = {k: v for k, v in result.items() if k != "result_sha256"}
    if sha256_hex(canonical_json(body)) != result_sha:
        raise ValueError("rust dual-deep 2-tx result_sha256 mismatch")

    params = _require_mapping(result["parameters"], "rust_dual_deep_2tx.parameters")
    ek_tick_gas = _strict_int(
        wire_request.get("ekubo_per_crossed_tick_gas", 0),
        "wire_request.ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    ws_tick_gas = _strict_int(
        wire_request.get("wsteth_per_crossed_tick_gas", 0),
        "wire_request.wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    min_dual_leg = _decimal_int(
        wire_request.get("min_dual_leg_reth_wei", "0"),
        "wire_request.min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    dynamic_tick_gas = ek_tick_gas > 0 or ws_tick_gas > 0
    has_min_dual_leg = min_dual_leg > 0
    expected_param_keys: frozenset[str] = frozenset(
        {
            "exchange_rate_wad",
            "max_ticks_per_pool",
            "surge_deposits_eth_wei",
            "base_fees_wei",
            "ekubo_0d_gas",
            "wsteth_two_hop_0d_gas",
            "sequential_2tx_gas",
            "atomic_1tx_counterfactual_gas",
            "bribe_share_bps",
            "split_grid_steps",
            "min_net_profit_wei",
            "recommend_1tx_savings_threshold_wei",
            *(
                ("ekubo_per_crossed_tick_gas", "wsteth_per_crossed_tick_gas")
                if dynamic_tick_gas
                else ()
            ),
            *(("min_dual_leg_reth_wei",) if has_min_dual_leg else ()),
        }
    )
    if set(params) != expected_param_keys:
        raise ValueError("rust dual-deep 2-tx parameters keys mismatch")
    for key in (
        "exchange_rate_wad",
        "max_ticks_per_pool",
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "atomic_1tx_counterfactual_gas",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "recommend_1tx_savings_threshold_wei",
    ):
        if params.get(key) != wire_request[key]:
            raise ValueError(f"rust dual-deep 2-tx parameters.{key} disagrees with request")
    if dynamic_tick_gas and (
        params.get("ekubo_per_crossed_tick_gas") != ek_tick_gas
        or params.get("wsteth_per_crossed_tick_gas") != ws_tick_gas
    ):
        raise ValueError(
            "rust dual-deep 2-tx parameters per-crossed-tick gas disagrees with request"
        )
    if has_min_dual_leg and params.get("min_dual_leg_reth_wei") != str(min_dual_leg):
        raise ValueError(
            "rust dual-deep 2-tx parameters.min_dual_leg_reth_wei disagrees with request"
        )

    effective_rate = int(wire_request["exchange_rate_wad"], 10)
    surges = [int(s, 10) for s in wire_request["surge_deposits_eth_wei"]]
    fees = [int(f, 10) for f in wire_request["base_fees_wei"]]
    ek_gas = int(wire_request["ekubo_0d_gas"])
    ws_gas = int(wire_request["wsteth_two_hop_0d_gas"])
    seq_gas = int(wire_request["sequential_2tx_gas"])
    cf_1tx_gas = int(wire_request["atomic_1tx_counterfactual_gas"])
    bribe_bps = int(wire_request["bribe_share_bps"])
    min_profit = int(wire_request["min_net_profit_wei"], 10)
    rec_thresh = int(wire_request["recommend_1tx_savings_threshold_wei"], 10)

    cap_diag = _require_mapping(
        result["capacity_diagnostics"], "rust_dual_deep_2tx.capacity_diagnostics"
    )
    if set(cap_diag) != _CAPACITY_DIAG_KEYS:
        raise ValueError("rust dual-deep 2-tx capacity_diagnostics keys mismatch")
    max_surge_burn = (surges[-1] * WAD) // effective_rate
    if (
        int(cap_diag["max_surge_deposit_eth_wei"], 10) != surges[-1]
        or int(cap_diag["max_surge_burnable_reth_wei"], 10) != max_surge_burn
        or int(cap_diag["combined_disjoint_max_fillable_reth_wei"], 10)
        != int(cap_diag["ekubo_direct_max_fillable_reth_wei"], 10)
        + int(cap_diag["wsteth_two_hop_max_fillable_reth_wei"], 10)
    ):
        raise ValueError("rust dual-deep 2-tx capacity_diagnostics accounting mismatch")

    per_surges = result["per_surge_results"]
    if not isinstance(per_surges, list) or len(per_surges) != len(surges):
        raise ValueError("rust dual-deep 2-tx per_surge_results length mismatch")

    gas_by_strategy = {
        STRATEGY_EKUBO_DIRECT_ONLY: ek_gas,
        STRATEGY_WSTETH_TWO_HOP_ONLY: ws_gas,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: seq_gas,
        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: cf_1tx_gas,
    }
    for surge_rec, exp_dep in zip(per_surges, surges, strict=True):
        if not isinstance(surge_rec, Mapping) or set(surge_rec) != _SURGE_KEYS:
            raise ValueError("rust dual-deep 2-tx surge record keys mismatch")
        exp_max_burn = (exp_dep * WAD) // effective_rate
        if (
            int(surge_rec["surge_deposit_eth_wei"], 10) != exp_dep
            or int(surge_rec["max_burnable_reth_wei"], 10) != exp_max_burn
        ):
            raise ValueError("rust dual-deep 2-tx surge capacity mismatch")
        regimes = surge_rec["regimes"]
        if not isinstance(regimes, list) or len(regimes) != len(fees):
            raise ValueError("rust dual-deep 2-tx regimes length mismatch")
        for reg, exp_fee in zip(regimes, fees, strict=True):
            if not isinstance(reg, Mapping) or set(reg) != _REGIME_KEYS:
                raise ValueError("rust dual-deep 2-tx regime keys mismatch")
            if reg["base_fee_wei"] != str(exp_fee):
                raise ValueError("rust dual-deep 2-tx regime base_fee_wei mismatch")
            strats = _require_mapping(reg["strategies"], "regime.strategies")
            if set(strats) != _ALL_STRATEGY_SET:
                raise ValueError("rust dual-deep 2-tx strategies keys mismatch")
            for s_name in ALL_STRATEGIES:
                if not _verify_strategy_entry(
                    strats[s_name],
                    expected_strategy=s_name,
                    expected_gas=gas_by_strategy[s_name],
                    max_burnable_reth_wei=exp_max_burn,
                    exchange_rate_wad=effective_rate,
                    base_fee_wei=exp_fee,
                    bribe_share_bps=bribe_bps,
                    min_net_profit_wei=min_profit,
                    ekubo_per_crossed_tick_gas=ek_tick_gas,
                    wsteth_per_crossed_tick_gas=ws_tick_gas,
                    expect_dynamic_tick_gas=dynamic_tick_gas,
                    min_dual_leg_reth_wei=min_dual_leg,
                ):
                    raise ValueError(
                        f"rust dual-deep 2-tx strategy {s_name!r} failed accounting check"
                    )
            exp_bs, exp_bs_net, _ = _select_winner(strats, SINGLE_VENUES)
            exp_wd, exp_wd_net, exp_wd_br = _select_winner(strats, DEPLOYABLE_STRATEGIES)
            exp_wc, exp_wc_net, exp_wc_br = _select_winner(strats, ALL_STRATEGIES)
            s2 = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            s1 = strats[STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL]
            for shared_key in (
                "feasible",
                "ekubo_reth_burned_wei",
                "wsteth_reth_burned_wei",
                "ekubo_eth_in_wei",
                "wsteth_eth_in_wei",
                "gross_profit_wei",
                "ekubo_ticks_crossed",
                *(("wsteth_ticks_crossed",) if dynamic_tick_gas else ()),
            ):
                if s2[shared_key] != s1[shared_key]:
                    raise ValueError(f"rust dual-deep 2-tx dual 1tx/2tx mismatch on {shared_key!r}")
            exp_g2 = _actionable_net(s2) - exp_bs_net
            exp_g1 = _actionable_net(s1) - exp_bs_net
            exp_sav = (
                int(s2["gas_cost_wei"], 10) - int(s1["gas_cost_wei"], 10)
                if s2["feasible"] is True
                else 0
            )
            exp_act_1tx = _actionable_net(s1) - _actionable_net(s2)
            exp_flips = bool(
                exp_wd != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
                and exp_wc == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
            )
            if (
                reg["best_single_venue"] != exp_bs
                or int(reg["best_single_net_profit_wei"], 10) != exp_bs_net
                or int(reg["dual_2tx_gain_vs_best_single_wei"], 10) != exp_g2
                or int(reg["dual_1tx_gain_vs_best_single_wei"], 10) != exp_g1
                or int(reg["atomic_1tx_vs_2tx_gas_savings_wei"], 10) != exp_sav
                or int(reg["atomic_1tx_vs_2tx_actionable_net_gain_wei"], 10) != exp_act_1tx
                or reg["winner_deployable_today"] != exp_wd
                or int(reg["winner_deployable_today_net_profit_wei"], 10) != exp_wd_net
                or int(reg["winner_deployable_today_policy_max_bribe_wei"], 10) != exp_wd_br
                or reg["winner_with_counterfactual_1tx"] != exp_wc
                or int(reg["winner_with_counterfactual_1tx_net_profit_wei"], 10) != exp_wc_net
                or int(reg["winner_with_counterfactual_1tx_policy_max_bribe_wei"], 10) != exp_wc_br
                or reg["counterfactual_1tx_flips_winner"] is not exp_flips
            ):
                raise ValueError("rust dual-deep 2-tx regime winner/gain accounting mismatch")

    expected_summary = _compute_summary(
        per_surge_results=per_surges,
        base_fees_wei=fees,
        wsteth_curve_source=CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
        recommend_1tx_savings_threshold_wei=rec_thresh,
    )
    if result["summary"] != expected_summary:
        raise ValueError("rust dual-deep 2-tx summary disagrees with recomputed summary")

    return dict(result)


def evaluate_dual_deep_whale_splits_rust(
    bridge: RustDualDeep2TxBridge,
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    osaka_whale_drill: Mapping[str, Any] | None = None,
    exchange_rate_wad_override: int | None = None,
    surge_deposits_eth_wei: Sequence[int] = DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    atomic_1tx_counterfactual_gas: int = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    recommend_1tx_savings_threshold_wei: int = DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    verify_input_sha256: bool = True,
    verify_python_parity: bool = False,
) -> dict[str, Any]:
    """Evaluate disjoint dual-deep whale splits in ONE compiled Rust FFI call.

    Validates all input snapshots, invokes ``bridge.evaluate_reth_dual_deep_2tx``, independently
    verifies canonical ``result_sha256`` + locked authority flags + cell/summary accounting, and
    optionally cross-checks 0-wei bit-exact parity against Python
    :func:`analyze_dual_deep_whale_splits`.
    """
    eval_fn = getattr(bridge, "evaluate_reth_dual_deep_2tx", None)
    if not callable(eval_fn):
        raise TypeError("bridge must expose callable evaluate_reth_dual_deep_2tx")
    if type(verify_python_parity) is not bool:
        raise TypeError("verify_python_parity must be a bool")

    wire_request = build_rust_dual_deep_2tx_request(
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        osaka_whale_drill=osaka_whale_drill,
        exchange_rate_wad_override=exchange_rate_wad_override,
        surge_deposits_eth_wei=surge_deposits_eth_wei,
        base_fees_wei=base_fees_wei,
        ekubo_0d_gas_override=ekubo_0d_gas_override,
        wsteth_two_hop_0d_gas_override=wsteth_two_hop_0d_gas_override,
        sequential_2tx_gas_override=sequential_2tx_gas_override,
        atomic_1tx_counterfactual_gas=atomic_1tx_counterfactual_gas,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        bribe_share_bps=bribe_share_bps,
        split_grid_steps=split_grid_steps,
        min_net_profit_wei=min_net_profit_wei,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        recommend_1tx_savings_threshold_wei=recommend_1tx_savings_threshold_wei,
        verify_input_sha256=verify_input_sha256,
    )
    raw_result = bridge.evaluate_reth_dual_deep_2tx(wire_request)
    verified = _verify_rust_dual_deep_2tx_result(raw_result, wire_request)

    if verify_python_parity:
        py_report = analyze_dual_deep_whale_splits(
            cl_probe=cl_probe,
            wsteth_pools=wsteth_pools,
            osaka_whale_drill=osaka_whale_drill,
            exchange_rate_wad_override=exchange_rate_wad_override,
            surge_deposits_eth_wei=surge_deposits_eth_wei,
            base_fees_wei=base_fees_wei,
            ekubo_0d_gas_override=ekubo_0d_gas_override,
            wsteth_two_hop_0d_gas_override=wsteth_two_hop_0d_gas_override,
            sequential_2tx_gas_override=sequential_2tx_gas_override,
            atomic_1tx_counterfactual_gas=atomic_1tx_counterfactual_gas,
            ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
            bribe_share_bps=bribe_share_bps,
            split_grid_steps=split_grid_steps,
            min_net_profit_wei=min_net_profit_wei,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            recommend_1tx_savings_threshold_wei=recommend_1tx_savings_threshold_wei,
            verify_input_sha256=verify_input_sha256,
        )
        for section in ("capacity_diagnostics", "per_surge_results", "summary"):
            if verified[section] != py_report[section]:
                raise ValueError(f"rust vs python 0-wei parity mismatch in section {section!r}")

    return verified


def select_single_vs_dual_deep_2tx_plan(
    bridge: RustDualDeep2TxBridge,
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    surge_deposit_eth_wei: int,
    base_fee_wei: int,
    single_tx_best_net_profit_wei: int | None = None,
    single_tx_incumbent_route: str = EXTERNAL_SINGLE_TX_INCUMBENT,
    single_tx_incumbent_policy_max_bribe_wei: int | None = None,
    osaka_whale_drill: Mapping[str, Any] | None = None,
    exchange_rate_wad_override: int | None = None,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    atomic_1tx_counterfactual_gas: int = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    recommend_1tx_savings_threshold_wei: int = DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    verify_input_sha256: bool = True,
    verify_python_parity: bool = False,
) -> dict[str, Any]:
    """Select single-tx incumbent vs ``dual_deep_sequential_2tx`` with strict anti-self-bid.

    Enforces strict dominance: ``dual_deep_sequential_2tx`` is admitted ONLY when its actionable
    net profit is **strictly greater** than the best single-tx incumbent across Ekubo Direct,
    ``wstETH`` Two-Hop, and any optional external single-tx incumbent (e.g. ``light_inventory``).
    On equal or lower net profit, the single-tx incumbent is preserved to prevent self-bidding.
    """
    dep = _strict_int(surge_deposit_eth_wei, "surge_deposit_eth_wei", low=1, high=UINT256_MAX)
    fee = _strict_int(base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    checked_ek_tick_gas = _strict_int(
        ekubo_per_crossed_tick_gas,
        "ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_ws_tick_gas = _strict_int(
        wsteth_per_crossed_tick_gas,
        "wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    if type(single_tx_incumbent_route) is not str or not single_tx_incumbent_route:
        raise ValueError("single_tx_incumbent_route must be a non-empty string")
    if single_tx_best_net_profit_wei is not None:
        ext_net: int | None = _strict_int(
            single_tx_best_net_profit_wei, "single_tx_best_net_profit_wei"
        )
    else:
        ext_net = None
    if single_tx_incumbent_policy_max_bribe_wei is not None:
        ext_bribe_override: int | None = _strict_int(
            single_tx_incumbent_policy_max_bribe_wei,
            "single_tx_incumbent_policy_max_bribe_wei",
            low=0,
            high=UINT256_MAX,
        )
    else:
        ext_bribe_override = None

    rust_eval = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        osaka_whale_drill=osaka_whale_drill,
        exchange_rate_wad_override=exchange_rate_wad_override,
        surge_deposits_eth_wei=(dep,),
        base_fees_wei=(fee,),
        ekubo_0d_gas_override=ekubo_0d_gas_override,
        wsteth_two_hop_0d_gas_override=wsteth_two_hop_0d_gas_override,
        sequential_2tx_gas_override=sequential_2tx_gas_override,
        atomic_1tx_counterfactual_gas=atomic_1tx_counterfactual_gas,
        ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
        wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
        bribe_share_bps=checked_bribe_bps,
        split_grid_steps=split_grid_steps,
        min_net_profit_wei=checked_min_profit,
        min_dual_leg_reth_wei=checked_min_dual_leg,
        recommend_1tx_savings_threshold_wei=recommend_1tx_savings_threshold_wei,
        verify_input_sha256=verify_input_sha256,
        verify_python_parity=verify_python_parity,
    )

    surge_rec = rust_eval["per_surge_results"][0]
    reg = surge_rec["regimes"][0]
    strats = reg["strategies"]
    s_2tx = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

    internal_single_venue = str(reg["best_single_venue"])
    internal_single_net = int(reg["best_single_net_profit_wei"], 10)
    if internal_single_venue in SINGLE_VENUES:
        internal_entry = strats[internal_single_venue]
        inc_route = internal_single_venue
        inc_net = internal_single_net
        inc_bribe = int(internal_entry["policy_max_bribe_wei"], 10)
        inc_ek_reth = int(internal_entry["ekubo_reth_burned_wei"], 10)
        inc_ws_reth = int(internal_entry["wsteth_reth_burned_wei"], 10)
        inc_tot_reth = int(internal_entry["total_reth_burned_wei"], 10)
        inc_ek_bps = int(internal_entry["ekubo_share_bps"])
        inc_ws_bps = int(internal_entry["wsteth_share_bps"])
    else:
        inc_route = WINNER_NONE_PROFITABLE
        inc_net = 0
        inc_bribe = 0
        inc_ek_reth = 0
        inc_ws_reth = 0
        inc_tot_reth = 0
        inc_ek_bps = 0
        inc_ws_bps = 0

    if (
        ext_net is not None
        and ext_net >= checked_min_profit
        and (inc_route == WINNER_NONE_PROFITABLE or ext_net >= inc_net)
    ):
        inc_route = single_tx_incumbent_route
        inc_net = ext_net
        inc_bribe = (
            ext_bribe_override
            if ext_bribe_override is not None
            else _compute_policy_max_bribe_wei(
                profitable=True,
                net_profit_wei=ext_net,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
        )
        inc_ek_reth = 0
        inc_ws_reth = 0
        inc_tot_reth = 0
        inc_ek_bps = 0
        inc_ws_bps = 0

    incumbent_profitable = inc_route != WINNER_NONE_PROFITABLE
    dual_profitable = s_2tx["profitable"] is True
    dual_net = int(s_2tx["net_profit_wei"], 10) if dual_profitable else 0
    dual_gain_vs_incumbent = dual_net - (inc_net if incumbent_profitable else 0)
    dual_strictly_beats = bool(dual_profitable and (not incumbent_profitable or dual_net > inc_net))

    if dual_strictly_beats:
        selected_plan = STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        tx_count = 2
        selected_net = dual_net
        policy_max_bribe = int(s_2tx["policy_max_bribe_wei"], 10)
        ekubo_reth_wei = int(s_2tx["ekubo_reth_burned_wei"], 10)
        wsteth_reth_wei = int(s_2tx["wsteth_reth_burned_wei"], 10)
        total_reth_wei = int(s_2tx["total_reth_burned_wei"], 10)
        ekubo_share_bps = int(s_2tx["ekubo_share_bps"])
        wsteth_share_bps = int(s_2tx["wsteth_share_bps"])
        anti_self_bid_reason = "dual_2tx_strictly_dominates_incumbent"
    elif incumbent_profitable:
        selected_plan = inc_route
        tx_count = 1
        selected_net = inc_net
        policy_max_bribe = inc_bribe
        ekubo_reth_wei = inc_ek_reth
        wsteth_reth_wei = inc_ws_reth
        total_reth_wei = inc_tot_reth
        ekubo_share_bps = inc_ek_bps
        wsteth_share_bps = inc_ws_bps
        anti_self_bid_reason = (
            "single_tx_incumbent_tie_preserved"
            if (dual_profitable and dual_net == inc_net)
            else "single_tx_incumbent_dominates_dual_2tx"
        )
    else:
        selected_plan = WINNER_NONE_PROFITABLE
        tx_count = 0
        selected_net = 0
        policy_max_bribe = 0
        ekubo_reth_wei = 0
        wsteth_reth_wei = 0
        total_reth_wei = 0
        ekubo_share_bps = 0
        wsteth_share_bps = 0
        anti_self_bid_reason = "no_profitable_plan"

    plan_body: dict[str, Any] = {
        "schema": DUAL_DEEP_2TX_PLAN_SCHEMA,
        "shadow_only": True,
        **_authority_flags(),
        "surge_deposit_eth_wei": dep,
        "base_fee_wei": fee,
        "max_burnable_reth_wei": int(surge_rec["max_burnable_reth_wei"], 10),
        "selected_plan": selected_plan,
        "tx_count": tx_count,
        "selected_net_profit_wei": selected_net,
        "policy_max_bribe_wei": policy_max_bribe,
        "ekubo_reth_wei": ekubo_reth_wei,
        "wsteth_reth_wei": wsteth_reth_wei,
        "total_reth_wei": total_reth_wei,
        "ekubo_share_bps": ekubo_share_bps,
        "wsteth_share_bps": wsteth_share_bps,
        "incumbent_single_tx_route": inc_route,
        "incumbent_single_tx_net_profit_wei": inc_net,
        "dual_2tx_feasible": bool(s_2tx["feasible"]),
        "dual_2tx_profitable": dual_profitable,
        "dual_2tx_net_profit_wei": dual_net,
        "dual_2tx_ekubo_reth_wei": int(s_2tx["ekubo_reth_burned_wei"], 10),
        "dual_2tx_wsteth_reth_wei": int(s_2tx["wsteth_reth_burned_wei"], 10),
        "dual_2tx_gain_vs_incumbent_wei": dual_gain_vs_incumbent,
        "anti_self_bid_passed": True,
        "anti_self_bid_reason": anti_self_bid_reason,
        "rust_result_sha256": rust_eval["result_sha256"],
    }
    return {**plan_body, "plan_sha256": sha256_hex(canonical_json(plan_body))}


__all__ = [
    "ALL_STRATEGIES",
    "CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT",
    "CURVE_SOURCE_OSAKA_DRILL_ANCHORED",
    "CURVE_SOURCE_QUOTE_TABLE",
    "DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS",
    "DEFAULT_BASE_FEES_GWEI_STR",
    "DEFAULT_BASE_FEES_WEI",
    "DEFAULT_BRIBE_SHARE_BPS",
    "DEFAULT_EKUBO_0D_GAS",
    "DEFAULT_EKUBO_PER_CROSSED_TICK_GAS",
    "DEFAULT_MIN_DUAL_LEG_RETH_WEI",
    "DEFAULT_MIN_NET_PROFIT_WEI",
    "DEFAULT_OSAKA_ANCHOR_IMPACT_BPS",
    "DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI",
    "DEFAULT_SEQUENTIAL_2TX_GAS",
    "DEFAULT_SPLIT_GRID_STEPS",
    "DEFAULT_SURGE_DEPOSITS_ETH_STR",
    "DEFAULT_SURGE_DEPOSITS_ETH_WEI",
    "DEFAULT_WSTETH_PER_CROSSED_TICK_GAS",
    "DEFAULT_WSTETH_TWO_HOP_0D_GAS",
    "DEPLOYABLE_STRATEGIES",
    "DUAL_DEEP_2TX_PLAN_SCHEMA",
    "EXTERNAL_SINGLE_TX_INCUMBENT",
    "MAX_MIN_DUAL_LEG_RETH_WEI",
    "MAX_OSAKA_ANCHOR_IMPACT_BPS",
    "MAX_PER_CROSSED_TICK_GAS",
    "MAX_RUST_DUAL_DEEP_BASE_FEES",
    "MAX_RUST_DUAL_DEEP_SURGES",
    "MAX_SPLIT_GRID_STEPS",
    "MIN_OSAKA_ANCHOR_IMPACT_BPS",
    "MIN_SPLIT_GRID_STEPS",
    "OSAKA_WHALE_DRILL_SCHEMA",
    "RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI",
    "REPORT_SCHEMA",
    "RUST_DUAL_DEEP_2TX_SCHEMA",
    "STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL",
    "STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX",
    "STRATEGY_EKUBO_DIRECT_ONLY",
    "STRATEGY_WSTETH_TWO_HOP_ONLY",
    "VALID_WSTETH_CURVE_SOURCES",
    "WINNER_NONE_PROFITABLE",
    "WSTETH_FORWARD_REPLAY_SCHEMA",
    "WSTETH_POOLS_SNAPSHOT_SCHEMA",
    "OsakaAnchorCalibration",
    "ParsedOsakaWhaleDrill",
    "RustDualDeep2TxBridge",
    "WstethDeepOracle",
    "analyze_dual_deep_whale_splits",
    "build_osaka_anchored_wsteth_oracle",
    "build_rust_dual_deep_2tx_request",
    "evaluate_dual_deep_whale_splits_rust",
    "parse_decimal_scaled_int",
    "parse_decimal_sweep",
    "parse_osaka_whale_drill",
    "parse_surge_deposits_eth",
    "parse_wsteth_forward_source",
    "parse_wsteth_pools_snapshot",
    "render_dual_deep_whale_markdown",
    "seal_dual_deep_whale_report",
    "seal_wsteth_pools_snapshot",
    "seal_wsteth_quote_table",
    "select_single_vs_dual_deep_2tx_plan",
    "verify_dual_deep_whale_report",
]
