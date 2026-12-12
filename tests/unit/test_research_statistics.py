"""Deterministic unit tests for Research Desk statistical estimators and gate integration."""

import json
import math
import sys
from pathlib import Path
from typing import Any

import pytest

import scripts.check_trial_ledger as ledger_cli
from oasis_agent.models.common import canonical_json
from oasis_agent.research import desk as research_desk
from oasis_agent.research.statistics import (
    CLUSTER_CI_SCHEMA,
    DSR_SCHEMA,
    PBO_SCHEMA,
    STATS_INPUT_SCHEMA,
    StatisticsRefused,
    _norm_cdf,
    _norm_ppf,
    deflated_sharpe_ratio,
    paired_cluster_ci,
    probability_of_backtest_overfitting,
    read_stats_input,
    validate_stats_input,
)
from oasis_agent.research.trial_ledger import (
    GATE_REASONS,
    TrialLedgerRefused,
    append_trial,
    multiple_testing_gate,
    read_ledger,
)

from .test_research_trial_ledger import record


def _assert_no_floats(value: Any) -> None:
    if isinstance(value, float):
        raise AssertionError(f"unexpected float in canonical research output: {value}")
    if isinstance(value, dict):
        for v in value.values():
            _assert_no_floats(v)
    elif isinstance(value, list):
        for v in value:
            _assert_no_floats(v)


def _valid_stats_payload(
    *, n_trials: int = 3, ledger_head_sha256: str | None = None
) -> dict[str, Any]:
    # 32 periodic returns with clear positive drift and realistic variance.
    returns = [
        45,
        20,
        60,
        -10,
        35,
        55,
        15,
        40,
        50,
        25,
        65,
        -5,
        30,
        50,
        20,
        45,
        40,
        15,
        55,
        -15,
        35,
        60,
        10,
        45,
        50,
        20,
        60,
        -5,
        30,
        55,
        25,
        40,
    ]
    losing_a = [-v for v in returns]
    losing_b = [(-v // 2) - 10 for v in returns]
    clusters = [
        {
            "cluster_id": f"day-{idx:02d}",
            "strategy_bps": 40 + (idx % 3) * 10,
            "baseline_bps": 5 + (idx % 2) * 5,
            "unresolved": False,
        }
        for idx in range(10)
    ]
    payload: dict[str, Any] = {
        "schema": STATS_INPUT_SCHEMA,
        "execution_eligible": False,
        "n_trials": n_trials,
        "returns_bps": returns,
        "trial_sharpes_milli": [1200, 150, -300],
        "min_observations": 30,
        "benchmark_sharpe_milli": 0,
        "strategy_matrix_bps": [returns, losing_a, losing_b],
        "cscv_partitions": 8,
        "paired_clusters": clusters,
        "min_clusters": 8,
        "confidence_bps": 9500,
        "bootstrap_resamples": 500,
        "bootstrap_seed": 42,
    }
    if ledger_head_sha256 is not None:
        payload["ledger_head_sha256"] = ledger_head_sha256
    return payload


def test_normal_cdf_and_ppf_round_trip_to_high_precision() -> None:
    assert abs(_norm_ppf(0.5)) < 1e-12
    assert abs(_norm_ppf(0.975) - 1.959963984540054) < 1e-10
    assert abs(_norm_ppf(0.995) - 2.5758293035489004) < 1e-10
    for p in (1e-6, 0.005, 0.025, 0.1, 0.5, 0.9, 0.975, 0.995, 1.0 - 1e-6):
        assert abs(_norm_cdf(_norm_ppf(p)) - p) < 1e-12


def test_paired_cluster_ci_prevents_inflation_and_is_order_independent() -> None:
    # 40 observations packed into only 2 clusters cannot satisfy min_clusters=5.
    clustered = [
        {
            "cluster_id": "tok-a" if i < 20 else "tok-b",
            "strategy_bps": 60 if i < 20 else 10,
            "baseline_bps": 0,
        }
        for i in range(40)
    ]
    too_few = paired_cluster_ci(clustered, min_clusters=5, bootstrap_resamples=300, seed=7)
    assert too_few["schema"] == CLUSTER_CI_SCHEMA
    assert too_few["execution_eligible"] is False
    assert too_few["edge_claim"] == "not_supported"
    assert too_few["status"] == "not_estimable"
    assert too_few["clusters_total"] == 2
    assert too_few["reasons"] == ["clusters_below_preregistered_minimum"]
    assert too_few["ci_low_bps"] is None
    _assert_no_floats(too_few)

    # Unset min_clusters stays OWNER DECISION.
    unset = paired_cluster_ci(clustered, min_clusters=None, bootstrap_resamples=300, seed=7)
    assert unset["status"] == "not_estimable"
    assert unset["preregistered_min_clusters_status"] == "owner_decision_unset"
    assert "preregistered_min_clusters_unset" in unset["reasons"]

    # Any unresolved observation in a cluster fails closed.
    obs_ok = [
        {"cluster_id": f"c-{i:02d}", "strategy_bps": 50 + (i % 4) * 5, "baseline_bps": 10}
        for i in range(10)
    ]
    with_unresolved = [
        *obs_ok,
        {"cluster_id": "c-03", "strategy_bps": 0, "baseline_bps": 0, "unresolved": True},
    ]
    refused = paired_cluster_ci(with_unresolved, min_clusters=8, bootstrap_resamples=300, seed=1)
    assert refused["status"] == "not_estimable"
    assert refused["unresolved_clusters"] == 1
    assert refused["resolved_clusters"] == 9
    assert refused["reasons"] == ["unresolved_clusters_present"]

    # Deterministic and order-independent when resolved.
    est_a = paired_cluster_ci(obs_ok, min_clusters=8, bootstrap_resamples=500, seed=123)
    est_b = paired_cluster_ci(
        list(reversed(obs_ok)), min_clusters=8, bootstrap_resamples=500, seed=123
    )
    assert est_a == est_b
    assert est_a["status"] == "estimated"
    assert est_a["effective_clusters"] == 10
    assert est_a["ci_low_bps"] > 0
    assert est_a["ci_low_bps"] <= est_a["mean_diff_bps"] <= est_a["ci_high_bps"]
    _assert_no_floats(est_a)


def test_deflated_sharpe_ratio_adjusts_for_multiple_trials_and_fails_closed() -> None:
    # Zero-mean symmetric series -> sample SR = 0, PSR/DSR (n_trials=1) = exactly 5000 bps.
    zero_mean = [10, -10] * 20
    sym = deflated_sharpe_ratio(zero_mean, n_trials=1, min_observations=30)
    assert sym["schema"] == DSR_SCHEMA
    assert sym["execution_eligible"] is False
    assert sym["status"] == "estimated"
    assert sym["sample_sharpe_milli"] == 0
    assert sym["dsr_bps"] == 5000
    _assert_no_floats(sym)

    # Multi-trial deflation strictly lowers DSR compared to single-trial PSR.
    mild = [15, -5, 20, -10, 10, 5] * 6  # 36 obs, positive but modest Sharpe
    single = deflated_sharpe_ratio(mild, n_trials=1, min_observations=30)
    many = deflated_sharpe_ratio(
        mild,
        n_trials=100,
        trial_sharpes_milli=[400, 200, 0, -150, 300],
        min_observations=30,
    )
    assert single["status"] == "estimated"
    assert many["status"] == "estimated"
    assert many["benchmark_sharpe_milli"] > single["benchmark_sharpe_milli"]
    assert many["dsr_bps"] < single["dsr_bps"]
    _assert_no_floats(many)

    # Multi-trial without cross-trial Sharpe variance refuses instead of guessing variance.
    missing_var = deflated_sharpe_ratio(mild, n_trials=10, min_observations=30)
    assert missing_var["status"] == "not_estimable"
    assert missing_var["reasons"] == ["trial_sharpe_variance_unavailable"]
    assert missing_var["dsr_bps"] is None

    # Constant returns (zero variance) and short series fail closed.
    const_res = deflated_sharpe_ratio([5] * 35, n_trials=1, min_observations=30)
    assert const_res["status"] == "not_estimable"
    assert const_res["reasons"] == ["zero_return_variance"]

    short_res = deflated_sharpe_ratio([10, -5, 20, 5], n_trials=1, min_observations=30)
    assert short_res["status"] == "not_estimable"
    assert short_res["reasons"] == ["insufficient_observations"]

    # Non-integer returns refuse loudly.
    with pytest.raises(StatisticsRefused) as err:
        deflated_sharpe_ratio([10, True, 5, -5], n_trials=1, min_observations=4)  # type: ignore[list-item]
    assert err.value.category == "returns_bps_not_integer"


def test_pbo_cscv_separates_dominant_edge_from_overfit_regime_switch() -> None:
    # 1. Dominant strategy wins every partition -> exact PBO = 0 bps over C(8,4) = 70 splits.
    good = [30, 50, 40, 60] * 8
    bad_1 = [-30, -10, -20, -40] * 8
    bad_2 = [-5, 5, -15, -25] * 8
    dom = probability_of_backtest_overfitting([good, bad_1, bad_2], partitions=8)
    assert dom["schema"] == PBO_SCHEMA
    assert dom["execution_eligible"] is False
    assert dom["status"] == "estimated"
    assert dom["total_splits"] == math.comb(8, 4)
    assert dom["overfit_splits"] == 0
    assert dom["pbo_bps"] == 0
    _assert_no_floats(dom)

    # 2. Pure regime-switching pair: strat A is strong in first 2 blocks and weak in last 2;
    #    strat B is the exact mirror. Whenever IS picks more of one regime than OOS, the IS
    #    winner loses OOS -> high PBO.
    high_block = [40, 60, 50, 70]
    low_block = [-40, -60, -50, -70]
    strat_a = high_block + high_block + low_block + low_block
    strat_b = low_block + low_block + high_block + high_block
    overfit = probability_of_backtest_overfitting([strat_a, strat_b], partitions=4)
    assert overfit["status"] == "estimated"
    assert overfit["total_splits"] == math.comb(4, 2)
    assert overfit["pbo_bps"] >= 6_000
    _assert_no_floats(overfit)

    # 3. Structural failures fail closed.
    bad_part = probability_of_backtest_overfitting([good, bad_1], partitions=5)
    assert bad_part["status"] == "not_estimable"
    assert "cscv_partitions_must_be_even_in_4_to_16" in bad_part["reasons"]

    ragged = probability_of_backtest_overfitting([good, bad_1[:-1]], partitions=8)
    assert ragged["status"] == "not_estimable"
    assert "strategy_matrix_ragged" in ragged["reasons"]

    # Constant non-zero returns have undefined Sharpe -> fail closed.
    const_nz = probability_of_backtest_overfitting([[10] * 16, [-10] * 16], partitions=4)
    assert const_nz["status"] == "not_estimable"
    assert const_nz["reasons"] == ["degenerate_zero_variance_partition"]


def test_multiple_testing_gate_cli_and_desk_integrate_stats_input_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()
    ledger_path = desk_dir / "trial_ledger.jsonl"
    append_trial(ledger_path, record(trial_id="t-001", trial_class="exploration"))
    append_trial(ledger_path, record(trial_id="t-002", trial_class="validation"))
    append_trial(
        ledger_path,
        record(
            trial_id="t-003",
            trial_class="final_holdout",
            denominators={
                "sample_unit": "window",
                "sample_denominator": 10,
                "independent_windows": 4,
                "unresolved_samples": 0,
            },
        ),
    )
    verified = read_ledger(ledger_path)

    # Under-reported n_trials (< ledger.trials_total) refuses loudly.
    under_input = validate_stats_input(_valid_stats_payload(n_trials=2))
    with pytest.raises(TrialLedgerRefused) as err:
        multiple_testing_gate(
            verified, minimum_independent_holdout_windows=4, stats_input=under_input
        )
    assert err.value.category == "stats_n_trials_below_ledger_total"

    # Mismatched ledger_head_sha256 refuses loudly.
    wrong_head = validate_stats_input(_valid_stats_payload(n_trials=3, ledger_head_sha256="0" * 64))
    with pytest.raises(TrialLedgerRefused) as err2:
        multiple_testing_gate(
            verified, minimum_independent_holdout_windows=4, stats_input=wrong_head
        )
    assert err2.value.category == "stats_ledger_head_mismatch"

    # Valid stats_input with unset holdout minimum stays not_estimable and leaks no numbers.
    stats_payload = _valid_stats_payload(n_trials=3, ledger_head_sha256=verified.head_sha256)
    stats_file = desk_dir / research_desk.STATS_INPUT_FILENAME
    stats_file.write_bytes(canonical_json(stats_payload) + b"\n")
    parsed_stats = read_stats_input(stats_file)

    unset_gate = multiple_testing_gate(
        verified, minimum_independent_holdout_windows=None, stats_input=parsed_stats
    )
    assert unset_gate["status"] == "not_estimable"
    assert unset_gate["reasons"] == [GATE_REASONS[0]]
    assert unset_gate["deflated_sharpe_ratio"] is None
    assert unset_gate["probability_of_backtest_overfitting"] is None
    assert unset_gate["paired_cluster_ci"] is None

    # CLI with --stats-input and satisfied pre-registered minimum exits 0 and emits exact integers.
    out_path = tmp_path / "gate-estimated.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_trial_ledger",
            "--ledger",
            str(ledger_path),
            "--minimum-independent-holdout-windows",
            "4",
            "--stats-input",
            str(stats_file),
            "--out",
            str(out_path),
        ],
    )
    assert ledger_cli.main() == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["status"] == "estimated"
    assert stdout_summary["execution_eligible"] is False

    gate_doc = json.loads(out_path.read_bytes())
    assert gate_doc["status"] == "estimated"
    assert gate_doc["execution_eligible"] is False
    assert gate_doc["limits"]["edge_claim"] == "not_supported"
    assert gate_doc["estimators"] == "deterministic_dsr_pbo_cluster_ci"
    assert gate_doc["deflated_sharpe_ratio"]["dsr_bps"] > 8_000
    assert gate_doc["probability_of_backtest_overfitting"]["pbo_bps"] == 0
    assert gate_doc["paired_cluster_ci"]["ci_low_bps"] > 0
    _assert_no_floats(gate_doc)

    # Desk snapshot loads multiple_testing_stats.json when present.
    snap = research_desk.load_desk_snapshot(desk_dir, minimum_independent_holdout_windows=4)
    assert snap["execution_eligible"] is False
    assert snap["trial_ledger"]["multiple_testing_gate"]["status"] == "estimated"
    _assert_no_floats(snap)

    # Float inside stats file causes desk snapshot to fail closed with code="corrupt".
    bad_payload = {**stats_payload, "returns_bps": [1.5] * 32}
    stats_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(research_desk.ResearchDeskError) as desk_err:
        research_desk.load_desk_snapshot(desk_dir, minimum_independent_holdout_windows=4)
    assert desk_err.value.code == "corrupt"
    assert desk_err.value.category == "stats_input_malformed"
