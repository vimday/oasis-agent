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


def test_resolve_accepts_sys_executable_symlink_into_world_writable_toolcache(
    tmp_path, monkeypatch
):
    toolcache_bin = tmp_path / "hostedtoolcache" / "bin"
    toolcache_bin.mkdir(parents=True)
    runtime = toolcache_bin / "python3.15"
    runtime.write_text("#!/bin/sh\nexit 0\n")
    runtime.chmod(0o777)
    toolcache_bin.chmod(0o777)

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_bin.chmod(0o700)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(runtime)
    venv_python3 = venv_bin / "python3"
    venv_python3.symlink_to("python")

    for candidate in (venv_python, venv_python3):
        monkeypatch.setattr(commands.sys, "executable", str(candidate))
        assert commands._resolve([str(candidate), "-m", "bandit", "--version"], None) == (
            str(candidate),
            "-m",
            "bandit",
            "--version",
        )


def test_resolve_rejects_world_writable_venv_bin_even_for_sys_executable(tmp_path, monkeypatch):
    toolcache_bin = tmp_path / "hostedtoolcache" / "bin"
    toolcache_bin.mkdir(parents=True)
    toolcache_bin.chmod(0o700)
    runtime = toolcache_bin / "python3.15"
    runtime.write_text("#!/bin/sh\nexit 0\n")
    runtime.chmod(0o700)

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(runtime)
    venv_bin.chmod(0o777)

    monkeypatch.setattr(commands.sys, "executable", str(venv_python))
    with pytest.raises(commands.CommandError, match="unsafe"):
        commands._resolve([str(venv_python), "-m", "bandit", "--version"], None)


def test_resolve_rejects_world_writable_non_symlink_sys_executable(tmp_path, monkeypatch):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_bin.chmod(0o700)
    direct_python = venv_bin / "python"
    direct_python.write_text("#!/bin/sh\nexit 0\n")
    direct_python.chmod(0o777)

    monkeypatch.setattr(commands.sys, "executable", str(direct_python))
    with pytest.raises(commands.CommandError, match="unsafe"):
        commands._resolve([str(direct_python), "-m", "bandit", "--version"], None)


def test_resolve_rejects_non_python_world_writable_executable_and_symlink_target_dir(tmp_path):
    safe_bin = tmp_path / "safe"
    safe_bin.mkdir()
    safe_bin.chmod(0o700)
    unsafe_target_dir = tmp_path / "unsafe-target"
    unsafe_target_dir.mkdir()
    unsafe_target_dir.chmod(0o777)

    direct_tool = install_tool(safe_bin, "print('ok')")
    direct_tool.chmod(0o777)
    with pytest.raises(commands.CommandError, match="unsafe"):
        commands._resolve(["gmgn-cli", "--version"], {"PATH": str(safe_bin)})

    direct_tool.unlink()
    for target_name in ("gmgn-cli", "gmgn-real"):
        target = unsafe_target_dir / target_name
        target.write_text(f"#!{sys.executable}\nprint('ok')\n")
        target.chmod(0o700)
        link = safe_bin / "gmgn-cli"
        link.symlink_to(target)
        try:
            with pytest.raises(commands.CommandError, match="unsafe"):
                commands._resolve(["gmgn-cli", "--version"], {"PATH": str(safe_bin)})
        finally:
            link.unlink()
            target.unlink()
