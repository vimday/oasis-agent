"""Bridge retained L2/Base shadow quote studies into the strategy-agnostic research desk.

Packages the retained quote ground truth, measured model-error table and state-exactness
audit into a typed three-layer `ResearchInputManifest` and self-describing `ReviewPackage`,
runs conservative route screening through `quote_error.screen_route`, copies exact original
bytes to content-addressed paths under `raw_root/raw/<sha256>.json`, and optionally binds
the study plan in `plan_registry` and records the trial in `trial_ledger`.

Offline and read-only on retained evidence: sends no RPC request, touches no RPC budget
ledger, and always sets `execution_eligible: false` and `edge_claim: "not_supported"`.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..models.common import sha256_hex
from ..research.desk import record_trial_with_plan
from ..research.input_manifest import (
    MANIFEST_SCHEMA,
    Assumptions,
    ClState,
    Coverage,
    DecodedRef,
    Gap,
    RawBytesRef,
    ResearchInputManifest,
    SourceQuorum,
    TickCoverage,
    TimeUncertainty,
    UnresolvedItem,
    validate_manifest,
)
from ..research.plan_registry import PlanRegistryEntry
from ..research.review_package import (
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    CloseSemantics,
    VerificationRecord,
    build_review_package,
    code_identity,
    document_binding,
    verify_review_package,
)
from ..research.trial_ledger import TrialClass, TrialEntry, validate_record
from .quote_error import (
    ModelErrorTable,
    ScreeningDecision,
    load_error_table,
    screen_route,
    summarize,
)

Record = dict[str, Any]
BASE_PLAN_SCHEMA = "oasis.l2-retained-study-plan.v1"
BASE_CONFIG_SCHEMA = "oasis.l2-retained-study-config.v1"
BASE_DATA_SCHEMA = "oasis.l2-retained-study-dataset.v1"
BASE_RESULTS_SCHEMA = "oasis.l2-retained-study-results.v1"
CORPUS_SCHEMA = "oasis.quote-ground-truth.v1"
AUDIT_SCHEMA = "oasis.retained-quote-exactness.v1"
STUDY_CODE_MODULES = (
    "src/oasis_agent/fastpath/quote_error.py",
    "src/oasis_agent/fastpath/venue_fees.py",
    "src/oasis_agent/fastpath/block_snapshot.py",
    "src/oasis_agent/fastpath/multichain_shadow.py",
    "scripts/build_quote_ground_truth.py",
    "scripts/audit_retained_quote_exactness.py",
)


class ShadowPackageRefused(Exception):
    """The retained L2/Base artifacts cannot assemble a verifiable review package."""

    def __init__(self, category: str, detail: str = "") -> None:
        super().__init__(
            f"shadow review package refused: {category}" + (f" ({detail})" if detail else "")
        )
        self.category = category


@dataclass(frozen=True, slots=True)
class ShadowPackageResult:
    package: Record
    results: Record
    verification_reasons: list[str]
    registry_entry: PlanRegistryEntry | None
    ledger_entry: TrialEntry | None

    @property
    def blocked(self) -> bool:
        return bool(
            self.package["close"]["status"] != "closed"
            or self.package["verification"]["verdict"] != "consistent"
        )


def _stage_raw(raw_root: Path, raw_bytes: bytes) -> tuple[str, str]:
    """Write exact retained bytes to `raw_root/raw/<sha256>.json` without altering them."""
    digest = sha256_hex(raw_bytes)
    rel_path = f"raw/{digest}.json"
    dest = raw_root / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if sha256_hex(dest.read_bytes()) != digest:
            raise ShadowPackageRefused("staged_raw_bytes_conflict", rel_path)
    else:
        dest.write_bytes(raw_bytes)
    return rel_path, digest


def _load_code(code_root: Path) -> dict[str, bytes]:
    modules: dict[str, bytes] = {}
    for rel in STUDY_CODE_MODULES:
        path = code_root / rel
        if not path.is_file():
            raise ShadowPackageRefused("code_module_missing", rel)
        modules[rel] = path.read_bytes()
    return modules


def _screen_retained_rows(
    corpus: Record, table: ModelErrorTable, chain_id: int
) -> tuple[list[ScreeningDecision], list[Record]]:
    decisions: list[ScreeningDecision] = []
    rows_out: list[Record] = []
    for index, row in enumerate(corpus["rows"]):
        if row.get("chain_id") != chain_id:
            continue
        venue = row.get("venue")
        if venue is None:
            if row.get("evidence") == "state_override_simulation":
                venue = "whole_cycle_simulation"
            else:
                continue
        quote_out = row.get("quote_amount_out")
        amount_in = row.get("amount_in")
        gross = 0
        if isinstance(quote_out, str) and isinstance(amount_in, str):
            # Conservative non-negative gross proxy in output base units for screening checks.
            gross = max(0, int(quote_out) - int(amount_in))
        decision = screen_route(table, [str(venue)], gross, 0)
        decisions.append(decision)
        rows_out.append(
            {
                "row_index": index,
                "venue": str(venue),
                "evidence": str(row.get("evidence")),
                "block_number": int(row["block_number"]),
                "screening_status": decision.status,
                "error_bound_pips": decision.error_bound_pips,
                "lower_gross": None if decision.lower_gross is None else str(decision.lower_gross),
                "reason": decision.reason,
            }
        )
    return decisions, rows_out


def build_base_retained_review_package(
    *,
    corpus_path: Path,
    error_table_path: Path,
    audit_path: Path,
    raw_root: Path,
    code_root: Path,
    retrieved_at: str | None = None,
    verifier: str = "src/oasis_agent/fastpath/shadow_review_package.py",
    trial_id: str | None = None,
    trial_class: TrialClass = "validation",
    ledger_path: Path | None = None,
    registry_path: Path | None = None,
) -> ShadowPackageResult:
    """Assemble and self-verify a ReviewPackage for the retained Base L2 quote/audit study."""
    for label, path in (
        ("corpus", corpus_path),
        ("error_table", error_table_path),
        ("audit", audit_path),
    ):
        if not path.is_file():
            raise ShadowPackageRefused(f"{label}_missing", str(path))

    corpus_bytes = corpus_path.read_bytes()
    table_bytes = error_table_path.read_bytes()
    audit_bytes = audit_path.read_bytes()

    corpus: Record = json.loads(corpus_bytes)
    audit: Record = json.loads(audit_bytes)
    table = load_error_table(error_table_path)

    if corpus.get("schema") != CORPUS_SCHEMA or corpus.get("execution_eligible") is not False:
        raise ShadowPackageRefused("corpus_schema_invalid")
    if audit.get("schema") != AUDIT_SCHEMA or audit.get("execution_eligible") is not False:
        raise ShadowPackageRefused("audit_schema_invalid")
    corpus_sha = sha256_hex(corpus_bytes)
    if table.source_corpus_sha256 != corpus_sha:
        raise ShadowPackageRefused("corpus_digest_mismatch")

    chain_id = int(audit["chain_id"])
    chain_name = str(audit["chain"])
    stamp = retrieved_at or datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC).isoformat()

    corpus_rel, corpus_digest = _stage_raw(raw_root, corpus_bytes)
    table_rel, table_digest = _stage_raw(raw_root, table_bytes)
    audit_rel, audit_digest = _stage_raw(raw_root, audit_bytes)

    modules = _load_code(code_root)
    builder_sha = sha256_hex(modules["scripts/build_quote_ground_truth.py"])
    quote_err_sha = sha256_hex(modules["src/oasis_agent/fastpath/quote_error.py"])
    audit_sha = sha256_hex(modules["scripts/audit_retained_quote_exactness.py"])

    counters: dict[str, int] = {k: int(v) for k, v in audit["counters"].items()}
    state_unavailable = counters.get("state_unavailable_runs", 0)
    reverted_runs = counters.get("reverted_runs", 0)
    covered_runs = sum(count for key, count in counters.items() if key.endswith("_observed"))
    audit_runs_total = state_unavailable + reverted_runs + covered_runs
    cl_pools_discovered = int(audit["discovered_pools_by_venue"].get("aerodrome_cl", 0))
    fee_selector = str(audit["per_pool_fee_selector"])
    fee_responses = int(audit["retained_selector_counts"].get(fee_selector, 0))

    decisions, screened_rows = _screen_retained_rows(corpus, table, chain_id)
    screening_summary = summarize(decisions)
    unbounded_venues = sorted(venue for venue, entry in table.classes.items() if not entry.bounded)

    gaps: list[Gap] = []
    unresolved: list[UnresolvedItem] = []

    if state_unavailable > 0 or fee_responses == 0:
        gaps.append(
            Gap(
                kind="unreconciled",
                unit="cycles",
                first=None,
                last=None,
                description=(
                    f"{state_unavailable}/{audit_runs_total} audited runs could not rebuild "
                    f"pinned state (retained fee() {fee_selector} responses={fee_responses})"
                ),
            )
        )
        unresolved.append(
            UnresolvedItem(
                layer="raw_bytes",
                field="aerodrome_cl_per_pool_fee",
                reason=(
                    f"retained Dec 3 wire has {fee_responses} fee() ({fee_selector}) responses; "
                    f"post-fix CL quote exactness requires a fresh capture"
                ),
            )
        )
    if reverted_runs > 0:
        gaps.append(
            Gap(
                kind="other",
                unit="cycles",
                first=None,
                last=None,
                description=(
                    f"{reverted_runs}/{audit_runs_total} retained verification runs reverted"
                ),
            )
        )
    if unbounded_venues:
        gaps.append(
            Gap(
                kind="unpriced",
                unit="venue_classes",
                first=None,
                last=None,
                description=(
                    "owner has not registered error_bound_pips for venue classes: "
                    + ", ".join(unbounded_venues)
                ),
            )
        )
        unresolved.append(
            UnresolvedItem(
                layer="assumed",
                field="error_bound_pips",
                reason=(
                    "OWNER DECISION unset for "
                    + ", ".join(unbounded_venues)
                    + "; quote_error.screen stays not_estimable"
                ),
            )
        )
    # Direct child block C survival / timely rate are never observed in this offline quote audit.
    gaps.append(
        Gap(
            kind="missing_block",
            unit="child_blocks",
            first=None,
            last=None,
            description=(
                "direct child block C survival_rate and timely_rate are unobserved in retained "
                "offline quote audit and stay not_estimable"
            ),
        )
    )
    unresolved.append(
        UnresolvedItem(
            layer="assumed",
            field="direct_child_block_survival",
            reason="timely_rate and survival_rate are not_estimable without observed child blocks",
        )
    )

    cl_exact = cl_pools_discovered if (state_unavailable == 0 and fee_responses > 0) else 0
    cl_status: Literal["exact", "unresolved"] = (
        "exact" if (cl_exact == cl_pools_discovered and cl_pools_discovered > 0) else "unresolved"
    )

    manifest: ResearchInputManifest = validate_manifest(
        {
            "schema": MANIFEST_SCHEMA,
            "execution_eligible": False,
            "raw_bytes": [
                RawBytesRef(
                    path=corpus_rel,
                    sha256=corpus_digest,
                    byte_length=len(corpus_bytes),
                    kind="offline_artifact",
                    source="retained_l2_quote_corpus",
                    retrieved_at=stamp,
                    request_sha256=None,
                    raw_response_sha256=corpus_digest,
                    interpretation_sha256=None,
                    chain_id=None,
                    block_number=None,
                    block_hash=None,
                ).model_dump(mode="json"),
                RawBytesRef(
                    path=table_rel,
                    sha256=table_digest,
                    byte_length=len(table_bytes),
                    kind="offline_artifact",
                    source="retained_l2_model_error_table",
                    retrieved_at=stamp,
                    request_sha256=None,
                    raw_response_sha256=table_digest,
                    interpretation_sha256=None,
                    chain_id=None,
                    block_number=None,
                    block_hash=None,
                ).model_dump(mode="json"),
                RawBytesRef(
                    path=audit_rel,
                    sha256=audit_digest,
                    byte_length=len(audit_bytes),
                    kind="offline_artifact",
                    source="retained_l2_state_audit",
                    retrieved_at=stamp,
                    request_sha256=None,
                    raw_response_sha256=audit_digest,
                    interpretation_sha256=None,
                    chain_id=None,
                    block_number=None,
                    block_hash=None,
                ).model_dump(mode="json"),
            ],
            "decoded": [
                DecodedRef(
                    schema_id=CORPUS_SCHEMA,
                    raw_sha256=corpus_digest,
                    decoder_module="scripts/build_quote_ground_truth.py",
                    decoder_sha256=builder_sha,
                    record_count=len(corpus["rows"]),
                    unresolved_records=int(table.row_counts.quoter_only),
                ).model_dump(mode="json"),
                DecodedRef(
                    schema_id="oasis.model-error-table.v1",
                    raw_sha256=table_digest,
                    decoder_module="src/oasis_agent/fastpath/quote_error.py",
                    decoder_sha256=quote_err_sha,
                    record_count=len(table.classes),
                    unresolved_records=len(unbounded_venues),
                ).model_dump(mode="json"),
                DecodedRef(
                    schema_id=AUDIT_SCHEMA,
                    raw_sha256=audit_digest,
                    decoder_module="scripts/audit_retained_quote_exactness.py",
                    decoder_sha256=audit_sha,
                    record_count=audit_runs_total,
                    unresolved_records=state_unavailable + reverted_runs,
                ).model_dump(mode="json"),
            ],
            "assumed": Assumptions(
                coverage=Coverage(
                    unit="audited_runs",
                    expected=max(1, audit_runs_total),
                    observed=covered_runs,
                ),
                gaps=gaps,
                reorgs=[],
                time_uncertainty=TimeUncertainty(basis="unknown", max_abs_error_ms=None),
                cl_state=ClState(
                    status=cl_status,
                    detail=(
                        f"discovered {cl_pools_discovered} aerodrome_cl pools; retained wire "
                        f"contains {fee_responses} fee() responses"
                    ),
                ),
                exact_tick_coverage=TickCoverage(expected=cl_pools_discovered, exact=cl_exact),
                source_quorum=SourceQuorum(
                    sources=["base_retained_wire_dec03", "base_drpc_quoter_dec03"],
                    independent_confirmations=1,
                    required_confirmations=2,
                    quorum_met=False,
                ),
            ).model_dump(mode="json"),
            "unresolved": [item.model_dump(mode="json") for item in unresolved],
        }
    )

    plan_doc: Record = {
        "schema": BASE_PLAN_SCHEMA,
        "execution_eligible": False,
        "chain": chain_name,
        "chain_id": chain_id,
        "study": "retained_l2_quote_exactness_and_error_screening",
        "corpus_sha256": corpus_digest,
        "error_table_sha256": table_digest,
        "audit_sha256": audit_digest,
    }
    config_doc: Record = {
        "schema": BASE_CONFIG_SCHEMA,
        "execution_eligible": False,
        "chain": chain_name,
        "chain_id": chain_id,
        "registered_error_bounds": {
            venue: entry.error_bound_pips for venue, entry in sorted(table.classes.items())
        },
        "required_source_confirmations": 2,
    }
    data_doc: Record = {
        "schema": BASE_DATA_SCHEMA,
        "execution_eligible": False,
        "chain": chain_name,
        "chain_id": chain_id,
        "corpus_rows_total": len(corpus["rows"]),
        "chain_rows_screened": len(screened_rows),
        "discovered_pools": int(audit["discovered_pools"]),
        "audit_runs_total": audit_runs_total,
        "per_pool_fee_responses": fee_responses,
    }
    results_doc: Record = {
        "schema": BASE_RESULTS_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "chain": chain_name,
        "chain_id": chain_id,
        "audit_counters": counters,
        "screening_summary": screening_summary.model_dump(mode="json"),
        "screened_rows": screened_rows,
        "unbounded_venues": unbounded_venues,
        "limits": {
            "timely_rate": screening_summary.timely_rate,
            "survival_rate": screening_summary.survival_rate,
            "economic_thresholds": "OWNER DECISION",
            "promotion": "not_claimed",
        },
    }

    blocking_reasons: list[str] = []
    if state_unavailable > 0 or fee_responses == 0:
        blocking_reasons.append("retained_wire_missing_per_pool_fee")
    if unbounded_venues:
        blocking_reasons.append("error_bound_pips_unset_owner_decision")
    blocking_reasons.append("direct_child_block_unobserved")
    blocking_reasons.append("source_quorum_not_met")

    plan_binding = document_binding(plan_doc)
    config_binding = document_binding(config_doc)
    data_binding = document_binding(data_doc)
    results_binding = document_binding(results_doc)

    package = build_review_package(
        plan=plan_binding,
        input_manifest=manifest,
        code=code_identity(modules),
        config=config_binding,
        data=data_binding,
        results=results_binding,
        verification=VerificationRecord(
            scope="retained Base L2 quote corpus, error-bound screening and state-exactness audit",
            verifier=verifier,
            checks=[
                "corpus_table_digest_binding",
                "quote_error_route_screening",
                "retained_wire_fee_selector_audit",
                "raw_bytes_digests",
                "code_module_digests",
            ],
            verdict="refused",
            reasons=blocking_reasons,
            independence=INDEPENDENCE,
            independent_time_proof=INDEPENDENT_TIME_PROOF,
        ),
        close=CloseSemantics(
            status="unresolved",
            recovery="unresolved_no_recovery",
            reason=(
                "retained Base study keeps missing per-pool fee() state, unset owner error "
                "bounds and unobserved child-block survival visibly unresolved"
            ),
        ),
    )

    reasons = verify_review_package(package, raw_root=raw_root, code_root=code_root)
    if reasons:
        raise ShadowPackageRefused("package_verification_failed", ",".join(reasons))

    registry_entry: PlanRegistryEntry | None = None
    ledger_entry: TrialEntry | None = None
    if ledger_path is not None:
        if not trial_id:
            raise ShadowPackageRefused("trial_id_required_for_ledger")
        trial_record = validate_record(
            {
                "trial_id": trial_id,
                "plan_sha256": plan_binding.sha256,
                "dataset_sha256": data_binding.sha256,
                "trial_class": trial_class,
                "outcome": "blocked",
                "parameters_sha256": config_binding.sha256,
                "denominators": {
                    "sample_unit": "audited_runs",
                    "sample_denominator": max(1, audit_runs_total),
                    "independent_windows": 0,
                    "unresolved_samples": min(
                        max(1, audit_runs_total), state_unavailable + reverted_runs
                    ),
                },
                "edge_claim": "not_supported",
                "correction": {
                    "method": "none",
                    "reason": (
                        "offline retained audit with unset error bounds; zero positive "
                        "candidates and zero independent holdout windows"
                    ),
                },
            }
        )
        registry_entry, ledger_entry = record_trial_with_plan(
            ledger_path=ledger_path,
            registry_path=registry_path,
            record=trial_record,
            plan_schema_id=BASE_PLAN_SCHEMA if registry_path is not None else None,
        )

    return ShadowPackageResult(
        package=package,
        results=results_doc,
        verification_reasons=reasons,
        registry_entry=registry_entry,
        ledger_entry=ledger_entry,
    )
