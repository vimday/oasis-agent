"""Turn a model's gross into a screening decision through a registered error bound.

The scanner's local quote model is an approximation. A candidate is only worth carrying forward
when the model's gross survives a conservative error allowance *and* the full cost, so the
screening question is ``model_gross * (1 - bound) - full_cost > 0`` in integer base units.

The bound itself is an economic threshold and therefore an owner decision: the measured table
built by ``scripts/build_quote_ground_truth.py`` reports the retained deviation per venue class and
leaves ``error_bound_pips`` unset. Until the owner registers a bound, :func:`screen` answers
``not_estimable`` — it never falls back to the raw model gross, which is exactly how a 0.5-2%
optimistic model became a reported positive.

A zero-positive window leaves every rate that depends on positives unmeasurable; those are reported
as ``not_estimable`` rather than as zero.
"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

PIPS = 1_000_000


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class VenueErrorClass(_Strict):
    """One venue class's measured deviation and its registered screening bound."""

    venue: str = Field(pattern=r"^[a-z0-9][a-z0-9_]{0,63}$")
    quoter_observations: int = Field(ge=0)
    quoter_exact: int = Field(ge=0)
    max_abs_delta_pips: int = Field(ge=0)
    audit_observations: int = Field(ge=0)
    audit_exact_after_fee_fix: int = Field(ge=0)
    note: str
    error_bound_pips: int | None = Field(default=None, ge=0, le=PIPS)
    error_bound_status: str
    status: Literal["research_filter_only"]

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.quoter_exact > self.quoter_observations:
            raise ValueError("exact quoter observations cannot exceed observations")
        if self.audit_exact_after_fee_fix > self.audit_observations:
            raise ValueError("exact audit observations cannot exceed observations")
        return self

    @property
    def bounded(self) -> bool:
        return self.error_bound_pips is not None


class RowCounts(_Strict):
    """How many retained rows carry a model comparison and how many are quoter-only."""

    total: int = Field(ge=0)
    with_model_comparison: int = Field(ge=0)
    quoter_only: int = Field(ge=0)
    by_evidence: dict[str, int]

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.with_model_comparison + self.quoter_only != self.total:
            raise ValueError("row counts must reconcile")
        if sum(self.by_evidence.values()) != self.total:
            raise ValueError("evidence counts must reconcile")
        return self


class ModelErrorTable(_Strict):
    """The registered table: measured evidence plus whatever bound the owner has registered."""

    schema_version: Literal["oasis.model-error-table.v1"]
    execution_eligible: Literal[False]
    edge_claim: Literal["not_supported"]
    status: Literal["research_filter_only"]
    source_corpus_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    row_counts: RowCounts
    classes: dict[str, VenueErrorClass]

    @model_validator(mode="after")
    def _keys_match(self) -> Self:
        for key, entry in self.classes.items():
            if entry.venue != key:
                raise ValueError(f"class key {key} disagrees with its venue {entry.venue}")
        return self

    def venue(self, name: str) -> VenueErrorClass:
        try:
            return self.classes[name]
        except KeyError as exc:
            raise KeyError(f"no registered error class for venue {name}") from exc


class ScreeningDecision(_Strict):
    """One candidate's screening outcome; `lower_gross` is the conservative gross in base units."""

    status: Literal["positive", "rejected", "not_estimable"]
    venue: str
    model_gross: int
    error_bound_pips: int | None
    lower_gross: int | None
    full_cost: int
    reason: str


def screen(
    table: ModelErrorTable, venue: str, model_gross: int, full_cost: int
) -> ScreeningDecision:
    """Screen one candidate: conservative gross must still cover the full cost."""
    if type(model_gross) is not int or type(full_cost) is not int:
        raise TypeError("model_gross and full_cost must be integers in base units")
    if model_gross < 0 or full_cost < 0:
        raise ValueError("model_gross and full_cost must be non-negative")
    entry = table.venue(venue)
    if entry.error_bound_pips is None:
        return ScreeningDecision(
            status="not_estimable",
            venue=venue,
            model_gross=model_gross,
            error_bound_pips=None,
            lower_gross=None,
            full_cost=full_cost,
            reason=f"no registered error bound for {venue}: {entry.error_bound_status}",
        )
    lower_gross = model_gross * (PIPS - entry.error_bound_pips) // PIPS
    positive = lower_gross - full_cost > 0
    return ScreeningDecision(
        status="positive" if positive else "rejected",
        venue=venue,
        model_gross=model_gross,
        error_bound_pips=entry.error_bound_pips,
        lower_gross=lower_gross,
        full_cost=full_cost,
        reason=(
            "conservative gross covers the full cost"
            if positive
            else "conservative gross does not cover the full cost"
        ),
    )


def load_error_table(path: Path) -> ModelErrorTable:
    """Load and strictly validate one registered model-error table JSON file."""
    return ModelErrorTable.model_validate(json.loads(path.read_bytes()))


def screen_route(
    table: ModelErrorTable,
    venues: Sequence[str],
    model_gross: int,
    full_cost: int,
) -> ScreeningDecision:
    """Screen a multi-hop route conservatively across every hop's venue class.

    For one hop this matches :func:`screen` identically. Across multiple hops, the route
    stays ``not_estimable`` if any hop's venue is unregistered or lacks an owner-registered
    bound; when every hop is bounded, the conservative combined allowance is the additive
    upper bound ``min(PIPS, sum(error_bound_pips))``.
    """
    if type(model_gross) is not int or type(full_cost) is not int:
        raise TypeError("model_gross and full_cost must be integers in base units")
    if model_gross < 0 or full_cost < 0:
        raise ValueError("model_gross and full_cost must be non-negative")
    if not venues:
        raise ValueError("a route needs at least one venue")
    label = "+".join(venues)
    total_bound = 0
    for venue in venues:
        entry = table.classes.get(venue)
        if entry is None:
            return ScreeningDecision(
                status="not_estimable",
                venue=label,
                model_gross=model_gross,
                error_bound_pips=None,
                lower_gross=None,
                full_cost=full_cost,
                reason=f"no registered error class for venue {venue}",
            )
        if entry.error_bound_pips is None:
            return ScreeningDecision(
                status="not_estimable",
                venue=label,
                model_gross=model_gross,
                error_bound_pips=None,
                lower_gross=None,
                full_cost=full_cost,
                reason=f"no registered error bound for {venue}: {entry.error_bound_status}",
            )
        total_bound += entry.error_bound_pips
    combined = min(PIPS, total_bound)
    lower_gross = model_gross * (PIPS - combined) // PIPS
    positive = lower_gross - full_cost > 0
    return ScreeningDecision(
        status="positive" if positive else "rejected",
        venue=label,
        model_gross=model_gross,
        error_bound_pips=combined,
        lower_gross=lower_gross,
        full_cost=full_cost,
        reason=(
            "conservative gross covers the full cost"
            if positive
            else "conservative gross does not cover the full cost"
        ),
    )


class ScreeningSummary(_Strict):
    """Window-level outcome; every rate that needs a positive stays unmeasurable without one."""

    screened: int = Field(ge=0)
    positives: int = Field(ge=0)
    rejected: int = Field(ge=0)
    not_estimable: int = Field(ge=0)
    timely_rate: Literal["not_estimable"] = "not_estimable"
    survival_rate: Literal["not_estimable"] = "not_estimable"
    reason: str


def summarize(decisions: list[ScreeningDecision]) -> ScreeningSummary:
    if any(decision.status == "not_estimable" for decision in decisions):
        reason = "at least one candidate has no registered error bound"
    elif not any(decision.status == "positive" for decision in decisions):
        reason = "no positive candidate, so no rate over positives is measurable"
    else:
        reason = "a rate over positives needs a pre-registered window this iteration does not open"
    return ScreeningSummary(
        screened=len(decisions),
        positives=sum(1 for d in decisions if d.status == "positive"),
        rejected=sum(1 for d in decisions if d.status == "rejected"),
        not_estimable=sum(1 for d in decisions if d.status == "not_estimable"),
        reason=reason,
    )
