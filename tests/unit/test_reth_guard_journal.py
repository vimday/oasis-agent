"""Offline end-to-end safety tests, including durable admission and transport cutoffs."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.inventory_regime import InventoryRiskPolicy
from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME, SAFETY_NAME, ShadowJournal
from oasis_agent.fastpath.reth_recovery import InventoryProbe
from oasis_agent.fastpath.reth_safety import seal_reth_report, validated_reth_summary
from oasis_agent.fastpath.reth_shadow_monitor import (
    VirtualInventoryLedger,
    evaluate_inventory_probe,
)
from oasis_agent.fastpath.shadow_guard import GuardState, advance_guard
from scripts import run_reth_burn_live_shadow
from scripts.run_reth_burn_live_shadow import STOP_FILE_NAME, run_live_shadow

from .test_reth_shadow_monitor import (
    EXCHANGE_RATE,
    FEE_HIGH,
    FEE_LOW,
    RPC_URL,
    SMALL_BURN,
    TRACKED,
    FakeLiveNode,
    _bhash,
    _header,
    _raw_burn_log,
    _write_panel,
)

FIRST = 26_700_100


def _window(
    root: Path,
    name: str,
    numbers: list[int],
    *,
    original: str | None = None,
    depleted: set[int] | None = None,
    skew: int = 1,
    parent: str | None = None,
    stop_during: str | None = None,
    repeat_tx: bool = False,
    maintenance: int | None = None,
    cheap: set[int] | None = None,
    collateral: dict[int, int] | None = None,
    sizes: dict[int, int] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    lots = sizes or {}
    low = cheap or set()
    output = root / name
    heads = [_header(n, FEE_LOW if n == maintenance or n in low else FEE_HIGH) for n in numbers]
    if parent:
        heads[0]["parentHash"] = parent

    def trigger(_index: int, method: str, _args: list[Any]) -> None:
        if method == stop_during:
            (output / STOP_FILE_NAME).touch()

    node = FakeLiveNode(
        output,
        heads=heads,
        logs_by_block={
            n: [
                _raw_burn_log(
                    n, _bhash(n), TRACKED, lots.get(n, SMALL_BURN), FIRST if repeat_tx else n
                )
            ]
            for n in numbers
            if n != maintenance and lots.get(n, SMALL_BURN)
        },
        multicall_over={
            **{n - 1: {"total_collateral": amount} for n, amount in (collateral or {}).items()},
            **{n - 1: {"total_collateral": 0} for n in (depleted or set())},
        },
        max_requests=60,
        on_call=trigger,
    )

    def now() -> datetime:
        head = heads[max(0, min(node.head_idx, len(heads)) - 1)]
        return datetime.fromtimestamp(int(head["timestamp"], 16) + skew, UTC)

    report = run_live_shadow(
        _write_panel(root),
        output,
        rpc_url=RPC_URL,
        max_blocks=len(set(numbers)),
        max_requests=60,
        http_post=node,
        now=now,
        clock=lambda: 1_766_500_000_000,
        min_interval_ms=0,
        poll_interval_s=0,
        enable_split_routing=False,
        resume_safety=root / original / JOURNAL_NAME if original else None,
        emit_line=lambda _: None,
        **kwargs,
    )
    assert (
        validated_reth_summary(json.loads((output / SAFETY_NAME).read_bytes())) == report["safety"]
    )
    assert report["requests_used"] == len(node.calls)
    return report


def test_depletion_blocks_whole_block_then_recovers_only_on_fourth_clean_head(
    tmp_path: Path,
) -> None:
    numbers = list(range(FIRST, FIRST + 6))
    full = _window(tmp_path, "full", numbers, depleted={FIRST + 1})
    assert full["fault"] is None
    entries = [row["safety"] for row in full["blocks"]]
    assert [a["after"]["status"] for a in entries] == [
        "active",
        "halted",
        "recovering",
        "recovering",
        "active",
        "active",
    ]
    assert [a["admitted"] for a in entries] == [True, False, False, False, False, True]
    assert "collateral_depleted" in entries[1]["faults"]
    assert entries[1]["candidate_attribution"]["trade_count"] == 1
    for block in full["blocks"][1:5]:
        row = block["burn_comparisons"][0]
        assert row["virtual_fill_applied"] is False
        assert row["virtual_fill_profit_wei"] == "0"
        assert block["ledger_after"] == full["blocks"][0]["ledger_after"]
        assert block["rebalance"]["executed"] is False
    summary = full["safety"]
    assert summary["blocked_blocks"] == 4
    assert summary["trade_count"] == full["summary"]["virtual_fills_applied"] == 2
    assert sum(int(t["net_profit_wei"]) for t in summary["recent_trades"]) == int(
        summary["net_profit_wei"]
    )
    assert int(summary["mark_wei"]) == EXCHANGE_RATE
    assert summary["inventory_reth_wei"] == str(
        VirtualInventoryLedger().reth_balance_wei - 2 * SMALL_BURN
    )

    first = _window(tmp_path, "run", numbers[:3], depleted={FIRST + 1})
    assert first["safety"]["healthy_streak"] == 1
    second = _window(tmp_path, "next", numbers[3:], original="run")
    assert second["summary"]["virtual_ledger_start"] == first["summary"]["virtual_ledger_end"]
    assert second["summary"]["virtual_ledger_end"] == full["summary"]["virtual_ledger_end"]
    excluded = {"report_sha256", "journal_sha256"}  # independent RPC evidence windows
    assert {k: v for k, v in second["safety"].items() if k not in excluded} == {
        k: v for k, v in summary.items() if k not in excluded
    }


@pytest.mark.parametrize("skew", [-1, 37])
def test_stale_or_future_head_never_advances_the_book(tmp_path: Path, skew: int) -> None:
    report = _window(tmp_path, "stale", [FIRST], skew=skew)
    assert "stale_head" in report["safety"]["reasons"]
    assert report["safety"]["trade_count"] == 0
    assert report["summary"]["virtual_ledger_start"] == report["summary"]["virtual_ledger_end"]


def test_gap_duplicate_poll_post_state_and_regression(tmp_path: Path) -> None:
    first = _window(tmp_path, "first", [FIRST, FIRST, FIRST + 2, FIRST + 3])
    assert first["safety"]["blocks"] == 3 and first["safety"]["healthy_streak"] == 1
    assert first["safety"]["reasons"] == ["coverage_gap"]
    post = _window(tmp_path, "post", [FIRST], pricing_mode="block")
    assert "post_state_only" in post["safety"]["reasons"]
    assert post["safety"]["trade_count"] == 0
    regressed = _window(tmp_path, "regressed", [FIRST + 2], original="first")
    assert regressed["fault"]["error_type"] == "StaleHead"
    assert regressed["safety"]["status"] == "locked"


@pytest.mark.parametrize("method", ["eth_call", "eth_getLogs"])
def test_operator_stop_mid_observation_is_sticky(tmp_path: Path, method: str) -> None:
    report = _window(tmp_path, "original", [FIRST], stop_during=method)
    assert report["safety"]["status"] == "stopped"
    assert report["safety"]["trade_count"] == 0
    assert report["requests_used"] == (3 if method == "eth_call" else 4)
    (tmp_path / "original" / STOP_FILE_NAME).unlink()
    again = _window(tmp_path, "next", [FIRST + 1], original="original")
    assert again["requests_used"] == 0
    assert again["safety"] == report["safety"]


def test_reorg_across_windows_latches_before_state_reads(tmp_path: Path) -> None:
    first = _window(tmp_path, "original", [FIRST])
    bad = _window(tmp_path, "fork", [FIRST + 1], parent=_bhash(FIRST - 1), original="original")
    assert bad["fault"]["error_type"] == "ReorgDetected"
    assert bad["requests_used"] == 2
    assert bad["safety"]["inventory_reth_wei"] == first["safety"]["inventory_reth_wei"]
    assert bad["safety"]["status"] == "locked"
    again = _window(tmp_path, "next", [FIRST + 1], original="original")
    assert again["requests_used"] == 0
    assert again["safety"] == bad["safety"]


@pytest.mark.parametrize("damage", ["payload", "truncate", "cursor", "config", "missing"])
def test_restart_refuses_corrupt_or_substituted_journal(tmp_path: Path, damage: str) -> None:
    _window(tmp_path, "original", [FIRST, FIRST + 1])
    path = tmp_path / "original" / JOURNAL_NAME
    if damage == "missing":
        path.unlink()
    else:
        db = sqlite3.connect(path)
        with db:
            if damage == "payload":
                db.execute("UPDATE events SET body=? WHERE seq=1", (b"{}",))
            elif damage == "truncate":
                db.execute("DELETE FROM events WHERE seq=2")
            elif damage == "cursor":
                db.execute("DELETE FROM cursor")
        db.close()
    with pytest.raises(ValueError, match="journal"):
        _window(
            tmp_path,
            "next",
            [FIRST + 2],
            original="original",
            minipool_count=2 if damage == "config" else 1,
        )
    assert not list((tmp_path / "next" / "rpc").iterdir())


def test_exclusive_writer_and_terminal_state_are_durable(tmp_path: Path) -> None:
    def open_book(*, resume: bool) -> ShadowJournal:
        return ShadowJournal(
            tmp_path / JOURNAL_NAME,
            resume=resume,
            initial=VirtualInventoryLedger(),
            policy=InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18),
            configuration={},
        )

    journal = open_book(resume=False)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            open_book(resume=True)
        journal.lock("operator_stop", stop=True)
    finally:
        journal.close()
    other = open_book(resume=True)
    try:
        assert other.book.guard.status == "stopped"
    finally:
        other.close()


def test_neutral_observation_resets_probation_and_integrity_is_permanent() -> None:
    guard = advance_guard(GuardState(), faults=("negative_net",), healthy=False)
    probation = advance_guard(guard, faults=(), healthy=True)
    assert probation.healthy_streak == 1
    assert advance_guard(probation, faults=(), healthy=False) == guard
    locked = advance_guard(probation, faults=("ledger_mismatch",), healthy=False, hard=True)
    for _ in range(5):
        assert advance_guard(locked, faults=(), healthy=True) == locked


@pytest.mark.parametrize("field", ["gas_cost_wei", "inventory_basis_delta_wei", "net_profit_wei"])
def test_console_rejects_resealed_incoherent_trade(tmp_path: Path, field: str) -> None:
    report = _window(tmp_path, "trade", [FIRST])["safety"]
    row = report["recent_trades"][0]
    row[field] = str(int(row[field]) + 1)
    del report["report_sha256"]
    with pytest.raises(ValueError):
        validated_reth_summary(seal_reth_report(report))


def test_same_transaction_new_block_is_not_a_second_burn_after_restart(tmp_path: Path) -> None:
    initial = _window(tmp_path, "original", [FIRST])
    report = _window(tmp_path, "fork", [FIRST + 1], original="original", repeat_tx=True)
    assert report["safety"]["status"] == "locked"
    assert report["safety"]["reasons"] == ["replayed_evidence"]
    assert report["safety"]["trade_count"] == 1
    assert report["summary"]["virtual_ledger_end"] == initial["summary"]["virtual_ledger_end"]
    assert report["summary"]["counterfactual_realized_virtual_profit_wei"] == "0"


def test_bad_model_output_locks_without_logging_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise ValueError("raw provider bytes must stay out of public reports")

    monkeypatch.setattr(run_reth_burn_live_shadow, "evaluate_live_block", fail)
    report = _window(tmp_path, "invalid", [FIRST])
    assert report["safety"]["reasons"] == ["invalid_observation"]
    assert report["safety"]["status"] == "locked"
    assert "raw provider" not in json.dumps(report)
    assert _window(tmp_path, "next", [FIRST + 1], original="invalid")["requests_used"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"observed_at": 0},
        {"mark_wei": "1000 "},
        {"evidence_sha256": "bad"},
        {"observed_transactions": []},
        {"faults": ["coverage_gap"], "healthy": True},
        {"faults": ["coverage_gap"], "healthy": False},
        {"pricing_block": FIRST + 1},
    ],
)
def test_reducer_checks_evidence_independently_of_record_hash(
    tmp_path: Path, change: dict[str, object]
) -> None:
    _window(tmp_path, "original", [FIRST])
    db = sqlite3.connect(tmp_path / "original" / JOURNAL_NAME)
    try:
        event = json.loads(db.execute("SELECT body FROM events WHERE seq=1").fetchone()[0])
    finally:
        db.close()
    journal = ShadowJournal(
        tmp_path / JOURNAL_NAME,
        resume=False,
        initial=VirtualInventoryLedger(),
        policy=InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18),
        configuration={},
    )
    try:
        assert journal.book.replay(event).count == 1
        with pytest.raises(ValueError):
            journal.book.replay({**event, **change})
    finally:
        journal.close()


@pytest.mark.parametrize("code", ["operator_stop", "integrity_failure"])
def test_terminal_reasons_cannot_become_recoverable(code: str) -> None:
    with pytest.raises(ValueError):
        advance_guard(GuardState(), faults=(code,), healthy=False)
    with pytest.raises(ValueError):
        GuardState("recovering", (code,), 1)


def test_low_fee_replenishment_preserves_next_high_fee_burn_across_restart(tmp_path: Path) -> None:
    # Fill the unrebalanced window at 0.45 gwei. The next head costs 0.05 gwei.
    first = _window(tmp_path, "run", list(range(FIRST, FIRST + 8)))
    assert first["safety"]["trade_count"] == first["safety"]["max_unrebalanced_fills"] == 8
    paid = first["safety"]["recent_trades"][-1]["gas_cost_wei"]
    cheap = FIRST + 8
    refill = _window(tmp_path, "low", [cheap], original="run", maintenance=cheap)
    assert refill["summary"]["virtual_rebalances_count"] == 1
    assert refill["safety"]["next_burn_reserve_wei"] == paid
    assert int(refill["safety"]["inventory_eth_wei"]) > int(paid)
    after = _window(tmp_path, "high", list(range(cheap + 1, cheap + 9)), original="run")
    assert after["summary"]["virtual_rebalances_count"] == 0
    assert after["safety"]["trade_count"] == 16
    assert len(after["safety"]["recent_trades"]) == 12
    assert after["safety"]["blocked_blocks"] == 0
    assert after["safety"]["status"] == "active"


# Both quantities are fixed before the run. The small lot cannot pay for gas.
PROBE = 9 * 10**16
TINY = 10**14


def test_verified_opening_probe_isolates_one_miss_only_across_restart(tmp_path: Path) -> None:
    numbers = list(range(FIRST, FIRST + 5))
    lots = {numbers[i]: TINY for i in (0, 2, 3)}
    first = _window(tmp_path, "start", numbers[:3], sizes=lots, probe_size_reth_wei=PROBE)
    assert first["fault"] is None
    rows = first["blocks"]
    assert [b["safety"]["admitted"] for b in rows] == [False, True, False]
    assert first["summary"]["virtual_ledger_start"] == rows[0]["ledger_after"]
    assert rows[2]["ledger_after"] == rows[1]["ledger_after"]
    proof = first["safety"]["recovery"]
    assert proof["action"] == "candidate_rejected"
    assert proof["candidate_reasons"] == ["no_positive_ev"]
    assert proof["candidate_rejections"] == 2
    assert proof["confirmed_halts"] == proof["recoveries"] == 0
    assert 0 < int(proof["probe_ev_wei"]) <= int(proof["probe_net_wei"])
    assert first["safety"]["status"] == "active"
    assert first["safety"]["trade_count"] == 1
    assert first["safety"]["blocked_blocks"] == 2
    again = _window(
        tmp_path, "next", numbers[3:], original="start", sizes=lots, probe_size_reth_wei=PROBE
    )
    assert again["blocks"][0]["safety"]["after"]["status"] == "halted"
    assert again["safety"]["recovery"]["confirmed_halts"] == 1
    assert again["safety"]["healthy_streak"] == 1
    assert again["safety"]["trade_count"] == 1
    assert again["safety"]["recovery"]["candidate_rejections"] == 2


def test_evidence_switch_restarts_streak_and_never_posts_a_probe(tmp_path: Path) -> None:
    numbers = list(range(FIRST, FIRST + 6))
    lots = dict.fromkeys(numbers[2:5], 0)
    first = _window(
        tmp_path, "start", numbers[:3], depleted={FIRST}, sizes=lots, probe_size_reth_wei=PROBE
    )
    assert first["blocks"][1]["safety"]["recovery"]["evidence"] == "inventory"
    assert first["safety"]["healthy_streak"] == 1
    assert first["safety"]["recovery"]["evidence"] == "probe"
    again = _window(
        tmp_path, "next", numbers[3:], original="start", sizes=lots, probe_size_reth_wei=PROBE
    )
    rows = again["blocks"]
    assert [b["safety"]["recovery"]["action"] for b in rows] == [
        "recovering",
        "restored",
        "admitted",
    ]
    assert rows[1]["ledger_after"] == first["summary"]["virtual_ledger_start"]
    assert again["safety"]["trade_count"] == 1
    assert again["safety"]["blocked_blocks"] == 5
    assert again["safety"]["recovery"]["recoveries"] == 1


def test_funded_but_negative_probe_cannot_clear_its_own_halt(tmp_path: Path) -> None:
    levels = list(range(FIRST, FIRST + 4))
    result = _window(tmp_path, "negative", levels, sizes={FIRST: 0}, probe_size_reth_wei=SMALL_BURN)
    report = result["safety"]
    probe = report["recovery"]
    assert int(probe["probe_ev_wei"]) < 0 < int(probe["probe_net_wei"])
    assert report["reasons"] == ["probe_unprofitable"]
    assert report["healthy_streak"] == report["trade_count"] == probe["recoveries"] == 0
    assert report["blocked_blocks"] == 4


def test_overlapping_panel_stops_before_observation(tmp_path: Path) -> None:
    result = _window(tmp_path, "early", [26_690_000])
    assert result["safety"]["status"] == "locked"
    assert result["safety"]["blocks"] == 0
    assert result["requests_used"] == 2


@pytest.mark.parametrize("option", ["old", "depleted", "post", "marginal", "too_large", "gap"])
def test_unavailable_or_unsafe_probe_never_isolates_a_rejection(
    tmp_path: Path, option: str
) -> None:
    n = FIRST + 2
    result = _window(
        tmp_path,
        option,
        [FIRST, n] if option == "gap" else [n],
        depleted={n} if option == "depleted" else set(),
        sizes={n: TINY},
        skew=37 if option == "old" else 1,
        size_aware_pricing=option != "marginal",
        probe_size_reth_wei=2 * 10**18 if option == "too_large" else PROBE,
        pricing_mode="block" if option == "post" else "pre_state",
    )
    assert result["fault"] is None
    report = result["safety"]
    assert report["status"] == "halted"
    assert report["recovery"]["candidate_rejections"] == 0
    if option != "gap":
        assert report["recovery"]["probe_status"] != "verified"


def test_fill_ceiling_and_depletion_require_fully_covered_refill(tmp_path: Path) -> None:
    levels = list(range(FIRST, FIRST + 9))
    initial = _window(tmp_path, "full", levels, depleted={levels[-1]})
    assert {"collateral_depleted", "unrebalanced_fill_limit"} <= set(initial["safety"]["reasons"])
    cheap = list(range(FIRST + 9, FIRST + 14))
    result = _window(
        tmp_path,
        "refill",
        cheap,
        original="full",
        sizes=dict.fromkeys(cheap, 0),
        cheap=set(cheap),
        collateral={cheap[0]: EXCHANGE_RATE // 10},
    )
    assert result["fault"] is None
    blocks = result["blocks"]
    assert int(blocks[0]["safety"]["candidate_attribution"]["rebalance_net_wei"]) > 0
    assert [row["safety"]["recovery"]["action"] for row in blocks] == [
        "halted",
        "recovering",
        "recovering",
        "restored",
        "admitted",
    ]
    assert blocks[-2]["ledger_after"] == initial["summary"]["virtual_ledger_end"]
    assert result["summary"]["virtual_rebalances_count"] == 1
    assert result["safety"]["unrebalanced_fills"] == 0


@pytest.mark.parametrize(
    "patch",
    [
        {"action": "admitted"},
        {"candidate_rejections": True},
        {"confirmed_halts": 1},
        {"recoveries": 1},
        {"evidence": "probe"},
        {"candidate_reasons": ["stale_head"]},
        {"probe_status": "unprofitable"},
        {"probe_reth_wei": str(5 * 10**18)},
        {"probe_ev_wei": "-1"},
        {"probe_net_wei": "12.3"},
        {"probe_status": "verified", "probe_ev_wei": None},
        {"execution_eligible": True},
    ],
)
def test_resealed_false_proof_never_reaches_console(
    tmp_path: Path, patch: dict[str, object]
) -> None:
    report = _window(tmp_path, "rejected", [FIRST], sizes={FIRST: TINY}, probe_size_reth_wei=PROBE)[
        "safety"
    ]
    del report["report_sha256"]
    report["recovery"].update(patch)
    with pytest.raises(ValueError):
        validated_reth_summary(seal_reth_report(report))


def _events(path: Path) -> list[dict[str, Any]]:
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        return [json.loads(raw) for (raw,) in db.execute("SELECT body FROM events ORDER BY seq")]
    finally:
        db.close()


def test_journal_migration_preserves_halt_without_counting_legacy_proof(tmp_path: Path) -> None:
    levels = list(range(FIRST, FIRST + 4))
    _window(tmp_path, "source", levels, depleted={FIRST}, probe_size_reth_wei=PROBE)
    events = _events(tmp_path / "source" / JOURNAL_NAME)
    legacy = [
        {
            k: v
            for k, v in row.items()
            if k
            not in {
                "recovery",
                "candidate_trades",
                "candidate_rebalance_net_wei",
                "observed_redemptions_wei",
                "projected_reth_wei",
            }
        }
        for row in events
    ]
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18)
    journal = ShadowJournal(
        tmp_path / JOURNAL_NAME,
        resume=False,
        initial=VirtualInventoryLedger(),
        policy=policy,
        configuration={"probe_size_reth_wei": PROBE},
    )
    try:
        older = journal.book.replay(legacy[0]).replay(legacy[1])
        assert older.guard.healthy_streak == 1
        assert "recovery" not in older.report(journal.head, policy)
        migrated = older.replay(events[2])
        assert migrated.guard.healthy_streak == 1
        assert migrated.recovery is not None
        assert migrated.recovery.confirmed_halts == 1
        with pytest.raises(ValueError, match="version regression"):
            migrated.replay(legacy[3])
        with pytest.raises(ValueError, match="version regression"):
            older.replay({k: v for k, v in events[2].items() if k != "recovery"})
        with pytest.raises(ValueError, match="recovery"):
            older.replay({**events[2], "candidate_trades": 0})
        with pytest.raises(ValueError, match="recovery"):
            older.replay({**events[2], "recovery": {**events[2]["recovery"], "recoveries": 1}})
    finally:
        journal.close()


def test_probe_kernel_mismatch_cannot_be_isolated_or_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mismatch(*args: Any, **kwargs: Any) -> tuple[InventoryProbe, bool]:
        sample, _ = evaluate_inventory_probe(*args, **kwargs)
        assert sample.status == "verified"
        return sample, True

    monkeypatch.setattr(run_reth_burn_live_shadow, "evaluate_inventory_probe", mismatch)
    report = _window(tmp_path, "diverged", [FIRST], sizes={FIRST: TINY}, probe_size_reth_wei=PROBE)
    assert report["safety"]["status"] == "locked"
    assert "kernel_disagreement" in report["safety"]["reasons"]
    assert report["safety"]["recovery"]["candidate_rejections"] == 0
    resumed = _window(
        tmp_path, "resume", [FIRST + 1], original="diverged", probe_size_reth_wei=PROBE
    )
    assert resumed["requests_used"] == 0
    assert resumed["safety"] == report["safety"]
