"""Run isolated synthetic tools through the same boundary as the operator CLIs."""

import asyncio
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from oasis_agent import commands
from scripts import start_bounded_base, start_live_deployment, verify_atomic_vault_anvil


def install_tool(root: Path, source: str) -> Path:
    tool = root / "gmgn-cli"
    tool.write_text(f"#!{sys.executable}\n" + source)
    tool.chmod(0o700)
    return tool


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "exit 0"],
        [sys.executable, "-c", "exit(0)"],
        [sys.executable, "-m", "http.server"],
        ["docker", "push", "private-marker"],
        ["./gmgn-cli", "--version"],
        ["gmgn-cli", "wallet", "export"],
        ["git", "ls-files", "-z", "--", "bad\0value"],
        ["anvil", "--host", "0.0.0.0"],
        ["anvil", "--host", "127.0.0.1", "--host=0.0.0.0"],
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "aleph", "echo example"],
    ],
)
def test_unapproved_commands_cannot_start(argv):
    with pytest.raises(commands.CommandError):
        commands.run(argv, check=True, timeout=1)


def test_absolute_lookup_and_hostile_cwd(tmp_path, monkeypatch):
    safe = tmp_path / "safe"
    safe.mkdir()
    tool = install_tool(safe, "print('safe')")
    install_tool(tmp_path, "raise SystemExit(3)")
    monkeypatch.chdir(tmp_path)
    env = {"PATH": f".:{safe}"}
    assert (
        commands.run(["gmgn-cli", "--version"], env=env, check=True, timeout=3).stdout == b"safe\n"
    )
    tool.chmod(0o777)
    with pytest.raises(commands.CommandError, match="unsafe"):
        commands.run(["gmgn-cli", "--version"], env=env, check=True, timeout=3)


def test_stdin_and_failure_diagnostics_are_not_printed(tmp_path):
    install_tool(
        tmp_path,
        "import sys\nprint(sys.stdin.read())\nprint('private',file=sys.stderr)\nsys.exit(7)",
    )
    with pytest.raises(commands.Failed) as caught:
        commands.run(
            ["gmgn-cli", "--version"],
            env={"PATH": str(tmp_path)},
            input=b"private",
            check=True,
            timeout=3,
        )
    error = caught.value
    assert error.returncode == 7 and error.output == error.stderr == b"private\n"
    assert "private" not in str(error) and "private" not in repr(error)


def test_overflow_kills_and_drains_both_pipes_without_hanging(tmp_path):
    install_tool(
        tmp_path, "import os\nwhile True:\n os.write(2, b'x'*65536)\n os.write(1, b'y'*65536)"
    )
    with pytest.raises(commands.OutputLimit):
        commands.run(
            ["gmgn-cli", "--version"],
            env={"PATH": str(tmp_path)},
            max_output=70000,
            check=False,
            timeout=3,
        )


def test_ready_signal_is_bounded_and_partial_lines_do_not_count(tmp_path):
    install_tool(tmp_path, "import time\nprint('READY',end='',flush=True)\ntime.sleep(30)")
    child = commands.Child(["gmgn-cli", "--version"], env={"PATH": str(tmp_path)})
    with pytest.raises(commands.CommandError, match="readiness"):
        child.wait_ready(0.3)
    assert child.poll() == -signal.SIGTERM
    with pytest.raises(ProcessLookupError):
        os.kill(child.pid, 0)


def test_sync_tool_in_running_event_loop_and_utf8(tmp_path):
    install_tool(tmp_path, "print('有效')")

    async def probe():
        return commands.run(
            ["gmgn-cli", "--version"], env={"PATH": str(tmp_path)}, timeout=3, check=True, text=True
        )

    assert asyncio.run(probe()).stdout == "有效\n"


def test_docker_anvil_has_one_local_publication_and_no_host_network():
    args = {
        "name": "test-box",
        "image": "foundry:test",
        "port": 3001,
        "chain_id": 1,
        "hardfork": "cancun",
    }
    argv = commands.docker_anvil(**args)
    before_image = argv[: argv.index(args["image"])]
    assert before_image.count("-p") == 1
    assert before_image[before_image.index("-p") + 1] == "127.0.0.1:3001:3001"
    assert "--network=bridge" in before_image and "--cap-drop=ALL" in before_image
    assert "--no-cors" in argv
    for invalid in (
        {"image": "--network=host"},
        {"port": 65536},
        {"port": True},
        {"name": "--privileged"},
    ):
        with pytest.raises(ValueError):
            commands.docker_anvil(**(args | invalid))


@pytest.mark.parametrize(("outcome", "code"), [("completed", 0), ("failed", 3), ("timed_out", 3)])
def test_compatibility_entry_never_falls_through_to_unbounded_start(
    tmp_path, monkeypatch, outcome, code
):
    calls = []

    def run(image, output, *, ticks):
        calls.append((image, output, ticks))
        return {"result": outcome, "cleanup": {"verified": outcome == "completed"}}

    monkeypatch.setattr(start_bounded_base, "run_operator", run)
    monkeypatch.setattr(
        start_live_deployment, "live_release", lambda: SimpleNamespace(acceptance_permit=object())
    )
    monkeypatch.setattr(start_live_deployment, "start", lambda *_: pytest.fail("unbounded start"))
    monkeypatch.setattr(sys, "argv", ["start", "--start", "--once", "--out", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        start_live_deployment.main()
    assert exc.value.code == code and calls == [("oasis-live:local", tmp_path, 1)]


def test_startup_consumes_the_same_deadline(monkeypatch):
    # Simulate a worker which has not been scheduled yet. No process is launched.
    monkeypatch.setattr(commands.threading.Thread, "start", lambda _thread: None)
    with pytest.raises(commands.TimedOut, match="launch deadline"):
        commands.run([sys.executable, "-m", "bandit", "--version"], timeout=0.02, check=True)


def test_relative_artifact_dir_is_pinned_before_invoking_forge(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    executable = tmp_path / "forge"
    executable.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\nimport sys\n"
        "Path('build-args').write_text(' '.join(sys.argv[1:]))\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="missing compiled artifact after forge build"):
        verify_atomic_vault_anvil._load_or_build_artifacts(Path("contracts/out"))
    assert (tmp_path / "build-args").read_text() == f"build --root {tmp_path.resolve()}/contracts"
