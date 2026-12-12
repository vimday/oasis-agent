"""Cross-experiment trial ledger: append-only, hash-chained, with a multiple-testing gate.

Every research trial that reads a dataset under a plan is recorded here exactly once, so
the number of trials behind any later claim is counted from retained bytes instead of
remembered. One line is one entry: the canonical JSON of a strict `TrialEntry`.

Chain. Entry `n` carries `prev_sha256` (the previous entry's `entry_sha256`, or this
schema's genesis digest for the first entry), its own `sequence`, and `entry_sha256` over
the canonical JSON of the entry without that field. Loading re-derives every line: the
bytes must already be canonical, the strict model must accept them without normalizing
anything, the sequence and the link must continue the chain, and the digest must match. A
repeated `trial_id` refuses, so an edited, reordered, inserted or duplicated line cannot
pass. Dropping the tail of a file yields a shorter valid chain; only a head digest held
elsewhere shows that, which is why a review package binds the head it read.

Writers. `append_trial` takes an exclusive lock, re-verifies the whole chain and only
then appends one line, so two writers cannot interleave entries.

Multiple testing. `multiple_testing_gate` counts the independent final-holdout windows in
the ledger and compares them with a pre-registered minimum that only the caller can
supply: an unset minimum stays unset (`OWNER DECISION`), a shortfall is refused, and the
Deflated Sharpe Ratio and probability-of-backtest-overfitting estimators are not
implemented here. The gate therefore always answers `not_estimable` with its reasons, and
never a number it cannot derive.

Nothing in this module prices anything, claims an edge (`edge_claim` is the literal
`not_supported`) or permits execution (`execution_eligible` is the literal `false`).
"""

import fcntl
import json
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from ..models.common import canonical_json, sha256_hex
from .statistics import (
    StatsEvidenceInput,
    deflated_sharpe_ratio,
    paired_cluster_ci,
    probability_of_backtest_overfitting,
    stats_input_digest,
)

Record = dict[str, Any]
TRIAL_LEDGER_SCHEMA = "oasis.trial-ledger.v1"
GATE_SCHEMA = "oasis.multiple-testing-gate.v1"
# One line of a chain; a larger line is not an entry.
LINE_LIMIT: Final[int] = 1 << 20
LEDGER_FILE_LIMIT: Final[int] = 1 << 26

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Count = Annotated[int, Field(ge=0, lt=1 << 64)]
type TrialId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")]
type UnitName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
type TrialClass = Literal["exploration", "calibration", "validation", "final_holdout"]
type Outcome = Literal["not_evaluated", "completed", "blocked", "inconclusive", "discarded"]
type CorrectionMethod = Literal["none", "bonferroni", "holm", "benjamini_hochberg"]

TRIAL_CLASSES: Final[tuple[TrialClass, ...]] = (
    "exploration",
    "calibration",
    "validation",
    "final_holdout",
)
# Reported in this order; the last one is always present while no estimator exists.
GATE_REASONS: Final[tuple[str, ...]] = (
    "preregistered_minimum_unset",
    "holdout_windows_below_preregistered_minimum",
    "estimator_not_implemented",
)
# Refusals that keep their own category instead of the generic malformed one.
_CONTRACT = frozenset(
    {
        "denominator_unresolved_exceeds_samples",
        "final_holdout_without_independent_window",
    }
)
_RESERVED_ENTRY_KEYS = frozenset(
    {"schema", "execution_eligible", "sequence", "prev_sha256", "entry_sha256"}
)


class ChainRefused(Exception):
    """An append-only chain or its canonical JSON cannot be verified; `category` is fixed."""

    def __init__(self, category: str):
        super().__init__(f"research chain refused: {category}")
        self.category = category


class TrialLedgerRefused(Exception):
    """The ledger or a trial record cannot support a count; `category` is fixed."""

    def __init__(self, category: str):
        super().__init__(f"trial ledger refused: {category}")
        self.category = category


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Denominators(_Strict):
    """What one trial counted, in explicit integer units; nothing is inferred."""

    sample_unit: UnitName
    sample_denominator: Count
    independent_windows: Count
    unresolved_samples: Count

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.unresolved_samples > self.sample_denominator:
            raise PydanticCustomError(
                "denominator_unresolved_exceeds_samples",
                "unresolved samples cannot exceed the sample denominator",
            )
        return self


class Correction(_Strict):
    """The multiple-testing correction declared for this trial's family.

    The ledger applies no correction itself: the declared method and the reason stay
    visible so a reviewer can see what was declared and whether anything computed it.
    """

    method: CorrectionMethod
    reason: Annotated[str, Field(min_length=1, max_length=1024)]


class TrialRecord(_Strict):
    """One trial as the researcher declares it, before it enters the ledger."""

    trial_id: TrialId
    plan_sha256: Digest
    dataset_sha256: Digest
    trial_class: TrialClass
    outcome: Outcome
    parameters_sha256: Digest
    denominators: Denominators
    edge_claim: Literal["not_supported"]
    correction: Correction

    @model_validator(mode="after")
    def _holdout_needs_windows(self) -> Self:
        if self.trial_class == "final_holdout" and self.denominators.independent_windows < 1:
            raise PydanticCustomError(
                "final_holdout_without_independent_window",
                "a final holdout must declare at least one independent window",
            )
        return self


class ChainedEntry(_Strict):
    """What every append-only entry of this package carries, whatever it records."""

    execution_eligible: Literal[False]
    sequence: Annotated[int, Field(ge=1, lt=1 << 64)]
    prev_sha256: Digest
    entry_sha256: Digest


class TrialEntry(TrialRecord, ChainedEntry):
    schema_: Literal["oasis.trial-ledger.v1"] = Field(alias="schema")


class _DuplicateKey(ValueError):
    pass


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        # The parser would keep the last value; a reader of the file may see the first.
        raise _DuplicateKey
    return out


def genesis_prev_sha256(schema: str) -> str:
    """The first entry's `prev_sha256`: the digest of the schema id it belongs to."""
    return sha256_hex(schema.encode())


def entry_digest(record: Mapping[str, Any]) -> str:
    """sha256 over the entry's canonical JSON without its own digest field."""
    return sha256_hex(canonical_json({k: v for k, v in record.items() if k != "entry_sha256"}))


def parse_canonical_line(line: bytes) -> Record:
    """One strict JSON object whose retained bytes are already its canonical form."""
    if not line:
        raise ChainRefused("line_empty")
    if len(line) > LINE_LIMIT:
        raise ChainRefused("line_too_large")
    try:
        record = json.loads(line, object_pairs_hook=_object)
    except _DuplicateKey:
        raise ChainRefused("line_duplicate_key") from None
    except RecursionError:
        raise ChainRefused("line_too_deep") from None
    except ValueError as error:  # JSONDecodeError and UnicodeDecodeError
        raise ChainRefused("line_not_json") from error
    if not isinstance(record, dict):
        raise ChainRefused("line_not_object")
    if canonical_json(record) != line:
        raise ChainRefused("line_not_canonical")
    return record


def _read_limited(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
    except OSError as error:
        raise ChainRefused("ledger_unreadable") from error
    if len(raw) > limit:
        raise ChainRefused("ledger_too_large")
    return raw


def _read_fd(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1 << 20))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    if len(raw) > limit:
        raise ChainRefused("ledger_too_large")
    return raw


def _parse_chain[EntryT: ChainedEntry](
    raw: bytes, *, schema: str, model: type[EntryT]
) -> tuple[EntryT, ...]:
    """Every entry of one verified chain, in order; anything else refuses."""
    if raw and not raw.endswith(b"\n"):
        raise ChainRefused("line_unterminated")
    entries: list[EntryT] = []
    previous = genesis_prev_sha256(schema)
    lines = raw.split(b"\n")[:-1] if raw else []
    for sequence, line in enumerate(lines, start=1):
        record = parse_canonical_line(line)
        if record.get("schema") != schema:
            raise ChainRefused("entry_schema_mismatch")
        try:
            entry = model.model_validate(record)
        except ValidationError as error:
            raise ChainRefused("entry_malformed") from error
        if entry.model_dump(mode="json", by_alias=True) != record:
            raise ChainRefused("entry_not_canonical")
        if entry.sequence != sequence or entry.prev_sha256 != previous:
            raise ChainRefused("chain_broken")
        if entry.entry_sha256 != entry_digest(record):
            raise ChainRefused("entry_digest_mismatch")
        previous = entry.entry_sha256
        entries.append(entry)
    return tuple(entries)


def read_chained_entries[EntryT: ChainedEntry](
    path: Path, *, schema: str, model: type[EntryT]
) -> tuple[EntryT, ...]:
    """Load one append-only chain from disk and verify it end to end."""
    return _parse_chain(_read_limited(path, LEDGER_FILE_LIMIT), schema=schema, model=model)


def append_chained_entry[EntryT: ChainedEntry](
    path: Path,
    *,
    schema: str,
    model: type[EntryT],
    body: Mapping[str, Any],
    check: Callable[[Sequence[EntryT]], None] | None = None,
) -> EntryT:
    """Append one entry under an exclusive lock, after re-verifying the whole chain.

    `body` carries the entry's own fields only; the chain fields are added here. `check`
    sees the verified existing entries before anything is written and may refuse.
    """
    if _RESERVED_ENTRY_KEYS & set(body):
        raise ChainRefused("entry_body_reserved_key")
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    except OSError as error:
        raise ChainRefused("ledger_unwritable") from error
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        entries = _parse_chain(_read_fd(fd, LEDGER_FILE_LIMIT), schema=schema, model=model)
        if check is not None:
            check(entries)
        record: Record = {
            "schema": schema,
            "execution_eligible": False,
            **body,
            "sequence": len(entries) + 1,
            "prev_sha256": (entries[-1].entry_sha256 if entries else genesis_prev_sha256(schema)),
        }
        record["entry_sha256"] = entry_digest(record)
        try:
            entry = model.model_validate(record)
        except ValidationError as error:
            raise ChainRefused("entry_malformed") from error
        line = canonical_json(record) + b"\n"
        written = 0
        while written < len(line):
            count = os.write(fd, line[written:])
            if count <= 0:
                # A zero-length write would spin here forever; a truncated line is refused on
                # the next read instead.
                raise ChainRefused("ledger_unwritable")
            written += count
    except OSError as error:
        raise ChainRefused("ledger_unwritable") from error
    finally:
        os.close(fd)
    return entry


def validate_record(data: object) -> TrialRecord:
    """One trial record from an untrusted projection; a fixed category names the refusal."""
    try:
        return TrialRecord.model_validate(data)
    except ValidationError as error:
        kinds = {e["type"] for e in error.errors()}
        contract = sorted(kinds & _CONTRACT)
        raise TrialLedgerRefused(contract[0] if contract else "record_malformed") from None


@dataclass(frozen=True, slots=True)
class VerifiedLedger:
    """One ledger file whose whole chain has been verified."""

    path: Path
    entries: tuple[TrialEntry, ...]

    @property
    def head_sha256(self) -> str:
        if self.entries:
            return self.entries[-1].entry_sha256
        return genesis_prev_sha256(TRIAL_LEDGER_SCHEMA)


def read_ledger(path: Path) -> VerifiedLedger:
    """Load and verify a whole ledger; a repeated `trial_id` refuses."""
    try:
        entries = read_chained_entries(path, schema=TRIAL_LEDGER_SCHEMA, model=TrialEntry)
    except ChainRefused as refused:
        raise TrialLedgerRefused(refused.category) from refused
    ids = [entry.trial_id for entry in entries]
    if len(ids) != len(set(ids)):
        raise TrialLedgerRefused("trial_id_repeated")
    return VerifiedLedger(path, entries)


def append_trial(path: Path, record: TrialRecord) -> TrialEntry:
    """Append one trial; a `trial_id` already in the ledger refuses.

    One trial is one line: a second line for the same trial would let the better-looking
    one be chosen afterwards, so the ledger refuses it instead of keeping both.
    """

    def check(entries: Sequence[TrialEntry]) -> None:
        if any(entry.trial_id == record.trial_id for entry in entries):
            raise TrialLedgerRefused("trial_id_already_recorded")

    try:
        return append_chained_entry(
            path,
            schema=TRIAL_LEDGER_SCHEMA,
            model=TrialEntry,
            body=record.model_dump(mode="json", by_alias=True),
            check=check,
        )
    except ChainRefused as refused:
        raise TrialLedgerRefused(refused.category) from refused


def multiple_testing_gate(
    ledger: VerifiedLedger,
    *,
    minimum_independent_holdout_windows: int | None,
    stats_input: StatsEvidenceInput | None = None,
) -> Record:
    """Evaluate the cross-experiment multiple-testing gate against the verified ledger.

    The gate counts the independent final-holdout windows the ledger declares and compares
    them with a pre-registered minimum supplied by the caller. An unset minimum stays unset
    (``OWNER DECISION``), and a shortfall forces ``not_estimable``.

    When ``stats_input`` is omitted, no return series or strategy matrix is available from
    the ledger alone, so the gate answers ``not_estimable`` with ``estimator_not_implemented``
    and never fabricates a number. When a validated ``StatsEvidenceInput`` is supplied, the
    deterministic DSR, CSCV PBO, and optional paired cluster CI estimators are evaluated;
    the gate still refuses any under-reported ``n_trials`` (below ``ledger.trials_total``)
    and returns ``not_estimable`` unless every prerequisite and estimator succeeds. Even an
    ``estimated`` gate always carries ``execution_eligible: false`` and
    ``edge_claim: "not_supported"``.
    """
    minimum = minimum_independent_holdout_windows
    if minimum is not None and (type(minimum) is not int or minimum < 1):
        raise TrialLedgerRefused("preregistered_minimum_invalid")
    counts = Counter(entry.trial_class for entry in ledger.entries)
    holdouts = [entry for entry in ledger.entries if entry.trial_class == "final_holdout"]
    windows = sum(entry.denominators.independent_windows for entry in holdouts)
    reasons: list[str] = []
    if minimum is None:
        reasons.append(GATE_REASONS[0])
    elif windows < minimum:
        reasons.append(GATE_REASONS[1])

    if stats_input is None:
        reasons.append(GATE_REASONS[2])
        document: Record = {
            "schema": GATE_SCHEMA,
            "execution_eligible": False,
            "status": "not_estimable",
            "ledger_head_sha256": ledger.head_sha256,
            "trials_total": len(ledger.entries),
            "trials_by_class": {name: counts.get(name, 0) for name in TRIAL_CLASSES},
            "final_holdout_trials": len(holdouts),
            "independent_final_holdout_windows": windows,
            "independent_windows_basis": "sum_of_declared_windows_not_verified_distinct",
            "preregistered_minimum_independent_holdout_windows": minimum,
            "preregistered_minimum_status": (
                "owner_decision_unset" if minimum is None else "caller_supplied"
            ),
            "deflated_sharpe_ratio": None,
            "probability_of_backtest_overfitting": None,
            "estimators": "not_implemented",
            "reasons": reasons,
            "limits": {
                "economic_thresholds": "OWNER DECISION",
                "edge_claim": "not_supported",
                "promotion": "not_claimed",
            },
        }
        document["gate_sha256"] = sha256_hex(canonical_json(document))
        return document

    if not isinstance(stats_input, StatsEvidenceInput):
        raise TrialLedgerRefused("stats_input_malformed")
    if stats_input.n_trials < len(ledger.entries):
        raise TrialLedgerRefused("stats_n_trials_below_ledger_total")
    if (
        stats_input.ledger_head_sha256 is not None
        and stats_input.ledger_head_sha256 != ledger.head_sha256
    ):
        raise TrialLedgerRefused("stats_ledger_head_mismatch")

    dsr_doc = deflated_sharpe_ratio(
        stats_input.returns_bps,
        n_trials=stats_input.n_trials,
        trial_sharpes_milli=stats_input.trial_sharpes_milli,
        min_observations=stats_input.min_observations,
        benchmark_sharpe_milli=stats_input.benchmark_sharpe_milli,
    )
    pbo_doc = probability_of_backtest_overfitting(
        stats_input.strategy_matrix_bps,
        partitions=stats_input.cscv_partitions,
    )
    ci_doc: Record | None = None
    if stats_input.paired_clusters is not None:
        ci_doc = paired_cluster_ci(
            stats_input.paired_clusters,
            min_clusters=stats_input.min_clusters,
            confidence_bps=stats_input.confidence_bps,
            bootstrap_resamples=stats_input.bootstrap_resamples,
            seed=stats_input.bootstrap_seed,
        )

    if dsr_doc["status"] != "estimated":
        reasons.extend(f"dsr:{reason}" for reason in dsr_doc["reasons"])
    if pbo_doc["status"] != "estimated":
        reasons.extend(f"pbo:{reason}" for reason in pbo_doc["reasons"])
    if ci_doc is not None and ci_doc["status"] != "estimated":
        reasons.extend(f"cluster_ci:{reason}" for reason in ci_doc["reasons"])

    estimated = not reasons
    document = {
        "schema": GATE_SCHEMA,
        "execution_eligible": False,
        "status": "estimated" if estimated else "not_estimable",
        "ledger_head_sha256": ledger.head_sha256,
        "stats_input_sha256": stats_input_digest(stats_input),
        "trials_total": len(ledger.entries),
        "trials_by_class": {name: counts.get(name, 0) for name in TRIAL_CLASSES},
        "final_holdout_trials": len(holdouts),
        "independent_final_holdout_windows": windows,
        "independent_windows_basis": "sum_of_declared_windows_not_verified_distinct",
        "preregistered_minimum_independent_holdout_windows": minimum,
        "preregistered_minimum_status": (
            "owner_decision_unset" if minimum is None else "caller_supplied"
        ),
        "deflated_sharpe_ratio": dsr_doc if estimated else None,
        "probability_of_backtest_overfitting": pbo_doc if estimated else None,
        "paired_cluster_ci": ci_doc if estimated else None,
        "estimators": "deterministic_dsr_pbo_cluster_ci",
        "reasons": reasons,
        "limits": {
            "economic_thresholds": "OWNER DECISION",
            "edge_claim": "not_supported",
            "promotion": "not_claimed",
        },
    }
    document["gate_sha256"] = sha256_hex(canonical_json(document))
    return document
