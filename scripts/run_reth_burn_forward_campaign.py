"""Run a bounded, gap-free forward collection campaign for the rETH burn panel (Ethereum).

Observation only: no keys, no signing, no state changes. Each run collects the next contiguous
block window ``[last_to_block + 1, head - confirmations]`` into ``runs/NNNN-<from>-<to>/`` with the
collector's fresh per-run original ledger. Before a new run starts, its full per-run request cap is
reserved on the campaign-level original ledger ``campaign.sqlite3``; reservations are never
refunded and a refusal stops the campaign. A faulted run is resumed once on its own ledger at the
next interval; a second fault stops the campaign so no block range is ever skipped silently.

A ``STOP`` file in the campaign directory ends the campaign before the next run. SIGTERM or SIGINT
ends it after the current run. One JSON line per run is printed to stdout.
"""

import argparse
import json
import math
import os
import signal
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.collect_reth_burn_panel import (
    CHAIN_ID,
    FEE_HISTORY_MAX_BLOCKS,
    PANEL_NAME,
    HttpPost,
    collect,
    make_http_post,
    validate_rpc_url,
)

STATE_SCHEMA = "oasis.reth-burn-forward-campaign.v1"
STATE_NAME = "campaign_state.json"
CAMPAIGN_LEDGER_NAME = "campaign.sqlite3"
CAMPAIGN_SOURCE = "campaign"
STOP_NAME = "STOP"
RUNS_DIR = "runs"
DEFAULT_RPC_URL = "https://eth.drpc.org"
FIRST_RUN_LOOKBACK_BLOCKS = 600
WAIT_SLICE_S = 5.0

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_STOPPED_BY_OPERATOR = "stopped_by_operator"
STATUS_TERMINATED = "terminated"
STATUS_ONCE = "once"
STATUS_STOPPED_FAULT = "stopped_fault"
STATUS_BUDGET_EXHAUSTED = "campaign_budget_exhausted"
STATUS_OPERATOR_REQUIRED = "operator_required"
TERMINAL_STATUSES = frozenset(
    {STATUS_STOPPED_FAULT, STATUS_BUDGET_EXHAUSTED, STATUS_OPERATOR_REQUIRED}
)

RUN_OK = "ok"
RUN_FAULTED = "faulted"
RUN_BEHIND_HEAD = "behind_head"
RUN_IN_PROGRESS = "in_progress"


class CampaignRefused(Exception):
    """Configuration or state refusal before any new request is made."""


# --------------------------------------------------------------------------- pure helpers


def max_window_for_budget(max_requests: int, max_receipts: int, logs_chunk_blocks: int) -> int:
    """Largest block window whose head + log chunks + feeHistory + receipts fit the run cap.

    Fee windows start at burn blocks and are disjoint 1024-block spans, so a window of ``W``
    blocks needs at most ``ceil(W / 1024)`` feeHistory calls.
    """
    best = 0
    chunks = 1
    while True:
        blocks = chunks * logs_chunk_blocks
        needed = 1 + chunks + math.ceil(blocks / FEE_HISTORY_MAX_BLOCKS) + max_receipts
        if needed > max_requests:
            break
        best = blocks
        chunks += 1
    if best < 1:
        raise CampaignRefused(
            "max requests per run leave no room for one log chunk after head, feeHistory and "
            "receipt headroom"
        )
    return best


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _write_state(campaign_dir: Path, state: dict[str, Any]) -> None:
    """Atomically replace the campaign state file with mode 0600."""
    target = campaign_dir / STATE_NAME
    tmp = campaign_dir / (STATE_NAME + ".tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True).encode() + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


def _read_state(campaign_dir: Path) -> dict[str, Any]:
    path = campaign_dir / STATE_NAME
    if path.is_symlink():
        raise CampaignRefused("campaign state must not be a symlink")
    state = json.loads(path.read_bytes())
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        raise CampaignRefused("campaign state schema mismatch")
    return state


def _run_dir_name(index: int, from_block: object, to_block: object) -> str:
    if type(from_block) is int and type(to_block) is int:
        return f"{index:04d}-{from_block}-{to_block}"
    return f"{index:04d}-pending"


def _locate_run_dir(campaign_dir: Path, index: int) -> Path:
    matches = sorted((campaign_dir / RUNS_DIR).glob(f"{index:04d}-*"))
    if len(matches) != 1 or matches[0].is_symlink() or not matches[0].is_dir():
        raise CampaignRefused(f"run {index}: expected exactly one run directory, found {matches}")
    return matches[0]


def _load_panel(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / PANEL_NAME
    if path.is_symlink():
        raise CampaignRefused(f"{path} must not be a symlink")
    if not path.is_file():
        return None
    panel = json.loads(path.read_bytes())
    if not isinstance(panel, dict):
        raise CampaignRefused(f"{path}: panel root must be an object")
    body = {key: value for key, value in panel.items() if key != "panel_sha256"}
    if panel.get("panel_sha256") != sha256_hex(canonical_json(body)):
        raise CampaignRefused(f"{path}: panel_sha256 integrity check failed")
    return panel


# --------------------------------------------------------------------------- campaign


class _Campaign:
    def __init__(
        self,
        campaign_dir: Path,
        *,
        rpc_url: str,
        interval_s: int,
        max_runs: int,
        logs_chunk_blocks: int,
        max_receipts_per_run: int,
        max_requests_per_run: int,
        campaign_max_requests: int,
        start_block: int | None,
        confirmations: int,
        min_interval_ms: int,
        once: bool,
        http_post: HttpPost,
        sleep: Callable[[float], None],
        clock: Callable[[], int],
        now: Callable[[], datetime],
        should_terminate: Callable[[], bool],
        emit: Callable[[dict[str, Any]], None],
    ) -> None:
        self.dir = campaign_dir
        self.rpc_url = validate_rpc_url(rpc_url)
        for label, value, low, high in (
            ("interval_s", interval_s, 0, 7 * 86_400),
            ("max_runs", max_runs, 1, 10_000),
            ("logs_chunk_blocks", logs_chunk_blocks, 1, 100_000),
            ("max_receipts_per_run", max_receipts_per_run, 0, 10_000),
            ("max_requests_per_run", max_requests_per_run, 3, 100_000),
            ("campaign_max_requests", campaign_max_requests, 1, 1_000_000),
            ("confirmations", confirmations, 0, 10_000),
            ("min_interval_ms", min_interval_ms, 0, 60_000),
        ):
            if type(value) is not int or not low <= value <= high:
                raise CampaignRefused(f"{label} must be an integer in {low}..{high}")
        if start_block is not None and (type(start_block) is not int or start_block < 0):
            raise CampaignRefused("start_block must be a non-negative integer")
        if max_requests_per_run > campaign_max_requests:
            raise CampaignRefused("max_requests_per_run exceeds campaign_max_requests")
        self.interval_s, self.max_runs, self.once = interval_s, max_runs, once
        self.chunk, self.receipts = logs_chunk_blocks, max_receipts_per_run
        self.per_run, self.start_block = max_requests_per_run, start_block
        self.confirmations, self.min_interval_ms = confirmations, min_interval_ms
        self.max_window = max_window_for_budget(
            max_requests_per_run, max_receipts_per_run, logs_chunk_blocks
        )
        self.http_post, self.sleep, self.clock, self.now = http_post, sleep, clock, now
        self.should_terminate, self.emit = should_terminate, emit
        self.policy = (BudgetPolicy(CAMPAIGN_SOURCE, campaign_max_requests, 0),)
        self.ledger = campaign_dir / CAMPAIGN_LEDGER_NAME
        self.state: dict[str, Any] = {}

    # ----------------------------------------------------------------- state and ledger

    def open(self) -> None:
        if self.dir.is_symlink():
            raise CampaignRefused("campaign directory must not be a symlink")
        state_path = self.dir / STATE_NAME
        if state_path.exists():
            if not self.ledger.is_file() or self.ledger.is_symlink():
                raise CampaignRefused("campaign state exists but its original ledger is missing")
            self.state = _read_state(self.dir)
            if self.state.get("rpc_url") != self.rpc_url:
                raise CampaignRefused("--rpc-url differs from the campaign's original source")
            if self.state.get("status") in TERMINAL_STATUSES:
                raise CampaignRefused(
                    f"campaign is stopped ({self.state['status']}): {self.state.get('detail')}"
                )
            with RpcBudget(self.ledger, self.policy, read_only=True):
                pass  # refuses a changed cap; the ledger is never reset or replaced
            return
        if self.ledger.exists() or self.ledger.is_symlink():
            raise CampaignRefused("refusing to reuse a campaign ledger without its state file")
        if (self.dir / RUNS_DIR).exists():
            raise CampaignRefused("refusing a runs/ directory without a campaign state file")
        (self.dir / RUNS_DIR).mkdir(parents=True)
        with RpcBudget(self.ledger, self.policy):
            pass
        self.state = {
            "schema": STATE_SCHEMA,
            "chain_id": CHAIN_ID,
            "rpc_url": self.rpc_url,
            "created_at": _utc_text(self.now()),
            "campaign_ledger": CAMPAIGN_LEDGER_NAME,
            "campaign_max_requests": self.policy[0].max_requests,
            "status": STATUS_RUNNING,
            "detail": None,
            "runs_done": 0,
            "last_to_block": None,
            "pending_resume": None,
            "cumulative_requests": 0,
            "campaign_reserved": 0,
            "runs": [],
            "execution_eligible": False,
            "release_permitted": False,
        }
        self.save()

    def save(self) -> None:
        runs = self.state["runs"]
        self.state["cumulative_requests"] = sum(int(run.get("requests_used") or 0) for run in runs)
        self.state["updated_at"] = _utc_text(self.now())
        _write_state(self.dir, self.state)

    def reserved(self) -> int:
        with RpcBudget(self.ledger, self.policy, read_only=True) as budget:
            return budget.counts()[CAMPAIGN_SOURCE]

    def reserve_run(self) -> bool:
        """Reserve a whole per-run cap on the campaign ledger, or refuse without reserving."""
        with RpcBudget(self.ledger, self.policy, require_existing=True) as budget:
            used = budget.counts()[CAMPAIGN_SOURCE]
            if used + self.per_run > self.policy[0].max_requests:
                return False
            for _ in range(self.per_run):
                if budget.reserve_now(CAMPAIGN_SOURCE, clock=self.clock):
                    raise RuntimeError("zero-interval campaign ledger asked for a wait")
        self.state["campaign_reserved"] = self.reserved()
        return True

    def stop(self, status: str, detail: str | None = None) -> str:
        self.state["status"], self.state["detail"] = status, detail
        self.save()
        return status

    # ----------------------------------------------------------------- loop

    def run(self) -> str:
        self.open()
        self.state["status"], self.state["detail"] = STATUS_RUNNING, None
        recovered = self._recover_in_progress()
        if recovered is not None:
            return recovered
        first = True
        while True:
            if not first:
                if self.once:
                    return self.stop(STATUS_ONCE)
                if self.should_terminate():
                    return self.stop(STATUS_TERMINATED)
                if not self._wait():
                    if self.should_terminate():
                        return self.stop(STATUS_TERMINATED)
                    return self.stop(STATUS_STOPPED_BY_OPERATOR, "STOP file present")
            first = False
            if (self.dir / STOP_NAME).exists():
                return self.stop(STATUS_STOPPED_BY_OPERATOR, "STOP file present")
            if self.state["runs_done"] >= self.max_runs:
                return self.stop(STATUS_COMPLETED, f"max runs {self.max_runs} reached")
            pending = self.state["pending_resume"]
            outcome = self._resume(pending) if pending is not None else self._new_run()
            if outcome is not None:
                return outcome

    def _wait(self) -> bool:
        """Sleep one interval in slices; return False if STOP or termination interrupts it."""
        remaining = float(self.interval_s)
        while remaining > 0:
            if (self.dir / STOP_NAME).exists() or self.should_terminate():
                return False
            step = min(WAIT_SLICE_S, remaining)
            self.sleep(step)
            remaining -= step
        return not ((self.dir / STOP_NAME).exists() or self.should_terminate())

    def _recover_in_progress(self) -> str | None:
        """Classify a run interrupted by a crash; fail closed if it left no panel."""
        runs = self.state["runs"]
        if not runs or runs[-1]["status"] != RUN_IN_PROGRESS:
            return None
        record = runs[-1]
        try:
            run_dir = _locate_run_dir(self.dir, record["index"])
            panel = _load_panel(run_dir)
        except CampaignRefused as exc:
            return self.stop(STATUS_OPERATOR_REQUIRED, str(exc))
        if panel is None:
            return self.stop(
                STATUS_OPERATOR_REQUIRED,
                f"run {record['index']} was interrupted before writing a panel; its range is "
                "unresolved and must be reviewed by an operator",
            )
        return self._classify(record, run_dir, panel, resumed=record["attempts"] > 1)

    def _params(self) -> dict[str, Any]:
        last = self.state["last_to_block"]
        if last is not None:
            from_block: int | None = last + 1
        else:
            from_block = self.start_block
        return {
            "from_block": from_block,
            "lookback_blocks": FIRST_RUN_LOOKBACK_BLOCKS if from_block is None else None,
            "confirmations": self.confirmations,
            "max_window_blocks": self.max_window,
            "logs_chunk_blocks": self.chunk,
            "max_receipts": self.receipts,
            "max_requests": self.per_run,
            "min_interval_ms": self.min_interval_ms,
        }

    def _collect(self, run_dir: Path, params: dict[str, Any], *, resume: bool) -> dict[str, Any]:
        return collect(
            run_dir,
            rpc_url=self.rpc_url,
            from_block=params["from_block"],
            lookback_blocks=params["lookback_blocks"],
            confirmations=params["confirmations"],
            max_window_blocks=params["max_window_blocks"],
            logs_chunk_blocks=params["logs_chunk_blocks"],
            max_receipts=params["max_receipts"],
            max_requests=params["max_requests"],
            min_interval_ms=params["min_interval_ms"],
            resume=resume,
            http_post=self.http_post,
            clock=self.clock,
            sleep=self.sleep,
            now=self.now,
        )

    def _new_run(self) -> str | None:
        if not self.reserve_run():
            return self.stop(
                STATUS_BUDGET_EXHAUSTED,
                f"campaign ledger cannot reserve {self.per_run} more requests "
                f"({self.reserved()}/{self.policy[0].max_requests} reserved)",
            )
        index = len(self.state["runs"]) + 1
        params = self._params()
        run_dir = self.dir / RUNS_DIR / _run_dir_name(index, None, None)
        record: dict[str, Any] = {
            "index": index,
            "dir": f"{RUNS_DIR}/{run_dir.name}",
            "status": RUN_IN_PROGRESS,
            "attempts": 1,
            "params": params,
            "reserved_on_campaign_ledger": self.per_run,
            "started_at": _utc_text(self.now()),
            "from_block": None,
            "to_block": None,
            "head_block": None,
            "requests_used": 0,
            "panel_sha256": None,
            "fault": None,
            "faults": [],
        }
        self.state["runs"].append(record)
        self.state["runs_done"] += 1
        self.save()
        try:
            panel = self._collect(run_dir, params, resume=False)
        except (FileExistsError, FileNotFoundError, ValueError) as exc:
            return self.stop(STATUS_OPERATOR_REQUIRED, f"run {index} refused: {exc}")
        return self._classify(record, run_dir, panel, resumed=False)

    def _resume(self, index: int) -> str | None:
        record = next((run for run in self.state["runs"] if run["index"] == index), None)
        if record is None or record["status"] != RUN_FAULTED:
            return self.stop(STATUS_OPERATOR_REQUIRED, f"pending resume {index} is inconsistent")
        if record["attempts"] >= 2:
            return self.stop(STATUS_STOPPED_FAULT, f"run {index} already resumed once")
        try:
            run_dir = _locate_run_dir(self.dir, index)
        except CampaignRefused as exc:
            return self.stop(STATUS_OPERATOR_REQUIRED, str(exc))
        record["attempts"] = 2
        record["status"] = RUN_IN_PROGRESS
        self.state["runs_done"] += 1
        self.save()
        try:
            panel = self._collect(run_dir, record["params"], resume=True)
        except (FileExistsError, FileNotFoundError, ValueError) as exc:
            return self.stop(STATUS_OPERATOR_REQUIRED, f"run {index} resume refused: {exc}")
        return self._classify(record, run_dir, panel, resumed=True)

    def _classify(
        self, record: dict[str, Any], run_dir: Path, panel: dict[str, Any], *, resumed: bool
    ) -> str | None:
        fault = panel["fault"]
        name = _run_dir_name(record["index"], panel["from_block"], panel["to_block"])
        if run_dir.name != name:
            target = run_dir.parent / name
            if target.exists():
                return self.stop(STATUS_OPERATOR_REQUIRED, f"{target} already exists")
            run_dir.rename(target)
            run_dir = target
        record.update(
            dir=f"{RUNS_DIR}/{run_dir.name}",
            from_block=panel["from_block"],
            to_block=panel["to_block"],
            head_block=panel["head_block"],
            requests_used=panel["requests_used"],
            panel_sha256=panel["panel_sha256"],
            fault=fault,
            finished_at=_utc_text(self.now()),
        )
        outcome: str | None = None
        expected_from = record["params"]["from_block"]
        if fault is None:
            if expected_from is not None and panel["from_block"] != expected_from:
                record["status"] = RUN_FAULTED
                outcome = self.stop(
                    STATUS_OPERATOR_REQUIRED,
                    f"run {record['index']} window starts at {panel['from_block']}, "
                    f"expected {expected_from}",
                )
            else:
                record["status"] = RUN_OK
                self.state["last_to_block"] = panel["to_block"]
                self.state["pending_resume"] = None
        elif fault["stage"] == "window" and fault["error_type"] == "WindowAheadOfHead":
            # The provider's confirmed tip has not reached the next block: nothing was
            # collected and nothing is skipped; the same range is requested next interval.
            record["status"] = RUN_BEHIND_HEAD
            record["faults"].append(fault)
            self.state["pending_resume"] = None
        else:
            record["faults"].append(fault)
            record["status"] = RUN_FAULTED
            if resumed:
                self.state["pending_resume"] = None
                outcome = self.stop(
                    STATUS_STOPPED_FAULT,
                    f"run {record['index']} faulted again after one resume: "
                    f"{fault['stage']}: {fault['error_type']}: {fault['detail']}",
                )
            else:
                self.state["pending_resume"] = record["index"]
        if outcome is None:
            self.save()
        self.emit(
            {
                "run": record["index"],
                "dir": record["dir"],
                "status": record["status"],
                "resumed": resumed,
                "from_block": panel["from_block"],
                "to_block": panel["to_block"],
                "head_block": panel["head_block"],
                "burns": len(panel["burns"]),
                "receipts": len(panel["receipts"]),
                "requests_used": panel["requests_used"],
                "panel_sha256": panel["panel_sha256"],
                "fault": fault,
                "last_to_block": self.state["last_to_block"],
                "cumulative_requests": self.state["cumulative_requests"],
                "campaign_reserved": self.state["campaign_reserved"],
                "campaign_status": self.state["status"],
            }
        )
        return outcome


def run_campaign(
    campaign_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    interval_s: int = 7_200,
    max_runs: int = 84,
    logs_chunk_blocks: int = 100,
    max_receipts_per_run: int = 15,
    max_requests_per_run: int = 40,
    campaign_max_requests: int = 3_500,
    start_block: int | None = None,
    confirmations: int = 12,
    min_interval_ms: int = 150,
    once: bool = False,
    http_post: HttpPost | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], int] = _wall_ms,
    now: Callable[[], datetime] = _utc_now,
    should_terminate: Callable[[], bool] = lambda: False,
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run the campaign until it completes, stops, or is terminated; return (status, state)."""
    campaign = _Campaign(
        campaign_dir,
        rpc_url=rpc_url,
        interval_s=interval_s,
        max_runs=max_runs,
        logs_chunk_blocks=logs_chunk_blocks,
        max_receipts_per_run=max_receipts_per_run,
        max_requests_per_run=max_requests_per_run,
        campaign_max_requests=campaign_max_requests,
        start_block=start_block,
        confirmations=confirmations,
        min_interval_ms=min_interval_ms,
        once=once,
        http_post=http_post or make_http_post(),
        sleep=sleep,
        clock=clock,
        now=now,
        should_terminate=should_terminate,
        emit=emit or (lambda line: print(json.dumps(line, sort_keys=True), flush=True)),
    )
    status = campaign.run()
    return status, campaign.state


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--campaign-dir", type=Path, required=True)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--interval-s", type=int, default=7_200)
    parser.add_argument("--max-runs", type=int, default=84)
    parser.add_argument("--logs-chunk-blocks", type=int, default=100)
    parser.add_argument("--max-receipts-per-run", type=int, default=15)
    parser.add_argument("--max-requests-per-run", type=int, default=40)
    parser.add_argument("--campaign-max-requests", type=int, default=3_500)
    parser.add_argument("--start-block", type=int, default=None)
    parser.add_argument(
        "--confirmations",
        type=int,
        default=12,
        help="blocks behind the observed head left for the next run (reorg margin)",
    )
    parser.add_argument("--min-interval-ms", type=int, default=150)
    parser.add_argument("--once", action="store_true", help="run a single iteration then exit")
    return parser


class _TerminationFlag:
    def __init__(self) -> None:
        self.raised = False

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        self.raised = True


def main(argv: Sequence[str] | None = None, *, http_post: HttpPost | None = None) -> int:
    args = _parser().parse_args(argv)
    flag = _TerminationFlag()
    previous = {sig: signal.signal(sig, flag) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        status, state = run_campaign(
            args.campaign_dir,
            rpc_url=args.rpc_url,
            interval_s=args.interval_s,
            max_runs=args.max_runs,
            logs_chunk_blocks=args.logs_chunk_blocks,
            max_receipts_per_run=args.max_receipts_per_run,
            max_requests_per_run=args.max_requests_per_run,
            campaign_max_requests=args.campaign_max_requests,
            start_block=args.start_block,
            confirmations=args.confirmations,
            min_interval_ms=args.min_interval_ms,
            once=args.once,
            http_post=http_post,
            should_terminate=lambda: flag.raised,
        )
    except (CampaignRefused, FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    summary = {
        "campaign_status": status,
        "detail": state.get("detail"),
        "runs_done": state.get("runs_done"),
        "last_to_block": state.get("last_to_block"),
        "pending_resume": state.get("pending_resume"),
        "cumulative_requests": state.get("cumulative_requests"),
        "campaign_reserved": state.get("campaign_reserved"),
    }
    print(json.dumps(summary, sort_keys=True), file=sys.stderr)
    if status in TERMINAL_STATUSES:
        return 1
    if status == STATUS_ONCE and state.get("pending_resume") is not None:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
