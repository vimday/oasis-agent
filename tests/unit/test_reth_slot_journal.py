"""Slot observations need the original safety journal, including its terminal event."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from oasis_agent.evidence.sqlite_snapshot import original_rollback_file
from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME, SAFETY_NAME
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.replay_reth_forward import replay_forward
from scripts.run_reth_burn_live_shadow import LEDGER_NAME
from tests.unit.test_reth_conflict_audit import _audit
from tests.unit.test_reth_conflict_audit import _capture as conflict
from tests.unit.test_reth_forward_rollover import PIN
from tests.unit.test_reth_slot_replay import _capture


def _verify(path: Path, interrupted: bool) -> None:
    if interrupted:
        _audit(path)
    else:
        replay_forward([path], PIN)


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize(
    "defect", ["missing", "symlink", "hardlink", "cursor", "event", "truncated"]
)
def test_missing_or_substituted_safety_history_is_not_a_report(
    tmp_path: Path, interrupted: bool, defect: str
) -> None:
    path = conflict(tmp_path) if interrupted else _capture(tmp_path, [(0, 0), (15200, 1)])
    journal = path.parent / JOURNAL_NAME
    if defect == "missing":
        journal.unlink()
    elif defect == "symlink":
        journal.symlink_to(journal.rename(tmp_path / "other.sqlite3"))
    elif defect == "hardlink":
        (tmp_path / "other.sqlite3").hardlink_to(journal)
    else:
        with closing(sqlite3.connect(journal)) as db, db:
            if defect == "cursor":
                db.execute("UPDATE cursor SET head=?", ("0" * 64,))
            elif defect == "event":
                db.execute("UPDATE events SET body=? WHERE seq=1", (b"{}",))
            else:
                db.execute("DELETE FROM events WHERE seq=(SELECT max(seq) FROM events)")
                db.execute(
                    "UPDATE cursor SET head=(SELECT digest FROM events ORDER BY seq DESC LIMIT 1)"
                )
    with pytest.raises(ValueError):
        _verify(path, interrupted)
    assert journal.exists() == (defect != "missing")


@pytest.mark.parametrize(
    "field",
    [
        "journal_sha256",
        "evidence_sha256",
        "candidate_attribution",
        "observed_at",
        "admitted",
        "ledger_after",
        "rebalance",
        "configuration",
    ],
)
def test_resealed_projection_must_match_the_replayed_block(tmp_path: Path, field: str) -> None:
    path = _capture(tmp_path, [(0, 0), (15200, 0), (17500, 1)])
    report = json.loads(path.read_bytes())
    first = report["blocks"][0]
    admission = first["safety"]
    if field == "candidate_attribution":
        admission[field]["block_number"] += 1
    elif field == "observed_at":
        admission[field] += 1
    elif field == "admitted":
        admission[field] = int(admission[field])
    elif field in ("ledger_after", "rebalance"):
        first[field]["unknown"] = 0
    elif field == "configuration":
        report["config"]["eth_price_usd_micros"] += 1
    else:
        admission[field] = "00" * 32
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


def test_resumed_slot_requires_complete_sequence_and_keeps_original_read_only(
    tmp_path: Path,
) -> None:
    first = _capture(tmp_path, [(0, 0)])
    second = _capture(tmp_path, [(100, 0), (2100, 0), (14000, 1)], previous=first)
    journal = first.parent / JOURNAL_NAME
    original = sha256_hex(journal.read_bytes())
    assert len(replay_forward([first, second], PIN)["windows"]) == 2
    for segment in (first, second):
        with pytest.raises(ValueError):
            replay_forward([segment], PIN)
    assert not (second.parent / JOURNAL_NAME).exists()
    assert (second.parent / SAFETY_NAME).is_file()
    assert original == sha256_hex(journal.read_bytes())


def test_locked_writer_denies_read_and_is_left_untouched(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0)])
    with closing(sqlite3.connect(path.parent / JOURNAL_NAME, timeout=0)) as db:
        db.execute("BEGIN EXCLUSIVE")
        with pytest.raises(ValueError):
            replay_forward([path], PIN)
        assert db.in_transaction
        db.rollback()
    assert replay_forward([path], PIN)["windows"][0]["blocks"] == 1


def test_deleting_slot_settings_cannot_drop_journal_verification(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0), (15200, 1)])
    report = json.loads(path.read_bytes())
    del report["config"]["slot_poll"]
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


def test_unpaced_v2_window_also_matches_original_book(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0), (15200, 1)], slot=False)
    assert replay_forward([path], PIN)["windows"][0]["blocks"] == 2
    (path.parent / JOURNAL_NAME).unlink()
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


@pytest.mark.parametrize("remaining", ["second", "snapshot", "database"])
def test_partial_v2_evidence_cannot_be_declared_legacy(tmp_path: Path, remaining: str) -> None:
    path = _capture(tmp_path, [(0, 0), (15200, 1)], slot=False)
    report = json.loads(path.read_bytes())
    del report["safety"]
    for block in report["blocks"][: 1 if remaining == "second" else 2]:
        del block["safety"]
    if remaining != "snapshot":
        (path.parent / SAFETY_NAME).unlink()
    if remaining != "database":
        (path.parent / JOURNAL_NAME).unlink()
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


@pytest.mark.parametrize("name", [JOURNAL_NAME, LEDGER_NAME])
@pytest.mark.parametrize("defect", ["wal", "-journal", "-shm", "-wal", "hardlink"])
def test_replay_does_not_open_unexpected_journal_modes(
    tmp_path: Path, name: str, defect: str
) -> None:
    path = _capture(tmp_path, [(0, 0)])
    journal = path.parent / name
    if defect == "wal":
        with closing(sqlite3.connect(journal)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    elif defect == "hardlink":
        (tmp_path / "another.sqlite3").hardlink_to(journal)
    else:
        journal.with_name(journal.name + defect).write_bytes(b"sidecar")

    def files() -> dict[str, str]:
        return {p.name: sha256_hex(p.read_bytes()) for p in path.parent.glob(name + "*")}

    original = files()
    with pytest.raises(ValueError):
        replay_forward([path], PIN)
    assert files() == original


@pytest.mark.parametrize(
    "field",
    [
        "virtual_ledger_start",
        "virtual_ledger_end",
        "counterfactual_net_reth_delta_wei",
        "counterfactual_realized_virtual_profit_wei",
        "counterfactual_nav_delta_vs_hodl_wei",
        "virtual_rebalances_count",
    ],
)
def test_resealed_inventory_summary_is_bound_to_replayed_book(tmp_path: Path, field: str) -> None:
    path = _capture(tmp_path, [(0, 0), (15200, 1)])
    report = json.loads(path.read_bytes())
    summary = report["summary"]
    if field.startswith("virtual_ledger_"):
        summary[field]["eth_balance_wei"] = "1"
    else:
        summary[field] = False if field == "virtual_rebalances_count" else "123"
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


def test_database_identity_must_survive_the_read_transaction(tmp_path: Path) -> None:
    original = tmp_path / "observations.db"
    replacement = tmp_path / "other.db"
    for path in (original, replacement):
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE observations (id INTEGER)")
    with pytest.raises(ValueError, match="changed during replay"), original_rollback_file(original):
        replacement.replace(original)
