"""Deterministic offline unit tests for the rETH burn split counterfactual backtester."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_bribe_model import BRIBE_TRACES_SCHEMA, compute_trace_sha256
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    assign_base_fee_band,
    assign_size_bucket,
    compute_panel_sha256,
)
from oasis_agent.fastpath.burn_competition import (
    SIZE_BUCKET_LABELS as COMP_SIZE_LABELS,
)
from oasis_agent.fastpath.reth_split_backtest import (
    DEFAULT_EKUBO_ATOMIC_GAS,
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_INVENTORY_1D_GAS,
    DEFAULT_INVENTORY_CAP_RETH_WEI,
    DEFAULT_SINGLE_ATOMIC_GAS,
    PROBE_SCHEMA,
    REGIME_DUAL_SPLIT,
    REGIME_LIGHT_INVENTORY,
    REGIME_SINGLE_ATOMIC,
    REGIME_TRI_SPLIT,
    REGIME_UNPROFITABLE,
    REGIMES,
    REPORT_SCHEMA,
    SIZE_BUCKET_LABELS,
    StrictJsonError,
    compute_probe_report_sha256,
    load_strict_json_file,
    loads_strict_json,
    parse_burn_panel,
    parse_probe_orderbook,
    run_split_backtest,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_split_backtest as cli

WAD = 10**18
GWEI = 10**9
EXCHANGE_RATE_WAD = 1_178_421_092_960_049_621
PROBE_BLOCK = 26_701_700
PROBE_BLOCK_HASH = "0x" + "ab" * 32
TRACKED_BURNER = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATOMIC_BURNER = "0x" + "44" * 20


def _tx_hash(idx: int) -> str:
    return f"0x{idx:064x}"


def _block_hash(blk: int) -> str:
    return f"0x{blk:064x}"


def _make_probe(
    *,
    exchange_rate_wad: int = EXCHANGE_RATE_WAD,
    pools: list[dict[str, Any]] | None = None,
    tick_deltas_by_venue: dict[str, list[dict[str, Any]]] | None = None,
    fault: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a Wave-14-calibrated synthetic probe matching real mainnet pool geometry.

    Includes ``univ4_eth_reth_c1acf514`` with its exact ``-1435`` liquidity cliff (~11.29 rETH
    capacity) and ``univ3_100`` with multi-tick liquidity (>224 rETH capacity) so mega-burns
    above ~12.4 rETH fail single-tick routing and are rescued by bitmap multi-tick tri-splits.
    """
    default_pools: list[dict[str, Any]] = [
        {
            "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "effective_cost_wad": "1170225758251795544",
            "fee_pips": 100,
            "liquidity": "207231076146990996711",
            "orientation": "reth_weth",
            "spot_rate_wad": "1170108735675970363",
            "sqrt_price_x96": "85702342881059841580779280873",
            "status": "ok",
            "tick": 1571,
            "tick_spacing": 1,
            "usable": True,
            "venue": "univ3_100",
        },
        {
            "address": "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613",
            "effective_cost_wad": "1169998155239737082",
            "fee_pips": 500,
            "liquidity": "37547080933288728225",
            "orientation": "reth_weth",
            "spot_rate_wad": "1169413156162117213",
            "sqrt_price_x96": "85676865908652619632824780235",
            "status": "ok",
            "tick": 1565,
            "tick_spacing": 10,
            "usable": True,
            "venue": "univ3_500",
        },
        {
            "address": "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
            "effective_cost_wad": "1170649276612330982",
            "fee_pips": 20500,
            "liquidity": "3644117579514972831030",
            "orientation": "eth_reth",
            "pool_id": "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741",
            "spot_rate_wad": "1146650966441778195",
            "sqrt_price_x96": "73988455748230334615423663893",
            "status": "ok",
            "tick": -1369,
            "tick_spacing": 205,
            "usable": True,
            "venue": "univ4_eth_reth_c1acf514",
        },
        {
            "address": "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
            "effective_cost_wad": "1169734295779851845",
            "fee_pips": 500,
            "liquidity": "12664809691715895223",
            "orientation": "eth_reth",
            "pool_id": "0xe8cd99d03f69ff1b14b27c1974d2665693d2d8cf3f4b0e3f9133241e02c00d23",
            "spot_rate_wad": "1169149428631961918",
            "sqrt_price_x96": "73273101186649378996118074412",
            "status": "ok",
            "tick": -1563,
            "tick_spacing": 10,
            "usable": True,
            "venue": "univ4_eth_reth_e8cd99d0",
        },
        {
            "address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "effective_cost_wad": "1171956018363864356",
            "fee_u64": "9223372036854775",
            "fixed_sqrt_ratio_x128": "314407131969620132676481290300135833600",
            "liquidity": "2998579885061731080014",
            "orientation": "eth_reth",
            "pool_id": "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116",
            "spot_rate_wad": "1171370040354682423",
            "sqrt_ratio_raw": "38107944355029531064202071734",
            "status": "ok",
            "tick": -158175,
            "tick_spacing": 1000,
            "usable": True,
            "venue": "ekubo_eth_reth_964a1828",
        },
    ]
    default_deltas: dict[str, list[dict[str, Any]]] = {
        "ekubo_eth_reth_964a1828": [
            {"tick": -166000, "liquidity_net": "0"},
            {"tick": -165000, "liquidity_net": "663471091074101103983"},
            {"tick": -164000, "liquidity_net": "1231518171624183143352"},
            {"tick": -163000, "liquidity_net": "44800224225427293606"},
            {"tick": -162000, "liquidity_net": "107122770778636906343"},
            {"tick": -161000, "liquidity_net": "0"},
            {"tick": -160000, "liquidity_net": "0"},
            {"tick": -159000, "liquidity_net": "0"},
        ],
        "univ3_100": [
            {"tick": 1572, "liquidity_net": "-207230842049758324360"},
            {"tick": 1604, "liquidity_net": "467414764884382081086822"},
            {"tick": 1609, "liquidity_net": "-467414764884382081086822"},
            {"tick": 1612, "liquidity_net": "41018424576100028816951"},
            {"tick": 1616, "liquidity_net": "43326871069278439063297"},
            {"tick": 1618, "liquidity_net": "46140120558218580558699"},
            {"tick": 1619, "liquidity_net": "897680878300143488732965"},
            {"tick": 1620, "liquidity_net": "20818451687712353092153"},
        ],
        "univ3_500": [
            {"tick": 1590, "liquidity_net": "145184812197075760684"},
            {"tick": 1690, "liquidity_net": "-145184812197075760684"},
            {"tick": 1930, "liquidity_net": "-30746583760054322625"},
            {"tick": 2870, "liquidity_net": "-6787419675110510402"},
        ],
        "univ4_eth_reth_c1acf514": [
            {"tick": -1435, "liquidity_net": "3644117579514972831030"},
        ],
        "univ4_eth_reth_e8cd99d0": [
            {"tick": -3570, "liquidity_net": "12090889806664868265"},
            {"tick": -1830, "liquidity_net": "410327087092509836"},
            {"tick": -1660, "liquidity_net": "163592797958517122"},
        ],
    }
    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": fault,
        "block": {
            "block_number": PROBE_BLOCK,
            "block_hash": PROBE_BLOCK_HASH,
            "parent_hash": "0x" + "cd" * 32,
            "base_fee_wei": "180903106",
            "timestamp": 1798133015,
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": default_pools if pools is None else pools,
        "tick_deltas_by_venue": (
            default_deltas if tick_deltas_by_venue is None else tick_deltas_by_venue
        ),
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_panel(specs: list[tuple[int, int, int | None]]) -> dict[str, Any]:
    """Build a valid ``oasis.reth-burn-panel.v1`` panel from ``(block, reth_wei, base_fee_wei)``."""
    burns: list[dict[str, Any]] = []
    for idx, (blk, reth_wei, base_fee_wei) in enumerate(specs, start=1):
        eth_wei = (reth_wei * EXCHANGE_RATE_WAD) // WAD
        burns.append(
            {
                "block_number": blk,
                "tx_hash": _tx_hash(idx),
                "tx_index": idx,
                "log_index": idx * 10,
                "burner": TRACKED_BURNER if idx % 2 == 0 else ATOMIC_BURNER,
                "reth_wei": str(reth_wei),
                "eth_wei": str(eth_wei),
                "base_fee_wei": None if base_fee_wei is None else str(base_fee_wei),
            }
        )
    min_blk = min((s[0] for s in specs), default=26_675_912)
    max_blk = max((s[0] for s in specs), default=26_701_655)
    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "offline://synthetic",
        "head_block": max_blk,
        "head_block_hash": _block_hash(max_blk),
        "from_block": min_blk,
        "to_block": max_blk,
        "retrieved_at": "2026-12-25T00:00:00Z",
        "requests_used": 0,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED_BURNER,
        "burns": burns,
        "receipts": [],
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "synthetic fixture",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
    }
    return {**body, "panel_sha256": compute_panel_sha256(body)}


def _make_bribe_traces(band_bps: list[tuple[int, int]]) -> dict[str, Any]:
    """Build a valid ``oasis.reth-burn-bribe-traces.v1`` fixture from ``(base_fee_wei, bps)``."""
    miner = "0x" + "95" * 20
    mp1 = "0x" + "11" * 20
    blocks: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    for idx, (base_fee_wei, target_bps) in enumerate(band_bps, start=1):
        blk = 26_680_000 + idx
        bhash = _block_hash(blk)
        reth_wei = 2 * WAD
        eth_redeemed = (reth_wei * EXCHANGE_RATE_WAD) // WAD
        total_payment = (eth_redeemed * target_bps + 9_999) // 10_000
        gas_used = 201_968
        builder_bps = (total_payment * 10_000) // eth_redeemed
        coinbase_bps = 10_000 if total_payment > 0 else None
        blocks.append(
            {
                "block_number": blk,
                "block_hash": bhash,
                "miner": miner,
                "base_fee_wei": str(base_fee_wei),
            }
        )
        traces.append(
            {
                "tx_hash": _tx_hash(1000 + idx),
                "block_number": blk,
                "block_hash": bhash,
                "tx_index": 0,
                "miner": miner,
                "burner": TRACKED_BURNER,
                "burner_class": "inventory_like",
                "receipt_class": "inventory_like",
                "base_fee_band": BASE_FEE_BAND_LABELS[assign_base_fee_band(base_fee_wei)],
                "size_bucket": COMP_SIZE_LABELS[assign_size_bucket(reth_wei)],
                "tx_burn_count": 1,
                "reth_burned_wei": str(reth_wei),
                "eth_redeemed_wei": str(eth_redeemed),
                "gas_used": gas_used,
                "effective_gas_price_wei": str(base_fee_wei),
                "base_fee_wei": str(base_fee_wei),
                "priority_fee_paid_wei": "0",
                "base_fee_burned_wei": str(base_fee_wei * gas_used),
                "coinbase_transfer_wei": str(total_payment),
                "total_builder_payment_wei": str(total_payment),
                "builder_payment_bps_of_eth_redeemed": builder_bps,
                "coinbase_share_of_builder_bps": coinbase_bps,
                "traced_minipool_calls": 1,
                "traced_minipool_targets": [mp1],
                "receipt_minipool_logs": 1,
                "burn_call_gas_used": 52_397,
                "distribute_calls_gas_used": 18_478,
                "venues": ["inventory_only"],
            }
        )
    doc: dict[str, Any] = {
        "schema": BRIBE_TRACES_SCHEMA,
        "chain_id": 1,
        "source": "offline://synthetic",
        "source_alias": "synthetic",
        "panel_sha256": "a" * 64,
        "window": {
            "from_block": 26_680_000,
            "to_block": 26_690_000,
            "panel_receipts": len(traces),
            "max_traces": 48,
            "selected_traces": len(traces),
            "selected_blocks": len(blocks),
            "fetched_blocks": len(blocks),
            "fetched_traces": len(traces),
        },
        "retrieved_at": "2026-12-25T00:00:00Z",
        "requests_used": 0,
        "request_cap": 100,
        "replayed_responses": 0,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracer_config": {"tracer": "callTracer", "tracerConfig": {"onlyTopCall": False}},
        "selected_tx_hashes": [t["tx_hash"] for t in traces],
        "blocks": blocks,
        "traces": traces,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "trace_sha256": "",
    }
    doc["trace_sha256"] = compute_trace_sha256(doc)
    return doc


def _assert_no_floats_anywhere(obj: object, path: str = "root") -> None:
    assert not isinstance(obj, float), f"float found at {path}"
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_floats_anywhere(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_floats_anywhere(v, f"{path}[{i}]")


def _six_band_bribe_fixture() -> dict[str, Any]:
    # 6 distinct baseFee bands with realistic declining bps so all regimes appear cleanly.
    return _make_bribe_traces(
        [
            (25_000_000, 15),  # 0-0.05gwei
            (75_000_000, 18),  # 0.05-0.1gwei
            (150_000_000, 20),  # 0.1-0.2gwei
            (300_000_000, 22),  # 0.2-0.4gwei
            (500_000_000, 25),  # 0.4-0.8gwei
            (1_000_000_000, 5),  # 0.8gwei+
        ]
    )


def _multi_bucket_panel() -> dict[str, Any]:
    return _make_panel(
        [
            # Tiny burn: <0.01 rETH at high baseFee -> unprofitable after gas.
            (26_680_001, 5 * 10**15, 1_000_000_000),
            # Small 0.05 rETH at 0.025 gwei -> light_inventory.
            (26_680_002, 5 * 10**16, 25_000_000),
            # Mid 0.5 rETH at 0.15 gwei (<= 1.077 cap) -> light_inventory.
            (26_680_003, 5 * 10**17, 150_000_000),
            # Exact duplicate (reth_wei, base_fee_wei) to verify memoization.
            (26_680_004, 5 * 10**17, 150_000_000),
            # 1.5 rETH (> 1.077 cap) at 0.9 gwei -> extra-leg gas favors 1-leg single_atomic.
            (26_680_005, 15 * 10**17, 900_000_000),
            # 1.2 rETH (> 1.077 cap) at 0.35 gwei -> 2-leg or 3-leg split.
            (26_680_006, 12 * 10**17, 350_000_000),
            # 5 rETH (> 1.077 cap) at 0.15 gwei -> feasible in both single-tick & bitmap tri-split.
            (26_680_007, 5 * WAD, 150_000_000),
            # 10 rETH at 0.08 gwei -> feasible in both, bitmap saves ETH via multi-tick.
            (26_680_008, 10 * WAD, 80_000_000),
            # 15 rETH at 0.08 gwei -> hits c1acf514 -1435 cliff in single-tick, rescued by bitmap!
            (26_680_009, 15 * WAD, 80_000_000),
            # 25 rETH mega-burn at 0.15 gwei -> rescued by univ3_100 multi-tick tri-split!
            (26_680_010, 25 * WAD, 150_000_000),
            # 30 rETH mega-burn at 0.50 gwei -> rescued by bitmap multi-tick tri-split!
            (26_680_011, 30 * WAD, 500_000_000),
            # Burn with missing base_fee_wei -> skipped and counted.
            (26_680_012, 2 * WAD, None),
        ]
    )


# --------------------------------------------------------------------------- strict JSON


@pytest.mark.parametrize(
    "payload",
    [
        '{"a": 1.5}',
        '{"a": 1e5}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        '{"a": 1, "a": 2}',
        '{"nested": {"k": 1, "k": 1}}',
        b"\xff\xfe",
        "{not valid json",
    ],
)
def test_loads_strict_json_rejects_floats_constants_and_duplicate_keys(
    payload: bytes | str,
) -> None:
    with pytest.raises(StrictJsonError):
        loads_strict_json(payload)


def test_load_strict_json_file_rejects_symlink_and_missing(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text('{"ok": 1}', encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        load_strict_json_file(link)
    with pytest.raises(FileNotFoundError):
        load_strict_json_file(tmp_path / "missing.json")


def test_parsers_fail_closed_on_tampered_sha_fault_and_floats() -> None:
    probe = _make_probe()
    panel = _make_panel([(26_680_001, WAD, 100_000_000)])

    tampered_probe = dict(probe, report_sha256="0" * 64)
    with pytest.raises(ValueError, match="report_sha256"):
        parse_probe_orderbook(tampered_probe)

    faulted_probe = _make_probe(fault={"stage": "pass2_bitmap", "error_type": "Timeout"})
    with pytest.raises(ValueError, match="fault"):
        parse_probe_orderbook(faulted_probe)

    tampered_panel = dict(panel, panel_sha256="f" * 64)
    with pytest.raises(ValueError, match="panel_sha256"):
        parse_burn_panel(tampered_panel)

    float_panel = dict(panel, extra_float=0.25)
    with pytest.raises(StrictJsonError):
        parse_burn_panel(float_panel)

    unsafe_probe = dict(probe, execution_eligible=True)
    with pytest.raises(ValueError, match="execution_eligible"):
        parse_probe_orderbook(unsafe_probe, verify_report_sha256=False)


# --------------------------------------------------------------------------- core replay & tables


def test_multibucket_replay_rescues_megaburns_and_stratifies_deterministically() -> None:
    panel = _multi_bucket_panel()
    probe = _make_probe()
    bribes = _six_band_bribe_fixture()

    rep1 = run_split_backtest(panel, probe, bribes, include_burn_rows=True)
    rep2 = run_split_backtest(panel, probe, bribes, include_burn_rows=True)

    # Exact determinism and report_sha256 integrity.
    assert rep1 == rep2
    assert rep1["report_sha256"] == sha256_hex(
        canonical_json({k: v for k, v in rep1.items() if k != "report_sha256"})
    )
    _assert_no_floats_anywhere(rep1)

    # Hard counterfactual & shadow safety flags + provenance.
    assert rep1["schema"] == REPORT_SCHEMA
    assert rep1["frozen_orderbook_counterfactual"] is True
    assert rep1["shadow_only"] is True
    assert rep1["execution_eligible"] is False
    assert rep1["release_permitted"] is False
    assert rep1["rpc_cost_usd"] == "0"
    assert "frozen" in rep1["disclaimer"].lower()
    assert "not realized historical pnl" in rep1["disclaimer"].lower()
    prov = rep1["provenance"]
    assert prov["panel_sha256"] == panel["panel_sha256"]
    assert prov["panel_sha256_verified"] is True
    assert prov["probe_report_sha256"] == probe["report_sha256"]
    assert prov["probe_report_sha256_verified"] is True
    assert prov["bribe_trace_sha256"] == bribes["trace_sha256"]
    assert prov["probe_block_number"] == PROBE_BLOCK

    # Memoization: 11 valid burns share 10 unique (reth_wei, base_fee_wei) keys.
    assert rep1["route_engine"]["primary"] == "python"
    assert rep1["route_engine"]["unique_route_keys"] == 10

    totals = rep1["totals"]
    assert totals["burns_in_panel"] == 12
    assert totals["total_burns_replayed"] == 11
    assert totals["burns_skipped_missing_base_fee"] == 1
    assert totals["bitmap_feasible_burns"] == 11
    # 15 rETH, 25 rETH, 30 rETH exceed single-tick c1acf514 -1435 cliff (~12.46 rETH total)!
    assert totals["single_tick_feasible_burns"] == 8
    assert totals["bitmap_rescued_megaburns"] == 3
    assert int(totals["total_rescued_burn_reth_wei"]) == (15 + 25 + 30) * WAD
    assert int(totals["largest_rescued_burn_reth_wei"]) == 30 * WAD
    assert totals["split_beats_single_burns"] >= 4
    assert totals["tri_split_burns"] >= 3
    assert int(totals["total_bitmap_cost_savings_wei"]) > 0
    assert int(totals["total_split_vs_single_venue_savings_wei"]) > 0

    # Verify regime attribution across tiny / inventory / single_atomic / tri_split.
    rows_by_block = {row["block_number"]: row for row in rep1["burns"]}
    assert rows_by_block[26_680_001]["selected_regime"] == REGIME_UNPROFITABLE
    assert rows_by_block[26_680_003]["selected_regime"] == REGIME_LIGHT_INVENTORY
    assert rows_by_block[26_680_003]["inventory_eligible"] is True
    assert rows_by_block[26_680_005]["selected_regime"] == REGIME_SINGLE_ATOMIC
    assert rows_by_block[26_680_005]["inventory_eligible"] is False
    assert rows_by_block[26_680_010]["single_tick_feasible"] is False
    assert rows_by_block[26_680_010]["bitmap_feasible"] is True
    assert rows_by_block[26_680_010]["rescued"] is True
    assert rows_by_block[26_680_010]["selected_regime"] == REGIME_TRI_SPLIT
    assert any(leg.startswith("univ3_100:") for leg in rows_by_block[26_680_010]["legs_summary"])

    # Size-bucket stratification covers all 6 buckets and sums cleanly to totals.
    by_size = rep1["by_size_bucket"]
    assert [row["size_bucket"] for row in by_size] == list(SIZE_BUCKET_LABELS)
    assert sum(row["burns"] for row in by_size) == totals["total_burns_replayed"]
    assert sum(row["bitmap_rescued_megaburns"] for row in by_size) == 3
    assert sum(int(row["total_reth_wei"]) for row in by_size) == int(totals["total_reth_wei"])
    mega_bucket = by_size[-1]
    assert mega_bucket["size_bucket"] == "20reth+"
    assert mega_bucket["burns"] == 2
    assert mega_bucket["single_tick_feasible_burns"] == 0
    assert mega_bucket["bitmap_feasible_burns"] == 2
    assert mega_bucket["bitmap_rescued_megaburns"] == 2

    # baseFee stratification covers all 6 canonical bands with exact calibrated bps.
    by_band = rep1["by_base_fee_band"]
    assert [row["base_fee_band"] for row in by_band] == list(BASE_FEE_BAND_LABELS)
    assert [row["builder_payment_bps"] for row in by_band] == [15, 18, 20, 22, 25, 5]
    assert sum(row["burns"] for row in by_band) == totals["total_burns_replayed"]
    for band_row in by_band:
        assert (
            band_row["light_inventory_burns"]
            + band_row["atomic_or_split_burns"]
            + band_row["unprofitable_or_infeasible_burns"]
            == band_row["burns"]
        )
        assert set(band_row["regime_counts"]) == set(REGIMES)

    # Top-10 table truncated cleanly from 11 burns and sorted strictly descending by rETH.
    top = rep1["top_largest_burns"]
    assert len(top) == 10
    top_sizes = [int(row["reth_wei"]) for row in top]
    assert top_sizes == sorted(top_sizes, reverse=True)
    assert top[0]["reth_wei"] == str(30 * WAD)
    assert top[1]["reth_wei"] == str(25 * WAD)
    assert top[0]["single_tick_feasible"] is False
    assert top[0]["bitmap_feasible"] is True
    assert top[0]["selected_regime"] == REGIME_TRI_SPLIT


def test_dual_split_basis_stress_gate_and_ekubo_single_gas() -> None:
    probe = _make_probe()
    # Restrict max_legs=2 on a 25 rETH burn so bitmap chooses a 2-leg dual_split.
    panel = _make_panel(
        [
            (26_680_101, 5 * 10**17, 150_000_000),  # 0.5 rETH <= cap
            (26_680_102, 25 * WAD, 150_000_000),  # 25 rETH -> dual_split with max_legs=2
        ]
    )
    rep_dual = run_split_backtest(
        panel,
        probe,
        bribe_share_bps=10,
        max_legs=2,
        include_burn_rows=True,
    )
    assert rep_dual["totals"]["dual_split_burns"] == 1
    assert rep_dual["burns"][1]["selected_regime"] == REGIME_DUAL_SPLIT
    assert rep_dual["burns"][1]["bitmap_atomic_gas"] == DEFAULT_SINGLE_ATOMIC_GAS

    # Tightening max_basis_stress_bps below the ~65 bps spread disqualifies light_inventory!
    rep_stress = run_split_backtest(
        panel,
        probe,
        bribe_share_bps=10,
        max_basis_stress_bps=10,
        max_legs=2,
        include_burn_rows=True,
    )
    assert rep_stress["burns"][0]["inventory_eligible"] is False
    assert rep_stress["burns"][0]["selected_regime"] == REGIME_SINGLE_ATOMIC

    # Single Ekubo-only pool charges ekubo_atomic_gas (326,836) instead of single_atomic_gas.
    ekubo_only_pools = [p for p in probe["pools"] if p["venue"].startswith("ekubo")]
    ekubo_probe = _make_probe(
        pools=ekubo_only_pools,
        tick_deltas_by_venue={
            "ekubo_eth_reth_964a1828": probe["tick_deltas_by_venue"]["ekubo_eth_reth_964a1828"]
        },
    )
    rep_ekubo = run_split_backtest(
        _make_panel([(26_680_201, 2 * WAD, 100_000_000)]),
        ekubo_probe,
        bribe_share_bps=5,
        include_burn_rows=True,
    )
    row = rep_ekubo["burns"][0]
    assert row["bitmap_atomic_gas"] == DEFAULT_EKUBO_ATOMIC_GAS
    assert row["selected_regime"] == REGIME_SINGLE_ATOMIC


# --------------------------------------------------------------------------- Rust kernel & parity


class _TamperedKernel:
    """Fake Rust kernel that perturbs one cost by +1 wei to verify mismatch fallback."""

    def __init__(self, inner: FastpathBridge | None = None) -> None:
        self.inner = inner

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "ladder": [
                {
                    "total_reth_out_wei": int(size),
                    "total_eth_in_wei": 1,
                    "total_extra_gas_wei": 0,
                    "total_all_in_cost_wei": 1,
                    "effective_cost_wad": 1,
                    "spread_bps": 1,
                    "legs": [
                        {
                            "venue": "univ4_eth_reth_c1acf514",
                            "protocol": "univ4",
                            "reth_out_wei": int(size),
                            "eth_in_wei": 1,
                            "effective_cost_wad": 1,
                            "marginal_gas_wei": 0,
                            "ticks_crossed": 0,
                        }
                    ],
                    "best_single_venue": "univ4_eth_reth_c1acf514",
                    "best_single_all_in_cost_wei": 1,
                    "savings_vs_best_single_wei": 0,
                    "is_split": False,
                    "feasible": True,
                    "reasons": ["single_venue_optimal"],
                    "execution_eligible": False,
                    "release_permitted": False,
                }
                for size in request["probe_sizes_reth_wei"]
            ]
        }


class _BrokenKernel:
    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]:
        raise RuntimeError("simulated FFI crash")


def test_rust_parity_mismatch_and_error_fall_back_to_python() -> None:
    panel = _make_panel([(26_680_001, WAD, 100_000_000), (26_680_002, 25 * WAD, 150_000_000)])
    probe = _make_probe()

    py_ref = run_split_backtest(panel, probe, bribe_share_bps=15)
    tampered = run_split_backtest(
        panel, probe, bribe_share_bps=15, bridge=_TamperedKernel(), perf_counter_ns=lambda: 1_000
    )
    assert tampered["route_engine"]["primary"] == "python"
    rk = tampered["route_engine"]["rust_kernel"]
    assert rk["parity_ok"] is False
    assert rk["rust_parity_mismatches"] > 0
    assert rk["fallback_to_python"] is True
    assert tampered["totals"] == py_ref["totals"]

    broken = run_split_backtest(panel, probe, bribe_share_bps=15, bridge=_BrokenKernel())
    assert broken["route_engine"]["primary"] == "python"
    assert broken["route_engine"]["rust_kernel"]["status"] == "kernel_error"
    assert broken["route_engine"]["rust_kernel"]["fallback_to_python"] is True
    assert broken["totals"] == py_ref["totals"]


def test_real_rust_bridge_zero_wei_parity_stratified_and_all() -> None:
    try:
        bridge = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core not built: {exc}")
    if getattr(bridge, "_optimize_cl_split_fn", None) is None:
        pytest.skip("liboasis_core lacks oasis_optimize_cl_split_json")

    panel = _multi_bucket_panel()
    probe = _make_probe()
    bribes = _six_band_bribe_fixture()

    py_rep = run_split_backtest(panel, probe, bribes, include_burn_rows=True)
    rust_strat = run_split_backtest(panel, probe, bribes, bridge=bridge, include_burn_rows=True)
    rust_all = run_split_backtest(
        panel, probe, bribes, bridge=bridge, rust_parity_all=True, include_burn_rows=True
    )

    for rust_rep, expected_scope in (
        (rust_strat, "stratified_sample"),
        (rust_all, "all"),
    ):
        assert rust_rep["route_engine"]["primary"] == "rust"
        rk = rust_rep["route_engine"]["rust_kernel"]
        assert rk["status"] == "ok"
        assert rk["parity_scope"] == expected_scope
        assert rk["parity_ok"] is True
        assert rk["rust_parity_mismatches"] == 0
        assert rk["rust_parity_checked"] > 0
        assert type(rk["rust_mean_latency_us"]) is int
        assert rust_rep["totals"] == py_rep["totals"]
        assert rust_rep["by_size_bucket"] == py_rep["by_size_bucket"]
        assert rust_rep["by_base_fee_band"] == py_rep["by_base_fee_band"]
        assert rust_rep["top_largest_burns"] == py_rep["top_largest_burns"]
        assert rust_rep["burns"] == py_rep["burns"]

    assert rust_all["route_engine"]["rust_kernel"]["rust_parity_checked"] == 20


# --------------------------------------------------------------------------- CLI end-to-end


def test_cli_end_to_end_and_overwrite_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    panel_path = tmp_path / "panel.json"
    probe_path = tmp_path / "probe.json"
    bribe_path = tmp_path / "bribe_traces.json"
    out_path = tmp_path / "backtest_report.json"

    panel_path.write_bytes(canonical_json(_multi_bucket_panel()))
    probe_path.write_bytes(canonical_json(_make_probe()))
    bribe_path.write_bytes(canonical_json(_six_band_bribe_fixture()))

    rc = cli.main(
        [
            "--panel",
            str(panel_path),
            "--probe",
            str(probe_path),
            "--bribe-traces",
            str(bribe_path),
            "--out",
            str(out_path),
            "--split-extra-leg-gas",
            str(DEFAULT_INCREMENTAL_LEG_GAS),
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["schema"] == REPORT_SCHEMA
    assert summary["frozen_orderbook_counterfactual"] is True
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False
    assert summary["rpc_cost_usd"] == "0"
    assert summary["totals"]["bitmap_rescued_megaburns"] == 3

    written_bytes = out_path.read_bytes()
    loaded = loads_strict_json(written_bytes)
    assert loaded["report_sha256"] == summary["report_sha256"]
    assert loaded["provenance"]["panel_file_sha256"] == sha256_hex(panel_path.read_bytes())
    assert loaded["provenance"]["probe_file_sha256"] == sha256_hex(probe_path.read_bytes())
    assert loaded["provenance"]["bribe_file_sha256"] == sha256_hex(bribe_path.read_bytes())
    assert loaded["parameters"]["inventory_1d_gas"] == DEFAULT_INVENTORY_1D_GAS
    assert loaded["parameters"]["inventory_cap_reth_wei"] == str(DEFAULT_INVENTORY_CAP_RETH_WEI)

    # Second run without --overwrite must refuse and leave the existing report untouched.
    rc_refuse = cli.main(
        [
            "--panel",
            str(panel_path),
            "--probe",
            str(probe_path),
            "--out",
            str(out_path),
        ]
    )
    assert rc_refuse == 2
    assert "overwrite" in capsys.readouterr().err.lower()
    assert out_path.read_bytes() == written_bytes

    # With --overwrite it succeeds and replaces the file cleanly.
    rc_overwrite = cli.main(
        [
            "--panel",
            str(panel_path),
            "--probe",
            str(probe_path),
            "--out",
            str(out_path),
            "--bribe-share-bps",
            "10",
            "--overwrite",
        ]
    )
    assert rc_overwrite == 0
    assert loads_strict_json(out_path.read_bytes())["bribe_calibration"]["source"] == "static"

    # --rust-parity-all without --use-rust-kernel is rejected cleanly.
    rc_bad_flags = cli.main(
        [
            "--panel",
            str(panel_path),
            "--probe",
            str(probe_path),
            "--out",
            str(tmp_path / "other.json"),
            "--rust-parity-all",
        ]
    )
    assert rc_bad_flags == 2

    # Float-polluted input JSON fails closed cleanly with exit code 2.
    bad_panel = tmp_path / "bad_panel.json"
    bad_panel.write_text('{"schema": "oasis.reth-burn-panel.v1", "bad": 1.5}', encoding="utf-8")
    rc_float = cli.main(
        [
            "--panel",
            str(bad_panel),
            "--probe",
            str(probe_path),
            "--out",
            str(tmp_path / "never.json"),
        ]
    )
    assert rc_float == 2
    assert not (tmp_path / "never.json").exists()
