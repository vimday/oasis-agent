"""Deterministic, strategy-agnostic statistical estimators for the Research Desk.

Implements three fail-closed estimators used to evaluate whether an observed strategy result
survives multiple testing, selection bias, and clustered dependence:

1. ``paired_cluster_ci`` — paired strategy-vs-baseline difference aggregated at an explicit
   cluster granularity (for example token, day, or regime window) with a deterministic
   cluster-bootstrap confidence interval. Unresolved clusters are never silently dropped:
   any unresolved cluster or unset pre-registered minimum forces ``not_estimable``.
2. ``deflated_sharpe_ratio`` — Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR)
   correcting sample Sharpe for skewness, kurtosis, sample length, and selection bias across
   ``n_trials``. When ``n_trials > 1``, cross-trial Sharpe variance must be supplied from the
   tested trial family rather than invented.
3. ``probability_of_backtest_overfitting`` — Bailey, Borwein, López de Prado & Zhu (2014)
   Combinatorially Symmetric Cross-Validation (CSCV) over an aligned ``M x T`` net-return
   matrix, returning the exact fraction of splits whose in-sample winner falls at or below
   the out-of-sample median (``logit <= 0``).

All serialized outputs use exact integer units (basis points, milli-units, and integer
counts), carry ``execution_eligible: false`` and ``edge_claim: "not_supported"``, and never
authorize execution or promotion.
"""

import itertools
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..models.common import canonical_json, sha256_hex

Record = dict[str, Any]

STATS_INPUT_SCHEMA: Final[Literal["oasis.multiple-testing-stats-input.v1"]] = (
    "oasis.multiple-testing-stats-input.v1"
)
DSR_SCHEMA: Final[Literal["oasis.deflated-sharpe-ratio.v1"]] = "oasis.deflated-sharpe-ratio.v1"
PBO_SCHEMA: Final[Literal["oasis.pbo-cscv.v1"]] = "oasis.pbo-cscv.v1"
CLUSTER_CI_SCHEMA: Final[Literal["oasis.paired-cluster-ci.v1"]] = "oasis.paired-cluster-ci.v1"

STATS_FILE_LIMIT: Final[int] = 1 << 24
MIN_CSCV_PARTITIONS: Final[int] = 4
MAX_CSCV_PARTITIONS: Final[int] = 16
MAX_CSCV_STRATEGIES: Final[int] = 256
MIN_BOOTSTRAP_RESAMPLES: Final[int] = 200
MAX_BOOTSTRAP_RESAMPLES: Final[int] = 20_000
_EULER_MASCHERONI: Final[float] = 0.5772156649015329
_INV_SQRT_2PI: Final[float] = 1.0 / math.sqrt(2.0 * math.pi)
_MASK64: Final[int] = (1 << 64) - 1

type BpsValue = Annotated[int, Field(ge=-100_000_000, le=100_000_000)]
type MilliValue = Annotated[int, Field(ge=-1_000_000, le=1_000_000)]
type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type ClusterId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")]


class StatisticsRefused(Exception):
    """A statistical input document or parameter is malformed; ``category`` is fixed."""

    def __init__(self, category: str) -> None:
        super().__init__(f"research statistics refused: {category}")
        self.category = category


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class PairedClusterObservation(_Strict):
    """One paired strategy-vs-baseline outcome belonging to an explicit dependence cluster."""

    cluster_id: ClusterId
    strategy_bps: BpsValue
    baseline_bps: BpsValue
    unresolved: bool = False


class StatsEvidenceInput(_Strict):
    """Strict, float-free statistical evidence input for the multiple-testing gate."""

    schema_: Literal["oasis.multiple-testing-stats-input.v1"] = Field(alias="schema")
    execution_eligible: Literal[False]
    n_trials: Annotated[int, Field(ge=1, le=1_000_000)]
    returns_bps: list[BpsValue]
    trial_sharpes_milli: list[MilliValue] | None = None
    min_observations: Annotated[int, Field(ge=4, le=100_000)] = 30
    benchmark_sharpe_milli: MilliValue = 0
    strategy_matrix_bps: list[list[BpsValue]]
    cscv_partitions: Annotated[int, Field(ge=MIN_CSCV_PARTITIONS, le=MAX_CSCV_PARTITIONS)] = 8
    paired_clusters: list[PairedClusterObservation] | None = None
    min_clusters: Annotated[int, Field(ge=2, le=100_000)] | None = None
    confidence_bps: Annotated[int, Field(gt=5_000, lt=10_000)] = 9_500
    bootstrap_resamples: Annotated[
        int, Field(ge=MIN_BOOTSTRAP_RESAMPLES, le=MAX_BOOTSTRAP_RESAMPLES)
    ] = 2_000
    bootstrap_seed: Annotated[int, Field(ge=0, lt=1 << 63)] = 0
    ledger_head_sha256: Digest | None = None


class _DuplicateKey(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise _DuplicateKey
    return out


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def _norm_ppf(p: float) -> float:
    """Inverse standard normal CDF via Acklam's rational approximation + 1 Halley step."""
    if not (0.0 < p < 1.0):
        raise ValueError("p must lie strictly inside (0, 1)")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    # One Halley refinement step brings precision close to IEEE-754 machine epsilon.
    err = _norm_cdf(x) - p
    pdf = _norm_pdf(x)
    if pdf > 0.0:
        u = err / pdf
        x -= u / (1.0 + 0.5 * x * u)
    return x


def _splitmix64_next(state: int) -> tuple[int, int]:
    state = (state + 0x9E3779B97F4A7C15) & _MASK64
    z = state
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return state, (z ^ (z >> 31)) & _MASK64


def _uniform_index(state: int, bound: int) -> tuple[int, int]:
    limit = (1 << 64) - ((1 << 64) % bound)
    while True:
        state, draw = _splitmix64_next(state)
        if draw < limit:
            return state, draw % bound


def _median_float(values: Sequence[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def validate_stats_input(data: object) -> StatsEvidenceInput:
    """Validate an untrusted statistical evidence payload strictly without floats."""
    try:
        return StatsEvidenceInput.model_validate(data)
    except ValidationError:
        raise StatisticsRefused("stats_input_malformed") from None


def stats_input_digest(stats_input: StatsEvidenceInput) -> str:
    """Canonical SHA-256 digest of a validated statistical evidence input."""
    return sha256_hex(canonical_json(stats_input.model_dump(mode="json", by_alias=True)))


def read_stats_input(path: Path) -> StatsEvidenceInput:
    """Read and strictly validate a JSON statistical evidence file from disk."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(STATS_FILE_LIMIT + 1)
    except OSError as exc:
        raise StatisticsRefused("stats_input_unreadable") from exc
    if len(raw) > STATS_FILE_LIMIT:
        raise StatisticsRefused("stats_input_too_large")
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except _DuplicateKey:
        raise StatisticsRefused("stats_input_duplicate_key") from None
    except RecursionError:
        raise StatisticsRefused("stats_input_too_deep") from None
    except ValueError as exc:
        raise StatisticsRefused("stats_input_not_json") from exc
    if not isinstance(parsed, Mapping):
        raise StatisticsRefused("stats_input_not_object")
    return validate_stats_input(parsed)


def paired_cluster_ci(
    observations: Sequence[PairedClusterObservation | Mapping[str, Any]],
    *,
    min_clusters: int | None,
    confidence_bps: int = 9_500,
    bootstrap_resamples: int = 2_000,
    seed: int = 0,
) -> Record:
    """Compute a deterministic paired cluster-bootstrap CI over explicit dependence clusters.

    Observations are grouped by ``cluster_id`` so correlated samples inside the same token,
    day, or regime window never inflate the effective sample size. Any unresolved cluster or
    unset ``min_clusters`` (``OWNER DECISION``) fails closed with ``not_estimable``.
    """
    if min_clusters is not None and (not _is_strict_int(min_clusters) or min_clusters < 2):
        raise StatisticsRefused("min_clusters_invalid")
    if not _is_strict_int(confidence_bps) or not (5_000 < confidence_bps < 10_000):
        raise StatisticsRefused("confidence_bps_invalid")
    if not _is_strict_int(bootstrap_resamples) or not (
        MIN_BOOTSTRAP_RESAMPLES <= bootstrap_resamples <= MAX_BOOTSTRAP_RESAMPLES
    ):
        raise StatisticsRefused("bootstrap_resamples_invalid")
    if not _is_strict_int(seed) or seed < 0 or seed >= (1 << 63):
        raise StatisticsRefused("bootstrap_seed_invalid")

    parsed: list[PairedClusterObservation] = []
    for item in observations:
        if isinstance(item, PairedClusterObservation):
            parsed.append(item)
        else:
            try:
                parsed.append(PairedClusterObservation.model_validate(item))
            except ValidationError:
                raise StatisticsRefused("cluster_observation_malformed") from None

    grouped: dict[str, list[PairedClusterObservation]] = {}
    for obs in parsed:
        grouped.setdefault(obs.cluster_id, []).append(obs)

    cluster_diffs: list[float] = []
    unresolved_clusters = 0
    for cluster_id in sorted(grouped):
        members = grouped[cluster_id]
        if any(member.unresolved for member in members):
            unresolved_clusters += 1
            continue
        diff_sum = sum(member.strategy_bps - member.baseline_bps for member in members)
        cluster_diffs.append(diff_sum / len(members))

    clusters_total = len(grouped)
    resolved_clusters = len(cluster_diffs)
    reasons: list[str] = []
    if min_clusters is None:
        reasons.append("preregistered_min_clusters_unset")
    if unresolved_clusters > 0:
        reasons.append("unresolved_clusters_present")
    if resolved_clusters < 2:
        reasons.append("insufficient_resolved_clusters")
    elif min_clusters is not None and resolved_clusters < min_clusters:
        reasons.append("clusters_below_preregistered_minimum")

    base: Record = {
        "schema": CLUSTER_CI_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "observations_total": len(parsed),
        "clusters_total": clusters_total,
        "resolved_clusters": resolved_clusters,
        "unresolved_clusters": unresolved_clusters,
        "preregistered_min_clusters": min_clusters,
        "preregistered_min_clusters_status": (
            "owner_decision_unset" if min_clusters is None else "caller_supplied"
        ),
        "confidence_bps": confidence_bps,
        "bootstrap_resamples": bootstrap_resamples,
        "bootstrap_seed": seed,
    }
    if reasons:
        return {
            **base,
            "status": "not_estimable",
            "reasons": reasons,
            "effective_clusters": resolved_clusters,
            "mean_diff_bps": None,
            "cluster_se_bps": None,
            "ci_low_bps": None,
            "ci_high_bps": None,
            "t_stat_milli": None,
        }

    mean_diff = sum(cluster_diffs) / resolved_clusters
    var_c = sum((d - mean_diff) ** 2 for d in cluster_diffs) / (resolved_clusters - 1)
    se = math.sqrt(var_c / resolved_clusters)
    t_stat_milli: int | None = None
    if se > 0.0:
        t_stat_milli = round((mean_diff / se) * 1_000.0)

    state = seed & _MASK64
    boot_means: list[float] = []
    for _ in range(bootstrap_resamples):
        acc = 0.0
        for _ in range(resolved_clusters):
            state, idx = _uniform_index(state, resolved_clusters)
            acc += cluster_diffs[idx]
        boot_means.append(acc / resolved_clusters)
    boot_means.sort()
    alpha = (10_000 - confidence_bps) / 10_000.0
    low_idx = max(0, math.floor((alpha / 2.0) * (bootstrap_resamples - 1)))
    high_idx = min(
        bootstrap_resamples - 1, math.ceil((1.0 - alpha / 2.0) * (bootstrap_resamples - 1))
    )

    return {
        **base,
        "status": "estimated",
        "reasons": [],
        "effective_clusters": resolved_clusters,
        "mean_diff_bps": round(mean_diff),
        "cluster_se_bps": round(se),
        "ci_low_bps": math.floor(boot_means[low_idx]),
        "ci_high_bps": math.ceil(boot_means[high_idx]),
        "t_stat_milli": t_stat_milli,
    }


def deflated_sharpe_ratio(
    returns_bps: Sequence[int],
    *,
    n_trials: int,
    trial_sharpes_milli: Sequence[int] | None = None,
    min_observations: int = 30,
    benchmark_sharpe_milli: int = 0,
) -> Record:
    """Compute the Bailey & López de Prado (2014) Deflated Sharpe Ratio in integer bps."""
    if not _is_strict_int(n_trials) or n_trials < 1 or n_trials > 1_000_000:
        raise StatisticsRefused("n_trials_invalid")
    if not _is_strict_int(min_observations) or min_observations < 4:
        raise StatisticsRefused("min_observations_invalid")
    if not _is_strict_int(benchmark_sharpe_milli):
        raise StatisticsRefused("benchmark_sharpe_invalid")
    if not all(_is_strict_int(v) for v in returns_bps):
        raise StatisticsRefused("returns_bps_not_integer")
    if trial_sharpes_milli is not None and not all(_is_strict_int(v) for v in trial_sharpes_milli):
        raise StatisticsRefused("trial_sharpes_not_integer")

    n_obs = len(returns_bps)
    reasons: list[str] = []
    if n_obs < min_observations:
        reasons.append("insufficient_observations")
    if trial_sharpes_milli is not None and len(trial_sharpes_milli) > n_trials:
        reasons.append("trial_sharpes_exceed_n_trials")

    sr_star = benchmark_sharpe_milli / 1_000.0
    if n_trials > 1:
        if trial_sharpes_milli is None or len(trial_sharpes_milli) < 2:
            reasons.append("trial_sharpe_variance_unavailable")
        else:
            sharpes = [v / 1_000.0 for v in trial_sharpes_milli]
            mean_sr = sum(sharpes) / len(sharpes)
            var_sr = sum((s - mean_sr) ** 2 for s in sharpes) / (len(sharpes) - 1)
            if var_sr <= 0.0:
                reasons.append("zero_trial_sharpe_variance")
            else:
                z1 = _norm_ppf(1.0 - 1.0 / n_trials)
                z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
                expected_max_sr = math.sqrt(var_sr) * (
                    (1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2
                )
                sr_star = max(sr_star, expected_max_sr)

    base: Record = {
        "schema": DSR_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "observations": n_obs,
        "min_observations": min_observations,
        "n_trials": n_trials,
    }
    if reasons:
        return {
            **base,
            "status": "not_estimable",
            "reasons": reasons,
            "sample_sharpe_milli": None,
            "benchmark_sharpe_milli": None,
            "skewness_milli": None,
            "kurtosis_milli": None,
            "z_score_milli": None,
            "dsr_bps": None,
        }

    mean_r = sum(returns_bps) / n_obs
    centered = [r - mean_r for r in returns_bps]
    sum_sq = sum(c * c for c in centered)
    if sum_sq <= 0.0:
        return {
            **base,
            "status": "not_estimable",
            "reasons": ["zero_return_variance"],
            "sample_sharpe_milli": None,
            "benchmark_sharpe_milli": round(sr_star * 1_000.0),
            "skewness_milli": None,
            "kurtosis_milli": None,
            "z_score_milli": None,
            "dsr_bps": None,
        }

    sample_std = math.sqrt(sum_sq / (n_obs - 1))
    pop_std = math.sqrt(sum_sq / n_obs)
    sample_sr = mean_r / sample_std
    m3 = sum(c**3 for c in centered) / n_obs
    m4 = sum(c**4 for c in centered) / n_obs
    skew = m3 / (pop_std**3)
    kurt = m4 / (pop_std**4)

    variance_factor = 1.0 - skew * sample_sr + ((kurt - 1.0) / 4.0) * (sample_sr**2)
    if not math.isfinite(variance_factor) or variance_factor <= 0.0:
        return {
            **base,
            "status": "not_estimable",
            "reasons": ["non_positive_sharpe_variance_factor"],
            "sample_sharpe_milli": round(sample_sr * 1_000.0),
            "benchmark_sharpe_milli": round(sr_star * 1_000.0),
            "skewness_milli": round(skew * 1_000.0),
            "kurtosis_milli": round(kurt * 1_000.0),
            "z_score_milli": None,
            "dsr_bps": None,
        }

    z_score = ((sample_sr - sr_star) * math.sqrt(n_obs - 1)) / math.sqrt(variance_factor)
    dsr_prob = _norm_cdf(z_score)
    dsr_bps = max(0, min(10_000, round(dsr_prob * 10_000.0)))
    return {
        **base,
        "status": "estimated",
        "reasons": [],
        "sample_sharpe_milli": round(sample_sr * 1_000.0),
        "benchmark_sharpe_milli": round(sr_star * 1_000.0),
        "skewness_milli": round(skew * 1_000.0),
        "kurtosis_milli": round(kurt * 1_000.0),
        "z_score_milli": round(z_score * 1_000.0),
        "dsr_bps": dsr_bps,
    }


def _sharpe_from_sums(total: int, total_sq: int, count: int) -> float | None:
    """Sample Sharpe from exact integer sum and sum-of-squares; None if degenerate."""
    mean = total / count
    numerator = total_sq - (total * total) / count
    if numerator <= 0.0:
        return 0.0 if total == 0 else None
    std = math.sqrt(numerator / (count - 1))
    return mean / std


def probability_of_backtest_overfitting(
    strategy_matrix_bps: Sequence[Sequence[int]],
    *,
    partitions: int = 8,
) -> Record:
    """Compute exact CSCV Probability of Backtest Overfitting (Bailey et al. 2014).

    Uses precomputed per-partition integer sufficient statistics (sum and sum of squares) so
    every combinatorial split ``C(S, S/2)`` is evaluated exactly and deterministically.
    """
    if not _is_strict_int(partitions):
        raise StatisticsRefused("cscv_partitions_invalid")
    for row in strategy_matrix_bps:
        if not all(_is_strict_int(v) for v in row):
            raise StatisticsRefused("strategy_matrix_not_integer")

    n_strategies = len(strategy_matrix_bps)
    lengths = {len(row) for row in strategy_matrix_bps}
    n_periods = next(iter(lengths), 0) if len(lengths) == 1 else 0

    reasons: list[str] = []
    if n_strategies < 2:
        reasons.append("insufficient_strategies")
    elif n_strategies > MAX_CSCV_STRATEGIES:
        reasons.append("strategy_count_exceeds_limit")
    if len(lengths) > 1:
        reasons.append("strategy_matrix_ragged")
    if partitions < MIN_CSCV_PARTITIONS or partitions > MAX_CSCV_PARTITIONS or partitions % 2 != 0:
        reasons.append("cscv_partitions_must_be_even_in_4_to_16")
    elif n_periods < partitions * 2:
        reasons.append("insufficient_periods_for_partitions")
    elif n_periods % partitions != 0:
        reasons.append("periods_not_divisible_by_partitions")

    base: Record = {
        "schema": PBO_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "strategies": n_strategies,
        "periods": n_periods,
        "partitions": partitions,
    }
    if reasons:
        return {
            **base,
            "status": "not_estimable",
            "reasons": reasons,
            "total_splits": 0,
            "overfit_splits": None,
            "pbo_bps": None,
            "median_oos_rank_bps": None,
            "median_logit_milli": None,
        }

    block_len = n_periods // partitions
    half = partitions // 2
    half_count = half * block_len

    block_sums: list[list[int]] = []
    block_sq_sums: list[list[int]] = []
    total_sums: list[int] = []
    total_sq_sums: list[int] = []
    for row in strategy_matrix_bps:
        b_sums: list[int] = []
        b_sqs: list[int] = []
        for idx in range(partitions):
            chunk = row[idx * block_len : (idx + 1) * block_len]
            b_sums.append(sum(chunk))
            b_sqs.append(sum(v * v for v in chunk))
        block_sums.append(b_sums)
        block_sq_sums.append(b_sqs)
        total_sums.append(sum(b_sums))
        total_sq_sums.append(sum(b_sqs))

    omegas: list[float] = []
    logits: list[float] = []
    overfit_splits = 0
    total_splits = 0

    for is_indices in itertools.combinations(range(partitions), half):
        total_splits += 1
        is_scores: list[float] = []
        oos_scores: list[float] = []
        for strat in range(n_strategies):
            s_is = sum(block_sums[strat][b] for b in is_indices)
            q_is = sum(block_sq_sums[strat][b] for b in is_indices)
            s_oos = total_sums[strat] - s_is
            q_oos = total_sq_sums[strat] - q_is
            sr_is = _sharpe_from_sums(s_is, q_is, half_count)
            sr_oos = _sharpe_from_sums(s_oos, q_oos, half_count)
            if sr_is is None or sr_oos is None:
                return {
                    **base,
                    "status": "not_estimable",
                    "reasons": ["degenerate_zero_variance_partition"],
                    "total_splits": 0,
                    "overfit_splits": None,
                    "pbo_bps": None,
                    "median_oos_rank_bps": None,
                    "median_logit_milli": None,
                }
            is_scores.append(sr_is)
            oos_scores.append(sr_oos)

        # Deterministic tie-break: smallest strategy index wins if two IS Sharpes tie exactly.
        winner = max(range(n_strategies), key=lambda idx: (is_scores[idx], -idx))
        winner_oos = oos_scores[winner]
        less = sum(1 for val in oos_scores if val < winner_oos)
        equal = sum(1 for val in oos_scores if val == winner_oos)
        midrank = less + (equal + 1) / 2.0
        omega = midrank / (n_strategies + 1)
        logit = math.log(omega / (1.0 - omega))
        omegas.append(omega)
        logits.append(logit)
        if logit <= 0.0:
            overfit_splits += 1

    pbo_bps = max(0, min(10_000, round((overfit_splits / total_splits) * 10_000.0)))
    return {
        **base,
        "status": "estimated",
        "reasons": [],
        "total_splits": total_splits,
        "overfit_splits": overfit_splits,
        "pbo_bps": pbo_bps,
        "median_oos_rank_bps": round(_median_float(omegas) * 10_000.0),
        "median_logit_milli": round(_median_float(logits) * 1_000.0),
    }
