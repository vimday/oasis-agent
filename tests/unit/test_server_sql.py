"""Bound run updates and evidence paging across the supported filter combinations."""

import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path

import pytest

from oasis_agent.evidence.store import EvidenceStore
from oasis_agent.models.common import BlockRef
from oasis_agent.server.audit import ServerOpsJournal
from oasis_agent.server.databases import Page, ReadOnlyDatabases

from .server_helpers import BLOCK_HASH, CHAIN_ID, make_server_config


def test_run_updates_cannot_rewrite_identity_or_apply_empty_changes(tmp_path: Path) -> None:
    with ServerOpsJournal(tmp_path / "ops.db") as journal:
        run = journal.create_run(command=("observe",))
        for name in ("command_digest", "created_at", "set_status"):
            with pytest.raises(ValueError, match="unknown run field"):
                journal._update_run(run.run_id, status="running", **{name: "changed"})
        with pytest.raises(ValueError, match="empty run update"):
            journal._update_run(run.run_id)
        assert journal.get_run(run.run_id) == run


def test_partial_run_update_distinguishes_null_from_omission(tmp_path: Path) -> None:
    with ServerOpsJournal(tmp_path / "ops.db") as journal:
        run = journal.create_run(command=("observe",))
        other = journal.create_run(command=("other",))
        journal.mark_started(run.run_id)
        journal.mark_finished(run.run_id, exit_code=1, stdout="operator's output", stderr="")
        journal._update_run(run.run_id, exit_code=None)
        current = journal.get_run(run.run_id)
        assert current is not None and current.exit_code is None
        assert current.status == "failed" and current.started_at and current.finished_at
        assert current.stdout_tail == "operator's output"
        assert journal.get_run(other.run_id) == other


def test_evidence_counts_and_pages_match_every_filter_shape(tmp_path: Path) -> None:
    config = make_server_config(tmp_path)
    path = config.databases.evidence
    assert path is not None
    with closing(EvidenceStore(path)) as store:
        for number, (kind, chain_id, source) in enumerate(
            product(("swap", "tick"), (CHAIN_ID, CHAIN_ID + 1), ("operator's rpc", "rpc-b"))
        ):
            store.put(
                kind,
                b"{}",
                BlockRef(chain_id, number, BLOCK_HASH),
                source,
                retrieved_at="2026-09-10T10:00:00+00:00",
            )
    with closing(ReadOnlyDatabases(config)) as db:
        records = db.evidence_page().items
        assert len(records) == 9
        for kind, chain_id, source in product(
            (None, "swap"), (None, CHAIN_ID + 1), (None, "operator's rpc")
        ):
            expected = tuple(
                row
                for row in records
                if (kind is None or row["kind"] == kind)
                and (chain_id is None or row["chain_id"] == chain_id)
                and (source is None or row["source"] == source)
            )
            page = db.evidence_page(kind=kind, chain_id=chain_id, source=source, limit=2, offset=1)
            assert page == Page(expected[1:3], len(expected), None)
        assert db.evidence_page(kind="unknown", source="") == Page((), 0, None)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DELETE FROM evidence")
    with closing(ReadOnlyDatabases(config)) as db:
        assert db.evidence_page() == Page((), 0, None)
