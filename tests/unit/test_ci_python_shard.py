"""Unit and CI structural tests for deterministic zero-gap Python test sharding."""

import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import run_ci_python_shard as shard_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = REPO_ROOT / ".github/workflows/ci.yaml"
SHARD_SCRIPT_PATH = REPO_ROOT / "scripts/run_ci_python_shard.py"
THIS_TEST_PATH = Path(__file__).resolve()
PINNED_SHA_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def _write_file(path: Path, size_bytes: int, body: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if body is not None:
        path.write_text(body, encoding="utf-8")
    else:
        path.write_bytes(b"#" * size_bytes)
    return path


def _load_ci_workflow() -> dict[str, Any]:
    parsed = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def test_is_pytest_test_filename_matches_default_pytest_patterns() -> None:
    assert shard_mod.is_pytest_test_filename("test_alpha.py") is True
    assert shard_mod.is_pytest_test_filename("alpha_test.py") is True
    assert shard_mod.is_pytest_test_filename("test_.py") is True
    assert shard_mod.is_pytest_test_filename("_test.py") is True

    assert shard_mod.is_pytest_test_filename("conftest.py") is False
    assert shard_mod.is_pytest_test_filename("helpers.py") is False
    assert shard_mod.is_pytest_test_filename("__init__.py") is False
    assert shard_mod.is_pytest_test_filename("mytest.py") is False
    assert shard_mod.is_pytest_test_filename("test_alpha.pyc") is False
    assert shard_mod.is_pytest_test_filename("test_alpha.txt") is False


def test_discover_pytest_files_sorted_posix_and_ignores_helpers_and_pycache(
    tmp_path: Path,
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "unit/z_test.py", 10)
    _write_file(tests_root / "unit/test_a.py", 20)
    _write_file(tests_root / "integration/test_b.py", 30)
    _write_file(tests_root / "test_root.py", 40)
    _write_file(tests_root / "unit/helper.py", 50)
    _write_file(tests_root / "conftest.py", 60)
    _write_file(tests_root / "unit/__pycache__/test_cached.py", 70)
    _write_file(tests_root / "unit/test_notes.txt", 80)

    discovered = shard_mod.discover_pytest_files(tests_root)
    rel_paths = [path.relative_to(tests_root.resolve()).as_posix() for path in discovered]
    assert rel_paths == [
        "integration/test_b.py",
        "test_root.py",
        "unit/test_a.py",
        "unit/z_test.py",
    ]


def test_discover_pytest_files_rejects_empty_or_helper_only_directory(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_tests"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="no pytest test files found"):
        shard_mod.discover_pytest_files(empty_dir)

    helper_only = tmp_path / "helper_tests"
    _write_file(helper_only / "helpers.py", 25)
    with pytest.raises(ValueError, match="no pytest test files found"):
        shard_mod.discover_pytest_files(helper_only)


def test_discover_pytest_files_rejects_missing_and_non_directory_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="existing directory"):
        shard_mod.discover_pytest_files(tmp_path / "does_not_exist")

    regular_file = _write_file(tmp_path / "test_single.py", 12)
    with pytest.raises(ValueError, match="existing directory"):
        shard_mod.discover_pytest_files(regular_file)


def test_discover_pytest_files_rejects_symlink_root(tmp_path: Path) -> None:
    real_tests = tmp_path / "real_tests"
    _write_file(real_tests / "test_a.py", 10)
    linked_root = tmp_path / "linked_tests"
    linked_root.symlink_to(real_tests, target_is_directory=True)

    with pytest.raises(ValueError, match="must not be a symlink"):
        shard_mod.discover_pytest_files(linked_root)


def test_discover_pytest_files_rejects_symlink_file_escape_and_internal_symlink(
    tmp_path: Path,
) -> None:
    outside = _write_file(tmp_path / "outside/test_secret.py", 16)
    tests_root = tmp_path / "tests"
    real_file = _write_file(tests_root / "test_ok.py", 16)
    (tests_root / "test_escape.py").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        shard_mod.discover_pytest_files(tests_root)

    (tests_root / "test_escape.py").unlink()
    (tests_root / "test_internal_link.py").symlink_to(real_file)
    with pytest.raises(ValueError, match="symlink"):
        shard_mod.discover_pytest_files(tests_root)


def test_discover_pytest_files_rejects_symlink_directory_escape(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside_dir"
    _write_file(outside_dir / "test_outside.py", 20)
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_ok.py", 20)
    (tests_root / "linked_sub").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink directory refused"):
        shard_mod.discover_pytest_files(tests_root)


@pytest.mark.parametrize(
    ("shard_index", "shard_count"),
    [
        (0, 2),
        (-1, 2),
        (3, 2),
        (1, 0),
        (1, -2),
        (1, 17),
        (1, 100),
    ],
)
def test_validate_shard_selection_rejects_out_of_bounds_values(
    shard_index: int,
    shard_count: int,
) -> None:
    with pytest.raises(ValueError):
        shard_mod.validate_shard_selection(shard_index, shard_count)


def test_validate_shard_selection_rejects_booleans() -> None:
    with pytest.raises(ValueError):
        shard_mod.validate_shard_selection(True, 2)
    with pytest.raises(ValueError):
        shard_mod.validate_shard_selection(1, True)
    with pytest.raises(ValueError):
        shard_mod.validate_shard_count(False)


def test_partition_test_files_rejects_empty_and_duplicate_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="empty test file sequence"):
        shard_mod.partition_test_files([], 2, repo_root=tmp_path)

    file_a = _write_file(tmp_path / "tests/test_a.py", 100)
    with pytest.raises(ValueError, match="duplicate test file"):
        shard_mod.partition_test_files([file_a, file_a], 2, repo_root=tmp_path)

    with pytest.raises(ValueError, match="duplicate test file"):
        shard_mod.partition_test_files(
            [file_a, Path("tests/test_a.py")],
            2,
            repo_root=tmp_path,
        )


def test_partition_test_files_rejects_escape_traversal_and_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = _write_file(tmp_path / "test_outside.py", 42)
    inside = _write_file(repo / "tests/test_inside.py", 42)

    with pytest.raises(ValueError, match="escapes root"):
        shard_mod.partition_test_files([outside], 1, repo_root=repo)

    with pytest.raises(ValueError, match="path traversal refused"):
        shard_mod.partition_test_files([Path("../test_outside.py")], 1, repo_root=repo)

    link_file = repo / "tests/test_link.py"
    link_file.symlink_to(inside)
    with pytest.raises(ValueError, match="symlink"):
        shard_mod.partition_test_files([link_file], 1, repo_root=repo)


def test_lpt_greedy_packing_and_tie_breaking(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    f_100 = _write_file(tests_root / "test_a_100.py", 100)
    f_90 = _write_file(tests_root / "test_b_90.py", 90)
    f_80 = _write_file(tests_root / "test_c_80.py", 80)
    f_70 = _write_file(tests_root / "test_d_70.py", 70)
    f_60_a = _write_file(tests_root / "test_e_60.py", 60)
    f_60_b = _write_file(tests_root / "test_f_60.py", 60)

    # LPT trace for 2 shards:
    # 100 -> shard 0 (100)
    # 90  -> shard 1 (90)
    # 80  -> shard 1 (170)
    # 70  -> shard 0 (170)
    # 60 (test_e_60.py) -> tie at 170, 2 files each -> lowest shard 0 (230)
    # 60 (test_f_60.py) -> shard 1 (230)
    shards = shard_mod.partition_test_files(
        [f_60_b, f_70, f_100, f_80, f_60_a, f_90],
        2,
        repo_root=tmp_path,
    )
    assert shards == (
        (f_100, f_70, f_60_a),
        (f_90, f_80, f_60_b),
    )


def test_partition_zero_byte_files_keeps_every_shard_non_empty(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    files = [_write_file(tests_root / f"test_{idx}.py", 0) for idx in range(4)]

    shards = shard_mod.partition_test_files(files, 2, repo_root=tmp_path)
    assert [len(shard) for shard in shards] == [2, 2]
    assert set(shards[0]).isdisjoint(set(shards[1]))
    assert set(shards[0]) | set(shards[1]) == set(files)


def test_partition_fewer_files_than_shards_preserves_exact_disjoint_union(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    file_a = _write_file(tests_root / "test_a.py", 50)
    file_b = _write_file(tests_root / "test_b.py", 30)

    shards = shard_mod.partition_test_files([file_a, file_b], 4, repo_root=tmp_path)
    assert len(shards) == 4
    assert shards == ((file_a,), (file_b,), (), ())
    assert sum(len(shard) for shard in shards) == 2
    assert set().union(*shards) == {file_a, file_b}


def test_partition_accepts_relative_paths_and_preserves_input_union(tmp_path: Path) -> None:
    _write_file(tmp_path / "tests/test_a.py", 120)
    _write_file(tmp_path / "tests/test_b.py", 80)
    _write_file(tmp_path / "tests/test_c.py", 40)
    rel_files = [
        Path("tests/test_a.py"),
        Path("tests/test_b.py"),
        Path("tests/test_c.py"),
    ]

    shards = shard_mod.partition_test_files(rel_files, 2, repo_root=tmp_path)
    assert set().union(*shards) == set(rel_files)
    assert set(shards[0]).isdisjoint(set(shards[1]))


def test_partition_determinism_and_sha256_sensitivity(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    files = [_write_file(tests_root / f"test_{idx:02d}.py", (idx + 1) * 37) for idx in range(10)]

    shards_a = shard_mod.partition_test_files(files, 3, repo_root=tmp_path)
    shards_b = shard_mod.partition_test_files(list(reversed(files)), 3, repo_root=tmp_path)
    assert shards_a == shards_b

    sha_a = shard_mod.compute_partition_sha256(shards_a, repo_root=tmp_path)
    sha_b = shard_mod.compute_partition_sha256(shards_b, repo_root=tmp_path)
    assert sha_a == sha_b
    assert re.fullmatch(r"[0-9a-f]{64}", sha_a) is not None

    # Mutating one file size changes the partition hash.
    _write_file(files[0], 999)
    shards_c = shard_mod.partition_test_files(files, 3, repo_root=tmp_path)
    sha_c = shard_mod.compute_partition_sha256(shards_c, repo_root=tmp_path)
    assert sha_c != sha_a


def test_build_shard_summary_uses_exact_integers_and_consistent_hash(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    files = [_write_file(tests_root / f"test_{idx}.py", 100 + idx * 25) for idx in range(6)]
    shards = shard_mod.partition_test_files(files, 3, repo_root=tmp_path)

    summaries = [
        shard_mod.build_shard_summary(shards, shard_index=idx, repo_root=tmp_path)
        for idx in range(1, 4)
    ]
    hashes = {summary.partition_sha256 for summary in summaries}
    assert len(hashes) == 1
    assert sum(summary.shard_file_count for summary in summaries) == 6
    assert (
        sum(summary.shard_weight_bytes for summary in summaries) == summaries[0].total_weight_bytes
    )

    for summary in summaries:
        payload = summary.to_dict()
        assert set(payload) == {
            "partition_sha256",
            "shard_count",
            "shard_file_count",
            "shard_index",
            "shard_weight_bytes",
            "total_file_count",
            "total_weight_bytes",
        }
        for key in (
            "shard_count",
            "shard_file_count",
            "shard_index",
            "shard_weight_bytes",
            "total_file_count",
            "total_weight_bytes",
        ):
            assert type(payload[key]) is int


@pytest.mark.parametrize("shard_count", [1, 2, 3, 4])
def test_real_repo_discovery_parity_and_exact_partition(shard_count: int) -> None:
    tests_root = REPO_ROOT / "tests"
    expected_files = tuple(
        sorted(
            (
                path.resolve()
                for path in tests_root.rglob("*.py")
                if "__pycache__" not in path.parts
                and (path.name.startswith("test_") or path.name.endswith("_test.py"))
            ),
            key=lambda p: p.relative_to(tests_root.resolve()).as_posix(),
        )
    )
    assert len(expected_files) >= 500

    discovered = shard_mod.discover_pytest_files(tests_root)
    assert discovered == expected_files

    shards = shard_mod.partition_test_files(discovered, shard_count, repo_root=REPO_ROOT)
    assert len(shards) == shard_count
    assert all(len(shard) > 0 for shard in shards)
    assert sum(len(shard) for shard in shards) == len(expected_files)

    seen: set[Path] = set()
    for shard in shards:
        shard_set = set(shard)
        assert len(shard_set) == len(shard)
        assert seen.isdisjoint(shard_set)
        seen.update(shard_set)
    assert seen == set(expected_files)

    summaries = [
        shard_mod.build_shard_summary(shards, shard_index=idx, repo_root=REPO_ROOT)
        for idx in range(1, shard_count + 1)
    ]
    assert len({summary.partition_sha256 for summary in summaries}) == 1
    assert (
        sum(summary.shard_weight_bytes for summary in summaries) == summaries[0].total_weight_bytes
    )


def test_real_repo_dual_shard_balance_within_one_percent() -> None:
    discovered = shard_mod.discover_pytest_files(REPO_ROOT / "tests")
    shards = shard_mod.partition_test_files(discovered, 2, repo_root=REPO_ROOT)
    s1 = shard_mod.build_shard_summary(shards, shard_index=1, repo_root=REPO_ROOT)
    s2 = shard_mod.build_shard_summary(shards, shard_index=2, repo_root=REPO_ROOT)

    weight_gap = abs(s1.shard_weight_bytes - s2.shard_weight_bytes)
    # Exact integer tolerance check: byte imbalance strictly < 1% of total byte weight.
    assert weight_gap * 100 < s1.total_weight_bytes
    assert s1.partition_sha256 == s2.partition_sha256
    assert s1.shard_file_count + s2.shard_file_count == len(discovered)


def test_cli_dry_run_prints_json_and_skips_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_one.py", 120)
    _write_file(tests_root / "test_two.py", 110)

    def _forbidden_run(command: Any, *, cwd: Path | None = None) -> int:
        raise AssertionError(f"pytest must not run during --dry-run: {command} (cwd={cwd})")

    monkeypatch.setattr(shard_mod, "run_pytest_command", _forbidden_run)
    rc = shard_mod.main(
        [
            "--shard-index",
            "2",
            "--shard-count",
            "2",
            "--tests-root",
            str(tests_root),
            "--dry-run",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["shard_index"] == 2
    assert payload["shard_count"] == 2
    assert payload["shard_file_count"] == 1
    assert payload["total_file_count"] == 2
    assert payload["shard_weight_bytes"] == 110
    assert payload["total_weight_bytes"] == 230
    assert re.fullmatch(r"[0-9a-f]{64}", payload["partition_sha256"]) is not None


def test_cli_verify_all_shards_exits_zero_and_reports_every_shard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_1.py", 300)
    _write_file(tests_root / "test_2.py", 200)
    _write_file(tests_root / "test_3.py", 100)

    def _forbidden_run(command: Any, *, cwd: Path | None = None) -> int:
        raise AssertionError(f"pytest must not run during --verify-all-shards: {command}")

    monkeypatch.setattr(shard_mod, "run_pytest_command", _forbidden_run)
    rc = shard_mod.main(
        [
            "--shard-index",
            "1",
            "--shard-count",
            "3",
            "--tests-root",
            str(tests_root),
            "--verify-all-shards",
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out.strip())
    assert report["verified_all_shards"] is True
    assert report["total_file_count"] == 3
    assert report["total_weight_bytes"] == 600
    assert len(report["shards"]) == 3
    assert sum(item["shard_file_count"] for item in report["shards"]) == 3
    assert sum(item["shard_weight_bytes"] for item in report["shards"]) == 600


@pytest.mark.parametrize("expected_rc", [0, 1, 5])
def test_cli_executes_pytest_with_extra_args_and_propagates_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expected_rc: int,
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_alpha.py", 400)
    _write_file(tests_root / "test_beta.py", 300)
    _write_file(tests_root / "test_gamma.py", 100)

    recorded: dict[str, Any] = {}

    def _fake_run(command: tuple[str, ...], *, cwd: Path | None = None) -> int:
        recorded["command"] = command
        recorded["cwd"] = cwd
        return expected_rc

    monkeypatch.setattr(shard_mod, "run_pytest_command", _fake_run)
    rc = shard_mod.main(
        [
            "--shard-index",
            "2",
            "--shard-count",
            "2",
            "--tests-root",
            str(tests_root),
            "--",
            "-q",
            "-k",
            "beta",
        ]
    )
    assert rc == expected_rc
    assert recorded["cwd"] == tmp_path.resolve()
    # 400 -> shard 1; 300 -> shard 2; 100 -> shard 2 (sorted: beta, gamma)
    assert recorded["command"] == (
        sys.executable,
        "-m",
        "pytest",
        "tests/test_beta.py",
        "tests/test_gamma.py",
        "-q",
        "-k",
        "beta",
    )
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["shard_index"] == 2
    assert summary["shard_file_count"] == 2


def test_cli_real_pytest_execution_propagates_pass_and_fail_exit_codes(tmp_path: Path) -> None:
    tests_root = tmp_path / "tests"
    # Make test_pass larger so LPT places test_pass in shard 1 and test_fail in shard 2.
    _write_file(
        tests_root / "test_pass.py",
        0,
        body="# padding " + ("x" * 120) + "\ndef test_ok() -> None:\n    assert 1 + 1 == 2\n",
    )
    _write_file(
        tests_root / "test_fail.py",
        0,
        body="def test_broken() -> None:\n    assert 1 == 2\n",
    )

    rc_pass = shard_mod.main(
        [
            "--shard-index",
            "1",
            "--shard-count",
            "2",
            "--tests-root",
            str(tests_root),
            "--",
            "-q",
        ]
    )
    rc_fail = shard_mod.main(
        [
            "--shard-index",
            "2",
            "--shard-count",
            "2",
            "--tests-root",
            str(tests_root),
            "--",
            "-q",
        ]
    )
    assert rc_pass == 0
    assert rc_fail == 1


def test_cli_rejects_invalid_shard_bounds_empty_dir_and_symlink_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_ok.py", 32)

    for bad_args in (
        ["--shard-index", "0", "--shard-count", "2", "--tests-root", str(tests_root)],
        ["--shard-index", "-1", "--shard-count", "2", "--tests-root", str(tests_root)],
        ["--shard-index", "3", "--shard-count", "2", "--tests-root", str(tests_root)],
        ["--shard-index", "1", "--shard-count", "0", "--tests-root", str(tests_root)],
        ["--shard-index", "1", "--shard-count", "17", "--tests-root", str(tests_root)],
    ):
        rc = shard_mod.main(bad_args)
        assert rc == 2
        assert "ci-python-shard error:" in capsys.readouterr().err

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert (
        shard_mod.main(["--shard-index", "1", "--shard-count", "2", "--tests-root", str(empty_dir)])
        == 2
    )
    assert "no pytest test files found" in capsys.readouterr().err

    symlink_root = tmp_path / "tests_symlink"
    symlink_root.symlink_to(tests_root, target_is_directory=True)
    assert (
        shard_mod.main(
            ["--shard-index", "1", "--shard-count", "2", "--tests-root", str(symlink_root)]
        )
        == 2
    )
    assert "symlink" in capsys.readouterr().err


def test_cli_empty_shard_skips_bare_pytest_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tests_root = tmp_path / "tests"
    _write_file(tests_root / "test_only.py", 64)

    def _forbidden_run(command: Any, *, cwd: Path | None = None) -> int:
        raise AssertionError(f"bare pytest must never run for an empty shard: {command}")

    monkeypatch.setattr(shard_mod, "run_pytest_command", _forbidden_run)
    rc = shard_mod.main(
        [
            "--shard-index",
            "2",
            "--shard-count",
            "2",
            "--tests-root",
            str(tests_root),
        ]
    )
    assert rc == 0


def test_command_builder_and_runner_reject_malformed_vectors(tmp_path: Path) -> None:
    valid_file = _write_file(tmp_path / "tests/test_a.py", 16)
    with pytest.raises(ValueError, match="empty shard"):
        shard_mod.build_pytest_command([], repo_root=tmp_path)
    with pytest.raises(ValueError, match="invalid extra pytest argument"):
        shard_mod.build_pytest_command([valid_file], repo_root=tmp_path, extra_args=["bad\0arg"])
    with pytest.raises(ValueError, match="pytest command must include"):
        shard_mod.run_pytest_command([sys.executable, "-m", "pytest"])
    with pytest.raises(ValueError, match="command must invoke `-m pytest`"):
        shard_mod.run_pytest_command([sys.executable, "-c", "print(1)", "arg"])
    with pytest.raises(ValueError, match="invalid argument"):
        shard_mod.run_pytest_command([sys.executable, "-m", "pytest", "tests/test_a.py\0"])


def test_ci_workflow_valid_yaml_permissions_pins_and_checkout_hardening() -> None:
    workflow = _load_ci_workflow()
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is True

    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    for job_name, job in jobs.items():
        steps = job["steps"]
        checkout_steps = [
            step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        assert checkout_steps, f"job {job_name} missing actions/checkout"
        for step in checkout_steps:
            assert step.get("with", {}).get("persist-credentials") is False
        for step in steps:
            uses = step.get("uses")
            if uses is not None:
                assert PINNED_SHA_RE.fullmatch(uses) is not None, (
                    f"job {job_name} action reference must be pinned to 40-char SHA: {uses}"
                )


def test_ci_workflow_python_static_job_covers_static_frontend_security_and_shard_verify() -> None:
    workflow = _load_ci_workflow()
    job = workflow["jobs"]["python-static"]
    assert job["name"] == "Python static, frontend & security"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 15

    steps = job["steps"]
    run_blocks = "\n".join(str(step.get("run", "")) for step in steps)
    assert "uv==0.13.9" in run_blocks
    assert "make install" in run_blocks
    assert "-m compileall -q src tests scripts" in run_blocks
    assert "-m ruff check src tests scripts" in run_blocks
    assert "-m ruff format --check src tests scripts" in run_blocks
    assert "-m mypy --explicit-package-bases src scripts/check_*.py" in run_blocks
    assert "make frontend-check" in run_blocks
    assert "make security-check" in run_blocks
    assert (
        ".venv/bin/python -m scripts.run_ci_python_shard "
        "--shard-index 1 --shard-count 2 --verify-all-shards"
    ) in run_blocks

    python_setup = [step for step in steps if "setup-python@" in str(step.get("uses", ""))]
    node_setup = [step for step in steps if "setup-node@" in str(step.get("uses", ""))]
    assert len(python_setup) == 1
    assert python_setup[0]["with"]["python-version"] == "3.15"
    assert len(node_setup) == 1
    assert node_setup[0]["with"]["node-version"] == "26.13.1"


def test_ci_workflow_python_matrix_job_covers_both_shards_and_parity_builds() -> None:
    workflow = _load_ci_workflow()
    job = workflow["jobs"]["python"]
    assert job["name"] == "Python safety and accounting (shard ${{ matrix.shard }}/2)"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 30
    assert job["strategy"] == {
        "fail-fast": False,
        "matrix": {"shard": [1, 2]},
    }

    steps = job["steps"]
    run_blocks = "\n".join(str(step.get("run", "")) for step in steps)
    assert "uv==0.13.9" in run_blocks
    assert "make install" in run_blocks
    assert "cargo build --locked --manifest-path crates/Cargo.toml --release" in run_blocks
    assert "make contract-install" in run_blocks
    assert "cd contracts && forge build" in run_blocks
    assert (
        ".venv/bin/python -m scripts.run_ci_python_shard "
        "--shard-index ${{ matrix.shard }} --shard-count 2"
    ) in run_blocks

    foundry_steps = [step for step in steps if "foundry-toolchain@" in str(step.get("uses", ""))]
    assert len(foundry_steps) == 1
    assert foundry_steps[0]["with"]["version"] == "v1.10.0"


def test_ci_workflow_preserves_rust_profit_deployment_and_contracts_jobs() -> None:
    workflow = _load_ci_workflow()
    jobs = workflow["jobs"]
    assert set(jobs) == {"python-static", "python", "rust", "profit-deployment", "contracts"}

    assert jobs["rust"]["name"] == "Rust fastpath kernel"
    assert jobs["rust"]["timeout-minutes"] == 10
    rust_runs = "\n".join(str(step.get("run", "")) for step in jobs["rust"]["steps"])
    assert "make rust-check" in rust_runs

    assert jobs["profit-deployment"]["name"] == "Profit-engine deployment confinement"
    assert jobs["profit-deployment"]["timeout-minutes"] == 20
    profit_runs = "\n".join(str(step.get("run", "")) for step in jobs["profit-deployment"]["steps"])
    assert "make profit-deployment-check" in profit_runs
    assert "docker build -f deploy/profit-engine/Dockerfile -t oasis-profit-engine:ci ." in (
        profit_runs
    )

    assert jobs["contracts"]["name"] == "Solidity hook"
    assert jobs["contracts"]["timeout-minutes"] == 20
    contract_runs = "\n".join(str(step.get("run", "")) for step in jobs["contracts"]["steps"])
    assert "make contract-check" in contract_runs
    assert "make contract-security-check" in contract_runs
    assert "OASIS_REQUIRE_FOUNDRY_ARTIFACTS=1" in contract_runs


def test_shard_script_ast_pure_stdlib_zero_asserts_zero_floats_zero_future_imports() -> None:
    banned_module = "__" + "future__"
    for path in (SHARD_SCRIPT_PATH, THIS_TEST_PATH):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        future_nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == banned_module
        ]
        assert not future_nodes, f"banned future import found in {path}"

    script_tree = ast.parse(SHARD_SCRIPT_PATH.read_text(encoding="utf-8"))
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(script_tree))
    assert not any(
        isinstance(node, ast.Constant) and isinstance(node.value, float)
        for node in ast.walk(script_tree)
    )
    assert not any(
        isinstance(node, ast.Name) and node.id == "float" for node in ast.walk(script_tree)
    )
    weight_functions = {
        "partition_test_files",
        "_canonical_shard_records",
        "compute_partition_sha256",
        "build_shard_summary",
        "verify_all_shards",
    }
    found_weight_functions: set[str] = set()
    for node in script_tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in weight_functions:
            found_weight_functions.add(node.name)
            assert not any(isinstance(child, ast.Div) for child in ast.walk(node)), (
                f"floating-point division forbidden in {node.name}"
            )
    assert found_weight_functions == weight_functions

    imported_roots: set[str] = set()
    for node in ast.walk(script_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots <= sys.stdlib_module_names
    assert "subprocess" not in imported_roots
