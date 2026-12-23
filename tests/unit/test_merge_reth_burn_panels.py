"""Offline tests for scripts/merge_reth_burn_panels.py (panels from synthetic campaigns)."""

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import compute_panel_sha256, load_burn_panel
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.merge_reth_burn_panels import MANIFEST_NAME, MergeRefused, _dedupe, main, run_merge
from tests.unit.test_reth_burn_forward_campaign import URL, ChainNode, _campaign


@pytest.fixture
def campaign(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    _, state, _ = _campaign(tmp_path, ChainNode(1_500), advance=600, start_block=1_000, max_runs=3)
    return tmp_path / "campaign", state


def _panel_path(campaign_dir: Path, state: dict[str, Any], index: int) -> Path:
    return campaign_dir / state["runs"][index]["dir"] / "panel.json"


def _rewrite(src: Path, dst_dir: Path, mutate: Callable[[dict[str, Any]], None]) -> Path:
    shutil.copytree(src.parent, dst_dir)
    path = dst_dir / "panel.json"
    panel = json.loads(path.read_bytes())
    mutate(panel)
    panel["panel_sha256"] = compute_panel_sha256(panel)
    path.write_bytes(canonical_json(panel))
    return path


def test_merge_campaign_is_contiguous_and_loads(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    out = tmp_path / "merged" / "panel.json"
    manifest = run_merge(out, campaign_dir=campaign_dir)
    merged = load_burn_panel(out)
    inputs = [load_burn_panel(_panel_path(campaign_dir, state, i)) for i in range(3)]
    assert (merged.from_block, merged.to_block) == (1_000, 2_700)
    assert merged.head_block == max(p.head_block for p in inputs)
    assert merged.requests_used == sum(p.requests_used for p in inputs)
    assert len(merged.burns) == sum(len(p.burns) for p in inputs) == 35
    assert len(merged.receipts) == sum(len(p.receipts) for p in inputs)
    assert merged.fault is None and merged.trace_probe.status == "skipped"
    raw = json.loads(out.read_bytes())
    assert [e["id"] for e in raw["evidence"]] == list(range(1, merged.evidence_count + 1))
    for entry in raw["evidence"]:
        assert (
            sha256_hex((out.parent / entry["request_path"]).read_bytes())
            == (entry["request_sha256"])
        )
        assert (
            sha256_hex((out.parent / entry["response_path"]).read_bytes())
            == (entry["response_sha256"])
        )
    assert raw["execution_eligible"] is False and raw["release_permitted"] is False
    on_disk = json.loads((out.parent / MANIFEST_NAME).read_bytes())
    assert on_disk == manifest and manifest["gaps"] == []
    assert manifest["merged_panel_sha256"] == merged.panel_sha256
    assert [i["panel_sha256"] for i in manifest["inputs"]] == [p.panel_sha256 for p in inputs]
    assert manifest["inputs"][0]["file_sha256"] == sha256_hex(
        _panel_path(campaign_dir, state, 0).read_bytes()
    )
    with pytest.raises(FileExistsError):
        run_merge(out, campaign_dir=campaign_dir)


def test_gaps_rejected_unless_allowed(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    panels = [_panel_path(campaign_dir, state, i) for i in (2, 0)]
    with pytest.raises(MergeRefused, match="gapped"):
        run_merge(tmp_path / "a" / "panel.json", panel_paths=panels)
    assert not (tmp_path / "a").exists()
    manifest = run_merge(tmp_path / "b" / "panel.json", panel_paths=panels, allow_gaps=True)
    assert manifest["gaps"] == [{"from_block": 1_501, "to_block": 2_100}]
    assert load_burn_panel(tmp_path / "b" / "panel.json").from_block == 1_000


def test_overlap_and_conflicting_duplicates_fail_closed(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    first = _panel_path(campaign_dir, state, 0)
    duplicate_burn = json.loads(first.read_bytes())["burns"][-1]  # block 1500

    def overlap(panel: dict[str, Any]) -> None:
        panel["from_block"] = 1_450
        panel["burns"].insert(0, dict(duplicate_burn))

    def conflict(panel: dict[str, Any]) -> None:
        overlap(panel)
        panel["burns"][0]["reth_wei"] = "1"

    second = _panel_path(campaign_dir, state, 1)
    same = _rewrite(second, tmp_path / "same", overlap)
    with pytest.raises(MergeRefused, match="overlapping"):
        run_merge(tmp_path / "o1" / "panel.json", panel_paths=[first, same])
    changed = _rewrite(second, tmp_path / "changed", conflict)
    with pytest.raises(MergeRefused, match="conflicting duplicate burn"):
        run_merge(tmp_path / "o2" / "panel.json", panel_paths=[first, changed])


def test_faulted_input_and_supported_trace_are_carried(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    tx_hash = "0x" + "12" * 32

    def faulted(panel: dict[str, Any]) -> None:
        panel["fault"] = {"stage": "receipts", "error_type": "RateLimited", "detail": "HTTP 429"}
        panel["trace_probe"] = {
            "status": "supported",
            "tx_hash": tx_hash,
            "coinbase_transfer_wei": "5",
            "detail": "callTracer supported",
        }

    second = _rewrite(_panel_path(campaign_dir, state, 1), tmp_path / "faulted", faulted)
    out = tmp_path / "m" / "panel.json"
    run_merge(out, panel_paths=[_panel_path(campaign_dir, state, 0), second])
    merged = load_burn_panel(out)
    assert merged.fault is not None and merged.fault.stage == "merge"
    assert "1 input panel(s) faulted" in merged.fault.detail
    assert merged.trace_probe.status == "supported" and merged.trace_probe.tx_hash == tx_hash


def test_inputs_are_verified(tmp_path: Path, campaign: tuple[Path, dict[str, Any]]) -> None:
    campaign_dir, state = campaign
    first = _panel_path(campaign_dir, state, 0)
    with pytest.raises(MergeRefused, match="more than once"):
        run_merge(tmp_path / "d" / "panel.json", campaign_dir=campaign_dir, panel_paths=[first])

    foreign = _rewrite(
        _panel_path(campaign_dir, state, 1),
        tmp_path / "foreign",
        lambda p: p.update(source="https://other.invalid/rpc"),
    )
    with pytest.raises(MergeRefused, match="source differs"):
        run_merge(tmp_path / "s" / "panel.json", panel_paths=[first, foreign])

    broken = tmp_path / "broken"
    shutil.copytree(first.parent, broken)
    panel = json.loads((broken / "panel.json").read_bytes())
    response = broken / panel["evidence"][1]["response_path"]
    response.write_bytes(response.read_bytes() + b" ")
    with pytest.raises(MergeRefused, match="do not verify"):
        run_merge(tmp_path / "t" / "panel.json", panel_paths=[broken / "panel.json"])

    bad_sha = json.loads((broken / "panel.json").read_bytes())
    bad_sha["requests_used"] += 1
    (broken / "panel.json").write_bytes(canonical_json(bad_sha))
    with pytest.raises(MergeRefused, match="panel_sha256 mismatch"):
        run_merge(tmp_path / "u" / "panel.json", panel_paths=[broken / "panel.json"])

    state_path = campaign_dir / "campaign_state.json"
    recorded = json.loads(state_path.read_bytes())
    recorded["runs"][0]["panel_sha256"] = "0" * 64
    state_path.write_text(json.dumps(recorded))
    with pytest.raises(MergeRefused, match="campaign state record"):
        run_merge(tmp_path / "v" / "panel.json", campaign_dir=campaign_dir)


def test_dedupe_identical_and_conflicting_receipts(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    first = _panel_path(campaign_dir, state, 0)
    first_raw = json.loads(first.read_bytes())
    burn = first_raw["burns"][0]
    receipt = first_raw["receipts"][0]
    assert _dedupe([burn, dict(burn)], ("tx_hash", "log_index"), "burn") == [burn]
    assert _dedupe([receipt, dict(receipt)], ("tx_hash",), "receipt") == [receipt]

    bad_receipt = {**receipt, "gas_used": receipt["gas_used"] + 1}
    with pytest.raises(MergeRefused, match="conflicting duplicate receipt"):
        _dedupe([receipt, bad_receipt], ("tx_hash",), "receipt")

    def conflict_receipt(panel: dict[str, Any]) -> None:
        panel["from_block"] = 1_000
        panel["burns"].insert(0, dict(burn))
        panel["receipts"].insert(0, dict(bad_receipt))

    second = _rewrite(_panel_path(campaign_dir, state, 1), tmp_path / "rc", conflict_receipt)
    with pytest.raises(MergeRefused, match="conflicting duplicate receipt"):
        run_merge(tmp_path / "out" / "panel.json", panel_paths=[first, second])


def test_merge_of_previously_merged_panel_and_extra_panel(
    tmp_path: Path, campaign: tuple[Path, dict[str, Any]]
) -> None:
    campaign_dir, state = campaign
    p0, p1, p2 = (_panel_path(campaign_dir, state, i) for i in range(3))
    first_two = tmp_path / "partial" / "panel.json"
    run_merge(first_two, panel_paths=[p0, p1])
    full = tmp_path / "full" / "panel.json"
    run_merge(full, panel_paths=[first_two, p2])
    loaded = load_burn_panel(full)
    assert (loaded.from_block, loaded.to_block) == (1_000, 2_700)
    assert len(loaded.burns) == 35
    raw = json.loads(full.read_bytes())
    for entry in raw["evidence"]:
        req_sha = sha256_hex((full.parent / entry["request_path"]).read_bytes())
        assert req_sha == entry["request_sha256"]


def test_cli(tmp_path: Path, campaign: tuple[Path, dict[str, Any]]) -> None:
    campaign_dir, _ = campaign
    out = tmp_path / "cli" / "panel.json"
    assert main(["--campaign-dir", str(campaign_dir), "--out", str(out)]) == 0
    assert main(["--campaign-dir", str(campaign_dir), "--out", str(out)]) == 2
    assert main(["--out", str(tmp_path / "none" / "panel.json")]) == 2
    assert URL.startswith("https://")
