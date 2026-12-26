"""Run local release-development checks with explicit per-command exit evidence.

This is a development quality gate, not live trading release authorization.
It never starts production services or acquires chain data.
"""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from oasis_agent import commands
from oasis_agent.models.common import canonical_json, sha256_hex

ROOT = Path(__file__).resolve().parents[1]
CHECKS = (
    ("python_frontend", ("make", f"PYTHON={sys.executable}", "python-check", "frontend-check")),
    ("secrets", (sys.executable, "-m", "scripts.check_secrets")),
    ("bandit", (sys.executable, "-m", "bandit", "-r", "src", "scripts", "--ignore-nosec")),
    ("compose", (sys.executable, "-m", "scripts.verify_live_compose")),
)


class CheckResult(TypedDict):
    name: str
    command: list[str]
    exit_code: int | None
    timed_out: bool
    launch_failed: bool
    passed: bool
    elapsed_ms: int
    log: str
    log_hash: str


class QualityReport(TypedDict):
    schema: Literal["oasis.live-development-quality.v1"]
    passed: bool
    execution_eligible: Literal[False]
    planned_checks: list[str]
    checks: list[CheckResult]
    evidence_hash: NotRequired[str]


def run_checks(directory: Path, *, timeout: int = 600) -> QualityReport:
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise ValueError("bounded check timeout required")
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700)  # Exclusive: preserve previous pass/failure evidence.
    report: QualityReport = {
        "schema": "oasis.live-development-quality.v1",
        "passed": False,
        "execution_eligible": False,
        "planned_checks": [name for name, _ in CHECKS],
        "checks": [],
    }
    for name, command in CHECKS:
        log = directory / f"{name}.log"
        started = time.monotonic()
        timed_out = False
        launch_failed = False
        code = None
        with log.open("xb") as handle:
            try:
                code = commands.run(
                    command,
                    cwd=ROOT,
                    stdout=handle,
                    merge_errors=True,
                    timeout=timeout,
                    check=False,
                ).returncode
            except commands.TimedOut:
                timed_out = True
            except OSError:
                launch_failed = True
        result: CheckResult = {
            "name": name,
            "command": list(command),
            "exit_code": code,
            "timed_out": timed_out,
            "launch_failed": launch_failed,
            "passed": code == 0 and not timed_out and not launch_failed,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "log": log.name,
            "log_hash": sha256_hex(log.read_bytes()),
        }
        report["checks"].append(result)
        if not result["passed"]:
            break
    report["passed"] = len(report["checks"]) == len(CHECKS) and all(
        check["passed"] for check in report["checks"]
    )
    report["evidence_hash"] = sha256_hex(canonical_json(report))
    with (directory / "report.json").open("x") as handle:
        json.dump(report, handle, indent=2)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = run_checks(args.out)
    except OSError, ValueError:
        parser.exit(3, "Quality check setup refused; previous evidence preserved.\n")
    print(
        json.dumps(
            {
                "passed": report["passed"],
                "execution_eligible": report["execution_eligible"],
                "checks": report["checks"],
            }
        )
    )
    raise SystemExit(0 if report["passed"] else 3)


if __name__ == "__main__":
    main()
