"""Integer-only opportunity lifecycle modeling, survival curves, and route tiering."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from .bridge import require_int

PPM_SCALE: Final[int] = 1_000_000
DEFAULT_LATENCY_BUCKETS_MS: Final[tuple[int, ...]] = (0, 30, 50, 80, 100, 150, 200, 300)
_BASE_WETH_ADDRESS: Final[str] = "0x4200000000000000000000000000000000000006"
_BASE_USDC_ADDRESS: Final[str] = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"


class PoolLifecycleClass(StrEnum):
    HIGH_FREQ_CORE = "HIGH_FREQ_CORE"
    MEDIUM_FREQ_PAIR = "MEDIUM_FREQ_PAIR"
    LOW_FREQ_LONGTAIL = "LOW_FREQ_LONGTAIL"
    UNKNOWN = "UNKNOWN"


class SchedulingTier(StrEnum):
    FAST_PATH_ONLY = "FAST_PATH_ONLY"
    BOUNDED_COMBO = "BOUNDED_COMBO"
    DEEP_COMBO = "DEEP_COMBO"
    HOLD_NOT_ESTIMABLE = "HOLD_NOT_ESTIMABLE"


_TIER_PRIORITY: Final[dict[SchedulingTier, int]] = {
    SchedulingTier.HOLD_NOT_ESTIMABLE: 3,
    SchedulingTier.FAST_PATH_ONLY: 2,
    SchedulingTier.BOUNDED_COMBO: 1,
    SchedulingTier.DEEP_COMBO: 0,
}


def _check_int(value: object, name: str, *, non_negative: bool = False) -> int:
    return require_int(value, name, non_negative=non_negative)  # type: ignore[arg-type]


def _check_ppm(value: object, name: str) -> int:
    checked = _check_int(value, name, non_negative=True)
    if checked > PPM_SCALE:
        raise ValueError(f"{name} must be in 0..{PPM_SCALE}")
    return checked


def _check_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _parse_int_field(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value.strip(), 10)
    raise ValueError(f"{name} must be an integer or base-10 string")


def _integer_median(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


@dataclass(frozen=True, slots=True)
class PoolActivityProfile:
    """Observed block activity and survival statistics for a single liquidity pool."""

    pool_id: str
    blocks_observed: int
    active_blocks: int
    swap_events: int
    opportunity_count: int
    child_survivals: int
    child_observations: int

    def __post_init__(self) -> None:
        if not isinstance(self.pool_id, str) or not self.pool_id.strip():
            raise ValueError("pool_id must be a non-empty string")
        object.__setattr__(self, "pool_id", self.pool_id.strip().lower())
        blocks = _check_int(self.blocks_observed, "blocks_observed", non_negative=True)
        active = _check_int(self.active_blocks, "active_blocks", non_negative=True)
        _check_int(self.swap_events, "swap_events", non_negative=True)
        _check_int(self.opportunity_count, "opportunity_count", non_negative=True)
        survivals = _check_int(self.child_survivals, "child_survivals", non_negative=True)
        obs = _check_int(self.child_observations, "child_observations", non_negative=True)
        if active > blocks:
            raise ValueError("active_blocks cannot exceed blocks_observed")
        if survivals > obs:
            raise ValueError("child_survivals cannot exceed child_observations")

    @property
    def churn_rate_ppm(self) -> int | None:
        if self.blocks_observed == 0:
            return None
        return (self.active_blocks * PPM_SCALE) // self.blocks_observed

    @property
    def survival_rate_ppm(self) -> int | None:
        if self.child_observations == 0:
            return None
        return (self.child_survivals * PPM_SCALE) // self.child_observations


@dataclass(frozen=True, slots=True)
class OpportunitySurvivalSample:
    """Single empirical observation of whether an opportunity survived to a target latency/block."""

    opportunity_id: str
    pool_ids: tuple[str, ...]
    hop_count: int
    detection_latency_ms: int
    survived_at_child: bool
    block_offset: int = 1
    censored: bool = False
    anchor_token: str = ""
    height: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.opportunity_id, str) or not self.opportunity_id.strip():
            raise ValueError("opportunity_id must be a non-empty string")
        if not self.pool_ids or any(not isinstance(p, str) or not p.strip() for p in self.pool_ids):
            raise ValueError("pool_ids must be a non-empty tuple of non-empty strings")
        object.__setattr__(self, "pool_ids", tuple(p.strip().lower() for p in self.pool_ids))
        hops = _check_int(self.hop_count, "hop_count", non_negative=True)
        if hops <= 0:
            raise ValueError("hop_count must be positive")
        _check_int(self.detection_latency_ms, "detection_latency_ms", non_negative=True)
        _check_bool(self.survived_at_child, "survived_at_child")
        _check_int(self.block_offset, "block_offset", non_negative=True)
        _check_bool(self.censored, "censored")
        _check_int(self.height, "height", non_negative=True)
        if not isinstance(self.anchor_token, str):
            raise TypeError("anchor_token must be a string")


@dataclass(frozen=True, slots=True)
class SurvivalPoint:
    """Exact integer survival summary at a latency or block-offset threshold."""

    threshold_ms: int
    at_risk: int
    events: int
    censored: int
    survival_ppm: int | None

    def __post_init__(self) -> None:
        _check_int(self.threshold_ms, "threshold_ms", non_negative=True)
        at_risk = _check_int(self.at_risk, "at_risk", non_negative=True)
        events = _check_int(self.events, "events", non_negative=True)
        censored = _check_int(self.censored, "censored", non_negative=True)
        if events + censored > at_risk:
            raise ValueError("events + censored cannot exceed at_risk")
        if self.survival_ppm is not None:
            _check_ppm(self.survival_ppm, "survival_ppm")


@dataclass(frozen=True, slots=True)
class LifecycleThresholds:
    """Conservative integer thresholds governing pool classification and scheduling tier."""

    min_blocks_for_classification: int = 100
    min_observations_for_survival: int = 5
    high_freq_churn_ppm: int = 50_000
    medium_freq_churn_ppm: int = 5_000
    fast_path_survival_ppm: int = 200_000
    deep_combo_survival_ppm: int = 500_000

    def __post_init__(self) -> None:
        _check_int(
            self.min_blocks_for_classification, "min_blocks_for_classification", non_negative=True
        )
        _check_int(
            self.min_observations_for_survival, "min_observations_for_survival", non_negative=True
        )
        high = _check_ppm(self.high_freq_churn_ppm, "high_freq_churn_ppm")
        med = _check_ppm(self.medium_freq_churn_ppm, "medium_freq_churn_ppm")
        if med > high:
            raise ValueError("medium_freq_churn_ppm cannot exceed high_freq_churn_ppm")
        fast_s = _check_ppm(self.fast_path_survival_ppm, "fast_path_survival_ppm")
        deep_s = _check_ppm(self.deep_combo_survival_ppm, "deep_combo_survival_ppm")
        if fast_s > deep_s:
            raise ValueError("fast_path_survival_ppm cannot exceed deep_combo_survival_ppm")


@dataclass(frozen=True, slots=True)
class ExpectedValueBreakdown:
    """Exact integer EV decomposition in USD_MICROS with explicit estimability flag."""

    ev_usd_micros: int | None
    p_win_ppm: int | None
    p_revert_ppm: int | None
    win_net_usd_micros: int | None
    revert_cost_usd_micros: int | None
    opportunity_cost_usd_micros: int
    estimable: bool
    reason: str


class OpportunityLifecycleModel:
    """Builds empirical/Kaplan-Meier survival curves, pool classifications, and integer EV."""

    def __init__(
        self,
        thresholds: LifecycleThresholds | None = None,
        profiles: Sequence[PoolActivityProfile] = (),
        *,
        unknown_pool_tier: SchedulingTier = SchedulingTier.HOLD_NOT_ESTIMABLE,
    ) -> None:
        self._thresholds = thresholds if thresholds is not None else LifecycleThresholds()
        self._unknown_pool_tier = unknown_pool_tier
        self._profiles: dict[str, PoolActivityProfile] = {}
        for profile in profiles:
            self.register_profile(profile)

    @property
    def thresholds(self) -> LifecycleThresholds:
        return self._thresholds

    def register_profile(self, profile: PoolActivityProfile) -> None:
        if not isinstance(profile, PoolActivityProfile):
            raise TypeError("profile must be a PoolActivityProfile")
        self._profiles[profile.pool_id] = profile

    def classify_pool(
        self, profile: PoolActivityProfile
    ) -> tuple[PoolLifecycleClass, SchedulingTier]:
        if profile.blocks_observed < self._thresholds.min_blocks_for_classification:
            return PoolLifecycleClass.UNKNOWN, SchedulingTier.HOLD_NOT_ESTIMABLE
        churn = profile.churn_rate_ppm
        if churn is None:
            return PoolLifecycleClass.UNKNOWN, SchedulingTier.HOLD_NOT_ESTIMABLE

        survival = profile.survival_rate_ppm
        has_survival_evidence = (
            survival is not None
            and profile.child_observations >= self._thresholds.min_observations_for_survival
        )

        if churn >= self._thresholds.high_freq_churn_ppm:
            return PoolLifecycleClass.HIGH_FREQ_CORE, SchedulingTier.FAST_PATH_ONLY
        if churn >= self._thresholds.medium_freq_churn_ppm:
            tier = (
                SchedulingTier.FAST_PATH_ONLY
                if has_survival_evidence
                and survival is not None
                and survival <= self._thresholds.fast_path_survival_ppm
                else SchedulingTier.BOUNDED_COMBO
            )
            return PoolLifecycleClass.MEDIUM_FREQ_PAIR, tier

        if (
            has_survival_evidence
            and survival is not None
            and survival <= self._thresholds.fast_path_survival_ppm
        ):
            tier = SchedulingTier.FAST_PATH_ONLY
        elif (
            has_survival_evidence
            and survival is not None
            and survival >= self._thresholds.deep_combo_survival_ppm
        ):
            tier = SchedulingTier.DEEP_COMBO
        else:
            tier = SchedulingTier.BOUNDED_COMBO
        return PoolLifecycleClass.LOW_FREQ_LONGTAIL, tier

    def route_scheduling_tier(self, pool_ids: Sequence[str]) -> SchedulingTier:
        if not pool_ids:
            return SchedulingTier.HOLD_NOT_ESTIMABLE
        worst = SchedulingTier.DEEP_COMBO
        for raw_pool_id in pool_ids:
            if not isinstance(raw_pool_id, str) or not raw_pool_id.strip():
                return SchedulingTier.HOLD_NOT_ESTIMABLE
            profile = self._profiles.get(raw_pool_id.strip().lower())
            if profile is None:
                candidate_tier = self._unknown_pool_tier
            else:
                _, candidate_tier = self.classify_pool(profile)
            if _TIER_PRIORITY[candidate_tier] > _TIER_PRIORITY[worst]:
                worst = candidate_tier
        return worst

    @staticmethod
    def build_survival_curve(
        samples: Sequence[OpportunitySurvivalSample],
        latency_buckets_ms: Sequence[int] = DEFAULT_LATENCY_BUCKETS_MS,
    ) -> tuple[SurvivalPoint, ...]:
        """Compute empirical survival curve across latency budgets using exact integer ppm."""
        buckets = sorted(
            {_check_int(b, "bucket_ms", non_negative=True) for b in latency_buckets_ms}
        )
        if not buckets:
            raise ValueError("latency_buckets_ms must be non-empty")
        points: list[SurvivalPoint] = []
        for threshold_ms in buckets:
            cohort = [s for s in samples if s.detection_latency_ms <= threshold_ms]
            at_risk = len(cohort)
            censored = sum(1 for s in cohort if s.censored)
            uncensored = [s for s in cohort if not s.censored]
            events = sum(1 for s in uncensored if not s.survived_at_child)
            survived = sum(1 for s in uncensored if s.survived_at_child)
            survival_ppm = (survived * PPM_SCALE) // len(uncensored) if uncensored else None
            points.append(
                SurvivalPoint(
                    threshold_ms=threshold_ms,
                    at_risk=at_risk,
                    events=events,
                    censored=censored,
                    survival_ppm=survival_ppm,
                )
            )
        return tuple(points)

    @staticmethod
    def build_kaplan_meier_curve(
        samples: Sequence[OpportunitySurvivalSample],
        latency_buckets_ms: Sequence[int] = DEFAULT_LATENCY_BUCKETS_MS,
    ) -> tuple[SurvivalPoint, ...]:
        """Compute right-censored Kaplan-Meier survival curve over latency buckets in integer ppm.

        A sample with `survived_at_child=False` and `censored=False` is treated as an event
        (captured/decayed) at `detection_latency_ms`. A censored or surviving sample contributes
        to the risk set up through its observed `detection_latency_ms` and is right-censored there.
        """
        buckets = sorted(
            {_check_int(b, "bucket_ms", non_negative=True) for b in latency_buckets_ms}
        )
        if not buckets:
            raise ValueError("latency_buckets_ms must be non-empty")

        km_ppm = PPM_SCALE
        prev_upper = -1
        points: list[SurvivalPoint] = []
        for threshold_ms in buckets:
            at_risk = sum(1 for s in samples if s.detection_latency_ms > prev_upper)
            in_bucket = [s for s in samples if prev_upper < s.detection_latency_ms <= threshold_ms]
            events = sum(1 for s in in_bucket if not s.censored and not s.survived_at_child)
            censored = sum(1 for s in in_bucket if s.censored or s.survived_at_child)
            if at_risk == 0:
                survival_ppm: int | None = None
            else:
                km_ppm = (km_ppm * (at_risk - events)) // at_risk
                survival_ppm = km_ppm
            points.append(
                SurvivalPoint(
                    threshold_ms=threshold_ms,
                    at_risk=at_risk,
                    events=events,
                    censored=censored,
                    survival_ppm=survival_ppm,
                )
            )
            prev_upper = threshold_ms
        return tuple(points)

    @staticmethod
    def build_block_offset_survival(
        samples: Sequence[OpportunitySurvivalSample],
    ) -> dict[int, SurvivalPoint]:
        """Group survival counts by integer block offset (e.g. 0=H, 1=H+1)."""
        grouped: dict[int, list[OpportunitySurvivalSample]] = {}
        for sample in samples:
            grouped.setdefault(sample.block_offset, []).append(sample)
        result: dict[int, SurvivalPoint] = {}
        for offset in sorted(grouped):
            cohort = grouped[offset]
            at_risk = len(cohort)
            censored = sum(1 for s in cohort if s.censored)
            uncensored = [s for s in cohort if not s.censored]
            events = sum(1 for s in uncensored if not s.survived_at_child)
            survived = sum(1 for s in uncensored if s.survived_at_child)
            survival_ppm = (survived * PPM_SCALE) // len(uncensored) if uncensored else None
            result[offset] = SurvivalPoint(
                threshold_ms=offset,
                at_risk=at_risk,
                events=events,
                censored=censored,
                survival_ppm=survival_ppm,
            )
        return result

    @staticmethod
    def compute_expected_value(
        *,
        p_win_ppm: int | None,
        p_revert_ppm: int | None,
        win_net_usd_micros: int | None,
        revert_cost_usd_micros: int | None,
        opportunity_cost_usd_micros: int = 0,
    ) -> ExpectedValueBreakdown:
        """Compute conservative exact integer EV in USD_MICROS; fail closed when unestimable."""
        opp_cost = _check_int(
            opportunity_cost_usd_micros, "opportunity_cost_usd_micros", non_negative=True
        )
        if (
            p_win_ppm is None
            or p_revert_ppm is None
            or win_net_usd_micros is None
            or revert_cost_usd_micros is None
        ):
            return ExpectedValueBreakdown(
                ev_usd_micros=None,
                p_win_ppm=p_win_ppm,
                p_revert_ppm=p_revert_ppm,
                win_net_usd_micros=win_net_usd_micros,
                revert_cost_usd_micros=revert_cost_usd_micros,
                opportunity_cost_usd_micros=opp_cost,
                estimable=False,
                reason="missing_required_ev_input",
            )
        try:
            checked_p_win = _check_ppm(p_win_ppm, "p_win_ppm")
            checked_p_revert = _check_ppm(p_revert_ppm, "p_revert_ppm")
            checked_win_net = _check_int(win_net_usd_micros, "win_net_usd_micros")
            checked_revert_cost = _check_int(
                revert_cost_usd_micros, "revert_cost_usd_micros", non_negative=True
            )
        except (TypeError, ValueError) as exc:
            return ExpectedValueBreakdown(
                ev_usd_micros=None,
                p_win_ppm=None,
                p_revert_ppm=None,
                win_net_usd_micros=None,
                revert_cost_usd_micros=None,
                opportunity_cost_usd_micros=opp_cost,
                estimable=False,
                reason=str(exc),
            )
        if checked_p_win + checked_p_revert > PPM_SCALE:
            return ExpectedValueBreakdown(
                ev_usd_micros=None,
                p_win_ppm=checked_p_win,
                p_revert_ppm=checked_p_revert,
                win_net_usd_micros=checked_win_net,
                revert_cost_usd_micros=checked_revert_cost,
                opportunity_cost_usd_micros=opp_cost,
                estimable=False,
                reason="probability_sum_exceeds_ppm_scale",
            )

        expected_win = (checked_p_win * checked_win_net) // PPM_SCALE
        expected_revert_cost = (checked_p_revert * checked_revert_cost + PPM_SCALE - 1) // PPM_SCALE
        ev = expected_win - expected_revert_cost - opp_cost
        return ExpectedValueBreakdown(
            ev_usd_micros=ev,
            p_win_ppm=checked_p_win,
            p_revert_ppm=checked_p_revert,
            win_net_usd_micros=checked_win_net,
            revert_cost_usd_micros=checked_revert_cost,
            opportunity_cost_usd_micros=opp_cost,
            estimable=True,
            reason="ok",
        )


def _serialize_survival_point(point: SurvivalPoint) -> dict[str, object]:
    return {
        "threshold_ms": point.threshold_ms,
        "at_risk": point.at_risk,
        "events": point.events,
        "censored": point.censored,
        "survival_ppm": point.survival_ppm,
    }


def _to_usd_micros_floor(raw_amount: int, anchor: str, eth_price_micro_usdc: int) -> int:
    norm = anchor.strip().lower()
    if norm == "usdc" or norm == _BASE_USDC_ADDRESS:
        return raw_amount
    if norm == "weth" or norm == _BASE_WETH_ADDRESS:
        return (raw_amount * eth_price_micro_usdc) // 10**18
    raise ValueError(f"unsupported anchor token: {anchor!r}")


def _wei_to_usd_micros_ceil(wei_amount: int, eth_price_micro_usdc: int) -> int:
    if wei_amount < 0:
        raise ValueError("wei_amount must be non-negative")
    return (wei_amount * eth_price_micro_usdc + 10**18 - 1) // 10**18


def analyze_retained_base_w3000_lifecycle(
    probe_summary_path: Path,
    child_fills_path: Path,
) -> dict[str, object]:
    """Reproduce lifecycle survival, latency budgets, winner fees, and pool tiers on w3000."""
    probe_data = json.loads(probe_summary_path.read_text(encoding="utf-8"))
    fills_data = json.loads(child_fills_path.read_text(encoding="utf-8"))
    if not isinstance(probe_data, Mapping) or not isinstance(fills_data, Mapping):
        raise ValueError("summary JSON roots must be objects")

    probes = probe_data.get("probes", [])
    blocks = probe_data.get("blocks", [])
    positives = probe_data.get("positives", [])
    fill_rows = fills_data.get("rows", [])
    if not all(isinstance(x, list) for x in (probes, blocks, positives, fill_rows)):
        raise ValueError("summary JSON lists missing or malformed")

    child_ns_by_height: dict[int, int] = {}
    for blk in blocks:
        if not isinstance(blk, Mapping):
            continue
        height = _check_int(blk["height"], "block.height", non_negative=True)
        child_ns = blk.get("child_after_head_ns")
        if isinstance(child_ns, int) and not isinstance(child_ns, bool):
            child_ns_by_height[height] = child_ns

    paired: dict[int, dict[str, Mapping[str, object]]] = {}
    for item in probes:
        if not isinstance(item, Mapping):
            continue
        height = _check_int(item["height"], "probe.height", non_negative=True)
        stage = str(item["stage"])
        paired.setdefault(height, {})[stage] = item

    samples: list[OpportunitySurvivalSample] = []
    pair_details: list[dict[str, object]] = []
    hop_stats: dict[int, dict[str, int]] = {}
    latency_margins_ms: list[int] = []

    for height in sorted(paired):
        stages = paired[height]
        h_probe = stages.get("H")
        c_probe = stages.get("C")
        if h_probe is None or c_probe is None:
            continue
        pools_raw = h_probe.get("pools")
        pools = tuple(str(p).lower() for p in pools_raw) if isinstance(pools_raw, list) else ()
        hop_count = len(pools)
        scanned_ns = _check_int(
            h_probe["scanned_after_head_ns"], "scanned_after_head_ns", non_negative=True
        )
        scanned_ms = scanned_ns // 1_000_000
        child_ns = child_ns_by_height.get(height)
        child_ms = child_ns // 1_000_000 if child_ns is not None else None
        if child_ns is not None:
            latency_margins_ms.append((child_ns - scanned_ns) // 1_000_000)

        c_net_env = _parse_int_field(c_probe["net_after_envelope"], "c.net_after_envelope")
        c_gross = _parse_int_field(c_probe["onchain_gross"], "c.onchain_gross")
        survived_net = c_net_env > 0
        survived_gross = c_gross > 0

        bucket = hop_stats.setdefault(
            hop_count, {"pairs": 0, "survived_net_env": 0, "survived_gross": 0}
        )
        bucket["pairs"] += 1
        if survived_net:
            bucket["survived_net_env"] += 1
        if survived_gross:
            bucket["survived_gross"] += 1

        samples.append(
            OpportunitySurvivalSample(
                opportunity_id=f"w3000:{height}",
                pool_ids=pools,
                hop_count=hop_count,
                detection_latency_ms=scanned_ms,
                survived_at_child=survived_net,
                block_offset=1,
                censored=False,
                anchor_token=str(h_probe["anchor"]).lower(),
                height=height,
            )
        )
        pair_details.append(
            {
                "height": height,
                "hop_count": hop_count,
                "anchor": str(h_probe["anchor"]).lower(),
                "scanned_after_head_ms": scanned_ms,
                "child_after_head_ms": child_ms,
                "survived_net_env": survived_net,
                "survived_gross": survived_gross,
                "c_gross": str(c_gross),
                "c_net_after_envelope": str(c_net_env),
            }
        )

    hop_survival_summary: dict[str, dict[str, int | None]] = {}
    for hops, counts in sorted(hop_stats.items()):
        pairs = counts["pairs"]
        hop_survival_summary[str(hops)] = {
            "pairs": pairs,
            "survived_net_env": counts["survived_net_env"],
            "survived_gross": counts["survived_gross"],
            "survival_net_env_ppm": (counts["survived_net_env"] * PPM_SCALE) // pairs
            if pairs
            else None,
            "survival_gross_ppm": (counts["survived_gross"] * PPM_SCALE) // pairs
            if pairs
            else None,
        }

    # Latency budget survival: fraction of paired probes scanned before child_after_head_ns
    # when adding a processing/submission budget B ms, and also scanned within B ms of head.
    budget_stats: list[dict[str, object]] = []
    for budget_ms in DEFAULT_LATENCY_BUCKETS_MS:
        budget_ns = budget_ms * 1_000_000
        scanned_within_budget = 0
        beat_child_with_budget = 0
        comparable = 0
        for height in sorted(paired):
            h_probe = paired[height].get("H")
            if h_probe is None:
                continue
            scanned_ns = _check_int(
                h_probe["scanned_after_head_ns"], "scanned_after_head_ns", non_negative=True
            )
            if scanned_ns <= budget_ns:
                scanned_within_budget += 1
            child_ns = child_ns_by_height.get(height)
            if child_ns is not None:
                comparable += 1
                if scanned_ns + budget_ns <= child_ns:
                    beat_child_with_budget += 1
        all_blocks_child_after_budget = sum(
            1 for ns in child_ns_by_height.values() if ns >= budget_ns
        )
        budget_stats.append(
            {
                "budget_ms": budget_ms,
                "probes_scanned_within_budget": scanned_within_budget,
                "probes_total": len(samples),
                "probes_scanned_within_budget_ppm": (
                    (scanned_within_budget * PPM_SCALE) // len(samples) if samples else None
                ),
                "probes_beat_child_with_budget": beat_child_with_budget,
                "probes_beat_child_with_budget_ppm": (
                    (beat_child_with_budget * PPM_SCALE) // comparable if comparable else None
                ),
                "all_blocks_child_after_budget": all_blocks_child_after_budget,
                "all_blocks_total": len(child_ns_by_height),
                "all_blocks_child_after_budget_ppm": (
                    (all_blocks_child_after_budget * PPM_SCALE) // len(child_ns_by_height)
                    if child_ns_by_height
                    else None
                ),
            }
        )

    # Child-fills winner priority fee share stats.
    clean_winner_shares_ppm: list[int] = []
    all_winner_shares_ppm: list[int] = []
    top_priority_per_gas_values: list[int] = []
    rows_with_touched = 0
    rows_without_touched = 0

    for row in fill_rows:
        if not isinstance(row, Mapping):
            continue
        eth_px = _parse_int_field(row["eth_price_micro_usdc"], "eth_price_micro_usdc")
        h_gross_raw = _parse_int_field(row["h_gross"], "h_gross")
        h_gross_usd = _to_usd_micros_floor(h_gross_raw, str(row["anchor"]), eth_px)
        touched = row.get("touched", [])
        if isinstance(touched, list) and touched:
            rows_with_touched += 1
        else:
            rows_without_touched += 1
        top_ppg = row.get("top_priority_per_gas", [])
        if isinstance(top_ppg, list) and top_ppg:
            first_ppg = top_ppg[0]
            if isinstance(first_ppg, int) and not isinstance(first_ppg, bool):
                top_priority_per_gas_values.append(first_ppg)
        if not isinstance(touched, list) or h_gross_usd <= 0:
            continue
        for tx in touched:
            if not isinstance(tx, Mapping) or tx.get("status") != "0x1":
                continue
            pf_wei = _parse_int_field(tx.get("priority_fee_wei", 0), "priority_fee_wei")
            pf_usd = _wei_to_usd_micros_ceil(pf_wei, eth_px)
            share_ppm = (pf_usd * PPM_SCALE) // h_gross_usd
            all_winner_shares_ppm.append(share_ppm)
            anchor_net_raw = _parse_int_field(
                tx.get("anchor_net_into_target_or_sender", 0),
                "anchor_net_into_target_or_sender",
            )
            if anchor_net_raw == h_gross_raw:
                clean_winner_shares_ppm.append(share_ppm)

    # Pool activity/churn profiles across pools observed in positives and probes.
    total_blocks = len(blocks)
    pool_heights: dict[str, set[int]] = {}
    pool_opps: dict[str, int] = {}
    pool_survivals: dict[str, int] = {}
    pool_obs: dict[str, int] = {}

    for pos in positives:
        if not isinstance(pos, Mapping):
            continue
        height = _check_int(pos["height"], "positive.height", non_negative=True)
        pools_raw = pos.get("pools", [])
        if not isinstance(pools_raw, list):
            continue
        for p in pools_raw:
            pid = str(p).lower()
            pool_heights.setdefault(pid, set()).add(height)
            pool_opps[pid] = pool_opps.get(pid, 0) + 1

    for sample in samples:
        for pid in sample.pool_ids:
            pool_heights.setdefault(pid, set()).add(sample.height)
            pool_obs[pid] = pool_obs.get(pid, 0) + 1
            if sample.survived_at_child:
                pool_survivals[pid] = pool_survivals.get(pid, 0) + 1

    model = OpportunityLifecycleModel()
    tier_distribution: dict[str, int] = {tier.value: 0 for tier in SchedulingTier}
    class_distribution: dict[str, int] = {cls.value: 0 for cls in PoolLifecycleClass}
    pool_profiles: list[dict[str, object]] = []

    for pid in sorted(pool_heights):
        active_blocks = len(pool_heights[pid])
        profile = PoolActivityProfile(
            pool_id=pid,
            blocks_observed=total_blocks,
            active_blocks=active_blocks,
            swap_events=pool_opps.get(pid, 0),
            opportunity_count=pool_opps.get(pid, 0),
            child_survivals=pool_survivals.get(pid, 0),
            child_observations=pool_obs.get(pid, 0),
        )
        cls, tier = model.classify_pool(profile)
        class_distribution[cls.value] += 1
        tier_distribution[tier.value] += 1
        pool_profiles.append(
            {
                "pool_id": pid,
                "active_blocks": active_blocks,
                "blocks_observed": total_blocks,
                "churn_rate_ppm": profile.churn_rate_ppm,
                "opportunity_count": profile.opportunity_count,
                "child_survivals": profile.child_survivals,
                "child_observations": profile.child_observations,
                "survival_rate_ppm": profile.survival_rate_ppm,
                "lifecycle_class": cls.value,
                "scheduling_tier": tier.value,
            }
        )

    empirical_curve = [_serialize_survival_point(p) for p in model.build_survival_curve(samples)]
    km_curve = [_serialize_survival_point(p) for p in model.build_kaplan_meier_curve(samples)]

    return {
        "schema": "oasis.lifecycle-model-analysis.v1",
        "probe_summary_path": str(probe_summary_path),
        "child_fills_path": str(child_fills_path),
        "blocks_observed": total_blocks,
        "paired_probe_count": len(samples),
        "hop_survival": hop_survival_summary,
        "empirical_survival_curve": empirical_curve,
        "kaplan_meier_survival_curve": km_curve,
        "latency_budgets": budget_stats,
        "median_scan_to_child_margin_ms": _integer_median(latency_margins_ms),
        "winner_priority_fee_stats": {
            "rows_total": len(fill_rows),
            "rows_with_touched": rows_with_touched,
            "rows_without_touched": rows_without_touched,
            "clean_winner_count": len(clean_winner_shares_ppm),
            "clean_winner_share_min_ppm": (
                min(clean_winner_shares_ppm) if clean_winner_shares_ppm else None
            ),
            "clean_winner_share_median_ppm": _integer_median(clean_winner_shares_ppm),
            "clean_winner_share_max_ppm": (
                max(clean_winner_shares_ppm) if clean_winner_shares_ppm else None
            ),
            "all_touched_winner_count": len(all_winner_shares_ppm),
            "all_touched_share_median_ppm": _integer_median(all_winner_shares_ppm),
            "top_priority_per_gas_median_wei": _integer_median(top_priority_per_gas_values),
            "top_priority_per_gas_max_wei": (
                max(top_priority_per_gas_values) if top_priority_per_gas_values else None
            ),
        },
        "tracked_pool_count": len(pool_profiles),
        "class_distribution": class_distribution,
        "tier_distribution": tier_distribution,
        "pool_profiles": pool_profiles,
        "pair_details": pair_details,
    }
