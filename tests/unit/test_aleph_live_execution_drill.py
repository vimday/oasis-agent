"""Unit tests for scripts/run_aleph_live_execution_drill.py."""

import dataclasses
import json
import os
import stat
from pathlib import Path

import pytest
from eth_account import Account

from oasis_agent.live.atomic_authority import AtomicExecutionPolicy
from scripts.run_aleph_live_execution_drill import (
    TwoZoneAccounts,
    build_arg_parser,
    check_batch_executor_policy_support,
    generate_two_zone_accounts,
    load_compiled_artifact,
    resolve_anvil_backend,
    run_live_execution_drill,
    write_private_key_file,
)


def _has_batch_policy_fields() -> bool:
    names = {f.name for f in dataclasses.fields(AtomicExecutionPolicy)}
    return {"batch_executor_address", "batch_executor_code_hash"}.issubset(names)


def test_cli_parser_defaults_and_validation() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "reports/drill.json"])
    assert args.out == Path("reports/drill.json")
    assert args.anvil_backend == "auto"
    assert args.docker_image == "ghcr.io/foundry-rs/foundry:latest"
    assert args.artifacts_dir == Path("contracts/out")
    assert args.fork_url is None
    assert args.chain_id == 8453

    explicit = parser.parse_args(
        [
            "--out",
            "/tmp/out.json",
            "--anvil-backend",
            "docker",
            "--docker-image",
            "custom/foundry:1",
            "--artifacts-dir",
            "/tmp/out",
            "--fork-url",
            "https://example.invalid/rpc",
            "--chain-id",
            "84532",
        ]
    )
    assert explicit.anvil_backend == "docker"
    assert explicit.docker_image == "custom/foundry:1"
    assert explicit.artifacts_dir == Path("/tmp/out")
    assert explicit.fork_url == "https://example.invalid/rpc"
    assert explicit.chain_id == 84532

    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "reports/drill.json", "--anvil-backend", "invalid"])


def test_resolve_anvil_backend_auto_and_explicit() -> None:
    assert (
        resolve_anvil_backend(
            "auto", which_fn=lambda name: f"/bin/{name}" if name in ("anvil", "docker") else None
        )
        == "native"
    )
    assert (
        resolve_anvil_backend(
            "auto", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
        == "docker"
    )
    assert (
        resolve_anvil_backend(
            "docker", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
        == "docker"
    )
    with pytest.raises(RuntimeError, match="neither `anvil` nor `docker`"):
        resolve_anvil_backend("auto", which_fn=lambda _name: None)
    with pytest.raises(RuntimeError, match="native"):
        resolve_anvil_backend(
            "native", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
    with pytest.raises(RuntimeError, match="docker"):
        resolve_anvil_backend(
            "docker", which_fn=lambda name: "/bin/anvil" if name == "anvil" else None
        )
    with pytest.raises(ValueError, match="unsupported anvil backend"):
        resolve_anvil_backend("podman", which_fn=lambda _name: None)


def test_load_compiled_artifact_valid_missing_and_malformed(tmp_path: Path) -> None:
    rel = "OasisBatchCycleExecutor.sol/OasisBatchCycleExecutor.json"
    artifact_file = tmp_path / rel
    artifact_file.parent.mkdir(parents=True)
    artifact_file.write_text(
        json.dumps(
            {"abi": [{"type": "constructor", "inputs": []}], "bytecode": {"object": "0x6000"}}
        ),
        encoding="utf-8",
    )
    abi, bytecode = load_compiled_artifact(tmp_path, rel)
    assert len(abi) == 1
    assert bytecode == "0x6000"

    with pytest.raises(FileNotFoundError, match="forge build"):
        load_compiled_artifact(tmp_path, "Missing.sol/Missing.json")

    bad_file = tmp_path / "Bad.sol" / "Bad.json"
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text(
        json.dumps({"abi": "not-a-list", "bytecode": {"object": "6000"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="malformed artifact"):
        load_compiled_artifact(tmp_path, "Bad.sol/Bad.json")


def test_two_zone_accounts_enforces_strict_separation() -> None:
    accounts = generate_two_zone_accounts()
    addrs = {
        acct.address.lower()
        for acct in (
            accounts.admin,
            accounts.operator,
            accounts.guardian,
            accounts.treasury,
            accounts.revenue_sink,
        )
    }
    assert len(addrs) == 5

    dup = Account.create()
    with pytest.raises(ValueError, match="strictly distinct"):
        TwoZoneAccounts(
            admin=dup,
            operator=dup,
            guardian=Account.create(),
            treasury=Account.create(),
            revenue_sink=Account.create(),
        )


def test_write_private_key_file_enforces_0700_and_0600(tmp_path: Path) -> None:
    insecure_dir = tmp_path / "insecure"
    insecure_dir.mkdir(mode=0o755)
    os.chmod(insecure_dir, 0o755)
    ephemeral = Account.create()
    with pytest.raises(ValueError, match="mode 0700"):
        write_private_key_file(insecure_dir, ephemeral.key.hex())

    secure_dir = tmp_path / "secure"
    secure_dir.mkdir(mode=0o700)
    os.chmod(secure_dir, 0o700)
    key_path = write_private_key_file(secure_dir, ephemeral.key.hex())
    info = key_path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    content = key_path.read_text(encoding="ascii")
    assert len(content) == 64
    assert not content.startswith("0x")

    with pytest.raises(ValueError, match="32 bytes"):
        write_private_key_file(secure_dir, "abcd")


def test_check_batch_executor_policy_support_matches_branch_state() -> None:
    if _has_batch_policy_fields():
        check_batch_executor_policy_support()
    else:
        with pytest.raises(RuntimeError, match="batch_executor_address"):
            check_batch_executor_policy_support()


@pytest.mark.skipif(
    not _has_batch_policy_fields(),
    reason="requires batch_executor_* fields in AtomicExecutionPolicy",
)
def test_full_live_execution_drill_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts_dir = Path("contracts/out")
    if not (artifacts_dir / "OasisBatchCycleExecutor.sol/OasisBatchCycleExecutor.json").is_file():
        pytest.skip("contracts/out artifacts not built")
    # Module startup must not import a same-named package from the operator's cwd.
    shadow = tmp_path / "scripts"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise RuntimeError('foreign package loaded')")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    out_file = tmp_path / "drill_report.json"
    report = run_live_execution_drill(out_path=out_file, artifacts_dir=artifacts_dir)
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["total_native_residual_wei"] == "0"
    assert report["tx1_megapack_success"]["outcome"] == "success"
    assert report["tx2_early_abort_guard"]["outcome"] == "early_abort_probe"
    assert report["tx2_early_abort_guard"]["gas_under_65k"] is True
    assert report["sigkill_restart_check"]["state_persisted"] is True
    assert report["sigkill_restart_check"]["replay_refused"] is True
    assert out_file.is_file()
