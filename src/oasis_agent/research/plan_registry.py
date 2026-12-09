"""Cross-experiment plan uniqueness: one plan digest is one trial, in one registry.

`spot_plan` keeps one plan = one session inside one capture archive. A research desk runs
several experiments against several archives, so the same uniqueness has to hold across
them: a plan digest bound to a trial anywhere in the registry can never be bound again,
and a trial id can never carry two plans. Otherwise the better-looking of two runs under
the same plan could be chosen after the data was seen.

The registry is the same append-only hash chain as the trial ledger (`trial_ledger` owns
the chain primitives), so a binding is re-derived from retained bytes and an edited,
reordered or duplicated line refuses. `require_unplanned` mirrors the spot semantics for a
plan that must still be free; `planned_trial` names the one trial a plan is bound to.

A registry records digests and ids only. It selects no trade, prices nothing and permits
no execution: `execution_eligible` is the literal `false`.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .trial_ledger import (
    ChainedEntry,
    ChainRefused,
    Digest,
    TrialId,
    append_chained_entry,
    genesis_prev_sha256,
    read_chained_entries,
)

REGISTRY_SCHEMA = "oasis.plan-registry.v1"
_DIGEST: Final[re.Pattern[str]] = re.compile(r"^[a-f0-9]{64}$")
type PlanSchemaId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")]


class PlanRegistryRefused(Exception):
    """The registry cannot bind or resolve a plan; `category` is a fixed reason."""

    def __init__(self, category: str):
        super().__init__(f"plan registry refused: {category}")
        self.category = category


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class PlanBinding(_Strict):
    """One plan digest about to be bound to one trial."""

    plan_sha256: Digest
    plan_schema_id: PlanSchemaId
    trial_id: TrialId


class PlanRegistryEntry(PlanBinding, ChainedEntry):
    schema_: Literal["oasis.plan-registry.v1"] = Field(alias="schema")


@dataclass(frozen=True, slots=True)
class VerifiedRegistry:
    """One registry file whose whole chain has been verified."""

    path: Path
    entries: tuple[PlanRegistryEntry, ...]

    @property
    def head_sha256(self) -> str:
        if self.entries:
            return self.entries[-1].entry_sha256
        return genesis_prev_sha256(REGISTRY_SCHEMA)


def _require_digest(plan_sha256: str) -> None:
    if not isinstance(plan_sha256, str) or not _DIGEST.fullmatch(plan_sha256):
        raise PlanRegistryRefused("plan_digest_malformed")


def validate_binding(data: object) -> PlanBinding:
    """One binding from an untrusted projection; a fixed category names the refusal."""
    try:
        return PlanBinding.model_validate(data)
    except ValidationError:
        raise PlanRegistryRefused("binding_malformed") from None


def read_registry(path: Path) -> VerifiedRegistry:
    """Load and verify a whole registry; a repeated plan digest or trial id refuses."""
    try:
        entries = read_chained_entries(path, schema=REGISTRY_SCHEMA, model=PlanRegistryEntry)
    except ChainRefused as refused:
        raise PlanRegistryRefused(refused.category) from refused
    plans = [entry.plan_sha256 for entry in entries]
    if len(set(plans)) != len(plans):
        raise PlanRegistryRefused("plan_bound_to_several_trials")
    trials = [entry.trial_id for entry in entries]
    if len(set(trials)) != len(trials):
        raise PlanRegistryRefused("trial_id_repeated")
    return VerifiedRegistry(path, entries)


def bind_plan(path: Path, binding: PlanBinding) -> PlanRegistryEntry:
    """Bind one plan digest to one trial; an already bound plan or trial refuses."""

    def check(entries: Sequence[PlanRegistryEntry]) -> None:
        if any(entry.plan_sha256 == binding.plan_sha256 for entry in entries):
            raise PlanRegistryRefused("plan_already_bound")
        if any(entry.trial_id == binding.trial_id for entry in entries):
            raise PlanRegistryRefused("trial_id_already_registered")

    try:
        return append_chained_entry(
            path,
            schema=REGISTRY_SCHEMA,
            model=PlanRegistryEntry,
            body=binding.model_dump(mode="json", by_alias=True),
            check=check,
        )
    except ChainRefused as refused:
        raise PlanRegistryRefused(refused.category) from refused


def planned_trial(path: Path, plan_sha256: str) -> PlanRegistryEntry:
    """The one registry entry a plan digest is bound to; an unbound plan refuses."""
    _require_digest(plan_sha256)
    registry = read_registry(path)
    matching = [entry for entry in registry.entries if entry.plan_sha256 == plan_sha256]
    if not matching:
        raise PlanRegistryRefused("plan_not_registered")
    return matching[0]


def plan_bound_in(path: Path, plan_sha256: str) -> bool:
    """Whether an existing registry already binds this plan digest."""
    _require_digest(plan_sha256)
    registry = read_registry(path)
    return any(entry.plan_sha256 == plan_sha256 for entry in registry.entries)


def require_unplanned(path: Path, plan_sha256: str) -> None:
    """A plan that must still be free; a registry that already binds it refuses.

    Mirrors `spot_plan.require_unplanned`: a planned session is read only through its own
    plan, and a plan already bound to a trial is never bound to another one.
    """
    if plan_bound_in(path, plan_sha256):
        raise PlanRegistryRefused("plan_already_bound")
