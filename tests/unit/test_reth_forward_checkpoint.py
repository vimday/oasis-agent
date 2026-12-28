"""Exercise publication boundaries with a synthetic node and temporary output only."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME, SAFETY_NAME
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json
from scripts import run_reth_burn_live_shadow as monitor
from scripts.replay_reth_forward import replay_forward
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_replay import _multitick_state_and_ticks
from tests.unit.test_reth_slot_replay import _capture

_PIN = multitick_ladder_plan(10**17, NATURAL_SIZES_WEI, max_ticks_per_pool=8)["plan_sha256"]


def _run(root: Path, *, fail_poll: bool = False, resume: Path | None = None) -> dict[str, Any]:
    out = root / ("shadow" if resume is None else "resumed")
    state, ticks, _ = _multitick_state_and_ticks()
    heights = range(26_710_000, 26_710_003)
    heads = [{**live._header(h, 10**8), "transactions": []} for h in heights]
    node = live.FakeLiveNode(
        out,
        heads=heads,
        multicall_over=dict.fromkeys(heights, state),
        max_requests=24,
        tick_liquidity_by_venue=ticks,
        fail_on_call={8: (408, b"synthetic timeout")} if fail_poll else None,
    )
    clock = int(heads[0]["timestamp"], 16) * 1000

    def transport(url: str, body: bytes) -> tuple[int, bytes]:
        nonlocal clock
        status, result = node(url, body)
        if status == 200 and json.loads(body)["method"] == "eth_getBlockByNumber":
            clock = int(json.loads(result)["result"]["timestamp"], 16) * 1000
        clock += 100
        return status, result

    result = monitor.run_live_shadow(
        live._write_panel(root),
        out,
        rpc_url=live.RPC_URL,
        resume_safety=resume,
        max_blocks=len(heads),
        max_requests=24,
        min_interval_ms=0,
        poll_interval_s=0,
        pricing_mode="block",
        capture_direct_quotes=True,
        capture_burn_receipts=True,
        capture_natural_swaps=True,
        direct_quote_mode="multitick",
        direct_quote_sizes_wei=NATURAL_SIZES_WEI,
        probe_size_reth_wei=10**17,
        direct_quote_max_ticks_per_pool=8,
        bitmap_refresh_blocks=1,
        bitmap_words_per_venue=2,
        bitmap_max_ticks_per_venue=8,
        bitmap_ekubo_steps=8,
        enable_split_routing=False,
        read_adjacent_ticks=False,
        http_post=transport,
        clock=lambda: clock,
        now=lambda: datetime.fromtimestamp(clock / 1000, UTC),
        emit_line=lambda _: None,
    )
    assert not (out / monitor.PENDING_WINDOW).exists()
    assert result["requests_used"] == len(node.calls)
    assert (out / monitor.REPORT_NAME).read_bytes() == canonical_json(build_shadow_report(result))
    assert (out / SAFETY_NAME).read_bytes() == canonical_json(result["safety"])
    return result


def test_each_snapshot_is_sealed_and_only_last_is_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "shadow"
    original = os.replace
    snapshots: list[tuple[int, str]] = []

    def record(source: str, target: Path) -> None:
        if target == out / monitor.REPORT_NAME:
            data = Path(source).read_bytes()
            report = json.loads(data)
            assert data == canonical_json(build_shadow_report(report))
            snapshots.append((len(report["blocks"]), report["stop_reason"]))
        original(source, target)

    monkeypatch.setattr(os, "replace", record)
    result = _run(tmp_path)
    assert snapshots == [(1, "in_progress"), (2, "in_progress"), (3, "max_blocks_reached")]
    assert result["fault"] is None and result["requests_used"] == 19
    replay_forward([out / monitor.REPORT_NAME], _PIN, expected_contiguous_blocks=3)


@pytest.mark.parametrize("fail_poll", [False, True])
def test_stop_during_terminal_write_cannot_publish_success_or_mask_prior_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_poll: bool
) -> None:
    out = tmp_path / "shadow"
    original = os.replace
    published: list[str] = []
    writes = 0

    def stop(source: str, target: Path) -> None:
        nonlocal writes
        if target == out / SAFETY_NAME:
            writes += 1
            if writes == (2 if fail_poll else 3):
                (out / monitor.STOP_FILE_NAME).touch()
        if target == out / monitor.REPORT_NAME:
            published.append(json.loads(Path(source).read_bytes())["stop_reason"])
        original(source, target)

    monkeypatch.setattr(os, "replace", stop)
    result = _run(tmp_path, fail_poll=fail_poll)
    assert "max_blocks_reached" not in published
    if fail_poll:
        assert result["fault"] == {
            "stage": "poll_head",
            "error_type": "HttpStatus",
            "detail": "HTTP 408",
        }
        assert result["safety"]["status"] == "locked" and result["requests_used"] == 8
    else:
        assert result["stop_reason"] == "stop_file" and result["fault"] is None
        assert result["safety"]["status"] == "stopped" and result["requests_used"] == 19
    with pytest.raises(ValueError):
        replay_forward([out / monitor.REPORT_NAME], _PIN)


@pytest.mark.parametrize("name", [SAFETY_NAME, monitor.REPORT_NAME])
@pytest.mark.parametrize("at_write", [2, 3])
def test_write_failure_lock_persists_without_rpc_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, at_write: int
) -> None:
    out = tmp_path / "shadow"
    original = os.replace
    writes = 0

    def fail_once(source: str, target: Path) -> None:
        nonlocal writes
        if target == out / name:
            writes += 1
            if writes == at_write:
                raise OSError("synthetic interruption")
        original(source, target)

    monkeypatch.setattr(os, "replace", fail_once)
    result = _run(tmp_path)
    assert result["stop_reason"] == "fault:ReportWriteError"
    assert result["safety"]["status"] == "locked"
    assert result["requests_used"] == 1 + 6 * at_write
    with pytest.raises(ValueError):
        replay_forward([out / monitor.REPORT_NAME], _PIN)


def test_failed_write_preserves_earlier_http_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "shadow"
    original = os.replace
    failed = False

    def fail_once(source: str, target: Path) -> None:
        nonlocal failed
        if (
            target == out / monitor.REPORT_NAME
            and not failed
            and json.loads(Path(source).read_bytes())["fault"]
        ):
            failed = True
            raise OSError("synthetic interruption")
        original(source, target)

    monkeypatch.setattr(os, "replace", fail_once)
    result = _run(tmp_path, fail_poll=True)
    assert failed and result["requests_used"] == 8
    assert result["safety"]["status"] == "locked"
    assert result["fault"] == {
        "stage": "poll_head",
        "error_type": "HttpStatus",
        "detail": "HTTP 408",
    }


def test_persistent_failure_keeps_last_in_progress_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "shadow"
    original = os.replace
    writes = 0

    def fail(source: str, target: Path) -> None:
        nonlocal writes
        if target == out / monitor.REPORT_NAME:
            writes += 1
            if writes >= 3:
                raise OSError("persistent interruption")
        original(source, target)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="persistent interruption"):
        _run(tmp_path)
    assert writes == 4
    assert (out / monitor.PENDING_WINDOW).is_file()
    assert json.loads((out / SAFETY_NAME).read_bytes())["status"] == "locked"
    assert json.loads((out / monitor.REPORT_NAME).read_bytes())["stop_reason"] == "in_progress"
    with pytest.raises(ValueError):
        replay_forward([out / monitor.REPORT_NAME], _PIN)


def _crash_after_first_snapshot(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    original = monitor._write_report

    def crash(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(monitor, "_write_report", crash)
        with pytest.raises(SystemExit):
            _run(root)
    return root / "shadow" / monitor.REPORT_NAME


@pytest.mark.parametrize("downgrade", [False, True])
def test_shortened_checkpoint_cannot_be_resealed_as_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downgrade: bool
) -> None:
    path = _crash_after_first_snapshot(tmp_path, monkeypatch)
    report = json.loads(path.read_bytes())
    assert report["stop_reason"] == "in_progress" and len(report["blocks"]) == 1
    report["config"]["max_blocks"] = 1
    report["stop_reason"] = "max_blocks_reached"
    if downgrade:
        report["config"].pop("window_evidence_schema", None)
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError, match="admission contradicts"):
        replay_forward([path], _PIN)


def test_unsealed_window_cannot_spend_on_a_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _crash_after_first_snapshot(tmp_path, monkeypatch)
    original = path.parent / JOURNAL_NAME
    before = original.read_bytes()

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("an interrupted window must not start another request")

    monkeypatch.setattr(live.FakeLiveNode, "__call__", forbidden)
    with pytest.raises(ValueError, match="unfinished"):
        _run(tmp_path, resume=original)
    assert original.read_bytes() == before
    assert not (tmp_path / "resumed" / monitor.LEDGER_NAME).exists()


def test_unfinished_resume_is_latched_at_the_original_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _capture(tmp_path, [(0, 0)])
    original = monitor._write_report

    def crash(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(monitor, "_write_report", crash)
        with pytest.raises(SystemExit):
            _capture(tmp_path, [(15_200, 1), (27_200, 2)], previous=first)
    assert (first.parent / monitor.PENDING_WINDOW).is_file()
    assert not (tmp_path / "next" / monitor.PENDING_WINDOW).exists()
    with pytest.raises(ValueError, match="unfinished"):
        _run(tmp_path, resume=first.parent / JOURNAL_NAME)
