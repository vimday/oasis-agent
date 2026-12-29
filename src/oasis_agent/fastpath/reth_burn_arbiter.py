"""Unified pure-integer cross-venue rETH burn route arbiter with anti-self-bidding.

Unifies all four Rocket Pool rETH burn execution families under one competitive bidding,
exact rational expected-value (EV), and base-fee crossover objective:

- ``direct_single``: single-pool ETH -> rETH swap (e.g. Ekubo Core ``0x964a1828`` or
  Uniswap v4 ETH/rETH pools) followed by ``rETH.burn()``
- ``direct_split``: multi-venue direct ETH -> rETH split execution followed by ``rETH.burn()``
- ``wsteth_two_hop``: two-hop ``ETH -> wstETH -> rETH`` execution (e.g. Ekubo Core ETH/wstETH
  into Uniswap v4 wstETH/rETH ``0xf24af07c``) followed by ``rETH.burn()``
- ``light_inventory``: zero-swap pre-positioned rETH inventory burn with explicit acquisition
  mark cost and refill/hedge cost accounting

Design invariants:
- 100% pure Python ``int`` and ``fractions.Fraction`` arithmetic (ZERO ``float``, ZERO
  ``bool``-as-``int`` anywhere in calculations or serialized outputs).
- Fail-closed validation on malformed inputs, unknown route families or path tiers, negative
  costs, out-of-range probabilities, mismatched burn sizes, duplicate route/pool IDs, and
  invalid inventory requirements.
- Bidirectional fast/slow anti-self-bidding ledger (``AntiSelfBidLedger``) preventing
  self-bidding after broadcast/lock, atomically replacing unlocked incumbents only on strictly
  superior exact EV, and blocking cross-epoch same-block shared pool contention.
- Zero network, RPC, private key, signing, broadcast, or execution authority: every sealed
  decision locks ``execution_eligible = False``, ``release_permitted = False``,
  ``promotion_evaluated = False``, and ``counts_toward_direct_5bps_gate = False``.
"""

import re
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final, Literal

from oasis_agent.models.common import canonical_json, sha256_hex

type RouteFamily = Literal["direct_single", "direct_split", "wsteth_two_hop", "light_inventory"]
type PathTier = Literal["fast", "slow"]
type CrossoverDominance = Literal["always_a", "always_b", "crossover", "identical"]
type AdmissionAction = Literal["admitted", "replaced", "rejected"]

ARBITER_DECISION_SCHEMA: Final[str] = "oasis.reth-burn-route-arbiter.v1"
ROUTE_FAMILIES: Final[tuple[RouteFamily, ...]] = (
    "direct_single",
    "direct_split",
    "wsteth_two_hop",
    "light_inventory",
)
PATH_TIERS: Final[tuple[PathTier, ...]] = ("fast", "slow")

WAD: Final[int] = 10**18
BPS_DENOM: Final[int] = 10_000
GWEI: Final[int] = 10**9

# Canonical empirical gas defaults from verified Aleph Osaka Anvil & Ethereum Mainnet
# measurements for atomic rETH burn routes and competitor median execution.
DEFAULT_LIGHT_INVENTORY_GAS: Final[int] = 144_500
DEFAULT_DIRECT_EKUBO_GAS: Final[int] = 181_900
DEFAULT_DIRECT_UNIV4_GAS: Final[int] = 207_000
DEFAULT_DIRECT_SPLIT_GAS: Final[int] = 265_000
DEFAULT_WSTETH_TWO_HOP_GAS: Final[int] = 271_555
DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS: Final[int] = 419_655

DEFAULT_MIN_NET_PROFIT_WEI: Final[int] = 1
DEFAULT_MAX_BRIBE_SHARE_BPS: Final[int] = 9_500

_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_ROUTE_FAMILY_SET: Final[frozenset[str]] = frozenset(ROUTE_FAMILIES)
_PATH_TIER_SET: Final[frozenset[str]] = frozenset(PATH_TIERS)
_SELF_BID_REJECTION_REASONS: Final[frozenset[str]] = frozenset(
    {
        "submission_in_flight_locked",
        "duplicate_collateral_epoch",
        "lower_or_equal_ev_than_incumbent",
        "shared_pool_contention",
    }
)


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _require_strict_int(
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


def _require_nonempty_str(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without leading/trailing whitespace")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _require_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _fraction_to_dict(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def _ceil_div(numerator: int, denominator: int) -> int:
    return (numerator + denominator - 1) // denominator


@dataclass(frozen=True, slots=True)
class RethBurnRouteCandidate:
    """Immutable, fail-closed execution candidate for a single rETH burn opportunity."""

    route_id: str
    route_family: RouteFamily
    path_tier: PathTier
    venue: str
    pool_ids: tuple[str, ...]
    reth_burn_wei: int
    eth_in_wei: int
    gas_used: int
    bribe_wei: int = 0
    extra_cost_wei: int = 0
    opportunity_cost_wei: int = 0
    win_prob_bps: int = BPS_DENOM
    revert_prob_bps: int = 0
    revert_gas_used: int = 0
    requires_inventory_reth_wei: int = 0

    def __post_init__(self) -> None:
        _require_nonempty_str(self.route_id, "route_id")
        if type(self.route_family) is not str or self.route_family not in _ROUTE_FAMILY_SET:
            raise ValueError(
                f"route_family must be one of {ROUTE_FAMILIES}, got {self.route_family!r}"
            )
        if type(self.path_tier) is not str or self.path_tier not in _PATH_TIER_SET:
            raise ValueError(f"path_tier must be one of {PATH_TIERS}, got {self.path_tier!r}")
        _require_nonempty_str(self.venue, "venue")

        if type(self.pool_ids) is not tuple:
            raise TypeError(f"pool_ids must be a tuple[str, ...], got {type(self.pool_ids)}")
        normalized_pools: list[str] = []
        seen_pools: set[str] = set()
        for idx, raw_pool_id in enumerate(self.pool_ids):
            pool_id = _require_nonempty_str(raw_pool_id, f"pool_ids[{idx}]").lower()
            if pool_id in seen_pools:
                raise ValueError(f"duplicate pool_id {pool_id!r} in pool_ids")
            seen_pools.add(pool_id)
            normalized_pools.append(pool_id)
        if not normalized_pools and self.route_family != "light_inventory":
            raise ValueError(f"route_family {self.route_family!r} requires non-empty pool_ids")
        object.__setattr__(self, "pool_ids", tuple(normalized_pools))

        burn = _require_strict_int(self.reth_burn_wei, "reth_burn_wei", low=1)
        _require_strict_int(self.eth_in_wei, "eth_in_wei", low=1)
        _require_strict_int(self.gas_used, "gas_used", low=1)
        _require_strict_int(self.bribe_wei, "bribe_wei", low=0)
        _require_strict_int(self.extra_cost_wei, "extra_cost_wei", low=0)
        _require_strict_int(self.opportunity_cost_wei, "opportunity_cost_wei", low=0)
        win_prob = _require_strict_int(self.win_prob_bps, "win_prob_bps", low=0, high=BPS_DENOM)
        revert_prob = _require_strict_int(
            self.revert_prob_bps, "revert_prob_bps", low=0, high=BPS_DENOM
        )
        if win_prob + revert_prob > BPS_DENOM:
            raise ValueError(
                f"win_prob_bps ({win_prob}) + revert_prob_bps ({revert_prob}) "
                f"must be <= {BPS_DENOM}"
            )
        _require_strict_int(self.revert_gas_used, "revert_gas_used", low=0)
        req_inv = _require_strict_int(
            self.requires_inventory_reth_wei, "requires_inventory_reth_wei", low=0
        )
        if self.route_family == "light_inventory" and req_inv < burn:
            raise ValueError(
                "light_inventory candidate requires_inventory_reth_wei must be >= reth_burn_wei"
            )

    @property
    def effective_revert_gas_used(self) -> int:
        """Return effective gas burned on revert (defaults to ``gas_used`` when unset)."""
        if self.revert_prob_bps > 0 and self.revert_gas_used == 0:
            return self.gas_used
        return self.revert_gas_used

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "route_family": self.route_family,
            "path_tier": self.path_tier,
            "venue": self.venue,
            "pool_ids": list(self.pool_ids),
            "reth_burn_wei": self.reth_burn_wei,
            "eth_in_wei": self.eth_in_wei,
            "gas_used": self.gas_used,
            "bribe_wei": self.bribe_wei,
            "extra_cost_wei": self.extra_cost_wei,
            "opportunity_cost_wei": self.opportunity_cost_wei,
            "win_prob_bps": self.win_prob_bps,
            "revert_prob_bps": self.revert_prob_bps,
            "revert_gas_used": self.revert_gas_used,
            "effective_revert_gas_used": self.effective_revert_gas_used,
            "requires_inventory_reth_wei": self.requires_inventory_reth_wei,
        }


@dataclass(frozen=True, slots=True)
class EvaluatedRouteCandidate:
    """Pure-integer and exact-rational evaluation of one rETH burn route candidate."""

    candidate: RethBurnRouteCandidate
    eth_redeemed_wei: int
    gross_spread_wei: int
    gas_cost_wei: int
    net_before_bribe_wei: int
    net_after_bribe_wei: int
    raw_max_bid_capacity_wei: int
    policy_max_bribe_wei: int
    max_bid_capacity_wei: int
    bribe_within_policy_cap: bool
    effective_revert_gas_used: int
    revert_gas_cost_wei: int
    ev_exact: Fraction
    ev_floor_wei: int
    inventory_ok: bool
    eligible: bool
    rejection_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.candidate.route_id,
            "route_family": self.candidate.route_family,
            "path_tier": self.candidate.path_tier,
            "venue": self.candidate.venue,
            "pool_ids": list(self.candidate.pool_ids),
            "candidate": self.candidate.to_dict(),
            "eth_redeemed_wei": self.eth_redeemed_wei,
            "gross_spread_wei": self.gross_spread_wei,
            "gas_cost_wei": self.gas_cost_wei,
            "net_before_bribe_wei": self.net_before_bribe_wei,
            "net_after_bribe_wei": self.net_after_bribe_wei,
            "raw_max_bid_capacity_wei": self.raw_max_bid_capacity_wei,
            "policy_max_bribe_wei": self.policy_max_bribe_wei,
            "max_bid_capacity_wei": self.max_bid_capacity_wei,
            "bribe_within_policy_cap": self.bribe_within_policy_cap,
            "effective_revert_gas_used": self.effective_revert_gas_used,
            "revert_gas_cost_wei": self.revert_gas_cost_wei,
            "ev_exact": _fraction_to_dict(self.ev_exact),
            "ev_floor_wei": self.ev_floor_wei,
            "inventory_ok": self.inventory_ok,
            "eligible": self.eligible,
            "rejection_reason": self.rejection_reason,
        }


def _ranking_key(item: EvaluatedRouteCandidate) -> tuple[int, Fraction, int, int, int, int, str]:
    tier_rank = 0 if item.candidate.path_tier == "fast" else 1
    return (
        -item.ev_floor_wei,
        -item.ev_exact,
        -item.max_bid_capacity_wei,
        -item.policy_max_bribe_wei,
        item.candidate.gas_used,
        tier_rank,
        item.candidate.route_id,
    )


def evaluate_route_candidate(
    candidate: RethBurnRouteCandidate,
    *,
    reth_burn_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int = 0,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
) -> EvaluatedRouteCandidate:
    """Evaluate a single ``RethBurnRouteCandidate`` using pure ``int`` and ``Fraction`` math."""
    if not isinstance(candidate, RethBurnRouteCandidate):
        raise TypeError(
            f"candidate must be a RethBurnRouteCandidate, got {type(candidate).__name__}"
        )
    burn = _require_strict_int(reth_burn_wei, "reth_burn_wei", low=1)
    rate = _require_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    base_fee = _require_strict_int(base_fee_wei, "base_fee_wei", low=0)
    inventory = _require_strict_int(inventory_reth_wei, "inventory_reth_wei", low=0)
    min_profit = _require_strict_int(min_net_profit_wei, "min_net_profit_wei", low=0)
    max_share_bps = _require_strict_int(
        max_bribe_share_bps, "max_bribe_share_bps", low=0, high=BPS_DENOM
    )

    if candidate.reth_burn_wei != burn:
        raise ValueError(
            f"candidate {candidate.route_id!r} reth_burn_wei ({candidate.reth_burn_wei}) "
            f"does not match arbitration reth_burn_wei ({burn})"
        )

    eth_redeemed_wei = (burn * rate) // WAD
    gross_spread_wei = eth_redeemed_wei - candidate.eth_in_wei
    gas_cost_wei = candidate.gas_used * base_fee
    net_before_bribe_wei = gross_spread_wei - gas_cost_wei - candidate.extra_cost_wei
    net_after_bribe_wei = net_before_bribe_wei - candidate.bribe_wei

    raw_max_bid_capacity_wei = max(0, net_before_bribe_wei - min_profit)
    share_capped_bribe_wei = (max(0, net_before_bribe_wei) * max_share_bps) // BPS_DENOM
    policy_max_bribe_wei = min(raw_max_bid_capacity_wei, share_capped_bribe_wei)
    bribe_within_policy_cap = candidate.bribe_wei <= policy_max_bribe_wei

    revert_gas_eff = candidate.effective_revert_gas_used
    revert_gas_cost_wei = revert_gas_eff * base_fee
    ev_exact = (
        Fraction(candidate.win_prob_bps, BPS_DENOM) * net_after_bribe_wei
        - Fraction(candidate.revert_prob_bps, BPS_DENOM) * revert_gas_cost_wei
        - candidate.opportunity_cost_wei
    )
    ev_floor_wei = ev_exact.numerator // ev_exact.denominator

    inventory_ok = candidate.requires_inventory_reth_wei <= inventory
    rejection_reason: str | None = None
    if not inventory_ok:
        rejection_reason = "insufficient_reth_inventory"
    elif net_before_bribe_wei < min_profit:
        rejection_reason = "net_before_bribe_below_minimum"
    elif net_after_bribe_wei < min_profit:
        rejection_reason = "net_after_bribe_below_minimum"
    elif ev_floor_wei <= 0:
        rejection_reason = "non_positive_ev"

    eligible = (
        inventory_ok
        and net_before_bribe_wei >= min_profit
        and net_after_bribe_wei >= min_profit
        and ev_floor_wei > 0
    )

    return EvaluatedRouteCandidate(
        candidate=candidate,
        eth_redeemed_wei=eth_redeemed_wei,
        gross_spread_wei=gross_spread_wei,
        gas_cost_wei=gas_cost_wei,
        net_before_bribe_wei=net_before_bribe_wei,
        net_after_bribe_wei=net_after_bribe_wei,
        raw_max_bid_capacity_wei=raw_max_bid_capacity_wei,
        policy_max_bribe_wei=policy_max_bribe_wei,
        max_bid_capacity_wei=raw_max_bid_capacity_wei,
        bribe_within_policy_cap=bribe_within_policy_cap,
        effective_revert_gas_used=revert_gas_eff,
        revert_gas_cost_wei=revert_gas_cost_wei,
        ev_exact=ev_exact,
        ev_floor_wei=ev_floor_wei,
        inventory_ok=inventory_ok,
        eligible=eligible,
        rejection_reason=rejection_reason,
    )


def compute_base_fee_crossover_wei(
    candidate_a: RethBurnRouteCandidate,
    candidate_b: RethBurnRouteCandidate,
) -> dict[str, Any]:
    """Compute exact base-fee threshold where ``net_before_bribe(A) == net_before_bribe(B)``.

    Uses exact rational algebra with zero floats:
    ``net_before_bribe(A) - net_before_bribe(B) = delta_cost_wei - delta_gas * base_fee_wei``
    where ``delta_cost_wei = (eth_in_b + extra_cost_b) - (eth_in_a + extra_cost_a)`` and
    ``delta_gas = gas_a - gas_b``.

    When ``dominance == "crossover"``:
    - ``crossover_exact_wei`` is the exact rational crossing point ``f* > 0`` where both routes
      have equal ``net_before_bribe``.
    - ``crossover_base_fee_wei`` is ``ceil(f*)``: the smallest integer ``base_fee_wei`` at and
      above which the lower-gas route ties (winning on the lower-gas tiebreak) or strictly beats
      the higher-gas route. For every integer ``0 <= f < crossover_base_fee_wei``, the
      higher-gas route has strictly higher ``net_before_bribe``.
    """
    if not isinstance(candidate_a, RethBurnRouteCandidate):
        raise TypeError(
            f"candidate_a must be a RethBurnRouteCandidate, got {type(candidate_a).__name__}"
        )
    if not isinstance(candidate_b, RethBurnRouteCandidate):
        raise TypeError(
            f"candidate_b must be a RethBurnRouteCandidate, got {type(candidate_b).__name__}"
        )
    if candidate_a.reth_burn_wei != candidate_b.reth_burn_wei:
        raise ValueError(
            f"candidates have mismatched reth_burn_wei: "
            f"{candidate_a.reth_burn_wei} vs {candidate_b.reth_burn_wei}"
        )

    cost_a = candidate_a.eth_in_wei + candidate_a.extra_cost_wei
    cost_b = candidate_b.eth_in_wei + candidate_b.extra_cost_wei
    delta_cost_wei = cost_b - cost_a
    delta_gas = candidate_a.gas_used - candidate_b.gas_used

    if delta_gas == 0:
        lower_gas_id = candidate_a.route_id
        higher_gas_id = candidate_b.route_id
        dominance: CrossoverDominance
        if delta_cost_wei == 0:
            dominance = "identical"
        elif delta_cost_wei > 0:
            dominance = "always_a"
        else:
            dominance = "always_b"
        return {
            "crossover_base_fee_wei": None,
            "crossover_exact_wei": None,
            "lower_gas_route_id": lower_gas_id,
            "higher_gas_route_id": higher_gas_id,
            "dominance": dominance,
            "delta_gas": 0,
            "delta_non_gas_cost_wei": delta_cost_wei,
        }

    if delta_gas > 0:
        lower_gas_id = candidate_b.route_id
        higher_gas_id = candidate_a.route_id
        if delta_cost_wei <= 0:
            return {
                "crossover_base_fee_wei": None,
                "crossover_exact_wei": None,
                "lower_gas_route_id": lower_gas_id,
                "higher_gas_route_id": higher_gas_id,
                "dominance": "always_b",
                "delta_gas": delta_gas,
                "delta_non_gas_cost_wei": delta_cost_wei,
            }
        exact = Fraction(delta_cost_wei, delta_gas)
        crossover_wei = _ceil_div(delta_cost_wei, delta_gas)
        return {
            "crossover_base_fee_wei": crossover_wei,
            "crossover_exact_wei": _fraction_to_dict(exact),
            "lower_gas_route_id": lower_gas_id,
            "higher_gas_route_id": higher_gas_id,
            "dominance": "crossover",
            "delta_gas": delta_gas,
            "delta_non_gas_cost_wei": delta_cost_wei,
        }

    # delta_gas < 0: candidate_a uses strictly less gas than candidate_b.
    abs_delta_gas = -delta_gas
    b_cost_advantage = -delta_cost_wei
    lower_gas_id = candidate_a.route_id
    higher_gas_id = candidate_b.route_id
    if b_cost_advantage <= 0:
        return {
            "crossover_base_fee_wei": None,
            "crossover_exact_wei": None,
            "lower_gas_route_id": lower_gas_id,
            "higher_gas_route_id": higher_gas_id,
            "dominance": "always_a",
            "delta_gas": delta_gas,
            "delta_non_gas_cost_wei": delta_cost_wei,
        }
    exact = Fraction(b_cost_advantage, abs_delta_gas)
    crossover_wei = _ceil_div(b_cost_advantage, abs_delta_gas)
    return {
        "crossover_base_fee_wei": crossover_wei,
        "crossover_exact_wei": _fraction_to_dict(exact),
        "lower_gas_route_id": lower_gas_id,
        "higher_gas_route_id": higher_gas_id,
        "dominance": "crossover",
        "delta_gas": delta_gas,
        "delta_non_gas_cost_wei": delta_cost_wei,
    }


@dataclass(frozen=True, slots=True)
class RethBurnArbitrationDecision:
    """Sealed, deterministic cross-venue arbitration decision (zero execution authority)."""

    schema: str
    block_number: int
    block_hash: str
    collateral_epoch_id: str
    reth_burn_wei: int
    exchange_rate_wad: int
    base_fee_wei: int
    inventory_reth_wei: int
    min_net_profit_wei: int
    max_bribe_share_bps: int
    eth_redeemed_wei: int
    has_eligible_route: bool
    selected: EvaluatedRouteCandidate | None
    ranked_eligible: tuple[EvaluatedRouteCandidate, ...]
    rejected: tuple[EvaluatedRouteCandidate, ...]
    runner_up_crossover: dict[str, Any] | None
    decision_sha256: str
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def _unsigned_body(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "block_number": self.block_number,
            "block_hash": self.block_hash,
            "collateral_epoch_id": self.collateral_epoch_id,
            "reth_burn_wei": self.reth_burn_wei,
            "exchange_rate_wad": self.exchange_rate_wad,
            "base_fee_wei": self.base_fee_wei,
            "inventory_reth_wei": self.inventory_reth_wei,
            "min_net_profit_wei": self.min_net_profit_wei,
            "max_bribe_share_bps": self.max_bribe_share_bps,
            "eth_redeemed_wei": self.eth_redeemed_wei,
            "has_eligible_route": self.has_eligible_route,
            "selected_route_id": None
            if self.selected is None
            else self.selected.candidate.route_id,
            "selected_route_family": (
                None if self.selected is None else self.selected.candidate.route_family
            ),
            "selected": None if self.selected is None else self.selected.to_dict(),
            "ranked_eligible": [item.to_dict() for item in self.ranked_eligible],
            "rejected": [item.to_dict() for item in self.rejected],
            "runner_up_crossover": self.runner_up_crossover,
            **_authority_flags(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_body(), "decision_sha256": self.decision_sha256}


def arbitrate_reth_burn_routes(
    *,
    block_number: int,
    block_hash: str,
    collateral_epoch_id: str,
    reth_burn_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    inventory_reth_wei: int = 0,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
) -> RethBurnArbitrationDecision:
    """Deterministically rank all rETH burn route candidates and return a sealed decision."""
    blk_num = _require_strict_int(block_number, "block_number", low=0)
    blk_hash = _require_hash32(block_hash, "block_hash")
    epoch_id = _require_nonempty_str(collateral_epoch_id, "collateral_epoch_id")
    burn = _require_strict_int(reth_burn_wei, "reth_burn_wei", low=1)
    rate = _require_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    base_fee = _require_strict_int(base_fee_wei, "base_fee_wei", low=0)
    inventory = _require_strict_int(inventory_reth_wei, "inventory_reth_wei", low=0)
    min_profit = _require_strict_int(min_net_profit_wei, "min_net_profit_wei", low=0)
    max_share_bps = _require_strict_int(
        max_bribe_share_bps, "max_bribe_share_bps", low=0, high=BPS_DENOM
    )
    if isinstance(candidates, str | bytes | bytearray | Mapping) or not isinstance(
        candidates, Sequence
    ):
        raise TypeError("candidates must be a sequence of RethBurnRouteCandidate")

    seen_route_ids: set[str] = set()
    eligible_evals: list[EvaluatedRouteCandidate] = []
    rejected_evals: list[EvaluatedRouteCandidate] = []

    for candidate in candidates:
        if not isinstance(candidate, RethBurnRouteCandidate):
            raise TypeError(
                f"every candidate must be a RethBurnRouteCandidate, got {type(candidate).__name__}"
            )
        if candidate.route_id in seen_route_ids:
            raise ValueError(f"duplicate route_id {candidate.route_id!r} in candidates")
        seen_route_ids.add(candidate.route_id)
        evaluated = evaluate_route_candidate(
            candidate,
            reth_burn_wei=burn,
            exchange_rate_wad=rate,
            base_fee_wei=base_fee,
            inventory_reth_wei=inventory,
            min_net_profit_wei=min_profit,
            max_bribe_share_bps=max_share_bps,
        )
        if evaluated.eligible:
            eligible_evals.append(evaluated)
        else:
            rejected_evals.append(evaluated)

    ranked_eligible = tuple(sorted(eligible_evals, key=_ranking_key))
    rejected = tuple(sorted(rejected_evals, key=lambda item: item.candidate.route_id))
    selected = ranked_eligible[0] if ranked_eligible else None
    runner_up_crossover = (
        compute_base_fee_crossover_wei(ranked_eligible[0].candidate, ranked_eligible[1].candidate)
        if len(ranked_eligible) >= 2
        else None
    )
    eth_redeemed_wei = (burn * rate) // WAD

    unsigned_body: dict[str, Any] = {
        "schema": ARBITER_DECISION_SCHEMA,
        "block_number": blk_num,
        "block_hash": blk_hash,
        "collateral_epoch_id": epoch_id,
        "reth_burn_wei": burn,
        "exchange_rate_wad": rate,
        "base_fee_wei": base_fee,
        "inventory_reth_wei": inventory,
        "min_net_profit_wei": min_profit,
        "max_bribe_share_bps": max_share_bps,
        "eth_redeemed_wei": eth_redeemed_wei,
        "has_eligible_route": selected is not None,
        "selected_route_id": None if selected is None else selected.candidate.route_id,
        "selected_route_family": None if selected is None else selected.candidate.route_family,
        "selected": None if selected is None else selected.to_dict(),
        "ranked_eligible": [item.to_dict() for item in ranked_eligible],
        "rejected": [item.to_dict() for item in rejected],
        "runner_up_crossover": runner_up_crossover,
        **_authority_flags(),
    }
    decision_sha256 = sha256_hex(canonical_json(unsigned_body))

    return RethBurnArbitrationDecision(
        schema=ARBITER_DECISION_SCHEMA,
        block_number=blk_num,
        block_hash=blk_hash,
        collateral_epoch_id=epoch_id,
        reth_burn_wei=burn,
        exchange_rate_wad=rate,
        base_fee_wei=base_fee,
        inventory_reth_wei=inventory,
        min_net_profit_wei=min_profit,
        max_bribe_share_bps=max_share_bps,
        eth_redeemed_wei=eth_redeemed_wei,
        has_eligible_route=selected is not None,
        selected=selected,
        ranked_eligible=ranked_eligible,
        rejected=rejected,
        runner_up_crossover=runner_up_crossover,
        decision_sha256=decision_sha256,
    )


def verify_decision_seal(payload: Mapping[str, Any]) -> bool:
    """Verify schema, locked zero-authority flags, and ``decision_sha256`` of a decision dict."""
    if not isinstance(payload, Mapping):
        return False
    if payload.get("schema") != ARBITER_DECISION_SCHEMA:
        return False
    for flag, expected in _authority_flags().items():
        if payload.get(flag) is not expected:
            return False
    digest = payload.get("decision_sha256")
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {k: v for k, v in payload.items() if k != "decision_sha256"}
    return sha256_hex(canonical_json(body)) == digest


# ---------------------------------------------------------------------------
# Bidirectional Anti-Self-Bidding Ledger
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AntiSelfBidReservation:
    """Active epoch reservation held inside :class:`AntiSelfBidLedger`."""

    block_number: int
    collateral_epoch_id: str
    route_id: str
    route_family: RouteFamily
    path_tier: PathTier
    pool_ids: tuple[str, ...]
    ev_exact: Fraction
    ev_floor_wei: int
    decision_sha256: str
    submitted_locked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_number": self.block_number,
            "collateral_epoch_id": self.collateral_epoch_id,
            "route_id": self.route_id,
            "route_family": self.route_family,
            "path_tier": self.path_tier,
            "pool_ids": list(self.pool_ids),
            "ev_exact": _fraction_to_dict(self.ev_exact),
            "ev_floor_wei": self.ev_floor_wei,
            "decision_sha256": self.decision_sha256,
            "submitted_locked": self.submitted_locked,
        }


@dataclass(frozen=True, slots=True)
class AntiSelfBidAdmission:
    """Result of one :meth:`AntiSelfBidLedger.try_admit` call."""

    admitted: bool
    action: AdmissionAction
    reason: str | None
    block_number: int
    collateral_epoch_id: str
    route_id: str | None
    replaced_route_id: str | None
    incumbent_route_id: str | None
    conflicting_pool_ids: tuple[str, ...]
    submitted_locked: bool
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "block_number": self.block_number,
            "collateral_epoch_id": self.collateral_epoch_id,
            "route_id": self.route_id,
            "replaced_route_id": self.replaced_route_id,
            "incumbent_route_id": self.incumbent_route_id,
            "conflicting_pool_ids": list(self.conflicting_pool_ids),
            "submitted_locked": self.submitted_locked,
            **_authority_flags(),
        }


class AntiSelfBidLedger:
    """Bidirectional fast/slow anti-self-bidding reservation ledger.

    Tracks active epoch reservations keyed by ``(block_number, collateral_epoch_id)`` and
    active pool locks keyed by ``(block_number, pool_id)``:

    - Never admits an ineligible decision (``no_eligible_route``).
    - Never self-bids against a submitted/locked incumbent (``submission_in_flight_locked``),
      symmetrically protecting fast-first and slow-first submissions.
    - Atomically replaces an unlocked incumbent only when the challenger improves exact EV by
      at least ``min_replacement_gain_wei`` (default ``1`` wei) AND introduces no foreign
      same-block pool contention; releases old pools and reserves new pools atomically.
    - Blocks any distinct ``collateral_epoch_id`` in the same block from reusing a locked
      ``pool_id`` (``shared_pool_contention``).
    """

    def __init__(self, *, min_replacement_gain_wei: int = 1) -> None:
        self._min_replacement_gain_wei = _require_strict_int(
            min_replacement_gain_wei, "min_replacement_gain_wei", low=1
        )
        self._lock = threading.RLock()
        self._reservations: dict[tuple[int, str], AntiSelfBidReservation] = {}
        self._pool_locks: dict[tuple[int, str], str] = {}
        self._admitted_count = 0
        self._replaced_count = 0
        self._released_count = 0
        self._locked_count = 0
        self._rejected_counts: Counter[str] = Counter()

    @property
    def min_replacement_gain_wei(self) -> int:
        return self._min_replacement_gain_wei

    def try_admit(
        self,
        decision: RethBurnArbitrationDecision,
        *,
        mark_submitted: bool = False,
        min_replacement_gain_wei: int | None = None,
    ) -> AntiSelfBidAdmission:
        """Attempt to admit ``decision`` into the ledger under strict anti-self-bid rules."""
        if not isinstance(decision, RethBurnArbitrationDecision):
            raise TypeError(
                f"decision must be a RethBurnArbitrationDecision, got {type(decision).__name__}"
            )
        if type(mark_submitted) is not bool:
            raise TypeError(
                f"mark_submitted must be a strict bool, got {type(mark_submitted).__name__}"
            )
        effective_min_gain = (
            self._min_replacement_gain_wei
            if min_replacement_gain_wei is None
            else _require_strict_int(min_replacement_gain_wei, "min_replacement_gain_wei", low=1)
        )

        block_number = decision.block_number
        epoch_id = decision.collateral_epoch_id
        epoch_key = (block_number, epoch_id)

        with self._lock:
            if not decision.has_eligible_route or decision.selected is None:
                self._rejected_counts["no_eligible_route"] += 1
                existing = self._reservations.get(epoch_key)
                return AntiSelfBidAdmission(
                    admitted=False,
                    action="rejected",
                    reason="no_eligible_route",
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=None,
                    replaced_route_id=None,
                    incumbent_route_id=None if existing is None else existing.route_id,
                    conflicting_pool_ids=(),
                    submitted_locked=False if existing is None else existing.submitted_locked,
                )

            selected = decision.selected
            challenger_route_id = selected.candidate.route_id
            challenger_pools = selected.candidate.pool_ids
            incumbent = self._reservations.get(epoch_key)

            if incumbent is None:
                conflicts: list[str] = []
                first_owner_route_id: str | None = None
                for pool_id in challenger_pools:
                    owner_epoch = self._pool_locks.get((block_number, pool_id))
                    if owner_epoch is not None and owner_epoch != epoch_id:
                        conflicts.append(pool_id)
                        if first_owner_route_id is None:
                            owner_res = self._reservations.get((block_number, owner_epoch))
                            first_owner_route_id = None if owner_res is None else owner_res.route_id
                if conflicts:
                    self._rejected_counts["shared_pool_contention"] += 1
                    return AntiSelfBidAdmission(
                        admitted=False,
                        action="rejected",
                        reason="shared_pool_contention",
                        block_number=block_number,
                        collateral_epoch_id=epoch_id,
                        route_id=challenger_route_id,
                        replaced_route_id=None,
                        incumbent_route_id=first_owner_route_id,
                        conflicting_pool_ids=tuple(sorted(conflicts)),
                        submitted_locked=False,
                    )

                reservation = AntiSelfBidReservation(
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=challenger_route_id,
                    route_family=selected.candidate.route_family,
                    path_tier=selected.candidate.path_tier,
                    pool_ids=challenger_pools,
                    ev_exact=selected.ev_exact,
                    ev_floor_wei=selected.ev_floor_wei,
                    decision_sha256=decision.decision_sha256,
                    submitted_locked=mark_submitted,
                )
                self._reservations[epoch_key] = reservation
                for pool_id in challenger_pools:
                    self._pool_locks[(block_number, pool_id)] = epoch_id
                self._admitted_count += 1
                if mark_submitted:
                    self._locked_count += 1
                return AntiSelfBidAdmission(
                    admitted=True,
                    action="admitted",
                    reason=None,
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=challenger_route_id,
                    replaced_route_id=None,
                    incumbent_route_id=None,
                    conflicting_pool_ids=(),
                    submitted_locked=mark_submitted,
                )

            # An incumbent already exists for (block_number, collateral_epoch_id).
            if incumbent.submitted_locked:
                self._rejected_counts["submission_in_flight_locked"] += 1
                return AntiSelfBidAdmission(
                    admitted=False,
                    action="rejected",
                    reason="submission_in_flight_locked",
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=challenger_route_id,
                    replaced_route_id=None,
                    incumbent_route_id=incumbent.route_id,
                    conflicting_pool_ids=(),
                    submitted_locked=True,
                )

            ev_gain = selected.ev_exact - incumbent.ev_exact
            if ev_gain < Fraction(effective_min_gain, 1):
                reason = (
                    "duplicate_collateral_epoch"
                    if challenger_route_id == incumbent.route_id
                    else "lower_or_equal_ev_than_incumbent"
                )
                self._rejected_counts[reason] += 1
                return AntiSelfBidAdmission(
                    admitted=False,
                    action="rejected",
                    reason=reason,
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=challenger_route_id,
                    replaced_route_id=None,
                    incumbent_route_id=incumbent.route_id,
                    conflicting_pool_ids=(),
                    submitted_locked=False,
                )

            # Verify foreign pool contention BEFORE mutating incumbent state (atomic replacement).
            foreign_conflicts: list[str] = []
            for pool_id in challenger_pools:
                owner_epoch = self._pool_locks.get((block_number, pool_id))
                if owner_epoch is not None and owner_epoch != epoch_id:
                    foreign_conflicts.append(pool_id)
            if foreign_conflicts:
                self._rejected_counts["shared_pool_contention"] += 1
                return AntiSelfBidAdmission(
                    admitted=False,
                    action="rejected",
                    reason="shared_pool_contention",
                    block_number=block_number,
                    collateral_epoch_id=epoch_id,
                    route_id=challenger_route_id,
                    replaced_route_id=None,
                    incumbent_route_id=incumbent.route_id,
                    conflicting_pool_ids=tuple(sorted(foreign_conflicts)),
                    submitted_locked=False,
                )

            # Atomically release incumbent pools and install challenger pools.
            for old_pool_id in incumbent.pool_ids:
                self._pool_locks.pop((block_number, old_pool_id), None)
            replacement = AntiSelfBidReservation(
                block_number=block_number,
                collateral_epoch_id=epoch_id,
                route_id=challenger_route_id,
                route_family=selected.candidate.route_family,
                path_tier=selected.candidate.path_tier,
                pool_ids=challenger_pools,
                ev_exact=selected.ev_exact,
                ev_floor_wei=selected.ev_floor_wei,
                decision_sha256=decision.decision_sha256,
                submitted_locked=mark_submitted,
            )
            self._reservations[epoch_key] = replacement
            for new_pool_id in challenger_pools:
                self._pool_locks[(block_number, new_pool_id)] = epoch_id
            self._replaced_count += 1
            if mark_submitted:
                self._locked_count += 1
            return AntiSelfBidAdmission(
                admitted=True,
                action="replaced",
                reason=None,
                block_number=block_number,
                collateral_epoch_id=epoch_id,
                route_id=challenger_route_id,
                replaced_route_id=incumbent.route_id,
                incumbent_route_id=incumbent.route_id,
                conflicting_pool_ids=(),
                submitted_locked=mark_submitted,
            )

    def lock_submitted(self, block_number: int, collateral_epoch_id: str) -> AntiSelfBidReservation:
        """Transition an active unlocked reservation to ``submitted_locked=True`` (fail-closed)."""
        blk = _require_strict_int(block_number, "block_number", low=0)
        epoch = _require_nonempty_str(collateral_epoch_id, "collateral_epoch_id")
        key = (blk, epoch)
        with self._lock:
            existing = self._reservations.get(key)
            if existing is None:
                raise ValueError(f"unknown reservation for block={blk}, collateral_epoch={epoch!r}")
            if existing.submitted_locked:
                raise ValueError(
                    f"reservation already submitted_locked for block={blk}, "
                    f"collateral_epoch={epoch!r}"
                )
            locked = AntiSelfBidReservation(
                block_number=existing.block_number,
                collateral_epoch_id=existing.collateral_epoch_id,
                route_id=existing.route_id,
                route_family=existing.route_family,
                path_tier=existing.path_tier,
                pool_ids=existing.pool_ids,
                ev_exact=existing.ev_exact,
                ev_floor_wei=existing.ev_floor_wei,
                decision_sha256=existing.decision_sha256,
                submitted_locked=True,
            )
            self._reservations[key] = locked
            self._locked_count += 1
            return locked

    def release(self, block_number: int, collateral_epoch_id: str) -> AntiSelfBidReservation:
        """Release an active reservation and its pool locks (fail-closed if unknown)."""
        blk = _require_strict_int(block_number, "block_number", low=0)
        epoch = _require_nonempty_str(collateral_epoch_id, "collateral_epoch_id")
        key = (blk, epoch)
        with self._lock:
            existing = self._reservations.pop(key, None)
            if existing is None:
                raise ValueError(f"unknown reservation for block={blk}, collateral_epoch={epoch!r}")
            for pool_id in existing.pool_ids:
                if self._pool_locks.get((blk, pool_id)) == epoch:
                    del self._pool_locks[(blk, pool_id)]
            self._released_count += 1
            return existing

    def get_reservation(
        self, block_number: int, collateral_epoch_id: str
    ) -> AntiSelfBidReservation | None:
        blk = _require_strict_int(block_number, "block_number", low=0)
        epoch = _require_nonempty_str(collateral_epoch_id, "collateral_epoch_id")
        with self._lock:
            return self._reservations.get((blk, epoch))

    def active_reservations(self) -> tuple[AntiSelfBidReservation, ...]:
        with self._lock:
            return tuple(
                self._reservations[key]
                for key in sorted(self._reservations, key=lambda item: (item[0], item[1]))
            )

    def summary(self) -> dict[str, Any]:
        with self._lock:
            self_bid_prevented = sum(
                count
                for reason, count in self._rejected_counts.items()
                if reason in _SELF_BID_REJECTION_REASONS
            )
            return {
                "admitted_count": self._admitted_count,
                "replaced_count": self._replaced_count,
                "locked_count": self._locked_count,
                "released_count": self._released_count,
                "active_reservations": len(self._reservations),
                "active_pool_locks": len(self._pool_locks),
                "rejected_counts": dict(sorted(self._rejected_counts.items())),
                "self_bid_collisions_prevented": self_bid_prevented,
                "self_bid_collisions_admitted": 0,
                **_authority_flags(),
            }
