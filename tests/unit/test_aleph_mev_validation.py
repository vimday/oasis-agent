"""Offline unit tests for scripts/run_aleph_mev_validation.py."""

from pathlib import Path

import pytest

from oasis_agent.fastpath.base_log_state import BASE_CHAIN_ID
from oasis_agent.fastpath.pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode
from scripts.run_aleph_mev_validation import (
    _encode_shadow_intent,
    build_live_shadow_policies,
    run_hardware_stress,
)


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


def test_encode_shadow_intent_uses_validity_field() -> None:
    tok_a = "0x" + "00" * 19 + "0a"
    tok_b = "0x" + "00" * 19 + "0b"
    p1 = "0x" + "00" * 18 + "0101"
    p2 = "0x" + "00" * 18 + "0102"
    pools = {
        p1: PoolNode(
            BASE_CHAIN_ID, p1, PoolKind.V2, tok_a, tok_b, 18, 18, 3000, reserve0=100, reserve1=100
        ),
        p2: PoolNode(
            BASE_CHAIN_ID, p2, PoolKind.V2, tok_b, tok_a, 18, 18, 3000, reserve0=100, reserve1=100
        ),
    }
    cand = CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=tok_a,
        hops=(
            CycleHop(p1, PoolKind.V2, tok_a, tok_b, 10, 11),
            CycleHop(p2, PoolKind.V2, tok_b, tok_a, 11, 12),
        ),
        optimal_amount_in=10,
        amount_out=12,
        gas_cost_in_base=1,
        l1_fee_in_base=0,
        net_profit=1,
    )
    digest = _encode_shadow_intent(
        cand=cand,
        pools_by_id=pools,
        block_number=73_846_627,
        timestamp_ms=1_798_000_000_000,
        nonce=1,
    )
    assert len(digest) == 64
    assert all(ch in "0123456789abcdef" for ch in digest)
