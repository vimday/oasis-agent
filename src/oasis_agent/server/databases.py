"""Read-only, version-bound access to evidence and hash-linked journals.

Connections are query-only and confined to the dedicated read worker.
Each journal cache probe uses SQLite data_version on the same persistent
connection inside a read transaction. Any external SQLite commit invalidates
validation, including edits that preserve row count and tail digest. A cold
read validates the entire chain in that transaction before publishing it.
Unchanged reads perform no table scans. Separate database files do not form
an atomic cross-database snapshot. Direct file mutation outside SQLite is not
supported; operators must stop the server before replacing journal files.
"""

import re
import sqlite3
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ..evidence.store import EvidenceStore
from ..models.common import (
    BlockRef,
    EvidenceRef,
    canonical_json,
    evidence_ref_from_json,
    sha256_hex,
)
from ..reporting.lp_readiness import LpReleaseAssessment, parse_assessment
from ..rpc.protocol import strict_json_value
from .config import ServerConfig
from .console_contract import validate_projection

SHADOW_HEALTH_SCHEMA = "oasis.shadow-health.v1"
SHADOW_DECISION_SCHEMA = "oasis.shadow-lp-decision.v1"
EXECUTION_SCHEMA_V1 = "oasis.lp-execution-journal.v1"
EXECUTION_SCHEMA_V2 = "oasis.lp-execution-journal.v2"
EXECUTION_SCHEMA_V3 = "oasis.lp-execution-journal.v3"
EXECUTION_EVENT_FIELDS_V1 = frozenset(
    {
        "schema",
        "seq",
        "previous",
        "policy_hash",
        "intent_hash",
        "nonce",
        "state",
        "transaction_hash",
        "evidence_hash",
        "intent",
    }
)
EXECUTION_EVENT_FIELDS_V2 = EXECUTION_EVENT_FIELDS_V1 | {"recovery"}
SHADOW_DECISION_VALUES = frozenset({"hold", "halt", "recenter", "remove", "reduce", "unwind"})
ZERO_HASH = "0" * 64

_EVIDENCE_SELECT = (
    "SELECT evidence_key, content_hash, kind, payload, chain_id, block_number, block_hash, "
    "source, retrieved_at, request_hash, raw_response_hash, interpretation_hash, "
    "schema_version, request_payload, raw_response_payload, interpretation_payload FROM evidence"
)
_EVIDENCE_ORDER = " ORDER BY retrieved_at DESC, evidence_key LIMIT :limit OFFSET :offset"
# Keep plain equality predicates for index lookups. Both SQL statements for each
# filter shape are fixed before any request, including the unfiltered page.
_EVIDENCE_PAGES: dict[tuple[str, ...], tuple[str, str]] = {
    (): (
        "SELECT COUNT(*) FROM evidence",
        _EVIDENCE_SELECT + _EVIDENCE_ORDER,
    ),
    ("kind",): (
        "SELECT COUNT(*) FROM evidence WHERE kind = :kind",
        _EVIDENCE_SELECT + " WHERE kind = :kind" + _EVIDENCE_ORDER,
    ),
    ("chain_id",): (
        "SELECT COUNT(*) FROM evidence WHERE chain_id = :chain_id",
        _EVIDENCE_SELECT + " WHERE chain_id = :chain_id" + _EVIDENCE_ORDER,
    ),
    ("source",): (
        "SELECT COUNT(*) FROM evidence WHERE source = :source",
        _EVIDENCE_SELECT + " WHERE source = :source" + _EVIDENCE_ORDER,
    ),
    ("kind", "chain_id"): (
        "SELECT COUNT(*) FROM evidence WHERE kind = :kind AND chain_id = :chain_id",
        _EVIDENCE_SELECT + " WHERE kind = :kind AND chain_id = :chain_id" + _EVIDENCE_ORDER,
    ),
    ("kind", "source"): (
        "SELECT COUNT(*) FROM evidence WHERE kind = :kind AND source = :source",
        _EVIDENCE_SELECT + " WHERE kind = :kind AND source = :source" + _EVIDENCE_ORDER,
    ),
    ("chain_id", "source"): (
        "SELECT COUNT(*) FROM evidence WHERE chain_id = :chain_id AND source = :source",
        _EVIDENCE_SELECT + " WHERE chain_id = :chain_id AND source = :source" + _EVIDENCE_ORDER,
    ),
    ("kind", "chain_id", "source"): (
        (
            "SELECT COUNT(*) FROM evidence "
            "WHERE kind = :kind AND chain_id = :chain_id AND source = :source"
        ),
        _EVIDENCE_SELECT
        + " WHERE kind = :kind AND chain_id = :chain_id AND source = :source"
        + _EVIDENCE_ORDER,
    ),
}


class ReadOnlyError(Exception):
    """A data source is corrupt, missing or otherwise unusable; fail closed.

    ``code`` is a stable machine-readable classification (``unconfigured`` vs
    ``corrupt``) so the API handlers and the dashboard can render distinct
    states without string-matching error messages.
    """

    def __init__(self, message: str, *, code: str = "corrupt") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class DataSourceStatus:
    available: bool
    integrity: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[dict[str, object], ...]
    total: int
    next_seq: int | None


@dataclass(frozen=True, slots=True)
class _ValidatedSnapshot:
    """Validated chain records plus the probe that made them authoritative."""

    probe: tuple[object, ...]
    observations: tuple[dict[str, object], ...] = ()
    decisions: tuple[dict[str, object], ...] = ()
    execution: tuple[tuple[dict[str, object], ...], str] = ((), "")


def _open_ro(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _decode(payload: bytes, seq: int, previous: str, digest: str) -> dict[str, object]:
    if not isinstance(payload, bytes):
        raise ReadOnlyError("journal payload must be bytes")
    try:
        data = strict_json_value(payload)
        validate_projection(data)
    except (ValueError, RecursionError) as exc:
        raise ReadOnlyError("journal record is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ReadOnlyError("journal record is not a JSON object")
    if (
        type(data.get("seq")) is not int
        or data.get("seq") != seq
        or data.get("previous") != previous
    ):
        raise ReadOnlyError("journal record position mismatch")
    if sha256_hex(payload) != digest:
        raise ReadOnlyError("journal record digest mismatch")
    if canonical_json(data) != payload:
        raise ReadOnlyError("journal record is not canonical JSON")
    return data


def _validate_observation(data: dict[str, object], previous_block: object) -> None:
    # Older projections use an offset timestamp. The current writer uses Unix seconds.
    observed = data["observed_at"]
    if isinstance(observed, str):
        if datetime.fromisoformat(observed).utcoffset() is None:
            raise ReadOnlyError("observation timestamp is missing its time zone")
    elif type(observed) is not int or observed < 0:
        raise ReadOnlyError("invalid observation timestamp")

    reasons = data.get("reasons")
    if (
        not isinstance(reasons, list)
        or not all(isinstance(reason, str) and reason for reason in reasons)
        or bool(reasons) != (data["decision"] == "HALT")
    ):
        raise ReadOnlyError("observation reason mismatch")

    # ShadowJournal.fault can only repeat the previous block, including None
    # when acquisition failed before the first successful observation.
    if data["evidence"] is None:
        if reasons != ["acquisition_failure"] or canonical_json(data["block"]) != canonical_json(
            previous_block
        ):
            raise ReadOnlyError("missing observation evidence")
        return

    ref = evidence_ref_from_json(data["evidence"])
    if (
        ref.block is None
        or not isinstance(ref.kind, str)
        or not isinstance(ref.source, str)
        or type(ref.schema_version) is not int
        or not re.fullmatch(r"0x[0-9a-f]{64}", ref.block.block_hash)
        or not all(
            re.fullmatch(r"[0-9a-f]{64}", digest)
            for digest in (
                ref.content_hash,
                ref.request_hash,
                ref.raw_response_hash,
                ref.interpretation_hash,
            )
        )
        or canonical_json(asdict(ref)) != canonical_json(data["evidence"])
        or canonical_json(asdict(ref.block)) != canonical_json(data["block"])
    ):
        raise ReadOnlyError("invalid observation evidence binding")


def _validate_observation_chain(connection: sqlite3.Connection) -> tuple[dict[str, object], ...]:
    records: list[dict[str, object]] = []
    previous = ZERO_HASH
    for seq, payload, digest in connection.execute(
        "SELECT seq, payload, digest FROM observations ORDER BY seq"
    ):
        if seq != len(records) + 1:
            raise ReadOnlyError("observation journal sequence gap")
        data = _decode(payload, int(seq), previous, str(digest))
        if (
            data.get("schema") != SHADOW_HEALTH_SCHEMA
            or data.get("execution_eligible") is not False
            or data.get("strategy_qualification") != "unresolved"
            or data.get("decision") not in ("HOLD", "HALT")
            or not {"block", "observed_at", "evidence"} <= data.keys()
            or (records and records[-1]["decision"] == "HALT" and data["decision"] != "HALT")
        ):
            raise ReadOnlyError("shadow health record schema violated")
        _validate_observation(data, records[-1]["block"] if records else None)
        records.append(data | {"digest": digest})
        previous = str(digest)
    return tuple(records)


def _validate_decision_chain(
    connection: sqlite3.Connection, observations: tuple[dict[str, object], ...]
) -> tuple[dict[str, object], ...]:
    by_digest = {record["digest"]: record for record in observations}
    records: list[dict[str, object]] = []
    previous = ZERO_HASH
    for seq, payload, digest in connection.execute(
        "SELECT seq, payload, digest FROM decisions ORDER BY seq"
    ):
        if seq != len(records) + 1:
            raise ReadOnlyError("decision journal sequence gap")
        data = _decode(payload, int(seq), previous, str(digest))
        if (
            data.get("schema") != SHADOW_DECISION_SCHEMA
            or data.get("execution_eligible") is not False
            or data.get("strategy_qualification") != "unresolved"
            or not isinstance(data.get("decision"), str)
            or data["decision"] not in SHADOW_DECISION_VALUES
            or (records and records[-1]["decision"] == "halt" and data["decision"] != "halt")
            or not isinstance(data.get("health_digest"), str)
        ):
            raise ReadOnlyError("shadow decision record schema violated")
        health = by_digest.get(data["health_digest"])
        if health is None:
            raise ReadOnlyError("decision health evidence is missing")
        # Match the writer's snapshot binding. Canonical bytes also distinguish
        # booleans, integer base units and floating-point lookalikes.
        if (
            data.get("health") != health["decision"]
            or (health["decision"] == "HALT" and data["decision"] != "halt")
            or any(
                field not in data or canonical_json(data[field]) != canonical_json(health[field])
                for field in ("block", "observed_at", "evidence")
            )
        ):
            raise ReadOnlyError("decision and health snapshot disagree")
        records.append(data | {"digest": digest})
        previous = str(digest)
    return tuple(records)


def _validate_execution_chain(
    connection: sqlite3.Connection,
) -> tuple[tuple[dict[str, object], ...], str]:
    policy_row = connection.execute("SELECT payload FROM policy WHERE id=1").fetchone()
    if policy_row is None:
        raise ReadOnlyError("execution journal policy missing")
    policy_payload = policy_row[0]
    if not isinstance(policy_payload, bytes):
        raise ReadOnlyError("execution journal policy must be bytes")
    policy_hash = sha256_hex(policy_payload)
    records: list[dict[str, object]] = []
    previous = ZERO_HASH
    sequence = 0
    for seq, payload, digest in connection.execute(
        "SELECT seq, payload, digest FROM events ORDER BY seq"
    ):
        if int(seq) != sequence + 1:
            raise ReadOnlyError("execution journal sequence gap")
        data = _decode(payload, int(seq), previous, str(digest))
        schema = data.get("schema")
        allowed_fields = EXECUTION_EVENT_FIELDS_V1 if schema == EXECUTION_SCHEMA_V1 else None
        if schema in {EXECUTION_SCHEMA_V2, EXECUTION_SCHEMA_V3}:
            allowed_fields = EXECUTION_EVENT_FIELDS_V2
        if allowed_fields is None or set(data) != allowed_fields:
            raise ReadOnlyError("execution journal schema violated")
        if data.get("policy_hash") != policy_hash:
            raise ReadOnlyError("execution journal policy mismatch")
        nonce = data.get("nonce")
        if type(nonce) is not int or nonce < 0:
            raise ReadOnlyError("execution journal nonce violated")
        if not isinstance(data.get("state"), str):
            raise ReadOnlyError("execution journal state violated")
        records.append(data | {"digest": digest})
        previous = str(digest)
        sequence = int(seq)
    return tuple(records), policy_hash


def _row_to_record(row: tuple[object, ...]) -> dict[str, object]:
    (
        key,
        content_hash,
        kind,
        payload,
        chain_id,
        number,
        block_hash,
        source,
        retrieved_at,
        request_hash,
        raw_hash,
        interpretation_hash,
        version,
        request,
        raw,
        interpretation,
    ) = row
    block = None
    if (chain_id, number, block_hash) != (None, None, None):
        if (
            type(chain_id) is not int
            or type(number) is not int
            or not isinstance(block_hash, str)
            or not re.fullmatch(r"0x[0-9a-f]{64}", block_hash)
        ):
            raise ReadOnlyError("incomplete evidence block")
        try:
            block = BlockRef(chain_id, number, block_hash)
        except ValueError as exc:
            raise ReadOnlyError("invalid evidence block") from exc
    if (
        not isinstance(kind, str)
        or not isinstance(source, str)
        or not isinstance(retrieved_at, str)
        or not retrieved_at
        or not isinstance(content_hash, str)
        or not isinstance(request_hash, str)
        or not isinstance(raw_hash, str)
        or not isinstance(interpretation_hash, str)
        or type(version) is not int
        or not isinstance(payload, bytes)
        or not (request is None or isinstance(request, bytes))
        or not (raw is None or isinstance(raw, bytes))
        or not (interpretation is None or isinstance(interpretation, bytes))
    ):
        raise ReadOnlyError("invalid evidence row")
    try:
        ref = EvidenceRef(
            kind,
            content_hash,
            block,
            source,
            retrieved_at,
            request_hash,
            raw_hash,
            interpretation_hash,
            version,
        )
        EvidenceStore.verify_record(ref, payload, request, raw, interpretation)
        if EvidenceStore.evidence_key(ref) != key:
            raise ValueError("evidence identity mismatch")
    except ValueError as exc:
        raise ReadOnlyError("evidence identity or payload hash mismatch") from exc
    # Retain opaque bytes, including ambiguous JSON, without inventing a
    # decoded meaning. Verify the result can be serialized as UTF-8.
    try:
        decoded = strict_json_value(payload)
        validate_projection(decoded, exact=True)
        encoding = "json"
    except ValueError, RecursionError:
        decoded = payload.hex()
        encoding = "hex"
    return {
        "evidence_key": key,
        "content_hash": content_hash,
        "kind": kind,
        "chain_id": chain_id,
        "block": None
        if block is None
        else {
            "chain_id": block.chain_id,
            "number": block.number,
            "block_hash": block.block_hash,
        },
        "source": source,
        "retrieved_at": retrieved_at,
        "request_hash": request_hash,
        "raw_response_hash": raw_hash,
        "interpretation_hash": interpretation_hash,
        "schema_version": version,
        "payload": decoded,
        "payload_encoding": encoding,
    }


class ReadOnlyDatabases:
    def __init__(self, config: ServerConfig) -> None:
        self._config = config
        self._shadow: sqlite3.Connection | None = None
        self._evidence: sqlite3.Connection | None = None
        self._execution: sqlite3.Connection | None = None
        self._snapshots: dict[str, _ValidatedSnapshot] = {}
        self._readiness: tuple[str, LpReleaseAssessment] | None = None
        try:
            if config.databases.shadow is not None:
                self._shadow = _open_ro(config.databases.shadow)
            if config.databases.evidence is not None:
                self._evidence = _open_ro(config.databases.evidence)
            if config.databases.execution is not None:
                self._execution = _open_ro(config.databases.execution)
        except sqlite3.Error:
            self.close()
            raise

    def close(self) -> None:
        for connection in (self._shadow, self._evidence, self._execution):
            if connection is not None:
                connection.close()
        self._shadow = None
        self._evidence = None
        self._execution = None
        self._snapshots.clear()
        self._readiness = None

    def _require(self, connection: sqlite3.Connection | None, name: str) -> sqlite3.Connection:
        if connection is None:
            raise ReadOnlyError(f"{name} database is not configured", code="unconfigured")
        return connection

    # ----- Validated snapshot (memoized hash-chain validation) -----

    def _validated(self, source: Literal["shadow", "execution"]) -> _ValidatedSnapshot:
        # Source ownership is independent: a corrupt execution journal cannot
        # conceal a verified shadow HALT, nor can it validate the other source.
        connection = self._require(self._shadow if source == "shadow" else self._execution, source)
        try:
            with ExitStack() as transaction:
                connection.execute("BEGIN")
                transaction.callback(connection.rollback)
                probe = (connection.execute("PRAGMA data_version").fetchone()[0],)
                snapshot = self._snapshots.get(source)
                if snapshot is not None and snapshot.probe == probe:
                    return snapshot
                self._snapshots.pop(source, None)
                if source == "shadow":
                    observations = _validate_observation_chain(connection)
                    decisions = _validate_decision_chain(connection, observations)
                    snapshot = _ValidatedSnapshot(probe, observations, decisions)
                else:
                    snapshot = _ValidatedSnapshot(
                        probe, execution=_validate_execution_chain(connection)
                    )
            self._snapshots[source] = snapshot
            return snapshot
        except (sqlite3.Error, TypeError, ValueError, RecursionError) as exc:
            self._snapshots.pop(source, None)
            raise ReadOnlyError("journal database unreadable") from exc

    # ----- Shadow health chain -----

    def shadow_chains(
        self,
    ) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
        """Return health and decisions from a single validated SQLite snapshot."""
        snapshot = self._validated("shadow")
        return snapshot.observations, snapshot.decisions

    def health_chain(self) -> tuple[dict[str, object], ...]:
        return self._validated("shadow").observations

    def decision_chain(self) -> tuple[dict[str, object], ...]:
        return self._validated("shadow").decisions

    # ----- Evidence -----

    def evidence_page(
        self,
        *,
        kind: str | None = None,
        chain_id: int | None = None,
        source: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Page:
        """Serve a validated evidence page with filtering pushed into SQL."""
        connection = self._require(self._evidence, "evidence")
        filters = {"kind": kind, "chain_id": chain_id, "source": source}
        params = {key: value for key, value in filters.items() if value is not None}
        count_statement, page_statement = _EVIDENCE_PAGES[tuple(params)]
        try:
            with connection:
                connection.execute("BEGIN")
                total = int(connection.execute(count_statement, params).fetchone()[0])
                rows = connection.execute(
                    page_statement,
                    {**params, "limit": limit, "offset": offset},
                ).fetchall()
        except sqlite3.Error as exc:
            raise ReadOnlyError("evidence database unreadable") from exc
        return Page(items=tuple(_row_to_record(row) for row in rows), total=total, next_seq=None)

    def evidence_by_key(self, evidence_key: str) -> dict[str, object] | None:
        connection = self._require(self._evidence, "evidence")
        try:
            row = connection.execute(
                _EVIDENCE_SELECT + " WHERE evidence_key = ?",
                (evidence_key,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise ReadOnlyError("evidence database unreadable") from exc
        return _row_to_record(row) if row is not None else None

    # ----- Execution journal -----

    def execution_events(self) -> tuple[tuple[dict[str, object], ...], str]:
        events, policy_hash = self._validated("execution").execution
        return events, policy_hash

    def execution_summary(self) -> dict[str, object]:
        events, policy_hash = self.execution_events()
        by_intent: dict[str, dict[str, object]] = {}
        for event in events:
            identity = str(event["intent_hash"])
            by_intent[identity] = event
        open_records = tuple(
            event
            for event in by_intent.values()
            if str(event["state"]) not in {"closed", "expired"}
        )
        return {
            "policy_hash": policy_hash,
            "total_events": len(events),
            "intent_count": len(by_intent),
            "open_intents": len(open_records),
            "latest": events[-1] if events else None,
        }

    # ----- Readiness -----

    def readiness(self, *, as_of: str | None = None) -> LpReleaseAssessment:
        manifest = self._config.databases.readiness_manifest
        if manifest is None:
            raise ReadOnlyError("readiness manifest is not configured", code="unconfigured")
        try:
            raw = manifest.read_bytes()
        except OSError as exc:
            raise ReadOnlyError(f"readiness manifest unreadable: {exc}") from exc
        # Cache parsing, never time-dependent eligibility. A content hash does
        # not stop evidence from expiring, and is not a signature verification.
        probe = sha256_hex(raw)
        cached = self._readiness
        try:
            evaluated_at = as_of if as_of is not None else datetime.now(UTC).isoformat()
            assessment = (
                LpReleaseAssessment(evaluated_at, cached[1].gates)
                if cached is not None and cached[0] == probe
                else parse_assessment(raw, as_of=evaluated_at)
            )
        except (ValueError, TypeError, KeyError) as exc:
            self._readiness = None
            raise ReadOnlyError("readiness manifest unreadable") from exc
        self._readiness = (probe, assessment)
        return assessment

    # ----- Health -----

    def sources_status(self) -> dict[str, DataSourceStatus]:
        statuses: dict[str, DataSourceStatus] = {}
        for name, connection in (
            ("shadow", self._shadow),
            ("evidence", self._evidence),
            ("execution", self._execution),
        ):
            if connection is None:
                statuses[name] = DataSourceStatus(False, "unconfigured")
                continue
            try:
                if name == "shadow":
                    self._validated("shadow")
                elif name == "evidence":
                    # This is a schema/readability probe. Full provenance and
                    # byte verification is scoped to each requested page or key.
                    connection.execute(_EVIDENCE_SELECT + " LIMIT 0")
                    statuses[name] = DataSourceStatus(True, "readable")
                    continue
                else:
                    self._validated("execution")
                statuses[name] = DataSourceStatus(True, "verified")
            except (ReadOnlyError, sqlite3.Error) as exc:
                statuses[name] = DataSourceStatus(False, "corrupt", str(exc))
        try:
            self.readiness()
            statuses["readiness"] = DataSourceStatus(True, "verified")
        except ReadOnlyError as exc:
            statuses["readiness"] = DataSourceStatus(False, exc.code)
        return statuses
