"""Check adjacent report clocks and the second-resolution admission inside each RPC span."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json
from scripts import run_reth_burn_live_shadow as shadow
from scripts.audit_reth_interrupted_forward import audit_interrupted
from scripts.replay_reth_direct_quotes import SynchronousReceipts, _Evidence
from scripts.replay_reth_forward import _read_capture, replay_forward
from scripts.reth_forward_journal import ForwardJournal
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick
from tests.unit.test_reth_forward_rollover import PIN
from tests.unit.test_reth_slot_replay import _capture


@pytest.mark.parametrize("interrupted", [False, True])
def test_adjacent_reservations_cannot_excuse_overlapping_session_clocks(
    tmp_path: Path, interrupted: bool
) -> None:
    first = _capture(tmp_path, [(500, 0)])
    polls: list[tuple[int, int | None]] = [(900, 0), (15_200, 1)]
    if interrupted:
        polls.append((27_200, None))
    second = _capture(tmp_path, polls, previous=first)

    def replay() -> dict[str, Any]:
        if interrupted:
            return audit_interrupted(second, PIN, expected_blocks=2, preceding_windows=[first])
        return replay_forward(
            [first, second],
            PIN,
            expected_contiguous_blocks=2,
            expected_slot_poll_ms=(3200, 2000),
            minimum_timely_bps=10_000,
        )

    assert replay()["requests_used"] == 0  # The boundary can occur in the same UTC second.
    report = json.loads(first.read_bytes())
    report["retrieved_at"] = json.loads(second.read_bytes())["retrieved_at"]
    first.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError, match="overlapping"):
        replay()


@pytest.mark.parametrize(
    ("polls", "shift", "valid"),
    [
        ([(999, 0)], 0, True),
        ([(999, 0)], 1, False),
        ([(999, 0), (15_999, 1)], 16, False),
        ([(999, 0), (15_999, 0), (18_000, 1)], 15, True),
        ([(999, 0), (15_999, 0), (18_000, 1)], 16, False),
        ([(999, 0), (15_999, None)], 15, True),
        ([(999, 0), (15_999, None)], 16, False),
    ],
)
def test_admission_must_precede_the_very_next_poll_or_report_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    polls: list[tuple[int, int | None]],
    shift: int,
    valid: bool,
) -> None:
    original = shadow.run_live_shadow

    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        now: Callable[[], datetime] = kwargs["now"]
        node = kwargs["http_post"]
        shifted = False

        def skew_once() -> datetime:
            nonlocal shifted
            if len(node.calls) == 5 and not shifted:
                # Retain the real guard history, including the skewed first admission.
                shifted = True
                return now() + timedelta(seconds=shift)
            return now()

        kwargs["now"] = skew_once
        return original(*args, **kwargs)

    monkeypatch.setattr(shadow, "run_live_shadow", run)
    path = _capture(tmp_path, polls)

    def replay() -> dict[str, Any]:
        if polls[-1][1] is None:
            return audit_interrupted(path, PIN, expected_blocks=2)
        return replay_forward([path], PIN)

    if valid:
        assert replay()["requests_used"] == 0
    else:
        with pytest.raises(ValueError, match="admission"):
            replay()


def test_admission_cannot_precede_the_last_manager_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = shadow.run_live_shadow

    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        clock, node = kwargs["clock"], kwargs["http_post"]
        # The manager query is reserved one second after the burn logs.
        floor = clock() + 1000
        kwargs["clock"] = lambda: max(clock(), floor) if len(node.calls) >= 4 else clock()
        return original(*args, **kwargs)

    monkeypatch.setattr(shadow, "run_live_shadow", run)
    path = _capture(tmp_path, [(0, 0), (15_200, 1)], slot=False)
    with pytest.raises(ValueError, match="admission"):
        replay_forward([path], PIN)


def test_publication_bound_is_the_first_log_reservation_not_the_quote_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absolute = shadow._quote_time_ms
    with monkeypatch.context() as scope:
        scope.setattr(shadow, "_quote_time_ms", lambda value: absolute(value) - 25)
        path = _capture_multitick(tmp_path, natural="swaps", discovery="bitmap")
    history = ForwardJournal()
    frames, *_ = _read_capture(
        _Evidence(path, MULTITICK_PIN), SynchronousReceipts(), journal=history
    )
    history.verify()
    assert all(frame.published_by_ms == frame.quoted_at_ms + 25 for frame in frames)
