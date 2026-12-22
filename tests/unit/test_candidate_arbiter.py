import sqlite3
from pathlib import Path

import pytest

from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterError,
    ArbiterIntegrityError,
    ArbiterLane,
    ArbiterPolicy,
    ArbitrationDecisionKind,
    ReservationStatus,
    UnifiedCandidateArbiter,
    check_replacement_fee_bump,
)

_DIGEST_A = "a" * 64
_DIGEST_B = "b" * 64
_DIGEST_C = "c" * 64


def _make_candidate(
    candidate_id: str,
    *,
    lane: ArbiterLane = ArbiterLane.FAST,
    chain_id: int = 8453,
    account: str = "0x1111111111111111111111111111111111111111",
    epoch_id: int = 1,
    block_number: int = 100,
    pools: frozenset[str] | None = None,
    anchor_token: str = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    principal_base_units: int = 10_000_000,
    capital_usd_micros: int = 10_000_000,
    net_profit_usd_micros: int = 100_000,
    ev_usd_micros: int = 80_000,
    revert_cost_usd_micros: int = 5_000,
    gas_limit: int = 250_000,
    priority_fee_per_gas_wei: int = 1_000_000,
) -> ArbiterCandidate:
    return ArbiterCandidate(
        candidate_id=candidate_id,
        lane=lane,
        chain_id=chain_id,
        account=account,
        epoch_id=epoch_id,
        block_number=block_number,
        block_hash="0x" + "1" * 64,
        pools=pools if pools is not None else frozenset({"0xpool1"}),
        route_ids=(f"route-{candidate_id}",),
        anchor_token=anchor_token,
        principal_base_units=principal_base_units,
        capital_usd_micros=capital_usd_micros,
        net_profit_usd_micros=net_profit_usd_micros,
        ev_usd_micros=ev_usd_micros,
        revert_cost_usd_micros=revert_cost_usd_micros,
        gas_limit=gas_limit,
        priority_fee_per_gas_wei=priority_fee_per_gas_wei,
    )


def test_symmetric_superseding_fast_to_slow_and_slow_to_fast() -> None:
    fast_acct = "0x1111111111111111111111111111111111111111"
    slow_acct = "0x2222222222222222222222222222222222222222"
    policy = ArbiterPolicy(
        global_cap_usd_micros=100_000_000,
        fast_lane_cap_usd_micros=50_000_000,
        slow_lane_cap_usd_micros=50_000_000,
        min_ev_improvement_usd_micros=1_000,
    )
    arbiter = UnifiedCandidateArbiter(policy)

    # FAST arrives first, SLOW supersedes with higher EV.
    d1 = arbiter.submit_candidate(
        _make_candidate("f1", lane=ArbiterLane.FAST, account=fast_acct, ev_usd_micros=50_000),
        current_epoch=1,
    )
    assert d1.kind == ArbitrationDecisionKind.ACCEPTED
    assert d1.accepted is True
    assert d1.execution_eligible is False

    # Too small improvement rejected.
    d_low = arbiter.submit_candidate(
        _make_candidate("s_low", lane=ArbiterLane.SLOW, account=slow_acct, ev_usd_micros=50_999),
        current_epoch=1,
    )
    assert d_low.kind == ArbitrationDecisionKind.REJECTED_LOWER_EV_CONFLICT
    assert not d_low.accepted

    d2 = arbiter.submit_candidate(
        _make_candidate("s1", lane=ArbiterLane.SLOW, account=slow_acct, ev_usd_micros=51_000),
        current_epoch=1,
    )
    assert d2.kind == ArbitrationDecisionKind.ACCEPTED_SUPERSEDED_INCUMBENT
    assert d2.superseded_ids == ("f1",)
    assert arbiter.get_status("f1") == ReservationStatus.SUPERSEDED

    # Now FAST supersedes SLOW back symmetrically.
    d3 = arbiter.submit_candidate(
        _make_candidate("f2", lane=ArbiterLane.FAST, account=fast_acct, ev_usd_micros=60_000),
        current_epoch=1,
    )
    assert d3.kind == ArbitrationDecisionKind.ACCEPTED_SUPERSEDED_INCUMBENT
    assert d3.superseded_ids == ("s1",)
    assert arbiter.get_status("s1") == ReservationStatus.SUPERSEDED

    m = arbiter.metrics()
    assert m.accepted_count == 3
    assert m.superseded_count == 2
    assert m.fast_superseded_by_slow == 1
    assert m.slow_superseded_by_fast == 1
    assert m.duplicate_bids_prevented == 1
    assert m.used_fast_usd_micros == 10_000_000
    assert m.used_slow_usd_micros == 0
    assert m.used_global_usd_micros == 10_000_000


def test_superseding_releases_incumbent_budget_and_inventory() -> None:
    fast_acct = "0x1111111111111111111111111111111111111111"
    slow_acct = "0x2222222222222222222222222222222222222222"
    policy = ArbiterPolicy(
        global_cap_usd_micros=100_000_000,
        fast_lane_cap_usd_micros=100_000_000,
        slow_lane_cap_usd_micros=100_000_000,
        inventory_caps_base_units={(8453, fast_acct, "usdc"): 100},
    )
    arbiter = UnifiedCandidateArbiter(policy)
    arbiter.submit_candidate(
        _make_candidate(
            "f1",
            lane=ArbiterLane.FAST,
            account=fast_acct,
            anchor_token="usdc",
            principal_base_units=100,
            capital_usd_micros=90_000_000,
            ev_usd_micros=10_000,
        ),
        current_epoch=1,
    )
    # Same account, same lane, full budget + inventory released by superseding f1.
    d2 = arbiter.submit_candidate(
        _make_candidate(
            "f2",
            lane=ArbiterLane.FAST,
            account=fast_acct,
            anchor_token="usdc",
            principal_base_units=100,
            capital_usd_micros=100_000_000,
            ev_usd_micros=20_000,
        ),
        current_epoch=1,
    )
    assert d2.kind == ArbitrationDecisionKind.ACCEPTED_SUPERSEDED_INCUMBENT
    # Disjoint pool exceeding global budget still rejected.
    d_global = arbiter.submit_candidate(
        _make_candidate(
            "s_over",
            lane=ArbiterLane.SLOW,
            account=slow_acct,
            pools=frozenset({"0xpool2"}),
            capital_usd_micros=1,
            ev_usd_micros=5_000,
        ),
        current_epoch=1,
    )
    assert d_global.kind == ArbitrationDecisionKind.REJECTED_GLOBAL_BUDGET
    assert arbiter.metrics().budget_conflicts_prevented == 1


def test_inflight_self_bid_prevention_and_nonce_lock() -> None:
    fast_acct = "0x1111111111111111111111111111111111111111"
    slow_acct = "0x2222222222222222222222222222222222222222"
    arbiter = UnifiedCandidateArbiter()

    arbiter.submit_candidate(
        _make_candidate("f1", lane=ArbiterLane.FAST, account=fast_acct, pools=frozenset({"0xp1"})),
        current_epoch=1,
    )
    arbiter.mark_submitted("f1", nonce=7, tx_hash_digest=_DIGEST_A)

    # Cannot cancel submitted reservation.
    with pytest.raises(ArbiterError):
        arbiter.cancel_reserved("f1")

    # Even with huge EV, opposite lane cannot self-bid on submitted pool.
    d_self = arbiter.submit_candidate(
        _make_candidate(
            "s1",
            lane=ArbiterLane.SLOW,
            account=slow_acct,
            pools=frozenset({"0xp1"}),
            ev_usd_micros=999_999_999,
        ),
        current_epoch=1,
    )
    assert d_self.kind == ArbitrationDecisionKind.REJECTED_SELF_BID_INFLIGHT

    # Same account on disjoint pool blocked by nonce lock.
    d_nonce = arbiter.submit_candidate(
        _make_candidate(
            "f2",
            lane=ArbiterLane.FAST,
            account=fast_acct,
            pools=frozenset({"0xp2"}),
        ),
        current_epoch=1,
    )
    assert d_nonce.kind == ArbitrationDecisionKind.REJECTED_NONCE_LOCKED

    # Transition to UNKNOWN preserves both pool and nonce locks.
    arbiter.mark_unknown("f1", reason="rpc timeout")
    d_self_u = arbiter.submit_candidate(
        _make_candidate(
            "s2",
            lane=ArbiterLane.SLOW,
            account=slow_acct,
            pools=frozenset({"0xp1"}),
            ev_usd_micros=999_999_999,
        ),
        current_epoch=1,
    )
    assert d_self_u.kind == ArbitrationDecisionKind.REJECTED_SELF_BID_INFLIGHT
    assert arbiter.metrics().unresolved_commitments_held == 1

    # Settling requires valid 64-char hex digest and releases locks.
    with pytest.raises(ValueError):
        arbiter.mark_settled("f1", reconciliation_digest="not-a-digest")
    arbiter.mark_settled("f1", reconciliation_digest=_DIGEST_B)
    assert arbiter.metrics().unresolved_commitments_held == 0

    d_after = arbiter.submit_candidate(
        _make_candidate("s3", lane=ArbiterLane.SLOW, account=slow_acct, pools=frozenset({"0xp1"})),
        current_epoch=1,
    )
    assert d_after.kind == ArbitrationDecisionKind.ACCEPTED


def test_disjoint_accounts_lane_budget_inventory_stale_and_nonpositive_ev() -> None:
    shared_acct = "0x1111111111111111111111111111111111111111"
    slow_acct = "0x2222222222222222222222222222222222222222"
    policy = ArbiterPolicy(
        global_cap_usd_micros=100,
        fast_lane_cap_usd_micros=30,
        slow_lane_cap_usd_micros=30,
        enforce_disjoint_lane_accounts=True,
        inventory_caps_base_units={(8453, slow_acct, "weth"): 50},
    )
    arbiter = UnifiedCandidateArbiter(policy)

    assert (
        arbiter.submit_candidate(_make_candidate("stale", epoch_id=1), current_epoch=2).kind
        == ArbitrationDecisionKind.REJECTED_STALE_EPOCH
    )
    assert (
        arbiter.submit_candidate(
            _make_candidate("neg", epoch_id=2, ev_usd_micros=0), current_epoch=2
        ).kind
        == ArbitrationDecisionKind.REJECTED_NONPOSITIVE_EV
    )

    assert (
        arbiter.submit_candidate(
            _make_candidate(
                "f1",
                lane=ArbiterLane.FAST,
                account=shared_acct,
                epoch_id=2,
                pools=frozenset({"0xp1"}),
                capital_usd_micros=20,
            ),
            current_epoch=2,
        ).kind
        == ArbitrationDecisionKind.ACCEPTED
    )
    assert (
        arbiter.submit_candidate(
            _make_candidate(
                "s_same_acct",
                lane=ArbiterLane.SLOW,
                account=shared_acct,
                epoch_id=2,
                pools=frozenset({"0xp2"}),
                capital_usd_micros=5,
            ),
            current_epoch=2,
        ).kind
        == ArbitrationDecisionKind.REJECTED_INVALID_ACCOUNT
    )
    assert (
        arbiter.submit_candidate(
            _make_candidate(
                "f_lane_over",
                lane=ArbiterLane.FAST,
                account=shared_acct,
                epoch_id=2,
                pools=frozenset({"0xp3"}),
                capital_usd_micros=15,
            ),
            current_epoch=2,
        ).kind
        == ArbitrationDecisionKind.REJECTED_LANE_BUDGET
    )
    assert (
        arbiter.submit_candidate(
            _make_candidate(
                "s_inv_over",
                lane=ArbiterLane.SLOW,
                account=slow_acct,
                epoch_id=2,
                pools=frozenset({"0xp4"}),
                anchor_token="weth",
                principal_base_units=51,
                capital_usd_micros=10,
            ),
            current_epoch=2,
        ).kind
        == ArbitrationDecisionKind.REJECTED_INVENTORY_CONFLICT
    )


def test_sqlite_persistence_halt_survival_and_tamper_detection(tmp_path: Path) -> None:
    db_path = tmp_path / "arbiter.sqlite"
    slow_acct = "0x2222222222222222222222222222222222222222"

    with UnifiedCandidateArbiter(db_path=db_path) as arbiter:
        arbiter.submit_candidate(
            _make_candidate("u1", lane=ArbiterLane.FAST, pools=frozenset({"0xp1"})),
            current_epoch=1,
        )
        arbiter.mark_submitted("u1", nonce=0, tx_hash_digest=_DIGEST_A)
        arbiter.mark_unknown("u1", reason="pending receipt")
        arbiter.halt("manual safety stop")

    # Reload across restart: HALT and UNKNOWN lock both survive.
    with UnifiedCandidateArbiter(db_path=db_path) as reloaded:
        assert reloaded.is_halted is True
        assert reloaded.metrics().unresolved_commitments_held == 1
        assert reloaded.metrics().used_fast_usd_micros == 10_000_000
        d_halted = reloaded.submit_candidate(
            _make_candidate("s_halt", lane=ArbiterLane.SLOW, account=slow_acct),
            current_epoch=1,
        )
        assert d_halted.kind == ArbitrationDecisionKind.REJECTED_HALTED

        with pytest.raises(ValueError):
            reloaded.clear_halt_with_operator_audit("op-1", "bad-digest")
        reloaded.clear_halt_with_operator_audit("op-1", _DIGEST_C)
        assert reloaded.is_halted is False

        d_locked = reloaded.submit_candidate(
            _make_candidate(
                "s_locked",
                lane=ArbiterLane.SLOW,
                account=slow_acct,
                pools=frozenset({"0xp1"}),
            ),
            current_epoch=1,
        )
        assert d_locked.kind == ArbitrationDecisionKind.REJECTED_SELF_BID_INFLIGHT

    # Tamper a row without updating row_digest -> fail closed on reload.
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE reservations SET ev_usd_micros = '999999999' WHERE candidate_id = 'u1'")
    conn.commit()
    conn.close()

    with pytest.raises(ArbiterIntegrityError):
        UnifiedCandidateArbiter(db_path=db_path)


def test_replacement_fee_bump_and_strict_int_validation() -> None:
    assert check_replacement_fee_bump(100, 1000, 110, 1100, min_bump_bps=1000) is True
    assert check_replacement_fee_bump(100, 1000, 109, 1100, min_bump_bps=1000) is False
    assert check_replacement_fee_bump(100, 1000, 110, 1099, min_bump_bps=1000) is False
    assert check_replacement_fee_bump(100, 1000, 115, 1150, min_bump_bps=1500) is True
    with pytest.raises(TypeError):
        check_replacement_fee_bump(True, 1000, 110, 1100)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _make_candidate("bad", ev_usd_micros=10.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _make_candidate("bad_bool", capital_usd_micros=False)
