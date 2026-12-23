"""Unit tests for ``oasis_agent.fastpath.burn_win_model`` and its offline CLI."""

import itertools
import json
import os
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    BurnPanel,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    WIN_PPM_SCALE,
    BurnWinModel,
    ExpectedValueDecision,
    WinCell,
    WinClass,
    WinLevel,
    decide_with_win_model,
    ev_decision_to_dict,
    fit_win_model,
    smoothed_win_ppm,
    wilson_bounds_ppm,
    win_model_table,
)
from oasis_agent.fastpath.inventory_regime import (
    ExecutionMode,
    InventoryRiskPolicy,
    InventoryState,
    RethBurnOpportunity,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.apply_reth_burn_win_model import WIN_MODEL_SCHEMA, parse_decimal_units
from scripts.apply_reth_burn_win_model import main as win_main

INV = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATM = "0x" + f"{0xA1:040x}"
UNK = "0x" + f"{0xB2:040x}"
FROM_BLOCK = 1_000
TO_BLOCK = 9_000
SMALL = 5 * 10**15  # 0-0.01reth
MID = 5 * 10**16  # 0.01-0.1reth
LARGE = 2 * 10**18  # 1-10reth
FEE_LOW = 70_000_000  # 0.05-0.1gwei
FEE_HIGH = 300_000_000  # 0.2-0.4gwei
PROTOCOL_RATE = 1_178_000_000_000_000_000
DEX_RATE = PROTOCOL_RATE * 9_960 // 10_000
POLICY = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18)
STATE = InventoryState(
    reth_balance_wei=1_077_000_000_000_000_001, eth_balance_wei=652_000_000_000_000_000
)


def _panel(spec: list[tuple[str, int, int | None, int]]) -> dict[str, Any]:
    """Build a sealed panel; ``spec`` rows are ``(burner, reth_wei, base_fee_wei, count)``."""
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    sampled: set[str] = set()
    n = 0
    for burner, reth_wei, base_fee, count in spec:
        for _ in range(count):
            n += 1
            tx_hash = "0x" + f"{n:064x}"
            fee = None if base_fee is None else str(base_fee)
            burns.append(
                {
                    "block_number": FROM_BLOCK + n,
                    "tx_hash": tx_hash,
                    "tx_index": 0,
                    "log_index": 1,
                    "burner": burner,
                    "reth_wei": str(reth_wei),
                    "eth_wei": str(reth_wei * 11 // 10),
                    "base_fee_wei": fee,
                }
            )
            if burner in (INV, ATM) and burner not in sampled and base_fee is not None:
                sampled.add(burner)
                logs = [{"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}]
                if burner == ATM:
                    logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
                receipts.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": FROM_BLOCK + n,
                        "status": 1,
                        "from": burner,
                        "to": "0x" + f"{0xC0DE:040x}",
                        "gas_used": 200_000,
                        "effective_gas_price_wei": str(base_fee),
                        "base_fee_wei": fee,
                        "priority_fee_wei": "0",
                        "logs": logs,
                    }
                )
    panel: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid",
        "head_block": TO_BLOCK,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": FROM_BLOCK,
        "to_block": TO_BLOCK,
        "retrieved_at": "2026-12-23T03:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": INV,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "not requested",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "panel_sha256": "",
    }
    panel["panel_sha256"] = compute_panel_sha256(panel)
    return panel


def _model(spec: list[tuple[str, int, int | None, int]], **kwargs: int) -> BurnWinModel:
    panel = load_burn_panel(_panel(spec))
    assert isinstance(panel, BurnPanel)
    return fit_win_model(panel, **kwargs)


def _opp(amount: int = MID, base_fee: int = FEE_HIGH, **kwargs: int) -> RethBurnOpportunity:
    values: dict[str, int] = {
        "chain_id": 1,
        "block_number": TO_BLOCK,
        "base_fee_wei": base_fee,
        "minipool_count": 1,
        "reth_burn_amount_wei": amount,
        "protocol_exchange_rate_wad": PROTOCOL_RATE,
        "secondary_dex_rate_wad": DEX_RATE,
        "eth_price_usd_micros": 3_000_000_000,
    }
    values.update(kwargs)
    return RethBurnOpportunity(**values)


def _share_model(inventory: int, atomic: int, *, size: int = MID) -> BurnWinModel:
    return _model([(INV, size, FEE_HIGH, inventory), (ATM, size, FEE_HIGH, atomic)])


def test_smoothing_math_and_validation() -> None:
    assert smoothed_win_ppm(3, 4, prior_wins_ppm=500_000, prior_strength=2) == 666_666
    assert smoothed_win_ppm(0, 0, prior_wins_ppm=250_000, prior_strength=2) == 250_000
    assert smoothed_win_ppm(0, 0, prior_wins_ppm=250_000, prior_strength=0) == 250_000
    assert smoothed_win_ppm(7, 7, prior_wins_ppm=0, prior_strength=0) == WIN_PPM_SCALE
    with pytest.raises(ValueError):
        smoothed_win_ppm(5, 4, prior_wins_ppm=500_000, prior_strength=2)
    with pytest.raises(TypeError):
        smoothed_win_ppm(True, 4, prior_wins_ppm=500_000, prior_strength=2)
    with pytest.raises(ValueError):
        smoothed_win_ppm(1, 4, prior_wins_ppm=1_000_001, prior_strength=2)


def test_wilson_bounds_exact_and_monotone() -> None:
    assert wilson_bounds_ppm(0, 0) == (0, WIN_PPM_SCALE)
    assert wilson_bounds_ppm(1, 1) == (206_543, WIN_PPM_SCALE)
    assert wilson_bounds_ppm(0, 1) == (0, 793_457)
    for n in (1, 5, 40, 500):
        bounds = [wilson_bounds_ppm(w, n) for w in range(n + 1)]
        for (lo_a, hi_a), (lo_b, hi_b) in itertools.pairwise(bounds):
            assert lo_a <= lo_b and hi_a <= hi_b
        for w, (lo, hi) in enumerate(bounds):
            assert 0 <= lo <= hi <= WIN_PPM_SCALE
            assert lo <= w * WIN_PPM_SCALE // n <= hi
    widths = [hi - lo for lo, hi in (wilson_bounds_ppm(n // 2, n) for n in (4, 40, 400, 4000))]
    assert widths == sorted(widths, reverse=True)


def test_fit_counts_classes_and_table() -> None:
    model = _model(
        [
            (INV, SMALL, FEE_HIGH, 3),
            (ATM, SMALL, FEE_HIGH, 1),
            (UNK, SMALL, FEE_HIGH, 2),
            (ATM, SMALL, FEE_LOW, 4),
            (INV, SMALL, None, 5),
        ]
    )
    assert model.burns_used == 10
    assert model.burns_missing_base_fee == 5
    table = win_model_table(model)
    json.dumps(table)
    rows = {(r["level"], r["size_bucket"], r["base_fee_band"], r["class"]): r for r in table}
    assert len(table) == 5 * 6 * 4 + 5 * 4 + 4
    cell = rows[("cell", "0-0.01reth", "0.2-0.4gwei", "inventory_like")]
    assert (cell["wins"], cell["trials"], cell["win_ppm"]) == (3, 6, 500_000)
    assert cell["lower_ppm"] <= cell["win_ppm"] <= cell["upper_ppm"]
    assert rows[("cell", "0-0.01reth", "0.2-0.4gwei", "unknown")]["wins"] == 2
    assert rows[("cell", "0-0.01reth", "0.2-0.4gwei", "non_inventory")]["wins"] == 3
    assert rows[("cell", "0-0.01reth", "0.05-0.1gwei", "atomic_like")]["wins"] == 4
    marginal = rows[("size_bucket", "0-0.01reth", "all", "inventory_like")]
    assert (marginal["wins"], marginal["trials"]) == (3, 10)
    assert rows[("global", "all", "all", "atomic_like")]["wins"] == 5
    empty = rows[("cell", "10reth+", "0.8gwei+", "inventory_like")]
    assert (empty["trials"], empty["win_ppm"], empty["sufficient"]) == (0, 500_000, False)


def test_fit_fails_closed() -> None:
    with pytest.raises(ValueError, match="no burns"):
        _model([(INV, SMALL, None, 2)])
    panel = load_burn_panel(_panel([(INV, SMALL, FEE_HIGH, 1)]))
    with pytest.raises(ValueError):
        fit_win_model(panel, min_trials=0)
    with pytest.raises(TypeError):
        fit_win_model(panel, prior_strength=2.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        fit_win_model({"burns": []})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        WinCell("a", "b", WinClass.UNKNOWN, wins=3, trials=2)


def test_hierarchical_fallback_levels() -> None:
    model = _model([(INV, SMALL, FEE_HIGH, 3), (ATM, SMALL, FEE_LOW, 1), (ATM, MID, FEE_LOW, 2)])
    p, lo, hi, level = model.win_probability_ppm(SMALL, FEE_HIGH, BurnerClass.INVENTORY_LIKE)
    assert level is WinLevel.CELL
    assert p == (3 * WIN_PPM_SCALE + 1_000_000) // 5
    assert lo <= p <= hi
    _, _, _, level = model.win_probability_ppm(SMALL, 150_000_000, WinClass.INVENTORY_LIKE)
    assert level is WinLevel.SIZE_BUCKET
    p, _, _, level = model.win_probability_ppm(LARGE, FEE_HIGH, WinClass.INVENTORY_LIKE)
    assert level is WinLevel.GLOBAL
    assert p == (3 * WIN_PPM_SCALE + 1_000_000) // 8

    strict = _model([(INV, SMALL, FEE_HIGH, 3), (ATM, MID, FEE_LOW, 2)], min_trials=4)
    assert strict.win_probability_ppm(SMALL, FEE_HIGH, WinClass.INVENTORY_LIKE)[3] is (
        WinLevel.GLOBAL
    )
    prior = _model([(INV, SMALL, FEE_HIGH, 3)], min_trials=10, prior_wins_ppm=123_000)
    assert prior.win_probability_ppm(SMALL, FEE_HIGH, WinClass.ATOMIC_LIKE) == (
        123_000,
        0,
        WIN_PPM_SCALE,
        WinLevel.PRIOR,
    )
    with pytest.raises(TypeError):
        model.win_probability_ppm(SMALL, FEE_HIGH, "inventory_like")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        model.win_probability_ppm(-1, FEE_HIGH, WinClass.INVENTORY_LIKE)


def test_ev_choice_flips_with_win_probability() -> None:
    high_inv = decide_with_win_model(_opp(), STATE, POLICY, _share_model(90, 10))
    assert high_inv.regime_mode is ExecutionMode.LIGHT_INVENTORY
    assert high_inv.mode is ExecutionMode.LIGHT_INVENTORY
    assert high_inv.inventory_win_level is WinLevel.CELL
    assert high_inv.inventory_win_used_ppm == high_inv.inventory_lower_ppm
    assert high_inv.inventory_ev_wei > high_inv.atomic_ev_wei > 0
    assert high_inv.recommended_inventory_reth_wei == MID
    assert high_inv.expected_net_profit_wei == high_inv.regime.expected_net_profit_wei
    assert high_inv.execution_eligible is False
    assert "inventory_ev_selected" in high_inv.reasons
    # EV identity: floor(p * net) with zero revert and opportunity cost.
    assert high_inv.inventory_ev_wei == (
        high_inv.inventory_lower_ppm * high_inv.inventory_net_wei // WIN_PPM_SCALE
    )

    low_inv = decide_with_win_model(_opp(), STATE, POLICY, _share_model(10, 90))
    assert low_inv.regime_mode is ExecutionMode.LIGHT_INVENTORY
    assert low_inv.mode is ExecutionMode.PURE_ATOMIC
    assert low_inv.atomic_ev_wei > low_inv.inventory_ev_wei > 0
    assert (low_inv.recommended_inventory_reth_wei, low_inv.recommended_atomic_reth_wei) == (
        0,
        MID,
    )
    assert "regime_light_inventory_overridden" in low_inv.reasons

    even = _share_model(52, 48)
    conservative = decide_with_win_model(_opp(), STATE, POLICY, even)
    optimistic = decide_with_win_model(_opp(), STATE, POLICY, even, use_lower_bound=False)
    assert conservative.mode is ExecutionMode.PURE_ATOMIC
    assert optimistic.mode is ExecutionMode.LIGHT_INVENTORY
    assert optimistic.inventory_win_used_ppm == optimistic.inventory_win_ppm


def test_reject_when_both_ev_non_positive_and_regime_reject() -> None:
    model = _share_model(50, 50)
    costly = decide_with_win_model(_opp(), STATE, POLICY, model, revert_cost_wei=10**18)
    assert costly.mode is ExecutionMode.REJECT
    assert costly.inventory_ev_wei <= 0 and costly.atomic_ev_wei <= 0
    assert {"inventory_ev_non_positive", "atomic_ev_non_positive"} <= set(costly.reasons)
    assert costly.recommended_bribe_wei == 0
    # Ceil on revert cost: (1 - p) * 1 wei rounds up to a full wei.
    nudged = decide_with_win_model(_opp(), STATE, POLICY, model, revert_cost_wei=1)
    assert nudged.atomic_ev_wei == (
        nudged.atomic_win_ppm * nudged.atomic_net_wei // WIN_PPM_SCALE - 1
    )
    opp_cost = decide_with_win_model(_opp(), STATE, POLICY, model, opportunity_cost_wei=10**16)
    assert opp_cost.mode is ExecutionMode.REJECT

    inverted = _opp(secondary_dex_rate_wad=PROTOCOL_RATE + 1)
    rejected = decide_with_win_model(inverted, STATE, POLICY, model)
    assert rejected.mode is ExecutionMode.REJECT
    assert rejected.reasons == ("non_positive_spread", "regime_reject")
    assert rejected.inventory_win_level is WinLevel.NOT_EVALUATED

    prior_only = _model([(INV, MID, FEE_HIGH, 3)], min_trials=10)
    blocked = decide_with_win_model(_opp(), STATE, POLICY, prior_only)
    assert blocked.mode is ExecutionMode.REJECT
    assert {"inventory_win_prior_only", "atomic_win_prior_only"} <= set(blocked.reasons)
    with pytest.raises(TypeError):
        decide_with_win_model(_opp(), STATE, POLICY, model, revert_cost_wei=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        decide_with_win_model(_opp(), STATE, POLICY, model, revert_cost_wei=-1)
    with pytest.raises(ValueError):
        ExpectedValueDecision(**{**_fields(costly), "execution_eligible": True})


def _fields(decision: ExpectedValueDecision) -> dict[str, Any]:
    return {name: getattr(decision, name) for name in ExpectedValueDecision.__slots__}


def test_hybrid_preserved_when_inventory_ev_positive() -> None:
    model = _share_model(20, 80, size=LARGE)
    decision = decide_with_win_model(_opp(amount=LARGE), STATE, POLICY, model)
    assert decision.regime_mode is ExecutionMode.HYBRID_SPLIT
    assert decision.mode is ExecutionMode.HYBRID_SPLIT
    assert decision.atomic_ev_wei > decision.inventory_ev_wei > 0
    usable = STATE.reth_balance_wei - POLICY.min_dust_sentinel_wei
    assert decision.recommended_inventory_reth_wei == usable
    assert decision.recommended_atomic_reth_wei == LARGE - usable
    assert "regime_hybrid_preserved" in decision.reasons

    no_inventory = _share_model(0, 80, size=LARGE)
    fallback = decide_with_win_model(_opp(amount=LARGE), STATE, POLICY, no_inventory)
    assert fallback.inventory_win_used_ppm == 0
    assert fallback.mode is ExecutionMode.PURE_ATOMIC
    record = ev_decision_to_dict(fallback)
    json.dumps(record)
    assert record["mode"] == "pure_atomic"
    assert record["execution_eligible"] is False


def test_parse_decimal_units() -> None:
    assert parse_decimal_units("0.0066", 18, "x") == 6_600_000_000_000_000
    assert parse_decimal_units("3000", 6, "x") == 3_000_000_000
    assert parse_decimal_units("0.45", 9, "x") == 450_000_000
    for bad in ("1e3", "-1", "0.1234567891", "nan", "01"):
        with pytest.raises(ValueError):
            parse_decimal_units(bad, 9, "x")


def test_cli_round_trip_and_refuses_overwrite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _panel(
        [
            (INV, 6_600_000_000_000_000, FEE_HIGH, 6),
            (ATM, 6_600_000_000_000_000, FEE_HIGH, 2),
            (ATM, 20 * 10**18, FEE_LOW, 3),
            (UNK, MID, FEE_LOW, 2),
        ]
    )
    panel_path = tmp_path / "panel.json"
    panel_path.write_bytes(canonical_json(raw))
    out = tmp_path / "win.json"
    assert win_main(["--panel", str(panel_path), "--out", str(out)]) == 0
    assert "report_sha256=" in capsys.readouterr().out

    doc = json.loads(out.read_bytes())
    assert doc["schema"] == WIN_MODEL_SCHEMA
    assert doc["panel_sha256"] == raw["panel_sha256"]
    assert doc["execution_eligible"] is False
    assert doc["release_permitted"] is False
    assert len(doc["decisions"]) == 6 * 4
    assert {row["execution_eligible"] for row in doc["decisions"]} == {False}
    assert all("regime_net_mismatch" not in row["reasons"] for row in doc["decisions"])
    assert doc["inputs"]["inventory_reth_wei"] == "1077000000000000001"
    assert doc["inputs"]["eth_price_usd_micros"] == 3_000_000_000
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    assert doc["report_sha256"] == sha256_hex(canonical_json(body))

    before = out.read_bytes()
    assert win_main(["--panel", str(panel_path), "--out", str(out)]) == 2
    assert out.read_bytes() == before
    assert "refusing" in capsys.readouterr().err

    link = tmp_path / "link.json"
    os.symlink(tmp_path / "missing-target.json", link)
    assert win_main(["--panel", str(panel_path), "--out", str(link)]) == 2
    assert not (tmp_path / "missing-target.json").exists()

    fresh = tmp_path / "fresh.json"
    assert win_main(["--panel", str(panel_path), "--out", str(fresh), "--sizes-reth", "1e3"]) == 2
    raw["chain_id"] = 8453
    bad = tmp_path / "bad.json"
    bad.write_bytes(canonical_json(raw))
    assert win_main(["--panel", str(bad), "--out", str(fresh)]) == 2
    assert not fresh.exists()
