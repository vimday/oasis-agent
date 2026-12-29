"""Pure-integer empirical opportunity lifecycle, survival, decay & scheduling tier model.

Calibrates empirical block-lag survival, residual spread retention, price/liquidity churn,
and burn-competition rates over observed pool block series, classifies each pool into a
deterministic scheduling tier, and adapts ``RethBurnRouteCandidate`` win/revert probabilities
for lifecycle-adjusted expected-value (EV) arbitration via ``arbitrate_reth_burn_routes``.

Design invariants:
- 100% pure Python ``int`` and ``fractions.Fraction`` arithmetic (ZERO ``float``, ZERO
  ``bool``-as-``int`` anywhere in calculations or serialized outputs).
- Strictly block-height contiguous pair matching ``obs_next.block_number - obs_cur.block_number
  == k`` — NEVER interpolates across missing block gaps.
- Fail-closed validation on malformed inputs, duplicate ``(pool_id, block_number)`` entries,
  conflicting pool metadata, out-of-range parameters, and missing lag buckets.
- Zero network, RPC, private key, signing, broadcast, or execution authority: every sealed
  model locks ``execution_eligible = False``, ``release_permitted = False``,
  ``promotion_evaluated = False``, and ``counts_toward_direct_5bps_gate = False``.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import Any, Final, Literal

from oasis_agent.fastpath.reth_burn_arbiter import BPS_DENOM, WAD, RethBurnRouteCandidate
from oasis_agent.models.common import canonical_json, sha256_hex

type LifecycleRouteFamily = Literal["direct_single", "wsteth_two_hop", "direct_split", "other"]
type SchedulingTier = Literal[
    "fast_only",
    "bounded_combo",
    "deep_combo",
    "insufficient_evidence",
]

LIFECYCLE_MODEL_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-model.v1"
LIFECYCLE_ROUTE_FAMILIES: Final[tuple[LifecycleRouteFamily, ...]] = (
    "direct_single",
    "wsteth_two_hop",
    "direct_split",
    "other",
)
SCHEDULING_TIERS: Final[tuple[SchedulingTier, ...]] = (
    "fast_only",
    "bounded_combo",
    "deep_combo",
    "insufficient_evidence",
)

DEFAULT_LAGS: Final[tuple[int, ...]] = (1, 2, 3, 5)
DEFAULT_MIN_SAMPLES: Final[int] = 10
DEFAULT_REVERT_SHARE_OF_MISS_BPS: Final[int] = 2_500

# Deterministic scheduling tier classification thresholds (bps in 0..10_000).
FAST_ONLY_SURVIVAL_THRESHOLD_BPS: Final[int] = 6_000
FAST_ONLY_PRICE_CHURN_THRESHOLD_BPS: Final[int] = 5_000
DEEP_COMBO_SURVIVAL_THRESHOLD_BPS: Final[int] = 9_000
DEEP_COMBO_PRICE_CHURN_THRESHOLD_BPS: Final[int] = 2_500

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_ROUTE_FAMILY_SET: Final[frozenset[str]] = frozenset(LIFECYCLE_ROUTE_FAMILIES)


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


def _require_strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a strict bool, got {type(value).__name__}")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without leading/trailing whitespace")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _fraction_to_dict(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _integer_median(values: Sequence[int]) -> int | None:
    """Exact floor midpoint integer median (zero floats)."""
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    return (ordered[(count - 1) // 2] + ordered[count // 2]) // 2


def _nearest_rank_percentile(values: Sequence[int], pct: int) -> int | None:
    """Exact pure-integer nearest-rank percentile for ``pct`` in ``0..100``."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-(pct * len(ordered)) // 100))
    return ordered[rank - 1]


def _rate_bps_and_exact(numerator: int, denominator: int) -> tuple[int | None, Fraction | None]:
    if denominator <= 0:
        return None, None
    return (numerator * BPS_DENOM) // denominator, Fraction(numerator, denominator)


@dataclass(frozen=True, slots=True)
class PoolBlockObservation:
    """Immutable single-block pool state & opportunity spread observation."""

    block_number: int
    pool_id: str
    venue: str
    route_family: LifecycleRouteFamily
    price_wad: int
    liquidity: int
    gross_spread_wei: int
    net_before_bribe_wei: int
    observed_at_ms: int | None = None
    burn_observed: bool = False

    def __post_init__(self) -> None:
        _require_strict_int(self.block_number, "block_number", low=1)
        normalized_pool = _require_nonempty_str(self.pool_id, "pool_id").lower()
        object.__setattr__(self, "pool_id", normalized_pool)
        _require_nonempty_str(self.venue, "venue")
        if type(self.route_family) is not str or self.route_family not in _ROUTE_FAMILY_SET:
            raise ValueError(
                f"route_family must be one of {LIFECYCLE_ROUTE_FAMILIES}, got {self.route_family!r}"
            )
        _require_strict_int(self.price_wad, "price_wad", low=1)
        _require_strict_int(self.liquidity, "liquidity", low=0)
        _require_strict_int(self.gross_spread_wei, "gross_spread_wei")
        _require_strict_int(self.net_before_bribe_wei, "net_before_bribe_wei")
        if self.observed_at_ms is not None:
            _require_strict_int(self.observed_at_ms, "observed_at_ms", low=1)
        _require_strict_bool(self.burn_observed, "burn_observed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_number": self.block_number,
            "pool_id": self.pool_id,
            "venue": self.venue,
            "route_family": self.route_family,
            "price_wad": self.price_wad,
            "liquidity": self.liquidity,
            "gross_spread_wei": self.gross_spread_wei,
            "net_before_bribe_wei": self.net_before_bribe_wei,
            "observed_at_ms": self.observed_at_ms,
            "burn_observed": self.burn_observed,
        }


@dataclass(frozen=True, slots=True)
class LagSurvivalMetrics:
    """Exact pure-integer survival and residual net retention metrics at one block lag ``k``."""

    lag_blocks: int
    total_lag_pairs: int
    positive_spread_opportunities: int
    survived_gross_count: int
    survival_gross_rate_bps: int | None
    survival_gross_exact: Fraction | None
    positive_net_opportunities: int
    survived_net_count: int
    survival_net_rate_bps: int | None
    survival_net_exact: Fraction | None
    median_residual_net_retention_bps: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lag_blocks": self.lag_blocks,
            "total_lag_pairs": self.total_lag_pairs,
            "positive_spread_opportunities": self.positive_spread_opportunities,
            "survived_gross_count": self.survived_gross_count,
            "survival_gross_rate_bps": self.survival_gross_rate_bps,
            "survival_gross_exact": (
                None
                if self.survival_gross_exact is None
                else _fraction_to_dict(self.survival_gross_exact)
            ),
            "positive_net_opportunities": self.positive_net_opportunities,
            "survived_net_count": self.survived_net_count,
            "survival_net_rate_bps": self.survival_net_rate_bps,
            "survival_net_exact": (
                None
                if self.survival_net_exact is None
                else _fraction_to_dict(self.survival_net_exact)
            ),
            "median_residual_net_retention_bps": self.median_residual_net_retention_bps,
        }


@dataclass(frozen=True, slots=True)
class PoolLifecycleProfile:
    """Calibrated empirical lifecycle, decay & deterministic scheduling tier for one pool."""

    pool_id: str
    venue: str
    route_family: LifecycleRouteFamily
    observations_count: int
    first_block_number: int
    last_block_number: int
    block_gaps_count: int
    contiguous_step_pairs: int
    price_change_count: int
    price_change_rate_bps: int | None
    price_change_rate_exact: Fraction | None
    liquidity_change_count: int
    liquidity_change_rate_bps: int | None
    liquidity_change_rate_exact: Fraction | None
    median_abs_price_delta_bps: int | None
    p95_abs_price_delta_bps: int | None
    burn_competition_blocks: int
    burn_competition_rate_bps: int
    burn_competition_rate_exact: Fraction
    lag_metrics: Mapping[int, LagSurvivalMetrics]
    lag1_positive_net_opportunities: int
    lag1_survival_net_rate_bps: int | None
    min_samples: int
    sufficient_samples: bool
    scheduling_tier: SchedulingTier
    classification_reason: str

    def get_lag(self, lag_blocks: int) -> LagSurvivalMetrics | None:
        checked = _require_strict_int(lag_blocks, "lag_blocks", low=1)
        return self.lag_metrics.get(checked)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "venue": self.venue,
            "route_family": self.route_family,
            "observations_count": self.observations_count,
            "first_block_number": self.first_block_number,
            "last_block_number": self.last_block_number,
            "block_gaps_count": self.block_gaps_count,
            "contiguous_step_pairs": self.contiguous_step_pairs,
            "price_change_count": self.price_change_count,
            "price_change_rate_bps": self.price_change_rate_bps,
            "price_change_rate_exact": (
                None
                if self.price_change_rate_exact is None
                else _fraction_to_dict(self.price_change_rate_exact)
            ),
            "liquidity_change_count": self.liquidity_change_count,
            "liquidity_change_rate_bps": self.liquidity_change_rate_bps,
            "liquidity_change_rate_exact": (
                None
                if self.liquidity_change_rate_exact is None
                else _fraction_to_dict(self.liquidity_change_rate_exact)
            ),
            "median_abs_price_delta_bps": self.median_abs_price_delta_bps,
            "p95_abs_price_delta_bps": self.p95_abs_price_delta_bps,
            "burn_competition_blocks": self.burn_competition_blocks,
            "burn_competition_rate_bps": self.burn_competition_rate_bps,
            "burn_competition_rate_exact": _fraction_to_dict(self.burn_competition_rate_exact),
            "lag_metrics": {
                str(lag): metrics.to_dict() for lag, metrics in sorted(self.lag_metrics.items())
            },
            "lag1_positive_net_opportunities": self.lag1_positive_net_opportunities,
            "lag1_survival_net_rate_bps": self.lag1_survival_net_rate_bps,
            "min_samples": self.min_samples,
            "sufficient_samples": self.sufficient_samples,
            "scheduling_tier": self.scheduling_tier,
            "classification_reason": self.classification_reason,
        }


@dataclass(frozen=True, slots=True)
class OpportunityLifecycleModel:
    """Sealed, deterministic multi-pool empirical lifecycle & decay model (zero authority)."""

    schema: str
    lags: tuple[int, ...]
    min_samples: int
    total_observations: int
    pool_count: int
    pools: Mapping[str, PoolLifecycleProfile]
    tier_counts: Mapping[str, int]
    model_sha256: str
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def _unsigned_body(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "lags": list(self.lags),
            "min_samples": self.min_samples,
            "total_observations": self.total_observations,
            "pool_count": self.pool_count,
            "tier_counts": {tier: self.tier_counts[tier] for tier in SCHEDULING_TIERS},
            "pools": {
                pool_id: profile.to_dict() for pool_id, profile in sorted(self.pools.items())
            },
            **_authority_flags(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_body(), "model_sha256": self.model_sha256}


def _compute_lag_metrics(
    ordered: Sequence[PoolBlockObservation],
    by_block: Mapping[int, PoolBlockObservation],
    lag_blocks: int,
) -> LagSurvivalMetrics:
    total_lag_pairs = 0
    positive_spread_opportunities = 0
    survived_gross_count = 0
    positive_net_opportunities = 0
    survived_net_count = 0
    residual_retentions_bps: list[int] = []

    for obs_cur in ordered:
        obs_next = by_block.get(obs_cur.block_number + lag_blocks)
        if obs_next is None:
            continue
        if obs_next.block_number - obs_cur.block_number != lag_blocks:
            continue
        total_lag_pairs += 1
        if obs_cur.gross_spread_wei > 0:
            positive_spread_opportunities += 1
            if obs_next.gross_spread_wei > 0:
                survived_gross_count += 1
        if obs_cur.net_before_bribe_wei > 0:
            positive_net_opportunities += 1
            if obs_next.net_before_bribe_wei > 0:
                survived_net_count += 1
            raw_retention = (obs_next.net_before_bribe_wei * BPS_DENOM) // (
                obs_cur.net_before_bribe_wei
            )
            clamped_retention = max(0, min(BPS_DENOM, raw_retention))
            residual_retentions_bps.append(clamped_retention)

    survival_gross_bps, survival_gross_exact = _rate_bps_and_exact(
        survived_gross_count, positive_spread_opportunities
    )
    survival_net_bps, survival_net_exact = _rate_bps_and_exact(
        survived_net_count, positive_net_opportunities
    )

    return LagSurvivalMetrics(
        lag_blocks=lag_blocks,
        total_lag_pairs=total_lag_pairs,
        positive_spread_opportunities=positive_spread_opportunities,
        survived_gross_count=survived_gross_count,
        survival_gross_rate_bps=survival_gross_bps,
        survival_gross_exact=survival_gross_exact,
        positive_net_opportunities=positive_net_opportunities,
        survived_net_count=survived_net_count,
        survival_net_rate_bps=survival_net_bps,
        survival_net_exact=survival_net_exact,
        median_residual_net_retention_bps=_integer_median(residual_retentions_bps),
    )


def _classify_scheduling_tier(
    *,
    lag1_positive_net_opportunities: int,
    lag1_survival_net_rate_bps: int | None,
    price_change_rate_bps: int | None,
    min_samples: int,
) -> tuple[SchedulingTier, bool, str]:
    if (
        lag1_positive_net_opportunities < min_samples
        or lag1_survival_net_rate_bps is None
        or price_change_rate_bps is None
    ):
        return (
            "insufficient_evidence",
            False,
            "insufficient_lag1_positive_net_samples",
        )

    low_survival = lag1_survival_net_rate_bps < FAST_ONLY_SURVIVAL_THRESHOLD_BPS
    high_churn = price_change_rate_bps >= FAST_ONLY_PRICE_CHURN_THRESHOLD_BPS
    if low_survival or high_churn:
        if low_survival and high_churn:
            reason = "low_lag1_net_survival_and_high_price_churn"
        elif low_survival:
            reason = "low_lag1_net_survival"
        else:
            reason = "high_price_churn"
        return ("fast_only", True, reason)

    if (
        lag1_survival_net_rate_bps >= DEEP_COMBO_SURVIVAL_THRESHOLD_BPS
        and price_change_rate_bps < DEEP_COMBO_PRICE_CHURN_THRESHOLD_BPS
    ):
        return ("deep_combo", True, "high_lag1_net_survival_and_low_price_churn")

    if lag1_survival_net_rate_bps < DEEP_COMBO_SURVIVAL_THRESHOLD_BPS:
        return ("bounded_combo", True, "moderate_lag1_net_survival")
    return ("bounded_combo", True, "high_lag1_net_survival_with_moderate_price_churn")


def _validate_lags(lags: Sequence[int]) -> tuple[int, ...]:
    if isinstance(lags, str | bytes | bytearray | Mapping) or not isinstance(lags, Sequence):
        raise TypeError("lags must be a sequence of positive strict ints")
    if not lags:
        raise ValueError("lags must be non-empty")
    seen: set[int] = set()
    parsed: list[int] = []
    for idx, raw_lag in enumerate(lags):
        lag = _require_strict_int(raw_lag, f"lags[{idx}]", low=1)
        if lag in seen:
            raise ValueError(f"duplicate lag {lag} in lags")
        seen.add(lag)
        parsed.append(lag)
    return tuple(sorted(parsed))


def calibrate_pool_lifecycle(
    observations: Iterable[PoolBlockObservation],
    *,
    lags: Sequence[int] = DEFAULT_LAGS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> OpportunityLifecycleModel:
    """Calibrate per-pool empirical survival, decay, churn & scheduling tiers (pure integer)."""
    if isinstance(observations, str | bytes | bytearray | Mapping):
        raise TypeError("observations must be an iterable of PoolBlockObservation")
    validated_lags = _validate_lags(lags)
    validated_min_samples = _require_strict_int(min_samples, "min_samples", low=1)

    grouped: dict[str, list[PoolBlockObservation]] = defaultdict(list)
    total_observations = 0
    for idx, obs in enumerate(observations):
        if not isinstance(obs, PoolBlockObservation):
            raise TypeError(
                f"observations[{idx}] must be a PoolBlockObservation, got {type(obs).__name__}"
            )
        grouped[obs.pool_id].append(obs)
        total_observations += 1

    profiles: dict[str, PoolLifecycleProfile] = {}
    tier_counts: dict[str, int] = dict.fromkeys(SCHEDULING_TIERS, 0)

    for pool_id in sorted(grouped):
        pool_obs = grouped[pool_id]
        ordered = sorted(pool_obs, key=lambda item: item.block_number)

        venue = ordered[0].venue
        route_family = ordered[0].route_family
        by_block: dict[int, PoolBlockObservation] = {}
        for item in ordered:
            if item.block_number in by_block:
                raise ValueError(
                    f"duplicate observation for pool_id={pool_id!r}, "
                    f"block_number={item.block_number}"
                )
            if item.route_family != route_family:
                raise ValueError(
                    f"conflicting route_family for pool_id={pool_id!r}: "
                    f"{route_family!r} vs {item.route_family!r}"
                )
            if item.venue != venue:
                raise ValueError(
                    f"conflicting venue for pool_id={pool_id!r}: {venue!r} vs {item.venue!r}"
                )
            by_block[item.block_number] = item

        observations_count = len(ordered)
        block_gaps_count = 0
        contiguous_step_pairs = 0
        price_change_count = 0
        liquidity_change_count = 0
        changing_abs_price_deltas_bps: list[int] = []

        for idx in range(observations_count - 1):
            obs_cur = ordered[idx]
            obs_next = ordered[idx + 1]
            delta_blocks = obs_next.block_number - obs_cur.block_number
            if delta_blocks > 1:
                block_gaps_count += 1
                continue
            contiguous_step_pairs += 1
            if obs_next.price_wad != obs_cur.price_wad:
                price_change_count += 1
                abs_delta = abs(obs_next.price_wad - obs_cur.price_wad)
                delta_bps = (abs_delta * BPS_DENOM) // obs_cur.price_wad
                changing_abs_price_deltas_bps.append(delta_bps)
            if obs_next.liquidity != obs_cur.liquidity:
                liquidity_change_count += 1

        price_change_rate_bps, price_change_rate_exact = _rate_bps_and_exact(
            price_change_count, contiguous_step_pairs
        )
        liquidity_change_rate_bps, liquidity_change_rate_exact = _rate_bps_and_exact(
            liquidity_change_count, contiguous_step_pairs
        )
        median_abs_price_delta_bps = _integer_median(changing_abs_price_deltas_bps)
        p95_abs_price_delta_bps = _nearest_rank_percentile(changing_abs_price_deltas_bps, 95)

        burn_competition_blocks = sum(1 for item in ordered if item.burn_observed)
        burn_competition_rate_bps = (burn_competition_blocks * BPS_DENOM) // observations_count
        burn_competition_rate_exact = Fraction(burn_competition_blocks, observations_count)

        lag_metrics_dict: dict[int, LagSurvivalMetrics] = {
            lag: _compute_lag_metrics(ordered, by_block, lag) for lag in validated_lags
        }
        lag1_metrics = (
            lag_metrics_dict[1]
            if 1 in lag_metrics_dict
            else _compute_lag_metrics(ordered, by_block, 1)
        )

        scheduling_tier, sufficient_samples, classification_reason = _classify_scheduling_tier(
            lag1_positive_net_opportunities=lag1_metrics.positive_net_opportunities,
            lag1_survival_net_rate_bps=lag1_metrics.survival_net_rate_bps,
            price_change_rate_bps=price_change_rate_bps,
            min_samples=validated_min_samples,
        )
        tier_counts[scheduling_tier] += 1

        profiles[pool_id] = PoolLifecycleProfile(
            pool_id=pool_id,
            venue=venue,
            route_family=route_family,
            observations_count=observations_count,
            first_block_number=ordered[0].block_number,
            last_block_number=ordered[-1].block_number,
            block_gaps_count=block_gaps_count,
            contiguous_step_pairs=contiguous_step_pairs,
            price_change_count=price_change_count,
            price_change_rate_bps=price_change_rate_bps,
            price_change_rate_exact=price_change_rate_exact,
            liquidity_change_count=liquidity_change_count,
            liquidity_change_rate_bps=liquidity_change_rate_bps,
            liquidity_change_rate_exact=liquidity_change_rate_exact,
            median_abs_price_delta_bps=median_abs_price_delta_bps,
            p95_abs_price_delta_bps=p95_abs_price_delta_bps,
            burn_competition_blocks=burn_competition_blocks,
            burn_competition_rate_bps=burn_competition_rate_bps,
            burn_competition_rate_exact=burn_competition_rate_exact,
            lag_metrics=MappingProxyType(lag_metrics_dict),
            lag1_positive_net_opportunities=lag1_metrics.positive_net_opportunities,
            lag1_survival_net_rate_bps=lag1_metrics.survival_net_rate_bps,
            min_samples=validated_min_samples,
            sufficient_samples=sufficient_samples,
            scheduling_tier=scheduling_tier,
            classification_reason=classification_reason,
        )

    unsigned_body: dict[str, Any] = {
        "schema": LIFECYCLE_MODEL_SCHEMA,
        "lags": list(validated_lags),
        "min_samples": validated_min_samples,
        "total_observations": total_observations,
        "pool_count": len(profiles),
        "tier_counts": {tier: tier_counts[tier] for tier in SCHEDULING_TIERS},
        "pools": {pool_id: profile.to_dict() for pool_id, profile in sorted(profiles.items())},
        **_authority_flags(),
    }
    model_sha256 = sha256_hex(canonical_json(unsigned_body))

    return OpportunityLifecycleModel(
        schema=LIFECYCLE_MODEL_SCHEMA,
        lags=validated_lags,
        min_samples=validated_min_samples,
        total_observations=total_observations,
        pool_count=len(profiles),
        pools=MappingProxyType(profiles),
        tier_counts=MappingProxyType(tier_counts),
        model_sha256=model_sha256,
    )


def verify_lifecycle_model_seal(payload: Mapping[str, Any]) -> bool:
    """Verify schema, zero floats, locked zero-authority flags, and ``model_sha256``."""
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload):
        return False
    if payload.get("schema") != LIFECYCLE_MODEL_SCHEMA:
        return False
    for flag, expected in _authority_flags().items():
        if payload.get(flag) is not expected:
            return False
    digest = payload.get("model_sha256")
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {k: v for k, v in payload.items() if k != "model_sha256"}
    return sha256_hex(canonical_json(body)) == digest


def _extract_lifecycle_survival(
    pool_lifecycle: PoolLifecycleProfile | Mapping[str, Any],
    expected_inclusion_lag_blocks: int,
) -> tuple[bool, int | None]:
    if isinstance(pool_lifecycle, PoolLifecycleProfile):
        lag_entry = pool_lifecycle.lag_metrics.get(expected_inclusion_lag_blocks)
        if lag_entry is None:
            available = sorted(pool_lifecycle.lag_metrics)
            raise ValueError(
                f"expected_inclusion_lag_blocks={expected_inclusion_lag_blocks} not present in "
                f"calibrated lags {available}"
            )
        return pool_lifecycle.sufficient_samples, lag_entry.survival_net_rate_bps

    if not isinstance(pool_lifecycle, Mapping):
        raise TypeError(
            "pool_lifecycle must be a PoolLifecycleProfile or Mapping, "
            f"got {type(pool_lifecycle).__name__}"
        )
    sufficient = _require_strict_bool(
        pool_lifecycle.get("sufficient_samples"), "pool_lifecycle.sufficient_samples"
    )
    raw_lags = pool_lifecycle.get("lag_metrics")
    if not isinstance(raw_lags, Mapping):
        raise ValueError("pool_lifecycle.lag_metrics must be a mapping")

    raw_entry: object = raw_lags.get(expected_inclusion_lag_blocks)
    if raw_entry is None:
        raw_entry = raw_lags.get(str(expected_inclusion_lag_blocks))
    if raw_entry is None:
        raise ValueError(
            f"expected_inclusion_lag_blocks={expected_inclusion_lag_blocks} not present in "
            "pool_lifecycle.lag_metrics"
        )
    if isinstance(raw_entry, LagSurvivalMetrics):
        return sufficient, raw_entry.survival_net_rate_bps
    if not isinstance(raw_entry, Mapping):
        raise ValueError("pool_lifecycle lag entry must be a mapping")
    raw_rate = raw_entry.get("survival_net_rate_bps")
    if raw_rate is None:
        return sufficient, None
    rate = _require_strict_int(
        raw_rate,
        f"pool_lifecycle.lag_metrics[{expected_inclusion_lag_blocks}].survival_net_rate_bps",
        low=0,
        high=BPS_DENOM,
    )
    return sufficient, rate


def apply_lifecycle_to_candidate(
    candidate: RethBurnRouteCandidate,
    pool_lifecycle: PoolLifecycleProfile | Mapping[str, Any],
    expected_inclusion_lag_blocks: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    *,
    allow_uncalibrated: bool = False,
) -> RethBurnRouteCandidate:
    """Return a new ``RethBurnRouteCandidate`` with empirically calibrated win/revert probs."""
    if not isinstance(candidate, RethBurnRouteCandidate):
        raise TypeError(
            f"candidate must be a RethBurnRouteCandidate, got {type(candidate).__name__}"
        )
    lag = _require_strict_int(expected_inclusion_lag_blocks, "expected_inclusion_lag_blocks", low=1)
    revert_share = _require_strict_int(
        revert_share_of_miss_bps, "revert_share_of_miss_bps", low=0, high=BPS_DENOM
    )
    allow_uncal = _require_strict_bool(allow_uncalibrated, "allow_uncalibrated")

    sufficient_samples, survival_net_rate_bps = _extract_lifecycle_survival(pool_lifecycle, lag)

    if survival_net_rate_bps is None or (not sufficient_samples and not allow_uncal):
        calibrated_win_prob_bps = 0
    else:
        calibrated_win_prob_bps = survival_net_rate_bps

    calibrated_revert_prob_bps = ((BPS_DENOM - calibrated_win_prob_bps) * revert_share) // BPS_DENOM

    return RethBurnRouteCandidate(
        route_id=candidate.route_id,
        route_family=candidate.route_family,
        path_tier=candidate.path_tier,
        venue=candidate.venue,
        pool_ids=candidate.pool_ids,
        reth_burn_wei=candidate.reth_burn_wei,
        eth_in_wei=candidate.eth_in_wei,
        gas_used=candidate.gas_used,
        bribe_wei=candidate.bribe_wei,
        extra_cost_wei=candidate.extra_cost_wei,
        opportunity_cost_wei=candidate.opportunity_cost_wei,
        win_prob_bps=calibrated_win_prob_bps,
        revert_prob_bps=calibrated_revert_prob_bps,
        revert_gas_used=candidate.revert_gas_used,
        requires_inventory_reth_wei=candidate.requires_inventory_reth_wei,
    )


__all__ = [
    "BPS_DENOM",
    "DEEP_COMBO_PRICE_CHURN_THRESHOLD_BPS",
    "DEEP_COMBO_SURVIVAL_THRESHOLD_BPS",
    "DEFAULT_LAGS",
    "DEFAULT_MIN_SAMPLES",
    "DEFAULT_REVERT_SHARE_OF_MISS_BPS",
    "FAST_ONLY_PRICE_CHURN_THRESHOLD_BPS",
    "FAST_ONLY_SURVIVAL_THRESHOLD_BPS",
    "LIFECYCLE_MODEL_SCHEMA",
    "LIFECYCLE_ROUTE_FAMILIES",
    "SCHEDULING_TIERS",
    "WAD",
    "LagSurvivalMetrics",
    "LifecycleRouteFamily",
    "OpportunityLifecycleModel",
    "PoolBlockObservation",
    "PoolLifecycleProfile",
    "SchedulingTier",
    "apply_lifecycle_to_candidate",
    "calibrate_pool_lifecycle",
    "verify_lifecycle_model_seal",
]
