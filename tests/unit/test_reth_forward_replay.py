"""The live loop, original ledger and offline verifier share one ordered synthetic stream."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI, ladder_plan
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import replay_reth_forward as replay
from scripts import run_reth_burn_live_shadow as monitor
from scripts.run_opportunity_radar import _ingest_reth_direct_replay
from tests.unit import test_reth_direct_replay as direct
from tests.unit import test_reth_shadow_monitor as live

PIN = ladder_plan(10**17, STANDARD_SIZES_WEI)["plan_sha256"]


def _capture(root: Path, defect: str = "", *, first: int = 0, last: int = 4) -> Path:
    root.mkdir(exist_ok=True)
    panel, original = direct._fixtures(root / "source", defect=defect)
    out = root / "forward"

    def results(path: Path, method: str) -> list[Any]:
        files = sorted((path.parent / "rpc").glob(f"*-{method}.response"))
        return [json.loads(p.read_bytes())["result"] for p in files]

    headers = iter(results(original, "eth_getBlockByNumber")[first:last])
    states = iter(results(original, "eth_call")[first:last])
    logs = iter(results(original, "eth_getLogs")[first:last])
    receipts = {r["transactionHash"]: r for r in results(panel, "eth_getTransactionReceipt")}
    second = direct.T0 + 12 * first

    def transport(url: str, raw: bytes) -> tuple[int, bytes]:
        nonlocal second
        assert url == live.RPC_URL
        call = json.loads(raw)
        method, params = call["method"], call["params"]
        if method == "eth_getBlockByNumber":
            result = next(headers)
            second = int(result["timestamp"], 16) + 1
        elif method == "eth_call":
            result = next(states)
        elif method == "eth_getLogs":
            assert "blockHash" in params[0] and "fromBlock" not in params[0]
            result = next(logs)
        elif method == "eth_getTransactionReceipt":
            result = receipts[params[0]]
        else:
            assert method == "eth_chainId"
            result = "0x1"
        return 200, canonical_json({"jsonrpc": "2.0", "id": call["id"], "result": result})

    result = monitor.run_live_shadow(
        live._write_panel(root),
        out,
        max_blocks=last - first,
        rpc_url=live.RPC_URL,
        http_post=transport,
        clock=lambda: second * 1000,
        now=lambda: datetime.fromtimestamp(second, UTC),
        capture_direct_quotes=True,
        direct_quote_sizes_wei=STANDARD_SIZES_WEI,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=False,
        min_interval_ms=0,
        poll_interval_s=0,
    )
    assert result["fault"] is None
    return out / monitor.REPORT_NAME


def test_forward_replay_from_original_receipts(tmp_path: Path) -> None:
    capture = _capture(tmp_path)
    output = tmp_path / "forward.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(output)]
        )
        == 0
    )
    report = json.loads(output.read_bytes())
    digest = report.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(report))
    radar = _ingest_reth_direct_replay(output)
    assert radar["paired_share_of_known_direct_bps"] == 10000
    assert radar["pooled_median_abs_error_bps"] == 0
    assert radar["status"] == "within_threshold" and not radar["fixed_size_blockers"]
    assert report["requests_used"] == 0
    assert report["capture_requests"] == 16
    assert not report["execution_eligible"] and not report["release_permitted"]
    assert report["direct_quote_validation"]["status"] == "within_threshold"
    assert report["direct_quote_validation"]["matched_quotes"] == 3
    assert report["windows"][0]["receipt_count"] == 3
    assert [
        row["receipt_evidence_id"] for row in report["direct_quote_validation"]["comparisons"]
    ] == [8, 12, 16]
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(output)]
        )
        == 2
    )
    assert json.loads(output.read_bytes())["report_sha256"] == digest


def test_window_boundary_uses_only_the_verified_parent(tmp_path: Path) -> None:
    left = _capture(tmp_path / "left", last=2)
    right = _capture(tmp_path / "right", first=2)
    report = replay.replay_forward([left, right], PIN)
    assert report["direct_quote_validation"]["matched_quotes"] == 3
    assert report["direct_quote_validation"]["status"] == "within_threshold"
    boundary = report["direct_quote_validation"]["comparisons"][1]
    assert boundary["quote_shadow_report_sha256"] == report["windows"][0]["shadow_report_sha256"]
    assert boundary["shadow_report_sha256"] == report["windows"][1]["shadow_report_sha256"]
    assert boundary["state_evidence_id"] == 6 and boundary["receipt_evidence_id"] == 5
    assert (
        boundary["state"]["response_sha256"]
        == json.loads(left.read_bytes())["evidence"][5]["response_sha256"]
    )
    assert report["unobserved_blocks_between_windows"] == 0
    assert (
        replay.replay_forward([right], PIN)["direct_quote_validation"]["comparisons"][0]["status"]
        == "missing_parent_capture"
    )
    with pytest.raises(ValueError):
        replay.replay_forward([right, left], PIN)
    with pytest.raises(ValueError):
        replay.replay_forward([left, left], PIN)
    gap = _capture(tmp_path / "gap", first=3)
    report = replay.replay_forward([left, gap], PIN)
    assert report["unobserved_blocks_between_windows"] == 1
    assert (
        report["direct_quote_validation"]["comparisons"][-1]["status"] == "missing_parent_capture"
    )
    assert report["direct_quote_validation"]["within_threshold"] is None


@pytest.mark.parametrize("defect", ["no_burn", "miss", "resized", "missing_transfer"])
def test_unmet_threshold_is_visible_and_nonzero(tmp_path: Path, defect: str) -> None:
    capture = _capture(tmp_path, defect, last=1 if defect == "no_burn" else 4)
    out = tmp_path / "unmet.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(out)]
        )
        == 3
    )
    result = json.loads(out.read_bytes())
    gate = result["direct_quote_validation"]
    radar = _ingest_reth_direct_replay(out)
    assert radar["status"] == gate["status"]
    assert radar["pooled_median_abs_error_bps"] == gate["median_absolute_error_bps"]
    assert gate["status"] == ("outside_threshold" if defect == "miss" else "insufficient_evidence")
    if defect == "no_burn":
        assert gate["median_exact_bps"] is gate["within_threshold"] is None
        assert gate["missing_pool_samples"] == 3
        assert result["windows"][0]["availability"]["minimum_lead_ms"] is None
    elif defect == "resized":
        assert gate["comparison_counts"] == {"matched": 2, "curve_paired": 1}
        assert gate["combined_diagnostic"]["matched_quotes"] == 3
    elif defect == "missing_transfer":
        assert gate["blockers"] == {"unverified_reth_flow": 1}
    else:
        assert gate["pooled_within_threshold"] is True
        assert gate["within_threshold"] is False


@pytest.mark.parametrize(
    "defect",
    [
        "unexpected_file",
        "missing_ledger",
        "corrupt_ledger",
        "receipt_bytes",
        "receipt_hash",
        "receipt_order",
        "burn_label",
        "burn_count",
        "authority",
        "missing_flag",
        "wrong_plan",
        "misdated",
        "truncated",
    ],
)
def test_replay_rejects_incomplete_or_resealed_evidence(tmp_path: Path, defect: str) -> None:
    capture = _capture(tmp_path)
    root = capture.parent
    report = json.loads(capture.read_bytes())
    entry = report["evidence"][7]
    ledger = root / monitor.LEDGER_NAME
    pin = PIN
    if defect == "unexpected_file":
        (root / "rpc" / "999-eth_getTransactionReceipt.response").write_bytes(b"{}")
    elif defect == "missing_ledger":
        ledger.unlink()
    elif defect == "corrupt_ledger":
        ledger.write_bytes(b"not a sqlite file")
    elif defect == "receipt_bytes":
        (root / entry["response_path"]).write_bytes(b"{}")
    elif defect == "receipt_hash":
        path = root / entry["response_path"]
        data = json.loads(path.read_bytes())
        data["result"]["logs"][0]["transactionIndex"] = "0x1"
        path.write_bytes(canonical_json(data))
        entry["response_sha256"] = sha256_hex(path.read_bytes())
    elif defect == "receipt_order":
        entry["method"] = "eth_getBlockByNumber"
    elif defect == "burn_label":
        report["blocks"][1]["burn_comparisons"][0]["reth_wei"] = "100"
    elif defect == "burn_count":
        report["summary"]["burns_observed"] = 2
    elif defect == "authority":
        report["blocks"][0]["execution_eligible"] = True
    elif defect == "missing_flag":
        del report["config"]["capture_burn_receipts"]
    elif defect == "wrong_plan":
        pin = "1" * 64
    elif defect == "misdated":
        report["blocks"][0]["direct_quote_capture"]["quoted_at_ms"] += 1
        path = root / monitor.DIRECT_QUOTES_DIR / "003.json"
        data = json.loads(path.read_bytes())
        data["capture"]["quoted_at_ms"] += 1
        path.write_bytes(canonical_json(data))
    else:
        report["stop_reason"] = "budget_exhausted"
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    out = root / "result.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", pin, "--out", str(out)]
        )
        == 2
    )
    assert not out.exists()
