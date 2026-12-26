"""Bounded local tools for operational scripts.

Callers own the domain policy (Docker scope, RPC budget and so on). This boundary
accepts argument vectors only, pins the executable before changing directory, and
keeps arguments, environment and diagnostics out of exception messages.
"""

import asyncio
import math
import os
import re
import shutil
import signal
import socket
import stat
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict, Unpack, overload

from .launch.cli_policy import permits_read_only

_ROOT = Path(__file__).resolve().parents[2]
_PYTHON_MODULES = frozenset(
    {
        "bandit",
        "detect_secrets",
        "scripts.check_secrets",
        "scripts.verify_live_compose",
        "scripts.run_profit_authority",
        "scripts._aleph_rehearsal",
    }
)
_DOCKER_VERBS = frozenset(
    {
        "build",
        "compose",
        "context",
        "cp",
        "create",
        "exec",
        "image",
        "inspect",
        "logs",
        "ps",
        "rm",
        "run",
        "start",
        "stop",
        "volume",
        "wait",
    }
)
_MAX_OUTPUT = 64 * 1024 * 1024
LAKEHOUSE_PROBE = "find ~/aleph-tx-lakehouse -mindepth 1 -maxdepth 2"


class CommandError(OSError):
    """Sanitized child failure."""


class Failed(CommandError):
    def __init__(self, returncode: int, *, output: bytes = b"", stderr: bytes = b"") -> None:
        super().__init__(f"local tool failed (exit {returncode})")
        self.returncode = returncode
        self.output = output
        self.stderr = stderr


class TimedOut(CommandError):
    """Child did not finish before the caller's deadline."""


class OutputLimit(CommandError):
    """Combined output budget exceeded."""


@dataclass(frozen=True, slots=True)
class Result[T]:
    returncode: int
    stdout: T = field(repr=False)
    stderr: T = field(repr=False)


def _permitted(tool: str, args: tuple[str, ...]) -> bool:
    match tool, args:
        case "python", ("-m", module, *_):
            return module in _PYTHON_MODULES
        case "python", (path, "--manifest", *_):
            return path == str(_ROOT / "scripts/run_account_risk_reconcile.py")
        case "node", ("--experimental-vm-modules", path):
            return path == str(_ROOT / "scripts/check_dashboard.mjs")
        case "make", (python, "python-check", "frontend-check"):
            return python == f"PYTHON={sys.executable}"
        case "sysctl", ("-n", "hw.memsize" | "hw.physicalcpu"):
            return True
        case "rustc" | "cargo" | "forge" | "docker" | "reth" | "lighthouse", ("--version",):
            return True
        case "ssh", ("-o", "BatchMode=yes", "-o", deadline, host, query):
            return (
                re.fullmatch(r"ConnectTimeout=(?:[1-9]|[1-5][0-9]|60)", deadline) is not None
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", host) is not None
                and query == LAKEHOUSE_PROBE
            )
        case "onchainos" | "gmgn-cli", _:
            return permits_read_only(tool, args)
        case "oasis-fastpath", ("benchmark", "--iterations", iterations, "--hops", "3"):
            return iterations.isascii() and iterations.isdecimal()
        case "forge", ("build", "--root", target):
            return Path(target).is_absolute()
        case "docker", (verb, *_):
            return verb in _DOCKER_VERBS
        case "git", ("ls-files", "-z", "--", *_):
            return True
        case "forge", ("test", "--match-contract", _, "-vvv"):
            return True
        case "anvil", ("--host" | "--accounts" | "--fork-url" | "--port", *_):
            return (
                args.count("--host") == 1
                and ("--host", "127.0.0.1") in pairwise(args)
                and not any(arg.startswith("--host=") for arg in args)
            )
        case "curl", ("-q", *_):
            return "--data-binary" in args and "--max-time" in args
        case _:
            return False


def _resolve(command: Sequence[str], env: Mapping[str, str] | None) -> tuple[str, ...]:
    if (
        isinstance(command, str)
        or not command
        or any(not isinstance(item, str) or "\0" in item for item in command)
    ):
        raise CommandError("invalid local argument vector")
    name, *arguments = command
    tool = "python" if name == sys.executable else Path(name).name
    args = tuple(arguments)
    if not _permitted(tool, args):
        raise CommandError("local tool or operation not allowed")
    if tool == "python":
        if name != sys.executable:
            raise CommandError("current Python interpreter required")
        executable = name  # Resolving the symlink would leave the locked environment.
    elif tool in ("curl", "sysctl", "oasis-fastpath"):
        pinned = {
            "curl": "/usr/bin/curl",
            "sysctl": "/usr/sbin/sysctl",
            "oasis-fastpath": str(_ROOT / "crates/target/release/oasis-fastpath"),
        }
        if name != pinned[tool]:
            raise CommandError("expected pinned local tool")
        executable = name
    elif tool == "onchainos":
        executable = name
    else:
        path = (os.environ if env is None else env).get("PATH", os.defpath)
        search = os.pathsep.join(p for p in path.split(os.pathsep) if os.path.isabs(p))
        found = shutil.which(tool, path=search)
        if not found or (name != tool and name != found and name != os.path.realpath(found)):
            raise CommandError("local tool missing or outside absolute search path")
        executable = found if name == tool else name
    path_obj = Path(executable)
    if not path_obj.is_absolute() or not path_obj.is_file() or not os.access(path_obj, os.X_OK):
        raise CommandError("executable file required")
    resolved = path_obj.resolve(strict=True)
    if not resolved.is_file():
        raise CommandError("executable file required")
    allowed_uids = (0, os.geteuid())
    if tool == "python":
        # sys.executable is already the active process interpreter. Validate the
        # venv entry and its bin/ directory, but when it is a symlink (e.g.
        # .venv/bin/python -> /opt/hostedtoolcache/.../python3.15 on CI runners)
        # do not reject the resolved runtime's ownership or permissions.
        parent_info = path_obj.parent.stat()
        entry_info = path_obj.lstat()
        if (
            parent_info.st_uid not in allowed_uids
            or parent_info.st_mode & stat.S_IWOTH
            or entry_info.st_uid not in allowed_uids
            or (not stat.S_ISLNK(entry_info.st_mode) and entry_info.st_mode & stat.S_IWOTH)
        ):
            raise CommandError("unsafe local executable ownership or permissions")
        return str(path_obj), *args
    # Pin the real binary when the launcher is a same-name symlink. Homebrew's
    # bin directory may be shared. Executing the link after validation would
    # permit replacing it. Preserve rustup argv[0] semantics.
    if resolved.name == tool:
        if path_obj.lstat().st_uid not in allowed_uids:
            raise CommandError("untrusted local tool link")
        path_obj = resolved
    for item in {path_obj, path_obj.parent, resolved, resolved.parent}:
        info = item.stat()
        if info.st_uid not in allowed_uids or info.st_mode & stat.S_IWOTH:
            raise CommandError("unsafe local executable ownership or permissions")
    return str(path_obj), *args


def _deadline(timeout: float) -> float:
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("a finite positive child deadline is required")
    return timeout


def _signal_group(pid: int, sig: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        try:
            os.killpg(pid, sig)
        except PermissionError:
            # On macOS an already exited group can briefly return EPERM before
            # the child watcher reaps the leader. Never target a reused PID.
            if os.getpgid(pid) == pid:
                os.kill(pid, sig)


class Child:
    """A separate session with continuously drained pipes, even inside an event loop."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        input: bytes | None = None,
        stdout: BinaryIO | None = None,
        merge_errors: bool = False,
        max_output: int = _MAX_OUTPUT,
        startup_timeout: float = 10,
    ) -> None:
        launch_deadline = time.monotonic() + _deadline(startup_timeout)
        if type(max_output) is not int or not 0 < max_output <= _MAX_OUTPUT:
            raise ValueError("invalid child output budget")
        if merge_errors and stdout is None:
            raise ValueError("a log file is required for merged output")
        environment = dict(os.environ if env is None else env)
        argv = _resolve(command, environment)
        self._remaining = max_output
        self._started: Future[int] = Future()
        self._finished: Future[Result[bytes]] = Future()
        self._ready = threading.Event()
        self._worker = threading.Thread(
            target=self._supervise,
            args=(argv, cwd, environment, input, stdout, merge_errors),
            name="oasis-local-tool",
            daemon=True,
        )
        if time.monotonic() >= launch_deadline:
            raise TimedOut("local tool launch deadline expired")
        self._worker.start()
        try:
            self.pid = self._started.result(timeout=max(0, launch_deadline - time.monotonic()))
        except TimeoutError:
            self._started.add_done_callback(self._abort_launch)
            raise TimedOut("local tool launch deadline expired") from None
        except BaseException:
            # Even cancellation during launch must not orphan a subsequently started tool.
            self._started.add_done_callback(self._abort_launch)
            raise

    @staticmethod
    def _abort_launch(started: Future[int]) -> None:
        if started.exception() is None:
            _signal_group(started.result(), signal.SIGKILL)

    def _supervise(
        self,
        argv: tuple[str, ...],
        cwd: Path | str | None,
        env: dict[str, str],
        data: bytes | None,
        log: BinaryIO | None,
        merge: bool,
    ) -> None:
        try:
            result = asyncio.run(self._execute(argv, cwd, env, data, log, merge))
        except (OSError, ValueError, RuntimeError, asyncio.CancelledError) as exc:
            failure = (
                exc if isinstance(exc, CommandError) else CommandError("local tool I/O failed")
            )
            if not self._started.done():
                self._started.set_exception(failure)
            self._finished.set_exception(failure)
        else:
            self._finished.set_result(result)
        finally:
            self._ready.set()

    async def _read(self, stream: asyncio.StreamReader | None, *, ready: bool) -> bytes:
        output = bytearray()
        if stream is not None:
            while chunk := await stream.read(65536):
                self._remaining -= len(chunk)
                if self._remaining < 0:
                    # Drain to EOF after killing. Leaving a paused pipe unread can
                    # deadlock asyncio.Process.wait() on a large final write.
                    _signal_group(self._started.result(), signal.SIGKILL)
                    continue
                output.extend(chunk)
                if ready and output.startswith(b"READY\n"):
                    self._ready.set()
        return bytes(output)

    async def _execute(
        self,
        argv: tuple[str, ...],
        cwd: Path | str | None,
        env: dict[str, str],
        data: bytes | None,
        log: BinaryIO | None,
        merge: bool,
    ) -> Result[bytes]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL if data is None else asyncio.subprocess.PIPE,
            stdout=log if log is not None else asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge else asyncio.subprocess.PIPE,
        )
        self._started.set_result(proc.pid)

        async def send() -> None:
            if proc.stdin is not None and data is not None:
                try:
                    proc.stdin.write(data)
                    await proc.stdin.drain()
                except BrokenPipeError, ConnectionResetError:
                    # A tool can refuse input early. Preserve its actual exit code.
                    return
                finally:
                    proc.stdin.close()

        try:
            out, err, _, code = await asyncio.gather(
                self._read(proc.stdout, ready=True),
                self._read(proc.stderr, ready=False),
                send(),
                proc.wait(),
            )
        except BaseException:
            _signal_group(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise
        if self._remaining < 0:
            raise OutputLimit("local tool output exceeded budget")
        return Result(code, out, err)

    @property
    def returncode(self) -> int | None:
        return self.poll()

    def poll(self) -> int | None:
        return self._finished.result().returncode if self._finished.done() else None

    def _signal(self, sig: signal.Signals) -> None:
        if not self._finished.done():
            _signal_group(self.pid, sig)

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)

    def result(self, timeout: float) -> Result[bytes]:
        try:
            return self._finished.result(timeout=_deadline(timeout))
        except TimeoutError:
            raise TimedOut("local tool deadline expired") from None

    def wait(self, timeout: float) -> int:
        return self.result(timeout).returncode

    def communicate(self, timeout: float) -> tuple[bytes, bytes]:
        result = self.result(timeout)
        return result.stdout, result.stderr

    def wait_ready(self, timeout: float) -> None:
        if not self._ready.wait(_deadline(timeout)) or self._finished.done():
            self.close()
            raise CommandError("local tool did not signal readiness")

    def close(self) -> None:
        self.terminate()
        try:
            self.wait(timeout=5)
        except TimedOut:
            self.kill()
            self.wait(timeout=5)


class _Options(TypedDict, total=False):
    input: bytes | str | None
    env: Mapping[str, str] | None
    cwd: Path | str | None
    stdout: BinaryIO | None
    merge_errors: bool
    max_output: int


@overload
def run(
    command: Sequence[str],
    *,
    timeout: float,
    check: bool,
    text: Literal[False] = False,
    **options: Unpack[_Options],
) -> Result[bytes]: ...


@overload
def run(
    command: Sequence[str],
    *,
    timeout: float,
    check: bool,
    text: Literal[True],
    **options: Unpack[_Options],
) -> Result[str]: ...


def run(
    command: Sequence[str],
    *,
    timeout: float,
    check: bool,
    input: bytes | str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    text: bool = False,
    stdout: BinaryIO | None = None,
    merge_errors: bool = False,
    max_output: int = _MAX_OUTPUT,
) -> Result[bytes] | Result[str]:
    deadline = time.monotonic() + _deadline(timeout)
    child = Child(
        command,
        cwd=cwd,
        env=env,
        input=input.encode() if isinstance(input, str) else input,
        stdout=stdout,
        merge_errors=merge_errors,
        max_output=max_output,
        startup_timeout=min(10, timeout),
    )
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimedOut("local tool deadline expired")
        result = child.result(remaining)
    except BaseException:
        if not child._finished.done():
            child.kill()
            child.wait(timeout=5)
        raise
    if check and result.returncode:
        raise Failed(result.returncode, output=result.stdout, stderr=result.stderr)
    if text:
        return Result(result.returncode, result.stdout.decode(), result.stderr.decode())
    return result


def rehearsal_environment() -> dict[str, str]:
    """The isolated rehearsal interpreter needs no provider, operator or wallet variables."""
    return {
        "PATH": os.defpath,
        "PYTHONPATH": str(_ROOT / "src"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def stop_anvil(child: Child, container_name: str | None) -> None:
    """Tear down only a generated drill container and always reap its local client."""
    try:
        if container_name is not None:
            if not re.fullmatch(
                r"oasis-(?:inv-bench|drill|pbs-drill|(?:atomic-)?reth-fork)-[0-9a-f]{12}",
                container_name,
            ):
                raise CommandError("unexpected drill container name")
            run(["docker", "rm", "-f", container_name], check=True, timeout=20)
    finally:
        child.close()


def docker_anvil(
    *,
    name: str,
    image: str,
    port: int,
    chain_id: int,
    hardfork: str,
    fork_url: str | None = None,
    block: int | None = None,
) -> list[str]:
    """Pin a bridge-only listener to one IPv4 loopback publication on the host.

    Docker forwards to the container's network interface, not its loopback.
    Never use the internal wildcard for the host or a native Anvil process.
    """
    if (
        type(port) is not int
        or not 1 <= port <= 65535
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", image)
        or not re.fullmatch("[a-zA-Z0-9_-]+", hardfork)
        or type(chain_id) is not int
        or chain_id <= 0
    ):
        raise ValueError("invalid Docker Anvil configuration")
    args = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network=bridge",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "-p",
        f"127.0.0.1:{port}:{port}",
        "--entrypoint",
        "anvil",
        image,
        "--hardfork",
        hardfork,
        "--chain-id",
        str(chain_id),
        "--host",
        str(IPv4Address(socket.INADDR_ANY)),
        "--port",
        str(port),
        "--no-cors",
    ]
    if block is None:
        args.extend(["--network", "ethereum"])
    else:
        if type(block) is not int or block <= 0 or not fork_url:
            raise ValueError("pinned fork endpoint and block required")
        args.extend(["--fork-block-number", str(block)])
    if fork_url:
        if not fork_url.startswith(("https://", "http://")):
            raise ValueError("invalid fork URL scheme")
        args.extend(["--fork-url", fork_url])
    return args
