"""Unit tests for ``oasis_agent.fastpath.burn_competition`` and its offline CLI."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BANDS_WEI,
    BURN_COMPETITION_SCHEMA,
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    SIZE_BUCKETS_WEI,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    BurnPanel,
    assign_base_fee_band,
    assign_size_bucket,
    calibrate_gas_profile_from_panel,
    classify_burners,
    compute_competition_report,
    compute_panel_sha256,
    estimate_minipool_count,
    integer_stats,
    load_burn_panel,
    nearest_rank,
)
from oasis_agent.fastpath.inventory_regime import DEFAULT_REPLENISH_SWAP_GAS, GasProfile
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_burn_panel import main as analyze_main
from scripts.run_inventory_vs_atomic_benchmark import (
    ROCKET_TOKEN_RETH_ADDRESS,
)
from scripts.run_inventory_vs_atomic_benchmark import (
    TOKENS_BURNED_TOPIC0 as BENCHMARK_TOKENS_BURNED_TOPIC0,
)

TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"
SWAP_TOPIC = "0x" + "c4" * 32
TRANSFER_TOPIC = "0x" + "dd" * 32
FROM_BLOCK = 1_000
TO_BLOCK = 2_000


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _burn_log() -> dict[str, Any]:
    return {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}


def _deposit_log() -> dict[str, Any]:
    return {"address": RETH_TOKEN, "topic0": ETHER_DEPOSITED_TOPIC0}


def _atomic_logs() -> list[dict[str, Any]]:
    return [
        {"address": WETH, "topic0": TRANSFER_TOPIC},
        {"address": _addr(0xBEEF), "topic0": SWAP_TOPIC},
    ]


class PanelBuilder:
    """Accumulates synthetic burns/receipts and seals a valid panel dict."""

    def __init__(self) -> None:
        self.burns: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []
        self._next = 1

    def add(
        self,
        burner: str,
        *,
        reth_wei: int = 10**17,
        base_fee_wei: int | None = 100_000_000,
        receipt: bool = False,
        atomic: bool = False,
        minipools: int = 0,
        gas_used: int = 150_000,
        priority_fee_wei: int | None = 1_000_000,
    ) -> str:
        n = self._next
        self._next += 1
        tx_hash = _tx(n)
        block = FROM_BLOCK + n
        self.burns.append(
            {
                "block_number": block,
                "tx_hash": tx_hash,
                "tx_index": 0,
                "log_index": 3,
                "burner": burner,
                "reth_wei": str(reth_wei),
                "eth_wei": str(reth_wei * 11 // 10),
                "base_fee_wei": None if base_fee_wei is None else str(base_fee_wei),
            }
        )
        if receipt:
            logs = [_deposit_log() for _ in range(minipools)] + [_burn_log()]
            if atomic:
                logs = _atomic_logs() + logs
            base = 0 if base_fee_wei is None else base_fee_wei
            priority = 0 if priority_fee_wei is None else priority_fee_wei
            self.receipts.append(
                {
                    "tx_hash": tx_hash,
                    "block_number": block,
                    "status": 1,
                    "from": burner,
                    "to": _addr(0xC0DE),
                    "gas_used": gas_used,
                    "effective_gas_price_wei": str(base + priority),
                    "base_fee_wei": None if base_fee_wei is None else str(base_fee_wei),
                    "priority_fee_wei": (
                        None if priority_fee_wei is None else str(priority_fee_wei)
                    ),
                    "logs": logs,
                }
            )
        return tx_hash

    def build(self) -> dict[str, Any]:
        return _seal(
            {
                "schema": BURN_PANEL_SCHEMA,
                "chain_id": 1,
                "source": "https://ethereum-rpc.publicnode.com",
                "head_block": TO_BLOCK + 5,
                "head_block_hash": "0x" + "ab" * 32,
                "from_block": FROM_BLOCK,
                "to_block": TO_BLOCK,
                "retrieved_at": "2026-12-23T03:00:00Z",
                "requests_used": 2,
                "rpc_cost_usd": "0",
                "fault": None,
                "tracked_burner": TRACKED,
                "burns": self.burns,
                "receipts": self.receipts,
                "trace_probe": {
                    "status": "skipped",
                    "tx_hash": None,
                    "coinbase_transfer_wei": None,
                    "detail": "not requested",
                },
                "evidence": [
                    {
                        "id": 1,
                        "method": "eth_getBlockByNumber",
                        "status_code": 200,
                        "request_sha256": "1" * 64,
                        "response_sha256": "2" * 64,
                        "request_path": "rpc/001-eth_getBlockByNumber.request",
                        "response_path": "rpc/001-eth_getBlockByNumber.response",
                    }
                ],
                "execution_eligible": False,
                "release_permitted": False,
                "panel_sha256": "",
            }
        )


def _seal(panel: dict[str, Any]) -> dict[str, Any]:
    panel["panel_sha256"] = compute_panel_sha256(panel)
    return panel


def _gas_panel() -> dict[str, Any]:
    """Tracked inventory burner vs. atomic bot with 1-minipool and 0-minipool receipts."""
    builder = PanelBuilder()
    for gas in (190_000, 193_000, 195_000):
        builder.add(TRACKED, receipt=True, minipools=1, gas_used=gas, priority_fee_wei=0)
    for gas in (228_000, 229_000, 230_000):
        builder.add(_addr(0xA1), receipt=True, atomic=True, minipools=1, gas_used=gas)
    for gas in (144_000, 145_000):
        builder.add(TRACKED, receipt=True, minipools=0, gas_used=gas, priority_fee_wei=0)
    for gas in (181_000, 182_000, 183_000):
        builder.add(_addr(0xA1), receipt=True, atomic=True, minipools=0, gas_used=gas)
    return builder.build()


def test_valid_panel_loads_and_hash_matches() -> None:
    raw = _gas_panel()
    panel = load_burn_panel(raw)
    assert isinstance(panel, BurnPanel)
    assert panel.panel_sha256 == sha256_hex(
        canonical_json({k: v for k, v in raw.items() if k != "panel_sha256"})
    )
    assert len(panel.burns) == 11
    assert len(panel.receipts) == 11
    assert panel.evidence_count == 1
    assert panel.burns[0].reth_wei == 10**17
    assert BENCHMARK_TOKENS_BURNED_TOPIC0.lower() == TOKENS_BURNED_TOPIC0
    assert ROCKET_TOKEN_RETH_ADDRESS.lower() == RETH_TOKEN
    assert len(ETHER_DEPOSITED_TOPIC0) == 66
    assert ETHER_DEPOSITED_TOPIC0 != TOKENS_BURNED_TOPIC0


def _set(path: tuple[Any, ...], value: Any, *, reseal: bool = True) -> Callable[[dict], dict]:
    def mutate(panel: dict[str, Any]) -> dict[str, Any]:
        target: Any = panel
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return _seal(panel) if reseal else panel

    return mutate


def _dup_burn(panel: dict[str, Any]) -> dict[str, Any]:
    panel["burns"].append(dict(panel["burns"][0]))
    return _seal(panel)


def _dup_receipt(panel: dict[str, Any]) -> dict[str, Any]:
    panel["receipts"].append(json.loads(json.dumps(panel["receipts"][0])))
    return _seal(panel)


def _orphan_receipt(panel: dict[str, Any]) -> dict[str, Any]:
    panel["receipts"][0]["tx_hash"] = _tx(0xFFFF)
    return _seal(panel)


def _extra_key(panel: dict[str, Any]) -> dict[str, Any]:
    panel["surprise"] = 1
    return _seal(panel)


def _missing_key(panel: dict[str, Any]) -> dict[str, Any]:
    del panel["receipts"]
    return _seal(panel)


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (_set(("schema",), "oasis.reth-burn-panel.v0"), ValueError),
        (_set(("chain_id",), 8453), ValueError),
        (_set(("chain_id",), True), TypeError),
        (_set(("burns", 0, "burner"), TRACKED.upper().replace("0X", "0x")), ValueError),
        (_set(("burns", 0, "burner"), "0x1234"), ValueError),
        (_set(("tracked_burner",), "0x" + "g" * 40), ValueError),
        (_set(("receipts", 0, "logs", 0, "address"), WETH.upper()), ValueError),
        (_set(("burns", 0, "reth_wei"), "1.5"), ValueError),
        (_set(("burns", 0, "reth_wei"), "-1"), ValueError),
        (_set(("burns", 0, "reth_wei"), "007"), ValueError),
        (_set(("burns", 0, "reth_wei"), 100), TypeError),
        (_set(("burns", 0, "base_fee_wei"), "0x10"), ValueError),
        (_set(("burns", 0, "tx_index"), -1), ValueError),
        (_set(("burns", 0, "block_number"), TO_BLOCK + 1), ValueError),
        (_set(("receipts", 0, "gas_used"), 0), ValueError),
        (_set(("receipts", 0, "gas_used"), -5), ValueError),
        (_set(("receipts", 0, "status"), 0), ValueError),
        (_set(("receipts", 0, "effective_gas_price_wei"), "1"), ValueError),
        (_set(("receipts", 0, "logs"), [{"address": WETH, "topic0": None}]), ValueError),
        (_set(("execution_eligible",), True), ValueError),
        (_set(("release_permitted",), True), ValueError),
        (_set(("trace_probe", "status"), "maybe"), ValueError),
        (_set(("from_block",), TO_BLOCK + 1), ValueError),
        (_set(("requests_used",), 1, reseal=False), ValueError),
        (_set(("panel_sha256",), "A" * 64, reseal=False), ValueError),
        (_dup_burn, ValueError),
        (_dup_receipt, ValueError),
        (_orphan_receipt, ValueError),
        (_extra_key, ValueError),
        (_missing_key, ValueError),
    ],
)
def test_malformed_panels_fail_closed(
    mutate: Callable[[dict[str, Any]], dict[str, Any]], error: type[Exception]
) -> None:
    with pytest.raises(error):
        load_burn_panel(mutate(_gas_panel()))


def test_file_loader_rejects_floats_duplicate_keys_and_symlinks(tmp_path: Path) -> None:
    raw = _gas_panel()
    good = tmp_path / "panel.json"
    good.write_bytes(canonical_json(raw))
    assert load_burn_panel(good).panel_sha256 == raw["panel_sha256"]
    assert load_burn_panel(str(good)).panel_sha256 == raw["panel_sha256"]

    floaty = tmp_path / "float.json"
    floaty.write_text(
        canonical_json(raw).decode().replace('"requests_used":2', '"requests_used":2.0')
    )
    with pytest.raises(ValueError, match="float"):
        load_burn_panel(floaty)

    dup = tmp_path / "dup.json"
    dup.write_text(
        canonical_json(raw).decode().replace('"chain_id":1', '"chain_id":1,"chain_id":1')
    )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_burn_panel(dup)

    link = tmp_path / "link.json"
    os.symlink(good, link)
    with pytest.raises(ValueError, match="symlink"):
        load_burn_panel(link)


def test_classification_majority_ties_and_unsampled() -> None:
    builder = PanelBuilder()
    inventory, atomic, unsampled, tied = _addr(1), _addr(2), _addr(3), _addr(4)
    builder.add(inventory, receipt=True)
    builder.add(inventory, receipt=True)
    builder.add(inventory, receipt=True, atomic=True)
    builder.add(atomic, receipt=True, atomic=True)
    builder.add(unsampled)
    builder.add(tied, receipt=True)
    builder.add(tied, receipt=True, atomic=True)
    classes = classify_burners(load_burn_panel(builder.build()))
    assert classes == {
        inventory: BurnerClass.INVENTORY_LIKE,
        atomic: BurnerClass.ATOMIC_LIKE,
        unsampled: BurnerClass.UNKNOWN,
        tied: BurnerClass.UNKNOWN,
    }


def test_minipool_count_only_counts_reth_ether_deposited() -> None:
    builder = PanelBuilder()
    builder.add(TRACKED, receipt=True, minipools=2)
    raw = builder.build()
    raw["receipts"][0]["logs"].extend(
        [
            {"address": WETH, "topic0": ETHER_DEPOSITED_TOPIC0},
            {"address": RETH_TOKEN, "topic0": TRANSFER_TOPIC},
            {"address": RETH_TOKEN, "topic0": None},
        ]
    )
    panel = load_burn_panel(_seal(raw))
    assert estimate_minipool_count(panel.receipts[0]) == 2


def test_band_and_bucket_boundaries_are_half_open() -> None:
    assert [assign_base_fee_band(v) for v in (0, 49_999_999, 50_000_000)] == [0, 0, 1]
    assert [assign_base_fee_band(v) for v in (99_999_999, 100_000_000)] == [1, 2]
    assert [assign_base_fee_band(v) for v in (399_999_999, 400_000_000)] == [3, 4]
    assert [assign_base_fee_band(v) for v in (799_999_999, 800_000_000, 10**18)] == [4, 5, 5]
    assert [assign_size_bucket(v) for v in (0, 10**16 - 1, 10**16, 10**17)] == [0, 0, 1, 2]
    assert [assign_size_bucket(v) for v in (10**18 - 1, 10**18, 10**19, 10**30)] == [2, 3, 4, 4]
    assert BASE_FEE_BANDS_WEI[-1][1] is None
    assert SIZE_BUCKETS_WEI[-1][1] is None
    with pytest.raises(ValueError):
        assign_base_fee_band(-1)
    with pytest.raises(TypeError):
        assign_size_bucket(True)


def test_shares_and_hhi_use_floored_integer_bps() -> None:
    builder = PanelBuilder()
    for burner, count in ((_addr(1), 5), (_addr(2), 3), (_addr(3), 2)):
        for _ in range(count):
            builder.add(burner)
    report = compute_competition_report(load_burn_panel(builder.build()))
    assert [e["share"]["share_bps"] for e in report["top_burners"]] == [5000, 3000, 2000]
    assert report["hhi_bps"] == 3800
    assert report["hhi_exact"] == {"numerator": 38 * 10_000, "denominator": 100}

    thirds = PanelBuilder()
    for n in (1, 2, 3):
        thirds.add(_addr(n))
    report = compute_competition_report(load_burn_panel(thirds.build()))
    first = report["top_burners"][0]["share"]
    assert first == {"numerator": 1, "denominator": 3, "share_bps": 3333}
    assert report["hhi_bps"] == (3 * 3333 * 3333) // 10_000 == 3332
    assert report["hhi_exact"] == {"numerator": 30_000, "denominator": 9}
    assert [e["burner"] for e in report["top_burners"]] == [_addr(1), _addr(2), _addr(3)]


def test_nearest_rank_percentiles() -> None:
    values = [10, 20, 30, 40]
    assert [nearest_rank(values, p) for p in (0, 25, 50, 75, 100)] == [10, 10, 20, 30, 40]
    assert nearest_rank([1, 2, 3, 4, 5], 50) == 3
    assert nearest_rank([1, 2, 3, 4, 5], 75) == 4
    assert integer_stats([5, 1, 3]) == {
        "n": 3,
        "min": 1,
        "p25": 1,
        "median": 3,
        "p75": 5,  # rank ceil(0.75 * 3) = 3
        "max": 5,
    }
    assert integer_stats([])["median"] is None
    assert integer_stats([10**20], as_decimal_str=True)["max"] == str(10**20)
    with pytest.raises(ValueError):
        nearest_rank([], 50)
    with pytest.raises(ValueError):
        nearest_rank([1], 101)


def test_report_bands_buckets_gas_gap_and_priority_fees() -> None:
    builder = PanelBuilder()
    builder.add(TRACKED, reth_wei=10**16 - 1, base_fee_wei=49_999_999)
    builder.add(TRACKED, reth_wei=10**16, base_fee_wei=50_000_000)
    builder.add(_addr(9), reth_wei=10**19, base_fee_wei=None)
    raw = builder.build()
    gas = _gas_panel()
    base = len(raw["burns"])
    for index, burn in enumerate(gas["burns"]):
        shifted = dict(burn, block_number=burn["block_number"] + 100, tx_hash=_tx(500 + index))
        raw["burns"].append(shifted)
    for index, receipt in enumerate(gas["receipts"]):
        raw["receipts"].append(
            dict(receipt, block_number=receipt["block_number"] + 100, tx_hash=_tx(500 + index))
        )
    report = compute_competition_report(load_burn_panel(_seal(raw)))

    assert report["totals"]["burns"] == base + 11
    assert report["burns_missing_base_fee"] == 1
    assert report["unknown_base_fee"]["burns"] == 1
    bands = report["base_fee_bands"]
    assert bands[0]["burns"] == 1 and bands[0]["tracked_burner_share"]["share_bps"] == 10_000
    assert bands[1]["burns"] == 1
    assert bands[2]["burns"] == 11
    assert bands[2]["top_burner"] == _addr(0xA1)
    assert bands[2]["share_by_class"]["atomic_like"]["numerator"] == 6
    assert bands[2]["share_by_class"]["inventory_like"]["numerator"] == 5
    assert (
        bands[5]["upper_wei"] is None and bands[5]["share_by_class"]["unknown"]["share_bps"] is None
    )

    buckets = report["size_buckets"]
    assert [b["burns"] for b in buckets] == [1, 1, 11, 0, 1]
    tracked_dist = report["tracked_burner_size_distribution"]
    assert tracked_dist["burns"] == 7
    assert [b["share"]["numerator"] for b in tracked_dist["buckets"]] == [1, 1, 5, 0, 0]

    gaps = {g["minipool_count"]: g for g in report["gas_gap_by_minipool"]}
    assert gaps[1]["atomic_minus_inventory_gas"] == 229_000 - 193_000
    assert gaps[1]["status"] == "ok"
    assert gaps[0]["atomic_minus_inventory_gas"] is None
    assert gaps[0]["status"] == "insufficient_samples"
    gas_rows = {(r["class"], r["minipool_count"]): r for r in report["gas_by_class_minipool"]}
    assert gas_rows[("inventory_like", 1)]["median"] == 193_000
    assert gas_rows[("atomic_like", 0)]["max"] == 183_000

    fees = report["priority_fees"]
    assert fees["inventory_like"]["zero_priority_fee"] == 5
    assert fees["atomic_like"]["zero_priority_fee"] == 0
    assert fees["atomic_like"]["priority_fee_wei"]["median"] == "1000000"
    assert fees["tracked_burner"]["receipts"] == 5
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["trace_probe"]["status"] == "skipped"
    json.dumps(report)  # JSON-safe


def test_calibration_returns_profile_or_none() -> None:
    panel = load_burn_panel(_gas_panel())
    profile = calibrate_gas_profile_from_panel(panel, 1)
    assert profile == GasProfile(
        atomic_gas=229_000,
        inventory_gas=193_000,
        replenish_swap_gas=DEFAULT_REPLENISH_SWAP_GAS,
    )
    assert calibrate_gas_profile_from_panel(panel, 0) is None
    assert calibrate_gas_profile_from_panel(panel, 0, min_samples=2) is not None
    assert calibrate_gas_profile_from_panel(panel, 1, min_samples=4) is None
    assert calibrate_gas_profile_from_panel(panel, 7) is None
    with pytest.raises(ValueError):
        calibrate_gas_profile_from_panel(panel, 1, min_samples=0)

    inverted = PanelBuilder()
    for gas in (300_000, 300_000, 300_000):
        inverted.add(TRACKED, receipt=True, gas_used=gas)
    for gas in (200_000, 200_000, 200_000):
        inverted.add(_addr(5), receipt=True, atomic=True, gas_used=gas)
    assert calibrate_gas_profile_from_panel(load_burn_panel(inverted.build()), 0) is None


def test_cli_round_trip_and_refuses_overwrite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    panel_path = tmp_path / "panel.json"
    raw = _gas_panel()
    panel_path.write_bytes(canonical_json(raw))
    out = tmp_path / "report.json"
    assert analyze_main(["--panel", str(panel_path), "--out", str(out)]) == 0
    assert "report_sha256=" in capsys.readouterr().out

    doc = json.loads(out.read_bytes())
    assert doc["schema"] == BURN_COMPETITION_SCHEMA
    assert doc["panel_sha256"] == raw["panel_sha256"]
    assert doc["execution_eligible"] is False
    assert doc["release_permitted"] is False
    assert sorted(doc["calibrated_gas_profiles"], key=int) == [str(n) for n in range(9)]
    assert doc["calibrated_gas_profiles"]["0"] is None
    assert doc["calibrated_gas_profiles"]["1"]["gas_delta"] == 36_000
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    assert doc["report_sha256"] == sha256_hex(canonical_json(body))

    before = out.read_bytes()
    assert analyze_main(["--panel", str(panel_path), "--out", str(out)]) == 2
    assert out.read_bytes() == before
    assert "refusing" in capsys.readouterr().err

    link = tmp_path / "link.json"
    os.symlink(tmp_path / "missing-target.json", link)
    assert analyze_main(["--panel", str(panel_path), "--out", str(link)]) == 2
    assert not (tmp_path / "missing-target.json").exists()

    bad = tmp_path / "bad.json"
    raw["chain_id"] = 8453
    bad.write_bytes(canonical_json(_seal(raw)))
    fresh = tmp_path / "fresh.json"
    assert analyze_main(["--panel", str(bad), "--out", str(fresh)]) == 2
    assert not fresh.exists()
