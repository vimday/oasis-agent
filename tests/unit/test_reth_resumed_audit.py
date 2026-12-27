"""An interrupted continuation must prove the complete prefix of its original journal."""

import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.audit_reth_interrupted_forward import audit_interrupted, main
from scripts.replay_reth_forward import replay_forward
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_headers import _header
from tests.unit.test_reth_forward_rollover import HEIGHT, PIN
from tests.unit.test_reth_slot_replay import _capture


def test_cli_checks_ordered_history_without_adding_prior_blocks_or_requests(tmp_path: Path) -> None:
    first = _capture(tmp_path, [(0, 0)])
    middle = _capture(tmp_path, [(100, 0), (15_200, 1)], previous=first)
    directory = tmp_path / "final"
    directory.mkdir()
    failed = _capture(directory, [(27_200, 2), (39_200, None)], previous=first)
    before = {p: sha256_hex(p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}
    out = tmp_path / "audit.json"
    assert (
        main(
            [
                "--preceding-window",
                str(first),
                "--preceding-window",
                str(middle),
                "--shadow",
                str(failed),
                "--expected-direct-plan-sha256",
                PIN,
                "--expected-blocks",
                "2",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    result = json.loads(out.read_bytes())
    assert [w["shadow_file_sha256"] for w in result["preceding_windows"]] == [
        before[first],
        before[middle],
    ]
    assert result["capture_requests"] == 6
    assert result["observed_blocks"] == result["scan"]["blocks"] == result["missing_blocks"] == 1
    assert result["from_block"] == result["to_block"] == HEIGHT + 2
    assert result["http_status"] == 408
    assert result["guard_status"] == "locked"
    assert result["requests_used"] == 0
    assert result["acceptance_evaluated"] is result["counts_toward_5bps_gate"] is False
    assert "direct_quote_validation" not in result and "natural_quote_validation" not in result
    assert result.pop("report_sha256") == sha256_hex(canonical_json(result))
    assert before == {
        p: sha256_hex(p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file() and p != out
    }
    for prefix in ([], [first], [middle], [middle, first], [first, first], [first, failed]):
        with pytest.raises(ValueError):
            audit_interrupted(failed, PIN, expected_blocks=2, preceding_windows=prefix)
    with pytest.raises(ValueError):
        audit_interrupted(middle, PIN, expected_blocks=2, preceding_windows=[first])
    with pytest.raises(ValueError):
        replay_forward([first, middle, failed], PIN)


@pytest.mark.parametrize("defect", ["none", "timing", "bytes", "journal", "plan"])
def test_terminal_repoll_requires_an_intact_prior_window(tmp_path: Path, defect: str) -> None:
    first = _capture(tmp_path, [(0, 0)])
    failed = _capture(tmp_path, [(100, 0), (15_200, 1), (27_200, None)], previous=first)
    if defect == "none":
        audit = audit_interrupted(failed, PIN, expected_blocks=2, preceding_windows=[first])
        assert audit["slot_poll"]["repeated_polls"] == 1
        assert audit["slot_poll"]["failed_polls"] == 1
        return
    report = json.loads(first.read_bytes())
    if defect == "timing":
        # Each isolated window still brackets its own reservations.
        report["retrieved_at"] = json.loads(failed.read_bytes())["retrieved_at"]
        first.write_bytes(canonical_json(build_shadow_report(report)))
    elif defect == "bytes":
        (first.parent / report["evidence"][0]["response_path"]).write_bytes(b"{}")
    elif defect == "journal":
        (first.parent / JOURNAL_NAME).unlink()
    else:
        report["config"]["direct_quote_plan"]["plan_sha256"] = "0" * 64
        first.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        audit_interrupted(failed, PIN, expected_blocks=2, preceding_windows=[first])


def test_adjacent_independent_journals_cannot_be_spliced(tmp_path: Path) -> None:
    first = _capture(tmp_path, [(0, 0)])
    independent = tmp_path / "other"
    independent.mkdir()
    failed = _capture(independent, [(15_200, 1), (27_200, None)])
    assert "preceding_windows" not in audit_interrupted(failed, PIN, expected_blocks=2)
    with pytest.raises(ValueError, match="one original safety journal"):
        audit_interrupted(failed, PIN, expected_blocks=2, preceding_windows=[first])


def test_prefix_uses_the_terminal_header_verification_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _header(number=HEIGHT)
    end = _header(number=HEIGHT + 1, parent=start["hash"])

    def headers(number: int, _fee: int) -> dict[str, Any]:
        return start | {"extraData": "0x11"} if number == HEIGHT else end

    monkeypatch.setattr(live, "_header", headers)
    first = _capture(tmp_path, [(0, 0)])
    failed = _capture(tmp_path, [(15_200, 1), (27_200, None)], previous=first)
    assert audit_interrupted(failed, PIN, expected_blocks=2, preceding_windows=[first])
    with pytest.raises(ValueError):
        audit_interrupted(
            failed, PIN, expected_blocks=2, preceding_windows=[first], verify_mainnet_headers=True
        )
