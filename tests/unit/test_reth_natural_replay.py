"""Forward captures spanning both the burn stream and independent pool-wide swaps."""

import json
from pathlib import Path
from typing import Literal

import pytest

from oasis_agent.fastpath.cl_tick_probe import UNIV4_E8CD99D0_POOL_ID as E8
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import replay_reth_forward as replay
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick


def _run(capture: Path, out: Path) -> int:
    return replay.main(
        [
            "--shadow",
            str(capture),
            "--expected-direct-plan-sha256",
            MULTITICK_PIN,
            "--require-natural-swaps",
            "--out",
            str(out),
        ]
    )


def test_require_natural_swaps_rejects_legacy_multitick(tmp_path: Path) -> None:
    capture = _capture_multitick(tmp_path, discovery="bitmap")
    with pytest.raises(ValueError, match="natural"):
        replay.replay_forward([capture], MULTITICK_PIN, require_natural_swaps=True)


@pytest.mark.parametrize("mode", ["swaps", "overlap"])
def test_three_pools_match_independently_of_burn_coverage(
    tmp_path: Path, mode: Literal["swaps", "overlap"]
) -> None:
    capture = _capture_multitick(tmp_path, discovery="bitmap", natural=mode, refresh_blocks=1)
    out = tmp_path / "result.json"
    overlap = mode == "overlap"
    assert _run(capture, out) == (0 if overlap else 3)
    data = json.loads(out.read_bytes())
    digest = data.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(data))
    assert not data["requests_used"] and data["execution_eligible"] is False
    burn = data["direct_quote_validation"]
    assert burn["matched_quotes"] == (3 if overlap else 0)
    assert burn["within_threshold"] is (True if overlap else None)
    gate = data["natural_quote_validation"]
    assert gate["counts_toward_direct_5bps_gate"] is False
    assert gate["within_threshold"] is True and gate["matched_quotes"] == 3
    assert gate["median_exact_bps"] == {"numerator": "0", "denominator": "1"}
    assert all(s["matched_quotes"] == 1 for s in gate["by_pool"].values())
    assert gate["flow"]["events"] == gate["flow"]["unique_transactions"] == 3
    assert gate["flow"]["fixed_match_share_bps"] == 10_000
    window = data["windows"][0]
    scan = window["natural_scan"]
    assert (scan["manager_logs"], scan["ekubo_swaps"], scan["univ4_swaps"]) == (3, 1, 2)
    assert scan["blocks_scanned"] == len(scan["manager_log_evidence_ids"]) == 4
    assert scan["additional_receipts"] == (0 if overlap else 3)
    assert scan["reused_burn_receipts"] == (3 if overlap else 0)
    assert window["receipt_count"] + scan["additional_receipts"] == 3
    evidence = json.loads(capture.read_bytes())["evidence"]
    for event in gate["comparisons"]:
        assert event["receipt_reused"] is overlap
        receipt_id = event["receipt_evidence_id"]
        logs_id = event["manager_logs_evidence_id"]
        assert (receipt_id < logs_id) is overlap
        assert evidence[receipt_id - 1]["response_sha256"] == event["receipt_response_sha256"]
        assert evidence[logs_id - 1]["response_sha256"] == event["manager_logs"]["response_sha256"]
        assert event["quote_block_number"] + 1 == event["block_number"]
    depth = window["availability"]["by_pool"][E8]["depth"]
    assert depth["newly_quotable"] > 0
    assert depth["multitick_quoted"] == depth["single_tick_quoted"] + depth["newly_quotable"]
    assert depth["lost"] == 0 and depth["max_ticks_crossed"] > 0
    # Only the post-swap closing state reaches this size without crossing a tick.
    assert int(depth["single_tick_max_rung_reth"]["min_wei"]) < 5 * 10**16
    assert int(depth["single_tick_max_rung_reth"]["max_wei"]) == 5 * 10**16
    assert int(depth["multitick_max_rung_reth"]["min_wei"]) >= 5 * 10**16


def test_cache_hit_can_never_prove_cross_tick_quote(tmp_path: Path) -> None:
    capture = _capture_multitick(tmp_path, discovery="bitmap", natural="overlap", refresh_blocks=4)
    data = replay.replay_forward([capture], MULTITICK_PIN)
    for key in ("natural_quote_validation", "direct_quote_validation"):
        gate = data[key]
        assert gate["within_threshold"] is None
        assert gate["by_pool"][E8]["blockers"] == {"bitmap_not_revalidated": 1}
    e8 = data["windows"][0]["availability"]["by_pool"][E8]
    assert e8["level_status_counts"]["bitmap_not_revalidated"] > 0
    assert e8["timely_quotes_by_reth_wei"][str(5 * 10**16)] == 1


def test_natural_empty_block_is_scanned_and_has_no_measured_error(tmp_path: Path) -> None:
    capture = _capture_multitick(tmp_path, last=1, natural="swaps")
    data = replay.replay_forward([capture], MULTITICK_PIN, require_natural_swaps=True)
    scan = data["windows"][0]["natural_scan"]
    assert scan["blocks_scanned"] == 1 and scan["events"] == scan["manager_logs"] == 0
    gate = data["natural_quote_validation"]
    assert gate["flow"]["fixed_match_share_bps"] is None
    assert gate["scan_coverage"]["target_receipt_coverage_bps"] is None
    assert gate["scan_coverage"]["pools_with_swaps"] == 0
    assert gate["within_threshold"] is None and gate["missing_pool_samples"] == 3
    assert gate["median_exact_bps"] is None


def test_natural_curve_only_and_missing_parent_stay_visible(tmp_path: Path) -> None:
    left = _capture_multitick(tmp_path / "left", last=2, natural="swaps")
    right = _capture_multitick(
        tmp_path / "right", first=2, natural="swaps", e8_amount_wei=3 * 10**16
    )
    combined = replay.replay_forward([left, right], MULTITICK_PIN)["natural_quote_validation"]
    assert combined["comparison_counts"] == {"matched": 2, "curve_paired": 1}
    assert combined["combined_diagnostic"]["matched_quotes"] == 3
    assert combined["within_threshold"] is None
    assert (
        combined["comparisons"][1]["quote_shadow_report_sha256"]
        == json.loads(left.read_bytes())["report_sha256"]
    )
    alone = replay.replay_forward([right], MULTITICK_PIN)["natural_quote_validation"]
    assert alone["blockers"] == {"missing_parent_capture": 1, "curve_paired": 1}
    legacy = _capture_multitick(tmp_path / "legacy", first=2)
    with pytest.raises(ValueError, match="natural"):
        replay.replay_forward([left, legacy], MULTITICK_PIN)


@pytest.mark.parametrize("defect", ["mode", "manager", "receipt", "request", "omission"])
def test_resealed_natural_evidence_is_cross_checked(tmp_path: Path, defect: str) -> None:
    capture = _capture_multitick(tmp_path, natural="overlap")
    report = json.loads(capture.read_bytes())
    if defect == "mode":
        report["config"]["capture_natural_swaps"] = 1
    else:
        # The swap log must agree in both independently requested responses.
        entry = report["evidence"][
            report["blocks"][1]["direct_quote_capture"]["logs_evidence_id"]
            + int(defect != "receipt")
        ]
        kind = "request" if defect == "request" else "response"
        path = capture.parent / entry[kind + "_path"]
        doc = json.loads(path.read_bytes())
        if defect == "request":
            doc["params"][0]["address"].pop()
        elif defect == "omission":
            doc["result"] = []
        else:
            logs = doc["result"]["logs"] if defect == "receipt" else doc["result"]
            logs[0]["data"] = "0x" + "12" + logs[0]["data"][4:]
        path.write_bytes(canonical_json(doc))
        entry[kind + "_sha256"] = sha256_hex(path.read_bytes())
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    out = tmp_path / "result.json"
    assert _run(capture, out) == 2
    assert not out.exists()
