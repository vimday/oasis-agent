"""Unified bidirectional candidate arbiter with anti-self-bidding (P5).

Arbitrates competing FAST and SLOW lane candidates symmetrically using strict
integer units, persistent SQLite reservation/HALT state with SHA-256 row digests,
atomic superseding of unsubmitted RESERVED incumbents, hard rejection of
in-flight (SUBMITTED/UNKNOWN) pool self-bids and nonce locks, disjoint lane
account enforcement, and lane/global/inventory capital caps.

This module carries zero signing, key, RPC, or broadcast authority.
"""

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Final, Literal, Self

from oasis_agent.errors import ExecutionBlockedError

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_BPS_DENOM: Final[int] = 10_000


class ArbiterError(ExecutionBlockedError):
    """Base error for candidate arbiter failures."""


class ArbiterIntegrityError(ArbiterError):
    """Raised when durable arbiter storage fails SHA-256 integrity verification."""


class ArbiterLane(StrEnum):
    FAST = "fast"
    SLOW = "slow"


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    SUBMITTED = "submitted"
    UNKNOWN = "unknown"
    SETTLED = "settled"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"


class ArbitrationDecisionKind(StrEnum):
    ACCEPTED = "accepted"
    ACCEPTED_SUPERSEDED_INCUMBENT = "accepted_superseded_incumbent"
    REJECTED_HALTED = "rejected_halted"
    REJECTED_STALE_EPOCH = "rejected_stale_epoch"
    REJECTED_NONPOSITIVE_EV = "rejected_nonpositive_ev"
    REJECTED_SELF_BID_INFLIGHT = "rejected_self_bid_inflight"
    REJECTED_LOWER_EV_CONFLICT = "rejected_lower_ev_conflict"
    REJECTED_LANE_BUDGET = "rejected_lane_budget"
    REJECTED_GLOBAL_BUDGET = "rejected_global_budget"
    REJECTED_INVENTORY_CONFLICT = "rejected_inventory_conflict"
    REJECTED_NONCE_LOCKED = "rejected_nonce_locked"
    REJECTED_INVALID_ACCOUNT = "rejected_invalid_account"


_ACTIVE_STATUSES: Final[frozenset[ReservationStatus]] = frozenset(
    {ReservationStatus.RESERVED, ReservationStatus.SUBMITTED, ReservationStatus.UNKNOWN}
)
_INFLIGHT_STATUSES: Final[frozenset[ReservationStatus]] = frozenset(
    {ReservationStatus.SUBMITTED, ReservationStatus.UNKNOWN}
)


def _require_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_sha256_hex(value: object, name: str) -> str:
    if not isinstance(value, str) or _SHA256_HEX_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256 digest")
    return value


def _canonical_digest(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def check_replacement_fee_bump(
    old_priority_wei: int,
    old_max_fee_wei: int,
    new_priority_wei: int,
    new_max_fee_wei: int,
    min_bump_bps: int = 1000,
) -> bool:
    """Exact integer EIP-1559 replacement fee bump check (default 10% = 1000 bps)."""
    old_p = _require_strict_int(old_priority_wei, "old_priority_wei", non_negative=True)
    old_m = _require_strict_int(old_max_fee_wei, "old_max_fee_wei", non_negative=True)
    new_p = _require_strict_int(new_priority_wei, "new_priority_wei", non_negative=True)
    new_m = _require_strict_int(new_max_fee_wei, "new_max_fee_wei", non_negative=True)
    bump = _require_strict_int(min_bump_bps, "min_bump_bps", non_negative=True)
    mult = _BPS_DENOM + bump
    return new_p * _BPS_DENOM >= old_p * mult and new_m * _BPS_DENOM >= old_m * mult


@dataclass(frozen=True, slots=True)
class ArbiterCandidate:
    """Immutable strategy candidate submitted for lane-symmetric arbitration."""

    candidate_id: str
    lane: ArbiterLane
    chain_id: int
    account: str
    epoch_id: int
    block_number: int
    block_hash: str
    pools: frozenset[str]
    route_ids: tuple[str, ...]
    anchor_token: str
    principal_base_units: int
    capital_usd_micros: int
    net_profit_usd_micros: int
    ev_usd_micros: int
    revert_cost_usd_micros: int
    gas_limit: int
    priority_fee_per_gas_wei: int
    compute_elapsed_ns: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_id", _require_nonempty_str(self.candidate_id, "id"))
        if not isinstance(self.lane, ArbiterLane):
            raise TypeError("lane must be an ArbiterLane")
        chain_id = _require_strict_int(self.chain_id, "chain_id", non_negative=True)
        if chain_id <= 0:
            raise ValueError("chain_id must be positive")
        object.__setattr__(self, "account", _require_nonempty_str(self.account, "account").lower())
        _require_strict_int(self.epoch_id, "epoch_id", non_negative=True)
        _require_strict_int(self.block_number, "block_number", non_negative=True)
        object.__setattr__(
            self, "block_hash", _require_nonempty_str(self.block_hash, "block_hash").lower()
        )
        if not isinstance(self.pools, frozenset) or not self.pools:
            raise ValueError("pools must be a non-empty frozenset")
        normalized_pools = frozenset(
            _require_nonempty_str(p, "pool_id").lower() for p in self.pools
        )
        object.__setattr__(self, "pools", normalized_pools)
        if not isinstance(self.route_ids, tuple) or not self.route_ids:
            raise ValueError("route_ids must be a non-empty tuple")
        normalized_routes = tuple(_require_nonempty_str(r, "route_id") for r in self.route_ids)
        object.__setattr__(self, "route_ids", normalized_routes)
        object.__setattr__(
            self, "anchor_token", _require_nonempty_str(self.anchor_token, "anchor_token").lower()
        )
        _require_strict_int(self.principal_base_units, "principal_base_units", non_negative=True)
        _require_strict_int(self.capital_usd_micros, "capital_usd_micros", non_negative=True)
        _require_strict_int(self.net_profit_usd_micros, "net_profit_usd_micros")
        _require_strict_int(self.ev_usd_micros, "ev_usd_micros")
        _require_strict_int(
            self.revert_cost_usd_micros, "revert_cost_usd_micros", non_negative=True
        )
        _require_strict_int(self.gas_limit, "gas_limit", non_negative=True)
        _require_strict_int(
            self.priority_fee_per_gas_wei, "priority_fee_per_gas_wei", non_negative=True
        )
        _require_strict_int(self.compute_elapsed_ns, "compute_elapsed_ns", non_negative=True)


@dataclass(frozen=True, slots=True)
class ArbiterPolicy:
    """Hard capital, superseding, account isolation, and inventory caps."""

    global_cap_usd_micros: int = 500_000_000
    fast_lane_cap_usd_micros: int = 250_000_000
    slow_lane_cap_usd_micros: int = 250_000_000
    min_ev_improvement_usd_micros: int = 1
    enforce_disjoint_lane_accounts: bool = True
    min_replacement_bump_bps: int = 1000
    inventory_caps_base_units: Mapping[tuple[int, str, str], int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_strict_int(self.global_cap_usd_micros, "global_cap_usd_micros", non_negative=True)
        _require_strict_int(
            self.fast_lane_cap_usd_micros, "fast_lane_cap_usd_micros", non_negative=True
        )
        _require_strict_int(
            self.slow_lane_cap_usd_micros, "slow_lane_cap_usd_micros", non_negative=True
        )
        _require_strict_int(
            self.min_ev_improvement_usd_micros,
            "min_ev_improvement_usd_micros",
            non_negative=True,
        )
        if type(self.enforce_disjoint_lane_accounts) is not bool:
            raise TypeError("enforce_disjoint_lane_accounts must be a bool")
        _require_strict_int(
            self.min_replacement_bump_bps, "min_replacement_bump_bps", non_negative=True
        )
        normalized_caps: dict[tuple[int, str, str], int] = {}
        for key, cap in self.inventory_caps_base_units.items():
            if not isinstance(key, tuple) or len(key) != 3:
                raise ValueError("inventory cap key must be (chain_id, account, token)")
            chain_id, account, token = key
            _require_strict_int(chain_id, "inventory cap chain_id", non_negative=True)
            if chain_id <= 0:
                raise ValueError("inventory cap chain_id must be positive")
            norm_key = (
                chain_id,
                _require_nonempty_str(account, "inventory cap account").lower(),
                _require_nonempty_str(token, "inventory cap token").lower(),
            )
            checked_cap = _require_strict_int(cap, "inventory cap value", non_negative=True)
            if norm_key in normalized_caps and normalized_caps[norm_key] != checked_cap:
                raise ValueError(f"conflicting inventory cap for {norm_key!r}")
            normalized_caps[norm_key] = checked_cap
        object.__setattr__(self, "inventory_caps_base_units", MappingProxyType(normalized_caps))

    def lane_cap_usd_micros(self, lane: ArbiterLane) -> int:
        if lane == ArbiterLane.FAST:
            return self.fast_lane_cap_usd_micros
        return self.slow_lane_cap_usd_micros


@dataclass(frozen=True, slots=True)
class ArbitrationDecision:
    """Result of evaluating one candidate against active arbiter state."""

    kind: ArbitrationDecisionKind
    accepted: bool
    candidate_id: str
    lane: ArbiterLane
    superseded_ids: tuple[str, ...]
    reason: str
    epoch_id: int
    execution_eligible: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ArbiterMetrics:
    """Exact integer accounting and conflict telemetry snapshot."""

    accepted_count: int
    superseded_count: int
    fast_superseded_by_slow: int
    slow_superseded_by_fast: int
    duplicate_bids_prevented: int
    budget_conflicts_prevented: int
    nonce_conflicts_prevented: int
    inventory_conflicts_prevented: int
    stale_epoch_rejections: int
    unresolved_commitments_held: int
    used_global_usd_micros: int
    used_fast_usd_micros: int
    used_slow_usd_micros: int


@dataclass(slots=True)
class _ReservationRecord:
    candidate_id: str
    lane: ArbiterLane
    status: ReservationStatus
    chain_id: int
    account: str
    epoch_id: int
    block_number: int
    block_hash: str
    pools: frozenset[str]
    route_ids: tuple[str, ...]
    anchor_token: str
    principal_base_units: int
    capital_usd_micros: int
    net_profit_usd_micros: int
    ev_usd_micros: int
    revert_cost_usd_micros: int
    gas_limit: int
    priority_fee_per_gas_wei: int
    compute_elapsed_ns: int
    nonce: int | None = None
    tx_hash_digest: str | None = None
    reconciliation_digest: str | None = None
    note: str = ""

    def digest_payload(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "lane": self.lane.value,
            "status": self.status.value,
            "chain_id": self.chain_id,
            "account": self.account,
            "epoch_id": self.epoch_id,
            "block_number": self.block_number,
            "block_hash": self.block_hash,
            "pools": sorted(self.pools),
            "route_ids": list(self.route_ids),
            "anchor_token": self.anchor_token,
            "principal_base_units": str(self.principal_base_units),
            "capital_usd_micros": str(self.capital_usd_micros),
            "net_profit_usd_micros": str(self.net_profit_usd_micros),
            "ev_usd_micros": str(self.ev_usd_micros),
            "revert_cost_usd_micros": str(self.revert_cost_usd_micros),
            "gas_limit": str(self.gas_limit),
            "priority_fee_per_gas_wei": str(self.priority_fee_per_gas_wei),
            "compute_elapsed_ns": str(self.compute_elapsed_ns),
            "nonce": self.nonce,
            "tx_hash_digest": self.tx_hash_digest,
            "reconciliation_digest": self.reconciliation_digest,
            "note": self.note,
        }

    def row_digest(self) -> str:
        return _canonical_digest(self.digest_payload())


class UnifiedCandidateArbiter:
    """Thread-safe, optionally SQLite-backed bidirectional candidate arbiter."""

    def __init__(
        self,
        policy: ArbiterPolicy | None = None,
        *,
        db_path: Path | None = None,
    ) -> None:
        self._policy = policy if policy is not None else ArbiterPolicy()
        self._lock = threading.RLock()
        self._records: dict[str, _ReservationRecord] = {}
        self._halted = False
        self._halt_reason = ""
        self._last_operator_id = ""
        self._last_audit_digest = ""

        self._accepted_count = 0
        self._superseded_count = 0
        self._fast_superseded_by_slow = 0
        self._slow_superseded_by_fast = 0
        self._duplicate_bids_prevented = 0
        self._budget_conflicts_prevented = 0
        self._nonce_conflicts_prevented = 0
        self._inventory_conflicts_prevented = 0
        self._stale_epoch_rejections = 0

        self._durable = db_path is not None
        self._conn: sqlite3.Connection | None = None
        if db_path is not None:
            resolved = Path(db_path)
            resolved.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(resolved), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                self._init_schema(conn)
                self._load_and_verify(conn)
            except BaseException:
                conn.close()
                raise
            self._conn = conn

    @property
    def policy(self) -> ArbiterPolicy:
        return self._policy

    @property
    def is_halted(self) -> bool:
        with self._lock:
            return self._halted

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                candidate_id TEXT PRIMARY KEY,
                lane TEXT NOT NULL,
                status TEXT NOT NULL,
                chain_id INTEGER NOT NULL,
                account TEXT NOT NULL,
                epoch_id INTEGER NOT NULL,
                block_number INTEGER NOT NULL,
                block_hash TEXT NOT NULL,
                pools_json TEXT NOT NULL,
                route_ids_json TEXT NOT NULL,
                anchor_token TEXT NOT NULL,
                principal_base_units TEXT NOT NULL,
                capital_usd_micros TEXT NOT NULL,
                net_profit_usd_micros TEXT NOT NULL,
                ev_usd_micros TEXT NOT NULL,
                revert_cost_usd_micros TEXT NOT NULL,
                gas_limit TEXT NOT NULL,
                priority_fee_per_gas_wei TEXT NOT NULL,
                compute_elapsed_ns TEXT NOT NULL,
                nonce INTEGER,
                tx_hash_digest TEXT,
                reconciliation_digest TEXT,
                note TEXT NOT NULL,
                row_digest TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS arbiter_state (
                state_key TEXT PRIMARY KEY,
                state_value TEXT NOT NULL,
                row_digest TEXT NOT NULL
            )
            """
        )

    def _state_digest(self, key: str, value: str) -> str:
        return _canonical_digest({"state_key": key, "state_value": value})

    def _load_and_verify(self, conn: sqlite3.Connection) -> None:
        state_rows = conn.execute(
            "SELECT state_key, state_value, row_digest FROM arbiter_state"
        ).fetchall()
        for row in state_rows:
            key = str(row["state_key"])
            value = str(row["state_value"])
            stored_digest = str(row["row_digest"])
            expected_digest = self._state_digest(key, value)
            if stored_digest != expected_digest:
                raise ArbiterIntegrityError(f"arbiter_state integrity check failed for key={key!r}")
            if key == "halted":
                if value not in ("0", "1"):
                    raise ArbiterIntegrityError(f"invalid persisted halted flag: {value!r}")
                self._halted = value == "1"
            elif key == "halt_reason":
                self._halt_reason = value
            elif key == "last_operator_id":
                self._last_operator_id = value
            elif key == "last_audit_digest":
                self._last_audit_digest = value

        rows = conn.execute("SELECT * FROM reservations").fetchall()
        for row in rows:
            try:
                pools_raw = json.loads(str(row["pools_json"]))
                routes_raw = json.loads(str(row["route_ids_json"]))
                if not isinstance(pools_raw, list) or not isinstance(routes_raw, list):
                    raise ArbiterIntegrityError("corrupt pools or route_ids JSON")
                record = _ReservationRecord(
                    candidate_id=str(row["candidate_id"]),
                    lane=ArbiterLane(str(row["lane"])),
                    status=ReservationStatus(str(row["status"])),
                    chain_id=int(row["chain_id"]),
                    account=str(row["account"]),
                    epoch_id=int(row["epoch_id"]),
                    block_number=int(row["block_number"]),
                    block_hash=str(row["block_hash"]),
                    pools=frozenset(str(p) for p in pools_raw),
                    route_ids=tuple(str(r) for r in routes_raw),
                    anchor_token=str(row["anchor_token"]),
                    principal_base_units=int(str(row["principal_base_units"]), 10),
                    capital_usd_micros=int(str(row["capital_usd_micros"]), 10),
                    net_profit_usd_micros=int(str(row["net_profit_usd_micros"]), 10),
                    ev_usd_micros=int(str(row["ev_usd_micros"]), 10),
                    revert_cost_usd_micros=int(str(row["revert_cost_usd_micros"]), 10),
                    gas_limit=int(str(row["gas_limit"]), 10),
                    priority_fee_per_gas_wei=int(str(row["priority_fee_per_gas_wei"]), 10),
                    compute_elapsed_ns=int(str(row["compute_elapsed_ns"]), 10),
                    nonce=None if row["nonce"] is None else int(row["nonce"]),
                    tx_hash_digest=(
                        None if row["tx_hash_digest"] is None else str(row["tx_hash_digest"])
                    ),
                    reconciliation_digest=(
                        None
                        if row["reconciliation_digest"] is None
                        else str(row["reconciliation_digest"])
                    ),
                    note=str(row["note"]),
                )
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise ArbiterIntegrityError(f"corrupt reservation row: {exc}") from exc
            stored_digest = str(row["row_digest"])
            if stored_digest != record.row_digest():
                raise ArbiterIntegrityError(
                    f"reservation integrity check failed for candidate_id={record.candidate_id!r}"
                )
            self._records[record.candidate_id] = record

    @staticmethod
    def _upsert_record_sql(conn: sqlite3.Connection, record: _ReservationRecord) -> None:
        digest = record.row_digest()
        conn.execute(
            """
            INSERT OR REPLACE INTO reservations (
                candidate_id, lane, status, chain_id, account, epoch_id,
                block_number, block_hash, pools_json, route_ids_json,
                anchor_token, principal_base_units, capital_usd_micros,
                net_profit_usd_micros, ev_usd_micros, revert_cost_usd_micros,
                gas_limit, priority_fee_per_gas_wei, compute_elapsed_ns,
                nonce, tx_hash_digest, reconciliation_digest, note, row_digest
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?
            )
            """,
            (
                record.candidate_id,
                record.lane.value,
                record.status.value,
                record.chain_id,
                record.account,
                record.epoch_id,
                record.block_number,
                record.block_hash,
                json.dumps(sorted(record.pools), separators=(",", ":")),
                json.dumps(list(record.route_ids), separators=(",", ":")),
                record.anchor_token,
                str(record.principal_base_units),
                str(record.capital_usd_micros),
                str(record.net_profit_usd_micros),
                str(record.ev_usd_micros),
                str(record.revert_cost_usd_micros),
                str(record.gas_limit),
                str(record.priority_fee_per_gas_wei),
                str(record.compute_elapsed_ns),
                record.nonce,
                record.tx_hash_digest,
                record.reconciliation_digest,
                record.note,
                digest,
            ),
        )

    def _upsert_state_sql(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO arbiter_state (state_key, state_value, row_digest)
            VALUES (?, ?, ?)
            """,
            (key, value, self._state_digest(key, value)),
        )

    def _writer(self) -> sqlite3.Connection | None:
        if self._durable and self._conn is None:
            raise ArbiterError("durable reservation journal is closed")
        return self._conn

    def _persist_records_tx(self, records: tuple[_ReservationRecord, ...]) -> None:
        conn = self._writer()
        if conn is None:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for record in records:
                self._upsert_record_sql(conn, record)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _persist_state_tx(self, pairs: tuple[tuple[str, str], ...]) -> None:
        conn = self._writer()
        if conn is None:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for key, value in pairs:
                self._upsert_state_sql(conn, key, value)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _reject(
        self,
        candidate: ArbiterCandidate,
        kind: ArbitrationDecisionKind,
        reason: str,
    ) -> ArbitrationDecision:
        return ArbitrationDecision(
            kind=kind,
            accepted=False,
            candidate_id=candidate.candidate_id,
            lane=candidate.lane,
            superseded_ids=(),
            reason=reason,
            epoch_id=candidate.epoch_id,
        )

    def submit_candidate(
        self,
        candidate: ArbiterCandidate,
        *,
        current_epoch: int,
    ) -> ArbitrationDecision:
        """Evaluate and atomically reserve a candidate with identical rules for both lanes."""
        checked_epoch = _require_strict_int(current_epoch, "current_epoch", non_negative=True)
        with self._lock:
            if candidate.candidate_id in self._records:
                raise ValueError(f"duplicate candidate_id: {candidate.candidate_id!r}")

            if self._halted:
                return self._reject(
                    candidate,
                    ArbitrationDecisionKind.REJECTED_HALTED,
                    f"arbiter halted: {self._halt_reason}",
                )

            if candidate.epoch_id != checked_epoch:
                self._stale_epoch_rejections += 1
                return self._reject(
                    candidate,
                    ArbitrationDecisionKind.REJECTED_STALE_EPOCH,
                    f"candidate epoch {candidate.epoch_id} != current epoch {checked_epoch}",
                )

            if candidate.ev_usd_micros <= 0:
                return self._reject(
                    candidate,
                    ArbitrationDecisionKind.REJECTED_NONPOSITIVE_EV,
                    f"non-positive EV: {candidate.ev_usd_micros}",
                )

            active_records = [r for r in self._records.values() if r.status in _ACTIVE_STATUSES]

            if self._policy.enforce_disjoint_lane_accounts:
                for rec in active_records:
                    if rec.account == candidate.account and rec.lane != candidate.lane:
                        return self._reject(
                            candidate,
                            ArbitrationDecisionKind.REJECTED_INVALID_ACCOUNT,
                            f"account {candidate.account} is actively bound to {rec.lane.value}",
                        )

            for rec in active_records:
                if (
                    rec.status in _INFLIGHT_STATUSES
                    and rec.chain_id == candidate.chain_id
                    and not rec.pools.isdisjoint(candidate.pools)
                ):
                    self._duplicate_bids_prevented += 1
                    return self._reject(
                        candidate,
                        ArbitrationDecisionKind.REJECTED_SELF_BID_INFLIGHT,
                        f"pool conflict with in-flight {rec.status.value} {rec.candidate_id}",
                    )

            for rec in active_records:
                if (
                    rec.status in _INFLIGHT_STATUSES
                    and rec.chain_id == candidate.chain_id
                    and rec.account == candidate.account
                ):
                    self._nonce_conflicts_prevented += 1
                    return self._reject(
                        candidate,
                        ArbitrationDecisionKind.REJECTED_NONCE_LOCKED,
                        f"nonce locked by {rec.status.value} {rec.candidate_id}",
                    )

            conflicts = [
                rec
                for rec in active_records
                if rec.status == ReservationStatus.RESERVED
                and rec.chain_id == candidate.chain_id
                and not rec.pools.isdisjoint(candidate.pools)
            ]
            if conflicts:
                incumbent_ev_sum = sum(r.ev_usd_micros for r in conflicts)
                required_ev = incumbent_ev_sum + self._policy.min_ev_improvement_usd_micros
                if candidate.ev_usd_micros < required_ev:
                    self._duplicate_bids_prevented += 1
                    return self._reject(
                        candidate,
                        ArbitrationDecisionKind.REJECTED_LOWER_EV_CONFLICT,
                        f"challenger EV {candidate.ev_usd_micros} < required {required_ev}",
                    )

            superseded_set = {r.candidate_id for r in conflicts}
            remaining = [r for r in active_records if r.candidate_id not in superseded_set]

            used_lane = sum(r.capital_usd_micros for r in remaining if r.lane == candidate.lane)
            lane_cap = self._policy.lane_cap_usd_micros(candidate.lane)
            if used_lane + candidate.capital_usd_micros > lane_cap:
                self._budget_conflicts_prevented += 1
                return self._reject(
                    candidate,
                    ArbitrationDecisionKind.REJECTED_LANE_BUDGET,
                    f"{candidate.lane.value} lane cap exceeded: "
                    f"{used_lane + candidate.capital_usd_micros} > {lane_cap}",
                )

            used_global = sum(r.capital_usd_micros for r in remaining)
            if used_global + candidate.capital_usd_micros > self._policy.global_cap_usd_micros:
                self._budget_conflicts_prevented += 1
                return self._reject(
                    candidate,
                    ArbitrationDecisionKind.REJECTED_GLOBAL_BUDGET,
                    f"global cap exceeded: {used_global + candidate.capital_usd_micros} > "
                    f"{self._policy.global_cap_usd_micros}",
                )

            inv_key = (candidate.chain_id, candidate.account, candidate.anchor_token)
            inv_cap = self._policy.inventory_caps_base_units.get(inv_key)
            if inv_cap is not None:
                used_inv = sum(
                    r.principal_base_units
                    for r in remaining
                    if (r.chain_id, r.account, r.anchor_token) == inv_key
                )
                if used_inv + candidate.principal_base_units > inv_cap:
                    self._inventory_conflicts_prevented += 1
                    return self._reject(
                        candidate,
                        ArbitrationDecisionKind.REJECTED_INVENTORY_CONFLICT,
                        f"inventory cap exceeded for {inv_key!r}: "
                        f"{used_inv + candidate.principal_base_units} > {inv_cap}",
                    )

            new_record = _ReservationRecord(
                candidate_id=candidate.candidate_id,
                lane=candidate.lane,
                status=ReservationStatus.RESERVED,
                chain_id=candidate.chain_id,
                account=candidate.account,
                epoch_id=candidate.epoch_id,
                block_number=candidate.block_number,
                block_hash=candidate.block_hash,
                pools=candidate.pools,
                route_ids=candidate.route_ids,
                anchor_token=candidate.anchor_token,
                principal_base_units=candidate.principal_base_units,
                capital_usd_micros=candidate.capital_usd_micros,
                net_profit_usd_micros=candidate.net_profit_usd_micros,
                ev_usd_micros=candidate.ev_usd_micros,
                revert_cost_usd_micros=candidate.revert_cost_usd_micros,
                gas_limit=candidate.gas_limit,
                priority_fee_per_gas_wei=candidate.priority_fee_per_gas_wei,
                compute_elapsed_ns=candidate.compute_elapsed_ns,
            )

            updated_superseded: list[_ReservationRecord] = []
            for inc in conflicts:
                clone = _ReservationRecord(
                    candidate_id=inc.candidate_id,
                    lane=inc.lane,
                    status=ReservationStatus.SUPERSEDED,
                    chain_id=inc.chain_id,
                    account=inc.account,
                    epoch_id=inc.epoch_id,
                    block_number=inc.block_number,
                    block_hash=inc.block_hash,
                    pools=inc.pools,
                    route_ids=inc.route_ids,
                    anchor_token=inc.anchor_token,
                    principal_base_units=inc.principal_base_units,
                    capital_usd_micros=inc.capital_usd_micros,
                    net_profit_usd_micros=inc.net_profit_usd_micros,
                    ev_usd_micros=inc.ev_usd_micros,
                    revert_cost_usd_micros=inc.revert_cost_usd_micros,
                    gas_limit=inc.gas_limit,
                    priority_fee_per_gas_wei=inc.priority_fee_per_gas_wei,
                    compute_elapsed_ns=inc.compute_elapsed_ns,
                    nonce=inc.nonce,
                    tx_hash_digest=inc.tx_hash_digest,
                    reconciliation_digest=inc.reconciliation_digest,
                    note=f"superseded_by:{candidate.candidate_id}",
                )
                updated_superseded.append(clone)

            self._persist_records_tx((*updated_superseded, new_record))

            superseded_ids = tuple(sorted(r.candidate_id for r in updated_superseded))
            for rec in updated_superseded:
                self._records[rec.candidate_id] = rec
                self._superseded_count += 1
                if rec.lane == ArbiterLane.FAST and candidate.lane == ArbiterLane.SLOW:
                    self._fast_superseded_by_slow += 1
                elif rec.lane == ArbiterLane.SLOW and candidate.lane == ArbiterLane.FAST:
                    self._slow_superseded_by_fast += 1

            self._records[new_record.candidate_id] = new_record
            self._accepted_count += 1

            if superseded_ids:
                return ArbitrationDecision(
                    kind=ArbitrationDecisionKind.ACCEPTED_SUPERSEDED_INCUMBENT,
                    accepted=True,
                    candidate_id=candidate.candidate_id,
                    lane=candidate.lane,
                    superseded_ids=superseded_ids,
                    reason=f"superseded {len(superseded_ids)} incumbent reservation(s)",
                    epoch_id=candidate.epoch_id,
                )
            return ArbitrationDecision(
                kind=ArbitrationDecisionKind.ACCEPTED,
                accepted=True,
                candidate_id=candidate.candidate_id,
                lane=candidate.lane,
                superseded_ids=(),
                reason="reserved",
                epoch_id=candidate.epoch_id,
            )

    def _require_record(self, candidate_id: str) -> _ReservationRecord:
        record = self._records.get(candidate_id)
        if record is None:
            raise KeyError(f"unknown candidate_id: {candidate_id!r}")
        return record

    def _clone_with(
        self,
        record: _ReservationRecord,
        *,
        status: ReservationStatus,
        nonce: int | None = None,
        tx_hash_digest: str | None = None,
        reconciliation_digest: str | None = None,
        note: str | None = None,
    ) -> _ReservationRecord:
        return _ReservationRecord(
            candidate_id=record.candidate_id,
            lane=record.lane,
            status=status,
            chain_id=record.chain_id,
            account=record.account,
            epoch_id=record.epoch_id,
            block_number=record.block_number,
            block_hash=record.block_hash,
            pools=record.pools,
            route_ids=record.route_ids,
            anchor_token=record.anchor_token,
            principal_base_units=record.principal_base_units,
            capital_usd_micros=record.capital_usd_micros,
            net_profit_usd_micros=record.net_profit_usd_micros,
            ev_usd_micros=record.ev_usd_micros,
            revert_cost_usd_micros=record.revert_cost_usd_micros,
            gas_limit=record.gas_limit,
            priority_fee_per_gas_wei=record.priority_fee_per_gas_wei,
            compute_elapsed_ns=record.compute_elapsed_ns,
            nonce=record.nonce if nonce is None else nonce,
            tx_hash_digest=record.tx_hash_digest if tx_hash_digest is None else tx_hash_digest,
            reconciliation_digest=(
                record.reconciliation_digest
                if reconciliation_digest is None
                else reconciliation_digest
            ),
            note=record.note if note is None else note,
        )

    def mark_submitted(self, candidate_id: str, *, nonce: int, tx_hash_digest: str) -> None:
        checked_nonce = _require_strict_int(nonce, "nonce", non_negative=True)
        checked_digest = _require_sha256_hex(tx_hash_digest, "tx_hash_digest")
        with self._lock:
            record = self._require_record(candidate_id)
            if record.status != ReservationStatus.RESERVED:
                raise ArbiterError(
                    f"cannot mark_submitted from status {record.status.value} ({candidate_id})"
                )
            updated = self._clone_with(
                record,
                status=ReservationStatus.SUBMITTED,
                nonce=checked_nonce,
                tx_hash_digest=checked_digest,
                note="submitted",
            )
            self._persist_records_tx((updated,))
            self._records[candidate_id] = updated

    def mark_unknown(self, candidate_id: str, *, reason: str) -> None:
        checked_reason = _require_nonempty_str(reason, "reason")
        with self._lock:
            record = self._require_record(candidate_id)
            if record.status not in (ReservationStatus.RESERVED, ReservationStatus.SUBMITTED):
                raise ArbiterError(
                    f"cannot mark_unknown from status {record.status.value} ({candidate_id})"
                )
            updated = self._clone_with(
                record,
                status=ReservationStatus.UNKNOWN,
                note=f"unknown:{checked_reason}",
            )
            self._persist_records_tx((updated,))
            self._records[candidate_id] = updated

    def mark_settled(self, candidate_id: str, *, reconciliation_digest: str) -> None:
        checked_digest = _require_sha256_hex(reconciliation_digest, "reconciliation_digest")
        with self._lock:
            record = self._require_record(candidate_id)
            if record.status not in _INFLIGHT_STATUSES:
                raise ArbiterError(
                    f"cannot mark_settled from status {record.status.value} ({candidate_id})"
                )
            updated = self._clone_with(
                record,
                status=ReservationStatus.SETTLED,
                reconciliation_digest=checked_digest,
                note="settled",
            )
            self._persist_records_tx((updated,))
            self._records[candidate_id] = updated

    def cancel_reserved(self, candidate_id: str) -> None:
        with self._lock:
            record = self._require_record(candidate_id)
            if record.status != ReservationStatus.RESERVED:
                raise ArbiterError(
                    f"cannot cancel reservation in status {record.status.value} ({candidate_id})"
                )
            updated = self._clone_with(
                record,
                status=ReservationStatus.CANCELLED,
                note="cancelled",
            )
            self._persist_records_tx((updated,))
            self._records[candidate_id] = updated

    def halt(self, reason: str) -> None:
        checked_reason = _require_nonempty_str(reason, "reason")
        with self._lock:
            self._persist_state_tx((("halted", "1"), ("halt_reason", checked_reason)))
            self._halted = True
            self._halt_reason = checked_reason

    def clear_halt_with_operator_audit(self, operator_id: str, audit_digest: str) -> None:
        checked_operator = _require_nonempty_str(operator_id, "operator_id")
        checked_audit = _require_sha256_hex(audit_digest, "audit_digest")
        with self._lock:
            self._persist_state_tx(
                (
                    ("halted", "0"),
                    ("halt_reason", ""),
                    ("last_operator_id", checked_operator),
                    ("last_audit_digest", checked_audit),
                )
            )
            self._halted = False
            self._halt_reason = ""
            self._last_operator_id = checked_operator
            self._last_audit_digest = checked_audit

    def get_status(self, candidate_id: str) -> ReservationStatus:
        with self._lock:
            return self._require_record(candidate_id).status

    def metrics(self) -> ArbiterMetrics:
        with self._lock:
            active = [r for r in self._records.values() if r.status in _ACTIVE_STATUSES]
            used_fast = sum(r.capital_usd_micros for r in active if r.lane == ArbiterLane.FAST)
            used_slow = sum(r.capital_usd_micros for r in active if r.lane == ArbiterLane.SLOW)
            unresolved = sum(
                1 for r in self._records.values() if r.status == ReservationStatus.UNKNOWN
            )
            return ArbiterMetrics(
                accepted_count=self._accepted_count,
                superseded_count=self._superseded_count,
                fast_superseded_by_slow=self._fast_superseded_by_slow,
                slow_superseded_by_fast=self._slow_superseded_by_fast,
                duplicate_bids_prevented=self._duplicate_bids_prevented,
                budget_conflicts_prevented=self._budget_conflicts_prevented,
                nonce_conflicts_prevented=self._nonce_conflicts_prevented,
                inventory_conflicts_prevented=self._inventory_conflicts_prevented,
                stale_epoch_rejections=self._stale_epoch_rejections,
                unresolved_commitments_held=unresolved,
                used_global_usd_micros=used_fast + used_slow,
                used_fast_usd_micros=used_fast,
                used_slow_usd_micros=used_slow,
            )


__all__ = [
    "ArbiterCandidate",
    "ArbiterError",
    "ArbiterIntegrityError",
    "ArbiterLane",
    "ArbiterMetrics",
    "ArbiterPolicy",
    "ArbitrationDecision",
    "ArbitrationDecisionKind",
    "ReservationStatus",
    "UnifiedCandidateArbiter",
    "check_replacement_fee_bump",
]
