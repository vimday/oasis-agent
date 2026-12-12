"""Tests for the read-only research desk loader and plan/trial recording CLIs."""

import json
import sys
from pathlib import Path

import pytest

import scripts.bind_research_plan as bind_cli
import scripts.record_trial as record_cli
from oasis_agent.models.common import canonical_json
from oasis_agent.research import desk, plan_registry, trial_ledger
from oasis_agent.research.input_manifest import validate_manifest
from oasis_agent.research.review_package import (
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    CloseSemantics,
    VerificationRecord,
    build_review_package,
    code_identity,
    document_binding,
)

from .test_research_review_package import (
    MODULE_PATH,
    build,
    documents,
    manifest_data,
    workspace,
    write_inputs,
)
from .test_research_trial_ledger import record


def _build_custom(
    root: Path,
    *,
    close: CloseSemantics | None = None,
    verification: VerificationRecord | None = None,
) -> dict[str, object]:
    docs = documents()
    return build_review_package(
        plan=document_binding(docs["plan"]),
        input_manifest=validate_manifest(manifest_data()),
        code=code_identity({MODULE_PATH: (root / MODULE_PATH).read_bytes()}),
        config=document_binding(docs["config"]),
        data=document_binding(docs["data"]),
        results=document_binding(docs["results"]),
        verification=verification
        or VerificationRecord(
            scope="digests",
            verifier="tests/unit/test_research_desk.py",
            checks=["digests"],
            verdict="consistent",
            reasons=[],
            independence=INDEPENDENCE,
            independent_time_proof=INDEPENDENT_TIME_PROOF,
        ),
        close=close
        or CloseSemantics(
            status="closed",
            recovery="recompute_from_retained_bytes",
            reason="retained bytes complete",
        ),
    )


def _write_package(path: Path, package: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(package) + b"\n")


def test_desk_snapshot_verifies_ledger_registry_and_packages(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    workspace(root)
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()

    package = build(root)
    _write_package(desk_dir / "packages" / "spot-001.json", package)
    plan_sha = package["plan"]["sha256"]
    plan_schema = package["plan"]["schema_id"]

    rec = record(trial_id="trial-001", plan_sha256=plan_sha)
    reg_entry, led_entry = desk.record_trial_with_plan(
        ledger_path=desk_dir / desk.LEDGER_FILENAME,
        registry_path=desk_dir / desk.REGISTRY_FILENAME,
        record=rec,
        plan_schema_id=plan_schema,
    )
    assert reg_entry is not None
    assert reg_entry.trial_id == "trial-001"
    assert led_entry.sequence == 1

    snapshot = desk.load_desk_snapshot(desk_dir, raw_root=root, code_root=root)
    assert snapshot["schema"] == desk.DESK_SCHEMA
    assert snapshot["execution_eligible"] is False
    assert snapshot["integrity"] == "verified"
    assert snapshot["trial_ledger"]["trials_total"] == 1
    assert snapshot["trial_ledger"]["multiple_testing_gate"]["status"] == "not_estimable"
    assert snapshot["plan_registry"]["bindings_total"] == 1
    assert snapshot["packages_summary"] == {
        "present": True,
        "total_files": 1,
        "inspected": 1,
        "truncated": 0,
        "verified": 1,
        "blocked": 0,
        "refused": 0,
    }
    (pkg_row,) = snapshot["packages"]
    assert pkg_row["package_id"] == "spot-001"
    assert pkg_row["status"] == "verified"
    assert pkg_row["binding_status"] == "bound_and_recorded"
    assert pkg_row["registry_trial_id"] == "trial-001"
    assert pkg_row["ledger_trial_id"] == "trial-001"
    assert snapshot["cross_check_conflicts"] == []

    detail = desk.load_desk_package_detail(desk_dir, "spot-001", raw_root=root, code_root=root)
    assert detail["schema"] == desk.PACKAGE_DETAIL_SCHEMA
    assert detail["execution_eligible"] is False
    assert detail["status"] == "verified"
    assert json.loads(detail["document"]) == package


def test_desk_detects_blocked_refused_and_cross_check_conflicts(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    workspace(root)
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()

    # Blocked package (open_prefix)
    open_pkg = _build_custom(
        root,
        close=CloseSemantics(
            status="open_prefix",
            recovery="recompute_from_retained_bytes",
            reason="partial capture prefix",
        ),
    )
    _write_package(desk_dir / "packages" / "partial-001.json", open_pkg)

    # Tampered package (digest mismatch)
    tampered = dict(build(root))
    tampered["package_sha256"] = "0" * 64
    _write_package(desk_dir / "packages" / "tampered-002.json", tampered)

    # Cross-check conflict: registry binds trial-001 to plan A, ledger records trial-001 with plan B
    plan_registry.bind_plan(
        desk_dir / desk.REGISTRY_FILENAME,
        plan_registry.validate_binding(
            {
                "plan_sha256": "a" * 64,
                "plan_schema_id": "oasis.spot-experiment-plan.v1",
                "trial_id": "trial-001",
            }
        ),
    )
    trial_ledger.append_trial(
        desk_dir / desk.LEDGER_FILENAME,
        record(trial_id="trial-001", plan_sha256="b" * 64),
    )

    snapshot = desk.load_desk_snapshot(desk_dir, raw_root=root, code_root=root)
    assert snapshot["integrity"] == "conflict"
    assert len(snapshot["cross_check_conflicts"]) == 1
    assert snapshot["cross_check_conflicts"][0]["kind"] == "trial_plan_digest_mismatch"
    by_id = {row["package_id"]: row for row in snapshot["packages"]}
    assert by_id["partial-001"]["status"] == "blocked"
    assert by_id["tampered-002"]["status"] == "refused"
    assert "package_digest_mismatch" in by_id["tampered-002"]["reasons"]


def test_desk_fails_closed_on_missing_dir_or_corrupt_ledger(tmp_path: Path) -> None:
    with pytest.raises(desk.ResearchDeskError) as missing:
        desk.load_desk_snapshot(tmp_path / "absent")
    assert missing.value.code == "missing"

    desk_dir = tmp_path / "corrupt-desk"
    desk_dir.mkdir()
    (desk_dir / desk.LEDGER_FILENAME).write_bytes(b'{"broken":true}\n')
    with pytest.raises(desk.ResearchDeskError) as corrupt:
        desk.load_desk_snapshot(desk_dir)
    assert corrupt.value.code == "corrupt"

    # Path traversal or invalid id is rejected on detail lookup
    with pytest.raises(KeyError):
        desk.load_desk_package_detail(desk_dir, "../etc/passwd")


def test_record_trial_with_plan_prechecks_ledger_before_mutating_registry(tmp_path: Path) -> None:
    ledger = tmp_path / "trial_ledger.jsonl"
    registry = tmp_path / "plan_registry.jsonl"
    first = record(trial_id="trial-001", plan_sha256="1" * 64)
    trial_ledger.append_trial(ledger, first)

    duplicate = record(trial_id="trial-001", plan_sha256="2" * 64)
    with pytest.raises(trial_ledger.TrialLedgerRefused) as refused:
        desk.record_trial_with_plan(
            ledger_path=ledger,
            registry_path=registry,
            record=duplicate,
            plan_schema_id="oasis.spot-experiment-plan.v1",
        )
    assert refused.value.category == "trial_id_already_recorded"
    assert not registry.exists()


def test_bind_plan_and_record_trial_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "work"
    workspace(root)
    inputs = write_inputs(root)
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()
    registry = desk_dir / desk.REGISTRY_FILENAME
    ledger = desk_dir / desk.LEDGER_FILENAME

    # Bind plan via CLI
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bind",
            "--registry",
            str(registry),
            "--plan",
            str(inputs["plan"]),
            "--trial-id",
            "trial-cli-1",
        ],
    )
    assert bind_cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "bound"
    assert out["execution_eligible"] is False

    # Re-binding the same plan refuses
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bind",
            "--registry",
            str(registry),
            "--plan",
            str(inputs["plan"]),
            "--trial-id",
            "trial-cli-2",
        ],
    )
    assert bind_cli.main() == 2

    # Check-only succeeds
    monkeypatch.setattr(
        sys,
        "argv",
        ["bind", "--registry", str(registry), "--plan", str(inputs["plan"]), "--check-only"],
    )
    assert bind_cli.main() == 0
    assert json.loads(capsys.readouterr().out)["action"] == "checked"

    # Record trial with a fresh registry atomically
    reg2 = desk_dir / "reg2.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record",
            "--ledger",
            str(ledger),
            "--registry",
            str(reg2),
            "--trial-id",
            "trial-cli-1",
            "--plan",
            str(inputs["plan"]),
            "--data",
            str(inputs["data"]),
            "--config",
            str(inputs["config"]),
            "--trial-class",
            "validation",
            "--outcome",
            "completed",
            "--sample-unit",
            "cycles",
            "--sample-denominator",
            "10",
            "--independent-windows",
            "1",
            "--unresolved-samples",
            "0",
            "--correction-method",
            "none",
            "--correction-reason",
            "single fixed test",
        ],
    )
    assert record_cli.main() == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["execution_eligible"] is False
    assert recorded["edge_claim"] == "not_supported"
    assert recorded["registry_sequence"] == 1
    assert recorded["ledger_sequence"] == 1

    # Duplicate trial via CLI refuses cleanly
    assert record_cli.main() == 2


def test_refused_verification_record_marks_package_blocked(tmp_path: Path) -> None:
    root = tmp_path / "work"
    workspace(root)
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()
    pkg = _build_custom(
        root,
        verification=VerificationRecord(
            scope="digests",
            verifier="scripts/verify_research_package.py",
            checks=["digests"],
            verdict="refused",
            reasons=["cost_missing"],
            independence="second_implementation_same_repo",
            independent_time_proof="not_established",
        ),
    )
    _write_package(desk_dir / "packages" / "verdict-refused.json", pkg)
    snap = desk.load_desk_snapshot(desk_dir, raw_root=root, code_root=root)
    assert snap["packages"][0]["status"] == "blocked"
    assert snap["integrity"] == "verified_with_blocked"
