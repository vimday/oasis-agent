"""Synthetic mainnet slot cadence with retained evidence, STOP and failure boundaries."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_burn_live_shadow as monitor
from scripts.reth_slot_poll import parse_slot_poll, wait_for_poll
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_replay import _multitick_state_and_ticks

POLICY = {"schema": "reth_slot_poll.v1", "slot_ms": 12000, "offset_ms": 3200, "repeat_ms": 2000}


@pytest.mark.parametrize("after_commit", [True, False])
def test_stop_race_preserves_committed_reservations_without_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_commit: bool
) -> None:
    (tmp_path / "rpc").mkdir()
    policy = BudgetPolicy(monitor.SOURCE_ALIAS, 2, 0)
    with RpcBudget(tmp_path / monitor.LEDGER_NAME, (policy,)):
        pass
    stop = tmp_path / monitor.STOP_FILE_NAME
    original = Path.write_bytes

    def write_request(path: Path, data: bytes) -> int:
        result = original(path, data)
        if after_commit and path.suffix == ".request":
            stop.touch()
        return result

    def clock() -> int:
        if not after_commit:
            stop.touch()
        return 2000

    monkeypatch.setattr(Path, "write_bytes", write_request)
    rpc = monitor._ShadowRpc(
        tmp_path,
        live.RPC_URL,
        policy,
        lambda *_: pytest.fail("unexpected RPC after STOP"),
        clock,
        lambda _: None,
    )
    with pytest.raises(monitor.ShadowMonitorFault) as exc:
        rpc.call("chain_id", "eth_chainId", [])
    assert exc.value.error_type == "StopRequested" and stop.exists()
    assert rpc.used() == rpc.count == len(rpc.evidence) == int(after_commit)
    if after_commit:
        assert rpc.evidence[0]["status_code"] == 0
        assert (tmp_path / rpc.evidence[0]["response_path"]).read_bytes() == b""


@pytest.mark.parametrize(
    "change",
    [
        {"offset_ms": True},
        {"slot_ms": 12000.0},
        {"repeat_ms": False},
        {"repeat_ms": 0},
        {"repeat_ms": 12001},
        {"offset_ms": -1},
        {"offset_ms": 6001},
        {"slot_ms": 11000},
        {"extra": 0},
        {"schema": "v0"},
    ],
)
def test_slot_policy_fails_closed(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_slot_poll(POLICY | change)


def test_wait_rejects_stalled_or_reversed_clocks() -> None:
    for nxt in (200, 199):
        ticks = iter((200, nxt))
        with pytest.raises(ValueError, match="clock"):
            wait_for_poll(1200, ticks.__next__, lambda _: None, lambda: False)


@pytest.mark.parametrize("end", ["complete", "stop", "408", "429"])
def test_slot_capture_is_one_shot_and_wakes_for_stop(tmp_path: Path, end: str) -> None:
    out = tmp_path / "forward"
    state, ticks, _ = _multitick_state_and_ticks()
    heights = [26_710_000, 26_710_001]
    first, second = [{**live._header(h, 10**8), "transactions": []} for h in heights]
    heads = [first, first, second]
    node = live.FakeLiveNode(
        out,
        heads=heads,
        multicall_over=dict.fromkeys(heights, state),
        max_requests=24,
        min_interval_ms=350,
        tick_liquidity_by_venue=ticks,
    )
    start = int(first["timestamp"], 16) * 1000
    current = start + 2200
    polls = []

    def advance(seconds: float) -> None:
        nonlocal current
        current += round(seconds * 1000)
        if end == "stop" and current >= start + 6000:
            (out / monitor.STOP_FILE_NAME).touch()

    def now() -> datetime:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=current)

    def fake(url: str, body: bytes) -> tuple[int, bytes]:
        call = json.loads(body)
        if call["method"] == "eth_getBlockByNumber":
            polls.append(current - start)
            if len(polls) > 1 and end in ("408", "429"):
                return int(end), b"timeout"
        return node(url, body)

    report = monitor.run_live_shadow(
        live._write_panel(tmp_path),
        out,
        rpc_url=live.RPC_URL,
        max_blocks=2,
        max_requests=24,
        poll_interval_s=2,
        slot_poll_offset_ms=3200,
        min_interval_ms=350,
        pricing_mode="block",
        capture_direct_quotes=True,
        capture_burn_receipts=True,
        capture_natural_swaps=True,
        direct_quote_mode="multitick",
        direct_quote_sizes_wei=NATURAL_SIZES_WEI,
        probe_size_reth_wei=10**17,
        direct_quote_max_ticks_per_pool=16,
        bitmap_refresh_blocks=1,
        bitmap_words_per_venue=4,
        bitmap_max_ticks_per_venue=16,
        bitmap_ekubo_steps=16,
        enable_split_routing=False,
        read_adjacent_ticks=False,
        http_post=fake,
        clock=lambda: current,
        now=now,
        emit_line=lambda _: None,
        sleep=advance,
    )
    assert report["config"]["slot_poll"] == POLICY
    if end == "complete":
        assert polls[1:] == [15200, 17200]
        assert report["stop_reason"] == "max_blocks_reached" and report["requests_used"] == 14
    elif end == "stop":
        assert len(polls) == 1 and report["stop_reason"] == "stop_file"
        assert current - start <= 6250 and report["requests_used"] == 7
    else:
        assert len(polls) == 2 and report["requests_used"] == 8
        assert report["fault"]["stage"] == "poll_head"
        assert report["evidence"][-1]["status_code"] == int(end)
        assert report["safety"]["status"] == "locked"
