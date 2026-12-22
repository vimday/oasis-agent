"""Offline unit tests for scripts/run_aleph_mev_validation.py."""

from pathlib import Path

import pytest

from scripts.run_aleph_mev_validation import build_live_shadow_policies, run_hardware_stress


def test_build_live_shadow_policies_bounds_free_budget() -> None:
    policies = build_live_shadow_policies(300)
    by_source = {p.source: p for p in policies}
    assert by_source["ws"].max_requests == 4
    assert by_source["seed"].max_requests == 10
    assert by_source["fee"].max_requests == 300 // 8 + 4
    assert by_source["audit"].max_requests == (300 // 32 + 2) * 3
    for name in ("seed", "fee", "audit"):
        assert by_source[name].min_interval_ms == 250


def test_build_live_shadow_policies_rejects_invalid_heads() -> None:
    with pytest.raises(ValueError, match="positive integer"):
        build_live_shadow_policies(0)
    with pytest.raises(ValueError, match="positive integer"):
        build_live_shadow_policies(-5)


def test_run_hardware_stress_offline_parity_and_schema(tmp_path: Path) -> None:
    out_dir = tmp_path / "aleph_stress"
    summary = run_hardware_stress(out_dir=out_dir, blocks=20, iterations=5)
    assert summary["schema"] == "oasis.aleph-mev-validation.v1"
    assert summary["mode"] == "hardware_stress"
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False
    assert summary["usd"] == 0
    assert summary["ffi_benchmark"]["resident_batch_zero_wei_parity"] is True
    assert summary["ffi_benchmark"]["combo_zero_wei_parity"] is True
    assert summary["dual_path_isolation_stress"]["unpinned"]["blocks"] == 20
    assert summary["dual_path_isolation_stress"]["pinned_core_0"]["blocks"] == 20
    assert (out_dir / "summary.json").is_file()
