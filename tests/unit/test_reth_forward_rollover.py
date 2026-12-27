"""Offline replay of the latest-head polls made while resuming a shadow window."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_live_shadow as shadow
from scripts.replay_reth_direct_quotes import Frame, SynchronousReceipts, _Evidence
from scripts.replay_reth_forward import replay_forward
from tests.unit import test_reth_shadow_monitor as live

HEIGHT = 26_700_101
PIN = multitick_ladder_plan(10**17, (10**15, 10**17), max_ticks_per_pool=8)["plan_sha256"]


def _capture(root: Path, name: str, heights: list[int], *, resume: Path | None = None) -> Path:
    out = root / name
    heads = [
        live._header(n, live.FEE_LOW) | {"transactions": [live._tx(n * 2), live._tx(n * 2 + 1)]}
        for n in heights
    ]
    node = live.FakeLiveNode(
        out,
        heads=heads,
        multicall_over={n: live._block_26694373_multicall_kwargs() for n in heights},
        max_requests=12,
    )
    rc = shadow.main(
        [
            "--panel",
            str(live._write_panel(root)),
            "--out-dir",
            str(out),
            "--rpc-url",
            live.RPC_URL,
            "--max-requests",
            "12",
            "--max-blocks",
            "1",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "1000000000000000,100000000000000000",
            "--probe-size-reth-wei",
            str(10**17),
            "--direct-quote-mode",
            "multitick",
            "--direct-quote-max-ticks-per-pool",
            "8",
            "--capture-burn-receipts",
            "--capture-natural-swaps",
            *(["--resume-safety", str(resume)] if resume is not None else []),
        ],
        http_post=node,
    )
    assert rc == 0
    path = out / shadow.REPORT_NAME
    report = json.loads(path.read_bytes())
    assert report["fault"] is None
    assert report["polls_made"] == len(heights)
    assert report["requests_used"] == len(node.calls) == 4 + len(heights)
    return path


@pytest.fixture
def windows(tmp_path: Path) -> tuple[Path, Path]:
    first = _capture(tmp_path, "first", [HEIGHT])
    second = _capture(
        tmp_path, "next", [HEIGHT, HEIGHT, HEIGHT + 1], resume=first.parent / JOURNAL_NAME
    )
    assert json.loads(second.read_bytes())["safety"]["blocks"] == 2
    return first, second


def _frames(path: Path, previous: Frame | None = None) -> list[Frame]:
    evidence = _Evidence(path, PIN)
    return list(evidence.frames({}, synchronous=SynchronousReceipts(), preceding=previous))


def test_resumed_shadow_keeps_repeat_polls_but_counts_only_new_heads(
    windows: tuple[Path, Path],
) -> None:
    first, second = windows
    combined = replay_forward(windows, PIN, require_natural_swaps=True)
    assert combined["capture_requests"] == 12
    assert combined["unobserved_blocks_between_windows"] == 0
    assert [window["blocks"] for window in combined["windows"]] == [1, 1]
    (parent,) = _frames(first)
    (child,) = _frames(second, parent)
    assert parent.transactions_sha256 == sha256_hex(
        canonical_json([live._tx(HEIGHT * 2), live._tx(HEIGHT * 2 + 1)])
    )
    assert (child.number, child.header_id, child.state_id, child.logs_id) == (HEIGHT + 1, 4, 5, 6)
    with pytest.raises(ValueError):
        _frames(second)
    with pytest.raises(ValueError):
        _frames(second, replace(parent, transactions_sha256=None))


def test_nonrepeated_independent_window_can_follow_a_gap(tmp_path: Path) -> None:
    first = _capture(tmp_path, "first", [HEIGHT])
    later = _capture(tmp_path, "later", [HEIGHT + 3])
    assert replay_forward([first, later], PIN)["unobserved_blocks_between_windows"] == 2


def _alter_response(path: Path, ident: int, change: dict[str, Any]) -> None:
    report = json.loads(path.read_bytes())
    entry = report["evidence"][ident - 1]
    response = path.parent / entry["response_path"]
    obj = json.loads(response.read_bytes())
    obj["result"].update(change)
    response.write_bytes(canonical_json(obj))
    entry["response_sha256"] = sha256_hex(response.read_bytes())
    path.write_bytes(canonical_json(build_shadow_report(report)))


@pytest.mark.parametrize(
    "change",
    [
        {"number": hex(HEIGHT - 1)},
        {"hash": live._bhash(17)},
        {"parentHash": live._bhash(18)},
        {"timestamp": hex(1_766_500_500)},
        {"baseFeePerGas": hex(live.FEE_HIGH)},
        {"transactions": [live._tx(HEIGHT * 2 + 1), live._tx(HEIGHT * 2)]},
    ],
)
def test_resumed_shadow_rejects_changed_repeat_poll(
    windows: tuple[Path, Path], change: dict[str, Any]
) -> None:
    first, second = windows
    _alter_response(second, 3, change)
    with pytest.raises(ValueError, match="regressed or conflicting shadow poll"):
        _frames(second, _frames(first)[0])


def test_resumed_shadow_rejects_jump_after_repeat_and_unaccounted_polls(
    windows: tuple[Path, Path],
) -> None:
    first, second = windows
    (previous,) = _frames(first)
    report = json.loads(second.read_bytes())
    report["polls_made"] -= 1
    second.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError, match="unaccounted shadow calls"):
        _frames(second, previous)
    _alter_response(second, 4, live._header(HEIGHT + 2, live.FEE_LOW))
    with pytest.raises(ValueError, match="nonconsecutive"):
        _frames(second, previous)
