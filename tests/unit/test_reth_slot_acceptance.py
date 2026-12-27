"""Slot precommitments, local timing and failed-or-conflicting proof boundaries."""

import json
from pathlib import Path

import pytest

from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_guard_journal import SAFETY_NAME
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json
from scripts import replay_reth_forward as replay
from tests.unit.test_reth_forward_replay import _capture_multitick
from tests.unit.test_reth_forward_rollover import PIN
from tests.unit.test_reth_slot_replay import _capture


def test_external_slot_precommitment_is_required_on_every_window(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0), (15_200, 1)])
    valid = replay.replay_forward([path], PIN, expected_slot_poll_ms=(3200, 2000))
    assert valid["expected_slot_poll_ms"] == [3200, 2000]
    window = valid["windows"][0]
    assert window["slot_poll"]["repeated_polls"] == 0
    assert (
        window["safety_report_sha256"]
        == json.loads((path.parent / SAFETY_NAME).read_bytes())["report_sha256"]
    )
    for expected in ((3200, 1999), (0, 2000), (False, 2000), (3200, 0)):
        with pytest.raises(ValueError, match="slot"):
            replay.replay_forward([path], PIN, expected_slot_poll_ms=expected)
    report = json.loads(path.read_bytes())
    del report["config"]["slot_poll"]
    path.write_bytes(canonical_json(build_shadow_report(report)))
    out = tmp_path / "downgrade.json"
    assert (
        replay.main(
            [
                "--shadow",
                str(path),
                "--out",
                str(out),
                "--expected-direct-plan-sha256",
                PIN,
                "--expected-slot-poll-ms",
                "3200",
                "2000",
            ]
        )
        == 2
    )
    assert not out.exists()


@pytest.mark.parametrize("defect", ["safety", "collateral", "rate"])
def test_slot_observation_rejects_conflicting_retained_state(tmp_path: Path, defect: str) -> None:
    path = _capture(tmp_path, [(0, 0), (15_200, 1)])
    if defect == "safety":
        (path.parent / SAFETY_NAME).write_bytes(b"{}")
    else:
        report = json.loads(path.read_bytes())
        field = "reth_total_collateral_wei" if defect == "collateral" else "exchange_rate_wad"
        report["blocks"][0][field] = str(int(report["blocks"][0][field]) + 1)
        path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay.replay_forward([path], PIN)


def test_slot_diagnostics_are_independent_of_realized_fill_gate(tmp_path: Path) -> None:
    pin = multitick_ladder_plan(10**17, NATURAL_SIZES_WEI, max_ticks_per_pool=8)["plan_sha256"]
    captures = [
        _capture_multitick(
            tmp_path / str(first),
            sizes=NATURAL_SIZES_WEI,
            discovery="bitmap",
            natural="overlap",
            refresh_blocks=1,
            slot_poll_offset_ms=3200,
            e8_amount_wei=3 * 10**16,
            first=first,
            last=last,
        )
        for first, last in ((0, 2), (2, 4))
    ]
    report = replay.replay_forward(
        captures,
        pin,
        expected_slot_poll_ms=(3200, 2000),
        expected_contiguous_blocks=4,
        minimum_timely_bps=9500,
    )
    assert report["observation"]["timely_share_bps"] == 10000
    left, right = report["windows"]
    assert left["related_routes"]["blocks_scanned"] == 2
    assert left["related_routes"]["two_hop_candidates"] == 0
    routes = right["wsteth_burn_routes"]
    assert routes["transactions"] == 2
    assert routes["matched_routes"] == 0
    funding = right["burn_funding_diagnostic"]
    assert funding["transactions"] == len(funding["comparisons"]) == 2
    assert funding["counts_toward_threshold"] is False
    burns = right["burn_size_diagnostic"]
    assert burns["blocks_by_parent_source"] == {"preceding_window": 1, "same_window": 1}
    assert burns["published"]["amount_hits"] == 2
    assert burns["standard_19"]["amount_hits"] == 1
    assert burns["counts_toward_threshold"] is False
    assert (
        report["natural_quote_validation"]["fixed_hit_coverage"]["additional"]["fixed_matches"] == 1
    )
    assert report["natural_quote_validation"]["matched_quotes"] == 3
    assert report["direct_quote_validation"]["matched_quotes"] == 3


def test_timeliness_refuses_missing_pairs_or_late_window(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "late").mkdir()
    empty = _capture(tmp_path / "empty", [(0, 0)])
    late = _capture(tmp_path / "late", [(12000, 0), (15200, 1)])
    for path in (empty, late):
        with pytest.raises(ValueError, match="timely"):
            replay.replay_forward([path], PIN, minimum_timely_bps=9500)
    for bad in (True, -1, 10001):
        with pytest.raises(ValueError, match="timely"):
            replay.replay_forward([late], PIN, minimum_timely_bps=bad)
