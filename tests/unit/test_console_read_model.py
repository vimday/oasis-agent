"""Drive the public observation contract through the same SQLite reads as the console."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from oasis_agent.evidence.store import EvidenceStore
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.server.databases import ReadOnlyDatabases
from oasis_agent.shadow.journal import ShadowJournal

from .server_helpers import CHAIN_ID, build_evidence_db, build_shadow_db, make_server_config
from .test_server_api import client_for
from .test_spot_report_api import configured, shadow_run


def _replace_decision(config, **changes):
    with closing(sqlite3.connect(config.databases.shadow)) as writer, writer:
        record = json.loads(
            writer.execute("SELECT payload FROM decisions WHERE seq=1").fetchone()[0]
        )
        payload = canonical_json(record | changes)
        writer.execute(
            "UPDATE decisions SET payload=?, digest=? WHERE seq=1", (payload, sha256_hex(payload))
        )


def test_status_includes_a_strategy_halt_even_when_acquisition_is_healthy(tmp_path):
    config = make_server_config(tmp_path)
    _replace_decision(config, decision="halt", reasons=["fee_quote_expired"])
    with client_for(tmp_path, config=config) as client:
        status = client.get("/api/v1/status").json()
        assert status["latest_health"]["decision"] == "HOLD"
        assert status["halt_latched"] is True
        assert status["shadow_integrity"] == "verified"


@pytest.mark.parametrize("integrity", ["unconfigured", "corrupt", "verified"])
def test_status_distinguishes_missing_corrupt_and_verified_empty_history(tmp_path, integrity):
    config = make_server_config(tmp_path)
    if integrity == "unconfigured":
        config = replace(config, databases=replace(config.databases, shadow=None))
    elif integrity == "corrupt":
        _replace_decision(config, health_digest="0" * 64)
    else:
        build_shadow_db(config.databases.shadow, health_count=0, decision_count=0)
    with client_for(tmp_path, config=config) as client:
        status = client.get("/api/v1/status").json()
        assert status["halt_latched"] is None
        assert (
            status["decision_count"]
            == status["health_count"]
            == (0 if integrity == "verified" else None)
        )
        assert status["latest_decision"] is status["latest_health"] is None
        assert status["shadow_integrity"] == integrity
        assert status["readiness"]["stage"] == "reject"


@pytest.mark.parametrize(
    "change",
    [
        {"health": "HALT"},
        {"block": None},
        {"observed_at": 2002},
        {"observed_at": 2001.0},
        {"evidence": {"source": "unrelated"}},
        {"strategy_qualification": "approved"},
        {"decision": []},
    ],
)
def test_rehashed_mismatched_decision_cannot_survive_a_warm_refresh(tmp_path, change):
    config = make_server_config(tmp_path)
    with client_for(tmp_path, config=config) as client:
        assert client.get("/api/v1/decisions/1").status_code == 200
        _replace_decision(config, **change)
        for path in ("observations", "decisions", "decisions/1"):
            response = client.get("/api/v1/" + path)
            assert response.status_code == 503
            assert response.json()["code"] == "corrupt"
        assert client.get("/api/v1/status").json()["decision_count"] is None
        assert client.get("/api/v1/health").json()["sources"]["shadow"]["available"] is False


def test_evidence_page_count_and_rows_share_a_snapshot_and_stable_tie_break(tmp_path):
    config = make_server_config(tmp_path)
    with closing(sqlite3.connect(config.databases.evidence)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        with closing(ReadOnlyDatabases(config)) as reader:

            def concurrent_insert(sql):
                if sql.startswith("SELECT evidence_key"):
                    build_evidence_db(config.databases.evidence, rows=4)

            reader._evidence.set_trace_callback(concurrent_insert)
            first = reader.evidence_page()
            reader._evidence.set_trace_callback(None)
            assert len(first.items) == first.total == 1
            assert not reader._evidence.in_transaction
            keys = [
                row[0] for row in writer.execute("SELECT evidence_key FROM evidence ORDER BY 1")
            ]
            assert len(keys) == 4
            pages = [reader.evidence_page(limit=1, offset=i) for i in range(4)]
            assert all(page.total == 4 for page in pages)
            assert [page.items[0]["evidence_key"] for page in pages] == keys


@pytest.mark.parametrize(
    "change",
    [
        "block_hash = NULL",
        "block_number = 123",
        "source = 'another-provider'",
        "raw_response_payload = NULL",
        "request_payload = NULL",
        "interpretation_payload = x'61'",
    ],
)
def test_page_and_detail_reject_edited_provenance_even_with_original_payload(tmp_path, change):
    config = make_server_config(tmp_path)
    with client_for(tmp_path, config=config) as client:
        item = client.get("/api/v1/evidence").json()["items"][0]
        assert "request_payload" not in item
        with closing(sqlite3.connect(config.databases.evidence)) as writer, writer:
            writer.execute("UPDATE evidence SET " + change)
        for path in ("/api/v1/evidence", "/api/v1/evidence/" + item["evidence_key"]):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["code"] == "corrupt"


@pytest.mark.parametrize(
    "query",
    ["offset=-1", "offset=9223372036854775808", "chain_id=0", "chain_id=9223372036854775808"],
)
def test_evidence_query_cannot_overflow_sqlite(tmp_path, query):
    with client_for(tmp_path) as client:
        assert client.get("/api/v1/evidence?" + query).status_code == 422


def test_meta_describes_actual_wire_schemas_and_distinguishes_rpc_and_local_analysis(tmp_path):
    run = tmp_path / "spot"
    shadow_run(run, [])
    with configured(tmp_path, run) as client:
        meta = client.get("/api/v1/meta").json()
        schemas = meta["envelope_schemas"]
        assert len(schemas) == len(set(schemas))
        key = client.get("/api/v1/evidence").json()["items"][0]["evidence_key"]
        for path in (
            "health",
            "status",
            "observations",
            "decisions",
            "decisions/1",
            "evidence",
            f"evidence/{key}",
            "readiness",
            "journal/lp",
            "journal/lp/events",
            "runs",
            "ops",
            "p2/halt-proofs",
            "p2/gates",
            "chains",
            "alerts",
            "configuration",
            "launch/targets",
            "research/desk",
            "spot/fill-proof",
            "spot/report",
            "metrics",
            "live/status",
        ):
            response = client.get("/api/v1/" + path)
            assert response.status_code == 200, path
            assert response.json()["schema"] in schemas, path
        assert "oasis.server-decisions.v1" not in schemas
        kinds = {item["path"]: item["kind"] for item in meta["endpoints"]}
        assert kinds["/api/v1/status"] == "read"
        assert kinds["/api/v1/ops"] == "read"
        assert kinds["/api/v1/chains/{chain_id}/chain"] == "rpc_probe"
        assert kinds["/api/v1/chains/{chain_id}/pool"] == "rpc_probe"
        assert kinds["/api/v1/research/batch-score"] == "analysis"
        assert kinds["/api/v1/research/token-score"] == "analysis"
        assert kinds["/api/v1/configuration/validate"] == "operation"
        assert kinds["/api/v1/runs/shadow"] == "operation"


@pytest.mark.parametrize(
    "mutation", ["missing", "block", "hash", "time", "halt_reset", "signed_hash", "block_hash"]
)
def test_rehashed_health_without_valid_observation_is_never_verified(tmp_path, mutation):
    config = make_server_config(tmp_path)
    path = config.databases.shadow
    build_shadow_db(path, health_count=2, decision_count=0)
    with closing(sqlite3.connect(path)) as writer, writer:
        first, second = [
            json.loads(row[0])
            for row in writer.execute("SELECT payload FROM observations ORDER BY seq")
        ]
        if mutation == "missing":
            first["evidence"] = None
        elif mutation == "block":
            first["evidence"]["block"]["number"] += 1
        elif mutation == "hash":
            first["evidence"]["raw_response_hash"] = ""
        elif mutation == "signed_hash":
            first["evidence"]["raw_response_hash"] = "+" + "1" * 63
        elif mutation == "block_hash":
            first["evidence"]["block"]["block_hash"] = first["block"]["block_hash"] = (
                "0x+" + "a" * 63
            )
        elif mutation == "time":
            first["observed_at"] = True
        else:
            first.update(decision="HALT", reasons=["lineage_gap_or_reorg"])
        second["previous"] = sha256_hex(canonical_json(first))
        for record in (first, second):
            payload = canonical_json(record)
            writer.execute(
                "UPDATE observations SET payload=?,digest=? WHERE seq=?",
                (payload, sha256_hex(payload), record["seq"]),
            )
    with client_for(tmp_path, config=config) as client:
        assert client.get("/api/v1/status").json()["shadow_integrity"] == "corrupt"
        assert client.get("/api/v1/observations").status_code == 503


@pytest.mark.parametrize("previous", [0, 1])
def test_shadow_acquisition_fault_preserves_halt_without_new_evidence(tmp_path, previous):
    config = make_server_config(tmp_path)
    path = config.databases.shadow
    build_shadow_db(path, health_count=previous, decision_count=0)
    with closing(ShadowJournal(path, chain_id=CHAIN_ID, max_age_seconds=60)) as journal:
        journal.fault(now=2002)
    with client_for(tmp_path, config=config) as client:
        status = client.get("/api/v1/status").json()
        assert status["shadow_integrity"] == "verified"
        assert status["halt_latched"] is True
        assert status["latest_health"]["evidence"] is None


@pytest.mark.parametrize(
    "payload",
    [
        b'{"n":1,"n":2}',
        b"1e999",
        b"NaN",
        b"9" * 5000,
        b'{"amount":9007199254740993.0}',
        b"1e-999",
        b"[" * 300 + b"]" * 300,
        b"\xff",
    ],
)
def test_ambiguous_or_binary_payload_is_preserved_without_json_interpretation(tmp_path, payload):
    config = make_server_config(tmp_path)
    with closing(EvidenceStore(config.databases.evidence)) as store:
        ref = store.put("opaque", payload, None, "fixture")
    with client_for(tmp_path, config=config) as client:
        item = client.get("/api/v1/evidence?kind=opaque").json()["items"][0]
        assert item["payload_encoding"] == "hex"
        assert item["payload"] == payload.hex()
        detail = client.get("/api/v1/evidence/" + EvidenceStore.evidence_key(ref)).json()
        assert detail["record"] == item


def test_unconfigured_launch_query_never_reports_a_verified_empty_journal(tmp_path):
    with client_for(tmp_path) as client:
        page = client.get("/api/v1/decisions?strategy=launch").json()
        assert page["integrity"] == "unconfigured"
        assert page["items"] == []


def test_console_stream_can_notify_without_serializing_history(tmp_path):
    config = make_server_config(tmp_path)
    build_shadow_db(config.databases.shadow, health_count=60, decision_count=60)
    with client_for(tmp_path, config=config) as client:
        with client.websocket_connect("/api/v1/stream?notify_only=true") as stream:
            assert stream.receive_json() == {"type": "decisions", "last_seq": 60}
        with client.websocket_connect("/api/v1/stream") as stream:
            assert [item["seq"] for item in stream.receive_json()["items"]] == list(range(1, 61))


def test_omitted_limits_respect_small_configured_pages_and_descending_cursor(tmp_path):
    config = replace(make_server_config(tmp_path), max_rows_per_page=2)
    build_shadow_db(config.databases.shadow, health_count=5, decision_count=5)
    build_evidence_db(config.databases.evidence, rows=5)
    with client_for(tmp_path, config=config) as client:
        for path in ("observations", "decisions", "evidence", "journal/lp/events"):
            response = client.get("/api/v1/" + path)
            assert response.status_code == 200
            assert len(response.json()["items"]) == (1 if path == "journal/lp/events" else 2)
            assert client.get("/api/v1/" + path + "?limit=3").status_code == 422
        for path in ("observations", "decisions"):
            for offset, expected, following in (
                (0, [5, 4], 3),
                (2, [3, 2], 1),
                (4, [1], None),
                (5, [], None),
                (2**63 - 1, [], None),
            ):
                page = client.get(f"/api/v1/{path}?order=desc&offset={offset}").json()
                assert page["total"] == 5
                assert [row["seq"] for row in page["items"]] == expected
                assert page["next_seq"] == following
