"""Read-only research desk loader and atomic plan-plus-trial recorder.

A research desk directory groups three append-only or immutable research artifacts:

- ``trial_ledger.jsonl``: hash-chained record of every trial and its denominators;
- ``plan_registry.jsonl``: cross-experiment one-plan-one-trial hash chain;
- ``packages/*.json``: self-describing review packages re-verified on every read.

Everything here is strategy-agnostic and strictly read-only on inspection: chains and
package digests are re-derived from retained bytes, cross-check mismatches stay visible
rather than being smoothed away, and every output carries ``execution_eligible: false``.
"""

import re
from pathlib import Path
from typing import Any, Final, Literal

from ..models.common import canonical_json, sha256_hex
from .plan_registry import (
    PlanBinding,
    PlanRegistryEntry,
    PlanRegistryRefused,
    bind_plan,
    read_registry,
    validate_binding,
)
from .review_package import (
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    ReviewPackageRefused,
    read_document,
    validate_package,
    verify_review_package,
)
from .statistics import StatisticsRefused, read_stats_input
from .trial_ledger import (
    TrialEntry,
    TrialLedgerRefused,
    TrialRecord,
    append_trial,
    multiple_testing_gate,
    read_ledger,
)

Record = dict[str, Any]
DESK_SCHEMA: Final[Literal["oasis.research-desk-snapshot.v1"]] = "oasis.research-desk-snapshot.v1"
PACKAGE_DETAIL_SCHEMA: Final[Literal["oasis.research-desk-package.v1"]] = (
    "oasis.research-desk-package.v1"
)
LEDGER_FILENAME: Final[str] = "trial_ledger.jsonl"
REGISTRY_FILENAME: Final[str] = "plan_registry.jsonl"
STATS_INPUT_FILENAME: Final[str] = "multiple_testing_stats.json"
PACKAGES_DIRNAME: Final[str] = "packages"
MAX_PACKAGES: Final[int] = 200
PACKAGE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")


class ResearchDeskError(Exception):
    """A research desk source is missing, unreadable or failed chain verification."""

    def __init__(
        self, code: Literal["missing", "corrupt"], category: str, detail: str = ""
    ) -> None:
        message = f"research desk {code}: {category}" + (f" ({detail})" if detail else "")
        super().__init__(message)
        self.code = code
        self.category = category
        self.detail = detail


def record_trial_with_plan(
    *,
    ledger_path: Path,
    registry_path: Path | None,
    record: TrialRecord,
    plan_schema_id: str | None = None,
) -> tuple[PlanRegistryEntry | None, TrialEntry]:
    """Bind one plan in the cross-experiment registry, then record the trial in the ledger.

    Pre-checks the existing ledger before touching the registry so an already-recorded
    ``trial_id`` or corrupt ledger never creates an orphaned plan reservation. If a crash
    still occurs between the registry bind and the ledger append, the plan remains bound
    and cannot be reused for a second trial.
    """
    if ledger_path.exists():
        existing = read_ledger(ledger_path)
        if any(entry.trial_id == record.trial_id for entry in existing.entries):
            raise TrialLedgerRefused("trial_id_already_recorded")
    registry_entry: PlanRegistryEntry | None = None
    if registry_path is not None:
        if plan_schema_id is None:
            raise PlanRegistryRefused("binding_malformed")
        binding: PlanBinding = validate_binding(
            {
                "plan_sha256": record.plan_sha256,
                "plan_schema_id": plan_schema_id,
                "trial_id": record.trial_id,
            }
        )
        registry_entry = bind_plan(registry_path, binding)
    ledger_entry = append_trial(ledger_path, record)
    return registry_entry, ledger_entry


def _refused_package_summary(package_id: str, filename: str, reasons: list[str]) -> Record:
    return {
        "package_id": package_id,
        "filename": filename,
        "execution_eligible": False,
        "status": "refused",
        "reasons": reasons,
        "package_sha256": None,
        "plan_schema_id": None,
        "plan_sha256": None,
        "input_manifest_sha256": None,
        "code_sha256": None,
        "close_status": None,
        "close_recovery": None,
        "close_reason": None,
        "verification_verdict": None,
        "verification_verifier": None,
        "verification_reasons": [],
        "raw_bytes_count": None,
        "decoded_count": None,
        "gaps_count": None,
        "reorgs_count": None,
        "unresolved_count": None,
        "quorum_met": None,
        "independence": INDEPENDENCE,
        "independent_time_proof": INDEPENDENT_TIME_PROOF,
        "registry_trial_id": None,
        "ledger_trial_id": None,
        "ledger_trial_class": None,
        "ledger_outcome": None,
        "binding_status": "unverified",
    }


def _inspect_package(
    path: Path,
    *,
    packages_root: Path,
    raw_root: Path | None,
    code_root: Path | None,
    registry_by_plan: dict[str, PlanRegistryEntry],
    ledger_by_trial: dict[str, TrialEntry],
    ledger_by_plan: dict[str, list[TrialEntry]],
) -> Record:
    filename = path.name
    package_id = path.stem
    if not PACKAGE_ID_RE.fullmatch(package_id):
        return _refused_package_summary(package_id, filename, ["package_id_invalid"])
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return _refused_package_summary(package_id, filename, ["package_unreadable"])
    if resolved.parent != packages_root or not resolved.is_file():
        return _refused_package_summary(package_id, filename, ["package_not_regular_file"])
    try:
        document = read_document(resolved)
    except ReviewPackageRefused as refused:
        return _refused_package_summary(package_id, filename, [refused.category])
    reasons = verify_review_package(document, raw_root=raw_root, code_root=code_root)
    if reasons:
        return _refused_package_summary(package_id, filename, reasons)
    try:
        package = validate_package(document)
    except ReviewPackageRefused as refused:
        return _refused_package_summary(package_id, filename, [refused.category])

    is_closed = package.close.status == "closed" and package.verification.verdict == "consistent"
    status = "verified" if is_closed else "blocked"
    plan_sha = package.plan.sha256
    reg_entry = registry_by_plan.get(plan_sha)
    ledger_entry: TrialEntry | None = None
    binding_status = "unbound"
    if reg_entry is not None:
        ledger_entry = ledger_by_trial.get(reg_entry.trial_id)
        if ledger_entry is None:
            binding_status = "bound_only"
        elif ledger_entry.plan_sha256 != plan_sha:
            binding_status = "conflict"
        else:
            binding_status = "bound_and_recorded"
    else:
        matching_trials = ledger_by_plan.get(plan_sha, [])
        if len(matching_trials) == 1:
            ledger_entry = matching_trials[0]
            binding_status = "recorded_without_registry"
        elif len(matching_trials) > 1:
            ledger_entry = matching_trials[0]
            binding_status = "conflict"

    manifest = package.input_manifest
    return {
        "package_id": package_id,
        "filename": filename,
        "execution_eligible": False,
        "status": status,
        "reasons": [],
        "package_sha256": document.get("package_sha256"),
        "plan_schema_id": package.plan.schema_id,
        "plan_sha256": plan_sha,
        "input_manifest_sha256": package.input_manifest_sha256,
        "code_sha256": package.code_sha256,
        "close_status": package.close.status,
        "close_recovery": package.close.recovery,
        "close_reason": package.close.reason,
        "verification_verdict": package.verification.verdict,
        "verification_verifier": package.verification.verifier,
        "verification_reasons": list(package.verification.reasons),
        "raw_bytes_count": len(manifest.raw_bytes),
        "decoded_count": len(manifest.decoded),
        "gaps_count": len(manifest.assumed.gaps),
        "reorgs_count": len(manifest.assumed.reorgs),
        "unresolved_count": len(manifest.unresolved),
        "quorum_met": manifest.assumed.source_quorum.quorum_met,
        "independence": package.independence,
        "independent_time_proof": package.independent_time_proof,
        "registry_trial_id": None if reg_entry is None else reg_entry.trial_id,
        "ledger_trial_id": None if ledger_entry is None else ledger_entry.trial_id,
        "ledger_trial_class": None if ledger_entry is None else ledger_entry.trial_class,
        "ledger_outcome": None if ledger_entry is None else ledger_entry.outcome,
        "binding_status": binding_status,
    }


def load_desk_snapshot(
    desk_dir: Path,
    *,
    raw_root: Path | None = None,
    code_root: Path | None = None,
    minimum_independent_holdout_windows: int | None = None,
) -> Record:
    """Re-verify a research desk directory from retained bytes and return its snapshot."""
    if not desk_dir.exists() or not desk_dir.is_dir():
        raise ResearchDeskError("missing", "desk_directory_missing")

    ledger_path = desk_dir / LEDGER_FILENAME
    registry_path = desk_dir / REGISTRY_FILENAME
    stats_path = desk_dir / STATS_INPUT_FILENAME
    packages_dir = desk_dir / PACKAGES_DIRNAME

    stats_input = None
    if stats_path.exists():
        if not stats_path.is_file():
            raise ResearchDeskError("corrupt", "stats_input_not_file")
        try:
            stats_input = read_stats_input(stats_path)
        except StatisticsRefused as refused:
            raise ResearchDeskError("corrupt", refused.category) from refused

    ledger_entries: tuple[TrialEntry, ...] = ()
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ResearchDeskError("corrupt", "ledger_not_file")
        try:
            verified_ledger = read_ledger(ledger_path)
            gate_doc = multiple_testing_gate(
                verified_ledger,
                minimum_independent_holdout_windows=minimum_independent_holdout_windows,
                stats_input=stats_input,
            )
        except TrialLedgerRefused as refused:
            raise ResearchDeskError("corrupt", refused.category) from refused
        ledger_entries = verified_ledger.entries
        ledger_section: Record = {
            "present": True,
            "status": "verified",
            "head_sha256": verified_ledger.head_sha256,
            "trials_total": len(ledger_entries),
            "entries": [entry.model_dump(mode="json", by_alias=True) for entry in ledger_entries],
            "multiple_testing_gate": gate_doc,
        }
    else:
        ledger_section = {
            "present": False,
            "status": "missing",
            "head_sha256": None,
            "trials_total": 0,
            "entries": [],
            "multiple_testing_gate": None,
        }

    registry_entries: tuple[PlanRegistryEntry, ...] = ()
    if registry_path.exists():
        if not registry_path.is_file():
            raise ResearchDeskError("corrupt", "registry_not_file")
        try:
            verified_registry = read_registry(registry_path)
        except PlanRegistryRefused as refused:
            raise ResearchDeskError("corrupt", refused.category) from refused
        registry_entries = verified_registry.entries
        registry_section: Record = {
            "present": True,
            "status": "verified",
            "head_sha256": verified_registry.head_sha256,
            "bindings_total": len(registry_entries),
            "entries": [entry.model_dump(mode="json", by_alias=True) for entry in registry_entries],
        }
    else:
        registry_section = {
            "present": False,
            "status": "missing",
            "head_sha256": None,
            "bindings_total": 0,
            "entries": [],
        }

    registry_by_plan = {entry.plan_sha256: entry for entry in registry_entries}
    registry_by_trial = {entry.trial_id: entry for entry in registry_entries}
    ledger_by_trial = {entry.trial_id: entry for entry in ledger_entries}
    ledger_by_plan: dict[str, list[TrialEntry]] = {}
    for entry in ledger_entries:
        ledger_by_plan.setdefault(entry.plan_sha256, []).append(entry)

    conflicts: list[Record] = []
    for trial_id, ledger_entry in ledger_by_trial.items():
        reg_for_trial = registry_by_trial.get(trial_id)
        if reg_for_trial is not None and reg_for_trial.plan_sha256 != ledger_entry.plan_sha256:
            conflicts.append(
                {
                    "kind": "trial_plan_digest_mismatch",
                    "trial_id": trial_id,
                    "registry_plan_sha256": reg_for_trial.plan_sha256,
                    "ledger_plan_sha256": ledger_entry.plan_sha256,
                }
            )
        reg_for_plan = registry_by_plan.get(ledger_entry.plan_sha256)
        if reg_for_plan is not None and reg_for_plan.trial_id != trial_id:
            conflicts.append(
                {
                    "kind": "plan_bound_to_other_trial",
                    "trial_id": trial_id,
                    "registry_trial_id": reg_for_plan.trial_id,
                    "plan_sha256": ledger_entry.plan_sha256,
                }
            )

    packages: list[Record] = []
    packages_dir_present = False
    packages_total_files = 0
    packages_truncated = 0
    if packages_dir.exists():
        if not packages_dir.is_dir():
            raise ResearchDeskError("corrupt", "packages_not_directory")
        packages_dir_present = True
        packages_root = packages_dir.resolve()
        all_files = sorted(packages_dir.glob("*.json"))
        packages_total_files = len(all_files)
        packages_truncated = max(0, packages_total_files - MAX_PACKAGES)
        packages.extend(
            _inspect_package(
                path,
                packages_root=packages_root,
                raw_root=raw_root,
                code_root=code_root,
                registry_by_plan=registry_by_plan,
                ledger_by_trial=ledger_by_trial,
                ledger_by_plan=ledger_by_plan,
            )
            for path in all_files[:MAX_PACKAGES]
        )

    verified_count = sum(1 for item in packages if item["status"] == "verified")
    blocked_count = sum(1 for item in packages if item["status"] == "blocked")
    refused_count = sum(1 for item in packages if item["status"] == "refused")

    if conflicts:
        integrity = "conflict"
    elif refused_count > 0:
        integrity = "package_refused"
    elif not ledger_section["present"] and not registry_section["present"] and not packages:
        integrity = "empty"
    elif blocked_count > 0 or packages_truncated > 0:
        integrity = "verified_with_blocked"
    else:
        integrity = "verified"

    snapshot: Record = {
        "schema": DESK_SCHEMA,
        "execution_eligible": False,
        "configured": True,
        "integrity": integrity,
        "independence": INDEPENDENCE,
        "independent_time_proof": INDEPENDENT_TIME_PROOF,
        "raw_root_checked": raw_root is not None,
        "code_root_checked": code_root is not None,
        "trial_ledger": ledger_section,
        "plan_registry": registry_section,
        "packages_summary": {
            "present": packages_dir_present,
            "total_files": packages_total_files,
            "inspected": len(packages),
            "truncated": packages_truncated,
            "verified": verified_count,
            "blocked": blocked_count,
            "refused": refused_count,
        },
        "packages": packages,
        "cross_check_conflicts": conflicts,
        "limits": {
            "edge_claim": "not_supported",
            "promotion": "not_claimed",
            "authority": "read_only_inspection_no_execution",
        },
    }
    snapshot["snapshot_sha256"] = sha256_hex(canonical_json(snapshot))
    return snapshot


def load_desk_package_detail(
    desk_dir: Path,
    package_id: str,
    *,
    raw_root: Path | None = None,
    code_root: Path | None = None,
) -> Record:
    """Read and re-verify one named review package from ``desk_dir/packages``."""
    if not desk_dir.exists() or not desk_dir.is_dir():
        raise ResearchDeskError("missing", "desk_directory_missing")
    if not PACKAGE_ID_RE.fullmatch(package_id):
        raise KeyError("package_id_invalid")
    packages_dir = desk_dir / PACKAGES_DIRNAME
    if not packages_dir.exists():
        raise KeyError("package_not_found")
    if not packages_dir.is_dir():
        raise ResearchDeskError("corrupt", "packages_not_directory")
    packages_root = packages_dir.resolve()
    candidate = packages_dir / f"{package_id}.json"
    if not candidate.exists():
        raise KeyError("package_not_found")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ResearchDeskError("corrupt", "package_unreadable") from exc
    if resolved.parent != packages_root or not resolved.is_file():
        raise ResearchDeskError("corrupt", "package_not_regular_file")
    try:
        document = read_document(resolved)
    except ReviewPackageRefused as refused:
        raise ResearchDeskError("corrupt", refused.category) from refused
    reasons = verify_review_package(document, raw_root=raw_root, code_root=code_root)
    status = "refused"
    if not reasons:
        try:
            package = validate_package(document)
        except ReviewPackageRefused as refused:
            reasons = [refused.category]
        else:
            is_closed = (
                package.close.status == "closed" and package.verification.verdict == "consistent"
            )
            status = "verified" if is_closed else "blocked"
    return {
        "schema": PACKAGE_DETAIL_SCHEMA,
        "execution_eligible": False,
        "package_id": package_id,
        "status": status,
        "reasons": reasons,
        "package_sha256": document.get("package_sha256"),
        "independence": INDEPENDENCE,
        "independent_time_proof": INDEPENDENT_TIME_PROOF,
        "document": canonical_json(document).decode("utf-8"),
    }
