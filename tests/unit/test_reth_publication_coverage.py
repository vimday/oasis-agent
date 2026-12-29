"""Publish before the child, then count useful pool coverage without conditioning on fills."""

from pathlib import Path
from typing import Any

import pytest

from scripts import replay_reth_forward as replay
from scripts import run_reth_burn_live_shadow as monitor
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick
from tests.unit.test_reth_forward_rollover import PIN
from tests.unit.test_reth_slot_replay import _capture


@pytest.mark.parametrize("pools", [0, 1, 2])
def test_timeliness_requires_a_real_fixed_quote_in_each_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pools: int
) -> None:
    state = live._block_26694373_multicall_kwargs()
    for key in ("ekubo_liq", "v4_liq", "v4_2_liq")[pools:]:
        state[key] = 10**8
    monkeypatch.setattr(live, "_block_26694373_multicall_kwargs", state.copy)
    path = _capture(tmp_path, [(0, 0), (15_200, 1)])
    report = replay.replay_forward([path], PIN)
    observed = report["observation"]
    assert sum(bool(p["timely_quotes_by_reth_wei"]) for p in observed["by_pool"].values()) == pools
    with pytest.raises(ValueError, match="timely"):
        replay.replay_forward([path], PIN, minimum_timely_bps=1)
    assert observed["quoted_before_child"] == 1
    assert observed["all_pools_quoted_before_child"] == 0
    assert observed["timely_share_bps"] == 0
    assert sum(p["timely_parent_pairs"] for p in observed["by_pool"].values()) == pools
    assert observed["published_without_quotes"] == int(not pools)
    assert observed["published_partial_pools"] == int(pools > 0)


def _slow_write(monkeypatch: pytest.MonkeyPatch, offset: int) -> None:
    run, retain = monitor.run_live_shadow, monitor._retain_direct_quote

    def produce(*args: Any, **kwargs: Any) -> dict[str, Any]:
        def delayed(path: Path, record: dict[str, Any]) -> None:
            if "capture" in record:
                clock = kwargs["clock"]
                kwargs["sleep"]((first_ms + 12_000 + offset - clock()) / 1000)
                patch.setattr(monitor, "_retain_direct_quote", retain)
            retain(path, record)

        first_ms = kwargs["clock"]()
        with monkeypatch.context() as patch:
            patch.setattr(monitor, "_retain_direct_quote", delayed)
            return run(*args, **kwargs)

    monkeypatch.setattr(monitor, "run_live_shadow", produce)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_log_reservation_bounds_publication_for_both_receipt_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    _slow_write(monkeypatch, offset)
    capture = _capture_multitick(tmp_path, natural="overlap", discovery="bitmap", refresh_blocks=1)
    result = replay.replay_forward([capture], MULTITICK_PIN)
    natural = result["natural_quote_validation"]
    burn = result["direct_quote_validation"]
    first = natural["comparisons"][0]
    assert first["quoted_at_ms"] < first["child_timestamp"] * 1000
    if offset >= 0:
        assert natural["matched_quotes"] == burn["matched_quotes"] == 2
        assert first["status"] == first["fixed_quote_status"] == "publication_unconfirmed"
        assert burn["comparisons"][0]["status"] == "publication_unconfirmed"
        assert not natural["within_threshold"] and not burn["within_threshold"]
        with pytest.raises(ValueError, match="timely"):
            replay.replay_forward([capture], MULTITICK_PIN, minimum_timely_bps=6667)
    else:
        assert natural["matched_quotes"] == burn["matched_quotes"] == 3
        assert replay.replay_forward([capture], MULTITICK_PIN, minimum_timely_bps=10000)
    assert first["published_by_ms"] == first["child_timestamp"] * 1000 + offset
    observed = result["observation"]
    assert observed["calculated_before_child"] == 3
    assert observed["publication_unconfirmed"] == int(offset >= 0)
    assert observed["timely_share_bps"] == (6666 if offset >= 0 else 10000)
    availability = result["windows"][0]["availability"]
    assert availability["minimum_lead_ms"] == -offset
    assert availability["minimum_calculation_lead_ms"] > 0
    assert availability["maximum_publication_delay_bound_ms"] >= (
        first["published_by_ms"] - first["quoted_at_ms"]
    )


def test_cross_window_boundary_counts_each_pool_once(tmp_path: Path) -> None:
    left = _capture(tmp_path, [(0, 0)])
    right = _capture(tmp_path, [(15_200, 1), (27_200, 2)], previous=left)
    report = replay.replay_forward([left, right], PIN, minimum_timely_bps=10000)
    observed = report["observation"]
    assert observed["all_pools_quoted_before_child"] == observed["parent_child_pairs"] == 2
    assert all(p["timely_parent_pairs"] == 2 for p in observed["by_pool"].values())
    assert report["windows"][0]["availability"]["timely_share_bps"] is None
    assert report["windows"][1]["availability"]["timely_share_bps"] == 10000
