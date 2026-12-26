"""Offline tests for scripts/run_reth_burn_forward_campaign.py (synthetic transports only)."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import load_burn_panel
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.collect_reth_burn_panel import (
    LEDGER_NAME,
    RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    TRACKED_BURNER,
)
from scripts.run_reth_burn_forward_campaign import (
    CAMPAIGN_LEDGER_NAME,
    STATE_NAME,
    STATUS_BUDGET_EXHAUSTED,
    STATUS_COMPLETED,
    STATUS_ONCE,
    STATUS_OPERATOR_REQUIRED,
    STATUS_STOPPED_BY_OPERATOR,
    STATUS_STOPPED_FAULT,
    STATUS_TERMINATED,
    CampaignRefused,
    main,
    max_window_for_budget,
    run_campaign,
)

HOST = "example" + ".invalid"
URL = "https://" + HOST + "/rpc"
OTHER = "0x" + "a1" * 20
BURN_EVERY = 50


def _word(value: int) -> str:
    return f"{value:064x}"


def _tx(block: int) -> str:
    return "0x" + f"{block:064x}"


def _block_hash(block: int) -> str:
    return "0x" + f"{block:062x}ff"


def _burn_log(block: int) -> dict[str, Any]:
    burner = TRACKED_BURNER if block % 100 == 0 else OTHER
    reth = 10**16 + block
    return {
        "address": RETH_ADDRESS,
        "topics": [TOKENS_BURNED_TOPIC0, "0x" + "0" * 24 + burner[2:]],
        "data": "0x" + _word(reth) + _word(reth * 11 // 10) + _word(1_700_000_000 + block),
        "blockNumber": hex(block),
        "blockHash": _block_hash(block),
        "transactionHash": _tx(block),
        "transactionIndex": hex(1),
        "logIndex": hex(2),
        "removed": False,
    }


class ChainNode:
    """Synthetic chain with a movable head; one burn every ``BURN_EVERY`` blocks."""

    def __init__(self, head: int, fail: dict[int, tuple[int, bytes]] | None = None) -> None:
        self.head, self.fail = head, fail or {}
        self.calls: list[str] = []

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        request = json.loads(body)
        self.calls.append(request["method"])
        override = self.fail.get(len(self.calls))
        if override is not None:
            return override
        result = self.result(request["method"], request["params"])
        return 200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()

    def result(self, method: str, params: list[Any]) -> object:
        if method == "eth_getBlockByNumber":
            assert params[0] == "latest"
            return {"number": hex(self.head), "hash": _block_hash(self.head)}
        if method == "eth_getLogs":
            lo, hi = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            assert hi - lo + 1 <= 100 and hi <= self.head
            first = -(-lo // BURN_EVERY) * BURN_EVERY
            return [_burn_log(b) for b in range(first, hi + 1, BURN_EVERY)]
        if method == "eth_feeHistory":
            count, newest = int(params[0], 16), int(params[1], 16)
            oldest = newest - count + 1
            return {
                "oldestBlock": hex(oldest),
                "baseFeePerGas": [hex(10**8 + b) for b in range(oldest, newest + 2)],
                "gasUsedRatio": [0.5] * count,
            }
        if method == "eth_getTransactionReceipt":
            block = int(params[0], 16)
            log = _burn_log(block)
            return {
                "transactionHash": params[0],
                "blockNumber": hex(block),
                "blockHash": _block_hash(block),
                "status": "0x1",
                "from": "0x" + log["topics"][1][-40:],
                "to": RETH_ADDRESS,
                "gasUsed": hex(193_686),
                "effectiveGasPrice": hex(10**8 + block + 3),
                "logs": [{"address": RETH_ADDRESS, "topics": log["topics"]}],
            }
        raise AssertionError(method)


def _campaign(
    root: Path,
    node: ChainNode,
    *,
    advance: int = 0,
    on_emit: Callable[[dict[str, Any]], None] | None = None,
    **kwargs: Any,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    lines: list[dict[str, Any]] = []

    def emit(line: dict[str, Any]) -> None:
        lines.append(line)
        node.head += advance
        if on_emit is not None:
            on_emit(line)

    options: dict[str, Any] = {
        "rpc_url": URL,
        "interval_s": 0,
        "confirmations": 0,
        "min_interval_ms": 0,
        "http_post": node,
        "sleep": lambda _: None,
        "emit": emit,
    }
    options.update(kwargs)
    status, state = run_campaign(root / "campaign", **options)
    return status, state, lines


def _reserved(campaign: Path, cap: int = 3_500) -> int:
    policy = (BudgetPolicy("campaign", cap, 0),)
    with RpcBudget(campaign / CAMPAIGN_LEDGER_NAME, policy, read_only=True) as budget:
        return budget.counts()["campaign"]


def _run_ledger(run_dir: Path, cap: int = 40) -> int:
    policy = (BudgetPolicy("publicnode", cap, 0),)
    with RpcBudget(run_dir / LEDGER_NAME, policy, read_only=True) as budget:
        return budget.counts()["publicnode"]


def _windows(state: dict[str, Any]) -> list[tuple[int, int]]:
    return [(r["from_block"], r["to_block"]) for r in state["runs"] if r["status"] == "ok"]


# --------------------------------------------------------------------------- planning


def test_max_window_for_budget() -> None:
    # 1 head + 21 log chunks + ceil(2100 / 1024) = 3 feeHistory + 15 receipts = 40.
    assert max_window_for_budget(40, 15, 100) == 2_100
    assert max_window_for_budget(18, 15, 100) == 100
    with pytest.raises(CampaignRefused):
        max_window_for_budget(17, 15, 100)


# --------------------------------------------------------------------------- contiguity


def test_runs_are_contiguous_and_panels_load(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    status, state, lines = _campaign(tmp_path, node, advance=600, start_block=1_000, max_runs=3)
    campaign = tmp_path / "campaign"
    assert status == STATUS_COMPLETED
    assert _windows(state) == [(1_000, 1_500), (1_501, 2_100), (2_101, 2_700)]
    assert state["last_to_block"] == 2_700
    assert [r["dir"] for r in state["runs"]] == [
        "runs/0001-1000-1500",
        "runs/0002-1501-2100",
        "runs/0003-2101-2700",
    ]
    assert len(lines) == 3 and all(line["status"] == "ok" for line in lines)
    total = 0
    for record in state["runs"]:
        panel = load_burn_panel(campaign / record["dir"] / "panel.json")
        assert panel.panel_sha256 == record["panel_sha256"]
        assert panel.fault is None and panel.requests_used <= 40
        assert _run_ledger(campaign / record["dir"]) == panel.requests_used
        total += panel.requests_used
    assert state["cumulative_requests"] == total
    assert _reserved(campaign) == state["campaign_reserved"] == 3 * 40
    on_disk = json.loads((campaign / STATE_NAME).read_bytes())
    assert on_disk["last_to_block"] == 2_700 and on_disk["execution_eligible"] is False
    assert (campaign / STATE_NAME).stat().st_mode & 0o777 == 0o600


def test_backlog_is_sliced_oldest_first_without_gaps(tmp_path: Path) -> None:
    node = ChainNode(10_000)
    status, state, _ = _campaign(tmp_path, node, start_block=1_000, max_runs=3)
    assert status == STATUS_COMPLETED
    assert _windows(state) == [(1_000, 3_099), (3_100, 5_199), (5_200, 7_299)]
    assert all(r["requests_used"] <= 40 for r in state["runs"])
    assert node.calls.count("eth_getLogs") == 3 * 21


def test_first_run_defaults_to_recent_window_with_confirmations(tmp_path: Path) -> None:
    node = ChainNode(5_000)
    status, state, _ = _campaign(tmp_path, node, max_runs=1, confirmations=12)
    assert status == STATUS_COMPLETED
    assert _windows(state) == [(5_000 - 12 - 599, 5_000 - 12)]
    assert state["runs"][0]["head_block"] == 5_000


def test_behind_head_run_skips_nothing(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    status, state, lines = _campaign(tmp_path, node, advance=600, start_block=2_000, max_runs=2)
    assert status == STATUS_COMPLETED
    assert [r["status"] for r in state["runs"]] == ["behind_head", "ok"]
    assert lines[0]["fault"]["error_type"] == "WindowAheadOfHead"
    assert _windows(state) == [(2_000, 2_100)]
    assert state["pending_resume"] is None


# --------------------------------------------------------------------------- budget


def test_campaign_ledger_refuses_run_beyond_cap(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    status, state, _ = _campaign(
        tmp_path, node, advance=600, start_block=1_000, max_runs=5, campaign_max_requests=80
    )
    campaign = tmp_path / "campaign"
    assert status == STATUS_BUDGET_EXHAUSTED
    assert len(state["runs"]) == 2 and _windows(state) == [(1_000, 1_500), (1_501, 2_100)]
    assert _reserved(campaign, 80) == 80
    assert sorted(p.name for p in (campaign / "runs").iterdir()) == [
        "0001-1000-1500",
        "0002-1501-2100",
    ]
    calls = len(node.calls)
    with pytest.raises(CampaignRefused, match="campaign_budget_exhausted"):
        _campaign(tmp_path, node, start_block=1_000, max_runs=9, campaign_max_requests=80)
    assert len(node.calls) == calls and _reserved(campaign, 80) == 80


def test_changed_campaign_cap_or_source_is_refused(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    _campaign(tmp_path, node, start_block=1_000, once=True, max_runs=5)
    with pytest.raises(ValueError, match="policy changed"):
        _campaign(tmp_path, node, once=True, max_runs=5, campaign_max_requests=9_999)
    with pytest.raises(CampaignRefused, match="rpc-url"):
        _campaign(tmp_path, node, once=True, max_runs=5, rpc_url="https://other.invalid/rpc")


# --------------------------------------------------------------------------- faults


def test_fault_resumes_once_on_same_ledger_then_continues(tmp_path: Path) -> None:
    node = ChainNode(1_500, fail={3: (429, b"slow down")})
    status, state, lines = _campaign(tmp_path, node, advance=600, start_block=1_000, max_runs=3)
    campaign = tmp_path / "campaign"
    assert status == STATUS_COMPLETED
    assert [line["status"] for line in lines] == ["faulted", "ok", "ok"]
    assert [line["resumed"] for line in lines] == [False, True, False]
    first = state["runs"][0]
    assert first["attempts"] == 2 and first["faults"][0]["error_type"] == "RateLimited"
    # The resumed run kept its pinned head/window although the chain advanced meanwhile.
    assert _windows(state) == [(1_000, 1_500), (1_501, 2_700)]
    run_dir = campaign / first["dir"]
    assert (run_dir / "panel.attempt-1.json").is_file()
    assert _run_ledger(run_dir) == first["requests_used"]
    assert _reserved(campaign) == 2 * 40  # a resume spends from the run's own reserved cap


def test_second_fault_after_resume_stops_campaign(tmp_path: Path) -> None:
    node = ChainNode(1_500, fail={3: (429, b"slow down"), 4: (503, b"")})
    status, state, lines = _campaign(tmp_path, node, advance=600, start_block=1_000, max_runs=9)
    campaign = tmp_path / "campaign"
    assert status == STATUS_STOPPED_FAULT
    assert "faulted again" in state["detail"]
    assert [line["status"] for line in lines] == ["faulted", "faulted"]
    assert state["last_to_block"] is None and len(state["runs"]) == 1
    assert node.calls == ["eth_getBlockByNumber", "eth_getLogs", "eth_getLogs", "eth_getLogs"]
    assert _run_ledger(campaign / state["runs"][0]["dir"]) == 4
    calls = len(node.calls)
    with pytest.raises(CampaignRefused, match="stopped_fault"):
        _campaign(tmp_path, node, start_block=1_000, max_runs=9)
    assert len(node.calls) == calls


def test_interrupted_run_without_panel_requires_operator(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    _campaign(tmp_path, node, start_block=1_000, once=True, max_runs=5)
    campaign = tmp_path / "campaign"
    state = json.loads((campaign / STATE_NAME).read_bytes())
    state["runs"].append({**state["runs"][0], "index": 2, "status": "in_progress"})
    (campaign / STATE_NAME).write_text(json.dumps(state))
    (campaign / "runs" / "0002-pending").mkdir()
    status, final, _ = _campaign(tmp_path, node, once=True, max_runs=5)
    assert status == STATUS_OPERATOR_REQUIRED
    assert "interrupted" in final["detail"]


# --------------------------------------------------------------------------- stop controls


def test_stop_file_prevents_any_run(tmp_path: Path) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "STOP").touch()
    node = ChainNode(1_500)
    status, state, _ = _campaign(tmp_path, node, start_block=1_000, max_runs=5)
    assert status == STATUS_STOPPED_BY_OPERATOR
    assert node.calls == [] and state["runs"] == [] and _reserved(campaign) == 0


def test_stop_file_between_runs(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    campaign = tmp_path / "campaign"
    status, state, _ = _campaign(
        tmp_path,
        node,
        advance=600,
        start_block=1_000,
        max_runs=5,
        interval_s=20,
        on_emit=lambda _: (campaign / "STOP").touch(),
    )
    assert status == STATUS_STOPPED_BY_OPERATOR
    assert len(state["runs"]) == 1 and _reserved(campaign) == 40
    (campaign / "STOP").unlink()
    status, state, _ = _campaign(tmp_path, node, start_block=1_000, once=True, max_runs=5)
    assert status == STATUS_ONCE and _windows(state) == [(1_000, 1_500), (1_501, 2_100)]


def test_termination_exits_after_current_run(tmp_path: Path) -> None:
    node = ChainNode(1_500)
    lines: list[Any] = []
    status, state, _ = _campaign(
        tmp_path,
        node,
        start_block=1_000,
        max_runs=5,
        on_emit=lines.append,
        should_terminate=lambda: bool(lines),
    )
    assert status == STATUS_TERMINATED and len(state["runs"]) == 1


def test_cli_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    campaign = tmp_path / "campaign"
    argv = [
        "--campaign-dir",
        str(campaign),
        "--rpc-url",
        URL,
        "--once",
        "--start-block",
        "1000",
        "--confirmations",
        "0",
        "--min-interval-ms",
        "0",
    ]
    assert main(argv, http_post=ChainNode(1_500)) == 0
    line = json.loads(capsys.readouterr().out.strip())
    assert (line["from_block"], line["to_block"], line["status"]) == (1_000, 1_500, "ok")
    bad_dir = tmp_path / "bad-url"
    assert main(["--campaign-dir", str(bad_dir), "--rpc-url", "http://" + HOST, "--once"]) == 2
    assert not bad_dir.exists()

    # --once returns exit 1 on a fault, then succeeds on resume at the next invocation.
    flaky_dir = tmp_path / "flaky"
    flaky_argv = [
        "--campaign-dir",
        str(flaky_dir),
        "--rpc-url",
        URL,
        "--once",
        "--start-block",
        "1000",
        "--confirmations",
        "0",
        "--min-interval-ms",
        "0",
    ]
    assert main(flaky_argv, http_post=ChainNode(1_500, fail={3: (429, b"slow down")})) == 1
    assert main(flaky_argv, http_post=ChainNode(1_500)) == 0
    assert (flaky_dir / "runs" / "0001-1000-1500" / "panel.json").is_file()
