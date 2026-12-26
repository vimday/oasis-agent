"""Shared builders for observation-server tests.

Every builder writes a database with the exact schema the read-only layer
expects and closes the connection, so :class:`ReadOnlyDatabases` can open the
file with ``mode=ro``. Records are written through ``canonical_json`` so the
server's canonical-JSON and hash-chain validation passes.
"""

import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from oasis_agent.evidence.store import EvidenceStore
from oasis_agent.models.common import BlockRef, EvidenceRef, canonical_json, sha256_hex
from oasis_agent.reporting.lp_readiness import LpGate
from oasis_agent.server.config import (
    ServerChainConfig,
    ServerConfig,
    ServerDatabaseConfig,
    ServerShadowRunnerConfig,
)

ZERO_HASH = "0" * 64
CHAIN_ID = 4663
ACCOUNT = "0x" + "45" * 20
BLOCK_HASH = "0x" + "ab" * 32


_RETRIEVED_AT = "2026-09-07T00:00:00+00:00"


def _header_payload(seq: int) -> bytes:
    return canonical_json({"kind": "shadow_header", "chain_id": CHAIN_ID, "block": 100 + seq})


def _snapshot(seq: int) -> dict[str, object]:
    block = BlockRef(CHAIN_ID, 100 + seq, BLOCK_HASH, 1_000 + seq)
    content_hash = sha256_hex(_header_payload(seq))
    reference = EvidenceRef(
        "shadow_header",
        content_hash,
        block,
        "rpc-a",
        _RETRIEVED_AT,
        sha256_hex(canonical_json({"block": block.number})),
        content_hash,
        sha256_hex(canonical_json({"kind": "shadow_header"})),
    )
    return {"block": asdict(block), "observed_at": 2_000 + seq, "evidence": asdict(reference)}


def build_shadow_db(path: Path, *, health_count: int = 1, decision_count: int = 1) -> Path:
    db = sqlite3.connect(path)
    db.execute("DROP TABLE IF EXISTS observations")
    db.execute("DROP TABLE IF EXISTS decisions")
    db.execute(
        "CREATE TABLE observations "
        "(seq INTEGER PRIMARY KEY, payload BLOB NOT NULL, digest TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE decisions "
        "(seq INTEGER PRIMARY KEY, payload BLOB NOT NULL, digest TEXT NOT NULL)"
    )
    health_digests: list[str] = []
    previous = ZERO_HASH
    for seq in range(1, health_count + 1):
        record = {
            "schema": "oasis.shadow-health.v1",
            "seq": seq,
            "previous": previous,
            **_snapshot(seq),
            "decision": "HOLD",
            "reasons": [],
            "execution_eligible": False,
            "strategy_qualification": "unresolved",
        }
        payload = canonical_json(record)
        digest = sha256_hex(payload)
        db.execute("INSERT INTO observations VALUES (?, ?, ?)", (seq, payload, digest))
        health_digests.append(digest)
        previous = digest
    previous = ZERO_HASH
    for seq in range(1, decision_count + 1):
        record = {
            "schema": "oasis.shadow-lp-decision.v1",
            "seq": seq,
            "previous": previous,
            **_snapshot(seq),
            "health": "HOLD",
            "decision": "hold",
            "execution_eligible": False,
            "strategy_qualification": "unresolved",
            "health_digest": health_digests[seq - 1],
        }
        payload = canonical_json(record)
        digest = sha256_hex(payload)
        db.execute("INSERT INTO decisions VALUES (?, ?, ?)", (seq, payload, digest))
        previous = digest
    db.commit()
    db.close()
    return path


def build_evidence_db(path: Path, *, rows: int = 1) -> Path:
    # Exercise the real identity, envelopes and byte hashes used by the read model.
    with closing(EvidenceStore(path)) as store:
        for index in range(1, rows + 1):
            store.put(
                "shadow_header",
                _header_payload(index),
                BlockRef(CHAIN_ID, 100 + index, BLOCK_HASH),
                "rpc-a",
                request={"block": 100 + index},
                interpretation={"kind": "shadow_header"},
                retrieved_at=_RETRIEVED_AT,
            )
    return path


def build_execution_db(path: Path) -> Path:
    db = sqlite3.connect(path)
    db.execute("DROP TABLE IF EXISTS policy")
    db.execute("DROP TABLE IF EXISTS events")
    db.execute("CREATE TABLE policy (id INTEGER PRIMARY KEY CHECK(id=1), payload BLOB NOT NULL)")
    db.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, payload BLOB NOT NULL, digest TEXT NOT NULL)"
    )
    policy = canonical_json(
        {"schema": "oasis.lp-execution-policy.v1", "chain_id": CHAIN_ID, "account": ACCOUNT}
    )
    db.execute("INSERT INTO policy (id, payload) VALUES (1, ?)", (policy,))
    event = {
        "schema": "oasis.lp-execution-journal.v2",
        "seq": 1,
        "previous": ZERO_HASH,
        "policy_hash": sha256_hex(policy),
        "intent_hash": "0x" + "11" * 32,
        "nonce": 0,
        "state": "reserved",
        "transaction_hash": None,
        "evidence_hash": "0x" + "22" * 32,
        "intent": {"intent_id": "intent-1", "action": "recenter"},
        "recovery": {"recovery_ready": True, "finalized_block": 100},
    }
    payload = canonical_json(event)
    digest = sha256_hex(payload)
    db.execute("INSERT INTO events VALUES (?, ?, ?)", (1, payload, digest))
    db.commit()
    db.close()
    return path


def build_readiness_manifest(
    path: Path,
    *,
    status: str = "unresolved",
    expires_at: str | None = None,
    findings: tuple[str, ...] = ("not yet evaluated",),
) -> Path:
    if expires_at is None:
        expires_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    evidence: list[dict[str, object]] = []
    if status == "pass":
        content_hash = "c" * 64
        block = {"chain_id": CHAIN_ID, "number": 101, "block_hash": BLOCK_HASH, "timestamp": 1001}
        evidence = [
            {
                "kind": "gate-evidence",
                "content_hash": content_hash,
                "block": block,
                "source": "provider-a",
                "retrieved_at": "2026-09-07T00:00:00+00:00",
                "request_hash": "1" * 64,
                "raw_response_hash": "2" * 64,
                "interpretation_hash": "3" * 64,
            },
            {
                "kind": "gate-evidence",
                "content_hash": content_hash,
                "block": block,
                "source": "provider-b",
                "retrieved_at": "2026-09-07T00:00:00+00:00",
                "request_hash": "4" * 64,
                "raw_response_hash": "5" * 64,
                "interpretation_hash": "3" * 64,
            },
        ]
    manifest = {
        "gates": [
            {
                "gate": gate.value,
                "status": status,
                "evidence": evidence,
                "findings": list(findings),
                "expires_at": expires_at,
                "independent_reviewer": "reviewer-1" if status == "pass" else "",
            }
            for gate in LpGate
        ]
    }
    path.write_bytes(canonical_json(manifest))
    return path


def make_server_config(
    tmp_path: Path,
    *,
    ops_token_required: bool = False,
    shadow_runner: ServerShadowRunnerConfig | None = None,
    chains: tuple[ServerChainConfig, ...] = (),
) -> ServerConfig:
    shadow = build_shadow_db(tmp_path / "shadow.db")
    evidence = build_evidence_db(tmp_path / "evidence.db")
    execution = build_execution_db(tmp_path / "execution.db")
    readiness = build_readiness_manifest(tmp_path / "readiness.json")
    return ServerConfig(
        host="127.0.0.1",
        port=8666,
        max_rows_per_page=100,
        ops_token_env="OASIS_SERVER_OPS_TOKEN",
        ops_token_required=ops_token_required,
        alert_feed_max_age_seconds=3600,
        alert_gate_warn_hours=24,
        databases=ServerDatabaseConfig(
            shadow=shadow,
            evidence=evidence,
            execution=execution,
            ops=tmp_path / "ops.db",
            readiness_manifest=readiness,
        ),
        shadow_runner=shadow_runner,
        chains=chains,
    )
