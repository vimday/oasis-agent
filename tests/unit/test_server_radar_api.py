"""Tests for the read-only opportunity radar API (/api/v1/radar/*)."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.errors import ConfigurationError
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.server.config import load_server_config
from oasis_agent.server.console_contract import CONSOLE_VIEWS
from oasis_agent.server.routers_radar import _RADAR_JSON_LIMIT
from scripts import run_opportunity_radar as radar_cli

from .server_helpers import make_server_config
from .test_server_api import client_for

RADAR_ROUTES = (
    "/api/v1/radar/summary",
    "/api/v1/radar/catalysts",
    "/api/v1/radar/engines",
    "/api/v1/radar/portfolio",
    "/api/v1/radar/capacity",
    "/api/v1/radar/reth-burn",
)
NOW_MS = 1_795_000_000_000


def _v1_report(*, now_ms: int = NOW_MS) -> dict[str, Any]:
    """Build a Wave 2 v1-shaped opportunity radar report without top_items or Stage 7."""
    return {
        "schema_version": "oasis-opportunity-radar-v1",
        "mode": "synthetic",
        "observed_at_ms": now_ms,
        "execution_eligible": False,
        "rust_fastpath_and_atomic_executor": {
            "cycles_evaluated": 6,
            "candidates_found": 1,
            "differential": {"bit_exact": True, "mismatches": 0},
        },
        "eqn_intelligence_and_launchpad_gate": {
            "eqn_news": {
                "status": "synthetic_replay",
                "error": None,
                "catalog_channels": 14,
                "channel": "all",
                "raw_sha256": sha256_hex(b"eqn-raw-v1"),
                "item_count": 2,
                "counts_by_kind": {
                    "oi_funding_crowding": 1,
                    "protocol_incident_freeze": 1,
                },
                "risk_freeze_count": 1,
                "nominated_verified_addresses": ["0x" + "11" * 20],
                "frozen_symbols": ["BAD"],
                "unmapped_symbols": [],
            },
            "launchpad_safety_gate": {
                "defer_case": {"status": "defer_until_decay", "earliest_safe_entry_ms": now_ms + 8},
                "approved_case": {"status": "approved", "effective_buy_tax_bps": 120},
                "soft_rug_case": {"status": "rejected", "reasons": ["creator_prior_rug"]},
                "all_expected_statuses_ok": True,
            },
        },
        "uniswapx_dutch_v3_intent_shadow": {
            "approved": True,
            "net_edge_bps": 86,
            "execution_eligible": False,
        },
        "aleph_cross_venue_and_saga": {
            "aleph_shm_v12": {"cross_language_match": True},
            "hedge_group_saga": {"halted_cleanly": True},
        },
    }


def _v2_report(*, now_ms: int = NOW_MS) -> dict[str, Any]:
    """Build a Wave 4 v2-shaped radar report with top_items and Stage 7 portfolio allocator."""
    report = _v1_report(now_ms=now_ms)
    report["schema_version"] = "oasis-opportunity-radar-v2"
    news = report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]
    items = [
        {
            "id": "cat-1",
            "symbols": ["ETH"],
            "kind": "oi_funding_crowding",
            "risk_freeze": False,
            "actionable": True,
            "confidence_bps": 9500,
        },
        {
            "id": "cat-2",
            "symbols": ["BAD"],
            "kind": "protocol_incident_freeze",
            "risk_freeze": True,
            "actionable": False,
            "confidence_bps": 8500,
        },
        {
            "id": "cat-3",
            "symbols": ["AERO"],
            "kind": "tier1_listing",
            "risk_freeze": False,
            "actionable": True,
            "confidence_bps": 7800,
        },
        {
            "id": "cat-4",
            "symbols": ["VIRTUAL"],
            "kind": "fast_price_shock",
            "risk_freeze": False,
            "actionable": False,
            "confidence_bps": 5000,
        },
    ]
    news["top_items"] = items
    news["item_count"] = len(items)
    news["counts_by_kind"] = dict(Counter(item["kind"] for item in items))
    news["risk_freeze_count"] = sum(item["risk_freeze"] is True for item in items)
    report["evm_log_state_sync_and_liquidation"] = {
        "chain_id": 8453,
        "synced_pools": 12,
        "liquidation_candidates": 1,
    }
    report["base_time_predeploy_verification"] = {
        "chain_id": 8453,
        "block_timestamp_verified": True,
    }
    report["stage7_portfolio_allocator"] = {
        "execution_eligible": False,
        "total_capital_usd_micros": 500_000_000,
        "allocated_usd_micros": 125_000_000,
        "selected_sleeve_count": 2,
    }
    return report


def _write_radar_bundle(
    run_dir: Path,
    report: dict[str, Any],
    *,
    manifest_overrides: dict[str, Any] | None = None,
) -> tuple[Path, str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    report_bytes = canonical_json(report) + b"\n"
    digest = sha256_hex(report_bytes)
    (run_dir / "radar_report.json").write_bytes(report_bytes)
    manifest: dict[str, Any] = {
        "schema_version": "oasis-opportunity-radar-manifest-v1",
        "mode": report.get("mode", "synthetic"),
        "observed_at_ms": report.get("observed_at_ms", NOW_MS),
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "aleph_shm_probe_sha256": sha256_hex(b"aleph-shm-probe"),
        "eqn_raw_sha256": sha256_hex(b"eqn-raw"),
    }
    if manifest_overrides is not None:
        manifest.update(manifest_overrides)
    (run_dir / "evidence_manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    return run_dir, digest


def _radar_client(tmp_path: Path, radar_run: Path | None) -> Any:
    root = tmp_path / "server"
    root.mkdir(exist_ok=True)
    config = make_server_config(root)
    object.__setattr__(config, "databases", replace(config.databases, radar_run=radar_run))
    return client_for(root, config=config)


def test_server_config_parses_radar_run_strictly_without_startup_existence_check(
    tmp_path: Path,
) -> None:
    empty_cfg = tmp_path / "empty.toml"
    empty_cfg.write_text("", encoding="utf-8")
    assert load_server_config(empty_cfg).databases.radar_run is None

    configured_cfg = tmp_path / "radar.toml"
    configured_cfg.write_text(
        '[databases]\nradar_run = "data/radar/nonexistent-at-startup"\n',
        encoding="utf-8",
    )
    parsed = load_server_config(configured_cfg)
    assert parsed.databases.radar_run == Path("data/radar/nonexistent-at-startup")

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[databases]\nradar_run = ""\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"databases\.radar_run"):
        load_server_config(bad_cfg)


def test_unconfigured_radar_run_returns_404_and_rejects_mutations(tmp_path: Path) -> None:
    with _radar_client(tmp_path, None) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 404
            assert resp.json()["detail"] == "opportunity radar run not configured"
            assert client.post(route).status_code == 405


def test_v1_bundle_serves_all_radar_endpoints_and_etag_304(tmp_path: Path) -> None:
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-v1", _v1_report())
    with _radar_client(tmp_path, run_dir) as client:
        summary_resp = client.get("/api/v1/radar/summary")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()
        assert summary["schema_version"] == "oasis-opportunity-radar-v1"
        assert summary["mode"] == "synthetic"
        assert summary["observed_at_ms"] == NOW_MS
        assert summary["radar_report_sha256"] == digest
        assert summary["execution_eligible"] is False
        assert summary["engine_count"] == 4
        assert summary["engine_names"] == [
            "aleph_cross_venue_and_saga",
            "eqn_intelligence_and_launchpad_gate",
            "rust_fastpath_and_atomic_executor",
            "uniswapx_dutch_v3_intent_shadow",
        ]
        assert summary["eqn_news_summary"]["item_count"] == 2
        assert summary["portfolio_available"] is False

        # ETag conditional GET -> 304
        etag = summary_resp.headers["etag"]
        assert etag.startswith('"')
        cached = client.get("/api/v1/radar/summary", headers={"If-None-Match": etag})
        assert cached.status_code == 304
        assert cached.content == b""

        catalysts = client.get("/api/v1/radar/catalysts").json()
        assert catalysts["execution_eligible"] is False
        assert catalysts["radar_report_sha256"] == digest
        assert catalysts["status"] == "synthetic_replay"
        assert catalysts["item_count"] == 2
        assert catalysts["risk_freeze_count"] == 1
        assert catalysts["items"] == []
        assert catalysts["launchpad_safety_gate"]["all_expected_statuses_ok"] is True

        engines_all = client.get("/api/v1/radar/engines").json()
        assert engines_all["execution_eligible"] is False
        assert engines_all["radar_report_sha256"] == digest
        assert engines_all["schema_version"] == "oasis-opportunity-radar-v1"
        assert set(engines_all["engines"]) == set(summary["engine_names"])

        engine_one = client.get(
            "/api/v1/radar/engines",
            params={"name": "uniswapx_dutch_v3_intent_shadow"},
        ).json()
        assert list(engine_one["engines"]) == ["uniswapx_dutch_v3_intent_shadow"]
        assert engine_one["engines"]["uniswapx_dutch_v3_intent_shadow"]["net_edge_bps"] == 86

        missing_engine = client.get("/api/v1/radar/engines", params={"name": "no_such_engine"})
        assert missing_engine.status_code == 404
        assert missing_engine.json()["detail"] == "radar engine not found"

        portfolio_resp = client.get("/api/v1/radar/portfolio")
        assert portfolio_resp.status_code == 200
        assert portfolio_resp.json() == {
            "available": False,
            "execution_eligible": False,
            "radar_report_sha256": digest,
            "portfolio": None,
        }

        capacity_resp = client.get("/api/v1/radar/capacity")
        assert capacity_resp.status_code == 200
        capacity_body = capacity_resp.json()
        assert capacity_body["radar_report_sha256"] == digest
        assert capacity_body["execution_eligible"] is False
        assert capacity_body["release_permitted"] is False
        assert capacity_body["integrity"] == {
            "status": "verified",
            "manifest_verified": True,
            "radar_report_sha256": digest,
        }
        assert capacity_body["freshness"]["status"] == "verified_snapshot"
        assert capacity_body["freshness"]["observed_at_ms"] == NOW_MS
        assert capacity_body["capital_policy"]["available"] is False
        assert capacity_body["capital_policy"]["total_capital_usd_micros"] is None
        assert capacity_body["headroom"]["available"] is False
        assert capacity_body["headroom"]["can_deploy"] is False
        assert capacity_body["headroom"]["blocked_reason"] == "headroom_unavailable"
        assert capacity_body["oos_telemetry"]["available"] is False
        assert capacity_body["oos_telemetry"]["oos_trades_count"] is None
        assert capacity_body["pair_capacities"] == {
            "available": False,
            "pair_count": 0,
            "items": [],
        }
        cap_etag = capacity_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/capacity", headers={"If-None-Match": cap_etag}).status_code
            == 304
        )

        reth_resp = client.get("/api/v1/radar/reth-burn")
        assert reth_resp.status_code == 200
        reth_body = reth_resp.json()
        assert reth_body == {
            "available": False,
            "schema_version": "oasis-opportunity-radar-v1",
            "mode": "synthetic",
            "observed_at_ms": NOW_MS,
            "radar_report_sha256": digest,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "campaign": {
                "available": False,
                "dashboard_sha256": None,
                "from_block": None,
                "to_block": None,
                "block_span": None,
                "input_slices": None,
                "burns": None,
                "receipts": None,
                "requests_used": None,
                "phase1_gates_passed": None,
                "phase1_gates_total": None,
                "gates": {},
                "promotion_evaluated": False,
            },
            "direct_quote_validation": {
                "available": False,
                "report_sha256": None,
                "status": None,
                "plan_pin_matched": None,
                "level_matches": None,
                "curve_pairs": None,
                "paired_transactions": None,
                "known_direct_transactions": None,
                "paired_share_of_known_direct_bps": None,
                "pooled_median_abs_error_bps": None,
                "fixed_size_blockers": [],
            },
            "split_routing": {
                "available": False,
                "report_sha256": None,
                "burns_evaluated": None,
                "multitick_feasible": None,
                "single_tick_feasible": None,
                "mega_burns_rescued": None,
                "split_wins_count": None,
                "tri_split_3leg_gas": None,
                "savings_vs_best_single_wei": None,
                "rust_parity_mismatches": None,
            },
        }
        reth_etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": reth_etag}).status_code
            == 304
        )


def test_v2_bundle_filters_catalysts_and_serves_stage7_portfolio(tmp_path: Path) -> None:
    report = _v2_report()
    # Non-bool truthy values must not pass the strict actionable filter.
    report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]["top_items"][-1]["actionable"] = "yes"
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-v2", report)
    with _radar_client(tmp_path, run_dir) as client:
        summary = client.get("/api/v1/radar/summary").json()
        assert summary["schema_version"] == "oasis-opportunity-radar-v2"
        assert summary["engine_count"] == 7
        assert summary["portfolio_available"] is True
        assert summary["execution_eligible"] is False

        all_items = client.get("/api/v1/radar/catalysts").json()
        assert all_items["item_count"] == all_items["matching_count"] == 4
        assert sum(all_items["counts_by_kind"].values()) == 4
        assert [item["id"] for item in all_items["items"]] == ["cat-1", "cat-2", "cat-3", "cat-4"]

        actionable = client.get(
            "/api/v1/radar/catalysts",
            params={"actionable_only": True},
        ).json()["items"]
        assert [item["id"] for item in actionable] == ["cat-1", "cat-3"]

        bounded = client.get(
            "/api/v1/radar/catalysts",
            params={"actionable_only": True, "limit": 1},
        ).json()
        assert [item["id"] for item in bounded["items"]] == ["cat-1"]
        assert bounded["item_count"] == 4
        assert bounded["matching_count"] == 2
        assert bounded["truncated"] is True

        assert client.get("/api/v1/radar/catalysts", params={"limit": 0}).status_code == 422
        assert client.get("/api/v1/radar/catalysts", params={"limit": 201}).status_code == 422

        portfolio = client.get("/api/v1/radar/portfolio").json()
        assert portfolio["available"] is True
        assert portfolio["execution_eligible"] is False
        assert portfolio["radar_report_sha256"] == digest
        assert portfolio["portfolio"]["selected_sleeve_count"] == 2
        assert portfolio["portfolio"]["allocated_usd_micros"] == 125_000_000

        reth_legacy_v2 = client.get("/api/v1/radar/reth-burn").json()
        assert reth_legacy_v2["available"] is False
        assert reth_legacy_v2["execution_eligible"] is False
        assert reth_legacy_v2["release_permitted"] is False
        assert reth_legacy_v2["radar_report_sha256"] == digest
        assert reth_legacy_v2["campaign"]["available"] is False
        assert reth_legacy_v2["campaign"]["burns"] is None
        assert reth_legacy_v2["direct_quote_validation"]["available"] is False
        assert reth_legacy_v2["direct_quote_validation"]["level_matches"] is None
        assert reth_legacy_v2["split_routing"]["available"] is False
        assert reth_legacy_v2["split_routing"]["burns_evaluated"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        {"item_count": 2, "counts_by_kind": {"oi_funding_crowding": 1, "tier1_listing": 1}},
        {"counts_by_kind": {"oi_funding_crowding": 4}},
        {"counts_by_kind": {"oi_funding_crowding": 1}},
        {"risk_freeze_count": 0},
        {"risk_freeze_count": 2},
    ],
)
def test_radar_rejects_conflicting_counts_before_filtering(tmp_path: Path, mutation: dict) -> None:
    report = _v2_report()
    report["eqn_intelligence_and_launchpad_gate"]["eqn_news"].update(mutation)
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        for path in (*RADAR_ROUTES, "/api/v1/radar/catalysts?limit=1&actionable_only=true"):
            assert client.get(path).status_code == 503


def _damage_missing_dir(run_dir: Path) -> None:
    for item in run_dir.iterdir():
        item.unlink()
    run_dir.rmdir()


def _damage_unlink(name: str) -> Any:
    return lambda run_dir: (run_dir / name).unlink()


def _damage_symlink(name: str) -> Any:
    def _apply(run_dir: Path) -> None:
        target = run_dir / f"{name}.real"
        (run_dir / name).replace(target)
        (run_dir / name).symlink_to(target)

    return _apply


def _damage_directory(name: str) -> Any:
    def _apply(run_dir: Path) -> None:
        (run_dir / name).unlink()
        (run_dir / name).mkdir()

    return _apply


def _damage_write_bytes(name: str, payload: bytes) -> Any:
    return lambda run_dir: (run_dir / name).write_bytes(payload)


def _damage_tamper_byte(run_dir: Path) -> None:
    raw = bytearray((run_dir / "radar_report.json").read_bytes())
    raw[-2] = ord(" ")
    (run_dir / "radar_report.json").write_bytes(bytes(raw))


def _damage_rehash_report(mutation: dict[str, Any]) -> Any:
    def _apply(run_dir: Path) -> None:
        report = json.loads((run_dir / "radar_report.json").read_text(encoding="utf-8"))
        report.update(mutation)
        _write_radar_bundle(run_dir, report)

    return _apply


def _damage_drop_all_engines(run_dir: Path) -> None:
    report = {
        "schema_version": "oasis-opportunity-radar-v1",
        "mode": "synthetic",
        "observed_at_ms": NOW_MS,
        "execution_eligible": False,
    }
    _write_radar_bundle(run_dir, report)


def _damage_oversized_report(run_dir: Path) -> None:
    report = _v1_report()
    base = canonical_json(report)
    padding_needed = (_RADAR_JSON_LIMIT + 1) - len(base)
    (run_dir / "radar_report.json").write_bytes(b" " * padding_needed + base)


def _damage_oversized_manifest(run_dir: Path) -> None:
    raw = (run_dir / "evidence_manifest.json").read_bytes()
    padding_needed = (_RADAR_JSON_LIMIT + 1) - len(raw)
    (run_dir / "evidence_manifest.json").write_bytes(b" " * padding_needed + raw)


FAIL_CLOSED_CASES = {
    "missing_run_dir": _damage_missing_dir,
    "missing_manifest": _damage_unlink("evidence_manifest.json"),
    "missing_report": _damage_unlink("radar_report.json"),
    "symlink_manifest": _damage_symlink("evidence_manifest.json"),
    "symlink_report": _damage_symlink("radar_report.json"),
    "directory_report": _damage_directory("radar_report.json"),
    "invalid_utf8_report": _damage_write_bytes("radar_report.json", b"\xff\xfe"),
    "invalid_json_manifest": _damage_write_bytes("evidence_manifest.json", b"{"),
    "nan_json_report": _damage_write_bytes("radar_report.json", b'{"execution_eligible":NaN}'),
    "non_dict_report": _damage_write_bytes("radar_report.json", b"[]"),
    "non_dict_manifest": _damage_write_bytes("evidence_manifest.json", b"[]"),
    "hash_mismatch_tampered_byte": _damage_tamper_byte,
    "report_execution_eligible_true_rehashed": _damage_rehash_report({"execution_eligible": True}),
    "report_execution_eligible_zero_rehashed": _damage_rehash_report({"execution_eligible": 0}),
    "manifest_execution_eligible_true": lambda d: _write_radar_bundle(
        d, _v1_report(), manifest_overrides={"execution_eligible": True}
    ),
    "observed_at_ms_bool_rehashed": _damage_rehash_report({"observed_at_ms": True}),
    "observed_at_ms_str_rehashed": _damage_rehash_report({"observed_at_ms": "1795000000000"}),
    "no_engine_sections": _damage_drop_all_engines,
    "non_dict_engine_section": _damage_rehash_report({"bad_engine": ["not-an-object"]}),
    "engine_execution_eligible_true": _damage_rehash_report(
        {"uniswapx_dutch_v3_intent_shadow": {"execution_eligible": True}}
    ),
    "oversized_report": _damage_oversized_report,
    "oversized_manifest": _damage_oversized_manifest,
}


@pytest.mark.parametrize("case", sorted(FAIL_CLOSED_CASES))
def test_corrupt_or_unauthorized_radar_bundle_fails_closed_503(tmp_path: Path, case: str) -> None:
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad", _v1_report())
    FAIL_CLOSED_CASES[case](run_dir)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}
            assert str(tmp_path) not in resp.text


@pytest.mark.parametrize(
    "eqn_mutation",
    [
        {"eqn_news": ["not-a-dict"]},
        {"launchpad_safety_gate": "not-a-dict"},
        {"eqn_news": {"status": "ok", "top_items": "not-a-list"}},
        {"eqn_news": {"status": "ok", "top_items": [123]}},
    ],
)
def test_catalysts_fails_closed_on_malformed_eqn_sections(
    tmp_path: Path, eqn_mutation: dict[str, Any]
) -> None:
    report = _v1_report()
    report["eqn_intelligence_and_launchpad_gate"].update(eqn_mutation)
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad-eqn", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/catalysts")
        assert resp.status_code == 503
        assert resp.json()["detail"] == "opportunity radar bundle unavailable or corrupt"


def test_openapi_routes_match_console_views_and_meta_for_radar(tmp_path: Path) -> None:
    with _radar_client(tmp_path, None) as client:
        openapi_paths = client.get("/openapi.json").json()["paths"]
        api_paths = {path for path in openapi_paths if path.startswith("/api/v1")}
        for route in RADAR_ROUTES:
            assert route in api_paths
            assert set(openapi_paths[route].keys()) == {"get"}
            assert CONSOLE_VIEWS.get(route) == "research"
        assert api_paths <= set(CONSOLE_VIEWS)
        assert len(CONSOLE_VIEWS) == 56

        meta_endpoints = {ep["path"]: ep for ep in client.get("/api/v1/meta").json()["endpoints"]}
        assert len(meta_endpoints) == 56
        for route in RADAR_ROUTES:
            assert meta_endpoints[route]["methods"] == ["GET"]
            assert meta_endpoints[route]["console_view"] == "research"


def test_capacity_endpoint_serves_policy_headroom_oos_and_pair_capacities(
    tmp_path: Path,
) -> None:
    report = _v2_report()
    report["capacity_and_readiness"] = {
        "execution_eligible": False,
        "release_permitted": False,
        "capital_policy": {
            "schema_version": "oasis.capital-risk-policy.v1",
            "total_capital_usd_micros": 500_000_000,
            "max_daily_loss_usd_micros": 200_000_000,
            "max_cumulative_loss_usd_micros": 500_000_000,
            "reserve_buffer_bps": 1000,
            "max_single_clip_share_bps": 5000,
            "min_clip_usd_micros": 10_000_000,
            "assumed_tail_stress_bps": 250,
            "max_feed_age_seconds": 1800,
            "config_sha256": sha256_hex(b"risk-policy"),
        },
        "headroom": {
            "deployable_capital_usd_micros": 450_000_000,
            "deployable_notional_usd_micros": 225_000_000,
            "max_clip_usd_micros": 225_000_000,
            "min_clip_usd_micros": 10_000_000,
            "reserve_floor_usd_micros": 50_000_000,
            "remaining_daily_loss_usd_micros": 199_689_941,
            "remaining_cumulative_loss_usd_micros": 499_689_941,
            "locked_inventory_usd_micros": 0,
            "pending_commitments_usd_micros": 0,
            "can_deploy": True,
            "block_reason": None,
        },
        "oos_telemetry": {
            "oos_trades_count": 42,
            "oos_positive_trades_count": 14,
            "oos_lcb_net_edge_bps": -3,
            "oos_mean_net_edge_bps": -1.81,
            "oos_total_net_profit_usd": -0.177,
            "oos_total_net_profit_usd_micros": -177_000,
            "oos_max_drawdown_usd": 0.45,
            "ticks_completed": 100,
            "window_label": "wave12_100tick",
        },
        "pair_capacities": {
            "ETH-USD": {
                "coinbase_book_capacity_usdc": 225_000_000,
                "optimal_notional_usdc": 120_000_000,
            },
            "WELL-USD": {
                "coinbase_book_capacity_usdc": 19_000_000,
                "optimal_notional_usdc": 15_000_000,
            },
        },
        "freshness": {
            "status": "fresh",
            "max_age_seconds": 1800,
            "stale": False,
        },
    }
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-cap", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/capacity")
        assert resp.status_code == 200
        body = resp.json()
        assert body["radar_report_sha256"] == digest
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["integrity"]["status"] == "verified"
        assert body["integrity"]["manifest_verified"] is True
        assert body["freshness"]["status"] == "fresh"
        assert body["freshness"]["stale"] is False
        assert body["freshness"]["max_age_seconds"] == 1800
        assert body["capital_policy"]["available"] is True
        assert body["capital_policy"]["total_capital_usd_micros"] == 500_000_000
        assert body["capital_policy"]["max_daily_loss_usd_micros"] == 200_000_000
        assert body["headroom"]["available"] is True
        assert body["headroom"]["deployable_notional_usd_micros"] == 225_000_000
        assert body["headroom"]["remaining_daily_loss_usd_micros"] == 199_689_941
        assert body["headroom"]["can_deploy"] is True
        assert body["headroom"]["blocked_reason"] is None
        assert body["oos_telemetry"]["available"] is True
        assert body["oos_telemetry"]["oos_trades_count"] == 42
        assert body["oos_telemetry"]["oos_lcb_net_edge_bps"] == -3
        assert body["oos_telemetry"]["oos_total_net_profit_usd"] == -0.177
        assert body["pair_capacities"]["available"] is True
        assert body["pair_capacities"]["pair_count"] == 2
        assert [item["pair"] for item in body["pair_capacities"]["items"]] == [
            "ETH-USD",
            "WELL-USD",
        ]

        etag = resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/capacity", headers={"If-None-Match": etag}).status_code == 304
        )


@pytest.mark.parametrize(
    "bad_section",
    [
        {"capital_policy": ["not-an-object"]},
        {"headroom": {"execution_eligible": True}},
        {"headroom": {"release_permitted": True}},
        {"oos_telemetry": {"oos_trades_count": True}},
        {"oos_telemetry": {"oos_trades_count": -1}},
        {"pair_capacities": "invalid"},
        {"pair_capacities": ["not-an-object"]},
        {"freshness": {"stale": "yes"}},
    ],
)
def test_capacity_endpoint_fails_closed_on_malformed_or_authorizing_sections(
    tmp_path: Path,
    bad_section: dict[str, Any],
) -> None:
    report = _v2_report()
    report["capacity_and_readiness"] = bad_section
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad-cap", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/capacity")
        assert resp.status_code == 503
        assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_reth_burn_research() -> dict[str, Any]:
    return {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": {
            "available": True,
            "dashboard_sha256": sha256_hex(b"reth-dashboard"),
            "from_block": 21_500_000,
            "to_block": 21_549_999,
            "block_span": 50_000,
            "input_slices": 14,
            "burns": 1581,
            "receipts": 1581,
            "requests_used": 412,
            "phase1_gates_passed": 3,
            "phase1_gates_total": 4,
            "gates": {
                "zero_gaps": {"passed": True, "detail": "PASS (gaps=0)", "value": 0},
                "target_burns_1500": {
                    "passed": True,
                    "detail": "PASS (1581/1500)",
                    "value": 1581,
                },
                "high_base_fee_traces_30": {
                    "passed": False,
                    "detail": "IN_PROGRESS (12/30)",
                    "value": 12,
                },
                "campaign_runs_completed": {
                    "passed": True,
                    "detail": "PASS (14/14)",
                    "value": 14,
                },
            },
            "promotion_evaluated": False,
        },
        "direct_quote_validation": {
            "available": True,
            "report_sha256": sha256_hex(b"reth-direct-replay"),
            "status": "insufficient_evidence",
            "plan_pin_matched": True,
            "level_matches": 11,
            "curve_pairs": 7,
            "paired_transactions": 18,
            "known_direct_transactions": 20,
            "paired_share_of_known_direct_bps": 9000,
            "pooled_median_abs_error_bps": 2,
            "fixed_size_blockers": ["burns_in_capture_gaps:2"],
        },
        "split_routing": {
            "available": True,
            "report_sha256": sha256_hex(b"reth-split-backtest"),
            "burns_evaluated": 1581,
            "multitick_feasible": 1520,
            "single_tick_feasible": 1390,
            "mega_burns_rescued": 130,
            "split_wins_count": 412,
            "tri_split_3leg_gas": 385_000,
            "savings_vs_best_single_wei": 18_446_744_073_709_551_617,
            "rust_parity_mismatches": 0,
        },
    }


def test_reth_burn_endpoint_serves_verified_telemetry_and_partial_sections(
    tmp_path: Path,
) -> None:
    report = _v2_report()
    report["reth_burn_research"] = _valid_reth_burn_research()
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-reth", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/reth-burn")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["radar_report_sha256"] == digest
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["promotion_evaluated"] is False
        assert body["campaign"]["available"] is True
        assert body["campaign"]["burns"] == 1581
        assert body["campaign"]["phase1_gates_passed"] == 3
        assert body["campaign"]["phase1_gates_total"] == 4
        assert body["campaign"]["promotion_evaluated"] is False
        assert body["direct_quote_validation"]["available"] is True
        assert body["direct_quote_validation"]["status"] == "insufficient_evidence"
        assert body["direct_quote_validation"]["paired_transactions"] == 18
        assert body["direct_quote_validation"]["fixed_size_blockers"] == ["burns_in_capture_gaps:2"]
        assert body["split_routing"]["available"] is True
        assert body["split_routing"]["savings_vs_best_single_wei"] == 18_446_744_073_709_551_617
        assert body["split_routing"]["rust_parity_mismatches"] == 0

        etag = resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )

    # Partial bundle (split_routing only) keeps missing subsections unavailable with null counts.
    partial_report = _v2_report()
    partial_report["reth_burn_research"] = {
        "execution_eligible": False,
        "release_permitted": False,
        "split_routing": {
            "report_sha256": sha256_hex(b"partial-split"),
            "burns_evaluated": 10,
            "multitick_feasible": 8,
            "single_tick_feasible": 6,
            "mega_burns_rescued": 2,
            "split_wins_count": 3,
            "tri_split_3leg_gas": 385_000,
            "savings_vs_best_single_wei": 500_000,
            "rust_parity_mismatches": None,
        },
    }
    partial_dir, _ = _write_radar_bundle(tmp_path / "radar-reth-partial", partial_report)
    with _radar_client(tmp_path, partial_dir) as client:
        partial_body = client.get("/api/v1/radar/reth-burn").json()
        assert partial_body["available"] is True
        assert partial_body["campaign"]["available"] is False
        assert partial_body["campaign"]["burns"] is None
        assert partial_body["direct_quote_validation"]["available"] is False
        assert partial_body["direct_quote_validation"]["status"] is None
        assert partial_body["split_routing"]["available"] is True
        assert partial_body["split_routing"]["rust_parity_mismatches"] is None

    # Explicit available=false section returns available=false and null counters.
    disabled_report = _v2_report()
    disabled_report["reth_burn_research"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
    disabled_dir, _ = _write_radar_bundle(tmp_path / "radar-reth-disabled", disabled_report)
    with _radar_client(tmp_path, disabled_dir) as client:
        disabled_body = client.get("/api/v1/radar/reth-burn").json()
        assert disabled_body["available"] is False
        assert disabled_body["campaign"]["available"] is False
        assert disabled_body["direct_quote_validation"]["available"] is False
        assert disabled_body["split_routing"]["available"] is False


def _mutated_reth(patch: dict[str, Any]) -> dict[str, Any]:
    base = _valid_reth_burn_research()
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **val}
        else:
            base[key] = val
    return base


RETH_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_execution_eligible": {
        "release_permitted": False,
        "campaign": _valid_reth_burn_research()["campaign"],
    },
    "missing_release_permitted": {
        "execution_eligible": False,
        "campaign": _valid_reth_burn_research()["campaign"],
    },
    "execution_eligible_true": _mutated_reth({"execution_eligible": True}),
    "release_permitted_true": _mutated_reth({"release_permitted": True}),
    "top_promotion_evaluated_true": _mutated_reth({"promotion_evaluated": True}),
    "campaign_promotion_evaluated_true": _mutated_reth({"campaign": {"promotion_evaluated": True}}),
    "direct_promotion_evaluated_true": _mutated_reth(
        {"direct_quote_validation": {"promotion_evaluated": True}}
    ),
    "available_string": _mutated_reth({"available": "yes"}),
    "available_true_no_subsections": {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
    },
    "available_false_conflict": _mutated_reth({"available": False}),
    "campaign_not_dict": _mutated_reth({"campaign": []}),
    "campaign_bad_sha256": _mutated_reth({"campaign": {"dashboard_sha256": "ABCD" * 16}}),
    "campaign_burns_bool": _mutated_reth({"campaign": {"burns": True}}),
    "campaign_burns_float": _mutated_reth({"campaign": {"burns": 15.5}}),
    "campaign_burns_negative": _mutated_reth({"campaign": {"burns": -1}}),
    "campaign_inverted_blocks": _mutated_reth(
        {"campaign": {"from_block": 200, "to_block": 100, "block_span": 1}}
    ),
    "campaign_block_span_mismatch": _mutated_reth({"campaign": {"block_span": 49_999}}),
    "campaign_gates_passed_exceeds_total": _mutated_reth({"campaign": {"phase1_gates_passed": 5}}),
    "campaign_gates_conflict_with_dict": _mutated_reth({"campaign": {"phase1_gates_passed": 2}}),
    "campaign_gate_passed_non_bool": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": 1}}}}
    ),
    "campaign_gate_value_bool": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": True, "value": True}}}}
    ),
    "campaign_gate_value_float": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": True, "value": 1.25}}}}
    ),
    "direct_bad_status": _mutated_reth({"direct_quote_validation": {"status": "pass"}}),
    "direct_plan_pin_non_bool": _mutated_reth(
        {"direct_quote_validation": {"plan_pin_matched": "yes"}}
    ),
    "direct_level_matches_bool": _mutated_reth(
        {"direct_quote_validation": {"level_matches": True}}
    ),
    "direct_curve_pairs_negative": _mutated_reth({"direct_quote_validation": {"curve_pairs": -1}}),
    "direct_median_float": _mutated_reth(
        {"direct_quote_validation": {"pooled_median_abs_error_bps": 1.5}}
    ),
    "direct_paired_sum_mismatch": _mutated_reth(
        {"direct_quote_validation": {"paired_transactions": 19}}
    ),
    "direct_paired_exceeds_known": _mutated_reth(
        {"direct_quote_validation": {"known_direct_transactions": 10}}
    ),
    "direct_share_exceeds_10000": _mutated_reth(
        {"direct_quote_validation": {"paired_share_of_known_direct_bps": 10_001}}
    ),
    "direct_blockers_not_list": _mutated_reth(
        {"direct_quote_validation": {"fixed_size_blockers": "gap"}}
    ),
    "direct_blockers_non_str_item": _mutated_reth(
        {"direct_quote_validation": {"fixed_size_blockers": [123]}}
    ),
    "direct_within_threshold_with_blockers": _mutated_reth(
        {
            "direct_quote_validation": {
                "status": "within_threshold",
                "fixed_size_blockers": ["still_blocked"],
            }
        }
    ),
    "split_bad_sha256": _mutated_reth({"split_routing": {"report_sha256": "deadbeef"}}),
    "split_savings_str": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": "12345"}}),
    "split_savings_negative": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": -5}}),
    "split_savings_bool": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": False}}),
    "split_rust_mismatch_float": _mutated_reth({"split_routing": {"rust_parity_mismatches": 0.5}}),
    "split_multitick_exceeds_evaluated": _mutated_reth(
        {"split_routing": {"multitick_feasible": 1582}}
    ),
    "split_rescued_exceeds_multitick": _mutated_reth(
        {"split_routing": {"mega_burns_rescued": 1521}}
    ),
    "split_wins_exceeds_multitick": _mutated_reth({"split_routing": {"split_wins_count": 1521}}),
    "split_single_plus_rescued_exceeds_evaluated": _mutated_reth(
        {"split_routing": {"single_tick_feasible": 1500, "mega_burns_rescued": 100}}
    ),
}


@pytest.mark.parametrize("case", sorted(RETH_CORRUPT_CASES))
def test_reth_burn_endpoint_fails_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_burn_research"] = RETH_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-reth-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _seal_artifact(body: dict[str, Any], *, hash_key: str) -> bytes:
    sealed = {**body, hash_key: sha256_hex(canonical_json(body))}
    return canonical_json(sealed) + b"\n"


def _sample_reth_artifacts() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    dashboard_body = {
        "schema": "oasis.reth-burn-campaign-dashboard.v1",
        "panel_summary": {
            "from_block": 21_500_000,
            "to_block": 21_549_999,
            "block_span": 50_000,
            "input_slices": 14,
            "burns": 1581,
            "receipts": 1581,
            "requests_used": 412,
            "rpc_cost_usd": "0",
        },
        "phase1_gates": {
            "scope": "collection_only",
            "promotion_evaluated": False,
            "overall_status": "PHASE1_IN_PROGRESS",
            "all_passed": False,
            "passed_count": 3,
            "total_count": 4,
            "gates": {
                "zero_gaps": {
                    "passed": True,
                    "status": "PASS",
                    "gap_count": 0,
                    "missing_blocks": 0,
                },
                "target_burns_1500": {
                    "passed": True,
                    "status": "PASS",
                    "current": 1581,
                    "target": 1500,
                },
                "high_base_fee_traces_30": {
                    "passed": False,
                    "status": "IN_PROGRESS",
                    "current": 12,
                    "target": 30,
                },
                "campaign_runs_completed": {
                    "passed": True,
                    "status": "PASS",
                    "current": 14,
                    "target": 14,
                },
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    direct_body = {
        "schema": "oasis.reth-burn-executable-quotes.v1",
        "direct_quote_validation": {
            "status": "insufficient_evidence",
            "plan_pin_matched": True,
            "median_absolute_error_bps": 2,
            "promotion_evaluated": False,
            "coverage": {
                "level_matches": 11,
                "curve_pairs": 7,
                "paired_transactions": 18,
                "known_direct_transactions": 20,
                "paired_share_of_known_direct_bps": 9000,
            },
            "fixed_size_blockers": {
                "pools_without_level_matches": [],
                "burns_in_capture_gaps": 2,
                "burns_outside_panel": 0,
                "transactions_without_level_match": {"unpriced": 1},
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    split_body = {
        "schema": "oasis.reth-burn-split-backtest.v1",
        "parameters": {
            "tri_split_3leg_gas": None,
            "route_gas_units": {"single": 210_000, "dual": 295_000, "tri": 385_000},
        },
        "route_engine": {
            "primary": "rust",
            "rust_kernel": {
                "status": "ok",
                "rust_parity_mismatches": 0,
            },
        },
        "totals": {
            "total_burns_replayed": 1581,
            "bitmap_feasible_burns": 1520,
            "single_tick_feasible_burns": 1390,
            "bitmap_rescued_megaburns": 130,
            "split_beats_single_burns": 412,
            "total_split_vs_single_venue_savings_wei": "18446744073709551617",
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    return dashboard_body, direct_body, split_body


def test_opportunity_radar_cli_ingests_verified_reth_artifacts_and_serves_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    dash_path = tmp_path / "campaign_dashboard.json"
    direct_path = tmp_path / "executable_quotes_report.json"
    split_path = tmp_path / "split_backtest_report.json"
    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))

    # Keep the CLI integration test independent of whether native liboasis_core is built.
    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-with-reth"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_text(encoding="utf-8"))
    expected_dash_sha = sha256_hex(canonical_json(dash_body))
    expected_direct_sha = sha256_hex(canonical_json(direct_body))
    expected_split_sha = sha256_hex(canonical_json(split_body))
    assert manifest["reth_dashboard_sha256"] == expected_dash_sha
    assert manifest["reth_direct_replay_sha256"] == expected_direct_sha
    assert manifest["reth_split_backtest_sha256"] == expected_split_sha

    with _radar_client(tmp_path, out_dir) as client:
        resp = client.get("/api/v1/radar/reth-burn")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["promotion_evaluated"] is False
        assert body["campaign"]["dashboard_sha256"] == expected_dash_sha
        assert body["campaign"]["burns"] == 1581
        assert body["campaign"]["phase1_gates_passed"] == 3
        assert body["campaign"]["phase1_gates_total"] == 4
        assert body["campaign"]["gates"]["zero_gaps"]["passed"] is True
        assert body["campaign"]["gates"]["high_base_fee_traces_30"]["passed"] is False
        assert body["direct_quote_validation"]["report_sha256"] == expected_direct_sha
        assert body["direct_quote_validation"]["status"] == "insufficient_evidence"
        assert body["direct_quote_validation"]["paired_transactions"] == 18
        assert body["direct_quote_validation"]["pooled_median_abs_error_bps"] == 2
        assert body["direct_quote_validation"]["fixed_size_blockers"] == [
            "burns_in_capture_gaps:2",
            "transactions_without_level_match:unpriced=1",
        ]
        assert body["split_routing"]["report_sha256"] == expected_split_sha
        assert body["split_routing"]["burns_evaluated"] == 1581
        assert body["split_routing"]["tri_split_3leg_gas"] == 385_000
        assert body["split_routing"]["savings_vs_best_single_wei"] == 18_446_744_073_709_551_617
        assert body["split_routing"]["rust_parity_mismatches"] == 0


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "tampered_dashboard_hash",
        "tampered_direct_hash",
        "tampered_split_hash",
        "dashboard_execution_eligible_true",
        "direct_release_permitted_true",
        "split_promotion_evaluated_true",
        "symlink_dashboard",
        "float_in_split",
        "duplicate_key_in_direct",
    ],
)
def test_opportunity_radar_cli_refuses_tampered_or_authorizing_reth_artifacts(
    tmp_path: Path,
    tamper_kind: str,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    dash_path = tmp_path / "dash.json"
    direct_path = tmp_path / "direct.json"
    split_path = tmp_path / "split.json"
    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))

    if tamper_kind == "tampered_dashboard_hash":
        tampered = {**dash_body, "dashboard_sha256": "0" * 64}
        dash_path.write_bytes(canonical_json(tampered))
    elif tamper_kind == "tampered_direct_hash":
        raw = json.loads(direct_path.read_text(encoding="utf-8"))
        raw["direct_quote_validation"]["median_absolute_error_bps"] = 99
        direct_path.write_bytes(canonical_json(raw))
    elif tamper_kind == "tampered_split_hash":
        raw = json.loads(split_path.read_text(encoding="utf-8"))
        raw["totals"]["total_burns_replayed"] = 9999
        split_path.write_bytes(canonical_json(raw))
    elif tamper_kind == "dashboard_execution_eligible_true":
        dash_body["execution_eligible"] = True
        dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    elif tamper_kind == "direct_release_permitted_true":
        direct_body["release_permitted"] = True
        direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    elif tamper_kind == "split_promotion_evaluated_true":
        split_body["promotion_evaluated"] = True
        split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    elif tamper_kind == "symlink_dashboard":
        real = tmp_path / "dash.real.json"
        dash_path.replace(real)
        dash_path.symlink_to(real)
    elif tamper_kind == "float_in_split":
        split_path.write_bytes(b'{"execution_eligible":false,"release_permitted":false,"x":1.5}')
    elif tamper_kind == "duplicate_key_in_direct":
        direct_path.write_bytes(
            b'{"execution_eligible":false,"execution_eligible":false,"release_permitted":false}'
        )

    out_dir = tmp_path / f"refused-{tamper_kind}"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()
