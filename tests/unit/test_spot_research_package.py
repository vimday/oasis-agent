"""End-to-end Spot pre-registered capture -> Research Desk review package tests.

Exercises the real synthetic Spot shadow run through `spot_research_package`,
`scripts/package_spot_review.py`, `scripts/verify_research_package.py` and the
Research Desk loader, including leaked-window, partial-capture, duplicate-plan and
tampered-hash refusals. Synthetic fixtures only; no market edge claim.
"""

import json
import sys
from pathlib import Path

import pytest

import scripts.package_spot_review as package_cli
import scripts.verify_research_package as verify_cli
from oasis_agent.launch.spot_plan import PlanRefused, binding
from oasis_agent.launch.spot_research_package import build_spot_review_package
from oasis_agent.research import desk, plan_registry, review_package

from .test_spot_capture_replay import rewrite
from .test_spot_capture_termination import fail_capture
from .test_spot_plan import (
    NOW,
    OTHER,
    PLAN,
    Flaky,
    copied,
    edit_start,
    plan_data,
    research_run,
    write_plan,
)

REPO = Path(__file__).resolve().parents[2]


def test_spot_accepted_capture_packages_verifies_and_loads_in_desk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = tmp_path / "run"
    assert research_run(run)["code"] == 0
    capsys.readouterr()
    plan_file = write_plan(tmp_path / "plan.json", plan_data())

    desk_dir = tmp_path / "desk"
    desk_dir.mkdir()
    package_path = desk_dir / desk.PACKAGES_DIRNAME / "spot-synthetic-001.json"
    ledger_path = desk_dir / desk.LEDGER_FILENAME
    registry_path = desk_dir / desk.REGISTRY_FILENAME

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "package_spot_review",
            "--run",
            str(run),
            "--plan",
            str(plan_file),
            "--evidence",
            "synthetic",
            "--trial-id",
            "spot-synthetic-001",
            "--ledger",
            str(ledger_path),
            "--registry",
            str(registry_path),
            "--out",
            str(package_path),
        ],
    )
    assert package_cli.main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "ok"
    assert summary["close_status"] == "closed"
    assert summary["execution_eligible"] is False

    # Independent CLI verifier re-hashes every retained raw file and source module.
    verify_out = tmp_path / "verification.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify",
            "--package",
            str(package_path),
            "--raw-root",
            str(run),
            "--code-root",
            str(REPO),
            "--out",
            str(verify_out),
        ],
    )
    assert verify_cli.main() == 0
    verification = json.loads(verify_out.read_bytes())
    assert verification["status"] == "verified"
    assert verification["reasons"] == []
    assert verification["execution_eligible"] is False

    # Desk snapshot binds the package, registry and ledger together with zero conflicts.
    snap = desk.load_desk_snapshot(desk_dir, raw_root=run, code_root=REPO)
    assert snap["integrity"] == "verified"
    assert snap["trial_ledger"]["trials_total"] == 1
    assert snap["plan_registry"]["bindings_total"] == 1
    assert snap["packages"][0]["binding_status"] == "bound_and_recorded"
    assert snap["packages"][0]["unresolved_count"] >= 1  # executable exit costs visibly unresolved

    # Re-packaging the same plan under a second trial id is refused by the plan registry.
    pkg2 = desk_dir / desk.PACKAGES_DIRNAME / "spot-synthetic-002.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "package_spot_review",
            "--run",
            str(run),
            "--plan",
            str(plan_file),
            "--evidence",
            "synthetic",
            "--trial-id",
            "spot-synthetic-002",
            "--ledger",
            str(ledger_path),
            "--registry",
            str(registry_path),
            "--out",
            str(pkg2),
        ],
    )
    assert package_cli.main() == 2
    assert not pkg2.exists()


def test_partial_spot_capture_produces_open_prefix_blocked_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "partial"
    # Drop archive writes mid-run -> session_incomplete (partial capture).
    fail_capture(monkeypatch, lambda kind, body: kind == "cycle_end" and body["cycle"] == 5)
    assert research_run(run)["code"] == 0
    plan_file = write_plan(tmp_path / "plan.json", plan_data())
    out = tmp_path / "out" / "partial-pkg.json"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "package_spot_review",
            "--run",
            str(run),
            "--plan",
            str(plan_file),
            "--evidence",
            "synthetic",
            "--out",
            str(out),
        ],
    )
    assert package_cli.main() == 3  # blocked
    pkg = review_package.read_document(out)
    assert pkg["close"]["status"] == "open_prefix"
    assert pkg["verification"]["verdict"] == "refused"
    assert "session_incomplete" in pkg["verification"]["reasons"]
    # Internal digests still verify, and the verifier also returns exit 3 (blocked, never 0).
    verify_out = tmp_path / "verify-partial.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify",
            "--package",
            str(out),
            "--raw-root",
            str(run),
            "--code-root",
            str(REPO),
            "--out",
            str(verify_out),
        ],
    )
    assert verify_cli.main() == 3
    assert json.loads(verify_out.read_bytes())["status"] == "blocked"


def test_leaked_window_plan_after_start_and_tampered_raw_bytes_are_caught(tmp_path: Path) -> None:
    run = tmp_path / "run"
    assert research_run(run, cli=Flaky(discovery_fails=frozenset({2})))["code"] == 0

    # 1. Re-windowing with a different plan refuses before any package is built.
    with pytest.raises(PlanRefused) as refused:
        build_spot_review_package(run_dir=run, plan=OTHER, evidence="synthetic", code_root=REPO)
    assert refused.value.category == "plan_mismatch"

    # 2. Plan bound after window start produces a blocked/unresolved package (leaked window).
    leaked_run = copied(run, tmp_path / "leaked")
    rewrite(
        leaked_run,
        edit_start(lambda r: {**r, "wall_ms": (NOW + 601) * 1000, **binding(PLAN)}),
    )
    leaked = build_spot_review_package(
        run_dir=leaked_run, plan=PLAN, evidence="synthetic", code_root=REPO
    )
    assert leaked.blocked is True
    assert leaked.package["close"]["status"] == "unresolved"
    assert "plan_bound_after_window_start" in leaked.acceptance["blocking"]

    # 3. Tampering with one retained raw file after packaging is caught by verify_review_package.
    clean = build_spot_review_package(run_dir=run, plan=PLAN, evidence="synthetic", code_root=REPO)
    tampered_run = copied(run, tmp_path / "tampered")
    first_raw = tampered_run / clean.package["input_manifest"]["raw_bytes"][0]["path"]
    first_raw.write_bytes(first_raw.read_bytes() + b" ")
    reasons = review_package.verify_review_package(
        clean.package, raw_root=tampered_run, code_root=REPO
    )
    assert "raw_bytes_digest_mismatch" in reasons

    # 4. Registry refuses reusing the same plan across another trial directly.
    reg = tmp_path / "reg.jsonl"
    plan_registry.bind_plan(
        reg,
        plan_registry.validate_binding(
            {
                "plan_sha256": clean.package["plan"]["sha256"],
                "plan_schema_id": clean.package["plan"]["schema_id"],
                "trial_id": "t-1",
            }
        ),
    )
    with pytest.raises(plan_registry.PlanRegistryRefused) as dup:
        plan_registry.require_unplanned(reg, clean.package["plan"]["sha256"])
    assert dup.value.category == "plan_already_bound"
