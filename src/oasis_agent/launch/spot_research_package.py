"""Bridge pre-registered Spot shadow captures into the strategy-agnostic research desk.

Reads an existing `run_spot_agent --plan` capture directory, runs the production
`spot_plan.accept_plan` offline acceptance, builds a typed three-layer
`ResearchInputManifest` referencing the exact content-addressed files under `raw/`,
assembles a self-describing `ReviewPackage`, and optionally binds the plan in the
cross-experiment `plan_registry` and records the trial in `trial_ledger`.

Offline and read-only on the capture directory: never modifies `capture.db`, `journal.db`
or `raw/`, never calls a provider, and always sets `execution_eligible: false`.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..models.common import canonical_json, sha256_hex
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
from ..research.trial_ledger import (
    TrialClass,
    TrialEntry,
    validate_record,
)
from .spot_capture import CODE_MODULES, module_path, replay_session
from .spot_experiment import EvidenceSource
from .spot_plan import (
    PLAN_SCHEMA,
    ExperimentPlan,
    accept_plan,
    planned_session,
)
from .spot_report import read_journal

Record = dict[str, Any]
SPOT_CONFIG_SCHEMA = "oasis.spot-review-config.v1"
SPOT_DATA_SCHEMA = "oasis.spot-review-dataset.v1"
EXTRA_CODE_MODULES = ("spot_experiment.py", "spot_plan.py")
LAUNCH_REL_DIR = "src/oasis_agent/launch"


class SpotPackageRefused(Exception):
    """The Spot capture cannot assemble a verifiable research review package."""

    def __init__(self, category: str, detail: str = "") -> None:
        super().__init__(
            f"spot review package refused: {category}" + (f" ({detail})" if detail else "")
        )
        self.category = category


@dataclass(frozen=True, slots=True)
class SpotPackageResult:
    package: Record
    acceptance: Record
    verification_reasons: list[str]
    registry_entry: PlanRegistryEntry | None
    ledger_entry: TrialEntry | None

    @property
    def blocked(self) -> bool:
        return bool(
            self.package["close"]["status"] != "closed"
            or self.package["verification"]["verdict"] != "consistent"
        )


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def _collect_session_calls(archive: Path, session_id: str) -> list[Record]:
    _policy, records = read_journal(archive)
    return [
        row for row in records if row.get("session_id") == session_id and row.get("kind") == "call"
    ]


def _load_code_modules(code_root: Path, expected_capture_code: dict[str, str]) -> dict[str, bytes]:
    modules: dict[str, bytes] = {}
    for filename in (*CODE_MODULES, *EXTRA_CODE_MODULES):
        rel = f"src/oasis_agent/{module_path(filename).as_posix()}"
        path = code_root / rel
        if not path.is_file():
            raise SpotPackageRefused("code_module_missing", rel)
        raw = path.read_bytes()
        if filename in expected_capture_code and sha256_hex(raw) != expected_capture_code[filename]:
            raise SpotPackageRefused("code_identity_drift", rel)
        modules[rel] = raw
    return modules


def build_spot_review_package(
    *,
    run_dir: Path,
    plan: ExperimentPlan,
    evidence: EvidenceSource,
    code_root: Path,
    session_id: str | None = None,
    verifier: str = "src/oasis_agent/launch/spot_research_package.py",
    trial_id: str | None = None,
    trial_class: TrialClass = "validation",
    ledger_path: Path | None = None,
    registry_path: Path | None = None,
) -> SpotPackageResult:
    """Assemble and self-verify a ReviewPackage from one pre-registered Spot capture."""
    archive = run_dir / "capture.db"
    raw_dir = run_dir / "raw"
    start, _head = planned_session(archive, plan, session_id)
    chosen_session = str(start["session_id"])
    replay = replay_session(archive, raw_dir, chosen_session)
    acceptance = accept_plan(archive, raw_dir, plan, session_id=chosen_session, evidence=evidence)
    calls = _collect_session_calls(archive, chosen_session)

    # Collect unique retained raw response files in first-seen call order.
    raw_order: list[str] = []
    first_meta: dict[str, Record] = {}
    call_counts: Counter[str] = Counter()
    providers_seen: list[str] = []
    calls_failed = 0
    for call in calls:
        provider = str(call.get("provider", ""))
        if provider and provider not in providers_seen:
            providers_seen.append(provider)
        digest = call.get("raw_sha256")
        if not isinstance(digest, str):
            calls_failed += 1
            continue
        call_counts[digest] += 1
        if digest not in first_meta:
            raw_order.append(digest)
            first_meta[digest] = call

    if not raw_order:
        raise SpotPackageRefused("no_retained_raw_bytes")

    modules = _load_code_modules(code_root, acceptance["session"]["code"])
    decoder_rel = f"{LAUNCH_REL_DIR}/spot_capture.py"
    decoder_path = code_root / decoder_rel
    if not decoder_path.is_file():
        raise SpotPackageRefused("code_module_missing", decoder_rel)
    decoder_bytes = decoder_path.read_bytes()
    modules[decoder_rel] = decoder_bytes
    decoder_sha = sha256_hex(decoder_bytes)

    raw_refs: list[RawBytesRef] = []
    decoded_refs: list[DecodedRef] = []
    for digest in raw_order:
        meta = first_meta[digest]
        rel_path = f"raw/{digest}.json"
        file_path = run_dir / rel_path
        if not file_path.is_file():
            raise SpotPackageRefused("raw_bytes_missing", rel_path)
        payload = file_path.read_bytes()
        if sha256_hex(payload) != digest:
            raise SpotPackageRefused("raw_bytes_digest_mismatch", rel_path)
        req_sha = sha256_hex(canonical_json({"provider": meta["provider"], "argv": meta["argv"]}))
        raw_refs.append(
            RawBytesRef(
                path=rel_path,
                sha256=digest,
                byte_length=len(payload),
                kind="offline_artifact",
                source=str(meta["provider"]),
                retrieved_at=_iso_utc(int(meta["available_ms"])),
                request_sha256=req_sha,
                raw_response_sha256=digest,
                interpretation_sha256=None,
                chain_id=None,
                block_number=None,
                block_hash=None,
            )
        )
        decoded_refs.append(
            DecodedRef(
                schema_id="oasis.spot-provider-response.v1",
                raw_sha256=digest,
                decoder_module=decoder_rel,
                decoder_sha256=decoder_sha,
                record_count=call_counts[digest],
                unresolved_records=0,
            )
        )

    observed = acceptance["observation"]
    blocking: list[str] = list(acceptance["blocking"])
    cycles_total = int(observed["cycles_total"])
    raw_incomplete = observed["incomplete_cycles"]
    incomplete_cycles = (
        len(raw_incomplete) if isinstance(raw_incomplete, list) else int(raw_incomplete)
    )
    failed_cycles = sum(
        int(phase_counts["failed"]) for phase_counts in observed["cycles_by_phase"].values()
    )
    discovery_failed = sum(
        int(phase_counts["discovery_failed"])
        for phase_counts in observed["cycles_by_phase"].values()
    )
    expected_cycles = max(1, cycles_total + incomplete_cycles)
    observed_cycles = max(0, cycles_total - failed_cycles)

    gaps: list[Gap] = [
        Gap(
            kind="unpriced",
            unit="trades",
            first=None,
            last=None,
            description=(
                "executable fills, fees, gas, slippage and exit depth are unobserved; "
                "spot_experiment labels are provider forward midpoints"
            ),
        )
    ]
    gaps.extend(
        Gap(
            kind="other",
            unit="cycles",
            first=None,
            last=None,
            description=f"plan acceptance blocked: {gap_name}",
        )
        for gap_name in blocking
    )
    if failed_cycles or incomplete_cycles or discovery_failed or calls_failed:
        gaps.append(
            Gap(
                kind="other",
                unit="cycles",
                first=None,
                last=None,
                description=(
                    f"failed_cycles={failed_cycles}, incomplete_cycles={incomplete_cycles}, "
                    f"discovery_failed={discovery_failed}, failed_calls={calls_failed}"
                ),
            )
        )

    label_states: dict[str, int] = dict(acceptance["labels"]["states"])
    primary_samples = int(acceptance["labels"]["primary_samples"])
    unobserved_labels = (
        int(label_states["not_registered"])
        + int(label_states["unobserved"])
        + int(label_states["after_cutoff"])
    )
    if unobserved_labels > 0:
        gaps.append(
            Gap(
                kind="unreconciled",
                unit="primary_samples",
                first=None,
                last=None,
                description=(
                    f"{unobserved_labels}/{primary_samples} primary samples lack an observed "
                    f"1h label ({label_states})"
                ),
            )
        )

    unresolved: list[UnresolvedItem] = [
        UnresolvedItem(
            layer="assumed",
            field="executable_exit_costs",
            reason=(
                "provider forward-return labels omit executable fills, fees, gas, slippage "
                "and exit capacity; net return is not measured"
            ),
        )
    ]
    unresolved.extend(
        UnresolvedItem(
            layer="assumed",
            field="plan_acceptance",
            reason=f"acceptance blocked by {gap_name}",
        )
        for gap_name in blocking
    )
    if unobserved_labels > 0:
        unresolved.append(
            UnresolvedItem(
                layer="decoded",
                field="outcome_labels",
                reason=f"{unobserved_labels} primary samples are not observed within cutoff",
            )
        )
    exec_book = acceptance["experiment"]["executable_book"]
    exit_gaps = exec_book["exit_quote_gaps"]
    if exit_gaps["mark_missed_events"] > 0 or exit_gaps["halt_review_events"] > 0:
        gaps.append(
            Gap(
                kind="unpriced",
                unit="positions",
                first=None,
                last=None,
                description=(
                    f"exit quote gaps observed: mark_missed={exit_gaps['mark_missed_events']}, "
                    f"halt_review={exit_gaps['halt_review_events']}"
                ),
            )
        )
        unresolved.append(
            UnresolvedItem(
                layer="decoded",
                field="exit_quote_availability",
                reason=(
                    f"{exit_gaps['tokens_with_missed_marks']} position(s) experienced unavailable "
                    f"exit quotes"
                ),
            )
        )

    sources = providers_seen or ["onchainos"]
    required_confirmations = 2 if bool(start.get("gmgn")) else 1
    manifest: ResearchInputManifest = validate_manifest(
        {
            "schema": MANIFEST_SCHEMA,
            "execution_eligible": False,
            "raw_bytes": [ref.model_dump(mode="json") for ref in raw_refs],
            "decoded": [ref.model_dump(mode="json") for ref in decoded_refs],
            "assumed": Assumptions(
                coverage=Coverage(
                    unit="cycles",
                    expected=expected_cycles,
                    observed=observed_cycles,
                ),
                gaps=gaps,
                reorgs=[],
                time_uncertainty=TimeUncertainty(basis="unknown", max_abs_error_ms=None),
                cl_state=ClState(
                    status="not_applicable",
                    detail="spot shadow decisions consume provider snapshots, not CL pool ticks",
                ),
                exact_tick_coverage=TickCoverage(expected=0, exact=0),
                source_quorum=SourceQuorum(
                    sources=sources,
                    independent_confirmations=len(sources),
                    required_confirmations=required_confirmations,
                    quorum_met=len(sources) >= required_confirmations,
                ),
            ).model_dump(mode="json"),
            "unresolved": [item.model_dump(mode="json") for item in unresolved],
        }
    )

    config_doc: Record = {
        "schema": SPOT_CONFIG_SCHEMA,
        "execution_eligible": False,
        "config": replay["config"],
        "config_sha256": acceptance["session"]["config_sha256"],
        "decision_policy_sha256": acceptance["session"]["decision_policy_sha256"],
        "run_policy_sha256": acceptance["session"]["run_policy_sha256"],
    }
    data_doc: Record = {
        "schema": SPOT_DATA_SCHEMA,
        "execution_eligible": False,
        "session_id": chosen_session,
        "archive_head_digest": acceptance["session"]["archive_head_digest"],
        "evidence_source": evidence,
        "calls_total": len(calls),
        "calls_succeeded": len(calls) - calls_failed,
        "calls_failed": calls_failed,
        "unique_raw_payloads": len(raw_refs),
    }

    plan_binding = document_binding(acceptance["plan"])
    config_binding = document_binding(config_doc)
    data_binding = document_binding(data_doc)
    results_binding = document_binding(acceptance)

    if blocking:
        verdict: Literal["consistent", "refused"] = "refused"
        v_reasons = list(blocking)
        if "session_incomplete" in blocking:
            close = CloseSemantics(
                status="open_prefix",
                recovery="recompute_from_retained_bytes",
                reason=f"partial capture prefix; acceptance blocked: {', '.join(blocking)}",
            )
        else:
            close = CloseSemantics(
                status="unresolved",
                recovery="unresolved_no_recovery",
                reason=f"acceptance blocked: {', '.join(blocking)}",
            )
    else:
        verdict = "consistent"
        v_reasons = []
        close = CloseSemantics(
            status="closed",
            recovery="recompute_from_retained_bytes",
            reason=(
                "pre-registered capture replayed and accepted for observation coverage; "
                "executable exit costs remain visibly unresolved"
            ),
        )

    package = build_review_package(
        plan=plan_binding,
        input_manifest=manifest,
        code=code_identity(modules),
        config=config_binding,
        data=data_binding,
        results=results_binding,
        verification=VerificationRecord(
            scope="spot pre-registered capture replay, acceptance coverage and retained digests",
            verifier=verifier,
            checks=[
                "spot_capture_replay",
                "spot_plan_acceptance",
                "raw_bytes_digests",
                "code_module_digests",
            ],
            verdict=verdict,
            reasons=v_reasons,
            independence=INDEPENDENCE,
            independent_time_proof=INDEPENDENT_TIME_PROOF,
        ),
        close=close,
    )
    reasons = verify_review_package(package, raw_root=run_dir, code_root=code_root)
    if reasons:
        raise SpotPackageRefused("package_verification_failed", ",".join(reasons))

    registry_entry: PlanRegistryEntry | None = None
    ledger_entry: TrialEntry | None = None
    if ledger_path is not None:
        if not trial_id:
            raise SpotPackageRefused("trial_id_required_for_ledger")
        trial_record = validate_record(
            {
                "trial_id": trial_id,
                "plan_sha256": plan_binding.sha256,
                "dataset_sha256": data_binding.sha256,
                "trial_class": trial_class,
                "outcome": "blocked" if blocking else "completed",
                "parameters_sha256": config_binding.sha256,
                "denominators": {
                    "sample_unit": "primary_samples",
                    "sample_denominator": primary_samples,
                    "independent_windows": 0 if blocking else 1,
                    "unresolved_samples": unobserved_labels,
                },
                "edge_claim": "not_supported",
                "correction": {
                    "method": "none",
                    "reason": (
                        "single fixed comparator assess_without_smart_wallet_bonus.v1; "
                        "observation coverage only"
                    ),
                },
            }
        )
        registry_entry, ledger_entry = record_trial_with_plan(
            ledger_path=ledger_path,
            registry_path=registry_path,
            record=trial_record,
            plan_schema_id=PLAN_SCHEMA if registry_path is not None else None,
        )

    return SpotPackageResult(
        package=package,
        acceptance=acceptance,
        verification_reasons=reasons,
        registry_entry=registry_entry,
        ledger_entry=ledger_entry,
    )
