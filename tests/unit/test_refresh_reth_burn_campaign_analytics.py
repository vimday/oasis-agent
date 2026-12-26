"""Offline unit tests for scripts/refresh_reth_burn_campaign_analytics.py."""

import ast
import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_bribe_model import compute_trace_sha256
from oasis_agent.fastpath.burn_competition import (
    BURN_COMPETITION_SCHEMA,
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import BRIBE_SOURCE_EMPIRICAL, BRIBE_SOURCE_STATIC
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import refresh_reth_burn_campaign_analytics as analytics
from scripts.apply_reth_burn_win_model import WIN_MODEL_SCHEMA
from scripts.collect_reth_burn_bribe_traces import collect_bribe_traces
from scripts.merge_reth_burn_panels import CAMPAIGN_STATE_SCHEMA, MANIFEST_NAME, run_merge
from scripts.refresh_reth_burn_campaign_analytics import (
    COMPETITION_NAME,
    DASHBOARD_NAME,
    DASHBOARD_SCHEMA,
    DEFAULT_ATOMIC_GAS,
    DEFAULT_INVENTORY_GAS,
    HIGH_BASE_FEE_THRESHOLD_WEI,
    MERGED_PANEL_NAME,
    WIN_MODEL_40BPS_NAME,
    WIN_MODEL_136BPS_NAME,
    RefreshRefused,
    compute_dashboard_sha256,
    main,
    refresh_campaign_analytics,
)
from tests.unit.test_collect_reth_burn_bribe_traces import (
    MINER_A,
    MINER_B,
    ExtendedFakeNode,
    _call_frame,
)
from tests.unit.test_reth_burn_forward_campaign import ChainNode, _campaign

TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATOMIC_A = "0x" + "a1" * 20
DEX_POOL = "0x" + "d4" * 20
MINER = "0x" + "95" * 20
MP1 = "0x" + "11" * 20
SOURCE_URL = "https://example.invalid/rpc"


def _tx(num: int) -> str:
    return "0x" + f"{num:064x}"


def _bhash(block: int) -> str:
    return "0x" + f"{block:064x}"


def _strict_loads(raw: bytes) -> Any:
    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            assert k not in out, f"duplicate key {k!r}"
            out[k] = v
        return out

    def no_float(token: str) -> object:
        raise AssertionError(f"float/constant literal found in JSON: {token!r}")

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=no_dupes,
        parse_float=no_float,
        parse_constant=no_float,
    )


def _assert_no_floats(value: object) -> None:
    assert not isinstance(value, float)
    if isinstance(value, dict):
        for v in value.values():
            _assert_no_floats(v)
    elif isinstance(value, list):
        for item in value:
            _assert_no_floats(item)


def _write_log_evidence(
    panel_dir: Path,
    burns: list[dict[str, Any]],
    from_block: int,
    to_block: int,
    requests_used: int,
) -> list[dict[str, Any]]:
    evidence = []
    # Retain exact JSON-RPC log windows, including zero-burn windows. The event clock
    # advances 12 s per synthetic block, independently of the fixture retrieval time.
    for i in range(requests_used):
        lo = from_block + (to_block - from_block + 1) * i // requests_used
        hi = from_block + (to_block - from_block + 1) * (i + 1) // requests_used - 1
        query = {
            "address": RETH_TOKEN,
            "topics": [TOKENS_BURNED_TOPIC0],
            "fromBlock": hex(lo),
            "toBlock": hex(hi),
        }
        event_logs: list[dict[str, Any]] = []
        for burn in burns:
            block = burn["block_number"]
            if not lo <= block <= hi:
                continue
            event_time = 1_500_000_000 + 12 * block
            event_logs.append(
                {
                    "address": RETH_TOKEN,
                    "topics": [TOKENS_BURNED_TOPIC0, "0x" + burn["burner"][2:].zfill(64)],
                    "data": "0x"
                    f"{int(burn['reth_wei']):064x}{int(burn['eth_wei']):064x}{event_time:064x}",
                    "blockNumber": hex(block),
                    "blockHash": _bhash(block),
                    "transactionHash": burn["tx_hash"],
                    "transactionIndex": hex(burn["tx_index"]),
                    "logIndex": hex(burn["log_index"]),
                    "removed": False,
                }
            )
        envelope = {"id": i + 1, "jsonrpc": "2.0"}
        req_bytes = canonical_json({**envelope, "method": "eth_getLogs", "params": [query]})
        resp_bytes = canonical_json({**envelope, "result": event_logs})
        req_rel = f"evidence/{i + 1:04d}_req.json"
        resp_rel = f"evidence/{i + 1:04d}_resp.json"
        (panel_dir / req_rel).write_bytes(req_bytes)
        (panel_dir / resp_rel).write_bytes(resp_bytes)
        evidence.append(
            {
                "id": i + 1,
                "method": "eth_getLogs",
                "status_code": 200,
                "request_sha256": sha256_hex(req_bytes),
                "response_sha256": sha256_hex(resp_bytes),
                "request_path": req_rel,
                "response_path": resp_rel,
            }
        )

    return evidence


def _write_panel_dir(
    panel_dir: Path,
    *,
    from_block: int,
    to_block: int,
    head_block: int,
    burn_specs: Sequence[tuple[int, str, int, int | None]],
    retrieved_at: str = "2026-12-23T12:00:00Z",
    requests_used: int = 12,
    sample_receipts: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Create a complete validated panel.json + SHA-256 verified evidence files."""
    panel_dir.mkdir(parents=True, exist_ok=True)
    ev_dir = panel_dir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)

    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    seen_txs: set[str] = set()
    tx_positions: dict[int, int] = {}
    for idx, (block, burner, reth_wei, base_fee_wei) in enumerate(burn_specs, start=1):
        tx_hash = _tx(block * 10_000 + idx)
        eth_wei = (reth_wei * 1_178_000_000_000_000_000) // 10**18
        burns.append(
            {
                "block_number": block,
                "tx_hash": tx_hash,
                "tx_index": tx_positions.get(block, 0),
                "log_index": idx,
                "burner": burner,
                "reth_wei": str(reth_wei),
                "eth_wei": str(eth_wei),
                "base_fee_wei": None if base_fee_wei is None else str(base_fee_wei),
            }
        )
        tx_positions[block] = tx_positions.get(block, 0) + 1
        if sample_receipts and tx_hash not in seen_txs:
            seen_txs.add(tx_hash)
            is_inv = burner == TRACKED
            gas_used = 193_686 if is_inv else 245_000
            priority = 0 if is_inv else 5_000_000
            effective = (base_fee_wei or 100_000_000) + priority
            logs = [
                {"address": RETH_TOKEN, "topic0": ETHER_DEPOSITED_TOPIC0},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ]
            if not is_inv:
                logs.append({"address": DEX_POOL, "topic0": _tx(777)})
            receipts.append(
                {
                    "tx_hash": tx_hash,
                    "block_number": block,
                    "status": 1,
                    "from": burner,
                    "to": RETH_TOKEN,
                    "gas_used": gas_used,
                    "effective_gas_price_wei": str(effective),
                    "base_fee_wei": None if base_fee_wei is None else str(base_fee_wei),
                    "priority_fee_wei": None if base_fee_wei is None else str(priority),
                    "logs": logs,
                }
            )

    evidence = _write_log_evidence(panel_dir, burns, from_block, to_block, requests_used)
    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": SOURCE_URL,
        "head_block": head_block,
        "head_block_hash": _bhash(head_block),
        "from_block": from_block,
        "to_block": to_block,
        "retrieved_at": retrieved_at,
        "requests_used": requests_used,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "synthetic offline fixture",
        },
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    doc = {**body, "panel_sha256": compute_panel_sha256(body)}
    panel_path = panel_dir / "panel.json"
    panel_path.write_bytes(canonical_json(doc))
    return panel_path, doc


def _write_campaign(
    campaign_dir: Path,
    run_windows: Sequence[tuple[int, int, Sequence[tuple[int, str, int, int | None]]]],
    *,
    campaign_max_requests: int = 3_500,
    status: str = "running",
    detail: str | None = None,
    max_runs_field: int | None = None,
    extra_runs: list[dict[str, Any]] | None = None,
    requests_per_run: int = 15,
    cumulative_requests_override: int | None = None,
) -> tuple[Path, dict[str, Any]]:
    campaign_dir.mkdir(parents=True, exist_ok=True)
    runs_records: list[dict[str, Any]] = []
    cumulative = 0
    for idx, (lo, hi, specs) in enumerate(run_windows, start=1):
        rel_dir = f"runs/{idx:04d}-{lo}-{hi}"
        _, panel_doc = _write_panel_dir(
            campaign_dir / rel_dir,
            from_block=lo,
            to_block=hi,
            head_block=hi + 12,
            burn_specs=specs,
            retrieved_at=f"2026-12-23T{10 + idx:02d}:00:00Z",
            requests_used=requests_per_run,
        )
        cumulative += requests_per_run
        runs_records.append(
            {
                "index": idx,
                "dir": rel_dir,
                "status": "ok",
                "attempts": 1,
                "reserved_on_campaign_ledger": 40,
                "from_block": lo,
                "to_block": hi,
                "head_block": hi + 12,
                "requests_used": requests_per_run,
                "panel_sha256": panel_doc["panel_sha256"],
                "fault": None,
                "faults": [],
            }
        )
    if extra_runs:
        runs_records.extend(extra_runs)
    state: dict[str, Any] = {
        "schema": CAMPAIGN_STATE_SCHEMA,
        "chain_id": 1,
        "rpc_url": SOURCE_URL,
        "created_at": "2026-12-23T09:00:00Z",
        "updated_at": "2026-12-23T15:00:00Z",
        "campaign_ledger": "campaign.sqlite3",
        "campaign_max_requests": campaign_max_requests,
        "status": status,
        "detail": detail,
        "runs_done": len(runs_records),
        "last_to_block": run_windows[-1][1] if run_windows else None,
        "pending_resume": None,
        "cumulative_requests": (
            cumulative if cumulative_requests_override is None else cumulative_requests_override
        ),
        "campaign_reserved": len(runs_records) * 40,
        "runs": runs_records,
        "execution_eligible": False,
        "release_permitted": False,
    }
    if max_runs_field is not None:
        state["max_runs"] = max_runs_field
    (campaign_dir / "campaign_state.json").write_bytes(canonical_json(state))
    return campaign_dir, state


def _write_bribe_traces(
    path: Path,
    campaign: Path,
    bps_by_block: dict[int, int],
    base_panel: Path | None = None,
) -> dict[str, Any]:
    """Produce retained RPC bytes via the real collector and a synthetic node."""
    panel_path = path.parent / path.stem / "panel.json"
    run_merge(
        panel_path,
        campaign_dir=campaign,
        panel_paths=() if base_panel is None else (base_panel,),
    )
    panel = _strict_loads(panel_path.read_bytes())
    receipts = {r["tx_hash"]: r for r in panel["receipts"]}
    frames = {}
    excluded = set()
    for burn in panel["burns"]:
        block, tx = burn["block_number"], burn["tx_hash"]
        if block not in bps_by_block:
            excluded.add(tx)
            continue
        payment = (int(burn["eth_wei"]) * bps_by_block[block] + 9_999) // 10_000
        receipt = receipts[tx]
        priority = int(receipt["priority_fee_wei"]) * receipt["gas_used"]
        frames[tx] = _call_frame(
            miner=MINER_A if block % 2 == 0 else MINER_B,
            coinbase_wei=payment - priority,
            minipools=[(MP1, 18_478)],
            burn_gas=52_397,
            venues=["ekubo"] if burn["burner"] == ATOMIC_A else None,
        )
    out_dir = path.parent / f"{path.stem}-traces"
    node = ExtendedFakeNode(out_dir, panel=panel, frames=frames, cap=200)
    doc = collect_bribe_traces(
        panel_path,
        out_dir,
        rpc_url=SOURCE_URL,
        max_traces=48,
        max_requests=200,
        min_interval_ms=0,
        http_post=node,
        sleep=lambda _: None,
        exclude_tx_hashes=excluded,
    )
    assert doc["fault"] is None
    for entry in doc["evidence"]:
        for key in ("request_path", "response_path"):
            entry[key] = str(Path(out_dir.name) / entry[key])
    doc["trace_sha256"] = compute_trace_sha256(doc)
    path.write_bytes(canonical_json(doc))
    return doc


def _wave8_sample_fixture(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
    """Build contiguous base_panel + 3-run campaign + Wave 8 empirical bribe traces."""
    small = 5 * 10**16  # 0.05 rETH
    tiny = 6_600_000_000_000_000  # 0.0066 rETH
    large = 5 * 10**18  # 5 rETH

    # Base panel: [1000, 1499] (500 blocks), 10 burns: 4 tracked (4000 bps), 2 high-fee (1 tracked)
    base_specs: list[tuple[int, str, int, int | None]] = [
        (1_010, TRACKED, tiny, 80_000_000),
        (1_050, ATOMIC_A, small, 90_000_000),
        (1_100, TRACKED, small, 100_000_000),
        (1_150, ATOMIC_A, small, 110_000_000),
        (1_200, ATOMIC_A, large, 120_000_000),
        (1_250, TRACKED, small, 150_000_000),
        (1_300, ATOMIC_A, small, 160_000_000),
        (1_350, ATOMIC_A, large, 180_000_000),
        (1_400, TRACKED, small, 250_000_000),  # high
        (1_450, ATOMIC_A, small, 300_000_000),  # high
    ]
    base_panel, _ = _write_panel_dir(
        tmp_path / "base",
        from_block=1_000,
        to_block=1_499,
        head_block=1_511,
        burn_specs=base_specs,
        retrieved_at="2026-12-23T08:00:00Z",
    )

    # Run 1: [1500, 1999] (500 blocks), low baseFee (0 high-fee burns), 4 burns (2 tracked = 5000)
    r1_specs: list[tuple[int, str, int, int | None]] = [
        (1_550, TRACKED, small, 70_000_000),
        (1_650, ATOMIC_A, small, 90_000_000),
        (1_750, TRACKED, tiny, 120_000_000),
        (1_850, ATOMIC_A, large, 140_000_000),
    ]
    # Run 2: [2000, 2499] (500 blocks), high baseFee spike, 5 burns (4 tracked = 8000 bps)
    r2_specs: list[tuple[int, str, int, int | None]] = [
        (2_050, TRACKED, small, 220_000_000),
        (2_150, TRACKED, small, 260_000_000),
        (2_250, TRACKED, small, 300_000_000),
        (2_350, TRACKED, small, 340_000_000),
        (2_450, ATOMIC_A, small, 380_000_000),
    ]
    # Run 3: [2500, 2999] (500 blocks), very high baseFee, 4 burns (3 tracked = 7500 bps, all high)
    r3_specs: list[tuple[int, str, int, int | None]] = [
        (2_550, TRACKED, small, 280_000_000),
        (2_650, TRACKED, small, 320_000_000),
        (2_750, TRACKED, small, 450_000_000),
        (2_850, ATOMIC_A, small, 500_000_000),
    ]
    campaign_dir, _ = _write_campaign(
        tmp_path / "campaign",
        [(1_500, 1_999, r1_specs), (2_000, 2_499, r2_specs), (2_500, 2_999, r3_specs)],
        max_runs_field=10,
        campaign_max_requests=3_500,
    )

    # Wave 8 bribe curve: inventory 119->109->93->55 bps, atomic 131 bps.
    # 4 high-baseFee traces (3 inventory_like, 1 atomic_like) + 4 low-baseFee traces.
    bribe_path = tmp_path / "bribe_traces.json"
    bribe_doc = _write_bribe_traces(
        bribe_path,
        campaign_dir,
        {1010: 119, 1550: 109, 1100: 93, 1400: 55, 2050: 55, 2750: 55, 1050: 131, 1450: 131},
        base_panel,
    )
    return base_panel, campaign_dir, bribe_path, bribe_doc


# --------------------------------------------------------------------------- end-to-end tests


def test_end_to_end_cli_merge_analytics_drift_and_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_panel, campaign_dir, bribe_path, bribe_doc = _wave8_sample_fixture(tmp_path)
    out_dir = tmp_path / "out"

    rc = main(
        [
            "--base-panel",
            str(base_panel),
            "--campaign-dir",
            str(campaign_dir),
            "--bribe-traces",
            str(bribe_path),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    stdout_lines = captured.out.splitlines()
    assert len(stdout_lines) == 1
    summary = _strict_loads(stdout_lines[0].encode("utf-8"))
    _assert_no_floats(summary)
    assert summary["schema"] == DASHBOARD_SCHEMA
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False
    assert summary["from_block"] == 1_000
    assert summary["to_block"] == 2_999
    assert summary["block_span"] == 2_000
    assert summary["burns"] == 23
    assert summary["slices"] == 4
    assert summary["gaps"] == 0
    assert summary["ok_runs"] == 3
    assert summary["max_runs"] == 10
    assert summary["cumulative_requests"] == 45
    assert summary["campaign_max_requests"] == 3_500

    # All 6 output artifacts exist, contain zero floats, and seal deterministically.
    for name in (
        MERGED_PANEL_NAME,
        MANIFEST_NAME,
        COMPETITION_NAME,
        WIN_MODEL_40BPS_NAME,
        WIN_MODEL_136BPS_NAME,
        DASHBOARD_NAME,
    ):
        artifact_path = out_dir / name
        assert artifact_path.is_file()
        parsed = _strict_loads(artifact_path.read_bytes())
        _assert_no_floats(parsed)
        assert parsed["execution_eligible"] is False
        assert parsed["release_permitted"] is False

    merged = load_burn_panel(out_dir / MERGED_PANEL_NAME)
    comp = _strict_loads((out_dir / COMPETITION_NAME).read_bytes())
    win40 = _strict_loads((out_dir / WIN_MODEL_40BPS_NAME).read_bytes())
    win136 = _strict_loads((out_dir / WIN_MODEL_136BPS_NAME).read_bytes())
    dash = _strict_loads((out_dir / DASHBOARD_NAME).read_bytes())

    assert comp["schema"] == BURN_COMPETITION_SCHEMA
    assert comp["panel_sha256"] == merged.panel_sha256
    assert comp["report_sha256"] == sha256_hex(
        canonical_json({k: v for k, v in comp.items() if k != "report_sha256"})
    )

    # 40 bps tight-peg grid: static bribe share, exact fork/Ekubo gas defaults.
    assert win40["schema"] == WIN_MODEL_SCHEMA
    assert win40["inputs"]["spread_bps"] == 40
    assert win40["inputs"]["max_basis_stress_bps"] == 50
    assert win40["inputs"]["bribe_source"] == BRIBE_SOURCE_STATIC
    assert "bribe_trace_sha256" not in win40["inputs"]
    assert win40["inputs"]["inventory_gas"] == DEFAULT_INVENTORY_GAS
    assert win40["inputs"]["atomic_gas"] == DEFAULT_ATOMIC_GAS
    assert len(win40["decisions"]) == 24
    assert all(row["bribe_source"] == BRIBE_SOURCE_STATIC for row in win40["decisions"])

    # 136 bps empirical Ekubo spread grid: empirical bribe traces + Wave 8 rent expansion!
    assert win136["schema"] == WIN_MODEL_SCHEMA
    assert win136["inputs"]["spread_bps"] == 136
    assert win136["inputs"]["max_basis_stress_bps"] == 200
    assert win136["inputs"]["bribe_source"] == BRIBE_SOURCE_EMPIRICAL
    assert win136["inputs"]["bribe_trace_sha256"] == bribe_doc["trace_sha256"]
    assert win136["inputs"]["bribe_quantile"] == "p50"
    assert win136["inputs"]["inventory_gas"] == DEFAULT_INVENTORY_GAS
    assert win136["inputs"]["atomic_gas"] == DEFAULT_ATOMIC_GAS
    assert len(win136["decisions"]) == 24
    assert all(row["bribe_source"] == BRIBE_SOURCE_EMPIRICAL for row in win136["decisions"])

    # At 0.05 rETH & 0.3 Gwei (55 bps inv bribe vs 131 bps atomic bribe), light_inventory wins!
    cell_03 = next(
        row
        for row in win136["decisions"]
        if row["size_reth_wei"] == str(5 * 10**16) and row["base_fee_wei"] == "300000000"
    )
    assert cell_03["mode"] == "light_inventory"
    assert int(cell_03["inventory_ev_wei"]) > 0
    assert int(cell_03["atomic_net_wei"]) < 0

    # Dashboard hash seal & cross-artifact digests.
    assert dash["schema"] == DASHBOARD_SCHEMA
    assert dash["dashboard_sha256"] == compute_dashboard_sha256(dash)
    assert dash["dashboard_sha256"] == summary["dashboard_sha256"]
    assert dash["artifacts"]["merged_panel"]["panel_sha256"] == merged.panel_sha256
    assert dash["artifacts"]["competition"]["report_sha256"] == comp["report_sha256"]
    assert dash["artifacts"]["win_model_40bps"]["report_sha256"] == win40["report_sha256"]
    assert dash["artifacts"]["win_model_136bps"]["report_sha256"] == win136["report_sha256"]
    assert dash["artifacts"]["bribe_traces"]["trace_sha256"] == bribe_doc["trace_sha256"]
    assert (
        dash["bribe_calibration"]["inventory_like_by_base_fee_band"]["0.2-0.4gwei"][
            "builder_payment_bps_p50"
        ]
        == 55
    )

    # Per-Slice Drift Table checks (exact ascending block order & integer math).
    drift = dash["per_slice_drift"]
    assert [row["slice_label"] for row in drift] == [
        "base_panel",
        "0001-1500-1999",
        "0002-2000-2499",
        "0003-2500-2999",
    ]
    assert [row["block_span"] for row in drift] == [500, 500, 500, 500]
    assert [row["burns"] for row in drift] == [10, 4, 5, 4]
    assert [row["tracked_burner_wins"] for row in drift] == [4, 2, 4, 3]
    assert [row["tracked_burner_share_bps"] for row in drift] == [4_000, 5_000, 8_000, 7_500]
    assert [row["delta_tracked_burner_share_bps"] for row in drift] == [None, 1_000, 3_000, -500]
    assert [row["high_base_fee_burns"] for row in drift] == [2, 0, 5, 4]
    assert [row["high_base_fee_tracked_wins"] for row in drift] == [1, 0, 4, 3]
    assert [row["high_base_fee_tracked_share_bps"] for row in drift] == [5_000, None, 8_000, 7_500]
    assert [row["delta_high_base_fee_tracked_share_bps"] for row in drift] == [
        None,
        None,
        None,
        -500,
    ]
    assert [row["median_base_fee_wei"] for row in drift] == [
        "120000000",
        "90000000",
        "300000000",
        "320000000",
    ]
    assert [row["delta_median_base_fee_wei"] for row in drift] == [
        None,
        "-30000000",
        "210000000",
        "20000000",
    ]
    assert dash["drift_summary"]["tracked_burner_share_bps_latest_minus_baseline"] == 3_500
    assert dash["drift_summary"]["high_base_fee_tracked_share_bps_latest_minus_baseline"] == 2_500
    assert dash["drift_summary"]["median_base_fee_wei_latest_minus_baseline"] == "200000000"

    # Phase 1 Go/No-Go Progress Gates.
    gates = dash["phase1_gates"]
    assert gates["overall_status"] == "PHASE1_IN_PROGRESS"
    assert gates["all_passed"] is False
    assert gates["passed_count"] == 1
    assert gates["total_count"] == 4

    g_gaps = gates["gates"]["zero_gaps"]
    assert g_gaps["passed"] is True and g_gaps["gap_count"] == 0 and g_gaps["missing_blocks"] == 0

    g_burns = gates["gates"]["target_burns_1500"]
    assert g_burns["passed"] is False
    assert g_burns["current"] == 23 and g_burns["target"] == 1_500
    assert g_burns["progress_bps"] == (23 * 10_000) // 1_500

    g_traces = gates["gates"]["high_base_fee_traces_30"]
    assert g_traces["passed"] is False
    assert g_traces["current"] == 4 and g_traces["target"] == 30
    assert g_traces["progress_bps"] == (4 * 10_000) // 30
    assert g_traces["inventory_like_current"] == 3 and g_traces["inventory_like_target"] == 10
    assert g_traces["inventory_like_progress_bps"] == 3_000

    g_runs = gates["gates"]["campaign_runs_completed"]
    assert g_runs["passed"] is False
    assert g_runs["ok_runs"] == 3 and g_runs["max_runs"] == 10
    assert g_runs["max_runs_source"] == "campaign_state"
    assert g_runs["progress_bps"] == 3_000
    assert g_runs["cumulative_requests"] == 45 and g_runs["campaign_max_requests"] == 3_500
    assert g_runs["within_request_budget"] is True


def test_determinism_identical_inputs_yield_identical_bytes_and_sha256(tmp_path: Path) -> None:
    base_panel, campaign_dir, bribe_path, _ = _wave8_sample_fixture(tmp_path)
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"

    dash_a = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=out_a,
        base_panel=base_panel,
        bribe_traces=bribe_path,
    )
    dash_b = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=out_b,
        base_panel=base_panel,
        bribe_traces=bribe_path,
    )
    assert dash_a == dash_b
    assert dash_a["dashboard_sha256"] == dash_b["dashboard_sha256"]
    for name in (COMPETITION_NAME, WIN_MODEL_40BPS_NAME, WIN_MODEL_136BPS_NAME, DASHBOARD_NAME):
        assert (out_a / name).read_bytes() == (out_b / name).read_bytes()


def test_without_base_panel_or_bribe_traces_and_custom_gas_overrides(tmp_path: Path) -> None:
    _, campaign_dir, _, _ = _wave8_sample_fixture(tmp_path)
    out_dir = tmp_path / "out_minimal"

    rc = main(
        [
            "--campaign-dir",
            str(campaign_dir),
            "--out-dir",
            str(out_dir),
            "--inventory-gas",
            "195000",
            "--atomic-gas",
            "240000",
        ]
    )
    assert rc == 0
    dash = _strict_loads((out_dir / DASHBOARD_NAME).read_bytes())
    assert dash["panel_summary"]["base_panel_included"] is False
    assert len(dash["per_slice_drift"]) == 3
    assert dash["bribe_calibration"] is None
    assert dash["artifacts"]["bribe_traces"] is None
    assert dash["phase1_gates"]["gates"]["high_base_fee_traces_30"]["status"] == "NOT_PROVIDED"
    assert dash["phase1_gates"]["gates"]["high_base_fee_traces_30"]["passed"] is False

    for grid_name in (WIN_MODEL_40BPS_NAME, WIN_MODEL_136BPS_NAME):
        grid = _strict_loads((out_dir / grid_name).read_bytes())
        assert grid["inputs"]["bribe_source"] == BRIBE_SOURCE_STATIC
        assert grid["inputs"]["inventory_gas"] == 195_000
        assert grid["inputs"]["atomic_gas"] == 240_000


def test_phase1_all_gates_pass_and_inventory_subtarget_and_budget_breach(tmp_path: Path) -> None:
    small = 5 * 10**16
    # 1,500 burns across 2 contiguous runs (750 each) -> hits TARGET_BURNS exactly.
    r1_specs = [
        (1_000 + (i % 500), TRACKED if i % 2 == 0 else ATOMIC_A, small, 250_000_000)
        for i in range(750)
    ]
    r2_specs = [
        (50_901 + (i % 500), TRACKED if i % 2 == 0 else ATOMIC_A, small, 300_000_000)
        for i in range(750)
    ]
    campaign_dir, _ = _write_campaign(
        tmp_path / "campaign_pass",
        [(1_000, 26_199, r1_specs), (26_200, 51_400, r2_specs)],
        status="completed",
        detail="max runs 2 reached",
        campaign_max_requests=200,
    )
    # 30 high-baseFee traces: 10 inventory_like + 20 atomic_like -> passes both sub-targets.
    traces_pass = tmp_path / "traces_pass.json"
    _write_bribe_traces(
        traces_pass,
        campaign_dir,
        {1_300 + 2 * i: 55 for i in range(10)} | {51_202 + 2 * i: 131 for i in range(20)},
    )
    dash = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "out_pass",
        bribe_traces=traces_pass,
    )
    gates = dash["phase1_gates"]
    assert gates["overall_status"] == "PHASE1_COLLECTION_GATES_READY"
    assert gates["all_passed"] is True
    assert gates["passed_count"] == 4
    assert gates["gates"]["target_burns_1500"]["progress_bps"] == 10_000
    assert gates["gates"]["high_base_fee_traces_30"]["passed"] is True
    assert gates["gates"]["high_base_fee_traces_30"]["progress_bps"] == 10_000
    assert gates["gates"]["high_base_fee_traces_30"]["inventory_like_progress_bps"] == 10_000
    assert gates["gates"]["campaign_runs_completed"]["max_runs"] == 2
    assert gates["gates"]["campaign_runs_completed"]["max_runs_source"] == "campaign_state_detail"
    assert gates["gates"]["campaign_runs_completed"]["passed"] is True
    assert gates["gates"]["campaign_runs_completed"]["forward_event_span_seconds"] == 604_800
    assert gates["scope"] == "collection_only"
    assert gates["promotion_evaluated"] is False

    # 30 high-baseFee traces with only 9 inventory_like (< 10) must NOT pass traces gate.
    traces_short_inv = tmp_path / "traces_short_inv.json"
    _write_bribe_traces(
        traces_short_inv,
        campaign_dir,
        {1_300 + 2 * i: 55 for i in range(9)} | {51_202 + 2 * i: 131 for i in range(21)},
    )
    dash_short = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "out_short_inv",
        bribe_traces=traces_short_inv,
    )
    assert dash_short["phase1_gates"]["gates"]["high_base_fee_traces_30"]["passed"] is False
    assert dash_short["phase1_gates"]["all_passed"] is False

    # Budget breach (cumulative_requests > campaign_max_requests) blocks campaign gate.
    campaign_over, _ = _write_campaign(
        tmp_path / "campaign_over",
        [(1_000, 26_199, r1_specs[:4]), (26_200, 51_400, r2_specs[:4])],
        max_runs_field=2,
        campaign_max_requests=100,
        cumulative_requests_override=105,
    )
    dash_over = refresh_campaign_analytics(
        campaign_dir=campaign_over,
        out_dir=tmp_path / "out_over",
    )
    assert dash_over["phase1_gates"]["gates"]["campaign_runs_completed"]["passed"] is False
    assert dash_over["phase1_gates"]["gates"]["campaign_runs_completed"]["status"] == "FAIL"
    assert dash_over["phase1_gates"]["overall_status"] == "PHASE1_BLOCKED_BUDGET"


def test_gaps_fail_closed_by_default_and_are_reported_when_allowed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    small = 5 * 10**16
    campaign_dir, _ = _write_campaign(
        tmp_path / "campaign_gap",
        [
            (1_000, 1_499, [(1_100, TRACKED, small, 100_000_000)]),
            (1_700, 1_999, [(1_800, ATOMIC_A, small, 300_000_000)]),
        ],
    )
    out_closed = tmp_path / "out_closed"
    rc = main(["--campaign-dir", str(campaign_dir), "--out-dir", str(out_closed)])
    assert rc == 2
    assert "gapped" in capsys.readouterr().err
    assert not out_closed.exists()

    out_open = tmp_path / "out_open"
    rc_open = main(
        ["--campaign-dir", str(campaign_dir), "--out-dir", str(out_open), "--allow-gaps"]
    )
    assert rc_open == 0
    dash = _strict_loads((out_open / DASHBOARD_NAME).read_bytes())
    zero_gaps = dash["phase1_gates"]["gates"]["zero_gaps"]
    assert zero_gaps["passed"] is False
    assert zero_gaps["status"] == "FAIL"
    assert zero_gaps["gaps"] == [{"from_block": 1_500, "to_block": 1_699}]
    assert zero_gaps["missing_blocks"] == 200
    assert dash["phase1_gates"]["overall_status"] == "PHASE1_BLOCKED_GAPS"
    # Default 7d max_runs fallback when campaign_state omits max_runs and status is running.
    assert dash["phase1_gates"]["gates"]["campaign_runs_completed"]["max_runs"] == 84
    assert (
        dash["phase1_gates"]["gates"]["campaign_runs_completed"]["max_runs_source"]
        == "default_7d_84"
    )


def test_non_ok_runs_skipped_and_zero_burn_slice_handled_safely(tmp_path: Path) -> None:
    small = 5 * 10**16
    extra_runs = [
        {
            "index": 3,
            "dir": "runs/0003-2000-2499",
            "status": "faulted",
            "attempts": 1,
            "from_block": 2_000,
            "to_block": 2_499,
            "head_block": 2_510,
            "requests_used": 4,
            "panel_sha256": None,
            "fault": {"stage": "logs", "error_type": "RateLimited", "detail": "429"},
            "faults": [],
        },
        {
            "index": 4,
            "dir": "runs/0004-2000-2499",
            "status": "behind_head",
            "attempts": 1,
            "from_block": 2_000,
            "to_block": 2_499,
            "head_block": 1_999,
            "requests_used": 1,
            "panel_sha256": None,
            "fault": {"stage": "window", "error_type": "WindowAheadOfHead", "detail": "wait"},
            "faults": [],
        },
    ]
    campaign_dir, _ = _write_campaign(
        tmp_path / "campaign_mixed",
        [
            (1_000, 1_499, [(1_100, TRACKED, small, 250_000_000)]),
            (1_500, 1_999, []),  # valid zero-burn window
        ],
        extra_runs=extra_runs,
    )
    dash = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "out_mixed",
        max_runs=12,
    )
    drift = dash["per_slice_drift"]
    assert len(drift) == 2
    assert drift[1]["burns"] == 0
    assert drift[1]["tracked_burner_share_bps"] is None
    assert drift[1]["high_base_fee_tracked_share_bps"] is None
    assert drift[1]["median_base_fee_wei"] is None
    assert drift[1]["delta_tracked_burner_share_bps"] is None

    runs_gate = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert runs_gate["ok_runs"] == 2
    assert runs_gate["faulted_runs"] == 1
    assert runs_gate["behind_head_runs"] == 1
    assert runs_gate["total_run_records"] == 4
    assert runs_gate["max_runs"] == 12
    assert runs_gate["max_runs_source"] == "cli_override"


def test_refuses_overwrite_symlinks_tampered_inputs_and_bad_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_panel, campaign_dir, bribe_path, _ = _wave8_sample_fixture(tmp_path)

    # 1. Refuses overwrite of existing dashboard.json or panel.json.
    out_existing = tmp_path / "out_existing"
    out_existing.mkdir()
    sentinel = out_existing / DASHBOARD_NAME
    sentinel.write_text('{"sentinel":1}\n', encoding="utf-8")
    assert main(["--campaign-dir", str(campaign_dir), "--out-dir", str(out_existing)]) == 2
    assert sentinel.read_text(encoding="utf-8") == '{"sentinel":1}\n'
    assert not (out_existing / MERGED_PANEL_NAME).exists()

    out_panel_exists = tmp_path / "out_panel_exists"
    out_panel_exists.mkdir()
    (out_panel_exists / MERGED_PANEL_NAME).write_text("{}", encoding="utf-8")
    assert main(["--campaign-dir", str(campaign_dir), "--out-dir", str(out_panel_exists)]) == 2
    assert not (out_panel_exists / DASHBOARD_NAME).exists()

    # 2. Invalid gas arguments fail closed before creating out_dir.
    out_bad_gas = tmp_path / "out_bad_gas"
    assert (
        main(
            [
                "--campaign-dir",
                str(campaign_dir),
                "--out-dir",
                str(out_bad_gas),
                "--inventory-gas",
                "300000",
                "--atomic-gas",
                "227000",
            ]
        )
        == 2
    )
    assert not out_bad_gas.exists()

    # 3. Symlink inputs and symlink out_dir are refused.
    sym_out = tmp_path / "sym_out"
    sym_out.symlink_to(tmp_path / "target_dir")
    assert main(["--campaign-dir", str(campaign_dir), "--out-dir", str(sym_out)]) == 2

    sym_base = tmp_path / "sym_base.json"
    sym_base.symlink_to(base_panel)
    out_sym_base = tmp_path / "out_sym_base"
    assert (
        main(
            [
                "--base-panel",
                str(sym_base),
                "--campaign-dir",
                str(campaign_dir),
                "--out-dir",
                str(out_sym_base),
            ]
        )
        == 2
    )
    assert not out_sym_base.exists()

    sym_bribe = tmp_path / "sym_bribe.json"
    sym_bribe.symlink_to(bribe_path)
    out_sym_bribe = tmp_path / "out_sym_bribe"
    assert (
        main(
            [
                "--campaign-dir",
                str(campaign_dir),
                "--bribe-traces",
                str(sym_bribe),
                "--out-dir",
                str(out_sym_bribe),
            ]
        )
        == 2
    )
    assert not out_sym_bribe.exists()

    # 4. Tampered raw evidence bytes fail closed via run_merge SHA-256 verification.
    tampered_campaign = tmp_path / "tampered_evidence_campaign"
    shutil.copytree(campaign_dir, tampered_campaign)
    ev_file = tampered_campaign / "runs" / "0001-1500-1999" / "evidence" / "0001_resp.json"
    ev_file.write_bytes(ev_file.read_bytes() + b" ")
    out_tampered = tmp_path / "out_tampered"
    assert main(["--campaign-dir", str(tampered_campaign), "--out-dir", str(out_tampered)]) == 2
    assert "do not verify" in capsys.readouterr().err
    assert not out_tampered.exists()

    # 5. Tampered bribe_traces fails closed before touching out_dir.
    bad_bribe = tmp_path / "bad_bribe.json"
    raw_bribe = json.loads(bribe_path.read_bytes())
    raw_bribe["trace_sha256"] = "0" * 64
    bad_bribe.write_bytes(canonical_json(raw_bribe))
    out_bad_bribe = tmp_path / "out_bad_bribe"
    assert (
        main(
            [
                "--campaign-dir",
                str(campaign_dir),
                "--bribe-traces",
                str(bad_bribe),
                "--out-dir",
                str(out_bad_bribe),
            ]
        )
        == 2
    )
    assert not out_bad_bribe.exists()

    # 6. Float, duplicate key, and path traversal in campaign_state.json fail closed.
    bad_float_dir = tmp_path / "bad_float_campaign"
    shutil.copytree(campaign_dir, bad_float_dir)
    state_text = (bad_float_dir / "campaign_state.json").read_text(encoding="utf-8")
    (bad_float_dir / "campaign_state.json").write_text(
        state_text.replace('"cumulative_requests":45', '"cumulative_requests":45.5'),
        encoding="utf-8",
    )
    with pytest.raises(RefreshRefused, match="non-integer"):
        refresh_campaign_analytics(campaign_dir=bad_float_dir, out_dir=tmp_path / "out_float")

    bad_dupe_dir = tmp_path / "bad_dupe_campaign"
    bad_dupe_dir.mkdir()
    (bad_dupe_dir / "campaign_state.json").write_text('{"a":1,"a":2}', encoding="utf-8")
    with pytest.raises(RefreshRefused, match="duplicate JSON key"):
        refresh_campaign_analytics(campaign_dir=bad_dupe_dir, out_dir=tmp_path / "out_dupe")

    bad_trav_dir = tmp_path / "bad_trav_campaign"
    shutil.copytree(campaign_dir, bad_trav_dir)
    trav_state = json.loads((bad_trav_dir / "campaign_state.json").read_bytes())
    trav_state["runs"][0]["dir"] = "../escape"
    (bad_trav_dir / "campaign_state.json").write_bytes(canonical_json(trav_state))
    with pytest.raises(RefreshRefused, match="escapes"):
        refresh_campaign_analytics(campaign_dir=bad_trav_dir, out_dir=tmp_path / "out_trav")

    # 7. Zero ok runs fails closed.
    empty_runs_dir = tmp_path / "empty_runs_campaign"
    shutil.copytree(campaign_dir, empty_runs_dir)
    empty_state = json.loads((empty_runs_dir / "campaign_state.json").read_bytes())
    empty_state["runs"] = []
    (empty_runs_dir / "campaign_state.json").write_bytes(canonical_json(empty_state))
    with pytest.raises(RefreshRefused, match="no completed ok runs"):
        refresh_campaign_analytics(campaign_dir=empty_runs_dir, out_dir=tmp_path / "out_empty")


def test_real_forward_campaign_runner_compatibility(tmp_path: Path) -> None:
    """Verify full compatibility with campaigns written by run_reth_burn_forward_campaign.py."""
    _, state, _ = _campaign(tmp_path, ChainNode(1_500), advance=600, start_block=1_000, max_runs=3)
    campaign_dir = tmp_path / "campaign"
    out_dir = tmp_path / "dashboard_out"

    dash = refresh_campaign_analytics(campaign_dir=campaign_dir, out_dir=out_dir)
    _assert_no_floats(dash)
    assert dash["schema"] == DASHBOARD_SCHEMA
    assert dash["dashboard_sha256"] == compute_dashboard_sha256(dash)
    assert dash["panel_summary"]["from_block"] == 1_000
    assert dash["panel_summary"]["to_block"] == 2_700
    assert dash["panel_summary"]["block_span"] == 1_701
    assert dash["panel_summary"]["burns"] == 35
    assert [row["slice_label"] for row in dash["per_slice_drift"]] == [
        "0001-1000-1500",
        "0002-1501-2100",
        "0003-2101-2700",
    ]
    runs_gate = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert runs_gate["ok_runs"] == 3
    assert runs_gate["max_runs"] == 3
    assert runs_gate["max_runs_source"] == "campaign_state_detail"
    assert runs_gate["cumulative_requests"] == state["cumulative_requests"]
    assert runs_gate["campaign_max_requests"] == state["campaign_max_requests"]
    assert runs_gate["target_reached"] is True
    assert runs_gate["passed"] is False
    assert runs_gate["forward_event_span_seconds"] == 1_700
    assert runs_gate["blockers"] == ["forward_event_span_under_7d"]
    assert dash["execution_eligible"] is False
    assert dash["release_permitted"] is False


def test_high_base_fee_exact_boundary_and_offline_static_invariants(tmp_path: Path) -> None:
    """Exact 200_000_000 wei (0.2 Gwei) boundary and strict offline/Python 3.15 invariants."""
    small = 5 * 10**16
    campaign_dir, _ = _write_campaign(
        tmp_path / "campaign_boundary",
        [
            (
                1_000,
                1_099,
                [
                    (1_010, TRACKED, small, HIGH_BASE_FEE_THRESHOLD_WEI - 1),
                    (1_020, TRACKED, small, HIGH_BASE_FEE_THRESHOLD_WEI),
                    (1_030, ATOMIC_A, small, HIGH_BASE_FEE_THRESHOLD_WEI),
                ],
            )
        ],
    )
    traces_path = tmp_path / "boundary_traces.json"
    _write_bribe_traces(traces_path, campaign_dir, {1010: 93, 1020: 55, 1030: 131})
    dash = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "out_boundary",
        bribe_traces=traces_path,
    )
    row = dash["per_slice_drift"][0]
    assert row["burns"] == 3
    assert row["high_base_fee_burns"] == 2
    assert row["high_base_fee_tracked_wins"] == 1
    assert row["high_base_fee_tracked_share_bps"] == 5_000

    traces_gate = dash["phase1_gates"]["gates"]["high_base_fee_traces_30"]
    assert traces_gate["current"] == 2
    assert traces_gate["inventory_like_current"] == 1

    # Static source checks: no __future__ annotations, no network/RPC/subprocess modules.
    script_path = (
        Path(__file__).resolve().parents[2] / "scripts" / "refresh_reth_burn_campaign_analytics.py"
    )
    source = script_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"urllib", "http", "httpx", "requests", "socket", "subprocess", "web3", "aiohttp"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            assert all(alias.name != "annotations" for alias in node.names)
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module.split(".")[0] not in forbidden


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "running"),
        ("status", "stopped_fault"),
        ("status", "operator_required"),
        ("pending_resume", 2),
        ("runs_done", 3),
        ("last_to_block", 49_999),
        ("campaign_reserved", 0),
        ("cumulative_requests", 1),
    ],
)
def test_target_count_alone_cannot_close_inconsistent_campaign(
    tmp_path: Path, field: str, value: object
) -> None:
    campaign, state = _seven_day_campaign(tmp_path)
    state[field] = value
    (campaign / "campaign_state.json").write_bytes(canonical_json(state))
    dash = refresh_campaign_analytics(campaign_dir=campaign, out_dir=tmp_path / "out", max_runs=2)
    gate = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert gate["passed"] is False
    assert gate["target_reached"] is True
    assert gate["blockers"]


def _seven_day_campaign(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    return _write_campaign(
        tmp_path / "campaign",
        [
            (1_000, 26_199, [(1_000, TRACKED, 10**16, 120_000_000)]),
            (26_200, 51_400, [(51_400, ATOMIC_A, 10**16, 220_000_000)]),
        ],
        status="completed",
        detail="max runs 2 reached",
        max_runs_field=2,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("index", 1), ("index", True), ("from_block", 1_000), ("fault", {"stage": "logs"})],
)
def test_run_identity_must_match_its_panel(tmp_path: Path, field: str, value: object) -> None:
    campaign, state = _seven_day_campaign(tmp_path)
    state["runs"][1][field] = value
    (campaign / "campaign_state.json").write_bytes(canonical_json(state))
    dash = refresh_campaign_analytics(campaign_dir=campaign, out_dir=tmp_path / "out")
    gate = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert gate["passed"] is False
    assert "run_record_mismatch" in gate["blockers"]


def test_window_excludes_history_and_post_run_wait(tmp_path: Path) -> None:
    campaign, state = _write_campaign(
        tmp_path / "campaign",
        [
            (51_400, 51_499, [(51_400, TRACKED, 10**16, 120_000_000)]),
            (51_500, 51_599, [(51_500, ATOMIC_A, 10**16, 220_000_000)]),
        ],
        status="completed",
        detail="max runs 2 reached",
    )
    state["updated_at"] = "2027-02-01T01:02:03Z"
    (campaign / "campaign_state.json").write_bytes(canonical_json(state))
    base_panel, _ = _write_panel_dir(
        tmp_path / "history",
        from_block=1_000,
        to_block=51_399,
        head_block=51_411,
        burn_specs=[(1_000, TRACKED, 10**16, 120_000_000)],
    )
    dash = refresh_campaign_analytics(
        campaign_dir=campaign, base_panel=base_panel, out_dir=tmp_path / "out"
    )
    gate = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert gate["passed"] is False
    assert gate["forward_event_span_seconds"] == 1_200
    assert "forward_event_span_under_7d" in gate["blockers"]


@pytest.mark.parametrize("defect", ["missing_evidence", "panel_fault", "unmatched_log"])
def test_resealed_partial_campaign_cannot_pass(tmp_path: Path, defect: str) -> None:
    campaign, state = _seven_day_campaign(tmp_path)
    run = state["runs"][0]
    panel = campaign / run["dir"] / "panel.json"
    doc = _strict_loads(panel.read_bytes())
    if defect == "missing_evidence":
        doc["evidence"] = []
    elif defect == "panel_fault":
        doc["fault"] = {"stage": "logs", "error_type": "RateLimited", "detail": "429"}
    else:
        doc["burns"][0]["reth_wei"] = "1"
    run["panel_sha256"] = doc["panel_sha256"] = compute_panel_sha256(doc)
    panel.write_bytes(canonical_json(doc))
    (campaign / "campaign_state.json").write_bytes(canonical_json(state))
    dash = refresh_campaign_analytics(campaign_dir=campaign, out_dir=tmp_path / "out")
    gates = dash["phase1_gates"]["gates"]
    assert gates["campaign_runs_completed"]["passed"] is False
    if defect == "missing_evidence":
        assert gates["zero_gaps"]["evidence_sha256_verified"] is False


@pytest.mark.parametrize(
    "defect", ["missing", "partial", "tampered", "empty_frame", "wrong_fee", "foreign_panel"]
)
def test_trace_count_needs_complete_retained_evidence(tmp_path: Path, defect: str) -> None:
    rows = [(1_000 + i, TRACKED, 10**16, 250_000_000) for i in range(30)]
    campaign, _ = _write_campaign(tmp_path / "input", [(1_000, 1_499, rows)])
    path = tmp_path / "traces.json"
    doc = _write_bribe_traces(path, campaign, {1_000 + i: 55 for i in range(30)})
    if defect == "tampered":
        (tmp_path / doc["evidence"][0]["response_path"]).write_bytes(b"{}")
        with pytest.raises(RefreshRefused, match="bytes do not verify"):
            refresh_campaign_analytics(
                campaign_dir=campaign, out_dir=tmp_path / "out", bribe_traces=path
            )
        assert not (tmp_path / "out").exists()
        return
    if defect == "missing":
        doc["evidence"] = []
    elif defect == "partial":
        doc["fault"] = {"stage": "trace", "error_type": "RateLimited", "detail": "429"}
    elif defect == "foreign_panel":
        campaign, _ = _seven_day_campaign(tmp_path)
    else:
        method = "debug_traceTransaction" if defect == "empty_frame" else "eth_getBlockByNumber"
        entry = next(item for item in doc["evidence"] if item["method"] == method)
        response_path = tmp_path / entry["response_path"]
        response = _strict_loads(response_path.read_bytes())
        if defect == "empty_frame":
            response["result"] = {}
        else:
            response["result"]["baseFeePerGas"] = "0x1"
        response_path.write_bytes(canonical_json(response))
        entry["response_sha256"] = sha256_hex(response_path.read_bytes())
    doc["trace_sha256"] = compute_trace_sha256(doc)
    path.write_bytes(canonical_json(doc))
    dash = refresh_campaign_analytics(
        campaign_dir=campaign, out_dir=tmp_path / "out", bribe_traces=path
    )
    traces = dash["phase1_gates"]["gates"]["high_base_fee_traces_30"]
    assert traces["reported_high_base_fee_traces"] == 30
    assert traces["current"] == 0 and traces["passed"] is False
    assert dash["artifacts"]["bribe_traces"]["traces_used"] == 0
    assert dash["bribe_calibration"] is None
    assert traces["trace_evidence_complete"] is False
    assert dash["phase1_gates"]["overall_status"] == "PHASE1_BLOCKED_EVIDENCE"


def test_concurrent_state_change_refuses_mixed_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    campaign, state = _seven_day_campaign(tmp_path)

    def change_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
        manifest = run_merge(*args, **kwargs)
        state["status"] = "stopped_fault"
        (campaign / "campaign_state.json").write_bytes(canonical_json(state))
        return manifest

    monkeypatch.setattr(analytics, "run_merge", change_state)
    with pytest.raises(RefreshRefused, match="inputs changed"):
        refresh_campaign_analytics(campaign_dir=campaign, out_dir=tmp_path / "out")
    assert not (tmp_path / "out" / DASHBOARD_NAME).exists()


def test_journal_completion_target_takes_priority_over_cli(tmp_path: Path) -> None:
    campaign, state = _seven_day_campaign(tmp_path)
    del state["max_runs"]
    state["detail"] = "max runs 84 reached"
    (campaign / "campaign_state.json").write_bytes(canonical_json(state))
    dash = refresh_campaign_analytics(campaign_dir=campaign, out_dir=tmp_path / "out", max_runs=2)
    runs = dash["phase1_gates"]["gates"]["campaign_runs_completed"]
    assert runs["max_runs"] == 84
    assert runs["passed"] is False
    assert "completion_mismatch" in runs["blockers"]


def test_base_panel_must_replay_logs_for_burn_count(tmp_path: Path) -> None:
    base, campaign, _, _ = _wave8_sample_fixture(tmp_path)
    doc = _strict_loads(base.read_bytes())
    for entry in doc["evidence"]:
        entry["method"] = "eth_feeHistory"
    doc["panel_sha256"] = compute_panel_sha256(doc)
    base.write_bytes(canonical_json(doc))
    dash = refresh_campaign_analytics(
        campaign_dir=campaign, base_panel=base, out_dir=tmp_path / "out"
    )
    assert dash["phase1_gates"]["gates"]["zero_gaps"]["passed"] is False
    assert dash["phase1_gates"]["overall_status"] == "PHASE1_BLOCKED_EVIDENCE"
