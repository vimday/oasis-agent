"""Exercise the real CLI transport with offline executables that only echo argv."""

from pathlib import Path
from typing import Any

import pytest

from oasis_agent import commands
from oasis_agent.launch import cli_policy, gmgn_source, onchainos_source
from oasis_agent.launch.spot_capture import ReplayRefused, code_identity, replay_session
from oasis_agent.launch.spot_executor import balance_argv
from oasis_agent.models.common import sha256_hex
from scripts.capture_token_research import cli

from .test_spot_agent import TOKEN, FakeCli
from .test_spot_capture_replay import archive_records, capture_run, rewrite


def _echo_tool(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    path.chmod(0o700)
    return path


def test_spot_runner_accepts_each_providers_actual_read_requests(tmp_path: Path) -> None:
    gmgn = onchainos_source.run_cli(_echo_tool(tmp_path, "gmgn-cli"), interpreter_dir=tmp_path)
    okx = onchainos_source.run_cli(_echo_tool(tmp_path, "onchainos"))
    for request in (
        gmgn_source.build_argv("token", "info", 8453, address=TOKEN),
        gmgn_source.build_argv("market", "trending", 8453),
    ):
        assert gmgn(request).decode().splitlines() == list(request)
        with pytest.raises(onchainos_source.SourceFailure, match="command_not_read_only"):
            okx(request)
    for request in (
        onchainos_source.build_argv("token", "price-info", 8453, address=TOKEN),
        ("wallet", "addresses", "--chain", "base"),
        balance_argv(onchainos_source.BASE_USDC),
        ("wallet", "balance", "--chain", "base", "--force"),
    ):
        assert okx(request).decode().splitlines() == list(request)
        with pytest.raises(onchainos_source.SourceFailure, match="command_not_read_only"):
            gmgn(request)
    with pytest.raises(onchainos_source.SourceFailure, match="command_not_read_only"):
        onchainos_source.build_argv("wallet", "balance", 8453)


def test_research_runner_accepts_both_supported_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _echo_tool(tmp_path, "gmgn-cli")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli(["--version"]) == b"--version\n"
    assert cli(["config", "--check"]) == b"config\n--check\n"
    for chain in ("base", "robinhood"):
        for query in (
            ["market", "trending", "--interval", "5m", "--limit", "25"],
            ["token", "info", "--address", TOKEN],
            ["token", "pool", "--address", TOKEN],
            ["token", "security", "--address", TOKEN],
            ["token", "holders", "--address", TOKEN, "--limit", "20"],
        ):
            args = [*query, "--chain", chain, "--raw"]
            assert cli(args).decode().splitlines() == args


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("onchainos", ("wallet", "send")),
        ("onchainos", ("wallet", "addresses", "--chain", "base", "--extra")),
        ("onchainos", balance_argv(TOKEN)),
        ("onchainos", ("wallet", "balance", "--chain", "eth", "--force")),
        ("onchainos", ("swap", "execute")),
        ("gmgn-cli", ("config", "--check", "--extra")),
        ("gmgn-cli", ("swap", "quote")),
    ],
)
def test_cli_boundary_refuses_unsupported_commands(
    tmp_path: Path, tool: str, args: tuple[str, ...]
) -> None:
    executable = _echo_tool(tmp_path, tool)
    with pytest.raises(commands.CommandError, match="not allowed"):
        commands.run([str(executable), *args], timeout=1, check=True)


def test_replay_preserves_a_missing_provider_binary_failure(tmp_path: Path) -> None:
    capture_run(tmp_path, onchainos_source.run_cli(tmp_path / "onchainos"), ticks=1)
    errors = [row["error_type"] for row in archive_records(tmp_path) if row["kind"] == "call"]
    assert errors == ["CommandError"]
    replay = replay_session(tmp_path / "capture.db", tmp_path / "raw")
    assert replay["records"][0]["error_type"] == "CommandError"
    assert replay["records"][0]["state_rolled_back"] is True


def test_replay_requires_both_cli_module_identities(tmp_path: Path) -> None:
    hashes = code_identity()
    for module in (cli_policy, commands):
        path = Path(module.__file__)
        assert hashes[path.name] == sha256_hex(path.read_bytes())
    capture_run(tmp_path, FakeCli(), ticks=1)
    replay_session(tmp_path / "capture.db", tmp_path / "raw")

    def omit_cli_hashes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        start = next(row for row in rows if row["kind"] == "session_start")
        for name in ("cli_policy.py", "commands.py"):
            del start["code"][name]
        return rows

    rewrite(tmp_path, omit_cli_hashes)
    with pytest.raises(ReplayRefused, match="code_identity_changed"):
        replay_session(tmp_path / "capture.db", tmp_path / "raw")
