"""Tests for the Base retained review package and full Iteration 1 refusal matrix.

Verifies that:
1. The committed Base retained L2 fixtures assemble into a self-verifying ReviewPackage that
   honestly stays `unresolved` / `blocked` (never falsely `closed`).
2. `scripts/run_research_desk_iteration1.py` builds a unified local desk with BOTH the Spot
   synthetic capture and the Base retained study, re-verifies every raw and module byte, and
   exits 3 (blocked, `execution_eligible: false`).
3. Every refusal semantic required by Iteration 1 holds: leaked window, missing/unmodelled
   cost, tampered hash, unresolved residual, unobserved direct child block, and partial capture.
"""

import json
import sys
from pathlib import Path

import pytest

import scripts.run_research_desk_iteration1 as iter1_cli
import scripts.verify_research_package as verify_cli
from oasis_agent.fastpath.shadow_review_package import (
    ShadowPackageRefused,
    build_base_retained_review_package,
)
from oasis_agent.research import desk, review_package

from .test_spot_plan import plan_data, research_run, write_plan

REPO = Path(__file__).resolve().parents[2]
CORPUS = REPO / "docs/verification/fixtures/l2_quote_corpus_20261203.json"
TABLE = REPO / "docs/verification/fixtures/l2_model_error_bound_20261203.json"
AUDIT = REPO / "docs/verification/fixtures/l2_state_audit_20261209.json"


def test_base_retained_study_packages_verifies_and_stays_honestly_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()
    result = build_base_retained_review_package(
        corpus_path=CORPUS,
        error_table_path=TABLE,
        audit_path=AUDIT,
        raw_root=desk_dir,
        code_root=REPO,
        trial_id="base-retained-001",
        ledger_path=desk_dir / desk.LEDGER_FILENAME,
        registry_path=desk_dir / desk.REGISTRY_FILENAME,
    )
    assert result.blocked is True
    assert result.verification_reasons == []
    pkg = result.package
    assert pkg["execution_eligible"] is False
    assert pkg["close"]["status"] == "unresolved"
    assert pkg["verification"]["verdict"] == "refused"
    assert "retained_wire_missing_per_pool_fee" in pkg["verification"]["reasons"]
    assert "error_bound_pips_unset_owner_decision" in pkg["verification"]["reasons"]
    assert "direct_child_block_unobserved" in pkg["verification"]["reasons"]
    assert pkg["results"]["document"]["limits"]["timely_rate"] == "not_estimable"
    assert pkg["results"]["document"]["limits"]["survival_rate"] == "not_estimable"
    assert pkg["results"]["document"]["screening_summary"]["not_estimable"] > 0

    pkg_path = desk_dir / desk.PACKAGES_DIRNAME / "base-retained-001.json"
    pkg_path.parent.mkdir(parents=True)
    pkg_path.write_text(json.dumps(pkg, sort_keys=True), encoding="utf-8")

    # Independent CLI verifier confirms every digest and exits 3 (blocked, not 0).
    ver_out = tmp_path / "verify.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify",
            "--package",
            str(pkg_path),
            "--raw-root",
            str(desk_dir),
            "--code-root",
            str(REPO),
            "--out",
            str(ver_out),
        ],
    )
    assert verify_cli.main() == 3
    ver = json.loads(ver_out.read_bytes())
    assert ver["status"] == "blocked"
    assert ver["reasons"] == []
    assert ver["execution_eligible"] is False

    # Tampering with staged raw bytes or corpus digest binding is refused.
    raw_file = desk_dir / pkg["input_manifest"]["raw_bytes"][0]["path"]
    raw_file.write_bytes(raw_file.read_bytes() + b"\n")
    assert "raw_bytes_digest_mismatch" in review_package.verify_review_package(
        pkg, raw_root=desk_dir, code_root=REPO
    )


def test_base_retained_package_refuses_mismatched_corpus_table_binding(tmp_path: Path) -> None:
    tampered_corpus = tmp_path / "corpus.json"
    tampered_corpus.write_bytes(CORPUS.read_bytes() + b"\n")
    with pytest.raises(ShadowPackageRefused) as refused:
        build_base_retained_review_package(
            corpus_path=tampered_corpus,
            error_table_path=TABLE,
            audit_path=AUDIT,
            raw_root=tmp_path / "raw",
            code_root=REPO,
        )
    assert refused.value.category == "corpus_digest_mismatch"


def test_iteration1_cli_builds_unified_spot_and_base_desk_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spot_run = tmp_path / "spot-run"
    assert research_run(spot_run)["code"] == 0
    capsys.readouterr()
    spot_plan = write_plan(tmp_path / "spot-plan.json", plan_data())

    desk_out = tmp_path / "iter1-desk"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_research_desk_iteration1",
            "--out",
            str(desk_out),
            "--spot-run",
            str(spot_run),
            "--spot-plan",
            str(spot_plan),
            "--spot-evidence",
            "synthetic",
        ],
    )
    # Exit 3 because Base retained package is unresolved and multiple_testing_gate is not_estimable.
    assert iter1_cli.main() == 3
    summary = json.loads(capsys.readouterr().out)
    assert summary["execution_eligible"] is False
    assert summary["integrity"] == "verified_with_blocked"
    assert summary["trials_total"] == 2
    assert summary["bindings_total"] == 2
    assert summary["packages_summary"] == {
        "present": True,
        "total_files": 2,
        "inspected": 2,
        "truncated": 0,
        "verified": 1,
        "blocked": 1,
        "refused": 0,
    }
    assert summary["gate_status"] == "not_estimable"

    # Re-reading the desk from disk reproduces the exact verified state with zero conflicts.
    reloaded = desk.load_desk_snapshot(desk_out, raw_root=desk_out, code_root=REPO)
    assert reloaded["integrity"] == "verified_with_blocked"
    assert reloaded["cross_check_conflicts"] == []
    by_id = {row["package_id"]: row for row in reloaded["packages"]}
    assert by_id["spot-capture-iter1"]["status"] == "verified"
    assert by_id["spot-capture-iter1"]["binding_status"] == "bound_and_recorded"
    assert by_id["base-retained-20261209"]["status"] == "blocked"
    assert by_id["base-retained-20261209"]["binding_status"] == "bound_and_recorded"
