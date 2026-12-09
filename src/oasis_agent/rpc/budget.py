"""Durable, shared request budgets for read-only observation campaigns.

Reservations are spent before network I/O and never refunded, including failures.
The caller must reuse the same ledger across cycles/restarts; it must not silently
create a replacement ledger when a quota or policy lock rejects a request.
"""

import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from types import TracebackType
from typing import NoReturn, Self

from ..models.common import canonical_json, sha256_hex
from .transport import HttpPoster


def _unique_request_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate RPC request field")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> NoReturn:
    raise ValueError("nonstandard RPC JSON number")


class BudgetClockRegressed(ValueError):
    """The caller's wall clock is behind this source's last recorded stamp."""


def _wall_clock_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    source: str
    max_requests: int
    min_interval_ms: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.source):
            raise ValueError("safe RPC budget source alias required")
        if type(self.max_requests) is not int or not 1 <= self.max_requests <= 1_000_000:
            raise ValueError("RPC request cap must be 1..1000000")
        if type(self.min_interval_ms) is not int or not 0 <= self.min_interval_ms <= 60_000:
            raise ValueError("RPC interval must be 0..60000 integer milliseconds")


@dataclass(frozen=True, slots=True)
class UsageLimit:
    """A cumulative sublimit on an existing ledger, anchored to a reviewed prefix."""

    sequence: int
    digest: str
    identity: tuple[int, int]
    additional_requests: int

    def __post_init__(self) -> None:
        if (
            type(self.sequence) is not int
            or self.sequence < 1
            or re.fullmatch(r"[0-9a-f]{64}", self.digest) is None
            or len(self.identity) != 2
            or any(type(part) is not int or part < 1 for part in self.identity)
            or type(self.additional_requests) is not int
            or self.additional_requests < 1
        ):
            raise ValueError("invalid cumulative RPC sublimit")


class RpcBudget:
    def __init__(
        self,
        path: Path,
        policies: tuple[BudgetPolicy, ...],
        *,
        require_existing: bool = False,
        read_only: bool = False,
        usage_limit: UsageLimit | None = None,
    ):
        if not policies or len({item.source for item in policies}) != len(policies):
            raise ValueError("distinct RPC budget policies required")
        self.policies = {item.source: item for item in policies}
        payload = canonical_json(
            [asdict(item) for item in sorted(policies, key=lambda p: p.source)]
        )
        self.policy_hash = sha256_hex(payload)
        require_existing = require_existing or read_only
        self.path, self.usage_limit = path, usage_limit
        if usage_limit is not None and not require_existing:
            raise ValueError("RPC sublimit requires the original ledger")
        self.db = sqlite3.connect(
            path.resolve().as_uri() + ("?mode=ro" if read_only else "?mode=rw")
            if require_existing
            else path,
            uri=require_existing,
            isolation_level=None,
            timeout=10,
        )
        try:
            self.db.execute("PRAGMA query_only=ON" if read_only else "PRAGMA synchronous=FULL")
            self.db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            if not require_existing:
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS rpc_budget_policy "
                    "(id INTEGER PRIMARY KEY CHECK(id=1), payload BLOB NOT NULL)"
                )
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS rpc_usage "
                    "(seq INTEGER PRIMARY KEY, payload BLOB NOT NULL, digest TEXT NOT NULL)"
                )
                self.db.execute("INSERT OR IGNORE INTO rpc_budget_policy VALUES(1,?)", (payload,))
            if self.db.execute("SELECT payload FROM rpc_budget_policy WHERE id=1").fetchone() != (
                payload,
            ):
                raise ValueError("RPC budget policy changed; refusing reset or increased cap")
            self._check_limit(self._read()[2])
            if not read_only:
                self.db.commit()
        except Exception:
            self.db.rollback()
            self.db.close()
            raise

    def _read(self) -> tuple[dict[str, int], dict[str, int], int, str]:
        counts = dict.fromkeys(self.policies, 0)
        last: dict[str, int] = {}
        previous = "0" * 64
        sequence = 0
        for seq, raw, digest in self.db.execute(
            "SELECT seq,payload,digest FROM rpc_usage ORDER BY seq"
        ):
            item = json.loads(raw)
            if not isinstance(item, dict) or set(item) != {
                "seq",
                "source",
                "at_ms",
                "previous",
                "policy",
            }:
                raise ValueError("RPC usage record malformed")
            source, at = item["source"], item["at_ms"]
            if (
                seq != sequence + 1
                or item["seq"] != seq
                or canonical_json(item) != raw
                or sha256_hex(raw) != digest
                or item["previous"] != previous
                or item["policy"] != self.policy_hash
                or source not in self.policies
                or type(at) is not int
                or at < 0
            ):
                raise ValueError("RPC usage audit chain invalid")
            policy = self.policies[source]
            if source in last and at - last[source] < policy.min_interval_ms:
                raise ValueError("RPC usage clock or interval invalid")
            counts[source] += 1
            if counts[source] > policy.max_requests:
                raise ValueError("RPC usage exceeds frozen quota")
            last[source] = at
            sequence, previous = seq, digest
        return counts, last, sequence, previous

    def _check_limit(self, sequence: int) -> int | None:
        limit = self.usage_limit
        if limit is None:
            return None
        info = self.path.stat(follow_symlinks=False)
        if (
            self.path.is_symlink()
            or (info.st_dev, info.st_ino) != limit.identity
            or sequence < limit.sequence
            or self.db.execute(
                "SELECT digest FROM rpc_usage WHERE seq=?", (limit.sequence,)
            ).fetchone()
            != (limit.digest,)
        ):
            raise ValueError("original RPC sublimit checkpoint differs")
        remaining = limit.sequence + limit.additional_requests - sequence
        if remaining < 0:
            raise ValueError("RPC sublimit already exceeded")
        return remaining

    def remaining_under_limit(self) -> int:
        remaining = self._check_limit(self._read()[2])
        if remaining is None:
            raise ValueError("RPC sublimit was not supplied")
        return remaining

    def reserve(
        self,
        source: str,
        *,
        now_ms: int,
        admission: Callable[[], None] | None = None,
    ) -> int:
        """Return wait milliseconds, or spend one request and return zero.

        A positive result reserves nothing. Recheck after waiting; another worker
        may have spent the next slot. No caller may send without a zero result.

        An optional admission guard can enforce a caller's existing deadline or
        cancellation scope. It runs after acquiring the write lock and verifying
        the entire history, then again immediately before commit. A refusal
        rolls back the reservation; this does not extend the caller's deadline
        or replace a process-level deadline for blocked I/O.
        """
        if type(now_ms) is not int or now_ms < 0 or source not in self.policies:
            raise ValueError("valid source and integer wall clock required")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            counts, last, seq, previous = self._read()
            if self._check_limit(seq) == 0:
                raise ValueError("cumulative RPC sublimit exhausted")
            if admission is not None:
                admission()
            policy = self.policies[source]
            if counts[source] >= policy.max_requests:
                raise ValueError("RPC request budget exhausted")
            if source in last and now_ms < last[source]:
                raise BudgetClockRegressed("RPC budget clock regressed")
            wait = max(0, last[source] + policy.min_interval_ms - now_ms) if source in last else 0
            if not wait:
                raw = canonical_json(
                    {
                        "seq": seq + 1,
                        "source": source,
                        "at_ms": now_ms,
                        "previous": previous,
                        "policy": self.policy_hash,
                    }
                )
                self.db.execute(
                    "INSERT INTO rpc_usage VALUES(?,?,?)", (seq + 1, raw, sha256_hex(raw))
                )
            if admission is not None:
                admission()
            self.db.commit()
            return wait
        except BaseException:
            self.db.rollback()
            raise

    def counts(self) -> dict[str, int]:
        return self._read()[0]

    def reserve_now(
        self,
        source: str,
        *,
        clock: Callable[[], int] = _wall_clock_ms,
        admission: Callable[[], None] | None = None,
        attempts: int = 3,
    ) -> int:
        """Reserve with a clock read inside the retry loop.

        Two workers can read the wall clock before either takes the write lock, so the second
        reservation can legitimately carry an earlier stamp than the first and the strict
        regression guard refuses it. That is a race, not a rollback: re-read the clock and try
        again. A quota, policy or admission refusal is never retried, a refused attempt spends
        nothing, and a real rollback still refuses once the attempts run out.
        """
        if type(attempts) is not int or attempts < 1:
            raise ValueError("attempts must be a positive integer")
        for remaining in range(attempts, 0, -1):
            try:
                return self.reserve(source, now_ms=clock(), admission=admission)
            except BudgetClockRegressed:
                if remaining == 1:
                    raise
        raise AssertionError("the reservation loop always returns or raises")

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.db.close()


BUDGETED_READ_METHODS = frozenset(
    {
        "eth_chainId",
        "eth_blockNumber",
        "eth_getBlockByNumber",
        "eth_getCode",
        "eth_getBalance",
        "eth_getTransactionCount",
        "eth_getStorageAt",
        "debug_traceTransaction",
        "eth_getLogs",
        "eth_getTransactionReceipt",
        "eth_getTransactionByHash",
        "eth_call",
        "eth_estimateGas",
    }
)


class BudgetedPoster:
    """Observation-only HTTP wrapper; request quota covers underlying failures too."""

    def __init__(
        self,
        http: HttpPoster,
        path: Path,
        policies: tuple[BudgetPolicy, ...],
        source: str,
        *,
        clock: Callable[[], int] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        require_existing: bool = False,
        usage_limit: UsageLimit | None = None,
    ):
        self.http, self.path, self.policies, self.source = http, path, policies, source
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self.sleep = sleep
        self.require_existing, self.usage_limit = require_existing, usage_limit

    def post(self, payload: bytes) -> bytes:
        request = json.loads(
            payload, object_pairs_hook=_unique_request_fields, parse_constant=_reject_json_constant
        )
        method = request.get("method") if isinstance(request, dict) else None
        if type(method) is not str or method not in BUDGETED_READ_METHODS:
            raise ValueError("budgeted observation method not allowed")
        if request["method"] == "eth_getTransactionByHash":
            params = request.get("params")
            if (
                not isinstance(params, list)
                or len(params) != 1
                or not isinstance(params[0], str)
                or re.fullmatch(r"0x[0-9a-f]{64}", params[0]) is None
            ):
                raise ValueError("one canonical transaction hash required")
        if request["method"] == "debug_traceTransaction":
            params = request.get("params")
            if (
                not isinstance(params, list)
                or len(params) != 2
                or not isinstance(params[0], str)
                or re.fullmatch(r"0x[0-9a-f]{64}", params[0]) is None
                or params[1]
                != {"tracer": "callTracer", "timeout": "5s", "tracerConfig": {"onlyTopCall": False}}
            ):
                raise ValueError("only bounded complete callTracer observation is allowed")
        self.reserve()
        return self.http.post(payload)

    def reserve(self) -> None:
        while True:
            with RpcBudget(
                self.path,
                self.policies,
                require_existing=self.require_existing,
                usage_limit=self.usage_limit,
            ) as budget:
                wait = budget.reserve_now(self.source, clock=self.clock)
            if not wait:
                return
            self.sleep(wait / 1000)
