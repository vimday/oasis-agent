"""An externally pinned fixed-size experiment over one or more complete capture windows."""

import hashlib
import json
from pathlib import Path

import pytest

from oasis_agent.fastpath.cl_tick_probe import UNIV4_E8CD99D0_POOL_ID as E8
from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI, parse_ladder_sizes
from scripts import replay_reth_forward as replay
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick


def test_named_natural_sizes_reproduce_precommitted_plan() -> None:
    sizes = parse_ladder_sizes("natural32")
    assert len(sizes) == len(set(sizes)) == 32
    assert set(STANDARD_SIZES_WEI) < set(sizes)
    assert tuple(sorted(sizes)) == sizes
    plan = multitick_ladder_plan(10**17, sizes, max_ticks_per_pool=16)
    # Freeze the complete preimage independently of the production ladder and its encoder.
    fixture = Path(__file__).parents[1] / "fixtures/reth_natural32_plan.json"
    expected = json.loads(fixture.read_bytes())
    payload = json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
    assert plan == {**expected, "plan_sha256": hashlib.sha256(payload).hexdigest()}
    assert parse_ladder_sizes(",".join(map(str, sizes))) == sizes
    with pytest.raises(ValueError):
        multitick_ladder_plan(10**17 + 1, sizes, max_ticks_per_pool=16)


def test_replay_guards_expected_contiguous_length(tmp_path: Path) -> None:
    left = _capture_multitick(tmp_path / "left", natural="swaps", last=2)
    right = _capture_multitick(tmp_path / "right", natural="swaps", first=3)
    with pytest.raises(ValueError, match="contiguous"):
        replay.replay_forward([left, right], MULTITICK_PIN, expected_contiguous_blocks=3)
    with pytest.raises(ValueError, match="contiguous"):
        replay.replay_forward([left], MULTITICK_PIN, expected_contiguous_blocks=360)
    for invalid in (True, 0, -1):
        with pytest.raises(ValueError, match="contiguous"):
            replay.replay_forward([left], MULTITICK_PIN, expected_contiguous_blocks=invalid)
    out = tmp_path / "refused.json"
    rc = replay.main(
        [
            "--shadow",
            str(left),
            "--out",
            str(out),
            "--expected-direct-plan-sha256",
            MULTITICK_PIN,
            "--require-natural-swaps",
            "--expected-contiguous-blocks",
            "360",
        ]
    )
    assert rc == 2 and not out.exists()


def test_actual_increment_requires_exact_published_fixed_level(tmp_path: Path) -> None:
    sizes = parse_ladder_sizes("natural32")
    pin = multitick_ladder_plan(10**17, sizes, max_ticks_per_pool=8)["plan_sha256"]
    amount = 3 * 10**16
    for delta in (0, 1):
        capture = _capture_multitick(
            tmp_path / str(delta),
            discovery="bitmap",
            sizes=sizes,
            natural="swaps",
            e8_amount_wei=amount + delta,
            refresh_blocks=1,
        )
        report = replay.replay_forward(
            [capture], pin, require_natural_swaps=True, expected_contiguous_blocks=4
        )
        gate = report["natural_quote_validation"]
        assert gate["within_threshold"] is (True if not delta else None)
        scan = gate["scan_coverage"]
        assert scan["blocks_scanned"] == 4
        assert scan["blocks_with_swaps"] == scan["blocks_with_targets"] == 3
        assert scan["manager_swaps"] == scan["manager_swap_transactions"] == 3
        assert scan["target_swap_transactions"] == scan["target_receipts_verified"] == 3
        assert scan["target_receipt_coverage_bps"] == 10_000
        assert scan["pools_with_swaps"] == scan["pools_with_buys"] == scan["target_pools"] == 3
        assert scan["pools_with_fixed_matches"] == 3 - delta
        assert report["direct_quote_validation"]["matched_quotes"] == 0
        coverage = gate["fixed_hit_coverage"]
        assert coverage["baseline"]["fixed_matches"] == 2
        assert coverage["additional"]["fixed_matches"] == 1 - delta
        assert coverage["combined"]["fixed_matches"] == 3 - delta
        e8 = next(row for row in gate["comparisons"] if row["pool_id"] == E8)
        assert e8["fixed_quote_status"] == ("amount_not_preissued" if delta else "available")
        assert e8["status"] == ("curve_paired" if delta else "matched")
        assert coverage["by_pool"][E8]["combined"]["fixed_matches"] == 1 - delta


def test_boundary_counts_once_and_never_bridges_gap(tmp_path: Path) -> None:
    left = _capture_multitick(tmp_path / "left", natural="swaps", last=2)
    right = _capture_multitick(tmp_path / "right", natural="swaps", first=2)
    result = replay.replay_forward([left, right], MULTITICK_PIN, expected_contiguous_blocks=4)
    window = result["observation"]
    assert window["observed_blocks"] == 4 and window["parent_child_pairs"] == 3
    assert window["quoted_before_child"] == 3 and window["late_quotes"] == 0
    assert window["by_pool"][E8]["timely_quotes_by_reth_wei"][str(5 * 10**16)] == 3
    assert window["contiguous"] is True
    coverage = result["natural_quote_validation"]["scan_coverage"]
    assert coverage["blocks_scanned"] == 4
    assert coverage["target_swaps"] == coverage["pools_with_fixed_matches"] == 3
    gap = _capture_multitick(tmp_path / "gap", natural="swaps", first=3)
    report = replay.replay_forward([left, gap], MULTITICK_PIN)
    assert report["observation"]["parent_child_pairs"] == 1
    assert report["observation"]["contiguous"] is False
    e8 = report["natural_quote_validation"]["comparisons"][-1]
    assert e8["fixed_quote_status"] == "missing_parent_capture"
    assert report["natural_quote_validation"]["within_threshold"] is None


def test_verified_replay_rejects_synthetic_headers_without_consensus_fields(tmp_path: Path) -> None:
    capture = _capture_multitick(tmp_path / "capture", natural="swaps")
    out = tmp_path / "refused.json"
    rc = replay.main(
        [
            "--shadow",
            str(capture),
            "--out",
            str(out),
            "--expected-direct-plan-sha256",
            MULTITICK_PIN,
            "--require-natural-swaps",
            "--expected-contiguous-blocks",
            "4",
            "--verify-mainnet-headers",
        ]
    )
    assert rc == 2 and not out.exists()
