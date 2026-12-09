"""Typed input manifest for one research artifact: retained bytes, decoded views, assumptions.

A manifest separates what was retained from what was inferred, in three explicit layers:

- `raw_bytes`: the retained original bytes, content addressed by path and sha256, bound to
  chain id, block number and hash, source, retrieval time and the raw request and response
  digests when the input is chain evidence;
- `decoded`: each view decoded from those bytes, naming its schema id and the identity of
  the decoder module that produced it, with its record count and unresolved records;
- `assumed`: everything the artifact assumes rather than observed: coverage and its gaps,
  reorgs, time uncertainty, concentrated-liquidity state, exact tick coverage and source
  quorum.

Every field is required and unknown values stay visible: an absent request digest is
`null`, an unresolved item is listed in `unresolved`, a shortfall in coverage or ticks must
be declared as a gap, and an unpriced or unreconciled gap must appear in `unresolved`. A
missing field, an extra field, a conflicting pair or a value that cannot be an exact
integer quantity refuses with a fixed category. `execution_eligible` is the literal
`false`: a manifest describes inputs, it never authorizes anything.
"""

import json
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from ..models.common import canonical_json, sha256_hex

Record = dict[str, Any]
MANIFEST_SCHEMA = "oasis.research-input-manifest.v1"
MANIFEST_FILE_LIMIT: Final[int] = 1 << 22

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Hash32 = Annotated[str, Field(pattern=r"^0x[a-f0-9]{64}$")]
type Count = Annotated[int, Field(ge=0, lt=1 << 64)]
type UnitName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
type SchemaId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")]
type RawKind = Literal["chain_evidence", "offline_artifact"]
type Layer = Literal["raw_bytes", "decoded", "assumed"]
type GapKind = Literal[
    "missing_block", "missing_log", "missing_tick", "unpriced", "unreconciled", "other"
]
type TimeBasis = Literal["block_timestamp", "host_clock", "provider_claim", "unknown"]
type ClStatus = Literal["exact", "approximate", "unresolved", "not_applicable"]

# A gap of one of these kinds is unresolved by definition, so it must be listed as such.
_UNRESOLVED_GAP_KINDS = frozenset({"unpriced", "unreconciled"})
# Refusals that keep their own category instead of the generic malformed one.
_CONTRACT = frozenset(
    {
        "raw_path_not_relative",
        "raw_path_not_content_addressed",
        "raw_response_not_retained_bytes",
        "timestamp_not_iso8601_with_zone",
        "chain_evidence_binding_incomplete",
        "offline_artifact_chain_binding_unexpected",
        "decoded_unresolved_exceeds_records",
        "coverage_observed_exceeds_expected",
        "gap_range_incomplete",
        "gap_range_reversed",
        "reorg_hashes_equal",
        "time_uncertainty_inconsistent",
        "cl_state_tick_coverage_conflict",
        "tick_coverage_exact_exceeds_expected",
        "source_quorum_inconsistent",
        "source_quorum_sources_repeated",
        "raw_bytes_duplicate_digest",
        "raw_bytes_duplicate_path",
        "decoded_raw_reference_unknown",
        "decoded_duplicate_view",
        "coverage_shortfall_undeclared",
        "unresolved_items_not_declared",
    }
)


class InputManifestRefused(Exception):
    """The manifest cannot describe one artifact's inputs; `category` is a fixed reason."""

    def __init__(self, category: str):
        super().__init__(f"research input manifest refused: {category}")
        self.category = category


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


def _is_iso8601_with_zone(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _path_problem(path: str, digest: str) -> str | None:
    """Why this retained-bytes path is not a relative content address, or None."""
    if not path or path.startswith("/") or "\\" in path:
        return "raw_path_not_relative"
    parts = PurePosixPath(path).parts
    if any(part in ("", ".", "..") for part in parts):
        return "raw_path_not_relative"
    if digest not in parts and PurePosixPath(path).stem != digest:
        return "raw_path_not_content_addressed"
    return None


class RawBytesRef(_Strict):
    """One retained original byte string, content addressed and bound to its provenance."""

    path: Annotated[str, Field(min_length=1, max_length=1024)]
    sha256: Digest
    byte_length: Count
    kind: RawKind
    source: Annotated[str, Field(min_length=1, max_length=256)]
    retrieved_at: Annotated[str, Field(min_length=1, max_length=64)]
    request_sha256: Digest | None
    raw_response_sha256: Digest
    interpretation_sha256: Digest | None
    chain_id: Annotated[int, Field(gt=0, lt=1 << 64)] | None
    block_number: Count | None
    block_hash: Hash32 | None

    @model_validator(mode="after")
    def _contract(self) -> Self:
        problem = _path_problem(self.path, self.sha256)
        if problem is not None:
            raise PydanticCustomError(problem, "retained bytes path is not content addressed")
        if self.raw_response_sha256 != self.sha256:
            # The retained bytes are the raw response; two digests for one payload would
            # let a reader believe a different response was kept.
            raise PydanticCustomError(
                "raw_response_not_retained_bytes",
                "the retained bytes must be the raw response",
            )
        if not _is_iso8601_with_zone(self.retrieved_at):
            raise PydanticCustomError(
                "timestamp_not_iso8601_with_zone",
                "retrieval time must be an ISO-8601 timestamp with a zone",
            )
        chain = (self.chain_id, self.block_number, self.block_hash)
        if self.kind == "chain_evidence":
            if any(value is None for value in chain) or self.request_sha256 is None:
                raise PydanticCustomError(
                    "chain_evidence_binding_incomplete",
                    "chain evidence needs chain id, block number, block hash and request digest",
                )
        elif any(value is not None for value in chain):
            raise PydanticCustomError(
                "offline_artifact_chain_binding_unexpected",
                "an offline artifact must not claim a chain binding",
            )
        return self


class DecodedRef(_Strict):
    """One view decoded from retained bytes, with the identity of the decoder."""

    schema_id: SchemaId
    raw_sha256: Digest
    decoder_module: Annotated[str, Field(min_length=1, max_length=256)]
    decoder_sha256: Digest
    record_count: Count
    unresolved_records: Count

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.unresolved_records > self.record_count:
            raise PydanticCustomError(
                "decoded_unresolved_exceeds_records",
                "unresolved records cannot exceed the decoded record count",
            )
        return self


class Coverage(_Strict):
    """How much of an expected population the artifact observed, in explicit units."""

    unit: UnitName
    expected: Count
    observed: Count

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.observed > self.expected:
            raise PydanticCustomError(
                "coverage_observed_exceeds_expected",
                "observed coverage cannot exceed the expected population",
            )
        return self


class Gap(_Strict):
    """One declared hole in the inputs; an absent range is visible as null, never dropped."""

    kind: GapKind
    unit: UnitName
    first: Count | None
    last: Count | None
    description: Annotated[str, Field(min_length=1, max_length=1024)]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if (self.first is None) != (self.last is None):
            raise PydanticCustomError(
                "gap_range_incomplete", "a gap range needs both bounds or neither"
            )
        if self.first is not None and self.last is not None and self.first > self.last:
            raise PydanticCustomError("gap_range_reversed", "a gap range cannot run backwards")
        return self


class Reorg(_Strict):
    """One observed reorganization: the orphaned hash and the canonical one."""

    block_number: Count
    orphaned_hash: Hash32
    canonical_hash: Hash32
    detected_at: Annotated[str, Field(min_length=1, max_length=64)]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.orphaned_hash == self.canonical_hash:
            raise PydanticCustomError("reorg_hashes_equal", "a reorg needs two different hashes")
        if not _is_iso8601_with_zone(self.detected_at):
            raise PydanticCustomError(
                "timestamp_not_iso8601_with_zone",
                "detection time must be an ISO-8601 timestamp with a zone",
            )
        return self


class TimeUncertainty(_Strict):
    """What the artifact's times rest on; an unknown basis cannot claim an error bound."""

    basis: TimeBasis
    max_abs_error_ms: Count | None

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if (self.basis == "unknown") != (self.max_abs_error_ms is None):
            raise PydanticCustomError(
                "time_uncertainty_inconsistent",
                "an unknown basis and a declared error bound cannot both hold",
            )
        return self


class ClState(_Strict):
    """The concentrated-liquidity state this artifact assumes, and what that means here."""

    status: ClStatus
    detail: Annotated[str, Field(min_length=1, max_length=1024)]


class TickCoverage(_Strict):
    """How many expected ticks were reconstructed exactly, as integers."""

    expected: Count
    exact: Count

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.exact > self.expected:
            raise PydanticCustomError(
                "tick_coverage_exact_exceeds_expected",
                "exact tick coverage cannot exceed the expected ticks",
            )
        return self


class SourceQuorum(_Strict):
    """Which sources were consulted and whether the declared quorum was met."""

    sources: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=256)]],
        Field(min_length=1, max_length=64),
    ]
    independent_confirmations: Count
    required_confirmations: Annotated[int, Field(ge=1, lt=1 << 64)]
    quorum_met: bool

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if len(set(self.sources)) != len(self.sources):
            raise PydanticCustomError(
                "source_quorum_sources_repeated", "one source cannot count twice"
            )
        if self.independent_confirmations > len(self.sources):
            raise PydanticCustomError(
                "source_quorum_inconsistent", "confirmations cannot exceed the sources"
            )
        if self.quorum_met != (self.independent_confirmations >= self.required_confirmations):
            raise PydanticCustomError(
                "source_quorum_inconsistent", "the declared quorum does not match the counts"
            )
        return self


class Assumptions(_Strict):
    """Everything the artifact assumes rather than observed."""

    coverage: Coverage
    gaps: Annotated[list[Gap], Field(max_length=100_000)]
    reorgs: Annotated[list[Reorg], Field(max_length=100_000)]
    time_uncertainty: TimeUncertainty
    cl_state: ClState
    exact_tick_coverage: TickCoverage
    source_quorum: SourceQuorum

    @model_validator(mode="after")
    def _contract(self) -> Self:
        status, ticks = self.cl_state.status, self.exact_tick_coverage
        # An exact state, an unresolved state and a state that does not apply cannot all
        # describe the same tick coverage; a reader would have to guess which one holds.
        if (
            (status == "exact" and ticks.exact != ticks.expected)
            or (status == "unresolved" and ticks.exact != 0)
            or (status == "not_applicable" and (ticks.expected or ticks.exact))
        ):
            raise PydanticCustomError(
                "cl_state_tick_coverage_conflict",
                "the concentrated-liquidity state contradicts the exact tick coverage",
            )
        return self


class UnresolvedItem(_Strict):
    """One thing the artifact could not establish; it stays visible in the serialized form."""

    layer: Layer
    field: Annotated[str, Field(min_length=1, max_length=256)]
    reason: Annotated[str, Field(min_length=1, max_length=1024)]


class ResearchInputManifest(_Strict):
    schema_: Literal["oasis.research-input-manifest.v1"] = Field(alias="schema")
    execution_eligible: Literal[False]
    raw_bytes: Annotated[list[RawBytesRef], Field(min_length=1, max_length=100_000)]
    decoded: Annotated[list[DecodedRef], Field(min_length=1, max_length=100_000)]
    assumed: Assumptions
    unresolved: Annotated[list[UnresolvedItem], Field(max_length=100_000)]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        digests = [ref.sha256 for ref in self.raw_bytes]
        if len(set(digests)) != len(digests):
            raise PydanticCustomError(
                "raw_bytes_duplicate_digest", "one retained payload cannot be listed twice"
            )
        paths = [ref.path for ref in self.raw_bytes]
        if len(set(paths)) != len(paths):
            raise PydanticCustomError(
                "raw_bytes_duplicate_path", "one retained path cannot be listed twice"
            )
        known = set(digests)
        if any(ref.raw_sha256 not in known for ref in self.decoded):
            raise PydanticCustomError(
                "decoded_raw_reference_unknown", "a decoded view names bytes that are not retained"
            )
        views = [(ref.schema_id, ref.raw_sha256) for ref in self.decoded]
        if len(set(views)) != len(views):
            raise PydanticCustomError(
                "decoded_duplicate_view",
                "one decoded view of the same bytes cannot be listed twice",
            )
        assumed = self.assumed
        coverage_short = assumed.coverage.observed < assumed.coverage.expected
        ticks_short = assumed.exact_tick_coverage.exact < assumed.exact_tick_coverage.expected
        if (coverage_short or ticks_short) and not assumed.gaps:
            raise PydanticCustomError(
                "coverage_shortfall_undeclared", "a shortfall must be declared as a gap"
            )
        if any(gap.kind in _UNRESOLVED_GAP_KINDS for gap in assumed.gaps) and not self.unresolved:
            raise PydanticCustomError(
                "unresolved_items_not_declared",
                "an unpriced or unreconciled gap must stay visible as an unresolved item",
            )
        return self

    @property
    def digest(self) -> str:
        return manifest_digest(self)


def manifest_digest(manifest: ResearchInputManifest) -> str:
    """sha256 over the manifest's canonical JSON, including its unresolved items."""
    return sha256_hex(canonical_json(manifest.model_dump(mode="json", by_alias=True)))


class _DuplicateKey(ValueError):
    pass


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        # The parser would keep the last value; a reader of the file may see the first.
        raise _DuplicateKey
    return out


def validate_manifest(data: object) -> ResearchInputManifest:
    """One manifest from an untrusted projection; a fixed category names the refusal."""
    try:
        return ResearchInputManifest.model_validate(data)
    except ValidationError as error:
        kinds = {e["type"] for e in error.errors()}
        contract = sorted(kinds & _CONTRACT)
        raise InputManifestRefused(contract[0] if contract else "manifest_malformed") from None


def parse_manifest(raw: bytes) -> ResearchInputManifest:
    """One manifest from bytes: strict JSON object, strict fields, the layer contract."""
    if len(raw) > MANIFEST_FILE_LIMIT:
        raise InputManifestRefused("manifest_too_large")
    try:
        data = json.loads(raw, object_pairs_hook=_object)
    except _DuplicateKey:
        raise InputManifestRefused("manifest_duplicate_key") from None
    except RecursionError:
        raise InputManifestRefused("manifest_too_deep") from None
    except ValueError as error:  # JSONDecodeError and UnicodeDecodeError
        raise InputManifestRefused("manifest_not_json") from error
    return validate_manifest(data)


def read_manifest(path: Path) -> ResearchInputManifest:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MANIFEST_FILE_LIMIT + 1)
    except OSError as error:
        raise InputManifestRefused("manifest_unreadable") from error
    return parse_manifest(raw)
