"""Review package: every digest re-derived from the package's own bytes, and the two CLIs.

The fixtures are synthetic and validate the package contract only: nothing here measures a
market, prices anything, claims an edge or permits execution.
"""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import scripts.build_review_package as build_cli
import scripts.verify_research_package as verify_cli
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.research.input_manifest import MANIFEST_SCHEMA, validate_manifest
from oasis_agent.research.review_package import (
    DOCUMENT_FILE_LIMIT,
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    REVIEW_PACKAGE_SCHEMA,
    VERIFICATION_SCHEMA,
    Binding,
    CloseSemantics,
    ReviewPackageRefused,
    VerificationRecord,
    build_review_package,
    code_digest,
    code_identity,
    document_binding,
    package_digest,
    parse_document,
    read_document,
    validate_package,
    verify_review_package,
)

RAW = b'{"block":12}'
RAW_DIGEST = sha256_hex(RAW)
MODULE_PATH = "src/oasis_agent/research/example_module.py"
MODULE = b"value = 1\n"


def manifest_data() -> dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "execution_eligible": False,
        "raw_bytes": [
            {
                "path": f"raw/{RAW_DIGEST}.json",
                "sha256": RAW_DIGEST,
                "byte_length": len(RAW),
                "kind": "chain_evidence",
                "source": "local_fork",
                "retrieved_at": "2026-12-09T00:00:00+00:00",
                "request_sha256": "a" * 64,
                "raw_response_sha256": RAW_DIGEST,
                "interpretation_sha256": None,
                "chain_id": 8453,
                "block_number": 12,
                "block_hash": "0x" + "b" * 64,
            }
        ],
        "decoded": [
            {
                "schema_id": "oasis.pool-snapshot.v1",
                "raw_sha256": RAW_DIGEST,
                "decoder_module": "src/oasis_agent/fastpath/state_sync.py",
                "decoder_sha256": "c" * 64,
                "record_count": 3,
                "unresolved_records": 0,
            }
        ],
        "assumed": {
            "coverage": {"unit": "block", "expected": 10, "observed": 10},
            "gaps": [],
            "reorgs": [],
            "time_uncertainty": {"basis": "block_timestamp", "max_abs_error_ms": 2_000},
            "cl_state": {"status": "exact", "detail": "pool state rebuilt from retained logs"},
            "exact_tick_coverage": {"expected": 4, "exact": 4},
            "source_quorum": {
                "sources": ["local_fork", "public_rpc"],
                "independent_confirmations": 2,
                "required_confirmations": 2,
                "quorum_met": True,
            },
        },
        "unresolved": [],
    }


def documents() -> dict[str, dict[str, Any]]:
    return {
        "plan": {
            "schema": "oasis.spot-experiment-plan.v1",
            "comparator": "fixed_comparator.v1",
            "window": {"start": 1_800_000_000, "end": 1_800_003_600, "label_cutoff": 1_800_007_800},
        },
        "config": {"schema": "oasis.research-config.v1", "declared_fee_bps": 30},
        "data": {"schema": "oasis.research-data.v1", "blocks": 10},
        "results": {
            "schema": "oasis.research-results.v1",
            "counts": {"primary_samples": 4, "unresolved_samples": 1},
        },
    }


def workspace(root: Path) -> None:
    """The retained bytes and the code module, as a package and a verifier see them."""
    (root / "raw").mkdir(parents=True, exist_ok=True)
    (root / "raw" / f"{RAW_DIGEST}.json").write_bytes(RAW)
    (root / MODULE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / MODULE_PATH).write_bytes(MODULE)


def build(root: Path) -> dict[str, Any]:
    """One package assembled from the retained inputs under `root`."""
    docs = documents()
    return build_review_package(
        plan=document_binding(docs["plan"]),
        input_manifest=validate_manifest(manifest_data()),
        code=code_identity({MODULE_PATH: (root / MODULE_PATH).read_bytes()}),
        config=document_binding(docs["config"]),
        data=document_binding(docs["data"]),
        results=document_binding(docs["results"]),
        verification=VerificationRecord(
            scope="every digest of this package",
            verifier="tests/unit/test_research_review_package.py",
            checks=["binding digests", "input manifest digest", "code identity digest"],
            verdict="consistent",
            reasons=[],
            independence=INDEPENDENCE,
            independent_time_proof=INDEPENDENT_TIME_PROOF,
        ),
        close=CloseSemantics(
            status="closed",
            recovery="recompute_from_retained_bytes",
            reason="every input and module byte is retained",
        ),
    )


def write_inputs(root: Path) -> dict[str, Path]:
    """The files the build CLI reads, all under `root`."""
    inputs = root / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, document in documents().items():
        path = inputs / f"{name}.json"
        path.write_bytes(canonical_json(document) + b"\n")
        paths[name] = path
    manifest = inputs / "manifest.json"
    manifest.write_bytes(canonical_json(manifest_data()) + b"\n")
    paths["input_manifest"] = manifest
    module = root / MODULE_PATH
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_bytes(MODULE)
    paths["module"] = module
    return paths


def build_argv(inputs: dict[str, Path], out: Path, **flags: str) -> list[str]:
    argv = [
        "x",
        "--plan",
        str(inputs["plan"]),
        "--input-manifest",
        str(inputs["input_manifest"]),
        "--config",
        str(inputs["config"]),
        "--data",
        str(inputs["data"]),
        "--results",
        str(inputs["results"]),
        "--code",
        f"{MODULE_PATH}={inputs['module']}",
        "--verifier",
        "tests/unit/test_research_review_package.py",
        "--verification-scope",
        "every digest of this package",
        "--check",
        "binding digests",
        "--verdict",
        "consistent",
        "--close-status",
        "closed",
        "--close-recovery",
        "recompute_from_retained_bytes",
        "--close-reason",
        "every input and module byte is retained",
        "--out",
        str(out),
    ]
    for name, value in flags.items():
        argv[argv.index(f"--{name.replace('_', '-')}") + 1] = value
    return argv


def test_a_built_package_binds_every_digest_and_verifies(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    assert package["schema"] == REVIEW_PACKAGE_SCHEMA
    assert package["package_sha256"] == package_digest(package)
    for name in ("plan", "config", "data", "results"):
        binding = package[name]
        assert binding["sha256"] == sha256_hex(canonical_json(binding["document"]))
    assert package["input_manifest_sha256"] == validate_manifest(package["input_manifest"]).digest
    assert package["code_sha256"] == code_digest(code_identity({MODULE_PATH: MODULE}))
    assert verify_review_package(package) == []
    assert validate_package({k: v for k, v in package.items() if k != "package_sha256"})


def test_the_package_never_claims_more_independence_than_exists(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    assert package["independence"] == "second_implementation_same_repo"
    assert package["independent_time_proof"] == "not_established"
    assert package["verification"]["independence"] == "second_implementation_same_repo"
    assert package["verification"]["independent_time_proof"] == "not_established"
    assert package["execution_eligible"] is False


@pytest.mark.parametrize("name", ["plan", "config", "data", "results"])
def test_a_tampered_binding_digest_refuses(tmp_path: Path, name: str) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    package[name] = dict(package[name], sha256="0" * 64)
    assert f"{name}_digest_mismatch" in verify_review_package(package)


def test_a_tampered_document_refuses(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    document = dict(package["plan"]["document"], comparator="another_comparator.v1")
    package["plan"] = dict(package["plan"], document=document)
    reasons = verify_review_package(package)
    assert "plan_digest_mismatch" in reasons
    assert "package_digest_mismatch" in reasons


def test_a_tampered_input_manifest_refuses(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    manifest = json.loads(json.dumps(package["input_manifest"]))
    manifest["assumed"]["source_quorum"]["quorum_met"] = False
    manifest["assumed"]["source_quorum"]["independent_confirmations"] = 1
    package["input_manifest"] = manifest
    reasons = verify_review_package(package)
    assert "input_manifest_digest_mismatch" in reasons
    assert "package_digest_mismatch" in reasons


def test_a_tampered_code_identity_refuses(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    package["code_sha256"] = "0" * 64
    assert "code_identity_digest_mismatch" in verify_review_package(package)


def test_a_tampered_package_digest_refuses(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    package["package_sha256"] = "0" * 64
    assert "package_digest_mismatch" in verify_review_package(package)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("independence", "independent_implementation", "independence_overclaimed"),
        ("independent_time_proof", "established", "independent_time_proof_overclaimed"),
        ("execution_eligible", True, "execution_eligible_not_false"),
        ("schema", "oasis.other.v1", "package_schema_mismatch"),
    ],
)
def test_a_stronger_claim_than_exists_refuses(
    tmp_path: Path, field: str, value: Any, reason: str
) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    package[field] = value
    assert reason in verify_review_package(package)


def test_a_float_in_a_bound_document_refuses(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    document = {"schema": "oasis.research-results.v1", "ratio": 0.5}
    package["results"] = {
        "schema_id": "oasis.research-results.v1",
        "document": document,
        "sha256": sha256_hex(canonical_json(document)),
    }
    reasons = verify_review_package(package)
    assert "results_document_not_canonical_json" in reasons
    assert "document_not_canonical_json" in reasons


def test_a_binding_must_declare_the_documents_own_schema_id() -> None:
    document = {"schema": "oasis.research-config.v1", "declared_fee_bps": 30}
    with pytest.raises(ValidationError) as refused:
        Binding(
            schema_id="oasis.other.v1",
            document=document,
            sha256=sha256_hex(canonical_json(document)),
        )
    assert {error["type"] for error in refused.value.errors()} == {"binding_schema_id_mismatch"}


def test_a_document_without_a_schema_id_refuses() -> None:
    with pytest.raises(ReviewPackageRefused) as refused:
        document_binding({"declared_fee_bps": 30})
    assert refused.value.category == "document_schema_id_missing"


@pytest.mark.parametrize(
    ("verdict", "reasons"),
    [("consistent", ["a reason"]), ("refused", [])],
)
def test_a_verification_record_verdict_and_reasons_must_agree(
    verdict: str, reasons: list[str]
) -> None:
    with pytest.raises(ValidationError) as refused:
        VerificationRecord(
            scope="every digest of this package",
            verifier="tests",
            checks=["binding digests"],
            verdict=verdict,
            reasons=reasons,
            independence=INDEPENDENCE,
            independent_time_proof=INDEPENDENT_TIME_PROOF,
        )
    assert {error["type"] for error in refused.value.errors()} == {
        "verification_verdict_reasons_conflict"
    }


def test_a_closed_package_must_be_recomputable() -> None:
    with pytest.raises(ValidationError) as refused:
        CloseSemantics(
            status="closed", recovery="unresolved_no_recovery", reason="bytes were not retained"
        )
    assert {error["type"] for error in refused.value.errors()} == {"close_status_recovery_conflict"}


def test_a_code_module_path_must_be_relative() -> None:
    with pytest.raises(ReviewPackageRefused) as refused:
        code_identity({"../escape.py": MODULE})
    assert refused.value.category == "code_module_path_not_relative"


def test_verify_rehashes_the_retained_bytes_and_the_code(tmp_path: Path) -> None:
    workspace(tmp_path)
    package = build(tmp_path)
    assert verify_review_package(package, raw_root=tmp_path, code_root=tmp_path) == []
    (tmp_path / "raw" / f"{RAW_DIGEST}.json").write_bytes(RAW + b" ")
    assert "raw_bytes_digest_mismatch" in verify_review_package(package, raw_root=tmp_path)
    (tmp_path / "raw" / f"{RAW_DIGEST}.json").unlink()
    assert "raw_bytes_missing" in verify_review_package(package, raw_root=tmp_path)
    (tmp_path / MODULE_PATH).write_bytes(MODULE + b"value = 2\n")
    assert "code_module_digest_mismatch" in verify_review_package(package, code_root=tmp_path)
    (tmp_path / MODULE_PATH).unlink()
    assert "code_module_missing" in verify_review_package(package, code_root=tmp_path)


def test_verify_refuses_anything_but_one_object() -> None:
    assert verify_review_package([1]) == ["package_not_object"]


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        (b'{"a":1,"a":2}', "document_duplicate_key"),
        (b"{", "document_not_json"),
        (b"[]", "document_not_object"),
        (b"{" + b" " * (DOCUMENT_FILE_LIMIT + 1) + b"}", "document_too_large"),
    ],
)
def test_parse_document_refuses_anything_but_one_strict_object(raw: bytes, category: str) -> None:
    with pytest.raises(ReviewPackageRefused) as refused:
        parse_document(raw)
    assert refused.value.category == category


def test_read_document_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ReviewPackageRefused) as refused:
        read_document(tmp_path / "absent.json")
    assert refused.value.category == "document_unreadable"


def test_the_build_and_verify_clis_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    package_path, record_path = desk / "package.json", tmp_path / "verification.json"
    monkeypatch.setattr(sys, "argv", build_argv(inputs, package_path))
    assert build_cli.main() == 0
    package = json.loads(package_path.read_bytes())
    assert package["execution_eligible"] is False
    assert verify_review_package(package, raw_root=desk, code_root=desk) == []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "x",
            "--package",
            str(package_path),
            "--raw-root",
            str(desk),
            "--code-root",
            str(desk),
            "--out",
            str(record_path),
        ],
    )
    assert verify_cli.main() == 0
    record = json.loads(record_path.read_bytes())
    assert record["schema"] == VERIFICATION_SCHEMA
    assert record["status"] == "verified"
    assert record["reasons"] == []
    assert record["execution_eligible"] is False
    assert record["package_sha256"] == package["package_sha256"]
    assert record["verification_sha256"] == sha256_hex(
        canonical_json({k: v for k, v in record.items() if k != "verification_sha256"})
    )


def test_the_build_cli_refuses_an_output_inside_the_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    monkeypatch.setattr(sys, "argv", build_argv(inputs, desk / "inputs" / "package.json"))
    with pytest.raises(SystemExit) as exit_info:
        build_cli.main()
    assert exit_info.value.code == 2
    assert not (desk / "inputs" / "package.json").exists()


def test_the_build_cli_never_overwrites_an_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    out = tmp_path / "package.json"
    out.write_bytes(b"retained")
    monkeypatch.setattr(sys, "argv", build_argv(inputs, out))
    assert build_cli.main() == 2
    assert out.read_bytes() == b"retained"


def test_an_open_package_is_written_and_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    package_path, record_path = desk / "package.json", tmp_path / "verification.json"
    monkeypatch.setattr(sys, "argv", build_argv(inputs, package_path, close_status="open_prefix"))
    assert build_cli.main() == 3
    assert "blocked" in capsys.readouterr().out
    monkeypatch.setattr(
        sys, "argv", ["x", "--package", str(package_path), "--out", str(record_path)]
    )
    assert verify_cli.main() == 3
    record = json.loads(record_path.read_bytes())
    assert record["status"] == "blocked"
    assert record["reasons"] == []


def test_the_verify_cli_refuses_a_tampered_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    package_path, record_path = desk / "package.json", tmp_path / "verification.json"
    monkeypatch.setattr(sys, "argv", build_argv(inputs, package_path))
    assert build_cli.main() == 0
    package = json.loads(package_path.read_bytes())
    package["results"]["document"]["counts"]["primary_samples"] = 9
    package_path.write_bytes(canonical_json(package) + b"\n")
    monkeypatch.setattr(
        sys, "argv", ["x", "--package", str(package_path), "--out", str(record_path)]
    )
    assert verify_cli.main() == 2
    record = json.loads(record_path.read_bytes())
    assert record["status"] == "refused"
    assert "results_digest_mismatch" in record["reasons"]
    assert record["execution_eligible"] is False
    assert "refused" in capsys.readouterr().out


def test_the_verify_cli_refuses_an_output_inside_the_package_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    package_path = tmp_path / "package.json"
    monkeypatch.setattr(sys, "argv", build_argv(inputs, package_path))
    assert build_cli.main() == 0
    monkeypatch.setattr(
        sys, "argv", ["x", "--package", str(package_path), "--out", str(desk / "record.json")]
    )
    with pytest.raises(SystemExit) as exit_info:
        verify_cli.main()
    assert exit_info.value.code == 2
    assert not (desk / "record.json").exists()
