"""Offline unit & E2E tests for scripts/merge_reth_burn_bribe_traces.py."""

import ast
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_TRACES_SCHEMA,
    compute_trace_sha256,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    compute_panel_sha256,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.collect_reth_burn_bribe_traces import (
    TRACES_NAME,
    collect_bribe_traces,
)
from scripts.merge_reth_burn_bribe_traces import (
    HIGH_BASE_FEE_THRESHOLD_WEI,
    MANIFEST_NAME,
    MANIFEST_SCHEMA,
    TraceMergeRefused,
    main,
    run_merge,
)
from scripts.merge_reth_burn_panels import CAMPAIGN_STATE_SCHEMA
from scripts.refresh_reth_burn_campaign_analytics import refresh_campaign_analytics
from tests.unit.test_collect_reth_burn_bribe_traces import (
    ATM,
    FROM_BLOCK,
    HEAD_HASH,
    INV,
    MINER_A,
    MINER_B,
    MP1,
    URL,
    ExtendedFakeNode,
    _burn,
    _call_frame,
    _panel_dict,
    _receipt,
    _rpc_receipt,
    _tx,
    _write_panel,
)


def _strict_parse_no_floats(raw: bytes) -> Any:
    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            assert k not in out, f"duplicate key {k!r}"
            out[k] = v
        return out

    def reject(token: str) -> object:
        raise AssertionError(f"float/constant found in JSON: {token!r}")

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=no_dupes,
        parse_float=reject,
        parse_constant=reject,
    )


def _collect_run(
    panel_path: Path,
    panel_dict: dict[str, Any],
    out_dir: Path,
    *,
    rpc_receipts: dict[str, dict[str, Any]] | None = None,
    frames: dict[str, dict[str, Any]] | None = None,
    fail: dict[int, tuple[int, bytes] | Exception] | None = None,
    max_traces: int = 48,
    max_requests: int = 200,
    rpc_url: str = URL,
    **kwargs: Any,
) -> tuple[Path, dict[str, Any]]:
    node = ExtendedFakeNode(
        out_dir,
        panel=panel_dict,
        rpc_receipts=rpc_receipts,
        frames=frames,
        fail=fail,
        cap=max_requests,
    )

    def post(url: str, body: bytes) -> tuple[int, bytes]:
        assert url == rpc_url
        return node(URL, body)

    doc = collect_bribe_traces(
        panel_path,
        out_dir,
        rpc_url=rpc_url,
        max_traces=max_traces,
        max_requests=max_requests,
        min_interval_ms=0,
        http_post=post,
        sleep=lambda _: None,
        **kwargs,
    )
    return out_dir / TRACES_NAME, doc


def _build_two_wave_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    """Build two disjoint collected bribe trace runs (low+mid wave + targeted high-baseFee wave)."""
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    rpc_receipts: dict[str, dict[str, Any]] = {}
    frames: dict[str, dict[str, Any]] = {}

    # 2 low-fee + 1 mid-high (0.25gwei) with receipts
    specs_with_receipts = [
        (1, INV, False, 80_000_000, 10**17, 10_000),
        (2, ATM, True, 120_000_000, 2 * 10**17, 50_000_000_000_000),
        (3, INV, False, 250_000_000, 3 * 10**17, 20_000_000_000_000),
        (4, ATM, True, 300_000_000, 5 * 10**17, 150_000_000_000_000),
        (5, INV, False, 500_000_000, 4 * 10**17, 80_000_000_000_000),
    ]
    for tx_n, burner, atomic, fee, reth, coinbase in specs_with_receipts:
        blk = FROM_BLOCK + tx_n * 10
        burns.append(_burn(blk, tx_n, burner, reth, fee=fee))
        receipts.append(_receipt(blk, tx_n, burner, atomic=atomic, base_fee=fee))
        miner = MINER_A if blk % 2 == 0 else MINER_B
        frames[_tx(tx_n)] = _call_frame(
            miner=miner,
            coinbase_wei=coinbase,
            minipools=[(MP1, 85_000)],
            venues=["ekubo"] if atomic else None,
        )

    # 2 unsampled high-baseFee burns (0.4-0.8gwei atm + 0.8gwei+ inv)
    unsampled = [
        (6, ATM, True, 600_000_000, 8 * 10**17, 250_000_000_000_000),
        (7, INV, False, 900_000_000, 6 * 10**17, 120_000_000_000_000),
    ]
    for tx_n, burner, atomic, fee, reth, coinbase in unsampled:
        blk = FROM_BLOCK + tx_n * 10
        burns.append(_burn(blk, tx_n, burner, reth, fee=fee))
        miner = MINER_A if blk % 2 == 0 else MINER_B
        rpc_receipts[_tx(tx_n)] = _rpc_receipt(
            blk,
            _tx(tx_n),
            burner=burner,
            atomic=atomic,
            gas_used=230_000 if atomic else 194_000,
            effective_gas_price=fee + (20_000_000 if atomic else 0),
        )
        frames[_tx(tx_n)] = _call_frame(
            miner=miner,
            coinbase_wei=coinbase,
            minipools=[(MP1, 85_000)],
            venues=["univ4"] if atomic else None,
        )

    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)

    # Wave 1: 3 traces <= 0.25 Gwei from receipts only (no include_panel_burns)
    run1_path, doc1 = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "run1",
        frames=frames,
        max_base_fee_wei=250_000_000,
        max_traces=3,
    )
    # Wave 2: targeted high-baseFee excluding Wave 1 + include_panel_burns
    run2_path, doc2 = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "run2",
        rpc_receipts=rpc_receipts,
        frames=frames,
        min_base_fee_wei=HIGH_BASE_FEE_THRESHOLD_WEI,
        exclude_traces_paths=[run1_path],
        prioritize_highest_base_fee_bands=True,
        include_panel_burns=True,
        max_traces=10,
    )
    return run1_path, run2_path, doc1, doc2


def _rewrite_traces(src: Path, dst_dir: Path, mutate: Callable[[dict[str, Any]], None]) -> Path:
    shutil.copytree(src.parent, dst_dir)
    target = dst_dir / TRACES_NAME
    doc = json.loads(target.read_bytes())
    mutate(doc)
    doc["trace_sha256"] = compute_trace_sha256(doc)
    target.write_bytes(canonical_json(doc))
    return target


def _write_minimal_campaign(campaign_dir: Path) -> Path:
    """Create a 1-run valid campaign_dir so refresh_reth_burn_campaign_analytics runs E2E."""
    run_rel = "runs/0001-20000000-20000100"
    run_dir = campaign_dir / run_rel
    (run_dir / "evidence").mkdir(parents=True, exist_ok=True)
    req_bytes = canonical_json({"method": "eth_getLogs"})
    resp_bytes = canonical_json({"result": []})
    (run_dir / "evidence/001.req").write_bytes(req_bytes)
    (run_dir / "evidence/001.resp").write_bytes(resp_bytes)
    burns = [
        _burn(20_000_010, 101, INV, 2 * 10**17, fee=250_000_000),
        _burn(20_000_020, 102, ATM, 3 * 10**17, fee=500_000_000),
    ]
    receipts = [
        _receipt(20_000_010, 101, INV, atomic=False, base_fee=250_000_000),
        _receipt(20_000_020, 102, ATM, atomic=True, base_fee=500_000_000),
    ]
    panel_body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": URL,
        "head_block": 20_000_112,
        "head_block_hash": HEAD_HASH,
        "from_block": 20_000_000,
        "to_block": 20_000_100,
        "retrieved_at": "2026-12-23T12:00:00Z",
        "requests_used": 5,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": INV,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "fixture",
        },
        "evidence": [
            {
                "id": 1,
                "method": "eth_getLogs",
                "status_code": 200,
                "request_sha256": sha256_hex(req_bytes),
                "response_sha256": sha256_hex(resp_bytes),
                "request_path": "evidence/001.req",
                "response_path": "evidence/001.resp",
            }
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }
    panel_doc = {**panel_body, "panel_sha256": compute_panel_sha256(panel_body)}
    (run_dir / "panel.json").write_bytes(canonical_json(panel_doc))
    state = {
        "schema": CAMPAIGN_STATE_SCHEMA,
        "chain_id": 1,
        "rpc_url": URL,
        "created_at": "2026-12-23T09:00:00Z",
        "updated_at": "2026-12-23T12:00:00Z",
        "campaign_ledger": "campaign.sqlite3",
        "campaign_max_requests": 1_000,
        "status": "running",
        "detail": None,
        "runs_done": 1,
        "last_to_block": 20_000_100,
        "pending_resume": None,
        "cumulative_requests": 5,
        "campaign_reserved": 20,
        "runs": [
            {
                "index": 1,
                "dir": run_rel,
                "status": "ok",
                "attempts": 1,
                "from_block": 20_000_000,
                "to_block": 20_000_100,
                "head_block": 20_000_112,
                "requests_used": 5,
                "panel_sha256": panel_doc["panel_sha256"],
                "fault": None,
                "faults": [],
            }
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }
    (campaign_dir / "campaign_state.json").write_bytes(canonical_json(state))
    return campaign_dir


# --------------------------------------------------------------------------- core merge & E2E


def test_merge_two_disjoint_runs_and_e2e_model_and_campaign_refresh(tmp_path: Path) -> None:
    run1_path, run2_path, doc1, doc2 = _build_two_wave_fixture(tmp_path)
    out_dir = tmp_path / "merged"
    manifest = run_merge(out_dir, traces_paths=[run1_path, run2_path])

    merged_path = out_dir / TRACES_NAME
    manifest_path = out_dir / MANIFEST_NAME
    merged_raw = _strict_parse_no_floats(merged_path.read_bytes())
    manifest_raw = _strict_parse_no_floats(manifest_path.read_bytes())
    assert manifest_raw == manifest

    # Schema, integrity, authority, and ordering checks
    assert merged_raw["schema"] == BRIBE_TRACES_SCHEMA
    assert merged_raw["chain_id"] == 1
    assert merged_raw["fault"] is None
    assert merged_raw["execution_eligible"] is False
    assert merged_raw["release_permitted"] is False
    assert merged_raw["trace_sha256"] == compute_trace_sha256(merged_raw)
    assert merged_raw["requests_used"] == doc1["requests_used"] + doc2["requests_used"]

    # Deterministic sort by (block_number, tx_index, tx_hash)
    keys = [(t["block_number"], t["tx_index"], t["tx_hash"]) for t in merged_raw["traces"]]
    assert keys == sorted(keys)
    assert len(merged_raw["traces"]) == len(doc1["traces"]) + len(doc2["traces"]) == 7

    # Every merged relative evidence path resolves to the exact original verified bytes
    assert [e["id"] for e in merged_raw["evidence"]] == list(
        range(1, len(doc1["evidence"]) + len(doc2["evidence"]) + 1)
    )
    for entry in merged_raw["evidence"]:
        req_file = out_dir / entry["request_path"]
        res_file = out_dir / entry["response_path"]
        assert sha256_hex(req_file.read_bytes()) == entry["request_sha256"]
        assert sha256_hex(res_file.read_bytes()) == entry["response_sha256"]

    # Manifest integrity and high-baseFee breakdown
    assert manifest["schema"] == MANIFEST_SCHEMA
    assert manifest["merged_trace_sha256"] == merged_raw["trace_sha256"]
    assert manifest["deduplicated_traces"] == 0
    assert manifest["partial_dataset"] is False
    assert manifest["high_base_fee_traces"] == 5
    assert manifest["high_base_fee_inventory_traces"] == 3
    assert manifest["high_base_fee_atomic_traces"] == 2
    assert manifest["by_base_fee_band"]["0.8gwei+"]["total"] == 1
    assert manifest["by_base_fee_band"]["0.4-0.8gwei"]["total"] == 2
    assert manifest["by_base_fee_band"]["0.2-0.4gwei"]["total"] == 2
    assert manifest["execution_eligible"] is False and manifest["release_permitted"] is False
    m_body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    assert manifest["manifest_sha256"] == sha256_hex(canonical_json(m_body))

    # Order independence: swapping input order produces identical trace_sha256!
    out_rev = tmp_path / "merged_rev"
    manifest_rev = run_merge(out_rev, traces_paths=[run2_path, run1_path])
    assert manifest_rev["merged_trace_sha256"] == manifest["merged_trace_sha256"]

    # End-to-end 1: load_bribe_traces + fit_bribe_model
    dataset = load_bribe_traces(merged_path)
    assert dataset.trace_sha256 == merged_raw["trace_sha256"]
    assert len(dataset.traces) == 7
    model = fit_bribe_model(dataset, allow_partial=False)
    assert model.partial_dataset is False
    assert model.find_cell(BurnerClass.INVENTORY_LIKE, "0.8gwei+").n == 1
    assert model.find_cell(BurnerClass.ATOMIC_LIKE, "0.4-0.8gwei").n == 1

    # End-to-end 2: refresh_reth_burn_campaign_analytics.py consumes merged bribe_traces.json!
    campaign_dir = _write_minimal_campaign(tmp_path / "campaign")
    dashboard = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "analytics_out",
        bribe_traces=merged_path,
    )
    gate3 = dashboard["phase1_gates"]["gates"]["high_base_fee_traces_30"]
    assert gate3["bribe_traces_provided"] is True
    assert gate3["trace_sha256"] == merged_raw["trace_sha256"]
    assert gate3["current"] == 5
    assert gate3["inventory_like_current"] == 3
    assert dashboard["bribe_calibration"]["traces_used"] == 7
    assert dashboard["bribe_calibration"]["partial_dataset"] is False


def test_merge_closes_phase1_gate3_end_to_end_when_30_high_base_fee_reached(
    tmp_path: Path,
) -> None:
    """Two runs (16 + 16 high-baseFee traces, 2 overlap = 30 total, 15 inv) flip Gate #3 to PASS."""
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    frames: dict[str, dict[str, Any]] = {}
    for i in range(1, 31):
        blk = FROM_BLOCK + i * 5
        is_inv = i <= 15
        burner = INV if is_inv else ATM
        fee = 900_000_000 if i <= 2 else (500_000_000 if i <= 10 else 250_000_000)
        burns.append(_burn(blk, i, burner, 2 * 10**17, fee=fee))
        receipts.append(_receipt(blk, i, burner, atomic=not is_inv, base_fee=fee))
        miner = MINER_A if blk % 2 == 0 else MINER_B
        frames[_tx(i)] = _call_frame(
            miner=miner,
            coinbase_wei=50_000_000_000_000,
            minipools=[(MP1, 85_000)],
            venues=["ekubo"] if not is_inv else None,
        )
    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)

    # Run A: exclude txs 17..30 -> traces 1..16 (16 traces)
    run_a, _ = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "run_a",
        frames=frames,
        exclude_tx_hashes={_tx(i) for i in range(17, 31)},
        max_traces=20,
        max_requests=100,
    )
    # Run B: exclude txs 1..14 -> traces 15..30 (16 traces; overlaps on 15 & 16!)
    run_b, _ = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "run_b",
        frames=frames,
        exclude_tx_hashes={_tx(i) for i in range(1, 15)},
        max_traces=20,
        max_requests=100,
    )
    merged_dir = tmp_path / "merged_gate3"
    manifest = run_merge(merged_dir, traces_paths=[run_a, run_b])
    assert manifest["traces"] == 30
    assert manifest["deduplicated_traces"] == 2
    assert manifest["high_base_fee_traces"] == 30
    assert manifest["high_base_fee_inventory_traces"] == 15

    campaign_dir = _write_minimal_campaign(tmp_path / "campaign_gate3")
    dashboard = refresh_campaign_analytics(
        campaign_dir=campaign_dir,
        out_dir=tmp_path / "dash_gate3",
        bribe_traces=merged_dir / TRACES_NAME,
    )
    gate3 = dashboard["phase1_gates"]["gates"]["high_base_fee_traces_30"]
    assert gate3["passed"] is True and gate3["status"] == "PASS"
    assert gate3["current"] == 30 and gate3["inventory_like_current"] == 15


# --------------------------------------------------------------------------- dedupe & conflicts


def test_merge_deduplicates_identical_and_rejects_conflicting_trace_or_block(
    tmp_path: Path,
) -> None:
    burns = [
        _burn(FROM_BLOCK + 10, 1, INV, 10**17, fee=250_000_000),
        _burn(FROM_BLOCK + 20, 2, ATM, 2 * 10**17, fee=500_000_000),
        _burn(FROM_BLOCK + 30, 3, INV, 3 * 10**17, fee=900_000_000),
    ]
    receipts = [
        _receipt(FROM_BLOCK + 10, 1, INV, atomic=False, base_fee=250_000_000),
        _receipt(FROM_BLOCK + 20, 2, ATM, atomic=True, base_fee=500_000_000),
        _receipt(FROM_BLOCK + 30, 3, INV, atomic=False, base_fee=900_000_000),
    ]
    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)
    frames = {
        _tx(1): _call_frame(miner=MINER_A, coinbase_wei=1_000),
        _tx(2): _call_frame(miner=MINER_A, coinbase_wei=2_000, venues=["univ4"]),
        _tx(3): _call_frame(miner=MINER_A, coinbase_wei=3_000),
    }

    run_a, _ = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "a",
        frames=frames,
        exclude_tx_hashes={_tx(3)},
    )
    run_b, _ = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "b",
        frames=frames,
        exclude_tx_hashes={_tx(1)},
    )
    manifest = run_merge(tmp_path / "ok_dedupe", traces_paths=[run_a, run_b])
    assert manifest["traces"] == 3 and manifest["deduplicated_traces"] == 1

    # Conflicting trace field on overlapping _tx(2) -> fail closed with ValueError
    frames_conflict = dict(frames)
    frames_conflict[_tx(2)] = _call_frame(miner=MINER_A, coinbase_wei=999_999, venues=["univ4"])
    run_conflict, _ = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "c_conflict",
        frames=frames_conflict,
        exclude_tx_hashes={_tx(1)},
    )
    bad_out = tmp_path / "should_not_exist"
    with pytest.raises(TraceMergeRefused, match="conflicting duplicate trace"):
        run_merge(bad_out, traces_paths=[run_a, run_conflict])
    assert not bad_out.exists()

    # Conflicting block header (different miner on shared block FROM_BLOCK+20) -> fail closed
    def mutate_miner(doc: dict[str, Any]) -> None:
        for blk in doc["blocks"]:
            if blk["block_number"] == FROM_BLOCK + 20:
                blk["miner"] = MINER_B
        for tr in doc["traces"]:
            if tr["block_number"] == FROM_BLOCK + 20:
                tr["miner"] = MINER_B

    run_bad_block = _rewrite_traces(run_b, tmp_path / "b_bad_block", mutate_miner)
    with pytest.raises(TraceMergeRefused, match="conflicting duplicate block"):
        run_merge(tmp_path / "bad_blk_out", traces_paths=[run_a, run_bad_block])


# --------------------------------------------------------------------------- fail-closed checks


def test_merge_fails_closed_on_tampering_evidence_symlinks_escape_and_invalid_inputs(
    tmp_path: Path,
) -> None:
    run1, run2, _, _ = _build_two_wave_fixture(tmp_path)

    # < 2 inputs refused
    with pytest.raises(TraceMergeRefused, match="at least 2"):
        run_merge(tmp_path / "one", traces_paths=[run1])

    # Duplicate input path refused
    with pytest.raises(TraceMergeRefused, match="more than once"):
        run_merge(tmp_path / "dup_path", traces_paths=[run1, run1])

    # Duplicate identical content (different path, same trace_sha256) refused
    copy1 = tmp_path / "copy1"
    shutil.copytree(run1.parent, copy1)
    with pytest.raises(TraceMergeRefused, match="duplicate input trace_sha256"):
        run_merge(tmp_path / "dup_sha", traces_paths=[run1, copy1 / TRACES_NAME])

    # Tampered trace_sha256 refused
    bad_sha_dir = tmp_path / "bad_sha"
    shutil.copytree(run2.parent, bad_sha_dir)
    raw = json.loads((bad_sha_dir / TRACES_NAME).read_bytes())
    raw["requests_used"] += 1
    (bad_sha_dir / TRACES_NAME).write_bytes(canonical_json(raw))
    with pytest.raises(TraceMergeRefused, match="trace_sha256 mismatch"):
        run_merge(tmp_path / "out_bad_sha", traces_paths=[run1, bad_sha_dir / TRACES_NAME])

    # Tampered evidence response bytes refused
    bad_ev_dir = tmp_path / "bad_ev"
    shutil.copytree(run2.parent, bad_ev_dir)
    ev_doc = json.loads((bad_ev_dir / TRACES_NAME).read_bytes())
    resp_file = bad_ev_dir / ev_doc["evidence"][0]["response_path"]
    resp_file.write_bytes(resp_file.read_bytes() + b" ")
    with pytest.raises(TraceMergeRefused, match="SHA-256 mismatch"):
        run_merge(tmp_path / "out_bad_ev", traces_paths=[run1, bad_ev_dir / TRACES_NAME])

    # Missing evidence file refused
    missing_ev_dir = tmp_path / "missing_ev"
    shutil.copytree(run2.parent, missing_ev_dir)
    (missing_ev_dir / ev_doc["evidence"][0]["request_path"]).unlink()
    with pytest.raises(TraceMergeRefused, match="evidence file missing"):
        run_merge(tmp_path / "out_miss", traces_paths=[run1, missing_ev_dir / TRACES_NAME])

    # Path escape (..) in evidence path refused
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    escape_run = _rewrite_traces(
        run2,
        tmp_path / "escape_run",
        lambda d: d["evidence"][0].update(
            request_path="../outside.bin", request_sha256=sha256_hex(b"secret")
        ),
    )
    with pytest.raises(TraceMergeRefused, match="escapes input directory"):
        run_merge(tmp_path / "out_escape", traces_paths=[run1, escape_run])

    # Symlinked evidence file refused
    sym_ev_dir = tmp_path / "sym_ev"
    shutil.copytree(run2.parent, sym_ev_dir)
    ev_target = sym_ev_dir / ev_doc["evidence"][0]["request_path"]
    saved = ev_target.read_bytes()
    real_outside = tmp_path / "real_req.bin"
    real_outside.write_bytes(saved)
    ev_target.unlink()
    os.symlink(real_outside, ev_target)
    with pytest.raises(TraceMergeRefused, match="symlink"):
        run_merge(tmp_path / "out_sym_ev", traces_paths=[run1, sym_ev_dir / TRACES_NAME])

    # Symlinked input file refused
    sym_in = tmp_path / "sym_traces.json"
    os.symlink(run2, sym_in)
    with pytest.raises(TraceMergeRefused, match="symlink"):
        run_merge(tmp_path / "out_sym_in", traces_paths=[run1, sym_in])

    # Float literal and duplicate JSON key refused
    p_float = tmp_path / "float_traces.json"
    p_float.write_text('{"schema": "oasis.reth-burn-bribe-traces.v1", "x": 1.5}')
    with pytest.raises(TraceMergeRefused, match="non-integer"):
        run_merge(tmp_path / "out_float", traces_paths=[run1, p_float])

    p_dupe = tmp_path / "dupe_traces.json"
    p_dupe.write_text('{"a": 1, "a": 2}')
    with pytest.raises(TraceMergeRefused, match="duplicate JSON key"):
        run_merge(tmp_path / "out_dupe", traces_paths=[run1, p_dupe])

    # Incompatible tracer_config refused
    diff_tracer = _rewrite_traces(
        run2,
        tmp_path / "diff_tracer",
        lambda d: d["tracer_config"].update(tracerConfig={"onlyTopCall": True}),
    )
    with pytest.raises(TraceMergeRefused, match="tracer_config differs"):
        run_merge(tmp_path / "out_tracer", traces_paths=[run1, diff_tracer])

    # Non-empty out_dir refused; empty existing out_dir accepted; symlinked out_dir refused
    non_empty = tmp_path / "non_empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("hi")
    with pytest.raises(FileExistsError, match="new or empty"):
        run_merge(non_empty, traces_paths=[run1, run2])

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    sym_out = tmp_path / "sym_out"
    os.symlink(empty_dir, sym_out)
    with pytest.raises(TraceMergeRefused, match="symlink"):
        run_merge(sym_out, traces_paths=[run1, run2])

    manifest_empty = run_merge(empty_dir, traces_paths=[run1, run2])
    assert manifest_empty["traces"] == 7


def test_merge_partial_dataset_refused_by_default_and_allowed_with_flag(tmp_path: Path) -> None:
    burns = [
        _burn(FROM_BLOCK + 10, 1, INV, 10**17, fee=250_000_000),
        _burn(FROM_BLOCK + 20, 2, ATM, 2 * 10**17, fee=500_000_000),
        _burn(FROM_BLOCK + 30, 3, INV, 3 * 10**17, fee=900_000_000),
    ]
    receipts = [
        _receipt(FROM_BLOCK + 10, 1, INV, atomic=False, base_fee=250_000_000),
        _receipt(FROM_BLOCK + 20, 2, ATM, atomic=True, base_fee=500_000_000),
        _receipt(FROM_BLOCK + 30, 3, INV, atomic=False, base_fee=900_000_000),
    ]
    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)
    frames = {
        _tx(1): _call_frame(miner=MINER_A, coinbase_wei=1_000),
        _tx(2): _call_frame(miner=MINER_A, coinbase_wei=2_000, venues=["univ4"]),
        _tx(3): _call_frame(miner=MINER_A, coinbase_wei=3_000),
    }

    ok_run, _ = _collect_run(
        panel_path, panel_dict, tmp_path / "ok", frames=frames, exclude_tx_hashes={_tx(2), _tx(3)}
    )
    # Faulted partial run: chainId(1), block2(2), trace2(3), block3(4), 429 on trace3(5)
    partial_run, partial_doc = _collect_run(
        panel_path,
        panel_dict,
        tmp_path / "partial",
        frames=frames,
        exclude_tx_hashes={_tx(1)},
        fail={5: (429, b"")},
    )
    assert partial_doc["fault"]["error_type"] == "RateLimited"
    assert len(partial_doc["traces"]) == 1

    # Default (allow_partial=False) refuses and does not create out_dir
    refused_dir = tmp_path / "refused_partial"
    with pytest.raises(TraceMergeRefused, match="partial/faulted"):
        run_merge(refused_dir, traces_paths=[ok_run, partial_run])
    assert not refused_dir.exists()

    # Input explicitly marked partial_dataset=true also refused by default
    marked_partial = tmp_path / "marked_partial.json"
    marked_partial.write_text(json.dumps({"schema": BRIBE_TRACES_SCHEMA, "partial_dataset": True}))
    with pytest.raises(TraceMergeRefused, match="partial_dataset=true"):
        run_merge(tmp_path / "refused_marked", traces_paths=[ok_run, marked_partial])

    # With allow_partial=True: merges cleanly, records fault + partial_dataset=True
    allowed_dir = tmp_path / "allowed_partial"
    manifest = run_merge(allowed_dir, traces_paths=[ok_run, partial_run], allow_partial=True)
    assert manifest["partial_dataset"] is True
    assert manifest["fault"]["error_type"] == "InputFaulted"
    assert manifest["traces"] == 2
    ds = load_bribe_traces(allowed_dir / TRACES_NAME)
    assert ds.fault is not None and ds.fault.stage == "merge"
    with pytest.raises(ValueError, match="allow_partial=False"):
        fit_bribe_model(ds, allow_partial=False)
    model = fit_bribe_model(ds, allow_partial=True)
    assert model.partial_dataset is True and model.traces_used == 2


def test_merge_multi_panel_and_multi_source_provenance(tmp_path: Path) -> None:
    # Panel 1 (earlier window, source A)
    p1_burns = [_burn(FROM_BLOCK + 10, 1, INV, 10**17, fee=250_000_000)]
    p1_receipts = [_receipt(FROM_BLOCK + 10, 1, INV, atomic=False, base_fee=250_000_000)]
    p1_dict = _panel_dict(p1_burns, p1_receipts)
    p1_path = tmp_path / "panel1.json"
    p1_path.write_bytes(canonical_json(p1_dict))

    # Panel 2 (different panel_sha256, different source URL)
    p2_burns = [_burn(FROM_BLOCK + 90, 2, ATM, 5 * 10**17, fee=850_000_000)]
    p2_receipts = [_receipt(FROM_BLOCK + 90, 2, ATM, atomic=True, base_fee=850_000_000)]
    p2_dict = _panel_dict(p2_burns, p2_receipts)
    p2_path = tmp_path / "panel2.json"
    p2_path.write_bytes(canonical_json(p2_dict))
    assert p1_dict["panel_sha256"] != p2_dict["panel_sha256"]

    url_b = "https://other.invalid/rpc"
    run1, _ = _collect_run(
        p1_path, p1_dict, tmp_path / "r1", frames={_tx(1): _call_frame(miner=MINER_A)}
    )
    run2, _ = _collect_run(
        p2_path,
        p2_dict,
        tmp_path / "r2",
        rpc_url=url_b,
        frames={_tx(2): _call_frame(miner=MINER_A, venues=["ekubo"])},
    )
    out = tmp_path / "multi_panel"
    manifest = run_merge(out, traces_paths=[run1, run2])
    expected_panel_sha = sha256_hex(
        canonical_json(sorted([p1_dict["panel_sha256"], p2_dict["panel_sha256"]]))
    )
    assert manifest["merged_panel_sha256"] == expected_panel_sha
    ds = load_bribe_traces(out / TRACES_NAME)
    assert ds.panel_sha256 == expected_panel_sha
    assert len(ds.traces) == 2
    assert {item["panel_sha256"] for item in manifest["inputs"]} == {
        p1_dict["panel_sha256"],
        p2_dict["panel_sha256"],
    }


def test_merge_cli_traces_and_traces_list_and_stdout_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run1, run2, _, _ = _build_two_wave_fixture(tmp_path)

    # 1. CLI via repeatable --traces
    out_cli = tmp_path / "cli_out"
    rc = main(["--traces", str(run1), "--traces", str(run2), "--out-dir", str(out_cli)])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert len(stdout.strip().splitlines()) == 1
    summary = _strict_parse_no_floats(stdout.encode("utf-8"))
    assert summary["traces"] == 7
    assert summary["high_base_fee_traces"] == 5
    assert summary["high_base_fee_inventory_traces"] == 3
    assert set(summary["by_base_fee_band"]) == set(BASE_FEE_BAND_LABELS)
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False
    assert summary["trace_sha256"] == load_bribe_traces(out_cli / TRACES_NAME).trace_sha256

    # 2. CLI via newline-delimited --traces-list (with comments and blank lines)
    list_txt = tmp_path / "traces.txt"
    list_txt.write_text(f"# Wave 8 + Wave 11\n\n{run1}\n{run2}\n")
    out_txt = tmp_path / "cli_txt"
    assert main(["--traces-list", str(list_txt), "--out-dir", str(out_txt)]) == 0
    s_txt = json.loads(capsys.readouterr().out)
    assert s_txt["trace_sha256"] == summary["trace_sha256"]

    # 3. CLI via JSON array --traces-list
    list_json = tmp_path / "traces.json"
    list_json.write_text(json.dumps([str(run1), str(run2)]))
    out_json = tmp_path / "cli_json"
    assert main(["--traces-list", str(list_json), "--out-dir", str(out_json)]) == 0
    s_json = json.loads(capsys.readouterr().out)
    assert s_json["trace_sha256"] == summary["trace_sha256"]

    # 4. Refusal exit code 2 on existing out-dir or < 2 inputs
    assert main(["--traces", str(run1), "--traces", str(run2), "--out-dir", str(out_cli)]) == 2
    assert main(["--traces", str(run1), "--out-dir", str(tmp_path / "single")]) == 2


def test_merge_script_has_zero_network_imports() -> None:
    script = Path(__file__).parents[2] / "scripts" / "merge_reth_burn_bribe_traces.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    banned = {"httpx", "requests", "urllib", "urllib3", "aiohttp", "socket", "http", "web3"}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    assert not (found & banned), f"offline merger must not import network modules: {found & banned}"
    assert RETH_TOKEN and WETH and ETHER_DEPOSITED_TOPIC0 and TOKENS_BURNED_TOPIC0
