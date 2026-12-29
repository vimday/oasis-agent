import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from oasis_agent.intelligence.eqn_client import EqnClient
from oasis_agent.intents.uniswapx_client import UniswapXOrderbookClient
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.server.app import create_app
from oasis_agent.server.config import load_server_config
from scripts.run_opportunity_radar import main as radar_main
from scripts.run_opportunity_radar import run_radar

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_opportunity_radar_synthetic_end_to_end_and_console_api(tmp_path: Path) -> None:
    out_dir = tmp_path / "radar-synth"
    now_ms = 1_795_000_000_000
    exit_code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "10",
        ]
    )
    assert exit_code == 0

    report_bytes = (out_dir / "radar_report.json").read_bytes()
    manifest_bytes = (out_dir / "evidence_manifest.json").read_bytes()
    report = json.loads(report_bytes)
    manifest = json.loads(manifest_bytes)

    assert report["schema_version"] == "oasis-opportunity-radar-v2"
    assert report["execution_eligible"] is False
    assert manifest["execution_eligible"] is False
    assert manifest["radar_report_sha256"] == sha256_hex(report_bytes)

    rust_sec = report["rust_fastpath_and_atomic_executor"]
    assert rust_sec["cycles_evaluated"] == 6
    assert rust_sec["candidates_found"] >= 1
    assert int(rust_sec["top_candidate"]["net_profit"]) > 0
    assert rust_sec["differential"]["bit_exact"] is True
    assert rust_sec["differential"]["mismatches"] == 0
    assert rust_sec["atomic_executor_bundle"]["calldata_bytes"] > 4
    assert rust_sec["atomic_executor_bundle"]["revert_budget_status"] == "active"

    evm_liq_sec = report["evm_log_state_sync_and_liquidation"]
    assert evm_liq_sec["sync_events_applied"] == 2
    assert evm_liq_sec["reorg_detected"] is True
    assert evm_liq_sec["rollback_restored_head"] is True
    assert evm_liq_sec["liquidation_candidates_found"] >= 1
    assert evm_liq_sec["top_liquidation"]["net_profit_debt_raw"] > 0
    assert evm_liq_sec["execution_eligible"] is False

    base_time_sec = report["base_time_predeploy_verification"]
    assert base_time_sec["status"] == "synthetic_verified"
    assert base_time_sec["header_matches_predeploy"] is True
    assert base_time_sec["requests_used"] == 3
    assert base_time_sec["execution_eligible"] is False

    eqn_sec = report["eqn_intelligence_and_launchpad_gate"]
    assert eqn_sec["eqn_news"]["status"] == "synthetic_replay"
    assert eqn_sec["eqn_news"]["catalog_channels"] == 14
    assert eqn_sec["eqn_news"]["risk_freeze_count"] == 1
    assert eqn_sec["eqn_news"]["frozen_symbols"] == ["BAD"]
    assert len(eqn_sec["eqn_news"]["nominated_verified_addresses"]) == 1
    assert len(eqn_sec["eqn_news"]["top_items"]) == 2
    assert eqn_sec["launchpad_safety_gate"]["all_expected_statuses_ok"] is True
    assert eqn_sec["launchpad_safety_gate"]["spot_agent_gate_drill"]["parity_ok"] is True

    intent_sec = report["uniswapx_dutch_v3_intent_shadow"]
    assert intent_sec["deprecated_priority_reactor_rejected"] is True
    assert intent_sec["approved"] is True
    assert intent_sec["worst_case_net_usd_micros"] > 0
    assert intent_sec["live_orderbook_poll"]["status"] == "synthetic_skip"
    assert intent_sec["execution_eligible"] is False

    cross_sec = report["aleph_cross_venue_and_saga"]
    assert cross_sec["aleph_shm_v12"]["cross_language_match"] is True
    assert cross_sec["cex_dex_lead_lag"]["approved"] is True
    assert cross_sec["funding_basis"]["approved"] is True
    assert cross_sec["hedge_group_saga"]["ack_generated_hedge"] is False
    assert cross_sec["hedge_group_saga"]["first_fill_generated_hedge"] is True
    assert cross_sec["hedge_group_saga"]["duplicate_fill_was_noop"] is True
    assert cross_sec["hedge_group_saga"]["halted_cleanly"] is True

    port_sec = report["stage7_portfolio_allocator"]
    assert port_sec["execution_eligible"] is False
    assert port_sec["segregated_reserves_usd_micros"] == 150_000_000
    assert port_sec["deployable_budget_usd_micros"] == 350_000_000
    decisions = {d["strategy_id"]: d for d in port_sec["decisions"]}
    assert decisions["base_launchpad_unvetted_legacy"]["action"] == "scale_to_zero"
    assert decisions["base_launchpad_unvetted_legacy"]["target_usd_micros"] == 0

    # End-to-end compatibility check against the FastAPI /api/v1/radar/* read model
    cfg_path = tmp_path / "server.toml"
    ops_db = tmp_path / "ops.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 7
        assert r_sum.json()["portfolio_available"] is True

        r_cat = client.get("/api/v1/radar/catalysts", params={"actionable_only": "true"})
        assert r_cat.status_code == 200
        assert len(r_cat.json()["items"]) == 1
        assert r_cat.json()["items"][0]["id"] == "radar-synth-oi-1"

        r_eng = client.get("/api/v1/radar/engines")
        assert r_eng.status_code == 200
        assert "base_time_predeploy_verification" in r_eng.json()["engines"]

        r_port = client.get("/api/v1/radar/portfolio")
        assert r_port.status_code == 200
        assert r_port.json()["available"] is True
        assert r_port.json()["portfolio"]["report_sha256"] == port_sec["report_sha256"]

    # Exclusive file guard: rerunning into same out_dir refuses overwrite
    rerun_code = radar_main(["--mode", "synthetic", "--out", str(out_dir), "--now-ms", str(now_ms)])
    assert rerun_code == 2


def test_opportunity_radar_public_shadow_handles_mock_upstreams_and_unreachable_ssh(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    def _eqn_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    def _ux_transport(_url: str, _timeout: float) -> bytes:
        return b'{"orders": []}'

    def _rpc_fail(_url: str, _body: bytes, _timeout: float) -> bytes:
        raise OSError("rpc unreachable in unit test")

    with EqnClient(
        max_requests=1,
        timeout_s=2.0,
        transport=httpx.MockTransport(_eqn_handler),
    ) as client:
        ux_client = UniswapXOrderbookClient(max_requests=1, transport=_ux_transport)
        out_dir = tmp_path / "radar-shadow-degraded"
        manifest = run_radar(
            mode="public-shadow",
            out_dir=out_dir,
            ssh_host="nonexistent-aleph-alias-for-test",
            now_ms=now_ms,
            bench_iters=5,
            eqn_client=client,
            base_time_transport=_rpc_fail,
            uniswapx_client=ux_client,
        )

    assert manifest["execution_eligible"] is False
    report = json.loads((out_dir / "radar_report.json").read_text())
    assert report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]["status"] == "error"
    assert report["base_time_predeploy_verification"]["status"] == "error"
    assert report["uniswapx_dutch_v3_intent_shadow"]["live_orderbook_poll"]["status"] == "ok"
    assert report["uniswapx_dutch_v3_intent_shadow"]["live_orderbook_poll"]["order_count"] == 0
    assert report["aleph_cross_venue_and_saga"]["remote_lakehouse_probe"]["probed"] is True
    assert report["aleph_cross_venue_and_saga"]["remote_lakehouse_probe"]["reachable"] is False


def test_opportunity_radar_cli_subprocess(tmp_path: Path) -> None:
    out_dir = tmp_path / "cli-out"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.run_opportunity_radar",
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "execution_eligible=false" in proc.stdout
    assert (out_dir / "radar_report.json").is_file()


def _seal_report(body: dict[str, Any]) -> bytes:
    sealed = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    return canonical_json(sealed) + b"\n"


def _sample_minipool_oracle_body() -> dict[str, Any]:
    return {
        "schema": "oasis.reth-minipool-oracle-backtest.v1",
        "chain_id": 1,
        "shadow_report_sha256": sha256_hex(b"shadow-minipool"),
        "shadow_file_sha256": sha256_hex(b"shadow-minipool-file"),
        "session_status": "complete",
        "blocks_observed": 120,
        "blocks_with_withdrawals": 118,
        "total_parent_withdrawals": 1_820,
        "share_source": "onchain_multicall_verified",
        "share_source_counts": {"onchain_multicall_verified": 14},
        "strictly_causal_onchain_verified": True,
        "evaluation": {
            "scope": "parent_block_minipool_withdrawal_burn_quantity_oracle",
            "transactions": 14,
            "compared_parent_transactions": 14,
            "missing_parent_transactions": 0,
            "shared_balance_transactions": 0,
            "floor": {"observations": 14, "exact_hits": 11},
            "any_candidate": {"observations": 14, "exact_hits": 13},
            "natural_32": {"observations": 14, "exact_hits": 2},
            "comparison_vs_static": {
                "oracle_floor_exact_hits": 11,
                "oracle_any_candidate_exact_hits": 13,
                "natural_32_exact_hits": 2,
            },
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "requests_used": 0,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wsteth_forward_body(*, include_natural_v4: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": "oasis.reth-wsteth-forward-replay.v1",
        "chain_id": 1,
        "requests_used": 0,
        "expected_plan_sha256": sha256_hex(b"wsteth-plan"),
        "plan_pin_matched": True,
        "blocks_verified": 60,
        "parent_child_pairs": 59,
        "timely_publication_confirmed_pairs": 58,
        "late_quote_pairs": 0,
        "publication_unconfirmed_pairs": 1,
        "two_hop_validation": {
            "threshold_bps": 5,
            "total_two_hop_fills": 2,
            "timely_two_hop_fills": 2,
            "parent_predicted_exact_hits": {
                "count": 1,
                "counts_toward_two_hop_threshold": True,
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            },
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if include_natural_v4:
        body["natural_v4_swap_validation"] = {
            "threshold_bps": 5,
            "total_natural_buys": 3,
            "timely_paired_buys": 3,
            "median_leg2_error_bps": {"numerator": "0", "denominator": "1"},
            "max_leg2_error_bps": {"numerator": "2", "denominator": "1"},
            "by_pool": {
                "0x" + "5a" * 32: {
                    "total_natural_buys": 1,
                    "timely_paired_buys": 1,
                    "median_leg2_error_bps": {"numerator": "0", "denominator": "1"},
                    "max_leg2_error_bps": {"numerator": "0", "denominator": "1"},
                    "counts_toward_direct_5bps_gate": False,
                    "counts_toward_two_hop_threshold": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                },
                "0x" + "f2" * 32: {
                    "total_natural_buys": 2,
                    "timely_paired_buys": 2,
                    "median_leg2_error_bps": {"numerator": "1", "denominator": "1"},
                    "max_leg2_error_bps": {"numerator": "2", "denominator": "1"},
                    "counts_toward_direct_5bps_gate": False,
                    "counts_toward_two_hop_threshold": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                },
            },
            "counts_toward_direct_5bps_gate": False,
            "counts_toward_two_hop_threshold": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
    return body


def test_opportunity_radar_ingests_minipool_oracle_and_wsteth_forward_reports(
    tmp_path: Path,
) -> None:
    minipool_body = _sample_minipool_oracle_body()
    wsteth_body = _sample_wsteth_forward_body(include_natural_v4=True)
    minipool_path = tmp_path / "minipool_oracle.json"
    wsteth_path = tmp_path / "wsteth_forward.json"
    minipool_path.write_bytes(_seal_report(minipool_body))
    wsteth_path.write_bytes(_seal_report(wsteth_body))

    expected_minipool_sha = sha256_hex(canonical_json(minipool_body))
    expected_wsteth_sha = sha256_hex(canonical_json(wsteth_body))

    out_dir = tmp_path / "radar-wave28"
    now_ms = 1_795_000_000_000
    exit_code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-minipool-oracle-json",
            str(minipool_path),
            "--reth-wsteth-forward-json",
            str(wsteth_path),
        ]
    )
    assert exit_code == 0

    report = json.loads((out_dir / "radar_report.json").read_bytes())
    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_minipool_oracle_sha256"] == expected_minipool_sha
    assert manifest["reth_wsteth_forward_sha256"] == expected_wsteth_sha
    assert report["execution_eligible"] is False

    mp = report["reth_minipool_oracle"]
    assert mp["available"] is True
    assert mp["schema"] == "oasis.reth-minipool-oracle-backtest.v1"
    assert mp["report_sha256"] == expected_minipool_sha
    assert mp["share_source"] == "onchain_multicall_verified"
    assert mp["strictly_causal_onchain_verified"] is True
    assert mp["transactions"] == 14
    assert mp["floor_exact_hits"] == 11
    assert mp["any_candidate_exact_hits"] == 13
    assert mp["natural_32_exact_hits"] == 2
    assert mp["counts_toward_direct_5bps_gate"] is False
    assert mp["execution_eligible"] is False
    assert mp["release_permitted"] is False
    assert mp["promotion_evaluated"] is False

    wf = report["reth_wsteth_forward"]
    assert wf["available"] is True
    assert wf["schema"] == "oasis.reth-wsteth-forward-replay.v1"
    assert wf["report_sha256"] == expected_wsteth_sha
    assert wf["blocks_verified"] == 60
    assert wf["timely_publication_confirmed_pairs"] == 58
    assert wf["total_two_hop_fills"] == 2
    assert wf["parent_predicted_exact_hits"] == 1
    assert wf["counts_toward_direct_5bps_gate"] is False
    assert wf["execution_eligible"] is False
    assert wf["release_permitted"] is False
    assert wf["promotion_evaluated"] is False

    nat = wf["natural_v4_swap_validation"]
    assert nat is not None
    assert nat["total_natural_buys"] == 3
    assert nat["timely_paired_buys"] == 3
    assert nat["median_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert nat["max_leg2_error_bps"] == {"numerator": "2", "denominator": "1"}
    assert nat["counts_toward_direct_5bps_gate"] is False
    assert nat["counts_toward_two_hop_threshold"] is False
    assert nat["execution_eligible"] is False
    assert nat["release_permitted"] is False
    assert nat["promotion_evaluated"] is False

    # Verify full compatibility with FastAPI /api/v1/radar/* read model without legacy flags.
    cfg_path = tmp_path / "server.toml"
    ops_db = tmp_path / "ops.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 9
        assert "reth_minipool_oracle" in r_sum.json()["engine_names"]
        assert "reth_wsteth_forward" in r_sum.json()["engine_names"]

        r_mp = client.get("/api/v1/radar/engines", params={"name": "reth_minipool_oracle"})
        assert r_mp.status_code == 200
        assert r_mp.json()["engines"]["reth_minipool_oracle"]["floor_exact_hits"] == 11

        r_wf = client.get("/api/v1/radar/engines", params={"name": "reth_wsteth_forward"})
        assert r_wf.status_code == 200
        assert (
            r_wf.json()["engines"]["reth_wsteth_forward"]["natural_v4_swap_validation"][
                "timely_paired_buys"
            ]
            == 3
        )

        r_reth = client.get("/api/v1/radar/reth-burn")
        assert r_reth.status_code == 200
        assert r_reth.json()["available"] is False

    # Verify wstETH forward without natural_v4_swap_validation ingests cleanly with None.
    wsteth_plain_body = _sample_wsteth_forward_body(include_natural_v4=False)
    wsteth_plain_path = tmp_path / "wsteth_plain.json"
    wsteth_plain_path.write_bytes(_seal_report(wsteth_plain_body))
    out_plain = tmp_path / "radar-wave27-plain"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_plain),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-wsteth-forward-json",
                str(wsteth_plain_path),
            ]
        )
        == 0
    )
    plain_report = json.loads((out_plain / "radar_report.json").read_bytes())
    assert "reth_minipool_oracle" not in plain_report
    assert plain_report["reth_wsteth_forward"]["natural_v4_swap_validation"] is None


@pytest.mark.parametrize(
    "tamper_case",
    [
        "minipool_tampered_sha256",
        "wsteth_tampered_sha256",
        "minipool_wrong_schema",
        "wsteth_wrong_schema",
        "minipool_execution_eligible_true",
        "wsteth_release_permitted_true",
        "minipool_direct_gate_true",
        "wsteth_direct_gate_true",
        "wsteth_natural_two_hop_threshold_true",
        "wsteth_promotion_evaluated_true",
        "minipool_symlink",
        "wsteth_float_literal",
    ],
)
def test_opportunity_radar_refuses_tampered_wrong_schema_or_authorizing_wave27_28_reports(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    mp_body = copy.deepcopy(_sample_minipool_oracle_body())
    wf_body = copy.deepcopy(_sample_wsteth_forward_body(include_natural_v4=True))
    mp_path = tmp_path / f"mp_{tamper_case}.json"
    wf_path = tmp_path / f"wf_{tamper_case}.json"
    mp_path.write_bytes(_seal_report(mp_body))
    wf_path.write_bytes(_seal_report(wf_body))

    if tamper_case == "minipool_tampered_sha256":
        raw = json.loads(mp_path.read_bytes())
        raw["evaluation"]["transactions"] = 999
        mp_path.write_bytes(canonical_json(raw))
    elif tamper_case == "wsteth_tampered_sha256":
        raw = json.loads(wf_path.read_bytes())
        raw["blocks_verified"] = 999
        wf_path.write_bytes(canonical_json(raw))
    elif tamper_case == "minipool_wrong_schema":
        mp_body["schema"] = "oasis.reth-wrong.v1"
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_wrong_schema":
        wf_body["schema"] = "oasis.reth-wrong.v1"
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_execution_eligible_true":
        mp_body["execution_eligible"] = True
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_release_permitted_true":
        wf_body["release_permitted"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_direct_gate_true":
        mp_body["counts_toward_direct_5bps_gate"] = True
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_direct_gate_true":
        wf_body["counts_toward_direct_5bps_gate"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "wsteth_natural_two_hop_threshold_true":
        wf_body["natural_v4_swap_validation"]["counts_toward_two_hop_threshold"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "wsteth_promotion_evaluated_true":
        wf_body["promotion_evaluated"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_symlink":
        real = tmp_path / f"mp_real_{tamper_case}.json"
        mp_path.replace(real)
        mp_path.symlink_to(real)
    elif tamper_case == "wsteth_float_literal":
        wf_path.write_bytes(
            b'{"schema":"oasis.reth-wsteth-forward-replay.v1",'
            b'"execution_eligible":false,"release_permitted":false,"x":1.5}'
        )

    out_dir = tmp_path / f"refused-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-minipool-oracle-json",
            str(mp_path),
            "--reth-wsteth-forward-json",
            str(wf_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()
