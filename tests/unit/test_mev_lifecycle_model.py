"""Unit tests for integer opportunity lifecycle modeling, survival curves, and EV."""

from __future__ import annotations

from pathlib import Path

import pytest

from oasis_agent.fastpath.lifecycle_model import (
    PPM_SCALE,
    OpportunityLifecycleModel,
    OpportunitySurvivalSample,
    PoolActivityProfile,
    PoolLifecycleClass,
    SchedulingTier,
    analyze_retained_base_w3000_lifecycle,
)

_RETAINED_W3000_PROBE = Path(
    "/Users/metaverse/funspace/oasis-agent/reports/research/"
    "base-log-probe-w3000-20261129/summary.json"
)
_RETAINED_W3000_FILLS = Path(
    "/Users/metaverse/funspace/oasis-agent/reports/research/"
    "base-child-fills-w3000-20261129/summary.json"
)


def test_empirical_and_kaplan_meier_survival_integer_ppm() -> None:
    samples = (
        OpportunitySurvivalSample("s1", ("0xa", "0xb"), 2, 20, survived_at_child=False),
        OpportunitySurvivalSample("s2", ("0xa", "0xb"), 2, 40, survived_at_child=True),
        OpportunitySurvivalSample(
            "s3", ("0xa", "0xb"), 2, 60, survived_at_child=False, censored=True
        ),
        OpportunitySurvivalSample("s4", ("0xa", "0xb"), 3, 90, survived_at_child=True),
        OpportunitySurvivalSample("s5", ("0xa", "0xb"), 3, 120, survived_at_child=False),
    )
    empirical = OpportunityLifecycleModel.build_survival_curve(samples, (30, 50, 100, 150))
    # <=30: [s1] -> 0/1 = 0 ppm
    assert empirical[0].survival_ppm == 0
    # <=50: [s1, s2] -> 1/2 = 500_000 ppm
    assert empirical[1].survival_ppm == 500_000
    # <=100: [s1, s2, s3(censored), s4] -> 2/3 = 666_666 ppm (floor)
    assert empirical[2].at_risk == 4
    assert empirical[2].censored == 1
    assert empirical[2].survival_ppm == 666_666
    # <=150: [s1, s2, s3(censored), s4, s5] -> 2/4 = 500_000 ppm
    assert empirical[3].survival_ppm == 500_000

    km = OpportunityLifecycleModel.build_kaplan_meier_curve(samples, (30, 50, 100, 150))
    # Bucket [0,30]: at_risk=5, events=1 -> 1e6 * 4 // 5 = 800_000
    assert km[0].at_risk == 5
    assert km[0].events == 1
    assert km[0].survival_ppm == 800_000
    # Bucket (30,50]: at_risk=4, events=0, censored=1 (s2 survived) -> 800_000
    assert km[1].at_risk == 4
    assert km[1].events == 0
    assert km[1].censored == 1
    assert km[1].survival_ppm == 800_000
    # Bucket (50,100]: at_risk=3, events=0, censored=2 (s3, s4) -> 800_000
    assert km[2].at_risk == 3
    assert km[2].censored == 2
    assert km[2].survival_ppm == 800_000
    # Bucket (100,150]: at_risk=1, events=1 -> 0
    assert km[3].at_risk == 1
    assert km[3].events == 1
    assert km[3].survival_ppm == 0


def test_block_offset_survival() -> None:
    samples = (
        OpportunitySurvivalSample("a", ("0x1",), 2, 10, True, block_offset=0),
        OpportunitySurvivalSample("b", ("0x1",), 2, 10, True, block_offset=1),
        OpportunitySurvivalSample("c", ("0x1",), 2, 10, False, block_offset=1),
    )
    by_offset = OpportunityLifecycleModel.build_block_offset_survival(samples)
    assert by_offset[0].survival_ppm == PPM_SCALE
    assert by_offset[1].survival_ppm == 500_000


def test_pool_classification_and_route_weakest_link_tiering() -> None:
    core = PoolActivityProfile("0xcore", 1000, 100, 500, 20, 0, 10)  # 10% churn
    mid = PoolActivityProfile("0xmid", 1000, 10, 20, 5, 3, 6)  # 1% churn, 50% survival
    tail = PoolActivityProfile("0xtail", 1000, 1, 2, 4, 4, 6)  # 0.1% churn, 66.6% survival
    fragile_tail = PoolActivityProfile("0xfragile", 1000, 1, 2, 4, 0, 6)  # 0% survival
    thin = PoolActivityProfile("0xthin", 50, 5, 5, 1, 1, 1)  # < min_blocks

    model = OpportunityLifecycleModel(profiles=(core, mid, tail, fragile_tail, thin))
    assert model.classify_pool(core) == (
        PoolLifecycleClass.HIGH_FREQ_CORE,
        SchedulingTier.FAST_PATH_ONLY,
    )
    assert model.classify_pool(mid) == (
        PoolLifecycleClass.MEDIUM_FREQ_PAIR,
        SchedulingTier.BOUNDED_COMBO,
    )
    assert model.classify_pool(tail) == (
        PoolLifecycleClass.LOW_FREQ_LONGTAIL,
        SchedulingTier.DEEP_COMBO,
    )
    assert model.classify_pool(fragile_tail) == (
        PoolLifecycleClass.LOW_FREQ_LONGTAIL,
        SchedulingTier.FAST_PATH_ONLY,
    )
    assert model.classify_pool(thin) == (
        PoolLifecycleClass.UNKNOWN,
        SchedulingTier.HOLD_NOT_ESTIMABLE,
    )

    assert model.route_scheduling_tier(("0xtail",)) == SchedulingTier.DEEP_COMBO
    assert model.route_scheduling_tier(("0xtail", "0xmid")) == SchedulingTier.BOUNDED_COMBO
    assert model.route_scheduling_tier(("0xtail", "0xcore")) == SchedulingTier.FAST_PATH_ONLY
    assert model.route_scheduling_tier(("0xtail", "0xunknown")) == SchedulingTier.HOLD_NOT_ESTIMABLE
    assert model.route_scheduling_tier(()) == SchedulingTier.HOLD_NOT_ESTIMABLE


def test_expected_value_exact_rounding_and_fail_closed() -> None:
    # win_term = (333_333 * 100) // 1_000_000 = 33
    # revert_term = (333_333 * 10 + 999_999) // 1_000_000 = 4 (ceil!)
    # ev = 33 - 4 - 5 = 24
    ev = OpportunityLifecycleModel.compute_expected_value(
        p_win_ppm=333_333,
        p_revert_ppm=333_333,
        win_net_usd_micros=100,
        revert_cost_usd_micros=10,
        opportunity_cost_usd_micros=5,
    )
    assert ev.estimable is True
    assert ev.ev_usd_micros == 24

    missing = OpportunityLifecycleModel.compute_expected_value(
        p_win_ppm=None,
        p_revert_ppm=100_000,
        win_net_usd_micros=100,
        revert_cost_usd_micros=10,
    )
    assert missing.estimable is False
    assert missing.ev_usd_micros is None

    bad_sum = OpportunityLifecycleModel.compute_expected_value(
        p_win_ppm=700_000,
        p_revert_ppm=400_000,
        win_net_usd_micros=100,
        revert_cost_usd_micros=10,
    )
    assert bad_sum.estimable is False
    assert bad_sum.reason == "probability_sum_exceeds_ppm_scale"

    bad_type = OpportunityLifecycleModel.compute_expected_value(
        p_win_ppm=0.5,  # type: ignore[arg-type]
        p_revert_ppm=0,
        win_net_usd_micros=100,
        revert_cost_usd_micros=10,
    )
    assert bad_type.estimable is False

    bad_bool = OpportunityLifecycleModel.compute_expected_value(
        p_win_ppm=True,  # type: ignore[arg-type]
        p_revert_ppm=0,
        win_net_usd_micros=100,
        revert_cost_usd_micros=10,
    )
    assert bad_bool.estimable is False


@pytest.mark.skipif(
    not (_RETAINED_W3000_PROBE.is_file() and _RETAINED_W3000_FILLS.is_file()),
    reason="retained w3000 artifacts unavailable",
)
def test_analyze_retained_base_w3000_lifecycle() -> None:
    report = analyze_retained_base_w3000_lifecycle(_RETAINED_W3000_PROBE, _RETAINED_W3000_FILLS)
    assert report["paired_probe_count"] == 22
    hop_survival = report["hop_survival"]
    assert isinstance(hop_survival, dict)
    assert hop_survival["2"]["pairs"] == 18
    assert hop_survival["2"]["survived_net_env"] == 0
    assert hop_survival["3"]["pairs"] == 4
    assert hop_survival["3"]["survived_net_env"] == 1
