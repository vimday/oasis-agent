"""CLI unit tests for ``scripts/run_reth_dual_deep_2tx_shadow_monitor.py``.

Covers ``--parity-scope {dual_2tx,selected_route}``, Wave 54-57 default bit-exact backward
compatibility, ``--live-osaka-verify-latest`` at small deposit/Megapool sizes (7 ETH, 16.34 ETH,
24 ETH) including skipped 2-tx splits, winner disagreement reporting, and fail-closed rejection
before RPC I/O.
"""

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA,
    verify_unsigned_sequential_2tx_pbs_bundle_spec,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    BRIBE_CONCENTRATION_MODE_FINAL_TX,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    build_dual_deep_2tx_shadow_bundle,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
    PARITY_STATUS_EXCEEDED,
    PARITY_STATUS_NOT_EVALUATED,
    PARITY_STATUS_VERIFIED,
    SHADOW_MONITOR_SCHEMA,
    WAD,
    strict_json_loads,
    verify_dual_deep_2tx_shadow_monitor_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    MAX_MIN_DUAL_LEG_RETH_WEI,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_dual_deep_2tx_shadow_monitor as monitor_cli
from scripts.probe_reth_wsteth_pools_snapshot import SOURCE_ALIAS
from tests.unit.test_reth_dual_deep_shadow_monitor import (
    BASE_BLOCK,
    RATE_REGIME_1,
    _assert_locked_flags,
    _assert_no_floats,
    _make_adaptive_osaka_drill,
    _make_cl_probe,
    _make_ms_clock,
    _make_osaka_2tx_drill,
    _make_osaka_whale_drill,
    _make_perf_clock,
    _make_shadow_bundle,
    _make_wsteth_pools,
    _MultiBlockMainnetRpc,
)


def test_cli_default_parity_scope_bit_exact_backward_compatible(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Omitting --parity-scope produces bit-exact identical output to --parity-scope dual_2tx."""
    blk = BASE_BLOCK + 1201
    bf = 100_000_000
    bundle = _make_shadow_bundle(block_number=blk, base_fee_wei=bf)
    comb_gas = 210_328 + 331_800
    exact_gross = int(bundle["plan"]["dual_2tx_net_profit_wei"]) + comb_gas * bf
    drill = _make_osaka_2tx_drill(
        fork_block_number=blk,
        fork_block_hash=bundle["block_binding"]["block_hash"],
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )

    p_bundle = tmp_path / "b1.json"
    p_drill = tmp_path / "d1.json"
    p_bundle.write_bytes(canonical_json(bundle))
    p_drill.write_bytes(canonical_json(drill))

    out_def_json = tmp_path / "mon_default.json"
    out_def_md = tmp_path / "mon_default.md"
    out_exp_json = tmp_path / "mon_explicit.json"
    out_exp_md = tmp_path / "mon_explicit.md"

    rc_def = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_bundle),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--output-json",
            str(out_def_json),
            "--output-md",
            str(out_def_md),
        ]
    )
    assert rc_def == 0
    stdout_def = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_def, Mapping)
    assert "osaka_parity_scope" not in stdout_def
    assert stdout_def["osaka_parity_status"] == PARITY_STATUS_VERIFIED

    rc_exp = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_bundle),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--parity-scope",
            PARITY_SCOPE_DUAL_2TX,
            "--output-json",
            str(out_exp_json),
            "--output-md",
            str(out_exp_md),
        ]
    )
    assert rc_exp == 0
    stdout_exp = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_exp, Mapping)
    assert "osaka_parity_scope" not in stdout_exp

    assert out_def_json.read_bytes() == out_exp_json.read_bytes()
    assert out_def_md.read_text(encoding="utf-8") == out_exp_md.read_text(encoding="utf-8")
    doc = strict_json_loads(out_def_json.read_bytes())
    assert isinstance(doc, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(doc) is True
    assert "parity_scope" not in doc["osaka_anvil_parity"]


def test_cli_offline_selected_route_7eth_skipped_dual_2tx_vs_default_rejection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline CLI verifies 7 ETH Ekubo 1-tx drill with skipped 2-tx under selected_route."""
    blk = BASE_BLOCK + 1211
    surge_7 = 7 * WAD
    bf = 200_000_000
    bundle = _make_shadow_bundle(
        block_number=blk,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    assert bundle["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    sel_net = int(bundle["plan"]["selected_net_profit_wei"])
    sel_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
    evm_ek_gas = sel_gas - 12
    evm_ek_gross = sel_net + evm_ek_gas * bf

    drill = _make_adaptive_osaka_drill(
        fork_block_number=blk,
        fork_block_hash=bundle["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(evm_ek_gross,),
        ws_gross_by_surge=(max(1, evm_ek_gross // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=evm_ek_gas,
    )
    assert drill["all_surges_passed"] is True
    assert drill["all_invariants_passed"] is False

    p_bundle = tmp_path / "b_7eth.json"
    p_drill = tmp_path / "d_7eth.json"
    p_bundle.write_bytes(canonical_json(bundle))
    p_drill.write_bytes(canonical_json(drill))

    # Default dual_2tx scope MUST refuse skipped-dual drill (rc == 2, no output written).
    out_refused = tmp_path / "refused_dual.json"
    rc_refused = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_bundle),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--output-json",
            str(out_refused),
        ]
    )
    assert rc_refused == 2
    assert not out_refused.exists()
    capsys.readouterr()

    # --parity-scope selected_route accepts and verifies 1-tx Ekubo parity cleanly!
    out_json = tmp_path / "mon_7eth_selected.json"
    out_md = tmp_path / "mon_7eth_selected.md"
    rc = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_bundle),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["schema"] == SHADOW_MONITOR_SCHEMA
    assert stdout_doc["osaka_parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert stdout_doc["osaka_parity_status"] == PARITY_STATUS_VERIFIED
    assert stdout_doc["osaka_all_matched_winner_agreed"] is True
    assert stdout_doc["osaka_winner_agreement_count"] == 1
    _assert_locked_flags(stdout_doc)

    report = strict_json_loads(out_json.read_bytes())
    assert isinstance(report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    _assert_no_floats(report)
    chk = report["osaka_anvil_parity"]["matched_checks"][0]
    assert chk["offline_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk["evm_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk["winner_agreement"] is True
    assert chk["evm_dual_2tx_executed"] is False
    assert chk["selected_route_evm_executed"] is True
    assert chk["selected_route_offline_calldata_bytes"] == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
    assert chk["selected_route_abs_diff_wei"] == 0
    assert chk["selected_route_gas_diff"] == 12
    assert chk["selected_route_within_drift_threshold"] is True

    md_text = out_md.read_text(encoding="utf-8")
    assert "Parity Scope: `selected_route`" in md_text
    assert "`ekubo_direct_only`" in md_text
    assert "`100 B`" in md_text


@pytest.mark.parametrize(
    ("surge_eth_str", "surge_wei", "base_fee_wei", "skip_dual", "expected_plan"),
    [
        ("6.95", 6_950_000_000_000_000_000, 500_000_000, True, STRATEGY_EKUBO_DIRECT_ONLY),
        ("7", 7 * WAD, 500_000_000, True, STRATEGY_EKUBO_DIRECT_ONLY),
        ("16.34", 16_340_000_000_000_000_000, 500_000_000, False, STRATEGY_EKUBO_DIRECT_ONLY),
        ("24", 24 * WAD, 100_000_000, False, STRATEGY_EKUBO_DIRECT_ONLY),
        ("72", 72 * WAD, 100_000_000, False, STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX),
    ],
)
def test_cli_live_osaka_verify_latest_selected_route_at_small_sizes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    surge_eth_str: str,
    surge_wei: int,
    base_fee_wei: int,
    skip_dual: bool,
    expected_plan: str,
) -> None:
    """--live-osaka-verify-latest + --parity-scope selected_route works at 6.95..72 ETH."""
    assert monitor_cli._format_wei_as_decimal_eth(surge_wei) == surge_eth_str
    head = BASE_BLOCK + 1220
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    rpc = _MultiBlockMainnetRpc(
        head_sequence=[head],
        rate_by_block={head: RATE_REGIME_1},
        base_fee_by_block={head: base_fee_wei},
    )
    ev_dir = tmp_path / "ev"
    ledger_path = tmp_path / "ledger.sqlite3"
    out_json = tmp_path / "monitor.json"
    out_md = tmp_path / "monitor.md"

    seen_surges: list[tuple[int, ...]] = []

    def _adaptive_live_runner(
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
    ) -> Mapping[str, Any]:
        del rpc_url, anvil_mode, docker_image, base_fees_gwei, timeout_s, output_json, output_md
        seen_surges.append(surges_eth_wei)
        bundle_path = ev_dir / f"shadow_bundle_block_{fork_block_number}.json"
        b_doc = strict_json_loads(bundle_path.read_bytes())
        assert isinstance(b_doc, Mapping)
        plan_name = str(b_doc["plan"]["selected_plan"])
        bf = int(b_doc["block_binding"]["effective_base_fee_wei"])
        sel_net = int(b_doc["plan"]["selected_net_profit_wei"])
        sel_gas = int(b_doc["shadow_bundle"]["total_estimated_gas"])
        du_net = int(b_doc["plan"]["dual_2tx_net_profit_wei"])
        du_gas = int(b_doc["parameters"]["sequential_2tx_gas"])

        if plan_name == STRATEGY_EKUBO_DIRECT_ONLY:
            ek_g: int | None = sel_net + sel_gas * bf
            ws_g: int | None = max(1, (ek_g * 70) // 100)
            du_g: int | None = None if skip_dual else max(1, du_net + du_gas * bf)
            ek_gas_val = sel_gas
            ws_gas_val = 331_800
        elif plan_name == STRATEGY_WSTETH_TWO_HOP_ONLY:
            ws_g = sel_net + sel_gas * bf
            ek_g = max(1, (ws_g * 70) // 100)
            du_g = None if skip_dual else max(1, du_net + du_gas * bf)
            ek_gas_val = 210_328
            ws_gas_val = sel_gas
        else:
            assert plan_name == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
            du_g = sel_net + (210_328 + 331_800) * bf
            ek_g = max(1, (du_g * 80) // 100)
            ws_g = max(1, (du_g * 85) // 100)
            ek_gas_val = 210_328
            ws_gas_val = 331_800

        # Deliberately return the drill dict without pre-writing files so the CLI exercises its
        # own exclusive JSON + Markdown writer (including skipped-dual drill rendering!).
        return _make_adaptive_osaka_drill(
            fork_block_number=fork_block_number,
            fork_block_hash=str(b_doc["block_binding"]["block_hash"]),
            exchange_rate_wad=int(b_doc["block_binding"]["exchange_rate_wad"]),
            surges_wei=surges_eth_wei,
            ek_gross_by_surge=(ek_g,),
            ws_gross_by_surge=(ws_g,),
            dual_gross_by_surge=(du_g,),
            ek_gas=ek_gas_val,
            ws_gas=ws_gas_val,
        )

    rc = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--surge-eth",
            surge_eth_str,
            "--live-osaka-verify-latest",
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(ev_dir),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
        osaka_drill_runner=_adaptive_live_runner,
    )
    assert rc == 0
    assert seen_surges == [(surge_wei,)]
    assert (ev_dir / f"live_osaka_drill_blk{head}.json").is_file()
    assert (ev_dir / f"live_osaka_drill_blk{head}.md").is_file()

    with RpcBudget(ledger_path, (BudgetPolicy(SOURCE_ALIAS, 16, 0),), read_only=True) as budget:
        assert budget.counts()[SOURCE_ALIAS] == 9

    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["osaka_parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert stdout_doc["osaka_parity_status"] == PARITY_STATUS_VERIFIED
    assert stdout_doc["osaka_all_matched_winner_agreed"] is True
    assert stdout_doc["osaka_winner_agreement_count"] == 1
    assert stdout_doc["live_osaka_verified_block"] == head

    report = strict_json_loads(out_json.read_bytes())
    assert isinstance(report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    _assert_no_floats(report)
    par = report["osaka_anvil_parity"]
    assert par["parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert par["parity_status"] == PARITY_STATUS_VERIFIED
    chk = par["matched_checks"][0]
    assert chk["offline_selected_plan"] == expected_plan
    assert chk["evm_selected_plan"] == expected_plan
    assert chk["winner_agreement"] is True
    assert chk["selected_route_within_drift_threshold"] is True
    assert chk["evm_dual_2tx_executed"] is (not skip_dual)
    assert out_md.is_file()


def test_cli_selected_route_winner_disagreement_reports_drift_threshold_exceeded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI faithfully writes and reports drift_threshold_exceeded on winner disagreement."""
    blk = BASE_BLOCK + 1231
    surge_7 = 7 * WAD
    bf = 200_000_000
    bundle = _make_shadow_bundle(
        block_number=blk,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    sel_net = int(bundle["plan"]["selected_net_profit_wei"])
    sel_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
    ek_gross = sel_net + sel_gas * bf
    drill = _make_adaptive_osaka_drill(
        fork_block_number=blk,
        fork_block_hash=bundle["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross,),
        ws_gross_by_surge=(ek_gross + 40 * 10**15,),
        dual_gross_by_surge=(None,),
        ek_gas=sel_gas,
    )

    p_bundle = tmp_path / "b.json"
    p_drill = tmp_path / "d.json"
    p_bundle.write_bytes(canonical_json(bundle))
    p_drill.write_bytes(canonical_json(drill))

    out_json = tmp_path / "disagree.json"
    rc = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_bundle),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["osaka_parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert stdout_doc["osaka_parity_status"] == PARITY_STATUS_EXCEEDED
    assert stdout_doc["osaka_all_matched_winner_agreed"] is False
    assert stdout_doc["osaka_winner_agreement_count"] == 0

    report = strict_json_loads(out_json.read_bytes())
    assert isinstance(report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    chk = report["osaka_anvil_parity"]["matched_checks"][0]
    assert chk["offline_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk["evm_selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert chk["winner_agreement"] is False
    assert chk["selected_route_within_drift_threshold"] is True


def test_cli_invalid_parity_scope_and_failed_live_drill_rejected_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid --parity-scope is refused before RPC I/O; failed live drills are refused."""
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # 1. Invalid CLI --parity-scope -> SystemExit(2), no output created.
    bad_out = tmp_path / "bad_scope.json"
    with pytest.raises(SystemExit) as exc_info:
        monitor_cli.main(
            [
                "--live-sample-offsets",
                "0",
                "--parity-scope",
                "bogus_scope",
                "--output-json",
                str(bad_out),
            ]
        )
    assert exc_info.value.code == 2
    assert not bad_out.exists()
    capsys.readouterr()

    # 2. Crafted Namespace invalid parity_scope refused BEFORE any RPC call.
    rpc_calls = 0

    def _counting_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on invalid parity_scope")

    parser = monitor_cli.build_arg_parser()
    for bad_val in ("invalid", "", None, 123, True):
        ns = parser.parse_args(
            [
                "--live-sample-offsets",
                "0",
                "--osaka-whale-drill-json",
                str(whale_drill_path),
                "--ledger-path",
                str(tmp_path / f"led_{type(bad_val).__name__}_{bad_val}.sqlite3"),
                "--evidence-dir",
                str(tmp_path / f"ev_{type(bad_val).__name__}_{bad_val}"),
                "--output-json",
                str(tmp_path / f"out_{type(bad_val).__name__}_{bad_val}.json"),
            ]
        )
        ns.parity_scope = bad_val
        with pytest.raises(ValueError, match="--parity-scope"):
            monitor_cli.execute_cli(ns, http_post=_counting_http)
    assert rpc_calls == 0

    # 3. Live drill with all_surges_passed=False is refused even under selected_route (rc == 2).
    head = BASE_BLOCK + 1240
    ev_dir = tmp_path / "ev_fail"
    out_fail = tmp_path / "out_fail.json"
    rpc = _MultiBlockMainnetRpc(head_sequence=[head], base_fee_by_block={head: 200_000_000})

    def _failed_drill_runner(**kwargs: Any) -> Mapping[str, Any]:
        blk = int(kwargs["fork_block_number"])
        b_doc = strict_json_loads((ev_dir / f"shadow_bundle_block_{blk}.json").read_bytes())
        assert isinstance(b_doc, Mapping)
        return _make_adaptive_osaka_drill(
            fork_block_number=blk,
            fork_block_hash=str(b_doc["block_binding"]["block_hash"]),
            surges_wei=kwargs["surges_eth_wei"],
            ek_gross_by_surge=(None,),
            ws_gross_by_surge=(None,),
            dual_gross_by_surge=(None,),
        )

    rc_fail = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--surge-eth",
            "7",
            "--live-osaka-verify-latest",
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_fail.sqlite3"),
            "--evidence-dir",
            str(ev_dir),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_fail),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
        osaka_drill_runner=_failed_drill_runner,
    )
    assert rc_fail == 2
    assert not out_fail.exists()


def test_cli_min_dual_leg_reth_wei_live_capture_osaka_forward_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI wires --min-dual-leg-reth-wei into live bundles, Osaka runner, and fail-closed checks."""
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # 1. Live capture with --min-dual-leg-reth-wei=0.1 rETH + --ekubo/wsteth-per-crossed-tick-gas.
    head = BASE_BLOCK + 1260
    ev_dir = tmp_path / "ev_floor"
    out_json = tmp_path / "mon_floor.json"
    out_md = tmp_path / "mon_floor.md"
    rpc = _MultiBlockMainnetRpc(head_sequence=[head], base_fee_by_block={head: 100_000_000})

    rc = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--surge-eth",
            "72",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_floor.sqlite3"),
            "--evidence-dir",
            str(ev_dir),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc == 0
    capsys.readouterr()
    doc = strict_json_loads(out_json.read_bytes())
    assert isinstance(doc, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(doc) is True
    sample = doc["per_block_samples"][0]
    assert sample["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert sample["ekubo_per_crossed_tick_gas"] == 3_305
    assert sample["wsteth_per_crossed_tick_gas"] == 3_305
    assert sample["ekubo_reth_wei"] >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert sample["wsteth_reth_wei"] >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert "Min Dual-Leg Floor" in out_md.read_text(encoding="utf-8")

    # 2. _default_live_osaka_drill_runner ALWAYS forwards min_dual_leg_reth_wei (including 0!)
    #    plus split_grid_steps, bribe_share_bps, slippage_bps, and crossed-tick gas params.
    captured_kwargs: list[dict[str, Any]] = []

    def _fake_drill(**kwargs: Any) -> dict[str, Any]:
        captured_kwargs.append(kwargs)
        return {"stub": True}

    monkeypatch.setattr(monitor_cli, "run_dual_deep_2tx_osaka_drill", _fake_drill)
    monkeypatch.setattr(
        monitor_cli.shutil,
        "which",
        lambda name: "/usr/bin/anvil" if name == "anvil" else None,
    )
    monitor_cli._default_live_osaka_drill_runner(
        fork_block_number=head,
        rpc_url="https://ethereum-rpc.publicnode.com",
        surges_eth_wei=(7 * WAD,),
        anvil_mode="auto",
        docker_image="ghcr.io/foundry-rs/foundry:latest",
        base_fees_gwei="0.05,0.2",
        timeout_s=120,
        output_json=tmp_path / "d0.json",
        output_md=tmp_path / "d0.md",
        min_dual_leg_reth_wei=0,
        split_grid_steps=40,
        bribe_share_bps=8_500,
        slippage_bps=15,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
    )
    assert captured_kwargs[0]["min_dual_leg_reth_wei"] == 0
    assert captured_kwargs[0]["sizing_grid_steps"] == 40
    assert captured_kwargs[0]["bribe_share_bps"] == 8_500
    assert captured_kwargs[0]["slippage_bps"] == 15
    assert captured_kwargs[0]["ekubo_per_crossed_tick_gas"] == 3_305
    assert captured_kwargs[0]["wsteth_per_crossed_tick_gas"] == 3_305

    monitor_cli._default_live_osaka_drill_runner(
        fork_block_number=head,
        rpc_url="https://ethereum-rpc.publicnode.com",
        surges_eth_wei=(7 * WAD,),
        anvil_mode="auto",
        docker_image="ghcr.io/foundry-rs/foundry:latest",
        base_fees_gwei="0.05,0.2",
        timeout_s=120,
        output_json=tmp_path / "d1.json",
        output_md=tmp_path / "d1.md",
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        split_grid_steps=64,
        bribe_share_bps=9_000,
        slippage_bps=25,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=2_900,
    )
    assert captured_kwargs[1]["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert captured_kwargs[1]["sizing_grid_steps"] == 64
    assert captured_kwargs[1]["bribe_share_bps"] == 9_000
    assert captured_kwargs[1]["slippage_bps"] == 25
    assert captured_kwargs[1]["ekubo_per_crossed_tick_gas"] == 3_305
    assert captured_kwargs[1]["wsteth_per_crossed_tick_gas"] == 2_900

    # 3. Invalid CLI & crafted Namespace --min-dual-leg-reth-wei refused BEFORE RPC I/O.
    for bad_cli in ("-1", str(MAX_MIN_DUAL_LEG_RETH_WEI + 1), "1.5"):
        with pytest.raises(SystemExit) as exc_info:
            monitor_cli.main(
                [
                    "--live-sample-offsets",
                    "0",
                    "--min-dual-leg-reth-wei",
                    bad_cli,
                    "--output-json",
                    str(tmp_path / f"bad_cli_{bad_cli}.json"),
                ]
            )
        assert exc_info.value.code == 2
        capsys.readouterr()

    rpc_calls = 0

    def _counting_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on invalid min_dual_leg_reth_wei")

    parser = monitor_cli.build_arg_parser()
    for bad_ns in (-1, MAX_MIN_DUAL_LEG_RETH_WEI + 1, True, 1.5, "100"):
        ns = parser.parse_args(
            [
                "--live-sample-offsets",
                "0",
                "--osaka-whale-drill-json",
                str(whale_drill_path),
                "--ledger-path",
                str(tmp_path / f"led_{type(bad_ns).__name__}_{bad_ns}.sqlite3"),
                "--evidence-dir",
                str(tmp_path / f"ev_{type(bad_ns).__name__}_{bad_ns}"),
                "--output-json",
                str(tmp_path / f"out_{type(bad_ns).__name__}_{bad_ns}.json"),
            ]
        )
        ns.min_dual_leg_reth_wei = bad_ns
        with pytest.raises(ValueError, match="--min-dual-leg-reth-wei"):
            monitor_cli.execute_cli(ns, http_post=_counting_http)
    assert rpc_calls == 0


def test_wave61_custom_runner_parity_forwarding_crossover_and_include_pbs_bundle_spec(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Custom runners receive all 6 parity kwargs (incl. 0 floor) + --include-pbs-bundle-spec."""
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # 1. Explicit-signature custom runner receives min_dual_leg=0, tick-gas, grid, bribe, slippage.
    received_explicit: list[dict[str, Any]] = []
    head_16 = BASE_BLOCK + 1400
    ev_explicit = tmp_path / "ev_explicit"

    def _explicit_parity_runner(
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
        min_dual_leg_reth_wei: int,
        split_grid_steps: int,
        bribe_share_bps: int,
        slippage_bps: int,
        ekubo_per_crossed_tick_gas: int,
        wsteth_per_crossed_tick_gas: int,
    ) -> Mapping[str, Any]:
        received_explicit.append(
            {
                "fork_block_number": fork_block_number,
                "surges_eth_wei": surges_eth_wei,
                "min_dual_leg_reth_wei": min_dual_leg_reth_wei,
                "split_grid_steps": split_grid_steps,
                "bribe_share_bps": bribe_share_bps,
                "slippage_bps": slippage_bps,
                "ekubo_per_crossed_tick_gas": ekubo_per_crossed_tick_gas,
                "wsteth_per_crossed_tick_gas": wsteth_per_crossed_tick_gas,
            }
        )
        bundle_path = ev_explicit / f"shadow_bundle_block_{fork_block_number}.json"
        bundle = strict_json_loads(bundle_path.read_bytes())
        assert isinstance(bundle, Mapping)
        plan = bundle["plan"]
        bf = int(bundle["block_binding"]["effective_base_fee_wei"])
        selected = str(plan["selected_plan"])
        if selected == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            comb_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
            tx1_g = int(bundle["shadow_bundle"]["transactions"][0]["estimated_gas"])
            tx2_g = comb_gas - tx1_g
            dual_gross = int(plan["dual_2tx_net_profit_wei"]) + comb_gas * bf
            ek_gross = max(1, dual_gross // 2)
            drill = _make_adaptive_osaka_drill(
                fork_block_number=fork_block_number,
                fork_block_hash=str(bundle["block_binding"]["block_hash"]),
                exchange_rate_wad=int(bundle["block_binding"]["exchange_rate_wad"]),
                surges_wei=surges_eth_wei,
                ek_gross_by_surge=[ek_gross],
                ws_gross_by_surge=[ek_gross // 2],
                dual_gross_by_surge=[dual_gross],
                tx1_gas=tx1_g,
                tx2_gas=tx2_g,
            )
        else:
            ek_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
            ek_gross = int(plan["selected_net_profit_wei"]) + ek_gas * bf
            drill = _make_adaptive_osaka_drill(
                fork_block_number=fork_block_number,
                fork_block_hash=str(bundle["block_binding"]["block_hash"]),
                exchange_rate_wad=int(bundle["block_binding"]["exchange_rate_wad"]),
                surges_wei=surges_eth_wei,
                ek_gross_by_surge=[ek_gross],
                ws_gross_by_surge=[None],
                dual_gross_by_surge=[None],
                ek_gas=ek_gas,
            )
        output_json.write_bytes(canonical_json(drill) + b"\n")
        output_md.write_text("# Parity Drill\n", encoding="utf-8")
        return drill

    rc_exp = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--surge-eth",
            "24",
            "--min-dual-leg-reth-wei",
            "0",
            "--split-grid-steps",
            "48",
            "--bribe-share-bps",
            "8500",
            "--slippage-bps",
            "20",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_exp.sqlite3"),
            "--evidence-dir",
            str(ev_explicit),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "mon_exp.json"),
        ],
        http_post=_MultiBlockMainnetRpc(
            head_sequence=[head_16], base_fee_by_block={head_16: 100_000_000}
        ).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
        osaka_drill_runner=_explicit_parity_runner,
    )
    assert rc_exp == 0
    capsys.readouterr()
    assert received_explicit == [
        {
            "fork_block_number": head_16,
            "surges_eth_wei": (24 * WAD,),
            "min_dual_leg_reth_wei": 0,
            "split_grid_steps": 48,
            "bribe_share_bps": 8_500,
            "slippage_bps": 20,
            "ekubo_per_crossed_tick_gas": 3_305,
            "wsteth_per_crossed_tick_gas": 3_305,
        }
    ]
    # At 24 ETH on the synthetic deep Ekubo book, 1-tx wins so pbs_bundle_spec is cleanly omitted
    # even when --include-pbs-bundle-spec is passed.
    persisted_24 = strict_json_loads(
        (ev_explicit / f"shadow_bundle_block_{head_16}.json").read_bytes()
    )
    assert isinstance(persisted_24, Mapping)
    assert verify_dual_deep_2tx_shadow_bundle_report(persisted_24) is True
    assert persisted_24["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert "pbs_bundle_spec" not in persisted_24["shadow_bundle"]

    # 2. **kwargs custom runner receives ALL 6 parity kwargs at 72 ETH (dual_deep_sequential_2tx)
    #    with 0.1 rETH floor AND --include-pbs-bundle-spec attaches verified non-splitting spec!
    received_varkw: list[dict[str, Any]] = []
    head_72 = BASE_BLOCK + 1420
    ev_varkw = tmp_path / "ev_varkw"

    def _varkw_runner(**kwargs: Any) -> Mapping[str, Any]:
        received_varkw.append(dict(kwargs))
        blk_num = int(kwargs["fork_block_number"])
        bundle = strict_json_loads((ev_varkw / f"shadow_bundle_block_{blk_num}.json").read_bytes())
        assert isinstance(bundle, Mapping)
        assert bundle["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        pbs_spec = bundle["shadow_bundle"]["pbs_bundle_spec"]
        assert pbs_spec["schema"] == UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA
        assert verify_unsigned_sequential_2tx_pbs_bundle_spec(pbs_spec) is True
        assert pbs_spec["reverting_tx_hashes"] == []
        assert pbs_spec["dropping_tx_hashes"] == []
        assert pbs_spec["can_revert_flags"] == [False, False]
        bf = int(bundle["block_binding"]["effective_base_fee_wei"])
        comb_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
        tx1_g = int(bundle["shadow_bundle"]["transactions"][0]["estimated_gas"])
        tx2_g = comb_gas - tx1_g
        dual_gross = int(bundle["plan"]["dual_2tx_net_profit_wei"]) + comb_gas * bf
        drill = _make_adaptive_osaka_drill(
            fork_block_number=blk_num,
            fork_block_hash=str(bundle["block_binding"]["block_hash"]),
            exchange_rate_wad=int(bundle["block_binding"]["exchange_rate_wad"]),
            surges_wei=tuple(kwargs["surges_eth_wei"]),
            ek_gross_by_surge=[max(1, dual_gross // 2)],
            ws_gross_by_surge=[max(1, dual_gross // 3)],
            dual_gross_by_surge=[dual_gross],
            tx1_gas=tx1_g,
            tx2_gas=tx2_g,
        )
        kwargs["output_json"].write_bytes(canonical_json(drill) + b"\n")
        kwargs["output_md"].write_text("# VarKw Drill\n", encoding="utf-8")
        return drill

    rc_vk = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--parity-scope",
            PARITY_SCOPE_SELECTED_ROUTE,
            "--surge-eth",
            "72",
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--split-grid-steps",
            "50",
            "--bribe-share-bps",
            "9000",
            "--slippage-bps",
            "10",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_vk.sqlite3"),
            "--evidence-dir",
            str(ev_varkw),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "mon_vk.json"),
        ],
        http_post=_MultiBlockMainnetRpc(
            head_sequence=[head_72], base_fee_by_block={head_72: 100_000_000}
        ).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
        osaka_drill_runner=_varkw_runner,
    )
    assert rc_vk == 0
    capsys.readouterr()
    assert received_varkw[0]["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert received_varkw[0]["split_grid_steps"] == 50
    assert received_varkw[0]["bribe_share_bps"] == 9_000
    assert received_varkw[0]["slippage_bps"] == 10
    assert received_varkw[0]["ekubo_per_crossed_tick_gas"] == 3_305
    assert received_varkw[0]["wsteth_per_crossed_tick_gas"] == 3_305

    # 3. Default (no --include-pbs-bundle-spec) at 72 ETH omits pbs_bundle_spec cleanly.
    head_72_def = BASE_BLOCK + 1440
    ev_def = tmp_path / "ev_def"
    rc_def = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--surge-eth",
            "72",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_def.sqlite3"),
            "--evidence-dir",
            str(ev_def),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "mon_def.json"),
        ],
        http_post=_MultiBlockMainnetRpc(
            head_sequence=[head_72_def], base_fee_by_block={head_72_def: 100_000_000}
        ).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc_def == 0
    capsys.readouterr()
    persisted_def = strict_json_loads(
        (ev_def / f"shadow_bundle_block_{head_72_def}.json").read_bytes()
    )
    assert isinstance(persisted_def, Mapping)
    assert persisted_def["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert "pbs_bundle_spec" not in persisted_def["shadow_bundle"]

    # 4. Crafted non-bool include_pbs_bundle_spec fails closed BEFORE any RPC I/O.
    rpc_calls = 0

    def _forbid_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on invalid include_pbs_bundle_spec")

    parser = monitor_cli.build_arg_parser()
    ns = parser.parse_args(
        [
            "--live-sample-offsets",
            "0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_bad_pbs.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev_bad_pbs"),
            "--output-json",
            str(tmp_path / "out_bad_pbs.json"),
        ]
    )
    ns.include_pbs_bundle_spec = "yes"
    with pytest.raises(TypeError, match="--include-pbs-bundle-spec"):
        monitor_cli.execute_cli(ns, http_post=_forbid_http)
    assert rpc_calls == 0


# ---------------------------------------------------------------------------
# Wave 62: Monitor CLI Final-Tx Bribe Concentration & Single-Capture/Single-Fork Sweep
# ---------------------------------------------------------------------------


def _reseal_sweep_report(doc: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _build_matching_multi_surge_osaka_drill(
    *,
    block_number: int,
    block_hash: str,
    exchange_rate_wad: int,
    base_fee_wei: int,
    surges_wei: tuple[int, ...],
    bundles: Sequence[Mapping[str, Any]],
    override_winner_at_index: int | None = None,
    extra_drift_wei_at_index: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Build a verified multi-surge Osaka drill matching each surge bundle's selected route."""
    ek_gross_list: list[int | None] = []
    ws_gross_list: list[int | None] = []
    dual_gross_list: list[int | None] = []
    ek_gas = 221_400
    ws_gas = 331_800
    tx1_gas = 221_400
    tx2_gas = 331_800

    for idx, b in enumerate(bundles):
        plan = str(b["plan"]["selected_plan"])
        sel_net = int(b["plan"]["selected_net_profit_wei"])
        if extra_drift_wei_at_index is not None and extra_drift_wei_at_index[0] == idx:
            sel_net = max(1, sel_net - extra_drift_wei_at_index[1])
        if plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            dual_gross = sel_net + (tx1_gas + tx2_gas) * base_fee_wei
            if override_winner_at_index == idx:
                ek_gross_list.append(dual_gross + 10**16)
                ws_gross_list.append(max(1, dual_gross // 3))
                dual_gross_list.append(dual_gross)
            else:
                ek_gross_list.append(max(1, dual_gross // 2))
                ws_gross_list.append(max(1, dual_gross // 3))
                dual_gross_list.append(dual_gross)
        else:
            ek_gross = sel_net + ek_gas * base_fee_wei
            if override_winner_at_index == idx:
                ek_gross_list.append(ek_gross)
                ws_gross_list.append(ek_gross + 10**16)
                dual_gross_list.append(None)
            else:
                ek_gross_list.append(ek_gross)
                ws_gross_list.append(max(1, ek_gross // 2))
                dual_gross_list.append(None)

    return _make_adaptive_osaka_drill(
        fork_block_number=block_number,
        fork_block_hash=block_hash,
        exchange_rate_wad=exchange_rate_wad,
        surges_wei=surges_wei,
        ek_gross_by_surge=ek_gross_list,
        ws_gross_by_surge=ws_gross_list,
        dual_gross_by_surge=dual_gross_list,
        ek_gas=ek_gas,
        ws_gas=ws_gas,
        tx1_gas=tx1_gas,
        tx2_gas=tx2_gas,
    )


def test_monitor_cli_concentrate_bribe_on_final_tx_single_surge_and_compat(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Single-surge monitor forwards --concentrate-bribe-on-final-tx & rejects non-bool pre-IO."""
    whale_drill_path = tmp_path / "whale.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    head = BASE_BLOCK + 1501
    ev_conc = tmp_path / "ev_conc"
    out_conc = tmp_path / "mon_conc.json"
    rc = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--surge-eth",
            "72",
            "--bribe-share-bps",
            "9000",
            "--concentrate-bribe-on-final-tx",
            "--include-pbs-bundle-spec",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_conc.sqlite3"),
            "--evidence-dir",
            str(ev_conc),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_conc),
        ],
        http_post=_MultiBlockMainnetRpc(
            head_sequence=[head], base_fee_by_block={head: 100_000_000}
        ).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc == 0
    capsys.readouterr()
    mon_doc = strict_json_loads(out_conc.read_bytes())
    assert isinstance(mon_doc, Mapping)
    assert mon_doc["schema"] == SHADOW_MONITOR_SCHEMA
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_doc) is True

    persisted = strict_json_loads((ev_conc / f"shadow_bundle_block_{head}.json").read_bytes())
    assert isinstance(persisted, Mapping)
    assert verify_dual_deep_2tx_shadow_bundle_report(persisted) is True
    assert persisted["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    conc = persisted["shadow_bundle"]["bribe_concentration_policy"]
    spec = persisted["shadow_bundle"]["pbs_bundle_spec"]
    assert conc["mode"] == BRIBE_CONCENTRATION_MODE_FINAL_TX
    assert conc["tx1_bribe_wei"] == spec["tx1_bribe_wei"]
    assert conc["tx2_bribe_wei"] == spec["tx2_bribe_wei"]
    assert conc["final_tx_bribe_share_bps"] == spec["final_tx_bribe_share_bps"]
    assert conc["fully_concentrated_on_final_tx"] is spec["bribe_concentrated_on_final_tx"]

    # Crafted non-bool concentrate_bribe_on_final_tx rejected before RPC I/O.
    rpc_calls = 0

    def _forbid_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on invalid concentrate_bribe_on_final_tx")

    parser = monitor_cli.build_arg_parser()
    ns = parser.parse_args(
        [
            "--live-sample-offsets",
            "0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "led_bad_conc.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev_bad_conc"),
            "--output-json",
            str(tmp_path / "out_bad_conc.json"),
        ]
    )
    ns.concentrate_bribe_on_final_tx = "yes"
    with pytest.raises(TypeError, match="--concentrate-bribe-on-final-tx"):
        monitor_cli.execute_cli(ns, http_post=_forbid_http)
    assert rpc_calls == 0


def test_cli_surge_sweep_offline_zero_rpc_and_retained_osaka_drill_16_20_24_28_56(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline --surge-sweep-eth '16,20,24,28,56' runs with 0 RPC & verifies crossover + parity."""
    blk = BASE_BLOCK + 1520
    blk_hash = "0x" + f"{blk:064x}"
    bf = 200_000_000
    # Configure book so 16/20 ETH select 1-tx Ekubo and 24/28/56 ETH select 2-tx dual-deep.
    cl_probe = _make_cl_probe(
        block_number=blk,
        block_hash=blk_hash,
        base_fee_wei=bf,
        ekubo_liquidity=14_000 * WAD,
    )
    ws_pools = _make_wsteth_pools(
        block_number=blk,
        block_hash=blk_hash,
        v4_liq=40_000 * WAD,
    )
    whale_drill = _make_osaka_whale_drill()

    p_cl = tmp_path / "cl_probe.json"
    p_ws = tmp_path / "wsteth_pools.json"
    p_whale = tmp_path / "whale_drill.json"
    p_cl.write_bytes(canonical_json(cl_probe))
    p_ws.write_bytes(canonical_json(ws_pools))
    p_whale.write_bytes(canonical_json(whale_drill))

    out_no_drill = tmp_path / "sweep_offline.json"
    out_no_drill_md = tmp_path / "sweep_offline.md"

    rc0 = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "16,20,24,28,56",
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--osaka-whale-drill-json",
            str(p_whale),
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--concentrate-bribe-on-final-tx",
            "--allow-python-fallback",
            "--sweep-output-json",
            str(out_no_drill),
            "--output-md",
            str(out_no_drill_md),
        ],
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc0 == 0
    stdout0 = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout0, Mapping)
    assert stdout0["schema"] == monitor_cli.CROSSOVER_SWEEP_SCHEMA
    assert stdout0["total_rpc_requests_used"] == 0
    assert stdout0["osaka_drill_invocations"] == 0
    assert stdout0["crossover_detected"] is True
    assert stdout0["monotonic_crossover"] is True

    doc0 = strict_json_loads(out_no_drill.read_bytes())
    assert isinstance(doc0, Mapping)
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(doc0) is True
    _assert_no_floats(doc0)
    _assert_locked_flags(doc0)
    assert doc0["provenance"]["sweep_capture_mode"] == CAPTURE_MODE_OFFLINE
    assert doc0["provenance"]["total_rpc_requests_used"] == 0
    assert doc0["crossover_summary"]["osaka_parity_evaluated"] is False
    assert doc0["crossover_summary"]["osaka_parity_status"] == PARITY_STATUS_NOT_EVALUATED
    assert doc0["crossover_summary"]["single_tx_count"] >= 1
    assert doc0["crossover_summary"]["dual_2tx_count"] >= 1
    assert (
        doc0["crossover_summary"]["largest_single_tx_eth_wei"]
        < doc0["crossover_summary"]["smallest_dual_2tx_eth_wei"]
    )
    for row in doc0["per_surge_results"]:
        if row["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            assert row["tx_count"] == 2
            assert row["bribe_concentration_policy"] is not None
            assert row["bribe_concentration_policy"]["mode"] == BRIBE_CONCENTRATION_MODE_FINAL_TX
            assert row["pbs_bundle_spec_sha256"] is not None
        else:
            assert row["tx_count"] == 1
            assert row["bribe_concentration_policy"] is None
            assert row["pbs_bundle_spec_sha256"] is None
    assert "Single-Capture / Single-Fork" in out_no_drill_md.read_text(encoding="utf-8")

    # Now build a matching single multi-surge retained Osaka drill for all 5 sizes (0 RPC!).
    surges_wei = (16 * WAD, 20 * WAD, 24 * WAD, 28 * WAD, 56 * WAD)
    ref_bundles = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=cl_probe,
            wsteth_pools=ws_pools,
            osaka_whale_drill=whale_drill,
            surge_deposit_eth_wei=s,
            allow_python_fallback=True,
            min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
            ekubo_per_crossed_tick_gas=3_305,
            wsteth_per_crossed_tick_gas=3_305,
            include_pbs_bundle_spec=True,
            concentrate_bribe_on_final_tx=True,
        )
        for s in surges_wei
    ]
    drill_5 = _build_matching_multi_surge_osaka_drill(
        block_number=blk,
        block_hash=blk_hash,
        exchange_rate_wad=RATE_REGIME_1,
        base_fee_wei=bf,
        surges_wei=surges_wei,
        bundles=ref_bundles,
    )
    p_drill = tmp_path / "osaka_drill_5surges.json"
    p_drill.write_bytes(canonical_json(drill_5))

    out_with_drill = tmp_path / "sweep_offline_with_drill.json"
    out_with_drill_md = tmp_path / "sweep_offline_with_drill.md"
    rc1 = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "56,16,28,20,24",  # verifies canonical ascending sort!
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--osaka-whale-drill-json",
            str(p_whale),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--concentrate-bribe-on-final-tx",
            "--allow-python-fallback",
            "--output-json",  # also verifies --output-json works cleanly in sweep mode!
            str(out_with_drill),
            "--output-md",
            str(out_with_drill_md),
        ],
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc1 == 0
    stdout1 = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout1, Mapping)
    assert stdout1["osaka_drill_invocations"] == 1
    assert stdout1["osaka_parity_evaluated"] is True
    assert stdout1["osaka_parity_status"] == PARITY_STATUS_VERIFIED
    assert stdout1["all_surges_winner_agreed"] is True
    assert stdout1["all_surges_within_drift_threshold"] is True

    doc1 = strict_json_loads(out_with_drill.read_bytes())
    assert isinstance(doc1, Mapping)
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(doc1) is True
    assert doc1["parameters"]["surge_sweep_eth_wei"] == list(surges_wei)
    assert doc1["crossover_summary"]["matched_osaka_surge_count"] == 5
    assert doc1["crossover_summary"]["winner_agreement_count"] == 5
    assert doc1["crossover_summary"]["max_observed_abs_diff_wei"] == 0
    assert doc1["crossover_summary"]["max_observed_abs_diff_bps"] == 0
    md1 = out_with_drill_md.read_text(encoding="utf-8")
    assert "EVM Winner" in md1
    assert "Winner Agreed" in md1

    # 3. Also verify compiled Rust FFI backend on offline 5-size sweep (no --allow-python-fallback).
    out_rust = tmp_path / "sweep_offline_rust.json"
    rc_rust = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "16,20,24,28,56",
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--osaka-whale-drill-json",
            str(p_whale),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--concentrate-bribe-on-final-tx",
            "--sweep-output-json",
            str(out_rust),
        ],
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc_rust == 0
    capsys.readouterr()
    doc_rust = strict_json_loads(out_rust.read_bytes())
    assert isinstance(doc_rust, Mapping)
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(doc_rust) is True
    assert doc_rust["provenance"]["rust_kernel_used"] is True
    assert doc_rust["crossover_summary"]["all_surges_winner_agreed"] is True
    assert doc_rust["crossover_summary"]["all_surges_within_drift_threshold"] is True
    assert doc_rust["crossover_summary"]["max_observed_abs_diff_wei"] == 0


def test_cli_surge_sweep_live_single_capture_single_fork_osaka_verify(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live --surge-sweep-eth reuses ONE 8-call capture + ONE Osaka drill across all 5 surges."""
    whale_drill_path = tmp_path / "whale.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # 1. --live-block <N> + --live-osaka-verify-latest: exact 8 free RPCs + 1 Osaka drill call!
    blk = BASE_BLOCK + 1550
    bf = 100_000_000
    ev_dir = tmp_path / "ev_live_blk"
    ledger_path = tmp_path / "led_live_blk.sqlite3"
    out_json = tmp_path / "sweep_live_blk.json"
    out_md = tmp_path / "sweep_live_blk.md"
    rpc = _MultiBlockMainnetRpc(head_sequence=[blk], base_fee_by_block={blk: bf})

    drill_calls: list[dict[str, Any]] = []

    def _single_fork_runner(**kwargs: Any) -> Mapping[str, Any]:
        drill_calls.append(dict(kwargs))
        surges = tuple(kwargs["surges_eth_wei"])
        fork_blk = int(kwargs["fork_block_number"])
        loaded_bundles: list[Mapping[str, Any]] = []
        for s in surges:
            lbl = monitor_cli._format_wei_as_decimal_eth(s).replace(".", "_")
            b_path = ev_dir / f"shadow_bundle_block_{fork_blk}_surge_{lbl}eth.json"
            b_doc = strict_json_loads(b_path.read_bytes())
            assert isinstance(b_doc, Mapping)
            assert verify_dual_deep_2tx_shadow_bundle_report(b_doc) is True
            loaded_bundles.append(b_doc)
        drill = _build_matching_multi_surge_osaka_drill(
            block_number=fork_blk,
            block_hash=str(loaded_bundles[0]["block_binding"]["block_hash"]),
            exchange_rate_wad=int(loaded_bundles[0]["block_binding"]["exchange_rate_wad"]),
            base_fee_wei=int(loaded_bundles[0]["block_binding"]["effective_base_fee_wei"]),
            surges_wei=surges,
            bundles=loaded_bundles,
        )
        kwargs["output_json"].write_bytes(canonical_json(drill) + b"\n")
        kwargs["output_md"].write_text("# Single-Fork Sweep Drill\n", encoding="utf-8")
        return drill

    rc = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "16,20,24,28,56",
            "--live-block",
            str(blk),
            "--live-osaka-verify-latest",
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--include-pbs-bundle-spec",
            "--concentrate-bribe-on-final-tx",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(ev_dir),
            "--max-requests",
            "8",  # Exact 8-call budget proves ZERO wasted RPCs!
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--sweep-output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
        osaka_drill_runner=_single_fork_runner,
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["schema"] == monitor_cli.CROSSOVER_SWEEP_SCHEMA
    assert stdout_doc["total_rpc_requests_used"] == 8
    assert stdout_doc["osaka_drill_invocations"] == 1
    assert stdout_doc["all_surges_winner_agreed"] is True
    assert stdout_doc["all_surges_within_drift_threshold"] is True
    assert stdout_doc["live_osaka_verified_block"] == blk

    # Verify exact single capture (8 RPCs) and exact single Anvil drill invocation (1 call)!
    assert len(rpc.rpc_calls) == 8
    assert len(drill_calls) == 1
    assert drill_calls[0]["surges_eth_wei"] == (
        16 * WAD,
        20 * WAD,
        24 * WAD,
        28 * WAD,
        56 * WAD,
    )
    assert drill_calls[0]["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert drill_calls[0]["ekubo_per_crossed_tick_gas"] == 3_305
    assert drill_calls[0]["wsteth_per_crossed_tick_gas"] == 3_305

    # Verify original SQLite RpcBudget ledger recorded exact 8 calls.
    budget = RpcBudget(ledger_path, (BudgetPolicy(SOURCE_ALIAS, 8, 0),))
    assert budget.counts()[SOURCE_ALIAS] == 8

    doc = strict_json_loads(out_json.read_bytes())
    assert isinstance(doc, Mapping)
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(doc) is True
    _assert_no_floats(doc)
    _assert_locked_flags(doc)
    assert doc["provenance"]["sweep_capture_mode"] == CAPTURE_MODE_LIVE_MULTICALL3
    assert doc["provenance"]["head_query_requests_used"] == 0
    assert doc["provenance"]["capture_requests_used"] == 8
    assert doc["provenance"]["total_rpc_requests_used"] == 8
    assert doc["provenance"]["osaka_drill_invocations"] == 1
    assert doc["crossover_summary"]["crossover_detected"] is True
    assert doc["crossover_summary"]["monotonic_crossover"] is True
    assert doc["crossover_summary"]["all_surges_winner_agreed"] is True
    assert doc["crossover_summary"]["all_surges_within_drift_threshold"] is True
    assert all(r["shadow_bundle_file_sha256"] is not None for r in doc["per_surge_results"])

    # 2. --live-sample-offsets 0: exact 9 RPCs (1 head + 8 capture), 0 Anvil drills when flag off.
    blk2 = BASE_BLOCK + 1560
    rpc2 = _MultiBlockMainnetRpc(head_sequence=[blk2], base_fee_by_block={blk2: bf})
    ev_dir2 = tmp_path / "ev_live_off"
    led2 = tmp_path / "led_live_off.sqlite3"
    out2 = tmp_path / "sweep_live_off.json"
    rc2 = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "16,28,56",
            "--live-sample-offsets",
            "0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(led2),
            "--evidence-dir",
            str(ev_dir2),
            "--max-requests",
            "9",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--sweep-output-json",
            str(out2),
        ],
        http_post=rpc2.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc2 == 0
    capsys.readouterr()
    assert len(rpc2.rpc_calls) == 9
    doc2 = strict_json_loads(out2.read_bytes())
    assert isinstance(doc2, Mapping)
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(doc2) is True
    assert doc2["provenance"]["head_query_requests_used"] == 1
    assert doc2["provenance"]["capture_requests_used"] == 8
    assert doc2["provenance"]["total_rpc_requests_used"] == 9
    assert doc2["provenance"]["osaka_drill_invocations"] == 0


def test_cli_surge_sweep_validation_mutual_exclusivity_and_drift_disagreement(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rejects mutually exclusive/invalid sweep flags before I/O & reports winner/drift mismatch."""
    blk = BASE_BLOCK + 1570
    blk_hash = "0x" + f"{blk:064x}"
    bf = 200_000_000
    cl_probe = _make_cl_probe(
        block_number=blk, block_hash=blk_hash, base_fee_wei=bf, ekubo_liquidity=14_000 * WAD
    )
    ws_pools = _make_wsteth_pools(block_number=blk, block_hash=blk_hash, v4_liq=40_000 * WAD)
    whale_drill = _make_osaka_whale_drill()
    p_cl = tmp_path / "cl.json"
    p_ws = tmp_path / "ws.json"
    p_whale = tmp_path / "whale.json"
    p_cl.write_bytes(canonical_json(cl_probe))
    p_ws.write_bytes(canonical_json(ws_pools))
    p_whale.write_bytes(canonical_json(whale_drill))

    rpc_calls = 0

    def _forbid_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on refused CLI args")

    refused_argvs: list[tuple[str, list[str]]] = [
        (
            "mutually_exclusive_surge_eth",
            [
                "--surge-eth",
                "28",
                "--surge-sweep-eth",
                "16,28",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--sweep-output-json",
                str(tmp_path / "r1.json"),
            ],
        ),
        (
            "too_few_sizes",
            [
                "--surge-sweep-eth",
                "28",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--sweep-output-json",
                str(tmp_path / "r2.json"),
            ],
        ),
        (
            "too_many_sizes",
            [
                "--surge-sweep-eth",
                ",".join(str(i) for i in range(1, 18)),
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--sweep-output-json",
                str(tmp_path / "r3.json"),
            ],
        ),
        (
            "duplicate_sizes",
            [
                "--surge-sweep-eth",
                "16,16,28",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--sweep-output-json",
                str(tmp_path / "r4.json"),
            ],
        ),
        (
            "non_positive_size",
            [
                "--surge-sweep-eth",
                "0,16",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--sweep-output-json",
                str(tmp_path / "r5.json"),
            ],
        ),
        (
            "both_output_and_sweep_output",
            [
                "--surge-sweep-eth",
                "16,28",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--output-json",
                str(tmp_path / "r6a.json"),
                "--sweep-output-json",
                str(tmp_path / "r6b.json"),
            ],
        ),
        (
            "sweep_output_without_sweep",
            [
                "--live-sample-offsets",
                "0",
                "--sweep-output-json",
                str(tmp_path / "r7.json"),
            ],
        ),
        (
            "live_block_without_sweep",
            [
                "--live-block",
                "latest",
                "--output-json",
                str(tmp_path / "r8.json"),
            ],
        ),
        (
            "multi_offsets_in_sweep",
            [
                "--surge-sweep-eth",
                "16,28",
                "--live-sample-offsets",
                "10,0",
                "--osaka-whale-drill-json",
                str(p_whale),
                "--ledger-path",
                str(tmp_path / "l9.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "e9"),
                "--sweep-output-json",
                str(tmp_path / "r9.json"),
            ],
        ),
        (
            "live_osaka_verify_in_offline_sweep",
            [
                "--surge-sweep-eth",
                "16,28",
                "--cl-probe-json",
                str(p_cl),
                "--wsteth-pools-json",
                str(p_ws),
                "--live-osaka-verify-latest",
                "--sweep-output-json",
                str(tmp_path / "r10.json"),
            ],
        ),
    ]
    for label, argv in refused_argvs:
        rc = monitor_cli.main(argv, http_post=_forbid_http)
        assert rc == 2, f"expected rc=2 for {label}, got {rc}"
        capsys.readouterr()
    assert rpc_calls == 0

    # Winner disagreement cleanly records all_surges_winner_agreed=False & drift_threshold_exceeded.
    surges_wei = (16 * WAD, 56 * WAD)
    bundles = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=cl_probe,
            wsteth_pools=ws_pools,
            osaka_whale_drill=whale_drill,
            surge_deposit_eth_wei=s,
            allow_python_fallback=True,
        )
        for s in surges_wei
    ]
    bad_winner_drill = _build_matching_multi_surge_osaka_drill(
        block_number=blk,
        block_hash=blk_hash,
        exchange_rate_wad=RATE_REGIME_1,
        base_fee_wei=bf,
        surges_wei=surges_wei,
        bundles=bundles,
        override_winner_at_index=1,
    )
    rep_disagree = monitor_cli.build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=surges_wei,
        bundles_by_surge=bundles,
        osaka_drill=bad_winner_drill,
    )
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(rep_disagree) is True
    assert rep_disagree["crossover_summary"]["all_surges_winner_agreed"] is False
    assert rep_disagree["crossover_summary"]["all_surges_within_drift_threshold"] is True
    assert rep_disagree["crossover_summary"]["osaka_parity_status"] == PARITY_STATUS_EXCEEDED

    # Drift threshold exceeded with winner agreement -> all_surges_within_drift_threshold=False.
    high_drift_drill = _build_matching_multi_surge_osaka_drill(
        block_number=blk,
        block_hash=blk_hash,
        exchange_rate_wad=RATE_REGIME_1,
        base_fee_wei=bf,
        surges_wei=surges_wei,
        bundles=bundles,
        extra_drift_wei_at_index=(1, 10**16),  # 0.01 ETH drift (> 10 bps!)
    )
    rep_drift = monitor_cli.build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=surges_wei,
        bundles_by_surge=bundles,
        osaka_drill=high_drift_drill,
        max_anvil_parity_drift_bps=10,
    )
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(rep_drift) is True
    assert rep_drift["crossover_summary"]["all_surges_winner_agreed"] is True
    assert rep_drift["crossover_summary"]["all_surges_within_drift_threshold"] is False
    assert rep_drift["crossover_summary"]["osaka_parity_status"] == PARITY_STATUS_EXCEEDED

    # Insufficient RpcBudget quota on existing ledger fails closed (rc == 1, 0 RPCs).
    low_led = tmp_path / "low_quota.sqlite3"
    low_budget = RpcBudget(low_led, (BudgetPolicy(SOURCE_ALIAS, 8, 0),))
    low_budget.reserve(SOURCE_ALIAS, now_ms=1_700_000_000_000)
    rc_low = monitor_cli.main(
        [
            "--surge-sweep-eth",
            "16,28",
            "--live-block",
            str(blk),
            "--osaka-whale-drill-json",
            str(p_whale),
            "--ledger-path",
            str(low_led),
            "--evidence-dir",
            str(tmp_path / "ev_low"),
            "--max-requests",
            "8",
            "--min-interval-ms",
            "0",
            "--sweep-output-json",
            str(tmp_path / "out_low.json"),
        ],
        http_post=_forbid_http,
    )
    assert rc_low == 1
    assert rpc_calls == 0
    assert not (tmp_path / "out_low.json").exists()
    capsys.readouterr()


def test_crossover_sweep_report_fail_closed_tamper_matrix() -> None:
    """Fail-closed verifier rejects every resealed tamper across crossover sweep reports."""
    blk = BASE_BLOCK + 1590
    blk_hash = "0x" + f"{blk:064x}"
    bf = 200_000_000
    cl_probe = _make_cl_probe(
        block_number=blk, block_hash=blk_hash, base_fee_wei=bf, ekubo_liquidity=14_000 * WAD
    )
    ws_pools = _make_wsteth_pools(block_number=blk, block_hash=blk_hash, v4_liq=40_000 * WAD)
    whale_drill = _make_osaka_whale_drill()
    surges_wei = (16 * WAD, 28 * WAD, 56 * WAD)
    bundles = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=cl_probe,
            wsteth_pools=ws_pools,
            osaka_whale_drill=whale_drill,
            surge_deposit_eth_wei=s,
            allow_python_fallback=True,
            include_pbs_bundle_spec=True,
            concentrate_bribe_on_final_tx=True,
        )
        for s in surges_wei
    ]
    drill = _build_matching_multi_surge_osaka_drill(
        block_number=blk,
        block_hash=blk_hash,
        exchange_rate_wad=RATE_REGIME_1,
        base_fee_wei=bf,
        surges_wei=surges_wei,
        bundles=bundles,
    )
    clean = monitor_cli.build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=surges_wei,
        bundles_by_surge=bundles,
        osaka_drill=drill,
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
    )
    assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(clean) is True

    def _mut(fn: Any, *, reseal: bool = True) -> dict[str, Any]:
        doc = copy.deepcopy(clean)
        fn(doc)
        return _reseal_sweep_report(doc) if reseal else doc

    dual_idx = next(
        i
        for i, r in enumerate(clean["per_surge_results"])
        if r["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    )
    single_idx = next(
        i
        for i, r in enumerate(clean["per_surge_results"])
        if r["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    )

    tamper_cases: list[tuple[str, dict[str, Any]]] = [
        ("bad_report_sha256", _mut(lambda d: d.update({"report_sha256": "0" * 64}), reseal=False)),
        ("unlock_execution_eligible", _mut(lambda d: d.update({"execution_eligible": True}))),
        ("unlock_release_permitted", _mut(lambda d: d.update({"release_permitted": True}))),
        ("unlock_promotion_evaluated", _mut(lambda d: d.update({"promotion_evaluated": True}))),
        (
            "unlock_direct_5bps_gate",
            _mut(lambda d: d.update({"counts_toward_direct_5bps_gate": True})),
        ),
        ("nonzero_rpc_cost", _mut(lambda d: d.update({"rpc_cost_usd_micros": 1}))),
        ("float_injected", _mut(lambda d: d["parameters"].update({"bribe_share_bps": 9000.0}))),
        (
            "two_osaka_drill_invocations",
            _mut(lambda d: d["provenance"].update({"osaka_drill_invocations": 2})),
        ),
        (
            "offline_nonzero_rpcs",
            _mut(
                lambda d: d["provenance"].update(
                    {"capture_requests_used": 8, "total_rpc_requests_used": 8}
                )
            ),
        ),
        (
            "rpc_sum_mismatch",
            _mut(lambda d: d["provenance"].update({"total_rpc_requests_used": 1})),
        ),
        (
            "tampered_largest_single_tx",
            _mut(lambda d: d["crossover_summary"].update({"largest_single_tx_eth_wei": 20 * WAD})),
        ),
        (
            "tampered_smallest_dual_2tx",
            _mut(lambda d: d["crossover_summary"].update({"smallest_dual_2tx_eth_wei": 16 * WAD})),
        ),
        (
            "tampered_all_surges_winner_agreed",
            _mut(lambda d: d["crossover_summary"].update({"all_surges_winner_agreed": False})),
        ),
        (
            "tampered_all_surges_within_drift",
            _mut(
                lambda d: d["crossover_summary"].update(
                    {"all_surges_within_drift_threshold": False}
                )
            ),
        ),
        (
            "tampered_row_abs_diff_wei",
            _mut(
                lambda d: d["per_surge_results"][dual_idx]["osaka_parity"].update(
                    {"abs_diff_wei": 123}
                )
            ),
        ),
        (
            "tampered_row_winner_agreement",
            _mut(
                lambda d: d["per_surge_results"][dual_idx]["osaka_parity"].update(
                    {"winner_agreement": False}
                )
            ),
        ),
        (
            "tampered_row_bribe_conservation",
            _mut(
                lambda d: d["per_surge_results"][dual_idx].update(
                    {
                        "tx1_bribe_wei": d["per_surge_results"][dual_idx]["tx1_bribe_wei"] + 1,
                    }
                )
            ),
        ),
        (
            "tampered_row_bribe_conc_headroom",
            _mut(
                lambda d: d["per_surge_results"][dual_idx]["bribe_concentration_policy"].update(
                    {
                        "tx2_max_bribe_headroom_wei": d["per_surge_results"][dual_idx][
                            "bribe_concentration_policy"
                        ]["tx2_max_bribe_headroom_wei"]
                        + 1
                    }
                )
            ),
        ),
        (
            "omitted_conc_policy_on_2tx_when_true",
            _mut(
                lambda d: d["per_surge_results"][dual_idx].update(
                    {"bribe_concentration_policy": None}
                )
            ),
        ),
        (
            "injected_conc_policy_on_1tx",
            _mut(
                lambda d: d["per_surge_results"][single_idx].update(
                    {
                        "bribe_concentration_policy": copy.deepcopy(
                            d["per_surge_results"][dual_idx]["bribe_concentration_policy"]
                        )
                    }
                )
            ),
        ),
        (
            "omitted_pbs_sha_on_2tx_when_true",
            _mut(
                lambda d: d["per_surge_results"][dual_idx].update({"pbs_bundle_spec_sha256": None})
            ),
        ),
        (
            "injected_pbs_sha_on_1tx",
            _mut(
                lambda d: d["per_surge_results"][single_idx].update(
                    {"pbs_bundle_spec_sha256": "a" * 64}
                )
            ),
        ),
    ]
    for name, mutated in tamper_cases:
        assert monitor_cli.verify_dual_deep_2tx_crossover_sweep_report(mutated) is False, (
            f"crossover sweep tamper case {name!r} unexpectedly passed verification"
        )
