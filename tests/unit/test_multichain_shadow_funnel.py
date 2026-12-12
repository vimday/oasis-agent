"""The candidate funnel and the topology/economics split of the multichain block shadow."""

from pathlib import Path

import pytest

from oasis_agent.fastpath import multichain_shadow as scanner
from oasis_agent.fastpath.block_snapshot import SnapshotCoverage
from oasis_agent.fastpath.pool_graph import (
    CycleCandidate,
    CycleHop,
    CycleScanReport,
    CycleSizingResidual,
    PoolKind,
    PoolNode,
)
from oasis_agent.fastpath.quote_error import ModelErrorTable, load_error_table

CHAIN = scanner.CHAINS["base"]
NATIVE = CHAIN.native
STABLE = CHAIN.stable
POOL_A = "0x" + "a1" * 20
POOL_B = "0x" + "b2" * 20
PRICE = 2_000 * 10**6
KNOWN_VENUES = {POOL_A: "aerodrome_v2", POOL_B: "aerodrome_v2"}


def _node(pool_id: str) -> PoolNode:
    return PoolNode(CHAIN.chain_id, pool_id, PoolKind.V2, NATIVE, STABLE, 18, 6, 3_000, 1)


def _candidate(pools: tuple[str, ...], net: int) -> CycleCandidate:
    hops = tuple(
        CycleHop(pool_id, PoolKind.V2, NATIVE, STABLE, 10**15, 10**15) for pool_id in pools
    )
    return CycleCandidate(
        chain_id=CHAIN.chain_id,
        base_token=NATIVE,
        hops=hops,
        optimal_amount_in=10**15,
        amount_out=10**15 + net,
        gas_cost_in_base=1,
        l1_fee_in_base=0,
        net_profit=net,
    )


def _report(
    candidates: tuple[CycleCandidate, ...],
    residuals: tuple[CycleSizingResidual, ...] | None = (),
) -> CycleScanReport:
    return CycleScanReport(
        candidates=candidates,
        cycles_evaluated=len(candidates),
        elapsed_ns=1,
        sizing_residuals=residuals,
    )


def _residual(base_token: str, upper: int) -> CycleSizingResidual:
    return CycleSizingResidual(
        chain_id=CHAIN.chain_id,
        base_token=base_token,
        pool_ids=(POOL_A, POOL_B),
        min_amount_in=1,
        max_amount_in=10**18,
        net_profit_upper=upper,
    )


def _run(
    monkeypatch,
    reports,
    *,
    price: int | None,
    venues: dict[str, str] | None,
    error_table: ModelErrorTable | None = None,
):
    """Scan with one report per anchor; a shorter list repeats its last report."""
    queue = list(reports)
    last: list[CycleScanReport] = []

    def fake_scan(pools, base_tokens, **kwargs):
        if queue:
            last.append(queue.pop(0))
        return last[-1]

    monkeypatch.setattr(scanner, "scan_cycles", fake_scan)
    monkeypatch.setattr(scanner, "native_price_in_stable", lambda chain, nodes: price)
    nodes = {POOL_A: _node(POOL_A), POOL_B: _node(POOL_B)}
    return scanner.scan_outcome(CHAIN, nodes, 0, None, venues=venues, error_table=error_table)


def test_every_candidate_carries_a_disposition_and_a_verification_level(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 5),)), _report(())],
        price=PRICE,
        venues=KNOWN_VENUES,
    )
    (candidate,) = outcome.candidates
    assert candidate["disposition"] == scanner.Disposition.QUOTED.value
    assert candidate["verification"] == scanner.Disposition.MODEL_ONLY.value
    assert candidate["net_native_wei"] == "5"


def test_an_unpriceable_anchor_is_reported_and_never_scanned_with_a_guessed_cost(
    monkeypatch,
) -> None:
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 5),))],
        price=None,
        venues=KNOWN_VENUES,
    )
    (candidate,) = outcome.candidates
    assert candidate["anchor"] == NATIVE
    assert outcome.unpriced_anchors == [STABLE]
    assert all(row["anchor"] != STABLE for row in outcome.candidates)


def test_an_unmodelled_fee_venue_is_unknown_cost_not_a_modelled_fee(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 5),)), _report(())],
        price=PRICE,
        venues={POOL_A: "camelot_v2", POOL_B: "aerodrome_v2"},
    )
    (candidate,) = outcome.candidates
    assert candidate["disposition"] == scanner.Disposition.UNKNOWN_COST.value


def test_without_a_venue_map_no_fee_model_is_asserted(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 5),)), _report(())],
        price=PRICE,
        venues=None,
    )
    assert outcome.candidates[0]["disposition"] == scanner.Disposition.UNKNOWN_COST.value


def test_a_partial_venue_map_does_not_assert_a_fee_for_the_missing_pool(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 5),)), _report(())],
        price=PRICE,
        venues={POOL_A: "aerodrome_v2"},
    )
    assert outcome.candidates[0]["disposition"] == scanner.Disposition.UNKNOWN_COST.value


def test_unresolved_sizing_intervals_are_counted_and_bounded_per_asset(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [
            _report(
                (_candidate((POOL_A, POOL_B), 5),),
                (_residual(NATIVE, 11), _residual(NATIVE, 3)),
            ),
            _report(()),
        ],
        price=PRICE,
        venues=KNOWN_VENUES,
    )
    assert outcome.sizing_residuals == 2
    assert outcome.missed_net_upper_by_asset == {NATIVE: 11}


def test_a_scan_without_residual_coverage_is_refused(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="sizing residuals"):
        _run(
            monkeypatch,
            [_report((_candidate((POOL_A, POOL_B), 5),), None)],
            price=PRICE,
            venues=KNOWN_VENUES,
        )


def test_topology_is_rotation_canonical_and_direction_preserving() -> None:
    assert scanner.topology_key((POOL_A, POOL_B)) == scanner.topology_key((POOL_B, POOL_A))
    assert scanner.topology_key((POOL_A, POOL_B)) != scanner.topology_key((POOL_B, POOL_A))[::-1]
    with pytest.raises(ValueError, match="at least one pool"):
        scanner.topology_key(())


def test_same_topology_with_different_economics_stays_two_candidates(monkeypatch) -> None:
    outcome = _run(
        monkeypatch,
        [
            _report(
                (
                    _candidate((POOL_A, POOL_B), 5),
                    _candidate((POOL_B, POOL_A), 9),
                )
            ),
            _report(()),
        ],
        price=PRICE,
        venues=KNOWN_VENUES,
    )
    assert len(outcome.candidates) == 2
    assert outcome.topology_groups == 1
    assert {c["net"] for c in outcome.candidates} == {"5", "9"}


def test_the_retained_scan_entry_point_keeps_its_shape(monkeypatch) -> None:
    queue = [_report((_candidate((POOL_A, POOL_B), 5),))]
    monkeypatch.setattr(scanner, "scan_cycles", lambda pools, base_tokens, **kwargs: queue.pop(0))
    monkeypatch.setattr(scanner, "native_price_in_stable", lambda chain, nodes: None)
    found, evaluated, elapsed = scanner.scan(CHAIN, {POOL_A: _node(POOL_A)}, 0, None)
    assert (len(found), evaluated, elapsed) == (1, 1, 1)


def test_every_disposition_names_the_path_that_produces_it() -> None:
    assert set(scanner.DISPOSITION_PRODUCERS) == set(scanner.Disposition)


def test_scan_outcome_wires_quote_error_screening(monkeypatch) -> None:
    table_path = (
        Path(__file__).parents[2] / "docs/verification/fixtures/l2_model_error_bound_20261203.json"
    )
    unbounded = load_error_table(table_path)
    outcome = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 100),)), _report(())],
        price=PRICE,
        venues=KNOWN_VENUES,
        error_table=unbounded,
    )
    assert outcome.screening_summary is not None
    assert outcome.screening_summary.not_estimable == 1
    assert outcome.screening_summary.timely_rate == "not_estimable"
    assert outcome.candidates[0]["screening"]["status"] == "not_estimable"

    # With an owner-registered bound, conservative screening separates positive vs rejected.
    raw = unbounded.model_dump(mode="json")
    raw["classes"]["aerodrome_v2"]["error_bound_pips"] = 100_000  # 10% per hop -> 20% for 2 hops
    bounded = ModelErrorTable.model_validate(raw)
    outcome_bounded = _run(
        monkeypatch,
        [_report((_candidate((POOL_A, POOL_B), 100),)), _report(())],
        price=PRICE,
        venues=KNOWN_VENUES,
        error_table=bounded,
    )
    # model_gross = 100, combined bound = 200_000 pips (20%) -> lower_gross = 80 > cost 1
    assert outcome_bounded.candidates[0]["screening"]["status"] == "positive"
    assert outcome_bounded.candidates[0]["screening"]["lower_gross"] == "80"
    assert outcome_bounded.screening_summary is not None
    assert outcome_bounded.screening_summary.positives == 1


def test_head_snapshot_tracker_records_gaps_and_supersedes_on_reorg() -> None:
    tracker = scanner.HeadSnapshotTracker(CHAIN.chain_id, "base_main")
    cov_ok = SnapshotCoverage(
        pages_expected=2,
        pages_read=2,
        ticks_expected=4,
        ticks_read=4,
        fee_read=True,
        source_conflict=False,
        note="complete",
    )
    cov_trunc = SnapshotCoverage(
        pages_expected=2,
        pages_read=2,
        ticks_expected=20,
        ticks_read=16,
        fee_read=True,
        source_conflict=False,
        note="truncated",
    )
    h10 = "0x" + "10" * 32
    h11a = "0x" + "11" * 32
    h11b = "0x" + "1b" * 32
    root = "0x" + "aa" * 32
    req = ("a" * 64,)
    resp = ("b" * 64,)

    _, sup1 = tracker.record_head(
        head={"number": hex(10), "hash": h10, "parentHash": "0x" + "09" * 32, "stateRoot": root},
        received_unix_ns=1_000,
        request_digests=req,
        response_digests=resp,
        coverage=cov_ok,
    )
    assert sup1 == ()

    _, sup2 = tracker.record_head(
        head={"number": hex(11), "hash": h11a, "parentHash": h10, "stateRoot": root},
        received_unix_ns=2_000,
        request_digests=req,
        response_digests=resp,
        coverage=cov_trunc,
    )
    assert sup2 == ()

    # Conflicting hash at height 11 triggers reorg detection and supersedes h11a.
    _, sup3 = tracker.record_head(
        head={"number": hex(11), "hash": h11b, "parentHash": h10, "stateRoot": root},
        received_unix_ns=3_000,
        request_digests=req,
        response_digests=resp,
        coverage=cov_ok,
    )
    assert [item.block_hash for item in sup3] == [h11a]
    summary = tracker.summary()
    assert summary["reorg_count"] == 1
    assert summary["head_height"] == 11
    assert summary["head_hash"] == h11b
    assert summary["snapshot_statuses"] == {"complete": 2, "truncated_ticks": 1}
