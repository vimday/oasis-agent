"""Verify slot and repeated-head reservations on synthetic forward captures."""

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json
from scripts import run_reth_burn_live_shadow as shadow
from scripts.audit_reth_interrupted_forward import audit_interrupted
from scripts.replay_reth_forward import replay_forward
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick
from tests.unit.test_reth_forward_rollover import HEIGHT, PIN

POLICY = {"schema": "reth_slot_poll.v1", "slot_ms": 12000, "offset_ms": 3200, "repeat_ms": 2000}


def _declare(path: Path, policy: object) -> None:
    report = json.loads(path.read_bytes())
    report["config"]["slot_poll"] = policy
    path.write_bytes(canonical_json(build_shadow_report(report)))


def _capture(
    root: Path,
    polls: Sequence[tuple[int, int | None]],
    *,
    previous: Path | None = None,
    missed_slot: bool = False,
    slot: bool = True,
    second_head_skew_s: int = 0,
) -> Path:
    """Drive fixed reservation times without rewriting a ledger. None means terminal 408."""
    out = root / ("next" if previous else "first")
    headers = []
    first_ts = int(live._header(HEIGHT, live.FEE_LOW)["timestamp"], 16)
    for _, step in polls:
        if step is not None:
            timestamp = first_ts + 12 * (step + int(missed_slot and step > 0))
            if step == 1:
                timestamp += second_head_skew_s
            headers.append(
                live._header(HEIGHT + step, live.FEE_LOW)
                | {"transactions": [], "timestamp": hex(timestamp)}
            )
    failed = polls[-1][1] is None
    heights = {int(h["number"], 16) for h in headers}
    blocks = len(heights) - int(previous is not None and HEIGHT in heights)
    node = live.FakeLiveNode(
        out,
        heads=headers,
        multicall_over={n: live._block_26694373_multicall_kwargs() for n in heights},
        fail_on_call={1 + len(polls) + 3 * blocks: (408, b"timeout")} if failed else {},
    )
    times = iter(first_ts * 1000 + stamp for stamp, _ in polls)
    clock_ms = next(times)

    def advance(_: float) -> None:
        nonlocal clock_ms
        clock_ms = next(times)

    result = shadow.run_live_shadow(
        live._write_panel(root),
        out,
        max_blocks=blocks + int(failed),
        rpc_url=live.RPC_URL,
        http_post=node,
        clock=lambda: clock_ms,
        now=lambda: datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=clock_ms),
        sleep=advance,
        poll_interval_s=2,
        slot_poll_offset_ms=3200 if slot else None,
        min_interval_ms=0,
        pricing_mode="block",
        capture_burn_receipts=True,
        capture_natural_swaps=True,
        capture_direct_quotes=True,
        direct_quote_mode="multitick",
        direct_quote_sizes_wei=(10**15, 10**17),
        direct_quote_max_ticks_per_pool=8,
        probe_size_reth_wei=10**17,
        resume_safety=previous.parent / JOURNAL_NAME if previous else None,
        emit_line=lambda _: None,
    )
    assert result["stop_reason"] == ("fault:HttpStatus" if failed else "max_blocks_reached")
    return out / shadow.REPORT_NAME


def test_slot_claim_requires_evidence_even_when_all_raw_heads_are_correct(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0), (15_199, 1)], slot=False)
    legacy = replay_forward([path], PIN)
    assert "slot_poll" not in legacy["windows"][0]
    _declare(path, POLICY)
    with pytest.raises(ValueError, match="slot"):
        replay_forward([path], PIN)


@pytest.mark.parametrize("policy", [None, {}, POLICY | {"offset_ms": True}])
def test_malformed_optional_policy_is_not_a_legacy_capture(tmp_path: Path, policy: object) -> None:
    path = _capture(tmp_path, [(0, 0)])
    _declare(path, policy)
    with pytest.raises(ValueError):
        replay_forward([path], PIN)


def test_slot_claim_requires_the_producer_natural_scan_mode(tmp_path: Path) -> None:
    path = _capture_multitick(tmp_path, last=1)
    _declare(path, POLICY)
    with pytest.raises(ValueError, match="slot"):
        replay_forward([path], MULTITICK_PIN)


def test_slot_offset_is_measured_from_block_time_instead_of_previous_poll(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(11_800, 0), (15_500, 1)])
    info = replay_forward([path], PIN)["windows"][0]["slot_poll"]
    assert info["minimum_poll_interval_ms"] == 3700
    assert info["minimum_slot_offset_ms"] == 3500
    assert info["minimum_schedule_margin_ms"] == 300


def test_slot_timing_follows_each_new_header_after_a_missed_slot(tmp_path: Path) -> None:
    polls = [(0, 0), (15_200, 0), (17_200, 0), (25_000, 1), (39_200, 2)]
    path = _capture(tmp_path, polls, missed_slot=True)
    result = replay_forward([path], PIN, expected_contiguous_blocks=3)
    assert result["windows"][0]["slot_poll"] == {
        **POLICY,
        "blocks": 3,
        "polls": 5,
        "repeated_polls": 2,
        "failed_polls": 0,
        "minimum_poll_interval_ms": 2000,
        "minimum_repeat_interval_ms": 2000,
        "minimum_slot_offset_ms": 3200,
        "minimum_schedule_margin_ms": 0,
    }
    _declare(path, POLICY | {"repeat_ms": 2001})
    with pytest.raises(ValueError, match="slot"):
        replay_forward([path], PIN)


@pytest.mark.parametrize("split", [False, True])
def test_slot_replay_rejects_partial_slots_between_adjacent_heads(
    tmp_path: Path, split: bool
) -> None:
    if split:
        first = _capture(tmp_path, [(0, 0)])
        second = _capture(tmp_path, [(15_200, 1)], previous=first, second_head_skew_s=1)
        paths = [first, second]
    else:
        paths = [_capture(tmp_path, [(0, 0), (15_200, 1)], second_head_skew_s=1)]
    with pytest.raises(ValueError, match="slot"):
        replay_forward(paths, PIN, expected_contiguous_blocks=2)


def test_legacy_capture_keeps_its_original_timestamp_rules(tmp_path: Path) -> None:
    path = _capture(tmp_path, [(0, 0), (15_200, 1)], slot=False, second_head_skew_s=1)
    result = replay_forward([path], PIN, expected_contiguous_blocks=2)
    assert result["observation"]["parent_child_pairs"] == 1
    assert "slot_poll" not in result["windows"][0]


def test_resumed_first_poll_is_free_but_subsequent_duplicates_must_wait(tmp_path: Path) -> None:
    first = _capture(tmp_path, [(0, 0)])
    second = _capture(tmp_path, [(100, 0), (2100, 0), (14_000, 1)], previous=first)
    left, right = replay_forward([first, second], PIN)["windows"]
    assert left["slot_poll"]["minimum_poll_interval_ms"] is None
    assert left["slot_poll"]["minimum_schedule_margin_ms"] is None
    assert right["slot_poll"]["repeated_polls"] == 2
    assert right["slot_poll"]["minimum_repeat_interval_ms"] == 2000
    assert right["slot_poll"]["minimum_slot_offset_ms"] is None
    _declare(second, POLICY | {"repeat_ms": 2001})
    with pytest.raises(ValueError, match="slot"):
        replay_forward([first, second], PIN)


@pytest.mark.parametrize("repeat", [False, True])
def test_interrupted_audit_includes_failed_poll_reservation(tmp_path: Path, repeat: bool) -> None:
    polls: list[tuple[int, int | None]] = [(0, 0)]
    if repeat:
        polls.append((15_200, 0))
    polls.append((17_200 if repeat else 15_200, None))
    path = _capture(tmp_path, polls)
    info = audit_interrupted(path, PIN, expected_blocks=2)["slot_poll"]
    assert info["polls"] == len(polls)
    assert info["repeated_polls"] == int(repeat)
    assert info["failed_polls"] == 1
    assert info["minimum_schedule_margin_ms"] == 0
    assert info["minimum_repeat_interval_ms"] == (2000 if repeat else None)
    _declare(path, POLICY | ({"repeat_ms": 2001} if repeat else {"offset_ms": 3201}))
    with pytest.raises(ValueError, match="slot"):
        audit_interrupted(path, PIN, expected_blocks=2)
