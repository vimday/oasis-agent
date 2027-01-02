"""Drive the radar view with the exact JSON bytes returned by its six GET endpoints."""

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.reth_saturn_el_balance_watch import build_burnable_collateral_audit
from oasis_agent.models.common import sha256_hex
from scripts import run_opportunity_radar as radar_cli
from scripts.check_dashboard import dashboard_sources

from .test_server_radar_api import (
    NOW_MS,
    RADAR_ROUTES,
    _radar_client,
    _sample_campaign_attribution_cli_artifact,
    _sample_campaign_closeout_cli_artifact,
    _sample_opportunity_lifecycle_cli_artifact,
    _sample_reth_artifacts,
    _sample_wave27_30_cli_artifacts,
    _sample_wave34_dual_rust_cli_artifacts,
    _sample_wave35_campaign_attribution_cli_artifact,
    _sample_wave35_tri_rust_cli_artifacts,
    _sample_wave37_single_ffi_cli_artifacts,
    _sample_wave39_penta_rust_cli_artifacts,
    _sample_wave41_hexa_rust_cli_artifacts,
    _seal_artifact,
    _v1_report,
    _v2_report,
    _valid_hexa_rust_parity,
    _valid_joint_block_rust_parity,
    _valid_joint_verdict_rust_parity,
    _valid_lifecycle_rust_parity,
    _valid_opportunity_lifecycle,
    _valid_penta_rust_parity,
    _valid_reth_beacon_countdown,
    _valid_reth_burnable_collateral_regime,
    _valid_reth_burnable_collateral_regime_with_floor,
    _valid_reth_campaign_attribution,
    _valid_reth_campaign_closeout,
    _valid_reth_curve_adapter_eip170_audit,
    _valid_reth_curve_osaka_gas_drill,
    _valid_reth_curve_venues_probe,
    _valid_reth_deposit_probe,
    _valid_reth_dual_deep_2tx_drill,
    _valid_reth_dual_deep_crossover_sweep,
    _valid_reth_dual_deep_multiblock,
    _valid_reth_dual_deep_shadow_bundle,
    _valid_reth_dual_deep_shadow_monitor,
    _valid_reth_dual_deep_whale,
    _valid_reth_eip4895_probe,
    _valid_reth_fluid_wsteth_probe,
    _valid_reth_inflow_backtest,
    _valid_reth_inflow_taxonomy,
    _valid_reth_live_deposit_regime,
    _valid_reth_live_deposit_regime_with_floor,
    _valid_reth_minipool_oracle,
    _valid_reth_minipool_scan,
    _valid_reth_route_arbiter,
    _valid_reth_saturn_el_balance_watch,
    _valid_reth_saturn_el_balance_watch_with_audit,
    _valid_reth_saturn_exit_settlement_forecast,
    _valid_reth_saturn_exit_unlocks,
    _valid_reth_saturn_joint_watch,
    _valid_reth_saturn_scan,
    _valid_reth_saturn_unlock_calendar,
    _valid_reth_saturn_unlock_watcher,
    _valid_reth_tri_deep_3tx_shadow_bundle,
    _valid_reth_tri_deep_curve_eval,
    _valid_reth_tri_deep_fluid_disjoint,
    _valid_reth_tri_deep_fluid_monitor,
    _valid_reth_whale_exit_split,
    _valid_reth_whale_osaka_drill,
    _valid_reth_wsteth_forward,
    _valid_reth_wsteth_pools_snapshot,
    _valid_route_arbiter_rust_parity,
    _valid_size_sweep_rust_parity,
    _valid_tri_rust_parity,
    _valid_wave35_reth_campaign_attribution,
    _valid_wave45_dual_tier_inflow_backtest,
    _write_radar_bundle,
)


@pytest.mark.parametrize(
    "override",
    [
        {"mode": "public-shadow"},
        {"observed_at_ms": NOW_MS + 1},
        {"observed_at_ms": float(NOW_MS)},
        {"schema_version": "unrecognized"},
        {"release_permitted": True},
    ],
)
def test_radar_requires_consistent_read_only_manifest(
    tmp_path: Path, override: dict[str, Any]
) -> None:
    run, _ = _write_radar_bundle(tmp_path / "radar", _v1_report(), manifest_overrides=override)
    with _radar_client(tmp_path, run) as client:
        for path in RADAR_ROUTES:
            assert client.get(path).status_code == 503


@pytest.mark.parametrize(
    "payload",
    [
        b'{"execution_eligible":true,"execution_eligible":false}',
        b'{"items":[{"release_permitted":true}]}',
        b'{"nested":{"execution_eligible":0}}',
        b'{"edge":1e9999}',
        b'{"depth":' + b"[" * 300 + b"]" * 300 + b"}",
        rb'{"text":"\ud800"}',
    ],
)
def test_radar_rejects_ambiguous_or_authorizing_engines(tmp_path: Path, payload: bytes) -> None:
    run, _ = _write_radar_bundle(tmp_path / "radar", {**_v1_report(), "custom": {}})
    report = run / "radar_report.json"
    raw = report.read_bytes().replace(b'"custom":{}', b'"custom":' + payload)
    report.write_bytes(raw)
    manifest = run / "evidence_manifest.json"
    metadata = json.loads(manifest.read_bytes())
    metadata["radar_report_sha256"] = sha256_hex(raw)
    manifest.write_text(json.dumps(metadata))
    with _radar_client(tmp_path, run) as client:
        for path in RADAR_ROUTES:
            assert client.get(path).status_code == 503


def test_radar_does_not_infer_notional_from_cash_or_historical_maximum(tmp_path: Path) -> None:
    report = _v2_report()
    report["headroom_summary"] = {
        "deployable_capital_usd_micros": 450_000_000,
        "max_max_clip_usd_micros": 225_000_000,
    }
    del report["eqn_intelligence_and_launchpad_gate"]
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        headroom = client.get("/api/v1/radar/capacity").json()["headroom"]
        assert headroom["deployable_capital_usd_micros"] == 450_000_000
        assert headroom["deployable_notional_usd_micros"] is None
        assert headroom["max_clip_usd_micros"] is None
        catalysts = client.get("/api/v1/radar/catalysts").json()
        assert catalysts["item_count"] is None
        assert catalysts["risk_freeze_count"] is None


def test_radar_unavailable_sections_stay_unavailable(tmp_path: Path) -> None:
    report = _v2_report()
    report["capacity_and_readiness"] = {
        "headroom": {"available": False, "deployable_notional_usd_micros": 123},
        "pair_capacities": {"available": False, "items": []},
        "capital_policy": {"available": False},
        "oos_telemetry": {"available": False},
    }
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        capacity = client.get("/api/v1/radar/capacity").json()
        for name in report["capacity_and_readiness"]:
            assert capacity[name]["available"] is False
        assert capacity["headroom"]["deployable_notional_usd_micros"] is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"risk_freeze_count": False},
        {"item_count": -1},
        {"top_items": [{"kind": "oi_funding_crowding", "confidence_bps": 10001}]},
        {"top_items": [{"kind": "oi_funding_crowding", "risk_freeze": "no"}]},
    ],
)
def test_radar_refuses_malformed_catalyst_measurements(
    tmp_path: Path, invalid: dict[str, Any]
) -> None:
    report = _v2_report()
    report["eqn_intelligence_and_launchpad_gate"]["eqn_news"].update(invalid)
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        assert client.get("/api/v1/radar/catalysts").status_code == 503


@pytest.mark.parametrize("allocation", [True, -1, 1.5, 123])
def test_radar_rejects_invalid_or_conflicting_allocation(
    tmp_path: Path, allocation: object
) -> None:
    report = _v2_report()
    report["stage7_portfolio_allocator"]["allocated_total_usd_micros"] = allocation
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        assert client.get("/api/v1/radar/portfolio").status_code == 503


def test_radar_view_uses_consistent_exact_responses_and_clears_failed_reads(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "Node.js is required"
    report = _v2_report()
    report["stage7_portfolio_allocator"] = {
        "execution_eligible": False,
        "allocated_total_usd_micros": 9_007_199_254_740_993,
    }
    report["capacity_and_readiness"] = {
        "oos_telemetry": {"oos_trades_count": 17, "oos_lcb_net_edge_bps": -3},
        "headroom": {"deployable_notional_usd_micros": 0},
    }
    report["reth_burn_research"] = {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": {
            "available": True,
            "dashboard_sha256": sha256_hex(b"reth-ui-dash"),
            "from_block": 21_500_000,
            "to_block": 21_549_999,
            "block_span": 50_000,
            "input_slices": 14,
            "burns": 1581,
            "receipts": 1581,
            "requests_used": 412,
            "phase1_gates_passed": 1,
            "phase1_gates_total": 2,
            "gates": {
                "<img>gate": {"passed": True, "detail": "<script>ok</script>", "value": 1581},
                "high_base_fee_traces_30": {
                    "passed": False,
                    "detail": "IN_PROGRESS (12/30)",
                    "value": 12,
                },
            },
            "promotion_evaluated": False,
        },
        "direct_quote_validation": {
            "available": True,
            "report_sha256": sha256_hex(b"reth-ui-direct"),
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
            "report_sha256": sha256_hex(b"reth-ui-split"),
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
    news = report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]
    news["top_items"][0]["symbols"] = ["<img>", "ETH"]
    # Stress both truncations: 94 source items, 64 retained, 50 displayed.
    news["top_items"].extend({"id": str(i), "kind": "other"} for i in range(60))
    news["counts_by_kind"]["other"] = 90
    news["item_count"] = sum(news["counts_by_kind"].values())
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        current = {path: client.get(path).text for path in RADAR_ROUTES}
        _write_radar_bundle(run, {**_v1_report(), "mode": "public-shadow"})
        previous = {path: client.get(path).text for path in RADAR_ROUTES}
    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';
const {current, previous} = JSON.parse(readFileSync(0, 'utf8'));
const summary = '/api/v1/radar/summary';
const engines = '/api/v1/radar/engines';
const rethBurn = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(current['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;
class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(), createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');
const calls = [];
let bundle = current;
globalThis.fetch = async (path, opts) => {
  calls.push(path);
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status:503});
  return body == null ? new Response('{}', {status:404}) : new Response(body);
};
const patch = (name, update) => {
  const path = '/api/v1/radar/' + name;
  return {...current, [path]:JSON.stringify({...JSON.parse(current[path]), ...update})};
};
await loadRadar();
assert.deepEqual(calls.sort(), Object.keys(current).sort());
assert.match(text('status'), /合成/);
assert.match(text('stats').replaceAll(',', ''), /9007199254740993/);
assert.match(text('capacity'), /名义额 0 微美元/);
assert.match(text('capacity'), /17/);
assert.match(text('capacity'), /-3/);
assert.match(text('reth-status'), /execution_eligible=false/);
assert.match(text('reth-status'), /promotion_evaluated=false/);
assert.match(text('reth-stats').replaceAll(',', ''), /18446744073709551617/);
assert.match(text('reth-detail').replaceAll(',', ''), /18446744073709551617/);
assert.match(text('reth-detail'), /insufficient_evidence/);
assert.match(text('reth-detail'), /burns_in_capture_gaps:2/);
assert.match(text('reth-gates'), /&lt;img&gt;gate/);
assert.match(text('reth-gates'), /&lt;script&gt;ok&lt;\/script&gt;/);
assert.doesNotMatch(text('reth-gates'), /<img>|<script>/);
assert.match(text('catalyst-status'), /50.*64/);
assert.match(text('catalysts'), /&lt;img&gt;/);
assert.doesNotMatch(text('catalysts'), /<img>/);
assert.match(text('catalysts'), /VIRTUAL/);
assert.match(text('engines'), /rust_fastpath_and_atomic_executor/);
assert.match(text('portfolio'), /9007199254740993/);
for (const [bad, status] of [
  [{}, /未配置/],
  [{...current, [engines]:false}, /校验/],
  [{...current, [rethBurn]:false}, /校验/],
  [{...current, [engines]:previous[engines]}, /校验/],
  [{...current, [rethBurn]:previous[rethBurn]}, /校验/],
  [patch('portfolio', {execution_eligible:true}), /校验/],
  [patch('capacity', {release_permitted:true}), /校验/],
  [patch('reth-burn', {execution_eligible:true}), /校验/],
  [patch('reth-burn', {release_permitted:true}), /校验/],
  [patch('reth-burn', {promotion_evaluated:true}), /校验/],
  [patch('capacity', {freshness:{...capacity.freshness, stale:true}}), /过期/],
  [patch('capacity', {freshness:{...capacity.freshness, max_age_seconds:1}}), /过期/],
]) {
  bundle = current;
  await loadRadar();
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), status);
  assert.doesNotMatch(
    details().replaceAll(',', ''),
    /9007199254740993|18446744073709551617|VIRTUAL|rust_fastpath|&lt;img|burns_in_capture_gaps|合成/
  );
}
assert.ok(!nodes.has('toast'));
bundle = previous;
await loadRadar();
assert.match(text('status'), /公开影子/);
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details().replaceAll(',', ''), /9007199254740993|18446744073709551617|VIRTUAL/);
assert.match(text('engines'), /rust_fastpath/);

// A pending summary, engines, or rETH detail must not overwrite a newer failure or success.
for (const path of [summary, engines, rethBurn]) {
  const delayed = Promise.withResolvers();
  bundle = {...current, [path]:delayed.promise};
  const first = loadRadar();
  await new Promise(resolve => setImmediate(resolve));
  bundle = path === summary ? previous : {};
  await loadRadar();
  delayed.resolve(current[path]);
  await first;
  assert.match(text('status'), path === summary ? /公开影子/ : /未配置/);
  assert.doesNotMatch(
    details().replaceAll(',', ''),
    /9007199254740993|18446744073709551617|VIRTUAL/
  );
}

// The view must expire even if no refresh is triggered at the boundary.
let expire;
globalThis.setTimeout = callback => { expire = callback; };
bundle = patch('capacity', {freshness:{...capacity.freshness, max_age_seconds:2}});
await loadRadar();
assert.match(text('catalysts'), /VIRTUAL/);
assert.match(text('reth-stats').replaceAll(',', ''), /18446744073709551617/);
Date.now = () => capacity.observed_at_ms + 2000;
expire();
assert.match(text('status'), /过期/);
assert.doesNotMatch(
  details().replaceAll(',', ''),
  /9007199254740993|18446744073709551617|VIRTUAL|rust_fastpath|burns_in_capture_gaps/
);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"current": current, "previous": previous}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_renders_wave27_30_sections_and_clears_on_integrity_failure(
    tmp_path: Path,
) -> None:
    # Ensure the static ES module graph links cleanly with zero broken imports.
    sources = dashboard_sources()
    assert "radar.js" in sources

    node = shutil.which("node")
    assert node, "Node.js is required"

    full_report = _v2_report()
    full_report["reth_minipool_oracle"] = _valid_reth_minipool_oracle(within_1_bps_hits=14)
    full_report["reth_wsteth_forward"] = _valid_reth_wsteth_forward(include_natural_v4=True)
    arbiter = _valid_reth_route_arbiter(joint=False)
    # Inject XSS bait into route_win_counts and crossover_medians_gwei keys while preserving sum.
    arbiter["route_win_counts"] = {
        "<img src=x>": 54,
        "direct_split": 0,
        "light_inventory": 40,
        "none": 4,
        "wsteth_two_hop": 82,
    }
    arbiter["crossover_medians_gwei"]["<script>x</script>"] = "2.25"
    full_report["reth_route_arbiter"] = arbiter

    full_run, _ = _write_radar_bundle(
        tmp_path / "radar-wave27-30-full",
        full_report,
        manifest_overrides={
            "reth_minipool_oracle_sha256": full_report["reth_minipool_oracle"]["report_sha256"],
            "reth_wsteth_forward_sha256": full_report["reth_wsteth_forward"]["report_sha256"],
            "reth_route_arbiter_sha256": full_report["reth_route_arbiter"]["report_sha256"],
        },
    )

    partial_report = _v2_report()
    partial_report["reth_wsteth_forward"] = _valid_reth_wsteth_forward(include_natural_v4=False)
    partial_run, _ = _write_radar_bundle(
        tmp_path / "radar-wave27-30-partial",
        partial_report,
        manifest_overrides={
            "reth_wsteth_forward_sha256": partial_report["reth_wsteth_forward"]["report_sha256"],
        },
    )

    legacy_run, _ = _write_radar_bundle(tmp_path / "radar-legacy", _v1_report())

    with _radar_client(tmp_path, full_run) as client:
        full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, partial_run) as client:
        partial_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, legacy_run) as client:
        legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {full, partial, legacy} = JSON.parse(readFileSync(0, 'utf8'));
const summaryPath = '/api/v1/radar/summary';
const enginesPath = '/api/v1/radar/engines';
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = full;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateSection = (routeName, sectionKey, patch) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(full[path]);
  if (routeName === 'engines') {
    parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
  } else {
    parsed[sectionKey] = {...parsed[sectionKey], ...patch};
  }
  return {...full, [path]: JSON.stringify(parsed)};
};

const mutateAllThree = (sectionKey, patch) => {
  const out = {...full};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    if (routeName === 'engines') {
      parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
    } else {
      parsed[sectionKey] = {...parsed[sectionKey], ...patch};
    }
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

// 1. Full Wave 27-30 bundle renders all 3 sections accurately and escapes HTML bait.
await loadRadar();
const fullSummary = JSON.parse(full[summaryPath]);
const mpSha = fullSummary.reth_minipool_oracle.report_sha256;
const wfSha = fullSummary.reth_wsteth_forward.report_sha256;
const raSha = fullSummary.reth_route_arbiter.report_sha256;

assert.match(text('reth-status'), /execution_eligible=false/);
assert.match(text('reth-status'), /counts_toward_direct_5bps_gate=false/);

// Stat cards
assert.match(text('reth-stats'), /13 \/ 14 \(<=1bps: 14\)/);
assert.match(text('reth-stats'), /58 \/ 60/);
assert.match(text('reth-stats'), /12 \/ 180/);

// Detail lines & table rows
assert.match(text('reth-detail'), /Minipool Oracle \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /onchain_multicall_verified/);
assert.match(text('reth-detail'), /strictly_causal_onchain_verified=true/);
assert.match(text('reth-detail'), /within_1_bps=14/);
assert.match(text('reth-detail'), /wstETH 2-Hop Forward \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /blocks=60/);
assert.match(text('reth-detail'), /timely_pairs=58/);
assert.match(text('reth-detail'), /two_hop_fills=2/);
assert.match(text('reth-detail'), /3\/3 buys · median 0 bps/);
assert.match(text('reth-detail'), /Route Arbiter \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /self_bid_collisions_admitted=0/);
assert.match(text('reth-detail'), /direct vs 2-hop: 0\.334616025 gwei/);
assert.match(text('reth-detail'), /inv vs 2-hop: 0\.454371 gwei/);
assert.match(text('reth-detail'), /inv vs direct: 1\.543374 gwei/);

const gatesHtml = text('reth-gates');
assert.match(gatesHtml, /shadow_only \/ non-direct-gate/);
assert.match(gatesHtml, new RegExp(`title="${mpSha}"`));
assert.match(gatesHtml, new RegExp(`title="${wfSha}"`));
assert.match(gatesHtml, new RegExp(`title="${raSha}"`));
assert.match(gatesHtml, /&lt;img src=x&gt;=54/);
assert.match(gatesHtml, /&lt;script&gt;x&lt;\/script&gt;: 2\.25 gwei/);
assert.doesNotMatch(gatesHtml, /<img src=x>|<script>x<\/script>/);

// 2. Partial Wave 27-30 bundle shows Insufficient evidence and honest Not loaded.
bundle = partial;
await loadRadar();
assert.match(text('reth-detail'), /natural_v4=Insufficient evidence/);
assert.match(text('reth-detail'), /Minipool Oracle: Not loaded/);
assert.match(text('reth-detail'), /Route Arbiter: Not loaded/);
assert.match(text('reth-gates'), /Not loaded/);
assert.doesNotMatch(details(), /0\.334616025|onchain_multicall_verified/);

// 3. Legacy bundle without Wave 27-30 sections omits them cleanly.
bundle = legacy;
await loadRadar();
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /Minipool Oracle|wstETH 2-Hop|Route Arbiter|0\.334616025/);

// 4. Integrity failures clear all stale Wave 27-30 displays cleanly.
const badBundles = [
  mutateSection('summary', 'reth_minipool_oracle', {report_sha256: '0'.repeat(64)}),
  mutateSection('reth-burn', 'reth_route_arbiter', {blocks_evaluated: 999}),
  mutateAllThree('reth_minipool_oracle', {counts_toward_direct_5bps_gate: true}),
  mutateAllThree('reth_wsteth_forward', {execution_eligible: true}),
  mutateAllThree('reth_route_arbiter', {promotion_evaluated: true}),
  mutateAllThree('reth_route_arbiter', {
    crossover_medians_gwei: {direct_single__vs__wsteth_two_hop: 0.33},
  }),
  {...full, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = full;
  await loadRadar();
  assert.match(text('reth-detail'), /0\.334616025/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  const stalePattern = new RegExp(
    `0\\.334616025|onchain_multicall_verified|${mpSha.slice(0, 12)}|${raSha.slice(0, 12)}`
  );
  assert.doesNotMatch(details(), stalePattern);
}

// 5. Out-of-order delayed Wave 27-30 response must not overwrite a newer legacy snapshot.
const delayed = Promise.withResolvers();
bundle = {...full, [enginesPath]: delayed.promise};
const staleLoad = loadRadar();
await new Promise(resolve => setImmediate(resolve));
bundle = legacy;
await loadRadar();
delayed.resolve(full[enginesPath]);
await staleLoad;
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /0\.334616025|onchain_multicall_verified/);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "full": full_bundle,
                "partial": partial_bundle,
                "legacy": legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_e2e_cli_to_api_to_dom_all_six_artifacts_and_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify static ES module graph links cleanly.
    sources = dashboard_sources()
    assert "radar.js" in sources

    node = shutil.which("node")
    assert node, "Node.js is required"

    # 1. Real CLI -> FastAPI -> radar.js E2E bundle with all 6+ mainnet research artifacts.
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, ra_body = _sample_wave27_30_cli_artifacts()
    lc_body = _sample_opportunity_lifecycle_cli_artifact()

    dash_path = tmp_path / "e2e_dash.json"
    direct_path = tmp_path / "e2e_direct.json"
    split_path = tmp_path / "e2e_split.json"
    mp_path = tmp_path / "e2e_mp.json"
    wf_path = tmp_path / "e2e_wf.json"
    ra_path = tmp_path / "e2e_ra.json"
    lc_path = tmp_path / "e2e_lc.json"

    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    mp_path.write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    wf_path.write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    ra_path.write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    lc_path.write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))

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

    all6_dir = tmp_path / "radar-e2e-all6"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(all6_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
            "--reth-minipool-oracle-json",
            str(mp_path),
            "--reth-wsteth-forward-json",
            str(wf_path),
            "--reth-route-arbiter-json",
            str(ra_path),
            "--opportunity-lifecycle-json",
            str(lc_path),
        ]
    )
    assert code == 0

    # 2. XSS-bait + null-rate lifecycle bundle.
    xss_report = _v2_report()
    lc_xss = _valid_opportunity_lifecycle(include_null_pool=True)
    lc_xss["pools_summary"] = {
        "<script>pool</script>": {
            "venue": "<img src=x>",
            "observations_count": 165,
            "scheduling_tier": "deep_combo",
            "price_change_rate_bps": 61,
            "liquidity_change_rate_bps": 61,
            "burn_competition_rate_bps": 181,
            "lag1_survival_net_rate_bps": 10_000,
            "lag5_survival_net_rate_bps": 10_000,
        },
        "0x" + "f2" * 32: lc_xss["pools_summary"]["0x" + "f2" * 32],
        "0x" + "5a" * 32: lc_xss["pools_summary"]["0x" + "5a" * 32],
    }
    xss_report["opportunity_lifecycle"] = lc_xss
    xss_run, _ = _write_radar_bundle(
        tmp_path / "radar-lc-xss",
        xss_report,
        manifest_overrides={"opportunity_lifecycle_sha256": lc_xss["report_sha256"]},
    )

    # 3. Partial bundle missing opportunity_lifecycle (only wsteth_forward loaded).
    partial_no_lc = _v2_report()
    partial_no_lc["reth_wsteth_forward"] = _valid_reth_wsteth_forward(include_natural_v4=False)
    partial_run, _ = _write_radar_bundle(
        tmp_path / "radar-partial-no-lc",
        partial_no_lc,
        manifest_overrides={
            "reth_wsteth_forward_sha256": partial_no_lc["reth_wsteth_forward"]["report_sha256"]
        },
    )

    # 4. Legacy v1 bundle cleanly omitting opportunity_lifecycle.
    legacy_run, _ = _write_radar_bundle(tmp_path / "radar-legacy-lc", _v1_report())

    with _radar_client(tmp_path, all6_dir) as client:
        all6_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, xss_run) as client:
        xss_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, partial_run) as client:
        partial_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, legacy_run) as client:
        legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {all6, xss, partial, legacy} = JSON.parse(readFileSync(0, 'utf8'));
const summaryPath = '/api/v1/radar/summary';
const enginesPath = '/api/v1/radar/engines';
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(all6['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = all6;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateSection = (src, routeName, sectionKey, patch) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  if (routeName === 'engines') {
    parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
  } else {
    parsed[sectionKey] = {...parsed[sectionKey], ...patch};
  }
  return {...src, [path]: JSON.stringify(parsed)};
};

const mutateAllThree = (src, sectionKey, patch) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    if (routeName === 'engines') {
      parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
    } else {
      parsed[sectionKey] = {...parsed[sectionKey], ...patch};
    }
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

// 1. All-6-artifact CLI->API->DOM snapshot renders lifecycle card, digests, badge, and pool rows.
await loadRadar();
const all6Summary = JSON.parse(all6[summaryPath]);
const ol = all6Summary.opportunity_lifecycle;
const olRepShort = ol.report_sha256.slice(0, 12);
const olModShort = ol.model_sha256.slice(0, 12);
assert.match(text('reth-status'), /execution_eligible=false/);
assert.match(text('reth-status'), /counts_toward_direct_5bps_gate=false/);
assert.match(text('reth-stats'), /Opportunity Lifecycle \(Pools \/ Blk\)/);
assert.match(text('reth-stats'), /2 \/ 12 \(flips: 2\)/);
assert.match(text('reth-detail'), /Opportunity Lifecycle \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /blocks=12/);
assert.match(text('reth-detail'), /pools=2/);
assert.match(text('reth-detail'), /tiers=\[fast_only=1, bounded_combo=0, deep_combo=1/);
assert.match(text('reth-detail'), /slow_to_fast_flips=2/);
assert.match(text('reth-detail'), new RegExp(olRepShort));
assert.match(text('reth-detail'), new RegExp(olModShort));

const gatesAll6 = text('reth-gates');
assert.match(gatesAll6, /shadow_only \/ non-direct-gate/);
assert.match(gatesAll6, new RegExp(`title="${ol.report_sha256}"`));
assert.match(gatesAll6, new RegExp(`title="${ol.model_sha256}"`));
assert.match(gatesAll6, /ekubo_eth_reth/);
assert.match(gatesAll6, /wsteth_two_hop/);
assert.match(gatesAll6, /deep_combo/);
assert.match(gatesAll6, /fast_only/);
assert.match(gatesAll6, /obs=12/);
assert.match(gatesAll6, /lag1_surv=10,000 bps/);
assert.match(gatesAll6, /lag5_surv=10,000 bps/);

// 2. XSS-bait pool_id & venue are escaped, null rates render Unknown, siblings show Not loaded.
bundle = xss;
await loadRadar();
const gatesXss = text('reth-gates');
assert.match(gatesXss, /&lt;img src=x&gt;/);
assert.match(gatesXss, /title="&lt;script&gt;pool&lt;\/script&gt;"/);
assert.doesNotMatch(gatesXss, /<img src=x>|<script>pool<\/script>/);
assert.match(gatesXss, /insufficient_evidence/);
assert.match(gatesXss, /price_churn=Unknown/);
assert.match(gatesXss, /lag1_surv=Unknown/);
assert.match(gatesXss, /lag5_surv=Unknown/);
assert.match(text('reth-detail'), /Minipool Oracle: Not loaded/);
assert.match(text('reth-detail'), /wstETH 2-Hop Forward: Not loaded/);
assert.match(text('reth-detail'), /Route Arbiter: Not loaded/);

// 3. Partial snapshot without opportunity_lifecycle renders honest Not loaded.
bundle = partial;
await loadRadar();
assert.match(text('reth-detail'), /Opportunity Lifecycle: Not loaded/);
assert.match(text('reth-gates'), /Opportunity Lifecycle.*Not loaded/);
assert.doesNotMatch(details(), new RegExp(`${olRepShort}|${olModShort}`));

// 4. Legacy snapshot without any Wave sections omits Opportunity Lifecycle cleanly.
bundle = legacy;
await loadRadar();
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /Opportunity Lifecycle|ekubo_eth_reth|deep_combo/);

// 5. Integrity / mismatch failures clear stale Opportunity Lifecycle DOM state completely.
const badBundles = [
  mutateSection(all6, 'summary', 'opportunity_lifecycle', {model_sha256: '0'.repeat(64)}),
  mutateSection(all6, 'reth-burn', 'opportunity_lifecycle', {report_sha256: '1'.repeat(64)}),
  mutateSection(all6, 'engines', 'opportunity_lifecycle', {slow_to_fast_flips: 9}),
  mutateAllThree(all6, 'opportunity_lifecycle', {execution_eligible: true}),
  mutateAllThree(all6, 'opportunity_lifecycle', {counts_toward_direct_5bps_gate: true}),
  mutateAllThree(all6, 'opportunity_lifecycle', {promotion_evaluated: true}),
  mutateAllThree(all6, 'opportunity_lifecycle', {extra_float: 1.5}),
  mutateAllThree(all6, 'opportunity_lifecycle', {
    tier_counts: {fast_only: 2, bounded_combo: 0, deep_combo: 0, insufficient_evidence: 0},
  }),
  {...all6, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = all6;
  await loadRadar();
  assert.match(text('reth-detail'), /Opportunity Lifecycle/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  const stalePattern = new RegExp(
    `Opportunity Lifecycle|ekubo_eth_reth|${olRepShort}|${olModShort}`
  );
  assert.doesNotMatch(details(), stalePattern);
}

// 6. Out-of-order delayed response must not overwrite a newer legacy snapshot.
const delayed = Promise.withResolvers();
bundle = {...all6, [enginesPath]: delayed.promise};
const staleLoad = loadRadar();
await new Promise(resolve => setImmediate(resolve));
bundle = legacy;
await loadRadar();
delayed.resolve(all6[enginesPath]);
await staleLoad;
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /Opportunity Lifecycle|ekubo_eth_reth/);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "all6": all6_bundle,
                "xss": xss_bundle,
                "partial": partial_bundle,
                "legacy": legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_e2e_cli_to_api_to_dom_all_seven_artifacts_and_dual_rust_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "radar.js" in sources

    node = shutil.which("node")
    assert node, "Node.js is required"

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave34_dual_rust_cli_artifacts()
    ca_body = _sample_campaign_attribution_cli_artifact()

    paths = {
        "dash": tmp_path / "dom7_dash.json",
        "direct": tmp_path / "dom7_direct.json",
        "split": tmp_path / "dom7_split.json",
        "mp": tmp_path / "dom7_mp.json",
        "wf": tmp_path / "dom7_wf.json",
        "ra": tmp_path / "dom7_ra.json",
        "lc": tmp_path / "dom7_lc.json",
        "ca": tmp_path / "dom7_ca.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))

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

    all7_dir = tmp_path / "radar-e2e-all7"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(all7_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(paths["dash"]),
            "--reth-direct-replay-json",
            str(paths["direct"]),
            "--reth-split-backtest-json",
            str(paths["split"]),
            "--reth-minipool-oracle-json",
            str(paths["mp"]),
            "--reth-wsteth-forward-json",
            str(paths["wf"]),
            "--reth-route-arbiter-json",
            str(paths["ra"]),
            "--opportunity-lifecycle-json",
            str(paths["lc"]),
            "--reth-campaign-attribution-json",
            str(paths["ca"]),
        ]
    )
    assert code == 0

    # 2. XSS-bait + honest divergent parity bundle.
    xss_div_report = _v2_report()
    ca_xss = _valid_reth_campaign_attribution()
    ca_xss["top_burners"][0]["address"] = "<script>burner</script>"
    ca_xss["direct_pool_counts"] = {"<img src=x>": 3}
    xss_div_report["reth_campaign_attribution"] = ca_xss

    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_route_arbiter_rust_parity(blocks=45, divergent=True),
    }
    xss_div_report["reth_route_arbiter"] = ra_div

    lc_div = _valid_opportunity_lifecycle()
    lc_div["rust_parity"] = _valid_lifecycle_rust_parity(
        model_sha256=lc_div["model_sha256"],
        pool_count=lc_div["pool_count"],
        observations_count=251,
        divergent=True,
    )
    xss_div_report["opportunity_lifecycle"] = lc_div

    xss_div_run, _ = _write_radar_bundle(
        tmp_path / "radar-w34-xss-div",
        xss_div_report,
        manifest_overrides={
            "reth_campaign_attribution_sha256": ca_xss["report_sha256"],
            "reth_route_arbiter_sha256": ra_div["report_sha256"],
            "opportunity_lifecycle_sha256": lc_div["report_sha256"],
        },
    )

    # 3. Wave 32 bundle (no campaign attribution, no rust_parity).
    w32_report = _v2_report()
    w32_report["reth_route_arbiter"] = _valid_reth_route_arbiter(joint=True)
    w32_report["opportunity_lifecycle"] = _valid_opportunity_lifecycle()
    w32_run, _ = _write_radar_bundle(
        tmp_path / "radar-w32-compat",
        w32_report,
        manifest_overrides={
            "reth_route_arbiter_sha256": w32_report["reth_route_arbiter"]["report_sha256"],
            "opportunity_lifecycle_sha256": w32_report["opportunity_lifecycle"]["report_sha256"],
        },
    )

    # 4. Legacy v1 bundle.
    legacy_run, _ = _write_radar_bundle(tmp_path / "radar-w34-legacy", _v1_report())

    with _radar_client(tmp_path, all7_dir) as client:
        all7_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, xss_div_run) as client:
        xss_div_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, w32_run) as client:
        w32_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, legacy_run) as client:
        legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {all7, xssDiv, w32, legacy} = JSON.parse(readFileSync(0, 'utf8'));
const summaryPath = '/api/v1/radar/summary';
const enginesPath = '/api/v1/radar/engines';
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(all7['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = all7;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateSection = (src, routeName, sectionKey, patch) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  if (routeName === 'engines') {
    parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
  } else {
    parsed[sectionKey] = {...parsed[sectionKey], ...patch};
  }
  return {...src, [path]: JSON.stringify(parsed)};
};

const mutateAllThree = (src, sectionKey, patch) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    if (routeName === 'engines') {
      parsed.engines[sectionKey] = {...parsed.engines[sectionKey], ...patch};
    } else {
      parsed[sectionKey] = {...parsed[sectionKey], ...patch};
    }
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

// 1. All-7-artifact + Dual-Rust parity snapshot renders cards, badges, attribution tables, digests.
await loadRadar();
const all7Summary = JSON.parse(all7[summaryPath]);
const ca = all7Summary.reth_campaign_attribution;
const caShaShort = ca.report_sha256.slice(0, 12);

assert.match(text('reth-status'), /execution_eligible=false/);
assert.match(text('reth-status'), /counts_toward_direct_5bps_gate=false/);

// Stat cards for Dual-Rust parity & Campaign Attribution
const statsText = text('reth-stats');
assert.match(statsText, /Dual-Rust Arbiter Parity/);
assert.match(statsText, /0 mismatches/);
assert.match(statsText, /2-hop 44 µs \/ arbiter 156 µs/);
assert.match(statsText, /Rust Lifecycle Parity/);
assert.match(statsText, /exact SHA-256 · 360 µs/);
assert.match(statsText, /Campaign Attribution \(Receipts \/ Runs\)/);
assert.match(statsText, /10 \/ 74 \(raw logs: 72\)/);

// Detail lines
const detailText = text('reth-detail');
assert.match(detailText, /rust_parity=\[total_mismatches=0/);
assert.match(detailText, /two_hop_zero_wei=25\/25/);
assert.match(detailText, /arbiter_exact_sha256=25\/25/);
assert.match(detailText, /exact_sha256=true, exact_dict=true, mismatches=0/);
assert.match(detailText, /py=5,600 µs \/ rust=360 µs/);
assert.match(detailText, /Campaign Attribution \[shadow_only \/ non-direct-gate\]/);
assert.match(detailText, /Campaign Attribution Route Classes:.*wsteth_two_hop=2 \(2,000 bps/);
assert.match(detailText, /Campaign Attribution Base-Fee Regimes:.*lt_0_1_gwei=3/);
assert.match(
  detailText,
  /Campaign Attribution Top Burners:.*0x1111111111111111111111111111111111111111/,
);

// Table rows: parity badges + route-class breakdown + base-fee regime matrix + top burners
const gates7 = text('reth-gates');
assert.match(gates7, /2-hop Rust: 0-wei \(44 µs\)/);
assert.match(gates7, /arbiter Rust: exact SHA-256 \(156 µs\)/);
assert.match(gates7, /exact SHA-256 \(360 µs\)/);
assert.match(gates7, new RegExp(`title="${ca.report_sha256}"`));
assert.match(gates7, /Route Class · inventory_only/);
assert.match(gates7, /Route Class · direct_eth_reth/);
assert.match(gates7, /Route Class · wsteth_two_hop/);
assert.match(gates7, /Route Class · other_multi_venue/);
assert.match(gates7, /Route Class · unverified_conservation/);
assert.match(gates7, /Base-Fee Regime · lt_0_1_gwei/);
assert.match(gates7, /Base-Fee Regime · 0_1_to_0_3_gwei/);
assert.match(gates7, /Base-Fee Regime · 0_3_to_0_6_gwei/);
assert.match(gates7, /Base-Fee Regime · 0_6_to_1_5_gwei/);
assert.match(gates7, /Base-Fee Regime · gte_1_5_gwei/);
assert.match(gates7, /Top Burner.*title="0x1111111111111111111111111111111111111111"/);

// 2. Divergent parity badges & XSS escaping on top burners.
bundle = xssDiv;
await loadRadar();
const gatesXss = text('reth-gates');
assert.match(gatesXss, /title="&lt;script&gt;burner&lt;\/script&gt;"/);
assert.doesNotMatch(gatesXss, /<script>burner<\/script>|<img src=x>/);
assert.match(gatesXss, /2 mismatches/);
assert.match(gatesXss, /1 mismatches/);
assert.match(text('reth-stats'), /2 mismatches/);
assert.match(text('reth-stats'), /1 mismatches/);

// 3. Wave 32 bundle cleanly omits rust_parity badges and shows Campaign Attribution: Not loaded.
bundle = w32;
await loadRadar();
assert.match(text('reth-detail'), /Campaign Attribution: Not loaded/);
assert.match(text('reth-gates'), /Campaign Attribution.*Not loaded/);
assert.doesNotMatch(text('reth-stats'), /Dual-Rust Arbiter Parity|Rust Lifecycle Parity/);
assert.doesNotMatch(details(), new RegExp(caShaShort));

// 4. Legacy v1 bundle omits everything cleanly.
bundle = legacy;
await loadRadar();
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /Campaign Attribution|Dual-Rust|Rust Lifecycle/);

// 5. Integrity / tamper failures across campaign attribution & rust_parity clear ALL stale DOM!
const raBase = all7Summary.reth_route_arbiter;
const lcBase = all7Summary.opportunity_lifecycle;
const badBundles = [
  mutateSection(all7, 'summary', 'reth_campaign_attribution', {report_sha256: '0'.repeat(64)}),
  mutateSection(all7, 'reth-burn', 'reth_campaign_attribution', {unique_receipts: 999}),
  mutateAllThree(all7, 'reth_campaign_attribution', {execution_eligible: true}),
  mutateAllThree(all7, 'reth_campaign_attribution', {counts_toward_direct_5bps_gate: true}),
  mutateAllThree(all7, 'reth_campaign_attribution', {extra_float: 0.5}),
  mutateAllThree(all7, 'reth_route_arbiter', {
    rust_parity: {...raBase.rust_parity, all_matched: false},
  }),
  mutateAllThree(all7, 'reth_route_arbiter', {
    rust_parity: {...raBase.rust_parity, execution_eligible: true},
  }),
  mutateAllThree(all7, 'opportunity_lifecycle', {
    rust_parity: {...lcBase.rust_parity, python_model_sha256: '1'.repeat(64)},
  }),
  mutateAllThree(all7, 'opportunity_lifecycle', {
    rust_parity: {...lcBase.rust_parity, rust_lifecycle_us: 360.5},
  }),
  {...all7, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = all7;
  await loadRadar();
  assert.match(text('reth-detail'), /Campaign Attribution/);
  assert.match(text('reth-stats'), /Dual-Rust Arbiter Parity/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(
    details(),
    new RegExp(`Campaign Attribution|Dual-Rust|Rust Lifecycle|${caShaShort}|0x111111111111`)
  );
}

// 6. Out-of-order delayed response must not overwrite a newer legacy snapshot.
const delayed = Promise.withResolvers();
bundle = {...all7, [enginesPath]: delayed.promise};
const staleLoad = loadRadar();
await new Promise(resolve => setImmediate(resolve));
bundle = legacy;
await loadRadar();
delayed.resolve(all7[enginesPath]);
await staleLoad;
assert.match(text('reth-status'), /未包含 rETH Burn 研究遥测/);
assert.doesNotMatch(details(), /Campaign Attribution|Dual-Rust|Rust Lifecycle/);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "all7": all7_bundle,
                "xssDiv": xss_div_bundle,
                "w32": w32_bundle,
                "legacy": legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_e2e_wave35_tri_rust_and_deep_campaign_telemetry_dom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "radar.js" in sources
    radar_js_source = (
        Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    ).read_text(encoding="utf-8")
    assert "innerHTML" not in radar_js_source

    node = shutil.which("node")
    assert node, "Node.js is required"

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave35_tri_rust_cli_artifacts()
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()

    paths = {
        "dash": tmp_path / "dom35_dash.json",
        "direct": tmp_path / "dom35_direct.json",
        "split": tmp_path / "dom35_split.json",
        "mp": tmp_path / "dom35_mp.json",
        "wf": tmp_path / "dom35_wf.json",
        "ra": tmp_path / "dom35_ra.json",
        "lc": tmp_path / "dom35_lc.json",
        "ca": tmp_path / "dom35_ca.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))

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

    w35_dir = tmp_path / "radar-e2e-w35"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(w35_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(paths["dash"]),
            "--reth-direct-replay-json",
            str(paths["direct"]),
            "--reth-split-backtest-json",
            str(paths["split"]),
            "--reth-minipool-oracle-json",
            str(paths["mp"]),
            "--reth-wsteth-forward-json",
            str(paths["wf"]),
            "--reth-route-arbiter-json",
            str(paths["ra"]),
            "--opportunity-lifecycle-json",
            str(paths["lc"]),
            "--reth-campaign-attribution-json",
            str(paths["ca"]),
        ]
    )
    assert code == 0

    # 2. Honest Tri-Rust direct divergence + unknown base fee bundle.
    div_report = _v2_report()
    ca_unk = _valid_wave35_reth_campaign_attribution(unknown_base_fee_count=2)
    div_report["reth_campaign_attribution"] = ca_unk
    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_tri_rust_parity(
            blocks=45, direct_divergent=True, two_hop_divergent=False
        ),
    }
    div_report["reth_route_arbiter"] = ra_div
    div_run, _ = _write_radar_bundle(
        tmp_path / "radar-w35-div",
        div_report,
        manifest_overrides={
            "reth_campaign_attribution_sha256": ca_unk["report_sha256"],
            "reth_route_arbiter_sha256": ra_div["report_sha256"],
        },
    )

    # 3. Wave 34 bundle (no direct parity, no Wave 35 deep campaign telemetry).
    w34_report = _v2_report()
    ca_w34 = _valid_reth_campaign_attribution()
    ra_w34 = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_route_arbiter_rust_parity(blocks=45, divergent=False),
    }
    w34_report["reth_campaign_attribution"] = ca_w34
    w34_report["reth_route_arbiter"] = ra_w34
    w34_run, _ = _write_radar_bundle(
        tmp_path / "radar-w34-compat-dom",
        w34_report,
        manifest_overrides={
            "reth_campaign_attribution_sha256": ca_w34["report_sha256"],
            "reth_route_arbiter_sha256": ra_w34["report_sha256"],
        },
    )

    with _radar_client(tmp_path, w35_dir) as client:
        w35_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, div_run) as client:
        div_bundle = {path: client.get(path).text for path in RADAR_ROUTES}
    with _radar_client(tmp_path, w34_run) as client:
        w34_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w35, div, w34} = JSON.parse(readFileSync(0, 'utf8'));
const summaryPath = '/api/v1/radar/summary';
const enginesPath = '/api/v1/radar/engines';
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w35['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w35;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, sectionKey, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[sectionKey] : parsed[sectionKey];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, sectionKey, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[sectionKey] : parsed[sectionKey];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Wave 35 full bundle renders Tri-Rust parity & deep campaign attribution telemetry.
await loadRadar();
const stats35 = text('reth-stats');
assert.match(stats35, /Tri-Rust Arbiter Parity/);
assert.match(stats35, /direct 90 µs \/ 2-hop 44 µs \/ arbiter 156 µs/);
assert.match(stats35, /Zero-Priority Bidding \(coinbase\.transfer proxy\)/);
assert.match(stats35, /6 \/ 10 \(6,000 bps\)/);

const detail35 = text('reth-detail');
assert.match(detail35, /direct_zero_wei=25\/25 \(pools=75, 0 mismatches/);
assert.match(
  detail35,
  /Campaign Attribution True baseFeePerGas Regimes \(unknown=0\):.*lt_0_1_gwei=4/,
);
assert.match(
  detail35,
  /Bidding Channel \(zero_priority coinbase\.transfer proxy vs EIP-1559 tip\):/,
);
assert.match(detail35, /direct_eth_reth: zero_priority=3\/3 \(10,000 bps\)/);
assert.match(
  detail35,
  /Gas Used Quantiles:.*direct_eth_reth: n=3 min=210,000 p25=210,000 median=235,000/,
);

const gates35 = text('reth-gates');
assert.match(gates35, /Tri-Rust/);
assert.match(gates35, /Direct Rust: 0-wei \(90 µs\)/);
assert.match(gates35, /2-hop Rust: 0-wei \(44 µs\)/);
assert.match(gates35, /arbiter Rust: exact SHA-256 \(156 µs\)/);
assert.match(gates35, /True baseFeePerGas · lt_0_1_gwei/);
assert.match(gates35, /True baseFeePerGas · gte_1_5_gwei/);
assert.match(gates35, /Bidding Channel · direct_eth_reth/);
assert.match(gates35, /zero_prio=10,000 bps/);
assert.match(gates35, /zero_priority\(coinbase\.transfer proxy\)=3/);
assert.match(gates35, /Gas Used · wsteth_two_hop/);
assert.match(gates35, /med_gas=280,000/);

// 2. Honest Tri-Rust direct divergence + unknown_base_fee_count=2.
bundle = div;
await loadRadar();
assert.match(text('reth-stats'), /Tri-Rust Arbiter Parity/);
assert.match(text('reth-stats'), /2 mismatches/);
assert.match(text('reth-gates'), /Direct Rust: 2 mismatches/);
assert.match(text('reth-gates'), /2-hop Rust: 0-wei \(44 µs\)/);
assert.match(text('reth-gates'), /arbiter Rust: exact SHA-256 \(156 µs\)/);
assert.match(text('reth-detail'), /True baseFeePerGas Regimes \(unknown=2\)/);
assert.match(
  text('reth-detail'),
  /unverified_conservation: zero_priority=0\/0 \(0 bps\).*med_tip=Unknown/,
);

// 3. Wave 34 bundle omits Direct/Tri-Rust badges & deep campaign attribution tables cleanly.
const w35Pattern =
  /Tri-Rust|Direct Rust:|True baseFeePerGas|Bidding Channel|Gas Used|Zero-Priority Bidding/;
bundle = w34;
await loadRadar();
assert.match(text('reth-stats'), /Dual-Rust Arbiter Parity/);
assert.doesNotMatch(details(), w35Pattern);

// 4. Fail-closed tamper matrix clears ALL stale Wave 35 DOM!
const badBundles = [
  mutateAllThree(w35, 'reth_campaign_attribution', ca => { delete ca.unknown_base_fee_count; }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => {
    ca.true_base_fee_regime_matrix.lt_0_1_gwei.max_wei_exclusive = '100000001';
  }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => { ca.unknown_base_fee_count = 1; }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => {
    ca.bidding_channel_matrix.direct_eth_reth.unknown_priority_fee_count = 1;
  }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => {
    ca.bidding_channel_matrix.inventory_only.zero_priority_share_bps = 6667;
  }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => {
    ca.gas_used_by_route_class.direct_eth_reth.p25 = 250000;
  }),
  mutateAllThree(w35, 'reth_campaign_attribution', ca => {
    ca.gas_used_by_route_class.direct_eth_reth.median = 235000.5;
  }),
  mutateAllThree(w35, 'reth_route_arbiter', ra => {
    ra.rust_parity.direct.execution_eligible = true;
  }),
  mutateAllThree(w35, 'reth_route_arbiter', ra => {
    ra.rust_parity.direct.median_rust_us = 90.5;
  }),
  mutateAllThree(w35, 'reth_route_arbiter', ra => {
    ra.rust_parity.all_matched = false;
  }),
  mutateOne(w35, 'reth-burn', 'reth_campaign_attribution', ca => {
    ca.gas_used_by_route_class.direct_eth_reth.median = 236000;
  }),
  mutateOne(w35, 'summary', 'reth_route_arbiter', ra => {
    ra.rust_parity.direct.median_rust_us = 91;
  }),
  {...w35, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w35;
  await loadRadar();
  assert.match(text('reth-stats'), /Tri-Rust Arbiter Parity/);
  assert.match(text('reth-gates'), /True baseFeePerGas · lt_0_1_gwei/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(
    details(),
    /Tri-Rust|Direct Rust:|True baseFeePerGas|Bidding Channel|Gas Used|Zero-Priority Bidding/,
  );
}

// 5. Delayed out-of-order Wave 35 response must not overwrite newer Wave 34 snapshot.
const delayed = Promise.withResolvers();
bundle = {...w35, [enginesPath]: delayed.promise};
const staleLoad = loadRadar();
await new Promise(resolve => setImmediate(resolve));
bundle = w34;
await loadRadar();
delayed.resolve(w35[enginesPath]);
await staleLoad;
assert.match(text('reth-stats'), /Dual-Rust Arbiter Parity/);
assert.doesNotMatch(details(), w35Pattern);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w35": w35_bundle,
                "div": div_bundle,
                "w34": w34_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_wave37_campaign_closeout_and_single_ffi_parity_and_tamper_clearing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full 8-artifact CLI->FastAPI->Node DOM E2E for campaign closeout & Single-FFI parity."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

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

    # 1. Full 8-artifact Wave 37 bundle (CLI -> FastAPI -> Node DOM), including >2^53 ratio!
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave37_single_ffi_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(large_volume_ratio=True)

    paths = {
        "dash": tmp_path / "ui37_dash.json",
        "direct": tmp_path / "ui37_direct.json",
        "split": tmp_path / "ui37_split.json",
        "mp": tmp_path / "ui37_mp.json",
        "wf": tmp_path / "ui37_wf.json",
        "ra": tmp_path / "ui37_ra.json",
        "lc": tmp_path / "ui37_lc.json",
        "ca": tmp_path / "ui37_ca.json",
        "cc": tmp_path / "ui37_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_body, hash_key="report_sha256"))

    w37_dir = tmp_path / "radar-ui-w37"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(w37_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )
    with _radar_client(tmp_path, w37_dir) as client:
        w37_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Single-FFI-only divergent + complete closeout without PBS drill.
    solo_report = _v2_report()
    solo_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            "mode": "shadow",
            "two_hop": None,
            "arbiter": None,
            "joint_block": _valid_joint_block_rust_parity(blocks=45, divergent=True),
            "all_matched": False,
            "total_mismatches": 2,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }
    solo_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        runs_completed=84,
        target_runs=84,
        include_pbs_drill=False,
    )
    solo_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w37-solo-div", solo_report)
    with _radar_client(tmp_path, solo_dir) as client:
        solo_div_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. XSS-bait closeout hardfork & executed_scenarios must be safely escaped.
    xss_report = _v2_report()
    xss_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        hardfork="<script>osaka</script>",
        executed_scenarios_ekubo=["<img src=x onerror=alert(1)>"],
        executed_scenarios_wsteth=["<svg onload=alert(2)>"],
    )
    xss_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w37-xss", xss_report)
    with _radar_client(tmp_path, xss_dir) as client:
        xss_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Wave 35 backward-compatibility bundle (omits closeout and joint_block).
    w35_report = _v2_report()
    w35_report["reth_minipool_oracle"] = _valid_reth_minipool_oracle()
    w35_report["reth_wsteth_forward"] = _valid_reth_wsteth_forward()
    w35_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_tri_rust_parity(blocks=45, direct_divergent=False),
    }
    w35_ol = _valid_opportunity_lifecycle()
    w35_report["opportunity_lifecycle"] = {
        **w35_ol,
        "rust_parity": _valid_lifecycle_rust_parity(model_sha256=w35_ol["model_sha256"]),
    }
    w35_report["reth_campaign_attribution"] = _valid_wave35_reth_campaign_attribution()
    w35_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w35-compat", w35_report)
    with _radar_client(tmp_path, w35_dir) as client:
        w35_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w37, soloDiv, xss, w35} = JSON.parse(readFileSync(0, 'utf8'));
const enginesPath = '/api/v1/radar/engines';
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w37['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w37;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, sectionKey, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[sectionKey] : parsed[sectionKey];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, sectionKey, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[sectionKey] : parsed[sectionKey];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Full 8-artifact Wave 37 bundle renders closeout executive card, pills, Osaka gas table,
//    and Single-FFI badge alongside Tri-Rust badges.
await loadRadar();
const stats37 = text('reth-stats');
assert.match(stats37, /7-Day Campaign Closeout \(Runs \/ Target\)/);
assert.match(stats37, /76 \/ 84 \(90\.47%\)/);
assert.match(stats37, /Tri-Rust \+ Single-FFI Arbiter Parity/);
assert.match(stats37, /direct 90 µs \/ 2-hop 44 µs \/ arbiter 156 µs \/ single-ffi 420 µs/);

const detail37 = text('reth-detail');
assert.match(
  detail37,
  /single_ffi_joint_block=25\/25 \(pools=75, rungs=475, stress=100, crossovers=75, 0 mismatches/,
);
assert.match(
  detail37,
  /7-Day Campaign Closeout \[shadow_only \/ non-direct-gate\]/,
);
assert.match(detail37, /runs=76\/84 \(90\.47%, complete=false\)/);
assert.match(detail37, /inventory_share_rises_with_base_fee=true/);
assert.match(detail37, /wsteth_eliminated_above_0_6_gwei=true/);
assert.match(
  detail37,
  /Campaign Closeout Osaka Anvil vs Mainnet \(osaka blk 26,736,330\):.*atomic_ekubo=195,111 gas/,
);

const gates37 = text('reth-gates');
assert.match(gates37, /Tri-Rust/);
assert.match(gates37, /Direct Rust: 0-wei \(90 µs\)/);
assert.match(gates37, /2-hop Rust: 0-wei \(44 µs\)/);
assert.match(gates37, /arbiter Rust: exact SHA-256 \(156 µs\)/);
assert.match(gates37, /Single-FFI: exact \(420 µs\)/);
assert.match(gates37, /7-Day Campaign Closeout/);
assert.match(gates37, /inventory_share_rises_with_base_fee=true/);
assert.match(gates37, /wsteth_eliminated_above_0_6_gwei=true/);
assert.match(gates37, /Osaka Anvil vs Mainnet · atomic_ekubo \(direct_eth_reth\)/);
assert.match(gates37, /Osaka Anvil vs Mainnet · atomic_wsteth_two_hop \(wsteth_two_hop\)/);
assert.match(gates37, /beats_mainnet_min=true/);
assert.match(gates37, /vs_median=\+44\.69%/);
assert.match(gates37, /vs_min=\+4\.55%/);

// 2. Single-FFI-only divergent + complete closeout without PBS drill.
bundle = soloDiv;
await loadRadar();
assert.match(text('reth-stats'), /Single-FFI Joint-Block Parity/);
assert.match(text('reth-stats'), /2 mismatches · single-ffi 420 µs/);
assert.match(text('reth-stats'), /84 \/ 84 \(100\.00%\) · COMPLETE/);
assert.match(text('reth-gates'), /Single-FFI: 2 mismatches/);
assert.doesNotMatch(
  text('reth-gates'),
  /Tri-Rust|Direct Rust:|2-hop Rust:|arbiter Rust:|Osaka Anvil vs Mainnet/,
);

// 3. XSS payloads in hardfork & executed_scenarios are escaped (no raw HTML tags in table).
bundle = xss;
await loadRadar();
const gatesXss = text('reth-gates');
assert.doesNotMatch(gatesXss, /<script>osaka<\/script>|<img src=x|<svg onload=/);
assert.match(gatesXss, /&lt;script&gt;osaka&lt;\/script&gt;/);
assert.match(gatesXss, /&lt;img src=x onerror=alert\(1\)&gt;/);
assert.match(gatesXss, /&lt;svg onload=alert\(2\)&gt;/);

// 4. Wave 35 backward compatibility omits Single-FFI and Campaign Closeout cards/tables cleanly.
const w37Pattern = new RegExp([
  'Single-FFI',
  '7-Day Campaign Closeout',
  'Osaka Anvil vs Mainnet',
  'beats_mainnet_min',
  'inventory_share_rises_with_base_fee',
  'wsteth_eliminated_above_0_6_gwei',
].join('|'));
bundle = w35;
await loadRadar();
assert.match(text('reth-stats'), /Tri-Rust Arbiter Parity/);
assert.match(text('reth-detail'), /Campaign Closeout: Not loaded/);
assert.doesNotMatch(details(), w37Pattern);

// 5. Fail-closed tamper matrix clears ALL stale Wave 37 DOM!
const badBundles = [
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.completion_bps = 9048;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.campaign_complete = true;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.empirical_regime_validation.inventory_share_rises_with_base_fee = false;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.empirical_regime_validation.wsteth_eliminated_above_0_6_gwei = false;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.executor_gas_benchmarks.osaka_anvil_vs_mainnet.atomic_ekubo.beats_mainnet_min = false;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.executor_gas_benchmarks.osaka_anvil_vs_mainnet.atomic_ekubo.savings_vs_min_bps = 456;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.safety_and_gate_status.execution_eligible = true;
  }),
  mutateAllThree(w37, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.runs_completed = 76.5;
  }),
  mutateAllThree(w37, 'reth_route_arbiter', ra => {
    ra.rust_parity.joint_block.execution_eligible = true;
  }),
  mutateAllThree(w37, 'reth_route_arbiter', ra => {
    ra.rust_parity.joint_block.median_rust_us = 420.5;
  }),
  mutateAllThree(w37, 'reth_route_arbiter', ra => {
    ra.rust_parity.joint_block.all_exact_matched = false;
  }),
  mutateAllThree(w37, 'reth_route_arbiter', ra => {
    ra.rust_parity.all_matched = false;
  }),
  mutateOne(w37, 'reth-burn', 'reth_campaign_closeout', cc => {
    cc.campaign_progress.rpc_cost_usd_micros = 1;
  }),
  mutateOne(w37, 'summary', 'reth_route_arbiter', ra => {
    ra.rust_parity.joint_block.median_rust_us = 421;
  }),
  {...w37, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w37;
  await loadRadar();
  assert.match(text('reth-stats'), /7-Day Campaign Closeout/);
  assert.match(text('reth-gates'), /Single-FFI: exact \(420 µs\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w37Pattern);
}

// 6. Delayed out-of-order Wave 37 response must not overwrite newer Wave 35 snapshot.
const delayed = Promise.withResolvers();
bundle = {...w37, [enginesPath]: delayed.promise};
const staleLoad = loadRadar();
await new Promise(resolve => setImmediate(resolve));
bundle = w35;
await loadRadar();
delayed.resolve(w37[enginesPath]);
await staleLoad;
assert.match(text('reth-stats'), /Tri-Rust Arbiter Parity/);
assert.doesNotMatch(details(), w37Pattern);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w37": w37_bundle,
                "soloDiv": solo_div_bundle,
                "xss": xss_bundle,
                "w35": w35_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_wave38_three_path_closeout_rendering_xss_and_tamper_clearing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full 8-artifact Wave 38 3-path CLI->FastAPI->Node DOM E2E with zero innerHTML."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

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

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave37_single_ffi_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_w38_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=105_432,
        large_volume_ratio=True,
    )

    paths = {
        "dash": tmp_path / "ui38_dash.json",
        "direct": tmp_path / "ui38_direct.json",
        "split": tmp_path / "ui38_split.json",
        "mp": tmp_path / "ui38_mp.json",
        "wf": tmp_path / "ui38_wf.json",
        "ra": tmp_path / "ui38_ra.json",
        "lc": tmp_path / "ui38_lc.json",
        "ca": tmp_path / "ui38_ca.json",
        "cc": tmp_path / "ui38_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_w38_body, hash_key="report_sha256"))

    w38_dir = tmp_path / "radar-ui-w38"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(w38_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )
    with _radar_client(tmp_path, w38_dir) as client:
        w38_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # Legacy Wave 36/37 2-path closeout bundle (no inventory execution keys).
    w36_report = _v2_report()
    w36_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        include_wave38_inventory=False
    )
    w36_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w36-compat", w36_report)
    with _radar_client(tmp_path, w36_dir) as client:
        w36_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # XSS payload inside inventory executed_scenarios is escaped cleanly.
    xss_report = _v2_report()
    xss_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        include_wave38_inventory=True,
        inventory_gas=105_432,
        executed_scenarios_inventory=["<img src=x onerror=alert(3)>"],
    )
    xss_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w38-xss", xss_report)
    with _radar_client(tmp_path, xss_dir) as client:
        xss_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w38, w36, xss} = JSON.parse(readFileSync(0, 'utf8'));
const capacity = JSON.parse(w38['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w38;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines.reth_campaign_closeout
      : parsed.reth_campaign_closeout;
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

// 1. Wave 38 3-path bundle renders all 3 Osaka rows, OasisInventoryBurnExecutor badge,
//    all_three_paths_executed_onchain=true, and 3-path execution card.
await loadRadar();
const stats38 = text('reth-stats');
assert.match(stats38, /Osaka 3-Path Execution \(All 3 \/ Inventory Gas\)/);
assert.match(stats38, /3\/3 ON-CHAIN · inv 105,432 gas/);

const detail38 = text('reth-detail');
assert.match(
  detail38,
  new RegExp(
    'inventory=105,432 gas vs inventory_only ' +
    '\\(vs_median=\\+56\\.96%, vs_min=\\+23\\.12%, beats_mainnet_min=true\\)',
  ),
);
assert.match(
  detail38,
  /all_three_paths_executed_onchain=true · executed_inventory_gas_used=105,432/,
);

const gates38 = text('reth-gates');
assert.match(gates38, /all_three_paths_executed_onchain=true/);
assert.match(gates38, /Osaka Anvil vs Mainnet · atomic_ekubo \(direct_eth_reth\)/);
assert.match(gates38, /Osaka Anvil vs Mainnet · atomic_wsteth_two_hop \(wsteth_two_hop\)/);
assert.match(gates38, /Osaka Anvil vs Mainnet · inventory \(inventory_only\)/);
assert.match(gates38, /OasisInventoryBurnExecutor/);
assert.match(gates38, /vs_median=\+56\.96%/);
assert.match(gates38, /vs_min=\+23\.12%/);

// 2. Legacy Wave 36/37 2-path bundle omits 3-path card & inventory row cleanly.
const invOnlyPattern = new RegExp([
  'Osaka 3-Path Execution',
  'OasisInventoryBurnExecutor',
  'all_three_paths_executed_onchain',
  'Osaka Anvil vs Mainnet · inventory',
].join('|'));
bundle = w36;
await loadRadar();
assert.match(text('reth-gates'), /Osaka Anvil vs Mainnet · atomic_ekubo \(direct_eth_reth\)/);
assert.doesNotMatch(details(), invOnlyPattern);

// 3. XSS payload in inventory executed_scenarios is escaped cleanly.
bundle = xss;
await loadRadar();
const gatesXss = text('reth-gates');
assert.doesNotMatch(gatesXss, /<img src=x onerror=alert\(3\)>/);
assert.match(gatesXss, /&lt;img src=x onerror=alert\(3\)&gt;/);

// 4. Wave 38 3-path fail-closed tamper matrix wipes ALL stale Wave 38 DOM.
const w38Pattern = new RegExp([
  'Osaka 3-Path Execution',
  'OasisInventoryBurnExecutor',
  'all_three_paths_executed_onchain',
  'Osaka Anvil vs Mainnet',
].join('|'));
const badBundles = [
  mutateAllThree(w38, cc => {
    cc.executor_gas_benchmarks.osaka_anvil_vs_mainnet.inventory.beats_mainnet_min = false;
  }),
  mutateAllThree(w38, cc => {
    cc.executor_gas_benchmarks.osaka_anvil_vs_mainnet.inventory.savings_vs_min_bps = 2313;
  }),
  mutateAllThree(w38, cc => {
    cc.executor_gas_benchmarks.pbs_drill_summary.all_three_paths_executed_onchain = false;
  }),
  mutateAllThree(w38, cc => {
    cc.executor_gas_benchmarks.pbs_drill_summary.executed_inventory_gas_used = 105432.5;
  }),
  mutateAllThree(w38, cc => {
    delete cc.executor_gas_benchmarks.osaka_anvil_vs_mainnet.inventory;
  }),
  mutateAllThree(w38, cc => {
    delete cc.executor_gas_benchmarks.pbs_drill_summary.all_three_paths_executed_onchain;
  }),
];
for (const bad of badBundles) {
  bundle = w38;
  await loadRadar();
  assert.match(text('reth-gates'), /OasisInventoryBurnExecutor/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w38Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w38": w38_bundle, "w36": w36_bundle, "xss": xss_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_wave39_six_kernel_penta_rust_joint_verdict_and_tamper_clearing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full 6/6 Rust parity (Penta-Rust + Lifecycle) CLI->FastAPI->Node DOM E2E with 0 innerHTML."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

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

    # 1. Full 8-artifact Wave 39 bundle with 6/6 Rust kernels (Penta-Rust + Lifecycle).
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave39_penta_rust_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=142_888,
        large_volume_ratio=True,
    )

    paths = {
        "dash": tmp_path / "ui39_dash.json",
        "direct": tmp_path / "ui39_direct.json",
        "split": tmp_path / "ui39_split.json",
        "mp": tmp_path / "ui39_mp.json",
        "wf": tmp_path / "ui39_wf.json",
        "ra": tmp_path / "ui39_ra.json",
        "lc": tmp_path / "ui39_lc.json",
        "ca": tmp_path / "ui39_ca.json",
        "cc": tmp_path / "ui39_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_body, hash_key="report_sha256"))

    w39_dir = tmp_path / "radar-ui-w39"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(w39_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )
    with _radar_client(tmp_path, w39_dir) as client:
        w39_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Solo 1-FFI Verdict divergent bundle (no direct/two_hop/arbiter/joint_block).
    solo_report = _v2_report()
    solo_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            "mode": "shadow",
            "two_hop": None,
            "arbiter": None,
            "joint_verdict": _valid_joint_verdict_rust_parity(blocks=45, divergent=True),
            "all_matched": False,
            "total_mismatches": 2,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }
    solo_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w39-solo-div", solo_report)
    with _radar_client(tmp_path, solo_dir) as client:
        solo_div_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 37/38 bundle (4-kernel route arbiter without joint_verdict).
    w37_report = _v2_report()
    w37_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            **_valid_penta_rust_parity(blocks=45, joint_verdict_divergent=False),
        },
    }
    w37_report["reth_route_arbiter"]["rust_parity"].pop("joint_verdict")
    w37_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w39-w37-compat", w37_report)
    with _radar_client(tmp_path, w37_dir) as client:
        w37_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w39, soloDiv, w37} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w39['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w39;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines.reth_route_arbiter
      : parsed.reth_route_arbiter;
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines'
    ? parsed.engines.reth_route_arbiter
    : parsed.reth_route_arbiter;
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Full 6/6 Rust parity (Penta-Rust + Lifecycle) renders card, row, badges, and detail text.
await loadRadar();
const stats39 = text('reth-stats');
assert.match(stats39, /Penta-Rust Arbiter Parity/);
assert.match(
  stats39,
  /direct 90 µs \/ 2-hop 44 µs \/ arbiter 156 µs \/ single-ffi 420 µs \/ 1-ffi-verdict 92 µs/,
);
assert.match(stats39, /6\/6 Rust Parity \(Penta \+ Lifecycle\)/);
assert.match(stats39, /6\/6 matched · 0 mismatches · 1-ffi-verdict 92 µs/);

const detail39 = text('reth-detail');
assert.match(
  detail39,
  /single_ffi_joint_verdict=25\/25 \(stress_verdicts=100, crossovers=75, 0 mismatches/,
);

const gates39 = text('reth-gates');
assert.match(gates39, /Penta-Rust/);
assert.match(gates39, /Direct Rust: 0-wei \(90 µs\)/);
assert.match(gates39, /2-hop Rust: 0-wei \(44 µs\)/);
assert.match(gates39, /arbiter Rust: exact SHA-256 \(156 µs\)/);
assert.match(gates39, /Single-FFI: exact \(420 µs\)/);
assert.match(gates39, /1-FFI Verdict \(sub-100us\): exact \(92 µs\)/);
assert.match(gates39, /Route Arbiter · 1-FFI Verdict \(sub-100us\)/);
assert.match(gates39, /Opportunity Lifecycle/);

// 2. Solo 1-FFI Verdict divergent renders cleanly without other kernels.
bundle = soloDiv;
await loadRadar();
assert.match(text('reth-stats'), /1-FFI Verdict Parity \(sub-100us\)/);
assert.match(text('reth-stats'), /2 mismatches · 1-ffi-verdict 92 µs/);
assert.match(text('reth-gates'), /1-FFI Verdict: 2 mismatches/);
assert.doesNotMatch(
  text('reth-gates'),
  /Penta-Rust|Tri-Rust|Direct Rust:|2-hop Rust:|arbiter Rust:|Single-FFI:/,
);

// 3. Wave 37/38 backward compatibility omits Penta-Rust & 1-FFI Verdict cleanly.
const w39Pattern = new RegExp([
  'Penta-Rust',
  '1-FFI Verdict',
  '1-ffi-verdict',
  'single_ffi_joint_verdict',
  '6/6 Rust Parity',
].join('|'));
bundle = w37;
await loadRadar();
assert.match(text('reth-stats'), /Tri-Rust \+ Single-FFI Arbiter Parity/);
assert.doesNotMatch(details(), w39Pattern);

// 4. Fail-closed tamper matrix on joint_verdict wipes ALL stale Wave 39 DOM!
const badBundles = [
  mutateAllThree(w39, ra => { ra.rust_parity.joint_verdict.execution_eligible = true; }),
  mutateAllThree(w39, ra => { ra.rust_parity.joint_verdict.release_permitted = true; }),
  mutateAllThree(w39, ra => { ra.rust_parity.joint_verdict.median_rust_us = 92.5; }),
  mutateAllThree(w39, ra => { ra.rust_parity.joint_verdict.all_exact_matched = false; }),
  mutateAllThree(w39, ra => {
    ra.rust_parity.joint_verdict.blocks_compared = 26;
    ra.rust_parity.joint_verdict.blocks_all_exact = 26;
  }),
  mutateAllThree(w39, ra => { ra.rust_parity.total_mismatches = 1; }),
  mutateOne(w39, 'summary', ra => { ra.rust_parity.joint_verdict.median_rust_us = 93; }),
  {...w39, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w39;
  await loadRadar();
  assert.match(text('reth-gates'), /1-FFI Verdict \(sub-100us\): exact \(92 µs\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w39Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w39": w39_bundle, "soloDiv": solo_div_bundle, "w37": w37_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_wave41_seven_kernel_hexa_rust_size_sweep_and_7d_window_dom_and_tamper_clearing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full 7/7 Rust parity (Hexa + Lifecycle) + 7.00-Day Window Certified E2E with 0 innerHTML."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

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

    # 1. Full Wave 41 bundle: 7/7 Rust Parity (Hexa + Lifecycle) + 7.00-Day Window Certified.
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave41_hexa_rust_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=146_900,
        large_volume_ratio=True,
        include_wave41_window=True,
        forward_event_span_seconds=604_800,
    )

    paths = {
        "dash": tmp_path / "ui41_dash.json",
        "direct": tmp_path / "ui41_direct.json",
        "split": tmp_path / "ui41_split.json",
        "mp": tmp_path / "ui41_mp.json",
        "wf": tmp_path / "ui41_wf.json",
        "ra": tmp_path / "ui41_ra.json",
        "lc": tmp_path / "ui41_lc.json",
        "ca": tmp_path / "ui41_ca.json",
        "cc": tmp_path / "ui41_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_body, hash_key="report_sha256"))

    w41_dir = tmp_path / "radar-ui-w41"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(w41_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )
    with _radar_client(tmp_path, w41_dir) as client:
        w41_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Wave 41 IN_PROGRESS closeout + solo divergent 1-FFI Size Sweep bundle.
    solo_report = _v2_report()
    solo_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            "mode": "shadow",
            "two_hop": None,
            "arbiter": None,
            "size_sweep": _valid_size_sweep_rust_parity(blocks=45, divergent=True),
            "all_matched": False,
            "total_mismatches": 2,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }
    solo_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        runs_completed=83,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=True,
        forward_event_span_seconds=603_900,
    )
    solo_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w41-solo-div", solo_report)
    with _radar_client(tmp_path, solo_dir) as client:
        solo_div_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 39 bundle (6/6 Penta-Rust + 16-key closeout without Wave 41 fields).
    w39_report = _v2_report()
    w39_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_penta_rust_parity(blocks=45, joint_verdict_divergent=False),
    }
    w39_lc = _valid_opportunity_lifecycle()
    w39_report["opportunity_lifecycle"] = {
        **w39_lc,
        "rust_parity": _valid_lifecycle_rust_parity(
            model_sha256=w39_lc["model_sha256"], divergent=False
        ),
    }
    w39_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=False,
    )
    w39_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w41-w39-compat", w39_report)
    with _radar_client(tmp_path, w39_dir) as client:
        w39_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w41, soloDiv, w39} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w41['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w41;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, sectionKey, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines[sectionKey]
      : parsed[sectionKey];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, sectionKey, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines'
    ? parsed.engines[sectionKey]
    : parsed[sectionKey];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Full 7/7 Rust parity (Hexa + Lifecycle) + 7.00-Day Window Certified renders cleanly.
await loadRadar();
const stats41 = text('reth-stats');
assert.match(stats41, /Hexa-Rust Arbiter Parity/);
assert.match(
  stats41,
  new RegExp(
    'direct 90 µs / 2-hop 44 µs / arbiter 156 µs / ' +
    'single-ffi 420 µs / 1-ffi-verdict 92 µs / 1-ffi-sweep 138 µs',
  ),
);
assert.match(stats41, /7\/7 Rust Parity \(Hexa \+ Lifecycle\)/);
assert.match(stats41, /7\/7 matched · 0 mismatches · 1-ffi-sweep 138 µs/);
assert.match(stats41, /7\.00-Day Window Certified/);
assert.match(stats41, /YES \(604,800 s · 84\/84 runs · 0 gaps\)/);

const detail41 = text('reth-detail');
assert.match(
  detail41,
  /single_ffi_size_sweep=25\/25 \(sizes=175, beats_fixed=11, eip4895_injected=4, 0 mismatches/,
);
assert.match(detail41, /forward_event_span_seconds=604,800 · seven_day_window_satisfied=true/);

const gates41 = text('reth-gates');
assert.match(gates41, /Hexa-Rust/);
assert.match(gates41, /1-FFI Size Sweep \(7-size\): exact \(138 µs\)/);
assert.match(gates41, /Route Arbiter · 1-FFI Size Sweep \(7-size\)/);
assert.match(gates41, /7\.00-Day Window Certified/);

// 2. Solo divergent 1-FFI Size Sweep + 7.00-Day Window IN_PROGRESS renders cleanly.
bundle = soloDiv;
await loadRadar();
assert.match(text('reth-stats'), /1-FFI Size Sweep \(7-size\)/);
assert.match(text('reth-stats'), /2 mismatches · 1-ffi-sweep 138 µs/);
assert.match(text('reth-stats'), /IN_PROGRESS \(603,900 s · 83\/84 runs\)/);
assert.match(text('reth-gates'), /1-FFI Size Sweep \(7-size\): 2 mismatches/);
assert.match(text('reth-gates'), /7\.00-Day Window IN_PROGRESS/);
assert.doesNotMatch(
  text('reth-gates'),
  /Hexa-Rust|Penta-Rust|Tri-Rust|Direct Rust:|2-hop Rust:|arbiter Rust:|Single-FFI:/,
);

// 3. Wave 39 backward compatibility omits Hexa-Rust, 7/7, Size Sweep, & 7.00-Day Window Certified.
const w41Pattern = new RegExp([
  'Hexa-Rust',
  '1-FFI Size Sweep',
  '1-ffi-sweep',
  'single_ffi_size_sweep',
  '7/7 Rust Parity',
  '7\\.00-Day Window',
].join('|'));
bundle = w39;
await loadRadar();
assert.match(text('reth-stats'), /Penta-Rust Arbiter Parity/);
assert.match(text('reth-stats'), /6\/6 Rust Parity \(Penta \+ Lifecycle\)/);
assert.doesNotMatch(details(), w41Pattern);

// 4. Fail-closed tamper matrix on size_sweep & 7d window wipes ALL stale Wave 41 DOM!
const badBundles = [
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.execution_eligible = true;
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.release_permitted = true;
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.median_rust_us = 138.5;
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.speedup_ratio = {numerator: 140, denominator: 2};
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.optimal_route_win_counts.none += 1;
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.optimal_size_beats_fixed_probe_blocks = 26;
  }),
  mutateAllThree(w41, 'reth_route_arbiter', ra => {
    ra.rust_parity.total_mismatches = 1;
  }),
  mutateOne(w41, 'summary', 'reth_route_arbiter', ra => {
    ra.rust_parity.size_sweep.median_rust_us = 139;
  }),
  mutateAllThree(w41, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.seven_day_window_satisfied = false;
  }),
  mutateAllThree(w41, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.forward_event_span_seconds = 604799;
  }),
  mutateAllThree(w41, 'reth_campaign_closeout', cc => {
    cc.campaign_progress.forward_event_span_seconds = 604800.5;
  }),
  mutateAllThree(w41, 'reth_campaign_closeout', cc => {
    delete cc.campaign_progress.seven_day_window_satisfied;
  }),
  mutateOne(w41, 'reth-burn', 'reth_campaign_closeout', cc => {
    cc.campaign_progress.forward_event_span_seconds = 604801;
  }),
  {...w41, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w41;
  await loadRadar();
  assert.match(text('reth-gates'), /1-FFI Size Sweep \(7-size\): exact \(138 µs\)/);
  assert.match(text('reth-gates'), /7\.00-Day Window Certified/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w41Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w41": w41_bundle, "soloDiv": solo_div_bundle, "w39": w39_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_radar_view_wave42_capacity_bounded_size_sweep_dom_and_tamper_clearing(
    tmp_path: Path,
) -> None:
    """Wave 42 capacity-bounded size_sweep renders cleanly with 0 innerHTML & wipes stale DOM."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 42 collateral-bounded bundle.
    w42_col_report = _v2_report()
    ss_col = _valid_size_sweep_rust_parity(blocks=30, divergent=False)
    ss_col["optimal_route_win_counts"] = {
        "direct_single": 5,
        "direct_split": 0,
        "light_inventory": 0,
        "none": 20,
        "wsteth_two_hop": 5,
    }
    ss_col["capacity_mode"] = "collateral"
    ss_col["blocks_capacity_exhausted"] = 20
    ss_col["blocks_unbounded_would_revert"] = 28
    ss_col["capacity_cap_sizes_injected"] = 8
    ss_col["total_sizes_filtered_by_capacity"] = 160
    penta_30 = _valid_penta_rust_parity(blocks=30, joint_verdict_divergent=False)
    w42_col_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "blocks_evaluated": 30,
        "overlap_blocks_count": 30,
        "route_win_counts": {
            "direct_single": 10,
            "direct_split": 0,
            "light_inventory": 10,
            "none": 0,
            "wsteth_two_hop": 10,
        },
        "rust_parity": {
            **penta_30,
            "size_sweep": ss_col,
            "all_matched": True,
            "total_mismatches": 0,
        },
    }
    w42_col_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w42-col", w42_col_report)
    with _radar_client(tmp_path, w42_col_dir) as client:
        w42_col_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Wave 42 collateral_plus_eip4895-bounded bundle.
    w42_eip_report = copy.deepcopy(w42_col_report)
    w42_eip_report["reth_route_arbiter"]["rust_parity"]["size_sweep"]["capacity_mode"] = (
        "collateral_plus_eip4895"
    )
    w42_eip_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w42-eip", w42_eip_report)
    with _radar_client(tmp_path, w42_eip_dir) as client:
        w42_eip_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 41 unbounded bundle (must omit all Wave 42 capacity labels).
    w41_report = _v2_report()
    w41_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_hexa_rust_parity(blocks=45, size_sweep_divergent=False),
    }
    w41_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w42-legacy-w41", w41_report)
    with _radar_client(tmp_path, w41_dir) as client:
        w41_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w42Col, w42Eip, w41} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w42Col['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w42Col;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines.reth_route_arbiter
      : parsed.reth_route_arbiter;
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines'
    ? parsed.engines.reth_route_arbiter
    : parsed.reth_route_arbiter;
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w42Pattern = new RegExp([
  'Capacity Mode',
  'Reverts Prevented',
  'Capacity-Exhausted Blocks',
  'Boundary q_cap Injected',
  'cap:collateral',
  'capacity_mode=',
  'reverts_prevented=',
].join('|'));

// 1. Wave 42 collateral mode renders all capacity telemetry cleanly.
await loadRadar();
const statsCol = text('reth-stats');
assert.match(statsCol, /Capacity Mode/);
assert.match(statsCol, /collateral \(filtered: 160\/210\)/);
assert.match(statsCol, /Reverts Prevented \(Unbounded > Cap\)/);
assert.match(statsCol, /28 \/ 30/);
assert.match(statsCol, /Capacity-Exhausted Blocks/);
assert.match(statsCol, /20 \/ 30/);
assert.match(statsCol, /Boundary q_cap Injected/);
assert.match(statsCol, /8 \/ 30/);
assert.match(
  text('reth-detail'),
  new RegExp(
    'capacity_mode=collateral, reverts_prevented=28, ' +
    'capacity_exhausted=20, q_cap_injected=8, sizes_filtered=160',
  ),
);
assert.match(text('reth-gates'), /Capacity Mode: collateral/);
assert.match(text('reth-gates'), /cap:collateral/);
assert.match(text('reth-gates'), /reverts_prevented=28\/30/);

// 2. Wave 42 collateral_plus_eip4895 mode renders cleanly.
bundle = w42Eip;
await loadRadar();
assert.match(text('reth-stats'), /collateral_plus_eip4895 \(filtered: 160\/210\)/);
assert.match(text('reth-gates'), /cap:collateral_plus_eip4895/);

// 3. Wave 41 unbounded bundle omits all Wave 42 capacity labels.
bundle = w41;
await loadRadar();
assert.doesNotMatch(details(), w42Pattern);

// 4. Fail-closed tamper matrix on Wave 42 capacity fields wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.capacity_mode = 'unbounded';
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.capacity_mode = 'live';
  }),
  mutateAllThree(w42Col, ra => {
    delete ra.rust_parity.size_sweep.capacity_mode;
  }),
  mutateAllThree(w42Col, ra => {
    delete ra.rust_parity.size_sweep.total_sizes_filtered_by_capacity;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.total_sizes_filtered_by_capacity = 160.5;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.blocks_capacity_exhausted = 29;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.blocks_unbounded_would_revert = 31;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.capacity_cap_sizes_injected = 31;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.total_sizes_filtered_by_capacity = 211;
  }),
  mutateAllThree(w42Col, ra => {
    ra.rust_parity.size_sweep.total_sizes_filtered_by_capacity = 27;
  }),
  mutateOne(w42Col, 'summary', ra => {
    ra.rust_parity.size_sweep.blocks_unbounded_would_revert = 27;
  }),
  {...w42Col, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w42Col;
  await loadRadar();
  assert.match(text('reth-stats'), /Reverts Prevented \(Unbounded > Cap\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w42Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w42Col": w42_col_bundle, "w42Eip": w42_eip_bundle, "w41": w41_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave43_inflow_backtest_renders_pure_dom_and_clears_stale_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 43 10th radar artifact renders pure DOM (0 innerHTML) & clears stale DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 43 bundle with valid reth_inflow_backtest.
    w43_report = _v2_report()
    w43_report["reth_inflow_backtest"] = _valid_reth_inflow_backtest()
    w43_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w43-inflow",
        w43_report,
        manifest_overrides={
            "reth_inflow_backtest_sha256": w43_report["reth_inflow_backtest"]["report_sha256"]
        },
    )
    with _radar_client(tmp_path, w43_dir) as client:
        w43_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 42 bundle omitting reth_inflow_backtest.
    w42_report = _v2_report()
    w42_report["reth_campaign_closeout"] = _valid_reth_campaign_closeout()
    w42_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w43-legacy-w42", w42_report)
    with _radar_client(tmp_path, w42_dir) as client:
        w42_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w43, w42} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w43['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w43;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines.reth_inflow_backtest
      : parsed.reth_inflow_backtest;
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines'
    ? parsed.engines.reth_inflow_backtest
    : parsed.reth_inflow_backtest;
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w43Pattern = new RegExp([
  'Bundled Minipool Dominance',
  '0d / 1d / 2d Packed Coverage',
  'Dominant Bucket',
  '0d-2d Gas Beats Observed Winners',
  '7-Day Counterfactual BaseFee Gas Savings',
  'Inflow Event Backtest',
  'counterfactual_only',
].join('|'));

// 1. Valid Wave 43 inflow backtest renders all 5 KPI cards, details, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Bundled Minipool Dominance \(1d\+\)/);
assert.match(stats, /85 \/ 100 \(85\.00%\)/);
assert.match(stats, /0d \/ 1d \/ 2d Packed Coverage/);
assert.match(stats, /90 \/ 100 \(90\.00%\)/);
assert.match(stats, /Dominant Bucket/);
assert.match(stats, /1d \(55 · 55\.00%\)/);
assert.match(stats, /0d-2d Gas Beats Observed Winners/);
assert.match(stats, /80 \/ 90 \(88\.88%\)/);
assert.match(stats, /7-Day Counterfactual BaseFee Gas Savings/);
assert.match(stats, /0\.002200 ETH/);
assert.match(text('reth-detail'), /Inflow Event Backtest \(0d-4\+d\)/);
assert.match(text('reth-detail'), /counterfactual_only=true/);
assert.match(text('reth-gates'), /Inflow Event Backtest \(0d-4\+d\)/);
assert.match(text('reth-gates'), /Inflow Event Counterfactual Gas Edge \(0d-2d\)/);

// 2. Legacy Wave 42 bundle omitting reth_inflow_backtest omits all Wave 43 inflow labels.
bundle = w42;
await loadRadar();
assert.doesNotMatch(details(), w43Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w43, ib => { ib.schema = 'oasis.reth-inflow-event-backtest.v99'; }),
  mutateAllThree(w43, ib => { ib.execution_eligible = true; }),
  mutateAllThree(w43, ib => { ib.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w43, ib => { ib.gas_model.inventory_0d_gas = 147395.5; }),
  mutateAllThree(w43, ib => { ib.inflow_dominance.total_receipts = 101; }),
  mutateAllThree(w43, ib => { ib.inflow_dominance.bundled_minipool_share_bps = 8501; }),
  mutateAllThree(w43, ib => { ib.inflow_dominance.packed_0d_1d_2d_coverage_receipts = 89; }),
  mutateAllThree(w43, ib => { ib.inflow_dominance.dominant_minipool_bucket = '0d'; }),
  mutateAllThree(w43, ib => { ib.burn_clustering.burns_per_1000_blocks_bps = 1; }),
  mutateAllThree(w43, ib => { ib.counterfactual_packed_gas_edge.is_counterfactual = false; }),
  mutateAllThree(w43, ib => {
    ib.counterfactual_packed_gas_edge.executable_profit_guarantee = true;
  }),
  mutateAllThree(w43, ib => {
    ib.counterfactual_packed_gas_edge['0d_to_2d_total'].total_base_fee_savings_wei = '0';
  }),
  mutateOne(w43, 'summary', ib => {
    ib.inflow_dominance.dominant_minipool_bucket = '0d';
  }),
  {...w43, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w43;
  await loadRadar();
  assert.match(text('reth-stats'), /Bundled Minipool Dominance \(1d\+\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w43Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w43": w43_bundle, "w42": w42_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave44_deposit_probe_renders_pure_dom_and_clears_stale_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 44 11th radar artifact renders pure DOM (0 innerHTML) & clears stale DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 44 bundle with valid reth_deposit_probe.
    w44_report = _v2_report()
    w44_report["reth_deposit_probe"] = _valid_reth_deposit_probe()
    w44_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w44-deposit-probe",
        w44_report,
        manifest_overrides={
            "reth_deposit_probe_sha256": w44_report["reth_deposit_probe"]["report_sha256"]
        },
    )
    with _radar_client(tmp_path, w44_dir) as client:
        w44_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 43 bundle omitting reth_deposit_probe.
    w43_report = _v2_report()
    w43_report["reth_inflow_backtest"] = _valid_reth_inflow_backtest()
    w43_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w44-legacy-w43", w43_report)
    with _radar_client(tmp_path, w43_dir) as client:
        w43_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w44, w43} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w44['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w44;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines'
      ? parsed.engines.reth_deposit_probe
      : parsed.reth_deposit_probe;
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines'
    ? parsed.engines.reth_deposit_probe
    : parsed.reth_deposit_probe;
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w44Pattern = new RegExp([
  '0d Deposit Pool \\(Live Resolved\\)',
  'Deposits Observed \\(Whale >= 1 ETH\\)',
  'Same-Block H\\+0 Backrun Share',
  'Within H\\+1 Capture Share',
  'Current Burnable Collateral',
  '0d Deposit Capture Lag & Survival',
].join('|'));

// 1. Valid Wave 44 deposit probe renders all 5 KPI cards, details, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /0d Deposit Pool \(Live Resolved\)/);
assert.match(stats, /0xce15294273cf/);
assert.match(stats, /25\.000000 ETH/);
assert.match(stats, /Deposits Observed \(Whale >= 1 ETH\)/);
assert.match(stats, /4 \(whale: 3 · 9\.500000 ETH\)/);
assert.match(stats, /Same-Block H\+0 Backrun Share/);
assert.match(stats, /1 \/ 4 \(25\.00%\)/);
assert.match(stats, /Within H\+1 Capture Share/);
assert.match(stats, /2 \/ 4 \(50\.00%\)/);
assert.match(stats, /Current Burnable Collateral/);
assert.match(stats, /12\.000000 ETH \(10\.666666 rETH\)/);
assert.match(text('reth-detail'), /0d Deposit Pool \(Live Resolved\)/);
assert.match(text('reth-detail'), /0d Deposit Capture Lag & Survival/);
assert.match(text('reth-gates'), /0d Deposit Pool \(Live Resolved\)/);
assert.match(text('reth-gates'), /0d Deposit Capture Lag &amp; Survival/);

// 2. Legacy Wave 43 bundle omitting reth_deposit_probe omits all Wave 44 probe labels.
bundle = w43;
await loadRadar();
assert.doesNotMatch(details(), w44Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w44, dp => { dp.schema = 'oasis.reth-deposit-pool-inflow-probe.v99'; }),
  mutateAllThree(w44, dp => { dp.execution_eligible = true; }),
  mutateAllThree(w44, dp => { dp.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w44, dp => { dp.provenance.requests_used = 10.5; }),
  mutateAllThree(w44, dp => {
    dp.provenance.deposit_pool_address = '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w44, dp => { dp.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w44, dp => { dp.current_state.max_burnable_reth_wei = '0'; }),
  mutateAllThree(w44, dp => { dp.capture_lag_summary.paired_same_block_h0 = 3; }),
  mutateAllThree(w44, dp => { dp.capture_lag_summary.unpaired_beyond_horizon = 2; }),
  mutateAllThree(w44, dp => { dp.deposit_summary.whale_deposits_ge_threshold = 5; }),
  mutateAllThree(w44, dp => { dp.capture_lag_summary.same_block_backrun_share_bps = 2501; }),
  mutateAllThree(w44, dp => { dp.capture_lag_summary.lag_blocks_stats.n = 2; }),
  mutateOne(w44, 'summary', dp => { dp.deposit_summary.total_deposits = 99; }),
  {...w44, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w44;
  await loadRadar();
  assert.match(text('reth-stats'), /0d Deposit Pool \(Live Resolved\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w44Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w44": w44_bundle, "w43": w43_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave45_minipool_scan_and_dual_tier_gas_render_pure_dom_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 45 12th artifact & dual-tier gas render pure DOM (0 innerHTML) & wipe on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 45 bundle with dual-tier inflow backtest + 12th minipool scan artifact.
    w45_report = _v2_report()
    w45_report["reth_inflow_backtest"] = _valid_wave45_dual_tier_inflow_backtest()
    w45_report["reth_minipool_scan"] = _valid_reth_minipool_scan()
    w45_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w45-minipool-scan",
        w45_report,
        manifest_overrides={
            "reth_inflow_backtest_sha256": w45_report["reth_inflow_backtest"]["report_sha256"],
            "reth_minipool_scan_sha256": w45_report["reth_minipool_scan"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w45_dir) as client:
        w45_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 44 bundle (10-key gas_model, omitting reth_minipool_scan).
    w44_report = _v2_report()
    w44_report["reth_inflow_backtest"] = _valid_reth_inflow_backtest()
    w44_report["reth_deposit_probe"] = _valid_reth_deposit_probe()
    w44_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w45-legacy-w44", w44_report)
    with _radar_client(tmp_path, w44_dir) as client:
        w44_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w45, w44} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w45['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w45;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w45Pattern = new RegExp([
  'Active Minipool Scan \\(Sampled / Eligible\\)',
  'Top-1 / Top-8 Distributable Protocol ETH',
  'Refund-Only & >=8 ETH Exclusions',
  'Empirical Minipool Gas \\(51\\.5k / 44\\.9k\\)',
  'Dual-Tier Minipool Gas \\(1st / 2nd\\+\\)',
].join('|'));

// 1. Valid Wave 45 bundle renders dual-tier inflow gas & all 4 active minipool scan KPI cards.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Dual-Tier Minipool Gas \(1st \/ 2nd\+\)/);
assert.match(stats, /\+51,481 \(pbs_drill\) \/ \+44,932 \(pbs_drill\) gas/);
assert.match(stats, /Active Minipool Scan \(Sampled \/ Eligible\)/);
assert.match(stats, /128 sampled · 3 eligible/);
assert.match(stats, /Top-1 \/ Top-8 Distributable Protocol ETH/);
assert.match(stats, /top1 1\.935000 ETH · top8 2\.235322 ETH/);
assert.match(stats, /Refund-Only & >=8 ETH Exclusions/);
assert.match(stats, /refund-only: 6 · >=8 ETH: 1/);
assert.match(stats, /Empirical Minipool Gas \(51\.5k \/ 44\.9k\)/);
assert.match(stats, /51,481\/44,932 gas/);
assert.match(
  text('reth-detail'),
  /dual_tier_gas=1st:\+51,481\(pbs_drill\),2nd\+:\+44,932\(pbs_drill\)/
);
assert.match(text('reth-detail'), /Active Minipool Scan \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /Active Minipool Economics \(51\.5k\/44\.9k Gas Ref\)/);
assert.match(text('reth-gates'), /Active Minipool Scan \(Live Multicall3\)/);
assert.match(text('reth-gates'), /Active Minipool Economics \(51\.5k\/44\.9k\)/);

// 2. Legacy Wave 44 bundle omits all Wave 45 dual-tier & minipool scan labels.
bundle = w44;
await loadRadar();
assert.doesNotMatch(details(), w45Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w45, 'reth_minipool_scan', ms => {
    ms.schema = 'oasis.reth-active-minipool-scan.v99';
  }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => { ms.execution_eligible = true; }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => { ms.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => { ms.provenance.requests_used = 8.5; }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => {
    ms.provenance.minipool_manager_address = '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => { ms.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => {
    ms.network_state.existing_max_burnable_reth_wei = '0';
  }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => {
    ms.scan_summary.excluded_refund_only_count = 5;
  }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => {
    ms.scan_summary.empirical_first_minipool_gas = 18500;
  }),
  mutateAllThree(w45, 'reth_minipool_scan', ms => { ms.top_candidates.reverse(); }),
  mutateOne(w45, 'summary', 'reth_minipool_scan', ms => {
    ms.scan_summary.minipools_sampled = 99;
  }),
  mutateAllThree(w45, 'reth_inflow_backtest', ib => {
    delete ib.gas_model.additional_minipool_gas_increment_source;
  }),
  mutateAllThree(w45, 'reth_inflow_backtest', ib => {
    ib.gas_model.additional_minipool_gas_increment_source = 'bogus';
  }),
  {...w45, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w45;
  await loadRadar();
  assert.match(text('reth-stats'), /Active Minipool Scan \(Sampled \/ Eligible\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w45Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w45": w45_bundle, "w44": w44_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave46_eip4895_probe_renders_pure_dom_and_fails_closed_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 46 13th EIP-4895 artifact renders pure DOM (0 innerHTML) & wipes stale DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 46 bundle with 13th EIP-4895 withdrawal probe artifact.
    w46_report = _v2_report()
    w46_report["reth_minipool_scan"] = _valid_reth_minipool_scan()
    w46_report["reth_eip4895_probe"] = _valid_reth_eip4895_probe()
    w46_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w46-eip4895-probe",
        w46_report,
        manifest_overrides={
            "reth_minipool_scan_sha256": w46_report["reth_minipool_scan"]["report_sha256"],
            "reth_eip4895_probe_sha256": w46_report["reth_eip4895_probe"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w46_dir) as client:
        w46_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 45 bundle omitting reth_eip4895_probe.
    w45_report = _v2_report()
    w45_report["reth_minipool_scan"] = _valid_reth_minipool_scan()
    w45_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w46-legacy-w45",
        w45_report,
        manifest_overrides={
            "reth_minipool_scan_sha256": w45_report["reth_minipool_scan"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w45_dir) as client:
        w45_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w46, w45} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w46['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w46;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w46Pattern = new RegExp([
  'EIP-4895 Withdrawal Probe \\(Blocks / RP Sweeps\\)',
  'RP Rewards Sweep Volume & Full Exits',
  'Multi-Sweep Co-Occurrence \\(k>=2 Blocks\\)',
  'EIP-4895 Causal Deposit\\+Burn Capture \\(H\\+0 / H\\+1\\)',
].join('|'));

// 1. Valid Wave 46 bundle renders all 4 EIP-4895 KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /EIP-4895 Withdrawal Probe \(Blocks \/ RP Sweeps\)/);
assert.match(stats, /10 blks · 3 RP sweeps \(4\/160 withdrawals · 2\.50%\)/);
assert.match(stats, /RP Rewards Sweep Volume & Full Exits/);
assert.match(stats, /0\.420000 ETH \(max 0\.250000 ETH · full exits >=8 ETH: 1\)/);
assert.match(stats, /Multi-Sweep Co-Occurrence \(k>=2 Blocks\)/);
assert.match(stats, /1\/10 blks \(0:8 · 1:1 · 2:1 · 3:0 · 4\+:0 · max\/blk:2\)/);
assert.match(stats, /EIP-4895 Causal Deposit\+Burn Capture \(H\+0 \/ H\+1\)/);
assert.match(stats, /H\+0 33\.33% · H\+1 66\.66% · H\+5 66\.66% \(paired 2\/3 · same-tx burn 2\)/);
assert.match(text('reth-detail'), /EIP-4895 Withdrawal Probe \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /EIP-4895 Causal Deposit\+Burn Capture:/);
assert.match(text('reth-gates'), /EIP-4895 Withdrawal Probe \(Live Mainnet\)/);
assert.match(text('reth-gates'), /EIP-4895 Causal Deposit\+Burn Capture/);

// 2. Legacy Wave 45 bundle omits all Wave 46 EIP-4895 labels.
bundle = w45;
await loadRadar();
assert.doesNotMatch(details(), w46Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.schema = 'oasis.reth-eip4895-withdrawal-probe.v99';
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => { ep.execution_eligible = true; }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => { ep.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => { ep.provenance.requests_used = 16.5; }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.provenance.minipool_manager_address = '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => { ep.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.withdrawal_summary.rp_rewards_sweep_eth_wei = '420000000000000001';
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.cooccurrence_summary.blocks_with_0_rp_sweeps = 9;
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.cooccurrence_summary.multi_sweep_blocks_ge_2 = 0;
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.capture_lag_summary.same_block_capture_share_bps = 9999;
  }),
  mutateAllThree(w46, 'reth_eip4895_probe', ep => {
    ep.capture_lag_summary.lag_blocks_stats.max = 4;
  }),
  mutateOne(w46, 'summary', 'reth_eip4895_probe', ep => {
    ep.withdrawal_summary.rp_rewards_sweep_count = 2;
  }),
  {...w46, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w46;
  await loadRadar();
  assert.match(text('reth-stats'), /EIP-4895 Withdrawal Probe \(Blocks \/ RP Sweeps\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w46Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w46": w46_bundle, "w45": w45_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave47_inflow_taxonomy_renders_pure_dom_and_fails_closed_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 47 14th inflow taxonomy renders pure DOM (0 innerHTML) & clears DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 47 bundle with 14th inflow taxonomy artifact.
    w47_report = _v2_report()
    w47_report["reth_eip4895_probe"] = _valid_reth_eip4895_probe()
    w47_report["reth_inflow_taxonomy"] = _valid_reth_inflow_taxonomy()
    w47_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w47-inflow-taxonomy",
        w47_report,
        manifest_overrides={
            "reth_eip4895_probe_sha256": w47_report["reth_eip4895_probe"]["report_sha256"],
            "reth_inflow_taxonomy_sha256": w47_report["reth_inflow_taxonomy"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w47_dir) as client:
        w47_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 46 bundle omitting reth_inflow_taxonomy.
    w46_report = _v2_report()
    w46_report["reth_eip4895_probe"] = _valid_reth_eip4895_probe()
    w46_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w47-legacy-w46",
        w46_report,
        manifest_overrides={
            "reth_eip4895_probe_sha256": w46_report["reth_eip4895_probe"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w46_dir) as client:
        w46_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w47, w46} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w47['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w47;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w47Pattern = new RegExp([
  'Inflow Taxonomy \\(EtherDeposited / Burn Bundle\\)',
  'Saturn-1 distribute\\(\\) Share \\(Megapool \\+ NodeDist\\)',
  'Inflow Per-Class Breakdown \\(7 Classes\\)',
].join('|'));

// 1. Valid Wave 47 bundle renders all 3 inflow taxonomy KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Inflow Taxonomy \(EtherDeposited \/ Burn Bundle\)/);
assert.match(
  stats,
  /10 events · 6 senders · 11\.000000 ETH \(same-tx burn 60\.00% · same-blk 70\.00%/,
);
assert.match(stats, /Saturn-1 distribute\(\) Share \(Megapool \+ NodeDist\)/);
assert.match(
  stats,
  /7\/10 events \(70\.00%\) · 1\.500000 ETH \(13\.63%\) · dom=megapool\/minipool_full_exit/,
);
assert.match(stats, /Inflow Per-Class Breakdown \(7 Classes\)/);
assert.match(stats, /megapool:6 \(60\.00%\)/);
assert.match(stats, /node_distributor:1 \(10\.00%\)/);
assert.match(text('reth-detail'), /Inflow Taxonomy Probe \[shadow_only \/ non-direct-gate\]/);
assert.match(text('reth-detail'), /Saturn-1 distribute\(\) & Source Classes:/);
assert.match(text('reth-gates'), /Inflow Taxonomy Probe \(Live Mainnet\)/);
assert.match(text('reth-gates'), /Saturn-1 distribute\(\) &amp; Source Classes/);

// 2. Legacy Wave 46 bundle omits all Wave 47 inflow taxonomy labels.
bundle = w46;
await loadRadar();
assert.doesNotMatch(details(), w47Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.schema = 'oasis.reth-inflow-taxonomy-probe.v99';
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.execution_eligible = true; }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.provenance.requests_used = 9.5; }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.provenance.megapool_manager_address = '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.provenance.smoothing_pool_address = it.provenance.deposit_pool_address;
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.summary.distribute_noarg_events = 6; }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.summary.distribute_noarg_eth_share_bps = 9999;
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.summary.dominant_event_source = 'other';
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.summary.dominant_eth_source = 'megapool';
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => {
    it.by_source_class.megapool.event_share_bps = 9999;
  }),
  mutateAllThree(w47, 'reth_inflow_taxonomy', it => { it.top_senders.reverse(); }),
  mutateOne(w47, 'summary', 'reth_inflow_taxonomy', it => {
    it.summary.total_ether_deposited_events = 9;
  }),
  {...w47, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w47;
  await loadRadar();
  assert.match(text('reth-stats'), /Inflow Taxonomy \(EtherDeposited \/ Burn Bundle\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w47Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w47": w47_bundle, "w46": w46_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave48_saturn_scan_renders_pure_dom_and_fails_closed_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 48 15th Saturn-1 scan renders pure DOM (0 innerHTML) & clears DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 48 bundle with 15th Saturn-1 scan artifact.
    w48_report = _v2_report()
    w48_report["reth_inflow_taxonomy"] = _valid_reth_inflow_taxonomy()
    w48_report["reth_saturn_scan"] = _valid_reth_saturn_scan()
    w48_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w48-saturn-scan",
        w48_report,
        manifest_overrides={
            "reth_inflow_taxonomy_sha256": w48_report["reth_inflow_taxonomy"]["report_sha256"],
            "reth_saturn_scan_sha256": w48_report["reth_saturn_scan"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w48_dir) as client:
        w48_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 47 bundle omitting reth_saturn_scan.
    w47_report = _v2_report()
    w47_report["reth_inflow_taxonomy"] = _valid_reth_inflow_taxonomy()
    w47_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w48-legacy-w47",
        w47_report,
        manifest_overrides={
            "reth_inflow_taxonomy_sha256": w47_report["reth_inflow_taxonomy"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w47_dir) as client:
        w47_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w48, w47} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w48['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w48;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w48Pattern = new RegExp([
  'Saturn-1 Live Scan \\(Nodes / Megapools / NodeDist\\)',
  'Saturn-1 Distributable rETH Share & 100 bps BE',
  'Saturn-1 Exit-Locked Unlock Watchlist',
  'Saturn-1 Top Rational Candidate \\(ETH / Gas\\)',
].join('|'));

// 1. Valid Wave 48 bundle renders all 4 Saturn-1 KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Saturn-1 Live Scan \(Nodes \/ Megapools \/ NodeDist\)/);
assert.match(
  stats,
  /4,177\/4,177 nodes \(all\) · 120 MPs \(420 vals, 3 dist, 2 exit-locked\) · 2,500 NDs \(1 dist\)/,
);
assert.match(stats, /Saturn-1 Distributable rETH Share & 100 bps BE/);
assert.match(stats, /4 cands · 1\.110800 ETH \(MP 0\.800800 · ND 0\.310000\) · >=100bps BE: 3\/4/);
assert.match(stats, /Saturn-1 Exit-Locked Unlock Watchlist/);
assert.match(stats, /2 MPs · 8\.000000 ETH rETH \(10\.500000 ETH dist\) · top .* \(50 exiting\)/);
assert.match(stats, /Saturn-1 Top Rational Candidate \(ETH \/ Gas\)/);
assert.match(stats, /megapool .* · 0\.500000 ETH @ 154,142 gas/);
assert.match(
  text('reth-detail'),
  /Saturn-1 Pending-Rewards Scan \[shadow_only \/ non-direct-gate\]/,
);
assert.match(text('reth-detail'), /exit_locked=2 \(8\.000000 ETH rETH \/ 10\.500000 ETH dist\)/);
assert.match(text('reth-detail'), /Saturn-1 Distributable Economics & Breakeven:/);
assert.match(text('reth-gates'), /Saturn-1 Pending-Rewards Scan \(Live Mainnet\)/);
assert.match(text('reth-gates'), /lock=2/);
assert.match(text('reth-gates'), /lock=8\.000000 ETH/);
assert.match(text('reth-gates'), /Saturn-1 Distributable Economics &amp; Breakeven/);

// 2. Legacy Wave 47 bundle omits all Wave 48 Saturn-1 scan labels.
bundle = w47;
await loadRadar();
assert.doesNotMatch(details(), w48Pattern);

// 3. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.schema = 'oasis.reth-saturn-inflow-scan.v99';
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.execution_eligible = true; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.provenance.requests_used = 10.5; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.provenance.megapool_factory_address = '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.provenance.deposit_pool_address = s.provenance.node_manager_address;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.protocol_state.nodes_scanned = 4178; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.summary.total_distributable_candidates = 5;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.summary.candidates_exceeding_100bps_breakeven = 4;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.candidates[0].breakeven_base_fee_wei = '1';
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.candidates[0].gas_cost = 55000;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.candidates.reverse(); }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.candidates[2].refund_value_wei = '1'; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.candidates[0].exiting_validator_count = 1;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.summary.megapools_exit_locked = 1; }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.exit_locked_megapools[0].exiting_validator_count = 0;
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.exit_locked_megapools[0].lock_reason = 'other';
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.summary.megapool_exit_locked_protocol_share_eth_wei = '1';
  }),
  mutateAllThree(w48, 'reth_saturn_scan', s => { s.exit_locked_megapools.reverse(); }),
  mutateAllThree(w48, 'reth_saturn_scan', s => {
    s.exit_locked_megapools[0].address = s.candidates[0].address;
  }),
  mutateOne(w48, 'summary', 'reth_saturn_scan', s => {
    s.summary.megapools_deployed = 119;
  }),
  {...w48, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w48;
  await loadRadar();
  assert.match(text('reth-stats'), /Saturn-1 Live Scan \(Nodes \/ Megapools \/ NodeDist\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w48Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w48": w48_bundle, "w47": w47_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave49_whale_split_and_saturn_exit_unlocks_render_pure_dom_and_clear_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 49 16th & 17th artifacts render pure DOM (0 innerHTML) & wipe DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 49 bundle with both 16th (whale split) & 17th (saturn exit unlocks) artifacts.
    w49_report = _v2_report()
    w49_report["reth_saturn_scan"] = _valid_reth_saturn_scan()
    w49_report["reth_whale_exit_split"] = _valid_reth_whale_exit_split()
    w49_report["reth_saturn_exit_unlocks"] = _valid_reth_saturn_exit_unlocks()
    w49_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w49-both",
        w49_report,
        manifest_overrides={
            "reth_saturn_scan_sha256": w49_report["reth_saturn_scan"]["report_sha256"],
            "reth_whale_exit_split_sha256": w49_report["reth_whale_exit_split"]["report_sha256"],
            "reth_saturn_exit_unlocks_sha256": w49_report["reth_saturn_exit_unlocks"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w49_dir) as client:
        w49_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 48 bundle omitting both 16th & 17th artifacts.
    w48_report = _v2_report()
    w48_report["reth_saturn_scan"] = _valid_reth_saturn_scan()
    w48_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w49-legacy-w48",
        w48_report,
        manifest_overrides={
            "reth_saturn_scan_sha256": w48_report["reth_saturn_scan"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w48_dir) as client:
        w48_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w49, w48} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w49['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w49;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w49Pattern = new RegExp([
  'Whale 0d Exit Split \\(Events / Collateral\\)',
  'Multi-Venue Split vs Single & Inv Dominance',
  'Whale Optimal Cap & Hybrid Gain',
  'Saturn-1 Exit Unlocks \\(Watched / Locked / Unlocked\\)',
  'Saturn-1 Unlock Value & Baseline Delta',
  'Saturn-1 Top Imminent Unlock',
].join('|'));

// 1. Valid Wave 49 bundle renders all 6 new KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Whale 0d Exit Split \(Events \/ Collateral\)/);
assert.match(stats, /2 events · 48\.004459 ETH/);
assert.match(stats, /Multi-Venue Split vs Single & Inv Dominance/);
assert.match(stats, /Whale Optimal Cap & Hybrid Gain/);
assert.match(stats, /Saturn-1 Exit Unlocks \(Watched \/ Locked \/ Unlocked\)/);
assert.match(stats, /3 watched · 1 exit-locked · 1 callable · 1 swept · 2 exiting \(2 pubkeys\)/);
assert.match(stats, /Saturn-1 Unlock Value & Baseline Delta/);
assert.match(
  stats,
  /locked 6\.000000 ETH · callable 4\.300000 ETH · delta -1\.700000 ETH · unlock events 1/,
);
assert.match(stats, /Saturn-1 Top Imminent Unlock/);
assert.match(stats, /unlocked_callable .* · 0 exiting · 4\.300000 ETH/);
assert.match(
  text('reth-detail'),
  /Whale 0d Exit Split Analysis \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Saturn-1 Exit Unlock Monitor \[shadow_only \/ non-direct-gate\]/,
);
assert.match(text('reth-gates'), /Whale 0d Exit Split Analysis \(CL Counterfactual\)/);
assert.match(text('reth-gates'), /Saturn-1 Exit Unlock Monitor \(Live Mainnet\)/);

// 2. Legacy Wave 48 bundle omits all Wave 49 labels.
bundle = w48;
await loadRadar();
assert.doesNotMatch(details(), w49Pattern);

// 3. Fail-closed tamper matrix across BOTH 16th & 17th artifacts wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w49, 'reth_whale_exit_split', w => {
    w.schema = 'oasis.reth-whale-exit-split-analysis.v99';
  }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => { w.execution_eligible = true; }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => { w.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => { w.summary.events_modeled = 2.5; }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => { w.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => { w.summary.wsteth_two_hop_enabled = true; }),
  mutateAllThree(w49, 'reth_whale_exit_split', w => {
    w.dominant_strategy_by_base_fee.reverse();
  }),
  mutateOne(w49, 'summary', 'reth_whale_exit_split', w => { w.summary.total_regime_cells = 8; }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => {
    u.schema = 'oasis.reth-saturn-exit-unlock-probe.v99';
  }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => { u.execution_eligible = true; }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => {
    u.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => { u.provenance.requests_used = 6.5; }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => { u.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => { u.watched_megapools.reverse(); }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => {
    u.watched_megapools[0].protocol_share_per_1000_blocks_wei = '1';
  }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => {
    u.top_imminent_unlock.status = 'idle';
  }),
  mutateAllThree(w49, 'reth_saturn_exit_unlocks', u => {
    u.summary.total_protocol_share_delta_wei = '0';
  }),
  mutateOne(w49, 'summary', 'reth_saturn_exit_unlocks', u => {
    u.summary.watched_count = 2;
  }),
  {...w49, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w49;
  await loadRadar();
  assert.match(text('reth-stats'), /Whale 0d Exit Split \(Events \/ Collateral\)/);
  assert.match(text('reth-stats'), /Saturn-1 Exit Unlocks \(Watched \/ Locked \/ Unlocked\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w49Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w49": w49_bundle, "w48": w48_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave50_whale_osaka_drill_and_beacon_countdown_render_pure_dom_and_clear_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 50 18th & 19th artifacts render pure DOM (0 innerHTML) & wipe DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 50 bundle with both 18th (Osaka drill) & 19th (Beacon countdown) artifacts.
    w50_report = _v2_report()
    w50_report["reth_saturn_exit_unlocks"] = _valid_reth_saturn_exit_unlocks()
    w50_report["reth_whale_osaka_drill"] = _valid_reth_whale_osaka_drill()
    w50_report["reth_beacon_countdown"] = _valid_reth_beacon_countdown()
    w50_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w50-both",
        w50_report,
        manifest_overrides={
            "reth_saturn_exit_unlocks_sha256": w50_report["reth_saturn_exit_unlocks"][
                "report_sha256"
            ],
            "reth_whale_osaka_drill_sha256": w50_report["reth_whale_osaka_drill"]["report_sha256"],
            "reth_beacon_countdown_sha256": w50_report["reth_beacon_countdown"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w50_dir) as client:
        w50_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 49 bundle omitting both 18th & 19th artifacts.
    w49_report = _v2_report()
    w49_report["reth_saturn_exit_unlocks"] = _valid_reth_saturn_exit_unlocks()
    w49_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w50-legacy-w49",
        w49_report,
        manifest_overrides={
            "reth_saturn_exit_unlocks_sha256": w49_report["reth_saturn_exit_unlocks"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w49_dir) as client:
        w49_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w50, w49} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w50['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w50;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w50Pattern = new RegExp([
  'Whale 24-ETH Osaka Drill \\(Strategies / Residuals\\)',
  'Osaka Drill Tri-Split & Collateral',
  'Osaka Drill Winners by Base Fee',
  'Beacon Unlock Countdown \\(Head / Validators\\)',
  'Beacon Unlock Readiness & Value',
  'Beacon Next Megapool Unlock',
].join('|'));

// 1. Valid Wave 50 bundle renders all 6 new KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Whale 24-ETH Osaka Drill \(Strategies \/ Residuals\)/);
assert.match(stats, /5\/5 passed · zero_wei_residuals=true · real_state_only=false/);
assert.match(stats, /Osaka Drill Tri-Split & Collateral/);
assert.match(stats, /24\.004459 ETH .* executeAtomicBurnTriSplit · beats_light=true/);
assert.match(stats, /Osaka Drill Winners by Base Fee/);
assert.match(stats, /Beacon Unlock Countdown \(Head \/ Validators\)/);
assert.match(stats, /2 MPs · 2\/2 vals · ready_fb=1 · slashed=0/);
assert.match(stats, /Beacon Unlock Readiness & Value/);
assert.match(stats, /ready_now 1 \(6\.000000 ETH\) · <24h 1 · locked 11\.000000 ETH/);
assert.match(stats, /Beacon Next Megapool Unlock/);
assert.match(stats, /ready_now .* · 0s \(ready\)/);
assert.match(
  text('reth-detail'),
  /Whale 24-ETH Osaka Fork Drill \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Beacon Unlock Countdown \[shadow_only \/ non-direct-gate\]/,
);
assert.match(text('reth-gates'), /Whale 24-ETH Osaka Fork Drill \(Synthetic\)/);
assert.match(text('reth-gates'), /Beacon Unlock Countdown \(Eth2 REST API\)/);

// 2. Legacy Wave 49 bundle omits all Wave 50 labels.
bundle = w49;
await loadRadar();
assert.doesNotMatch(details(), w50Pattern);

// 3. Fail-closed tamper matrix across BOTH 18th & 19th artifacts wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => {
    w.schema = 'oasis.reth-whale-exit-osaka-drill.v99';
  }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => { w.execution_eligible = true; }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => { w.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => { w.real_state_only = true; }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => { w.shadow_only = false; }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => {
    w.summary.gas_used_by_strategy.atomic_ekubo_single_0d = 175000.5;
  }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => {
    w.summary.capital_deployed_reth_wei_by_strategy.atomic_tri_split_0d = '1';
  }),
  mutateAllThree(w50, 'reth_whale_osaka_drill', w => {
    w.summary.tri_split_active_venues = ['ekubo'];
  }),
  mutateOne(w50, 'summary', 'reth_whale_osaka_drill', w => {
    w.summary.strategies_passed_count = 4;
  }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => {
    b.schema = 'oasis.reth-beacon-unlock-countdown.v99';
  }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.execution_eligible = true; }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.provenance.head_slot = 13120010.5; }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.provenance.head_epoch = 410001; }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => { b.megapools.reverse(); }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => {
    b.megapools[1].unlock_readiness = 'ready_now';
  }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => {
    b.next_unlock.unlock_readiness = 'near_lt_7d';
  }),
  mutateAllThree(w50, 'reth_beacon_countdown', b => {
    b.summary.total_locked_protocol_share_eth_wei = '0';
  }),
  mutateOne(w50, 'summary', 'reth_beacon_countdown', b => {
    b.summary.megapools_tracked = 1;
  }),
  {...w50, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w50;
  await loadRadar();
  assert.match(text('reth-stats'), /Whale 24-ETH Osaka Drill \(Strategies \/ Residuals\)/);
  assert.match(text('reth-stats'), /Beacon Unlock Countdown \(Head \/ Validators\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w50Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w50": w50_bundle, "w49": w49_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave51_dual_deep_whale_and_2tx_drill_render_pure_dom_and_clear_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 51 20th & 21st artifacts render pure DOM (0 innerHTML) & wipe DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 51 bundle with both 20th (dual-deep whale) & 21st (dual-deep 2-tx drill) artifacts.
    w51_report = _v2_report()
    w51_report["reth_whale_osaka_drill"] = _valid_reth_whale_osaka_drill()
    w51_report["reth_dual_deep_whale"] = _valid_reth_dual_deep_whale()
    w51_report["reth_dual_deep_2tx_drill"] = _valid_reth_dual_deep_2tx_drill()
    w51_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w51-both",
        w51_report,
        manifest_overrides={
            "reth_whale_osaka_drill_sha256": w51_report["reth_whale_osaka_drill"]["report_sha256"],
            "reth_dual_deep_whale_sha256": w51_report["reth_dual_deep_whale"]["report_sha256"],
            "reth_dual_deep_2tx_drill_sha256": w51_report["reth_dual_deep_2tx_drill"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w51_dir) as client:
        w51_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Legacy Wave 50 bundle omitting both 20th & 21st artifacts.
    w50_report = _v2_report()
    w50_report["reth_whale_osaka_drill"] = _valid_reth_whale_osaka_drill()
    w50_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w51-legacy-w50",
        w50_report,
        manifest_overrides={
            "reth_whale_osaka_drill_sha256": w50_report["reth_whale_osaka_drill"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w50_dir) as client:
        w50_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w51, w50} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w51['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w51;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w51Pattern = new RegExp([
  'Dual-Deep Whale Split \\(2-tx / 1-tx Wins\\)',
  'Dual-Deep Whale Gain & 1-tx Entrypoint',
  'Dual-Deep 2-tx Osaka Drill \\(Surges / Disjoint\\)',
  'Dual-Deep 2-tx Osaka Gain & CF 1-tx Bound',
].join('|'));

// 1. Valid Wave 51 bundle renders all 4 new KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Dual-Deep Whale Split \(2-tx \/ 1-tx Wins\)/);
assert.match(stats, /Dual-Deep Whale Gain & 1-tx Entrypoint/);
assert.match(stats, /Dual-Deep 2-tx Osaka Drill \(Surges \/ Disjoint\)/);
assert.match(stats, /3\/3 surges · 2-tx exec=3 · wins=6\/9 · disjoint=true/);
assert.match(stats, /Dual-Deep 2-tx Osaka Gain & CF 1-tx Bound/);
assert.match(stats, /counterfactual_only=true.*real_state_only=false/);
assert.match(
  text('reth-detail'),
  /Dual-Deep Whale Split Analysis \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Dual-Deep 2-tx Osaka Drill \[shadow_only \/ non-direct-gate\]/,
);
assert.match(text('reth-gates'), /Dual-Deep Whale Split \(Zero-RPC\)/);
assert.match(text('reth-gates'), /Dual-Deep 2-tx Osaka Drill \(Synthetic\)/);

// 2. Legacy Wave 50 bundle omits all Wave 51 labels.
bundle = w50;
await loadRadar();
assert.doesNotMatch(details(), w51Pattern);

// 3. Fail-closed tamper matrix across BOTH 20th & 21st artifacts wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w51, 'reth_dual_deep_whale', w => {
    w.schema = 'oasis.reth-dual-deep-whale-split.v99';
  }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => { w.execution_eligible = true; }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => { w.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => { w.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => { w.parameters.ekubo_0d_gas = 175000.5; }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => {
    w.capacity_diagnostics.combined_disjoint_max_fillable_reth_wei = '0';
  }),
  mutateAllThree(w51, 'reth_dual_deep_whale', w => {
    w.summary.recommend_new_1tx_contract_entrypoint =
      !w.summary.recommend_new_1tx_contract_entrypoint;
  }),
  mutateOne(w51, 'summary', 'reth_dual_deep_whale', w => { w.summary.dual_2tx_wins_count = 99; }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.schema = 'oasis.reth-dual-deep-2tx-osaka-drill.v99';
  }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => { d.execution_eligible = true; }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => { d.real_state_only = true; }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => { d.shadow_only = false; }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.provenance.wsteth_leg1_pool_id = d.provenance.ekubo_direct_pool_id;
  }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.provenance.counterfactual_only = false;
  }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.summary.measured_gas_by_surge[0].dual_2tx_tx1_gas_used = 225950.5;
  }),
  mutateAllThree(w51, 'reth_dual_deep_2tx_drill', d => {
    d.summary.measured_gas_by_surge[0].dual_2tx_combined_gas_used = 999999;
  }),
  mutateOne(w51, 'summary', 'reth_dual_deep_2tx_drill', d => {
    d.summary.dual_2tx_wins_count = 0;
  }),
  {...w51, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w51;
  await loadRadar();
  assert.match(text('reth-stats'), /Dual-Deep Whale Split \(2-tx \/ 1-tx Wins\)/);
  assert.match(text('reth-stats'), /Dual-Deep 2-tx Osaka Drill \(Surges \/ Disjoint\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w51Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w51": w51_bundle, "w50": w50_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave52_wsteth_pools_snapshot_and_saturn_calendar_render_pure_dom_and_clear_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 52 22nd & 23rd artifacts render pure DOM (0 innerHTML) & wipe DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 52 bundle with BOTH 22nd (wstETH snapshot) & 23rd (Saturn calendar w/ transitions).
    w52_report = _v2_report()
    w52_report["reth_dual_deep_2tx_drill"] = _valid_reth_dual_deep_2tx_drill()
    w52_report["reth_wsteth_pools_snapshot"] = _valid_reth_wsteth_pools_snapshot()
    w52_report["reth_saturn_unlock_calendar"] = _valid_reth_saturn_unlock_calendar(
        with_transitions=True
    )
    w52_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w52-both",
        w52_report,
        manifest_overrides={
            "reth_dual_deep_2tx_drill_sha256": w52_report["reth_dual_deep_2tx_drill"][
                "report_sha256"
            ],
            "reth_wsteth_pools_snapshot_sha256": w52_report["reth_wsteth_pools_snapshot"][
                "report_sha256"
            ],
            "reth_saturn_unlock_calendar_sha256": w52_report["reth_saturn_unlock_calendar"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w52_dir) as client:
        w52_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Wave 52 bundle with initial Saturn calendar (transitions=None).
    w52_init_report = _v2_report()
    w52_init_report["reth_saturn_unlock_calendar"] = _valid_reth_saturn_unlock_calendar(
        with_transitions=False
    )
    w52_init_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w52-init-cal",
        w52_init_report,
        manifest_overrides={
            "reth_saturn_unlock_calendar_sha256": w52_init_report["reth_saturn_unlock_calendar"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w52_init_dir) as client:
        w52_init_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 51 bundle omitting both 22nd & 23rd artifacts.
    w51_report = _v2_report()
    w51_report["reth_dual_deep_2tx_drill"] = _valid_reth_dual_deep_2tx_drill()
    w51_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w52-legacy-w51",
        w51_report,
        manifest_overrides={
            "reth_dual_deep_2tx_drill_sha256": w51_report["reth_dual_deep_2tx_drill"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w51_dir) as client:
        w51_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w52, w52Init, w51} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w52['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w52;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w52Pattern = new RegExp([
  'wstETH Multi-Tick Pool Snapshot \\(Block / Ticks\\)',
  'wstETH Multi-Tick Pool Snapshot \\(Ladder / RPC\\)',
  'Saturn-1 Unlock Calendar \\(Alert / Poll Cadence\\)',
  'Saturn-1 Unlock Calendar \\(Next Window / Value\\)',
  'Saturn-1 Unlock Calendar \\(Transitions\\)',
].join('|'));

// 1. Valid Wave 52 bundle renders all 5 new KPI cards, detail lines, and gate rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /wstETH Multi-Tick Pool Snapshot \(Block \/ Ticks\)/);
assert.match(stats, /wstETH Multi-Tick Pool Snapshot \(Ladder \/ RPC\)/);
assert.match(stats, /4 reqs · USD 0 RPC/);
assert.match(stats, /Saturn-1 Unlock Calendar \(Alert \/ Poll Cadence\)/);
assert.match(stats, /alert=unlocked_shadow_trigger/);
assert.match(stats, /Saturn-1 Unlock Calendar \(Next Window \/ Value\)/);
assert.match(stats, /\(projection_only\)/);
assert.match(stats, /Saturn-1 Unlock Calendar \(Transitions\)/);
assert.match(stats, /Δslots=640 · changes=1 · unlocked=1 · drift=false/);
assert.match(
  text('reth-detail'),
  /wstETH Multi-Tick Pool Snapshot \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Saturn-1 Unlock Calendar \[shadow_only \/ non-direct-gate\]/,
);
assert.match(text('reth-gates'), /wstETH Multi-Tick Pool Snapshot \(4-Call Multicall3\)/);
assert.match(text('reth-gates'), /Saturn-1 Unlock Calendar \(Zero-RPC\)/);

// 2. Initial calendar (transitions=null) renders cleanly with initial snapshot badge.
bundle = w52Init;
await loadRadar();
assert.match(text('reth-stats'), /initial snapshot \(no prior calendar\)/);
assert.doesNotMatch(details(), /wstETH Multi-Tick Pool Snapshot/);

// 3. Legacy Wave 51 bundle omits all Wave 52 labels.
bundle = w51;
await loadRadar();
assert.doesNotMatch(details(), w52Pattern);

// 4. Fail-closed tamper matrix across BOTH 22nd & 23rd artifacts wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => {
    s.schema = 'oasis.reth-wsteth-pools-snapshot.v99';
  }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => { s.execution_eligible = true; }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => {
    s.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => { s.shadow_only = false; }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => { s.provenance.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => {
    s.summary.ekubo_ticks_probed = 32.5;
  }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => {
    s.summary.total_univ4_ticks_fetched = 999;
  }),
  mutateAllThree(w52, 'reth_wsteth_pools_snapshot', s => {
    s.summary.max_sample_quoted_reth_wei = null;
  }),
  mutateOne(w52, 'summary', 'reth_wsteth_pools_snapshot', s => {
    s.summary.total_univ4_ticks_fetched = 0;
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.schema = 'oasis.reth-saturn-unlock-calendar.v99';
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => { c.execution_eligible = true; }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => { c.shadow_only = false; }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => { c.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.schedule.recommended_next_poll_seconds = 12.5;
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.schedule.global_alert_level = 'info';
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.summary.megapools_tracked = 99;
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.megapools[0].accrual_projection.projection_only = false;
  }),
  mutateAllThree(w52, 'reth_saturn_unlock_calendar', c => {
    c.transitions.elapsed_slots = 999999;
  }),
  mutateOne(w52, 'summary', 'reth_saturn_unlock_calendar', c => {
    c.schedule.global_alert_level = 'watch';
  }),
  {...w52, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w52;
  await loadRadar();
  assert.match(text('reth-stats'), /wstETH Multi-Tick Pool Snapshot \(Block \/ Ticks\)/);
  assert.match(text('reth-stats'), /Saturn-1 Unlock Calendar \(Alert \/ Poll Cadence\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w52Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps({"w52": w52_bundle, "w52Init": w52_init_bundle, "w51": w51_bundle}),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave53_dual_deep_multiblock_renders_pure_dom_and_clears_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 53 24th artifact renders pure DOM (0 innerHTML) & wipes stale DOM on tamper."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    # 1. Wave 53 bundle with 24th artifact (preserve_eip170_use_2tx) alongside Wave 52 artifacts.
    w53_report = _v2_report()
    w53_report["reth_wsteth_pools_snapshot"] = _valid_reth_wsteth_pools_snapshot()
    w53_report["reth_saturn_unlock_calendar"] = _valid_reth_saturn_unlock_calendar(
        with_transitions=True
    )
    w53_report["reth_dual_deep_multiblock"] = _valid_reth_dual_deep_multiblock(review_verdict=False)
    w53_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w53-preserve",
        w53_report,
        manifest_overrides={
            "reth_wsteth_pools_snapshot_sha256": w53_report["reth_wsteth_pools_snapshot"][
                "report_sha256"
            ],
            "reth_saturn_unlock_calendar_sha256": w53_report["reth_saturn_unlock_calendar"][
                "report_sha256"
            ],
            "reth_dual_deep_multiblock_sha256": w53_report["reth_dual_deep_multiblock"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w53_dir) as client:
        w53_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Wave 53 bundle with review_1tx_entrypoint verdict (source_drill_file_sha256s=None).
    w53_rev_report = _v2_report()
    w53_rev_report["reth_dual_deep_multiblock"] = _valid_reth_dual_deep_multiblock(
        review_verdict=True
    )
    w53_rev_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w53-review",
        w53_rev_report,
        manifest_overrides={
            "reth_dual_deep_multiblock_sha256": w53_rev_report["reth_dual_deep_multiblock"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w53_rev_dir) as client:
        w53_rev_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 52 bundle omitting the 24th artifact.
    w52_legacy_report = _v2_report()
    w52_legacy_report["reth_saturn_unlock_calendar"] = _valid_reth_saturn_unlock_calendar(
        with_transitions=True
    )
    w52_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w53-legacy-w52",
        w52_legacy_report,
        manifest_overrides={
            "reth_saturn_unlock_calendar_sha256": w52_legacy_report["reth_saturn_unlock_calendar"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w52_legacy_dir) as client:
        w52_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {loadRadar} from './radar.js';

const {w53, w53Rev, w52Legacy} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = JSON.parse(w53['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalysts', 'portfolio', 'engines', 'catalyst-status',
].map(text).join(' ');

let bundle = w53;
globalThis.fetch = async (path, opts) => {
  assert.equal(opts.method || 'GET', 'GET');
  const body = await bundle[path];
  if (body === false) return new Response('{}', {status: 503});
  return body == null ? new Response('{}', {status: 404}) : new Response(body);
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = JSON.parse(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = JSON.parse(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w53Pattern = new RegExp([
  'Dual-Deep 2-tx Multi-Block \\(Blocks / Win Rate\\)',
  'Dual-Deep 2-tx Multi-Block \\(Tail Gain / Gas / CF 1-tx\\)',
  'Dual-Deep 2-tx Multi-Block Replay',
].join('|'));

// 1. Valid Wave 53 bundle renders KPI cards, detail lines, and table rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Dual-Deep 2-tx Multi-Block \(Blocks \/ Win Rate\)/);
assert.match(stats, /4 blks \(span 40: 24,700,000\.\.24,700,040\)/);
assert.match(stats, /2-tx 60\/60 \(100\.00%\)/);
assert.match(stats, /verdict=preserve_eip170_use_2tx/);
assert.match(stats, /Dual-Deep 2-tx Multi-Block \(Tail Gain \/ Gas \/ CF 1-tx\)/);
assert.match(stats, /counterfactual_only=true/);
assert.match(
  text('reth-detail'),
  /Dual-Deep 2-tx Multi-Block Replay \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Dual-Deep 2-tx Multi-Block Tail, Gas & EIP-170 Verdict:/,
);
assert.match(text('reth-gates'), /Dual-Deep 2-tx Multi-Block Replay \(Synthetic\)/);
assert.match(text('reth-gates'), /Dual-Deep 2-tx Multi-Block Tail Gain, Gas &amp; CF 1-tx/);
assert.match(text('reth-gates'), /preserve_eip170_use_2tx/);

// 2. review_1tx_entrypoint variant renders cleanly.
bundle = w53Rev;
await loadRadar();
assert.match(text('reth-stats'), /verdict=review_1tx_entrypoint/);
assert.match(text('reth-stats'), /2 blks \(span 10: 24,700,000\.\.24,700,010\)/);

// 3. Legacy Wave 52 bundle omits all Wave 53 multiblock labels.
bundle = w52Legacy;
await loadRadar();
assert.doesNotMatch(details(), w53Pattern);

// 4. Fail-closed tamper matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.schema = 'oasis.reth-dual-deep-multiblock-replay.v99';
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.execution_eligible = true; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.release_permitted = true; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.promotion_evaluated = true; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.shadow_only = false; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.real_state_only = true; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => { m.raw_signed_tx_redacted = false; }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.dual_2tx_wins_total = 0;
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.architectural_verdict = 'review_1tx_entrypoint';
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.worst_case_dual_2tx_gain_wei = '9999999999999999999999';
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.combined_gas_median = m.summary.combined_gas_max + 1;
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.combined_gas_median = m.summary.combined_gas_median + 0.5;
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.counterfactual_only = false;
  }),
  mutateAllThree(w53, 'reth_dual_deep_multiblock', m => {
    m.summary.all_blocks_invariants_passed = false;
  }),
  mutateOne(w53, 'summary', 'reth_dual_deep_multiblock', m => {
    m.summary.architectural_verdict = 'review_1tx_entrypoint';
  }),
  {...w53, [rethBurnPath]: false},
];
for (const bad of badBundles) {
  bundle = w53;
  await loadRadar();
  assert.match(text('reth-stats'), /Dual-Deep 2-tx Multi-Block \(Blocks \/ Win Rate\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w53Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {"w53": w53_bundle, "w53Rev": w53_rev_bundle, "w52Legacy": w52_legacy_bundle}
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave54_dual_deep_shadow_bundle_renders_pure_dom_and_clears_on_tamper(
    tmp_path: Path,
) -> None:
    """Wave 54 25th artifact passes node --check, 0 innerHTML, renders card & clears stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Wave 54 bundle with live 8-call 2-tx shadow bundle (264 B) alongside Wave 53 multiblock.
    w54_report = _v2_report()
    w54_report["reth_dual_deep_multiblock"] = _valid_reth_dual_deep_multiblock(review_verdict=False)
    w54_report["reth_dual_deep_shadow_bundle"] = _valid_reth_dual_deep_shadow_bundle(
        variant="dual_live"
    )
    w54_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w54-live",
        w54_report,
        manifest_overrides={
            "reth_dual_deep_multiblock_sha256": w54_report["reth_dual_deep_multiblock"][
                "report_sha256"
            ],
            "reth_dual_deep_shadow_bundle_sha256": w54_report["reth_dual_deep_shadow_bundle"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w54_dir) as client:
        w54_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Wave 54 offline single-tx Ekubo (100 B) variant.
    w54_ek_report = _v2_report()
    w54_ek_report["reth_dual_deep_shadow_bundle"] = _valid_reth_dual_deep_shadow_bundle(
        variant="ekubo_1tx"
    )
    w54_ek_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w54-ekubo",
        w54_ek_report,
        manifest_overrides={
            "reth_dual_deep_shadow_bundle_sha256": w54_ek_report["reth_dual_deep_shadow_bundle"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w54_ek_dir) as client:
        w54_ek_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Wave 54 none_profitable (0 tx, 0 B, bundle_calldata_sha256=null) variant.
    w54_none_report = _v2_report()
    w54_none_report["reth_dual_deep_shadow_bundle"] = _valid_reth_dual_deep_shadow_bundle(
        variant="none_prof"
    )
    w54_none_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w54-none",
        w54_none_report,
        manifest_overrides={
            "reth_dual_deep_shadow_bundle_sha256": w54_none_report["reth_dual_deep_shadow_bundle"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w54_none_dir) as client:
        w54_none_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 53 bundle omitting 25th artifact.
    w53_legacy_report = _v2_report()
    w53_legacy_report["reth_dual_deep_multiblock"] = _valid_reth_dual_deep_multiblock(
        review_verdict=False
    )
    w53_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w54-legacy-w53",
        w53_legacy_report,
        manifest_overrides={
            "reth_dual_deep_multiblock_sha256": w53_legacy_report["reth_dual_deep_multiblock"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w53_legacy_dir) as client:
        w53_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w54Live, w54Ek, w54None, w53Legacy} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w54Live['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w54Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w54Pattern = new RegExp([
  'Dual-Deep 2-tx Shadow Bundle \\(Block / Plan / Profit\\)',
  'Dual-Deep 2-tx Shadow Bundle \\(Split / Ledger / Calldata\\)',
  'Dual-Deep 2-tx Shadow Bundle \\(Hot-Path Compute\\)',
  'Dual-Deep 2-tx Shadow Bundle Calldata',
].join('|'));

// 1. Valid Wave 54 live 8-call 2-tx shadow bundle renders pure-DOM cards, details, and rows.
await loadRadar();
const stats = text('reth-stats');
assert.match(stats, /Dual-Deep 2-tx Shadow Bundle \(Block \/ Plan \/ Profit\)/);
assert.match(stats, /blk 26,747,144 \(0xcecececece/);
assert.match(stats, /live_same_block_multicall3 \(8 RPCs, USD 0\)/);
assert.match(stats, /plan=dual_deep_sequential_2tx \(2 tx\)/);
assert.match(stats, /Dual-Deep 2-tx Shadow Bundle \(Split \/ Ledger \/ Calldata\)/);
assert.match(stats, /Ekubo \/ .* wstETH/);
assert.match(stats, /AntiSelfBidLedger disjoint=true \(collisions=0\)/);
assert.match(stats, /264 B unsigned/);
assert.match(stats, /unsigned_only=true, raw_signed_tx_present=false, broadcast_attempted=false/);
assert.match(stats, /Dual-Deep 2-tx Shadow Bundle \(Hot-Path Compute\)/);
assert.match(stats, /rust_plan_us=\d+, ledger_admit_us=\d+, calldata_encode_us=\d+/);
assert.match(
  text('reth-detail'),
  /Dual-Deep 2-tx Shadow Bundle \[shadow_only \/ non-direct-gate\]/,
);
assert.match(
  text('reth-detail'),
  /Dual-Deep 2-tx Shadow Bundle Calldata, Ledger & Compute:/,
);
assert.match(text('reth-gates'), /Dual-Deep 2-tx Shadow Bundle \(Block \/ Plan \/ Profit\)/);
assert.match(text('reth-gates'), /264 B unsigned/);

// 2. Offline 1-tx Ekubo (100 B) variant renders cleanly.
bundle = w54Ek;
await loadRadar();
assert.match(text('reth-stats'), /offline_snapshots \(0 RPCs, USD 0\)/);
assert.match(text('reth-stats'), /plan=ekubo_direct_only \(1 tx\)/);
assert.match(text('reth-stats'), /100 B unsigned/);

// 3. none_profitable (0 tx, 0 B) variant renders cleanly.
bundle = w54None;
await loadRadar();
assert.match(text('reth-stats'), /plan=none_profitable \(0 tx\)/);
assert.match(text('reth-stats'), /0 B unsigned/);

// 4. Legacy Wave 53 bundle omits all 25th shadow bundle labels cleanly (no stale DOM).
bundle = w53Legacy;
await loadRadar();
assert.doesNotMatch(details(), w54Pattern);
assert.match(text('reth-stats'), /Dual-Deep 2-tx Multi-Block/);

// 5. Fail-closed tamper & 503 matrix wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.schema = 'oasis.reth-dual-deep-2tx-shadow-bundle.v99';
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.execution_eligible = true; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.release_permitted = true; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.promotion_evaluated = true; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.counts_toward_direct_5bps_gate = true;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.shadow_only = false; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.unsigned_only = false; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.raw_signed_tx_present = true; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => { m.broadcast_attempted = true; }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.plan.selected_net_profit_wei = '999999999999999999999';
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.anti_self_bid_ledger.disjoint_pools_verified = false;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.anti_self_bid_ledger.self_bid_collisions_admitted = 1;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.shadow_bundle.total_calldata_bytes = 260;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.telemetry.rust_plan_us = m.telemetry.total_compute_us + 1;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.telemetry.total_compute_us = m.telemetry.total_compute_us + 0.5;
  }),
  mutateAllThree(w54Live, 'reth_dual_deep_shadow_bundle', m => {
    m.summary.total_calldata_bytes = 260;
  }),
  mutateOne(w54Live, 'summary', 'reth_dual_deep_shadow_bundle', m => {
    m.summary.selected_plan = 'ekubo_direct_only';
  }),
  {...w54Live, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w54Live;
  await loadRadar();
  assert.match(text('reth-stats'), /Dual-Deep 2-tx Shadow Bundle \(Block \/ Plan \/ Profit\)/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w54Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w54Live": w54_live_bundle,
                "w54Ek": w54_ek_bundle,
                "w54None": w54_none_bundle,
                "w53Legacy": w53_legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave55_shadow_monitor_and_saturn_watcher_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 55 26th & 27th cards pass node --check, 0 innerHTML, render & wipe stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 55 bundle (25th + 26th with Osaka parity + 27th horizon_crossed <= 14d).
    w55_report = _v2_report()
    w55_report["reth_dual_deep_shadow_bundle"] = _valid_reth_dual_deep_shadow_bundle(
        variant="dual_live"
    )
    w55_report["reth_dual_deep_shadow_monitor"] = _valid_reth_dual_deep_shadow_monitor(
        variant="with_parity"
    )
    w55_report["reth_saturn_unlock_watcher"] = _valid_reth_saturn_unlock_watcher(
        variant="horizon_crossed"
    )
    w55_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w55-full",
        w55_report,
        manifest_overrides={
            "reth_dual_deep_shadow_bundle_sha256": w55_report["reth_dual_deep_shadow_bundle"][
                "report_sha256"
            ],
            "reth_dual_deep_shadow_monitor_sha256": w55_report["reth_dual_deep_shadow_monitor"][
                "report_sha256"
            ],
            "reth_saturn_unlock_watcher_sha256": w55_report["reth_saturn_unlock_watcher"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w55_dir) as client:
        w55_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Alternate Wave 55 bundle (26th all_parity_checked/not_evaluated + 27th steady_countdown).
    w55_alt_report = _v2_report()
    w55_alt_report["reth_dual_deep_shadow_monitor"] = _valid_reth_dual_deep_shadow_monitor(
        variant="all_parity_checked"
    )
    w55_alt_report["reth_saturn_unlock_watcher"] = _valid_reth_saturn_unlock_watcher(
        variant="steady_countdown"
    )
    w55_alt_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w55-alt",
        w55_alt_report,
        manifest_overrides={
            "reth_dual_deep_shadow_monitor_sha256": w55_alt_report["reth_dual_deep_shadow_monitor"][
                "report_sha256"
            ],
            "reth_saturn_unlock_watcher_sha256": w55_alt_report["reth_saturn_unlock_watcher"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w55_alt_dir) as client:
        w55_alt_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Legacy Wave 54 bundle omitting 26th & 27th artifacts.
    w54_legacy_report = _v2_report()
    w54_legacy_report["reth_dual_deep_shadow_bundle"] = _valid_reth_dual_deep_shadow_bundle(
        variant="dual_live"
    )
    w54_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w55-legacy-w54",
        w54_legacy_report,
        manifest_overrides={
            "reth_dual_deep_shadow_bundle_sha256": w54_legacy_report[
                "reth_dual_deep_shadow_bundle"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w54_legacy_dir) as client:
        w54_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w55Full, w55Alt, w54Legacy} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w55Full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w55Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w55Pattern = new RegExp([
  'Dual-Deep 2-tx Shadow Drift Monitor',
  'Saturn-1 Exit-Queue Unlock Watcher',
].join('|'));

// 1. Valid Wave 55 bundle renders pure-DOM cards, details, and gate rows for BOTH 26th & 27th.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

// 26th assertions: window/span, win rate, Ekubo drift, gain, hot-path p50/p95, Osaka, safety.
assert.match(stats, /Dual-Deep 2-tx Shadow Drift Monitor \(Window \/ Win Rate \/ Drift\)/);
assert.match(stats, /span 25, 3 samples/);
assert.match(stats, /2-tx 3\/3 \(100\.00%\)/);
assert.match(stats, /Ekubo drift=\d+ bps/);
assert.match(stats, /gain vs incumbent med=.* \/ max=.* ETH/);
assert.match(stats, /Dual-Deep 2-tx Shadow Drift Monitor \(Hot-Path Latency\)/);
assert.match(
  stats,
  /hotpath \(2\/3\): rust_plan_us p50=[\d,]+ \/ p95=[\d,]+ µs · total_compute_us p50=[\d,]+/,
);
assert.match(stats, /total_compute_us p50=[\d,]+ \/ p95=[\d,]+ µs/);
assert.match(stats, /Dual-Deep 2-tx Shadow Drift Monitor \(Osaka Parity \/ Safety\)/);
assert.match(stats, /Osaka parity=verified_within_threshold \(1\/1 matched, max_diff=0 wei/);
assert.match(
  stats,
  /collisions=0 · unsigned_only=true · raw_signed_tx=false · broadcast=false · USD 0/,
);
assert.match(detail, /Dual-Deep 2-tx Shadow Drift Monitor \[shadow_only \/ non-direct-gate\]/);
assert.match(gates, /Dual-Deep 2-tx Shadow Drift Monitor \(Hot-Path Latency \/ Osaka Parity\)/);

// 27th assertions: Beacon delta, verdict, crossing <= 14d, earliest cluster, next check.
assert.match(stats, /Saturn-1 Exit-Queue Unlock Watcher \(Beacon Delta \/ Verdict\)/);
assert.match(
  stats,
  /slot 15,989,376 -> 15,991,812 \(\+2,436 slots, 29,232 s \/ 8h 07m, slot_clock_drift_s=0\)/,
);
assert.match(stats, /verdict=horizon_crossed · material_change_detected=true/);
assert.match(stats, /Saturn-1 Exit-Queue Unlock Watcher \(Horizon Crossings\)/);
assert.match(stats, /1 crossings: 0x39c3911c00… <= 14d/);
assert.match(stats, /Saturn-1 Exit-Queue Unlock Watcher \(Earliest Cluster \/ Next Check\)/);
assert.match(stats, /earliest 0x3fe49eae00… @ 2027-01-12T23:44:23Z/);
assert.match(stats, /next_check=2026-12-31T20:02:47Z.*USD 0 · observation_only=true/);
assert.match(detail, /Saturn-1 Exit-Queue Unlock Watcher \[shadow_only \/ non-direct-gate\]/);
assert.match(
  gates,
  /Saturn-1 Exit-Queue Unlock Watcher \(Crossings \/ Earliest Cluster \/ Schedule\)/,
);

// 2. Alternate Wave 55 bundle (all_parity_checked / not_evaluated + steady_countdown).
bundle = w55Alt;
await loadRadar();
assert.match(text('reth-stats'), /hotpath \(0\/1, all parity-verified\)/);
assert.match(text('reth-stats'), /Osaka parity=not_evaluated \(0\/0 matched, no matched drills\)/);
assert.match(text('reth-stats'), /verdict=steady_countdown · material_change_detected=false/);
assert.match(text('reth-stats'), /0 crossings/);

// 3. Legacy Wave 54 bundle omits all 26th & 27th labels cleanly (no stale DOM), preserving 25th.
bundle = w54Legacy;
await loadRadar();
assert.doesNotMatch(details(), w55Pattern);
assert.match(text('reth-stats'), /Dual-Deep 2-tx Shadow Bundle \(Block \/ Plan \/ Profit\)/);

// 4. Fail-closed tamper & 503 matrix across BOTH 26th & 27th wipes ALL stale DOM!
const badBundles = [
  // 26th tampers
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.schema = 'oasis.reth-dual-deep-2tx-shadow-monitor.v99';
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => { m.execution_eligible = true; }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => { m.unsigned_only = false; }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.window_summary.dual_2tx_win_rate_bps = 5000;
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.drift_metrics.ekubo_share_bps.drift_bps += 1;
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.summary.hotpath_total_compute_p50_us += 1;
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.osaka_anvil_parity.parity_status = 'drift_threshold_exceeded';
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.safety_invariants.total_self_bid_collisions_admitted = 1;
  }),
  mutateAllThree(w55Full, 'reth_dual_deep_shadow_monitor', m => {
    m.window_summary.block_span = 25.5;
  }),
  mutateOne(w55Full, 'summary', 'reth_dual_deep_shadow_monitor', m => {
    m.summary.osaka_parity_status = 'not_evaluated';
  }),
  // 27th tampers
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.schema = 'oasis.reth-saturn-unlock-watcher.v99';
  }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => { m.execution_eligible = true; }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => { m.observation_only = false; }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.watcher_status_verdict = 'steady_countdown';
    m.summary.watcher_status_verdict = 'steady_countdown';
  }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.beacon_delta.head_slot_delta += 1;
  }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.summary.horizon_crossing_count = 0;
  }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.material_change_detected = false;
    m.summary.material_change_detected = false;
  }),
  mutateAllThree(w55Full, 'reth_saturn_unlock_watcher', m => {
    m.beacon_delta.head_slot_delta = 2436.5;
  }),
  mutateOne(w55Full, 'summary', 'reth_saturn_unlock_watcher', m => {
    m.watcher_status_verdict = 'steady_countdown';
  }),
  // HTTP 503
  {...w55Full, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w55Full;
  await loadRadar();
  assert.match(text('reth-stats'), /Dual-Deep 2-tx Shadow Drift Monitor/);
  assert.match(text('reth-stats'), /Saturn-1 Exit-Queue Unlock Watcher/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w55Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w55Full": w55_full_bundle,
                "w55Alt": w55_alt_bundle,
                "w54Legacy": w54_legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave56_saturn_el_balance_watch_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 56 28th card passes node --check, 0 innerHTML, pure-DOM renders & wipes stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 56 bundle (27th + 28th credited_pre_window live 2-call + CL join).
    w56_full_report = _v2_report()
    w56_full_report["reth_saturn_unlock_watcher"] = _valid_reth_saturn_unlock_watcher(
        variant="horizon_crossed"
    )
    w56_full_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="credited_pre_window"
    )
    w56_full_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w56-full",
        w56_full_report,
        manifest_overrides={
            "reth_saturn_unlock_watcher_sha256": w56_full_report["reth_saturn_unlock_watcher"][
                "report_sha256"
            ],
            "reth_saturn_el_balance_watch_sha256": w56_full_report["reth_saturn_el_balance_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w56_full_dir) as client:
        w56_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. DepositPool surge variant (deposit_pool_surge_observed, 2 calls, CL joined).
    w56_surge_report = _v2_report()
    w56_surge_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="dp_surge_live"
    )
    w56_surge_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w56-surge",
        w56_surge_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w56_surge_report["reth_saturn_el_balance_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w56_surge_dir) as client:
        w56_surge_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Quiet offline variant (quiet_locked, 0 calls, no CL join).
    w56_quiet_report = _v2_report()
    w56_quiet_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="quiet_locked_offline"
    )
    w56_quiet_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w56-quiet",
        w56_quiet_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w56_quiet_report["reth_saturn_el_balance_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w56_quiet_dir) as client:
        w56_quiet_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 55 bundle omitting 28th artifact.
    w55_legacy_report = _v2_report()
    w55_legacy_report["reth_saturn_unlock_watcher"] = _valid_reth_saturn_unlock_watcher(
        variant="horizon_crossed"
    )
    w55_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w56-legacy-w55",
        w55_legacy_report,
        manifest_overrides={
            "reth_saturn_unlock_watcher_sha256": w55_legacy_report["reth_saturn_unlock_watcher"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w55_legacy_dir) as client:
        w55_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w56Full, w56Surge, w56Quiet, w55Legacy} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w56Full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w56Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w56Pattern = /Saturn-1 EL Balance (?:&|&amp;) DepositPool Watch/;

// 1. Valid Wave 56 credited_pre_window bundle renders pure-DOM cards, details, and gate rows.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Saturn-1 EL Balance & DepositPool Watch \(EL Block \/ Verdict\)/);
assert.match(stats, /blk 26,747,144 -> 26,747,264 \(\+120 blks, 24m 00s\)/);
assert.match(stats, /verdict=megapool_balance_credited · material_activity_detected=true/);
assert.match(stats, /Saturn-1 EL Balance & DepositPool Watch \(DepositPool & Megapools\)/);
assert.match(stats, /RocketDepositPool 6\.000000 ETH \(delta=\+5\.500000 ETH, surge=true\)/);
assert.match(
  stats,
  /MPs \(3\) 12\.150000 ETH \(delta=\+0\.200000 ETH, credited=1, distributed=0, pre_window=1\)/,
);
assert.match(stats, /Saturn-1 EL Balance & DepositPool Watch \(CL Join \/ Safety\)/);
assert.match(stats, /CL earliest 0x3fe49eae00… @ 2027-01-12T23:44:23Z/);
assert.match(stats, /el_requests_used=2 \(live_el_probe\) · USD 0 · observation_only=true/);
assert.match(detail, /Saturn-1 EL Balance & DepositPool Watch \[shadow_only \/ non-direct-gate\]/);
assert.match(detail, /total_megapool_balance_delta_wei=200000000000000000/);
assert.match(gates, /Saturn-1 EL Balance &amp; DepositPool Watch \(EL Block \/ Verdict\)/);
assert.match(
  gates,
  /Saturn-1 EL Balance &amp; DepositPool Watch \(DepositPool \/ Megapools \/ CL\)/,
);

// 2. DepositPool surge variant renders deposit_pool_surge_observed cleanly.
bundle = w56Surge;
await loadRadar();
assert.match(
  text('reth-stats'),
  /verdict=deposit_pool_surge_observed · material_activity_detected=true/,
);
assert.match(
  text('reth-stats'),
  /RocketDepositPool 6\.000000 ETH \(delta=\+5\.500000 ETH, surge=true\)/,
);
assert.match(text('reth-stats'), /credited=0, distributed=0, pre_window=0/);

// 3. Quiet offline variant renders quiet_locked & CL not joined cleanly.
bundle = w56Quiet;
await loadRadar();
assert.match(text('reth-stats'), /verdict=quiet_locked · material_activity_detected=false/);
assert.match(text('reth-stats'), /RocketDepositPool 0\.500000 ETH \(delta=n\/a, surge=false\)/);
assert.match(text('reth-stats'), /CL not joined · el_requests_used=0 \(offline_snapshot\)/);
assert.match(text('reth-stats'), /USD 0 · observation_only=true/);

// 4. Legacy Wave 55 bundle omits 28th cleanly (no stale DOM), preserving 27th.
bundle = w55Legacy;
await loadRadar();
assert.doesNotMatch(details(), w56Pattern);
assert.match(text('reth-stats'), /Saturn-1 Exit-Queue Unlock Watcher \(Beacon Delta \/ Verdict\)/);

// 5. Fail-closed tamper & 503 matrix on 28th wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.schema = 'oasis.reth-saturn-el-balance-watch.v99';
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => { m.execution_eligible = true; }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => { m.observation_only = false; }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.el_watch_verdict = 'quiet_locked';
    m.summary.el_watch_verdict = 'quiet_locked';
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.summary.deposit_pool_balance_wei = '7000000000000000000';
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.summary.deposit_pool_surge_detected = false;
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.summary.total_megapool_balance_delta_wei = '0';
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.summary.early_pre_window_activity_count = 0;
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.current_el.block_number += 1;
  }),
  mutateAllThree(w56Full, 'reth_saturn_el_balance_watch', m => {
    m.el_delta.block_delta = 120.5;
  }),
  mutateOne(w56Full, 'summary', 'reth_saturn_el_balance_watch', m => {
    m.el_watch_verdict = 'quiet_locked';
  }),
  {...w56Full, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w56Full;
  await loadRadar();
  assert.match(text('reth-stats'), w56Pattern);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w56Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w56Full": w56_full_bundle,
                "w56Surge": w56_surge_bundle,
                "w56Quiet": w56_quiet_bundle,
                "w55Legacy": w55_legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave57_saturn_joint_watch_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 57 29th card passes node --check, 0 innerHTML, pure-DOM renders & wipes stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 57 bundle (28th + 29th live 6-call chained tick #2 megapool_balance_activity).
    w57_full_report = _v2_report()
    w57_full_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="credited_pre_window"
    )
    w57_full_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_activity_t2"
    )
    w57_full_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w57-full",
        w57_full_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w57_full_report["reth_saturn_el_balance_watch"][
                "report_sha256"
            ],
            "reth_saturn_joint_watch_sha256": w57_full_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w57_full_dir) as client:
        w57_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Live 6-call DepositPool surge tick #2 variant (deposit_pool_surge_observed).
    w57_surge_report = _v2_report()
    w57_surge_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_dp_surge_t2"
    )
    w57_surge_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w57-surge",
        w57_surge_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w57_surge_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w57_surge_dir) as client:
        w57_surge_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Quiet offline tick #1 variant (quiet_countdown, 0 calls).
    w57_quiet_report = _v2_report()
    w57_quiet_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="quiet_offline_t1"
    )
    w57_quiet_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w57-quiet",
        w57_quiet_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w57_quiet_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w57_quiet_dir) as client:
        w57_quiet_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 56 bundle omitting 29th artifact.
    w56_legacy_report = _v2_report()
    w56_legacy_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="dp_surge_live"
    )
    w56_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w57-legacy-w56",
        w56_legacy_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w56_legacy_report[
                "reth_saturn_el_balance_watch"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w56_legacy_dir) as client:
        w56_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w57Full, w57Surge, w57Quiet, w56Legacy} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w57Full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w57Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w57Pattern = /Saturn-1 CL\+EL Joint Rolling Watch/;

// 1. Valid Wave 57 live_activity_t2 bundle renders pure-DOM cards, details, and gate rows.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Saturn-1 CL\+EL Joint Rolling Watch \(Tick \/ CL\+EL \/ Verdict\)/);
assert.match(
  stats,
  /tick #2 \(history 2\/64\) · slot 15,990,016 \(\+640\) · blk 26,747,314 \(\+120\)/,
);
assert.match(stats, /verdict=megapool_balance_activity · material_activity_detected=true/);
assert.match(stats, /Saturn-1 CL\+EL Joint Rolling Watch \(DepositPool & Megapools\)/);
assert.match(
  stats,
  /RocketDepositPool 6\.000000 ETH \(tick=\+5\.000000 ETH, cum=\+5\.000000 ETH, surge=true\)/,
);
assert.match(
  stats,
  /MPs \(4\) 15\.250000 ETH \(base_delta=\+0\.200000 ETH, tick=\+0\.200000 ETH, cum=\+0\.200000/,
);
assert.match(stats, /credited=1, distributed=0, pre_window=1\)/);
assert.match(
  stats,
  /Saturn-1 CL\+EL Joint Rolling Watch \(Earliest Unlock \/ Budget \/ Safety\)/,
);
assert.match(stats, /earliest 0x3fe49eae00… @ 2027-01-12T23:44:23Z/);
assert.match(
  stats,
  /total_requests_used=6 \(4 CL \+ 2 EL, live_joint_refresh\) · USD 0 · observation_only=true/,
);
assert.match(detail, /Saturn-1 CL\+EL Joint Rolling Watch \[shadow_only \/ non-direct-gate\]/);
assert.match(detail, /base_delta=200000000000000000 \/ \+0\.200000 ETH/);
assert.match(gates, /Saturn-1 CL\+EL Joint Rolling Watch \(Tick \/ CL\+EL \/ Verdict\)/);
assert.match(gates, /Saturn-1 CL\+EL Joint Rolling Watch \(DepositPool \/ Megapools \/ Unlock\)/);

// 2. DepositPool surge variant renders deposit_pool_surge_observed cleanly.
bundle = w57Surge;
await loadRadar();
assert.match(
  text('reth-stats'),
  /verdict=deposit_pool_surge_observed · material_activity_detected=true/,
);
assert.match(
  text('reth-stats'),
  /RocketDepositPool 6\.000000 ETH \(tick=\+5\.000000 ETH, cum=\+5\.000000 ETH, surge=true\)/,
);
assert.match(text('reth-stats'), /credited=0, distributed=0, pre_window=0/);

// 3. Quiet offline tick #1 variant renders quiet_countdown & 0 calls cleanly.
bundle = w57Quiet;
await loadRadar();
assert.match(
  text('reth-stats'),
  /tick #1 \(history 1\/64\) · slot 15,989,376 \(\+0\) · blk 26,747,194 \(\+0\)/,
);
assert.match(text('reth-stats'), /verdict=quiet_countdown · material_activity_detected=false/);
assert.match(
  text('reth-stats'),
  /RocketDepositPool 0\.500000 ETH \(tick=n\/a, cum=0\.000000 ETH, surge=false\)/,
);
assert.match(
  text('reth-stats'),
  /total_requests_used=0 \(0 CL \+ 0 EL, offline_composition\) · USD 0 · observation_only=true/,
);

// 4. Legacy Wave 56 bundle omits 29th cleanly (no stale DOM), preserving 28th.
bundle = w56Legacy;
await loadRadar();
assert.doesNotMatch(details(), w57Pattern);
assert.match(text('reth-stats'), /Saturn-1 EL Balance & DepositPool Watch \(EL Block \/ Verdict\)/);

// 5. Fail-closed tamper & 503 matrix on 29th wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.schema = 'oasis.reth-saturn-joint-watch.v99';
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => { m.execution_eligible = true; }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => { m.observation_only = false; }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.joint_verdict = 'quiet_countdown';
    m.summary.joint_verdict = 'quiet_countdown';
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.sequence_index = 3;
    m.summary.sequence_index = 3;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.summary.rolling_history_count = 1;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.summary.cumulative_head_slot_delta += 1;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.summary.cumulative_el_block_delta += 1;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.summary.deposit_pool_balance_wei = '7000000000000000000';
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.summary.earliest_countdown_s = 0;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.provenance.total_requests_used = 7;
  }),
  mutateAllThree(w57Full, 'reth_saturn_joint_watch', m => {
    m.rolling_deltas.cumulative_el_block_delta = 120.5;
  }),
  mutateOne(w57Full, 'summary', 'reth_saturn_joint_watch', m => {
    m.joint_verdict = 'quiet_countdown';
  }),
  {...w57Full, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w57Full;
  await loadRadar();
  assert.match(text('reth-stats'), w57Pattern);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w57Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w57Full": w57_full_bundle,
                "w57Surge": w57_surge_bundle,
                "w57Quiet": w57_quiet_bundle,
                "w56Legacy": w56_legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave58_live_deposit_regime_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 58 30th card passes node --check, 0 innerHTML, pure-DOM renders & wipes stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 58 bundle (29th + 30th calibrated dual-2tx 72 ETH live regime).
    w58_full_report = _v2_report()
    w58_full_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_activity_t2"
    )
    w58_full_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="dual_2tx_live_calibrated"
    )
    w58_full_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w58-full",
        w58_full_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w58_full_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
            "reth_live_deposit_regime_sha256": w58_full_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w58_full_dir) as client:
        w58_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Ekubo single-tx live variant (16.336320 ETH).
    w58_ekubo_report = _v2_report()
    w58_ekubo_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="ekubo_single_live"
    )
    w58_ekubo_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w58-ekubo",
        w58_ekubo_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w58_ekubo_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w58_ekubo_dir) as client:
        w58_ekubo_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Zero DepositPool static tick-gas variant.
    w58_zero_report = _v2_report()
    w58_zero_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="zero_deposit_pool"
    )
    w58_zero_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w58-zero",
        w58_zero_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w58_zero_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w58_zero_dir) as client:
        w58_zero_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 57 bundle omitting 30th artifact.
    w57_legacy_report = _v2_report()
    w57_legacy_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_activity_t2"
    )
    w57_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w58-legacy-w57",
        w57_legacy_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w57_legacy_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w57_legacy_dir) as client:
        w57_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinel section (available: false).
    w58_unavail_report = _v2_report()
    w58_unavail_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_activity_t2"
    )
    w58_unavail_report["reth_live_deposit_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w58_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w58-unavail",
        w58_unavail_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w58_unavail_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w58_unavail_dir) as client:
        w58_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w58Full, w58Ekubo, w58Zero, w57Legacy, w58Unavail} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w58Full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w58Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w58Pattern = /Live DepositPool (?:Exact-Size )?Regime/;

// 1. Valid Wave 58 dual_2tx_live_calibrated renders pure-DOM cards, details, and badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Live DepositPool Regime \(Block \/ Balance \/ Actionability\)/);
assert.match(stats, /RocketDepositPool 72\.000000 ETH/);
assert.match(stats, /blk 26,747,144 @ 0\.200 Gwei/);
assert.match(stats, /actionability=profitable_dual_deep_2tx/);
assert.match(stats, /winner=dual_deep_sequential_2tx \(\+/);
assert.match(stats, /Live DepositPool Regime \(Breakevens \/ 2-Tx Crossover \/ Floors\)/);
assert.match(stats, /BE overall=.* \/ Ekubo=.* \/ wstETH=.* \/ 2-tx=.* Gwei/);
assert.match(stats, /crossover=\d+\.\d{3} Gwei \(ref=(?:ekubo_direct_only|wsteth_two_hop_only)\)/);
assert.match(stats, /min_2tx_ref=\d+\.\d{6} ETH/);
assert.match(stats, /Live DepositPool Regime \(Tick-Gas \/ Frontier \/ Rust \/ Safety\)/);
assert.match(stats, /tick_gas=ON \(3,305\/3,305 gas\/tick\)/);
assert.match(stats, /125 µs/);
assert.match(stats, /USD 0 · observation_only=true/);
assert.match(detail, /Live DepositPool Exact-Size Regime \[shadow_only \/ non-direct-gate\]/);
assert.match(gates, /Live DepositPool Regime \(Live Assessment \/ Actionability\)/);
assert.match(gates, /profitable_dual_deep_2tx/);
assert.match(gates, /Live DepositPool Regime \(Breakevens \/ Crossover \/ Tick-Gas\)/);

// 2. Ekubo single-tx live 16.336320 ETH variant renders cleanly.
bundle = w58Ekubo;
await loadRadar();
assert.match(text('reth-stats'), /RocketDepositPool 16\.336320 ETH/);
assert.match(text('reth-stats'), /actionability=profitable_single_tx_ekubo/);
assert.match(text('reth-stats'), /winner=ekubo_direct_only/);

// 3. Zero DepositPool static tick-gas variant renders cleanly with n/a crossover.
bundle = w58Zero;
await loadRadar();
assert.match(text('reth-stats'), /RocketDepositPool 0\.000000 ETH/);
assert.match(text('reth-stats'), /actionability=zero_deposit_pool/);
assert.match(text('reth-stats'), /tick_gas=OFF \(0\/0 gas\/tick\)/);
assert.match(text('reth-stats'), /crossover=n\/a/);

// 4. Legacy Wave 57 bundle omits 30th cleanly (no stale DOM), preserving 29th.
bundle = w57Legacy;
await loadRadar();
assert.doesNotMatch(details(), w58Pattern);
assert.match(
  text('reth-stats'),
  /Saturn-1 CL\+EL Joint Rolling Watch \(Tick \/ CL\+EL \/ Verdict\)/,
);

// 5. Unavailable 30th sentinel renders Not loaded gracefully without error.
bundle = w58Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Live DepositPool Exact-Size Regime: Not loaded/);

// 6. Fail-closed tamper & 503 matrix on 30th wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    m.schema = 'oasis.reth-live-deposit-regime.v99';
  }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => { m.execution_eligible = true; }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => { m.observation_only = false; }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    m.live_actionability = 'profitable_single_tx_ekubo';
  }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    const bumped = BigInt(m.dual_2tx_gain_vs_best_single_wei) + 1n;
    m.dual_2tx_gain_vs_best_single_wei = bumped.toString();
  }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    m.unprofitable_frontier_cell_count += 1;
  }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    m.dynamic_tick_gas_enabled = false;
  }),
  mutateAllThree(w58Full, 'reth_live_deposit_regime', m => {
    m.rust_eval_elapsed_us = 125.5;
  }),
  mutateOne(w58Full, 'summary', 'reth_live_deposit_regime', m => {
    m.live_actionability = 'profitable_single_tx_ekubo';
  }),
  {...w58Full, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w58Full;
  await loadRadar();
  assert.match(text('reth-stats'), w58Pattern);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w58Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w58Full": w58_full_bundle,
                "w58Ekubo": w58_ekubo_bundle,
                "w58Zero": w58_zero_bundle,
                "w57Legacy": w57_legacy_bundle,
                "w58Unavail": w58_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave59_burnable_collateral_regime_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 59 31st card passes node --check, 0 innerHTML, pure-DOM renders & wipes stale DOM."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 59 bundle (30th + 31st Saturn-1 queue-lock phantom liquidity trap live).
    w59_full_report = _v2_report()
    w59_full_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="dual_2tx_live_calibrated"
    )
    w59_full_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="saturn1_phantom_trap_live"
    )
    w59_full_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w59-full",
        w59_full_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w59_full_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
            "reth_burnable_collateral_regime_sha256": w59_full_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w59_full_dir) as client:
        w59_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Dual-2tx excess unlocked variant (no phantom trap, upgraded DP).
    w59_dual_report = _v2_report()
    w59_dual_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="dual_2tx_excess_unlocked"
    )
    w59_dual_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w59-dual",
        w59_dual_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w59_dual_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w59_dual_dir) as client:
        w59_dual_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Zero burnable collateral static tick-gas variant (still catches phantom trap).
    w59_zero_report = _v2_report()
    w59_zero_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="zero_burnable_static_tick_gas"
    )
    w59_zero_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w59-zero",
        w59_zero_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w59_zero_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w59_zero_dir) as client:
        w59_zero_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 58 bundle omitting 31st artifact.
    w58_legacy_report = _v2_report()
    w58_legacy_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="dual_2tx_live_calibrated"
    )
    w58_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w59-legacy-w58",
        w58_legacy_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w58_legacy_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w58_legacy_dir) as client:
        w58_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinel section (available: false).
    w59_unavail_report = _v2_report()
    w59_unavail_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="dual_2tx_live_calibrated"
    )
    w59_unavail_report["reth_burnable_collateral_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w59_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w59-unavail",
        w59_unavail_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w59_unavail_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w59_unavail_dir) as client:
        w59_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w59Full, w59Dual, w59Zero, w58Legacy, w59Unavail} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w59Full['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w59Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const w59Pattern = /(?:Saturn-1 )?Burnable Collateral Regime/;

// 1. Valid Wave 59 Saturn-1 phantom-trap bundle renders pure-DOM cards, details, and badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(
  stats,
  /Burnable Collateral Regime \(RocketStorage \/ 0-Wei Conservation \/ Queue-Lock\)/,
);
assert.match(stats, /RocketStorage dp=0xce152942… vs legacy=0xdd3f50f8… \(upgraded=true\)/);
assert.match(stats, /getTotalCollateral=0\.000001 ETH .*0-wei conservation=true/);
assert.match(
  stats,
  /queue_locked=24\.336320\/24\.336320 ETH \(excess=0\.000000 ETH, node_queue=2808\.000000 ETH\)/,
);
assert.match(
  stats,
  /Burnable Collateral Regime \(Phantom Liquidity Trap \/ Legacy Stale \/ Actionability\)/,
);
assert.match(stats, /phantom_trap=true \(overstatement=\+\d+\.\d{6} ETH,/);
assert.match(stats, /legacy_stale_phantom=true \(24\.336320 ETH\)/);
assert.match(stats, /blk 26,758,015 @ 0\.200 Gwei/);
assert.match(stats, /actionability=unprofitable_at_live_base_fee/);
assert.match(
  stats,
  /Burnable Collateral Regime \(Breakevens \/ Crossover \/ Megapool Inflow Floors\)/,
);
assert.match(stats, /min_prof_mp=\d+\.\d{6} ETH · min_2tx_mp=\d+\.\d{6} ETH/);
assert.match(stats, /Burnable Collateral Regime \(Tick-Gas \/ Frontier \/ Rust \/ Safety\)/);
assert.match(stats, /tick_gas=ON \(3,305\/3,305 gas\/tick\)/);
assert.match(stats, /142 µs/);
assert.match(stats, /USD 0 · observation_only=true/);
assert.match(detail, /Saturn-1 Burnable Collateral Regime \[shadow_only \/ non-direct-gate\]/);
assert.match(gates, /Burnable Collateral Regime \(RocketStorage \/ 0-Wei Conservation\)/);
assert.match(gates, /0-wei conservation=true/);
assert.match(gates, /dp_upgraded=true/);
assert.match(gates, /Burnable Collateral Regime \(Phantom Liquidity \/ Legacy Stale Trap\)/);
assert.match(gates, /WARN: phantom_liquidity_trap/);
assert.match(gates, /WARN: legacy_stale_phantom/);
assert.match(gates, /Burnable Collateral Regime \(Megapool Inflow Frontier \/ Tick-Gas\)/);

// 2. Dual-2tx excess unlocked variant renders without phantom warnings.
bundle = w59Dual;
await loadRadar();
assert.match(text('reth-stats'), /getTotalCollateral=72\.000000 ETH/);
assert.match(text('reth-stats'), /phantom_trap=false \(overstatement=\+0\.000000 ETH,/);
assert.match(text('reth-stats'), /actionability=profitable_dual_deep_2tx/);
assert.match(text('reth-gates'), /phantom_trap=false/);
assert.match(text('reth-gates'), /legacy_stale_phantom=false/);

// 3. Zero burnable collateral static tick-gas variant renders cleanly.
bundle = w59Zero;
await loadRadar();
assert.match(text('reth-stats'), /getTotalCollateral=0\.000000 ETH/);
assert.match(text('reth-stats'), /actionability=zero_burnable_collateral/);
assert.match(text('reth-stats'), /tick_gas=OFF \(0\/0 gas\/tick\)/);
assert.match(text('reth-stats'), /crossover=n\/a/);
assert.match(text('reth-gates'), /WARN: phantom_liquidity_trap/);

// 4. Legacy Wave 58 bundle omits 31st cleanly (no stale DOM), preserving 30th.
bundle = w58Legacy;
await loadRadar();
assert.doesNotMatch(details(), w59Pattern);
assert.match(
  text('reth-stats'),
  /Live DepositPool Regime \(Block \/ Balance \/ Actionability\)/,
);

// 5. Unavailable 31st sentinel renders Not loaded gracefully without error.
bundle = w59Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Saturn-1 Burnable Collateral Regime: Not loaded/);

// 6. Fail-closed tamper & 503 matrix on 31st wipes ALL stale DOM!
const badBundles = [
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.schema = 'oasis.reth-burnable-collateral-regime.v99';
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => { m.execution_eligible = true; }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => { m.observation_only = false; }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.conservation_verified = false;
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    const bumped = BigInt(m.reth_total_collateral_wei) + 1n;
    m.reth_total_collateral_wei = bumped.toString();
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    const bumped = BigInt(m.queue_locked_deposit_pool_wei) - 1n;
    m.queue_locked_deposit_pool_wei = bumped.toString();
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.phantom_liquidity_trap_detected = false;
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    const bumped = BigInt(m.phantom_profit_overstatement_wei) + 1n;
    m.phantom_profit_overstatement_wei = bumped.toString();
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.deposit_pool_upgraded_from_legacy = false;
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.unprofitable_frontier_cell_count += 1;
  }),
  mutateAllThree(w59Full, 'reth_burnable_collateral_regime', m => {
    m.rust_eval_elapsed_us = 142.5;
  }),
  mutateOne(w59Full, 'summary', 'reth_burnable_collateral_regime', m => {
    m.phantom_liquidity_trap_detected = false;
  }),
  {...w59Full, [rethBurnPath]: 503},
];
for (const bad of badBundles) {
  bundle = w59Full;
  await loadRadar();
  assert.match(text('reth-stats'), w59Pattern);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), w59Pattern);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w59Full": w59_full_bundle,
                "w59Dual": w59_dual_bundle,
                "w59Zero": w59_zero_bundle,
                "w58Legacy": w58_legacy_bundle,
                "w59Unavail": w59_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave60_saturn_el_and_joint_watch_burnable_audit_badges_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 60 pure-DOM RocketStorage & queue-lock badges on 28th+29th with 0 innerHTML & wipe."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Enriched 28th EL watch with 1 wei queue-locked surge & legacy stale phantom.
    w60_el_1wei_report = _v2_report()
    w60_el_1wei_report["reth_saturn_el_balance_watch"] = (
        _valid_reth_saturn_el_balance_watch_with_audit(scenario="queue_locked_1wei")
    )
    w60_el_1wei_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w60-el-1wei",
        w60_el_1wei_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w60_el_1wei_report[
                "reth_saturn_el_balance_watch"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w60_el_1wei_dir) as client:
        w60_el_1wei_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Enriched 28th EL watch with sub-10**12 wei (730,182,629,195 wei) & null optional fields.
    w60_el_submicro_report = _v2_report()
    w60_el_submicro_report["reth_saturn_el_balance_watch"] = (
        _valid_reth_saturn_el_balance_watch_with_audit(scenario="sub_micro_eth_730gwei")
    )
    w60_el_submicro_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w60-el-submicro",
        w60_el_submicro_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w60_el_submicro_report[
                "reth_saturn_el_balance_watch"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w60_el_submicro_dir) as client:
        w60_el_submicro_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Enriched 28th EL watch with real immediate burnable surge (>= 5 ETH burnable).
    w60_el_surge_report = _v2_report()
    w60_el_surge_report["reth_saturn_el_balance_watch"] = (
        _valid_reth_saturn_el_balance_watch_with_audit(scenario="real_burnable_surge")
    )
    w60_el_surge_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w60-el-real-surge",
        w60_el_surge_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w60_el_surge_report[
                "reth_saturn_el_balance_watch"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w60_el_surge_dir) as client:
        w60_el_surge_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. 29th joint watch base bundle (dp_bal = 6 ETH, surge_thresh = 5 ETH, surge = True)
    #    plus Track-1-contract canonical 19-key burnable_collateral_audit payloads.
    w60_joint_base_sec = _valid_reth_saturn_joint_watch(variant="live_dp_surge_t2")
    w60_joint_report = _v2_report()
    w60_joint_report["reth_saturn_joint_watch"] = w60_joint_base_sec
    w60_joint_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w60-joint-base",
        w60_joint_report,
        manifest_overrides={
            "reth_saturn_joint_watch_sha256": w60_joint_base_sec["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w60_joint_dir) as client:
        w60_joint_base_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    resolved_dp = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    jw_dp_bal = int(str(w60_joint_base_sec["el_snapshot"]["deposit_pool_balance_wei"]), 10)
    jw_surge_thresh = int(
        str(w60_joint_base_sec["parameters"]["el_deposit_pool_surge_threshold_wei"]), 10
    )
    joint_audit_1wei = build_burnable_collateral_audit(
        resolved_deposit_pool_address=resolved_dp,
        deposit_pool_balance_wei=jw_dp_bal,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=jw_surge_thresh,
        deposit_pool_node_balance_wei=2_808 * 10**18,
        legacy_deposit_pool_excess_balance_wei=jw_dp_bal,
    )
    joint_audit_real_surge = build_burnable_collateral_audit(
        resolved_deposit_pool_address=resolved_dp,
        deposit_pool_balance_wei=jw_dp_bal,
        deposit_pool_excess_balance_wei=5_500_000_000_000_000_000,
        reth_contract_eth_balance_wei=500_000_000_000_000_000,
        reth_total_collateral_wei=6_000_000_000_000_000_000,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=jw_surge_thresh,
        deposit_pool_node_balance_wei=500_000_000_000_000_000,
        legacy_deposit_pool_excess_balance_wei=5_500_000_000_000_000_000,
    )

    # 5. Legacy 28th + 29th bundle WITHOUT burnable_collateral_audit (zero regression).
    w60_legacy_report = _v2_report()
    w60_legacy_report["reth_saturn_el_balance_watch"] = _valid_reth_saturn_el_balance_watch(
        variant="dp_surge_live"
    )
    w60_legacy_report["reth_saturn_joint_watch"] = _valid_reth_saturn_joint_watch(
        variant="live_activity_t2"
    )
    w60_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w60-legacy",
        w60_legacy_report,
        manifest_overrides={
            "reth_saturn_el_balance_watch_sha256": w60_legacy_report[
                "reth_saturn_el_balance_watch"
            ]["report_sha256"],
            "reth_saturn_joint_watch_sha256": w60_legacy_report["reth_saturn_joint_watch"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w60_legacy_dir) as client:
        w60_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {
  w60El1Wei,
  w60ElSubMicro,
  w60ElRealSurge,
  w60JointBase,
  jointAudit1Wei,
  jointAuditRealSurge,
  w60Legacy,
} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w60El1Wei['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w60El1Wei;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const auditPattern = /RocketStorage \/ Burnable Audit/;

// 1. 28th EL watch WITH burnable_collateral_audit (1 wei queue-locked surge + legacy phantom).
await loadRadar();
assert.match(
  text('reth-stats'),
  /Saturn-1 EL Balance & DepositPool Watch \(RocketStorage \/ Burnable Audit\)/,
);
assert.match(text('reth-stats'), /RocketStorage dp=0xce152942… \(upgraded=true\)/);
assert.match(text('reth-stats'), /burnable=1 wei \(0-wei conservation=true\)/);
assert.match(text('reth-stats'), /queue_locked=24\.336320 ETH \/ 24\.336320 ETH/);
assert.match(text('reth-stats'), /node_queue=2808\.000000 ETH/);
assert.match(text('reth-stats'), /WARN: queue_locked_surge/);
assert.match(text('reth-stats'), /WARN: legacy_stale_phantom/);
assert.doesNotMatch(text('reth-stats'), /burnable=0\.000000 ETH/);
assert.match(
  text('reth-detail'),
  /Saturn-1 EL Balance & DepositPool Watch Burnable Audit: RocketStorage dp=0xce152942…/,
);
assert.match(
  text('reth-gates'),
  /Saturn-1 EL Balance &amp; DepositPool Watch \(RocketStorage \/ Burnable Audit\)/,
);
assert.match(text('reth-gates'), /RocketStorage=0xce152942…/);
assert.match(text('reth-gates'), /dp_upgraded=true/);
assert.match(text('reth-gates'), /burnable=1 wei/);
assert.match(text('reth-gates'), /queue_locked=24\.336320 ETH/);
assert.match(text('reth-gates'), /node_queue=2808\.000000 ETH/);
assert.match(text('reth-gates'), /WARN: queue_locked_surge/);
assert.match(text('reth-gates'), /WARN: legacy_stale_phantom/);
assert.doesNotMatch(text('reth-gates'), /OK: immediate_burnable_surge/);

// 2. 28th EL watch WITH sub-10**12 wei (730,182,629,195 wei) renders exact wei & omits null fields.
bundle = w60ElSubMicro;
await loadRadar();
assert.match(text('reth-stats'), /burnable=730,182,629,195 wei/);
assert.doesNotMatch(text('reth-stats'), /burnable=0\.000000 ETH/);
assert.doesNotMatch(text('reth-stats'), /node_queue=/);
assert.doesNotMatch(text('reth-stats'), /WARN: legacy_stale_phantom/);
assert.match(text('reth-gates'), /burnable=730,182,629,195 wei/);
assert.match(text('reth-gates'), /WARN: queue_locked_surge/);

// 3. 28th EL watch WITH real immediate burnable surge renders OK: immediate_burnable_surge.
bundle = w60ElRealSurge;
await loadRadar();
assert.match(text('reth-stats'), /burnable=12\.000000 ETH/);
assert.match(text('reth-stats'), /OK: immediate_burnable_surge/);
assert.doesNotMatch(text('reth-stats'), /WARN: queue_locked_surge/);
assert.doesNotMatch(text('reth-stats'), /WARN: legacy_stale_phantom/);
assert.match(text('reth-gates'), /OK: immediate_burnable_surge/);

// 4. 29th Joint Watch WITH burnable_collateral_audit (7-call live: 4 CL + 3 EL, 1 wei locked).
const w60Joint1Wei = mutateAllThree(w60JointBase, 'reth_saturn_joint_watch', m => {
  m.provenance.el_requests_used = 3;
  m.provenance.total_requests_used = m.provenance.beacon_requests_used + 3;
  m.el_snapshot.source_el_requests_used = 3;
  m.burnable_collateral_audit = structuredClone(jointAudit1Wei);
});
bundle = w60Joint1Wei;
await loadRadar();
assert.match(
  text('reth-stats'),
  /Saturn-1 CL\+EL Joint Rolling Watch \(RocketStorage \/ Burnable Audit\)/,
);
assert.match(text('reth-stats'), /RocketStorage dp=0xce152942… \(upgraded=true\)/);
assert.match(text('reth-stats'), /burnable=1 wei \(0-wei conservation=true\)/);
assert.match(text('reth-stats'), /queue_locked=6\.000000 ETH \/ 6\.000000 ETH/);
assert.match(text('reth-stats'), /node_queue=2808\.000000 ETH/);
assert.match(text('reth-stats'), /WARN: queue_locked_surge/);
assert.match(text('reth-stats'), /WARN: legacy_stale_phantom/);
assert.match(
  text('reth-detail'),
  /Saturn-1 CL\+EL Joint Rolling Watch Burnable Audit: RocketStorage dp=0xce152942…/,
);
assert.match(
  text('reth-gates'),
  /Saturn-1 CL\+EL Joint Rolling Watch \(RocketStorage \/ Burnable Audit\)/,
);
assert.match(text('reth-gates'), /RocketStorage=0xce152942…/);
assert.match(text('reth-gates'), /dp_upgraded=true/);
assert.match(text('reth-gates'), /burnable=1 wei/);
assert.match(text('reth-gates'), /WARN: queue_locked_surge/);
assert.match(text('reth-gates'), /WARN: legacy_stale_phantom/);
assert.doesNotMatch(text('reth-gates'), /OK: immediate_burnable_surge/);

// 5. 29th Joint Watch WITH real immediate burnable surge (7-call live: 4 CL + 3 EL).
const w60JointRealSurge = mutateAllThree(w60JointBase, 'reth_saturn_joint_watch', m => {
  m.provenance.el_requests_used = 3;
  m.provenance.total_requests_used = m.provenance.beacon_requests_used + 3;
  m.el_snapshot.source_el_requests_used = 3;
  m.burnable_collateral_audit = structuredClone(jointAuditRealSurge);
});
bundle = w60JointRealSurge;
await loadRadar();
assert.match(text('reth-stats'), /burnable=6\.000000 ETH/);
assert.match(text('reth-stats'), /OK: immediate_burnable_surge/);
assert.doesNotMatch(text('reth-stats'), /WARN: queue_locked_surge/);
assert.doesNotMatch(text('reth-gates'), /WARN: legacy_stale_phantom/);

// 6. Legacy 28th + 29th bundle WITHOUT burnable_collateral_audit renders with no stale badges.
bundle = w60Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Saturn-1 EL Balance & DepositPool Watch \(EL Block \/ Verdict\)/);
assert.match(
  text('reth-stats'),
  /Saturn-1 CL\+EL Joint Rolling Watch \(Tick \/ CL\+EL \/ Verdict\)/,
);
assert.doesNotMatch(details(), auditPattern);
assert.doesNotMatch(details(), /WARN: queue_locked_surge/);
assert.doesNotMatch(details(), /OK: immediate_burnable_surge/);
assert.doesNotMatch(details(), /undefined/);

// 7. Fail-closed tamper & 503 matrix on 28th burnable_collateral_audit wipes ALL stale DOM!
const badElBundles = [
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.reth_total_collateral_wei = '999';
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.deposit_pool_surge_is_queue_locked = false;
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.immediate_burnable_surge_detected = true;
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.legacy_excess_phantom_wei = '0';
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.legacy_stale_address_phantom_detected = false;
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.resolved_deposit_pool_address =
      '0x1111111111111111111111111111111111111111';
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.rocket_deposit_pool_key_bytes32 = '0x' + '1'.repeat(64);
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.extra = '1';
  }),
  mutateAllThree(w60El1Wei, 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.deposit_pool_balance_wei = 1.5;
  }),
  mutateOne(w60El1Wei, 'summary', 'reth_saturn_el_balance_watch', m => {
    m.burnable_collateral_audit.deposit_pool_surge_is_queue_locked = false;
  }),
  {...w60El1Wei, [rethBurnPath]: 503},
];
for (const bad of badElBundles) {
  bundle = w60El1Wei;
  await loadRadar();
  assert.match(text('reth-stats'), auditPattern);
  assert.match(text('reth-gates'), /WARN: queue_locked_surge/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), auditPattern);
  assert.doesNotMatch(details(), /WARN: queue_locked_surge/);
  assert.doesNotMatch(details(), /0xce152942/);
}

// 8. Fail-closed tamper & 503 matrix on 29th burnable_collateral_audit wipes ALL stale DOM!
const badJointBundles = [
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.provenance.el_requests_used = 2;
    m.provenance.total_requests_used = m.provenance.beacon_requests_used + 2;
    m.el_snapshot.source_el_requests_used = 2;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.reth_total_collateral_wei = '999';
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.immediately_burnable_eth_wei = '2';
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.queue_locked_deposit_pool_wei = '1';
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.conservation_verified = false;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.deposit_pool_surge_is_queue_locked = false;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.immediate_burnable_surge_detected = true;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.legacy_excess_phantom_wei = '1';
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.legacy_stale_address_phantom_detected = false;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.resolved_deposit_pool_address =
      '0x0000000000000000000000000000000000000000';
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.deposit_pool_upgraded_from_legacy = false;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    delete m.burnable_collateral_audit.conservation_verified;
  }),
  mutateAllThree(w60Joint1Wei, 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.reth_contract_eth_balance_wei = 1.5;
  }),
  mutateOne(w60Joint1Wei, 'reth-burn', 'reth_saturn_joint_watch', m => {
    m.burnable_collateral_audit.deposit_pool_surge_is_queue_locked = false;
  }),
  {...w60Joint1Wei, [rethBurnPath]: 503},
];
for (const bad of badJointBundles) {
  bundle = w60Joint1Wei;
  await loadRadar();
  assert.match(text('reth-stats'), auditPattern);
  assert.match(text('reth-gates'), /WARN: queue_locked_surge/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), auditPattern);
  assert.doesNotMatch(details(), /WARN: queue_locked_surge/);
  assert.doesNotMatch(details(), /0xce152942/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w60El1Wei": w60_el_1wei_bundle,
                "w60ElSubMicro": w60_el_submicro_bundle,
                "w60ElRealSurge": w60_el_surge_bundle,
                "w60JointBase": w60_joint_base_bundle,
                "jointAudit1Wei": joint_audit_1wei,
                "jointAuditRealSurge": joint_audit_real_surge,
                "w60Legacy": w60_legacy_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave61_30th_and_31st_min_dual_leg_floor_badges_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 61 pure-DOM min_leg badges/text on 30th & 31st with 0 innerHTML & fail-closed wipe."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Both 30th & 31st WITH 0.1 rETH min_dual_leg_reth_wei floor (100000000000000000).
    w61_floor_01_report = _v2_report()
    w61_floor_01_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime_with_floor(
        variant="dual_2tx_live_calibrated", min_dual_leg_reth_wei=100_000_000_000_000_000
    )
    w61_floor_01_report["reth_burnable_collateral_regime"] = (
        _valid_reth_burnable_collateral_regime_with_floor(
            variant="dual_2tx_excess_unlocked", min_dual_leg_reth_wei=100_000_000_000_000_000
        )
    )
    w61_floor_01_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w61-floor-01",
        w61_floor_01_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w61_floor_01_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
            "reth_burnable_collateral_regime_sha256": w61_floor_01_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w61_floor_01_dir) as client:
        w61_floor_01_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Both 30th & 31st WITH sub-10**12 wei floor (730,182,629,195 wei -> exact wei unit).
    w61_submicro_report = _v2_report()
    w61_submicro_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime_with_floor(
        variant="dual_2tx_live_calibrated", min_dual_leg_reth_wei=730_182_629_195
    )
    w61_submicro_report["reth_burnable_collateral_regime"] = (
        _valid_reth_burnable_collateral_regime_with_floor(
            variant="dual_2tx_excess_unlocked", min_dual_leg_reth_wei=730_182_629_195
        )
    )
    w61_submicro_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w61-submicro",
        w61_submicro_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w61_submicro_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
            "reth_burnable_collateral_regime_sha256": w61_submicro_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w61_submicro_dir) as client:
        w61_submicro_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. 31st naive_dual_2tx phantom trap with 0.1 rETH floor (for naive semantic tamper check).
    w61_naive_dual_report = _v2_report()
    w61_naive_dual_report["reth_burnable_collateral_regime"] = (
        _valid_reth_burnable_collateral_regime_with_floor(
            variant="naive_dual_2tx_phantom_trap", min_dual_leg_reth_wei=100_000_000_000_000_000
        )
    )
    w61_naive_dual_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w61-naive-dual",
        w61_naive_dual_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w61_naive_dual_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w61_naive_dual_dir) as client:
        w61_naive_dual_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy Wave 58/59 bundle WITHOUT min_dual_leg_reth_wei (zero regression, no min_leg text).
    w61_legacy_report = _v2_report()
    w61_legacy_report["reth_live_deposit_regime"] = _valid_reth_live_deposit_regime(
        variant="dual_2tx_live_calibrated"
    )
    w61_legacy_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="dual_2tx_excess_unlocked"
    )
    w61_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w61-legacy",
        w61_legacy_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": w61_legacy_report["reth_live_deposit_regime"][
                "report_sha256"
            ],
            "reth_burnable_collateral_regime_sha256": w61_legacy_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w61_legacy_dir) as client:
        w61_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Unavailable sentinel bundle (available: false) for both 30th & 31st.
    w61_unavail_report = _v2_report()
    w61_unavail_report["reth_live_deposit_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w61_unavail_report["reth_burnable_collateral_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w61_unavail_dir, _ = _write_radar_bundle(tmp_path / "radar-ui-w61-unavail", w61_unavail_report)
    with _radar_client(tmp_path, w61_unavail_dir) as client:
        w61_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {
  w61Floor01,
  w61SubMicro,
  w61NaiveDual,
  w61Legacy,
  w61Unavail,
} = JSON.parse(readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w61Floor01['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w61Floor01;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

const countMatches = (str, re) => (str.match(re) ?? []).length;

// 1. Valid 0.1 rETH floor renders pure-DOM stats, detail, and badges on BOTH 30th & 31st panels.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.equal(countMatches(stats, /min_leg=0\.100000 rETH/g), 2);
assert.equal(countMatches(detail, /min_leg=0\.100000 rETH/g), 2);
assert.match(
  detail,
  /Live DepositPool Exact-Size Regime Frontier & Tick-Gas:.*min_leg=0\.100000 rETH/,
);
assert.match(
  detail,
  /Saturn-1 Burnable Collateral Frontier & Tick-Gas:.*min_leg=0\.100000 rETH/,
);
// Badge cell + detail cell on BOTH 30th & 31st Frontier rows (2 badges + 2 detail cells = 4).
assert.equal(countMatches(gates, /min_leg=0\.100000 rETH/g), 4);
assert.equal(countMatches(gates, /<span class="badge[^"]*">min_leg=0\.100000 rETH<\/span>/g), 2);

// 2. Sub-10**12 wei floor (730,182,629,195 wei) renders exact wei (never misleading 0.000000 rETH).
bundle = w61SubMicro;
await loadRadar();
assert.equal(countMatches(text('reth-stats'), /min_leg=730,182,629,195 wei/g), 2);
assert.equal(countMatches(text('reth-detail'), /min_leg=730,182,629,195 wei/g), 2);
assert.equal(countMatches(text('reth-gates'), /min_leg=730,182,629,195 wei/g), 4);
assert.equal(
  countMatches(text('reth-gates'), /<span class="badge[^"]*">min_leg=730,182,629,195 wei<\/span>/g),
  2,
);
assert.doesNotMatch(details(), /min_leg=0\.000000 rETH/);

// 3. Legacy Wave 58/59 bundle omitting min_dual_leg_reth_wei renders zero min_leg badges/text.
bundle = w61Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Live DepositPool Regime \(Block \/ Balance \/ Actionability\)/);
assert.match(
  text('reth-stats'),
  /Burnable Collateral Regime \(RocketStorage \/ 0-Wei Conservation \/ Queue-Lock\)/,
);
assert.doesNotMatch(details(), /min_leg=/);
assert.doesNotMatch(details(), /undefined/);

// 4. Fail-closed tamper & 503 wipe matrix across BOTH 30th and 31st sections!
const maxFloorPlus1 = (100n * 10n ** 18n + 1n).toString();
const buildBadCasesForSection = (srcBundle, sectionKey) => [
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = '0'; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = '-1'; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = '0100000000000000000'; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = 1000; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = true; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = 0.1; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = null; }),
  mutateAllThree(srcBundle, sectionKey, m => { m.min_dual_leg_reth_wei = maxFloorPlus1; }),
  mutateAllThree(srcBundle, sectionKey, m => {
    const tooHigh = (BigInt(m.max_burnable_reth_wei) / 2n + 1n).toString();
    m.min_dual_leg_reth_wei = tooHigh;
  }),
  mutateAllThree(srcBundle, sectionKey, m => { m.extra_key = '1'; }),
  mutateAllThree(w61Unavail, sectionKey, m => {
    m.min_dual_leg_reth_wei = '100000000000000000';
  }),
  mutateOne(srcBundle, 'summary', sectionKey, m => {
    m.min_dual_leg_reth_wei = '200000000000000000';
  }),
];

const badBundles = [
  ...buildBadCasesForSection(w61Floor01, 'reth_live_deposit_regime'),
  ...buildBadCasesForSection(w61Floor01, 'reth_burnable_collateral_regime'),
  mutateAllThree(w61NaiveDual, 'reth_burnable_collateral_regime', m => {
    const naiveMaxBurn =
      (BigInt(m.deposit_pool_balance_wei) * 1_000_000_000_000_000_000n) /
      BigInt(m.exchange_rate_wad);
    m.min_dual_leg_reth_wei = (naiveMaxBurn / 2n + 1n).toString();
  }),
  {...w61Floor01, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w61Floor01;
  await loadRadar();
  assert.match(text('reth-gates'), /min_leg=0\.100000 rETH/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /min_leg=/);
  assert.doesNotMatch(details(), /Live DepositPool (?:Exact-Size )?Regime/);
  assert.doesNotMatch(details(), /(?:Saturn-1 )?Burnable Collateral Regime/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w61Floor01": w61_floor_01_bundle,
                "w61SubMicro": w61_submicro_bundle,
                "w61NaiveDual": w61_naive_dual_bundle,
                "w61Legacy": w61_legacy_bundle,
                "w61Unavail": w61_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave62_saturn_exit_settlement_forecast_pure_dom_and_tamper_wipe(
    tmp_path: Path,
) -> None:
    """Wave 62 32nd card passes 0 innerHTML, node --check, pure-DOM badges & fail-closed wipes."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for dashboard UI tests"
    sources = dashboard_sources()
    assert len(sources) == 12
    assert "innerHTML" not in sources["radar.js"]

    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Block 26,759,161 live bundle (31st + 32nd: QUEUE BYPASSED, v1.4 6-arg, exact-wei burnable).
    w62_live_report = _v2_report()
    w62_live_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="saturn1_phantom_trap_live"
    )
    w62_live_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="block_26759161_live_queue_bypassed")
    )
    w62_live_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w62-live",
        w62_live_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w62_live_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
            "reth_saturn_exit_settlement_forecast_sha256": w62_live_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w62_live_dir) as client:
        w62_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Upgraded v1.4.1 Gloas ABI + partial sweep variant (no CL join).
    w62_upgraded_report = _v2_report()
    w62_upgraded_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="upgraded_v141_gloas_partial_sweep")
    )
    w62_upgraded_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w62-upgraded",
        w62_upgraded_report,
        manifest_overrides={
            "reth_saturn_exit_settlement_forecast_sha256": w62_upgraded_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w62_upgraded_dir) as client:
        w62_upgraded_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Mixed zero-exiting tracked Megapool variant.
    w62_mixed_report = _v2_report()
    w62_mixed_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="mixed_zero_exiting_megapool")
    )
    w62_mixed_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w62-mixed",
        w62_mixed_report,
        manifest_overrides={
            "reth_saturn_exit_settlement_forecast_sha256": w62_mixed_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w62_mixed_dir) as client:
        w62_mixed_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy 40-key bundle omitting 32nd artifact.
    w62_legacy_report = _v2_report()
    w62_legacy_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="saturn1_phantom_trap_live"
    )
    w62_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w62-legacy",
        w62_legacy_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w62_legacy_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w62_legacy_dir) as client:
        w62_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinel section (available: false).
    w62_unavail_report = _v2_report()
    w62_unavail_report["reth_burnable_collateral_regime"] = _valid_reth_burnable_collateral_regime(
        variant="saturn1_phantom_trap_live"
    )
    w62_unavail_report["reth_saturn_exit_settlement_forecast"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w62_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w62-unavail",
        w62_unavail_report,
        manifest_overrides={
            "reth_burnable_collateral_regime_sha256": w62_unavail_report[
                "reth_burnable_collateral_regime"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w62_unavail_dir) as client:
        w62_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w62Live, w62Upgraded, w62Mixed, w62Legacy, w62Unavail} = JSON.parse(
  readFileSync(0, 'utf8'),
);
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w62Live['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w62Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Block 26,759,161 live bundle renders all pure-DOM cards, details, exact wei & badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(
  stats,
  /Saturn-1 Exit-Settlement Forecast \(Exiting Principal \/ Validators \/ 2-Tx Zone\)/,
);
assert.match(stats, /1,932\.000000 ETH toUser/);
assert.match(stats, /69 exiting \/ 973 active across 4\/4 Megapools/);
assert.match(stats, /4\/4 2-tx zone/);
assert.match(stats, /shortfall=3,420\.776682 ETH/);
assert.match(stats, /queue_demand=22,464\.000000 ETH/);
assert.match(stats, /QUEUE BYPASSED/);
assert.match(stats, /burnable_now=59,063,753,772 wei/);
assert.match(stats, /ABI=v1\.4 6-arg/);
assert.match(stats, /NO-exclusive=1,575 epochs \/ 7d/);
assert.match(stats, /earliest_unlock=0x3fe49eae72… @ \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z/);
assert.doesNotMatch(stats, /burnable_now=0\.000000 ETH/);

assert.match(detail, /Saturn-1 Exit-Settlement Forecast \[shadow_only \/ non-direct-gate\]/);
assert.match(detail, /burnable_now=59,063,753,772 wei/);
assert.match(gates, /<span class="badge[^"]*">v1\.4 6-arg<\/span>/);
assert.match(gates, /<span class="badge[^"]*">QUEUE BYPASSED<\/span>/);
assert.match(gates, /<span class="badge[^"]*">burnable=59,063,753,772 wei<\/span>/);
assert.match(gates, /<span class="badge[^"]*">NO-excl=1,575 epochs \/ 7d<\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 2. Upgraded v1.4.1 Gloas ABI + partial sweep renders upgrade warning badge & QUEUE SWEEP.
bundle = w62Upgraded;
await loadRadar();
assert.match(text('reth-stats'), /ABI=UPGRADED v1\.4\.1 Gloas CHECK/);
assert.match(text('reth-stats'), /QUEUE SWEEP/);
assert.match(text('reth-stats'), /burnable_now=160\.000000 ETH/);
assert.match(text('reth-stats'), /earliest_unlock=none \(EL-only\)/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">UPGRADED v1\.4\.1 Gloas CHECK<\/span>/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">QUEUE SWEEP<\/span>/);

// 3. Mixed zero-exiting tracked Megapool renders cleanly.
bundle = w62Mixed;
await loadRadar();
assert.match(text('reth-stats'), /1\/2 Megapools/);
assert.match(text('reth-stats'), /2\/2 2-tx zone/);

// 4. Legacy 40-key bundle omitting 32nd renders 31st cleanly with zero 32nd panel.
bundle = w62Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Burnable Collateral Regime/);
assert.doesNotMatch(details(), /Saturn-1 Exit-Settlement Forecast/);
assert.doesNotMatch(details(), /undefined/);

// 5. Explicit unavailable sentinel renders Not loaded row cleanly.
bundle = w62Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Saturn-1 Exit-Settlement Forecast: Not loaded/);
assert.match(text('reth-gates'), /Saturn-1 Exit-Settlement Forecast.*Not loaded/);

// 6. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const key = 'reth_saturn_exit_settlement_forecast';
const badBundles = [
  mutateAllThree(w62Live, key, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w62Live, key, m => { m.execution_eligible = true; }),
  mutateAllThree(w62Live, key, m => { m.release_permitted = true; }),
  mutateAllThree(w62Live, key, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w62Live, key, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w62Live, key, m => { m.shadow_only = false; }),
  mutateAllThree(w62Live, key, m => { m.observation_only = false; }),
  mutateAllThree(w62Live, key, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w62Live, key, m => { m.block_number = 26759161.5; }),
  mutateAllThree(w62Live, key, m => { m.abi_version = 'v1.3_legacy'; }),
  mutateAllThree(w62Live, key, m => { m.el_requests_used = 2; }),
  mutateAllThree(w62Upgraded, key, m => { m.el_requests_used = 3; }),
  mutateAllThree(w62Live, key, m => { m.immediately_burnable_eth_wei = '59063753773'; }),
  mutateAllThree(w62Live, key, m => { m.reth_total_collateral_conservation_verified = false; }),
  mutateAllThree(w62Live, key, m => { m.collateral_shortfall_eth_wei = '1'; }),
  mutateAllThree(w62Live, key, m => { m.buffer_accepts_direct_retention = false; }),
  mutateAllThree(w62Live, key, m => { m.queue_total_demand_wei = '1'; }),
  mutateAllThree(w62Live, key, m => { m.queue_deficit_to_excess_wei = '0'; }),
  mutateAllThree(w62Live, key, m => { m.deposit_pool_excess_identity_verified = false; }),
  mutateAllThree(w62Live, key, m => { m.deposit_pool_is_queue_locked = false; }),
  mutateAllThree(w62Live, key, m => { m.total_exiting_to_node_eth_wei = '0'; }),
  mutateAllThree(w62Live, key, m => { m.aggregate_swept_to_deposit_pool_eth_wei = '1'; }),
  mutateAllThree(w62Live, key, m => { m.remaining_collateral_shortfall_after_exits_wei = '0'; }),
  mutateAllThree(w62Live, key, m => { m.aggregate_bypasses_deposit_pool_queue = false; }),
  mutateAllThree(w62Live, key, m => { m.dual_deep_2tx_zone_megapool_count = 3; }),
  mutateAllThree(w62Live, key, m => { m.no_exclusive_window_seconds = 604801; }),
  mutateAllThree(w62Live, key, m => { m.earliest_cl_unlock_utc = '2027-02-30T00:00:00Z'; }),
  mutateAllThree(w62Live, key, m => { m.earliest_cl_unlock_utc = null; }),
  mutateAllThree(w62Live, key, m => { m.extra_field = '1'; }),
  mutateAllThree(w62Unavail, key, m => { m.block_number = 26759161; }),
  mutateOne(w62Live, 'summary', key, m => { m.abi_version = 'upgraded_check_v141_gloas_abi'; }),
  {...w62Live, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w62Live;
  await loadRadar();
  assert.match(text('reth-gates'), /QUEUE BYPASSED/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Saturn-1 Exit-Settlement Forecast/);
  assert.doesNotMatch(details(), /QUEUE BYPASSED/);
  assert.doesNotMatch(details(), /1,932\.000000 ETH/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w62Live": w62_live_bundle,
                "w62Upgraded": w62_upgraded_bundle,
                "w62Mixed": w62_mixed_bundle,
                "w62Legacy": w62_legacy_bundle,
                "w62Unavail": w62_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave63_33rd_34th_curve_probe_and_crossover_sweep_pure_dom_e2e_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 63: 33rd & 34th render pure-DOM cards/badges with 0 innerHTML & fail-closed wipe."""
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    node = shutil.which("node")
    assert node is not None, "node is required for console DOM E2E verification"
    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full live Wave 63 bundle (32nd + 33rd wstETH Curve win + 34th 16..56 ETH crossover sweep).
    w63_live_report = _v2_report()
    w63_live_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="block_26759161_live_queue_bypassed")
    )
    w63_live_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="live_3rpc_wsteth_win"
    )
    w63_live_report["reth_dual_deep_crossover_sweep"] = _valid_reth_dual_deep_crossover_sweep(
        variant="live_16_to_56_eth_osaka_agreed"
    )
    w63_live_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w63-live",
        w63_live_report,
        manifest_overrides={
            "reth_saturn_exit_settlement_forecast_sha256": w63_live_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
            "reth_curve_venues_probe_sha256": w63_live_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_dual_deep_crossover_sweep_sha256": w63_live_report[
                "reth_dual_deep_crossover_sweep"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w63_live_dir) as client:
        w63_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Alternate variants: Curve keep/null-TVL + Sweep offline no-Osaka / no-crossover.
    w63_alt_report = _v2_report()
    w63_alt_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="offline_null_tvl"
    )
    w63_alt_report["reth_dual_deep_crossover_sweep"] = _valid_reth_dual_deep_crossover_sweep(
        variant="offline_no_crossover_all_single"
    )
    w63_alt_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w63-alt",
        w63_alt_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": w63_alt_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_dual_deep_crossover_sweep_sha256": w63_alt_report[
                "reth_dual_deep_crossover_sweep"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w63_alt_dir) as client:
        w63_alt_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Disagreed Osaka winner + Curve both adapters variant.
    w63_disagree_report = _v2_report()
    w63_disagree_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="live_2rpc_both"
    )
    w63_disagree_report["reth_dual_deep_crossover_sweep"] = _valid_reth_dual_deep_crossover_sweep(
        variant="offline_osaka_winner_disagreed"
    )
    w63_disagree_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w63-disagree",
        w63_disagree_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": w63_disagree_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_dual_deep_crossover_sweep_sha256": w63_disagree_report[
                "reth_dual_deep_crossover_sweep"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w63_disagree_dir) as client:
        w63_disagree_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy 41-key bundle omitting 33rd & 34th.
    w63_legacy_report = _v2_report()
    w63_legacy_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="block_26759161_live_queue_bypassed")
    )
    w63_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w63-legacy",
        w63_legacy_report,
        manifest_overrides={
            "reth_saturn_exit_settlement_forecast_sha256": w63_legacy_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w63_legacy_dir) as client:
        w63_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinels (`available: false`) for both 33rd & 34th.
    w63_unavail_report = _v2_report()
    w63_unavail_report["reth_saturn_exit_settlement_forecast"] = (
        _valid_reth_saturn_exit_settlement_forecast(variant="block_26759161_live_queue_bypassed")
    )
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w63_unavail_report["reth_curve_venues_probe"] = dict(unavail_sentinel)
    w63_unavail_report["reth_dual_deep_crossover_sweep"] = dict(unavail_sentinel)
    w63_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w63-unavail",
        w63_unavail_report,
        manifest_overrides={
            "reth_saturn_exit_settlement_forecast_sha256": w63_unavail_report[
                "reth_saturn_exit_settlement_forecast"
            ]["report_sha256"],
            "reth_curve_venues_probe_sha256": None,
            "reth_dual_deep_crossover_sweep_sha256": None,
        },
    )
    with _radar_client(tmp_path, w63_unavail_dir) as client:
        w63_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w63Live, w63Alt, w63Disagree, w63Legacy, w63Unavail} = JSON.parse(
  readFileSync(0, 'utf8'),
);
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w63Live['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w63Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Live Wave 63 bundle renders both Curve 4-pool & Crossover Sweep cards, details & badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Curve 4-Pool Venues Probe \(Depth \/ Reserves \/ EIP-170 Verdict\)/);
assert.match(stats, /evaluate_curve_wsteth_second_leg_adapter/);
assert.match(stats, /EVALUATE CURVE WSTETH 2ND-LEG/);
assert.match(stats, /pools=4\/4 verified/);
assert.match(stats, /qualifying=\[curve_wsteth_reth_crypto\]/);
assert.match(stats, /EIP-170 margin=2,429 B/);

assert.match(stats, /Dual-Deep 2-Tx Crossover Sweep \(Range \/ Boundary \/ Gain\)/);
assert.match(stats, /range=16 ETH\.\.56 ETH \(5 surges\)/);
assert.match(stats, /MONOTONIC CROSSOVER/);
assert.match(stats, /concentrate_final_tx=true \(max_final_bribe=100\.00% \/ 10,000 bps\)/);
assert.match(stats, /OSAKA PARITY AGREED/);

assert.match(detail, /Curve 4-Pool Venues Probe \[shadow_only \/ non-direct-gate\]/);
assert.match(detail, /Dual-Deep 2-Tx Crossover Sweep \[shadow_only \/ non-direct-gate\]/);
assert.match(gates, /<span class="badge[^"]*">EVALUATE CURVE WSTETH 2ND-LEG<\/span>/);
assert.match(gates, /<span class="badge[^"]*">EIP-170=2,429 B<\/span>/);
assert.match(gates, /<span class="badge[^"]*">MONOTONIC CROSSOVER<\/span>/);
assert.match(gates, /<span class="badge[^"]*">FINAL-TX BRIBE 100\.00%<\/span>/);
assert.match(gates, /<span class="badge[^"]*">OSAKA PARITY AGREED/);
assert.doesNotMatch(details(), /undefined/);

// 2. Alternate offline null-TVL + no-crossover variants render cleanly.
bundle = w63Alt;
await loadRadar();
assert.match(text('reth-stats'), /KEEP EKUBO\/UNIV4 ONLY/);
assert.match(text('reth-stats'), /TVL=n\/a/);
assert.match(text('reth-stats'), /NO CROSSOVER/);
assert.match(text('reth-stats'), /OSAKA PARITY NOT EVALUATED/);
assert.doesNotMatch(details(), /undefined/);

// 3. Both Curve adapters + Osaka winner disagreement badges render cleanly.
bundle = w63Disagree;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">EVALUATE BOTH CURVE ADAPTERS<\/span>/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">OSAKA WINNER DISAGREED/);

// 4. Legacy 41-key bundle omitting 33rd & 34th renders 32nd cleanly without 33rd/34th panels.
bundle = w63Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Saturn-1 Exit-Settlement Forecast/);
assert.doesNotMatch(details(), /Curve 4-Pool Venues Probe/);
assert.doesNotMatch(details(), /Dual-Deep 2-Tx Crossover Sweep/);
assert.doesNotMatch(details(), /undefined/);

// 5. Explicit unavailable sentinels render graceful Not loaded empty state.
bundle = w63Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Curve 4-Pool Venues Probe: Not loaded/);
assert.match(text('reth-detail'), /Dual-Deep 2-Tx Crossover Sweep: Not loaded/);
assert.match(text('reth-gates'), /Curve 4-Pool Venues Probe.*Not loaded/);
assert.match(text('reth-gates'), /Dual-Deep 2-Tx Crossover Sweep.*Not loaded/);

// 6. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const cKey = 'reth_curve_venues_probe';
const sKey = 'reth_dual_deep_crossover_sweep';
const badBundles = [
  mutateAllThree(w63Live, cKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w63Live, cKey, m => { m.status = 'ok'; }),
  mutateAllThree(w63Live, cKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w63Live, cKey, m => { m.release_permitted = true; }),
  mutateAllThree(w63Live, cKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w63Live, cKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w63Live, cKey, m => { m.shadow_only = false; }),
  mutateAllThree(w63Live, cKey, m => { m.observation_only = false; }),
  mutateAllThree(w63Live, cKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w63Live, cKey, m => { m.block_number = 26761003.5; }),
  mutateAllThree(w63Live, cKey, m => { m.rpc_requests_used = 4; }),
  mutateAllThree(w63Live, cKey, m => { m.verified_pool_count = 3; }),
  mutateAllThree(w63Live, cKey, m => { m.adapter_verdict = 'keep_ekubo_univ4_only'; }),
  mutateAllThree(w63Live, cKey, m => { m.qualifying_pool_keys = ['curve_fake_pool']; }),
  mutateAllThree(w63Live, cKey, m => { m.eip170_remaining_bytes = 2428; }),
  mutateAllThree(w63Live, cKey, m => { m.best_wsteth_edge_bps = null; }),
  mutateAllThree(w63Live, cKey, m => { m.extra_field = 1; }),
  mutateOne(w63Live, 'summary', cKey, m => { m.rpc_requests_used = 2; }),
  mutateAllThree(w63Unavail, cKey, m => { m.block_number = 26761003; }),

  mutateAllThree(w63Live, sKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w63Live, sKey, m => { m.status = 'ok'; }),
  mutateAllThree(w63Live, sKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w63Live, sKey, m => { m.release_permitted = true; }),
  mutateAllThree(w63Live, sKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w63Live, sKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w63Live, sKey, m => { m.shadow_only = false; }),
  mutateAllThree(w63Live, sKey, m => { m.unsigned_only = false; }),
  mutateAllThree(w63Live, sKey, m => { m.raw_signed_tx_present = true; }),
  mutateAllThree(w63Live, sKey, m => { m.broadcast_attempted = true; }),
  mutateAllThree(w63Live, sKey, m => { m.all_safety_invariants_passed = false; }),
  mutateAllThree(w63Live, sKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w63Live, sKey, m => { m.osaka_drill_invocations = 2; }),
  mutateAllThree(w63Live, sKey, m => { m.surge_count = 1; }),
  mutateAllThree(w63Live, sKey, m => { m.crossover_detected = false; }),
  mutateAllThree(w63Live, sKey, m => { m.monotonic_crossover = false; }),
  mutateAllThree(w63Live, sKey, m => { m.max_final_tx_bribe_share_bps = 10001; }),
  mutateAllThree(w63Live, sKey, m => { m.max_osaka_drift_bps = 0.5; }),
  mutateAllThree(w63Live, sKey, m => { m.extra_field = 1; }),
  mutateOne(w63Live, 'summary', sKey, m => { m.concentrate_bribe_on_final_tx = false; }),
  mutateAllThree(w63Unavail, sKey, m => { m.surge_count = 5; }),
  {...w63Live, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w63Live;
  await loadRadar();
  assert.match(text('reth-gates'), /EVALUATE CURVE WSTETH 2ND-LEG/);
  assert.match(text('reth-gates'), /MONOTONIC CROSSOVER/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Curve 4-Pool Venues Probe/);
  assert.doesNotMatch(details(), /Dual-Deep 2-Tx Crossover Sweep/);
  assert.doesNotMatch(details(), /EVALUATE CURVE WSTETH 2ND-LEG/);
  assert.doesNotMatch(details(), /MONOTONIC CROSSOVER/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w63Live": w63_live_bundle,
                "w63Alt": w63_alt_bundle,
                "w63Disagree": w63_disagree_bundle,
                "w63Legacy": w63_legacy_bundle,
                "w63Unavail": w63_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave64_35th_36th_tri_deep_curve_and_fluid_probe_pure_dom_e2e_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 64: 35th & 36th render pure-DOM cards/badges with 0 innerHTML & fail-closed wipe."""
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    node = shutil.which("node")
    assert node is not None, "node is required for console DOM E2E verification"
    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full live Wave 64 bundle (33rd + 34th + 35th tri-deep Curve + 36th Fluid Pool #1 probe).
    w64_live_report = _v2_report()
    w64_live_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="live_3rpc_wsteth_win"
    )
    w64_live_report["reth_dual_deep_crossover_sweep"] = _valid_reth_dual_deep_crossover_sweep(
        variant="live_16_to_56_eth_osaka_agreed"
    )
    w64_live_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="cross_block_drift_plus3_eval_bytecode"
    )
    w64_live_report["reth_fluid_wsteth_probe"] = _valid_reth_fluid_wsteth_probe(
        variant="live_2rpc_ekubo_56eth_crossover_112eth_cliff"
    )
    w64_live_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w64-live",
        w64_live_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": w64_live_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_dual_deep_crossover_sweep_sha256": w64_live_report[
                "reth_dual_deep_crossover_sweep"
            ]["report_sha256"],
            "reth_tri_deep_curve_eval_sha256": w64_live_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_fluid_wsteth_probe_sha256": w64_live_report["reth_fluid_wsteth_probe"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w64_live_dir) as client:
        w64_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Alternate variants: same-block tight EIP-170 keep + offline standalone Fluid probe.
    w64_alt_report = _v2_report()
    w64_alt_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="same_block_tight_eip170_keep"
    )
    w64_alt_report["reth_fluid_wsteth_probe"] = _valid_reth_fluid_wsteth_probe(
        variant="offline_standalone_no_ekubo"
    )
    w64_alt_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w64-alt",
        w64_alt_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": w64_alt_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_fluid_wsteth_probe_sha256": w64_alt_report["reth_fluid_wsteth_probe"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w64_alt_dir) as client:
        w64_alt_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Bottleneck after-Fluid 3-tx verdict + Fluid immediate first-hop verdict.
    w64_imm_report = _v2_report()
    w64_imm_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="bottleneck_after_fluid_firsthop"
    )
    w64_imm_report["reth_fluid_wsteth_probe"] = _valid_reth_fluid_wsteth_probe(
        variant="live_2rpc_immediate_crossover"
    )
    w64_imm_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w64-imm",
        w64_imm_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": w64_imm_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_fluid_wsteth_probe_sha256": w64_imm_report["reth_fluid_wsteth_probe"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w64_imm_dir) as client:
        w64_imm_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy 43-key Wave 63 bundle (33rd & 34th present, 35th & 36th omitted).
    w64_legacy_report = _v2_report()
    w64_legacy_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="live_3rpc_wsteth_win"
    )
    w64_legacy_report["reth_dual_deep_crossover_sweep"] = _valid_reth_dual_deep_crossover_sweep(
        variant="live_16_to_56_eth_osaka_agreed"
    )
    w64_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w64-legacy43",
        w64_legacy_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": w64_legacy_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_dual_deep_crossover_sweep_sha256": w64_legacy_report[
                "reth_dual_deep_crossover_sweep"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w64_legacy_dir) as client:
        w64_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinels (`available: false`) for both 35th & 36th.
    w64_unavail_report = _v2_report()
    w64_unavail_report["reth_curve_venues_probe"] = _valid_reth_curve_venues_probe(
        variant="live_3rpc_wsteth_win"
    )
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w64_unavail_report["reth_tri_deep_curve_eval"] = dict(unavail_sentinel)
    w64_unavail_report["reth_fluid_wsteth_probe"] = dict(unavail_sentinel)
    w64_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w64-unavail",
        w64_unavail_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": w64_unavail_report["reth_curve_venues_probe"][
                "report_sha256"
            ],
            "reth_tri_deep_curve_eval_sha256": None,
            "reth_fluid_wsteth_probe_sha256": None,
        },
    )
    with _radar_client(tmp_path, w64_unavail_dir) as client:
        w64_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {parseJsonExact} from './core.js';
import {loadRadar} from './radar.js';

const {w64Live, w64Alt, w64Imm, w64Legacy, w64Unavail} = JSON.parse(
  readFileSync(0, 'utf8'),
);
const rethBurnPath = '/api/v1/radar/reth-burn';
const capacity = parseJsonExact(w64Live['/api/v1/radar/capacity']);
Date.now = () => capacity.observed_at_ms + 1000;

class Node {
  children = [];
  textContent = '';
  innerHTML = '';
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  text() { return this.textContent + this.innerHTML + this.children.map(n => n.text()).join(''); }
}
const nodes = new Map();
globalThis.document = {
  createElement: () => new Node(),
  createDocumentFragment: () => new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  },
};
const text = id => document.getElementById('radar-' + id).text();
const details = () => [
  'stats', 'capacity', 'reth-status', 'reth-stats', 'reth-detail', 'reth-gates',
  'catalyst-status', 'catalysts', 'portfolio', 'engines',
].map(text).join('\n');

let bundle = w64Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Live Wave 64 bundle renders both Tri-Deep Curve Eval & Fluid Pool #1 cards, details & badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Tri-Deep Curve 2nd-Leg Eval \(Gain \/ Winners \/ EIP-170 Verdict\)/);
assert.match(stats, /evaluate_curve_adapter_bytecode_budget/);
assert.match(stats, /EVALUATE CURVE ADAPTER BYTECODE/);
assert.match(stats, /curve_beats=6\/6/);
assert.match(stats, /EIP-170=2,429 B -> 1,229 B/);
assert.match(stats, /shared_1st_hop_slip=\+0\.004374 ETH/);
assert.match(stats, /drift=\+3/);

assert.match(stats, /Fluid DEX Pool #1 wstETH\/ETH Probe \(Depth \/ Crossover \/ Ekubo Cliff\)/);
assert.match(stats, /9,939\.80 wstETH/);
assert.match(stats, /crossover=56 ETH net \(56 ETH gross\)/);
assert.match(stats, /ekubo_cliff=\[112 ETH\]/);
assert.match(stats, /evaluate_fluid_first_hop_for_multi_exit_surges/);
assert.match(stats, /max_impact=\+0\.023 bps/);
assert.match(stats, /fee=1\.00 bps \(100 pips\)/);
assert.match(stats, /quotable=7\/7/);

assert.match(detail, /Tri-Deep Curve 2nd-Leg Eval \[shadow_only \/ non-direct-gate\]/);
assert.match(detail, /Fluid DEX Pool #1 wstETH\/ETH Probe \[shadow_only \/ non-direct-gate\]/);
assert.match(gates, /<span class="badge[^"]*">EVALUATE CURVE ADAPTER BYTECODE<\/span>/);
assert.match(gates, /<span class="badge[^"]*">CROSS-BLOCK DRIFT \+3<\/span>/);
assert.match(
  gates,
  /<span class="badge[^"]*">EVALUATE FLUID 1ST-HOP \(MULTI-EXIT SURGES\)<\/span>/,
);
assert.match(gates, /<span class="badge[^"]*">CROSSOVER 56 ETH<\/span>/);
assert.match(gates, /<span class="badge[^"]*">EKUBO CLIFF 112 ETH<\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 2. Alternate same-block tight EIP-170 keep + offline standalone Fluid probe render cleanly.
bundle = w64Alt;
await loadRadar();
assert.match(text('reth-stats'), /KEEP EKUBO\/UNIV4 2-TX ONLY/);
assert.match(text('reth-stats'), /EIP-170=800 B -> -400 B/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">SAME-BLOCK 26,761,117<\/span>/);
assert.match(text('reth-stats'), /KEEP EKUBO 1ST-HOP ONLY/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">NO CROSSOVER<\/span>/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">NO EKUBO CLIFF<\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 3. After-Fluid 3-tx verdict + Fluid immediate verdict badges render cleanly.
bundle = w64Imm;
await loadRadar();
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">CONSIDER CURVE 3-TX AFTER FLUID 1ST-HOP<\/span>/,
);
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">EVALUATE FLUID 1ST-HOP IMMEDIATELY<\/span>/,
);

// 4. Legacy 43-key bundle omitting 35th & 36th renders 33rd/34th cleanly without 35th/36th panels.
bundle = w64Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Curve 4-Pool Venues Probe/);
assert.match(text('reth-stats'), /Dual-Deep 2-Tx Crossover Sweep/);
assert.doesNotMatch(details(), /Tri-Deep Curve 2nd-Leg Eval/);
assert.doesNotMatch(details(), /Fluid DEX Pool #1 wstETH\/ETH Probe/);
assert.doesNotMatch(details(), /undefined/);

// 5. Explicit unavailable sentinels render graceful Not loaded empty state.
bundle = w64Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Tri-Deep Curve 2nd-Leg Eval: Not loaded/);
assert.match(text('reth-detail'), /Fluid DEX Pool #1 wstETH\/ETH Probe: Not loaded/);
assert.match(text('reth-gates'), /Tri-Deep Curve 2nd-Leg Eval.*Not loaded/);
assert.match(text('reth-gates'), /Fluid DEX Pool #1 wstETH\/ETH Probe.*Not loaded/);

// 6. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const tKey = 'reth_tri_deep_curve_eval';
const fKey = 'reth_fluid_wsteth_probe';
const badBundles = [
  mutateAllThree(w64Live, tKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w64Live, tKey, m => { m.status = 'ok'; }),
  mutateAllThree(w64Live, tKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w64Live, tKey, m => { m.release_permitted = true; }),
  mutateAllThree(w64Live, tKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w64Live, tKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w64Live, tKey, m => { m.shadow_only = false; }),
  mutateAllThree(w64Live, tKey, m => { m.observation_only = false; }),
  mutateAllThree(w64Live, tKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w64Live, tKey, m => { m.cl_probe_block_number = 26761117.5; }),
  mutateAllThree(w64Live, tKey, m => { m.same_block_all_three = true; }),
  mutateAllThree(w64Live, tKey, m => { m.block_drift_curve_vs_cl = 0; }),
  mutateAllThree(w64Live, tKey, m => { m.incumbent_win_count = 1; }),
  mutateAllThree(w64Live, tKey, m => { m.cells_any_curve_beats_incumbent = 0; }),
  mutateAllThree(w64Live, tKey, m => { m.projected_post_adapter_margin_bytes = 2430; }),
  mutateAllThree(w64Live, tKey, m => { m.projected_post_adapter_margin_bytes = -1; }),
  mutateAllThree(w64Live, tKey, m => { m.curve_adapter_contract_verdict = 'deploy_now'; }),
  mutateAllThree(w64Live, tKey, m => { m.extra_field = 1; }),
  mutateOne(w64Live, 'summary', tKey, m => { m.block_drift_curve_vs_cl = 3; m.total_cells = 7; }),
  mutateAllThree(w64Unavail, tKey, m => { m.total_cells = 6; }),

  mutateAllThree(w64Live, fKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w64Live, fKey, m => { m.status = 'ok'; }),
  mutateAllThree(w64Live, fKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w64Live, fKey, m => { m.release_permitted = true; }),
  mutateAllThree(w64Live, fKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w64Live, fKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w64Live, fKey, m => { m.shadow_only = false; }),
  mutateAllThree(w64Live, fKey, m => { m.observation_only = false; }),
  mutateAllThree(w64Live, fKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w64Live, fKey, m => { m.fee_pips = 100.5; }),
  mutateAllThree(w64Live, fKey, m => { m.el_requests_used = 3; }),
  mutateAllThree(w64Live, fKey, m => { m.pool_key = 'fluid_fake'; }),
  mutateAllThree(w64Live, fKey, m => { m.crossover_size_gross_eth = 112; }),
  mutateAllThree(w64Live, fKey, m => { m.ekubo_depth_cliff_sizes_eth = [28]; }),
  mutateAllThree(w64Live, fKey, m => { m.ekubo_baseline_available = false; }),
  mutateAllThree(w64Live, fKey, m => { m.eip170_executor_remaining_bytes = 2428; }),
  mutateAllThree(w64Live, fKey, m => { m.first_hop_adapter_verdict = 'deploy_now'; }),
  mutateAllThree(w64Live, fKey, m => { m.extra_field = 1; }),
  mutateOne(w64Live, 'summary', fKey, m => { m.fee_pips = 101; }),
  mutateAllThree(w64Unavail, fKey, m => { m.fee_pips = 100; }),
  {...w64Live, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w64Live;
  await loadRadar();
  assert.match(text('reth-gates'), /EVALUATE CURVE ADAPTER BYTECODE/);
  assert.match(text('reth-gates'), /CROSSOVER 56 ETH/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Tri-Deep Curve 2nd-Leg Eval/);
  assert.doesNotMatch(details(), /Fluid DEX Pool #1 wstETH\/ETH Probe/);
  assert.doesNotMatch(details(), /EVALUATE CURVE ADAPTER BYTECODE/);
  assert.doesNotMatch(details(), /CROSSOVER 56 ETH/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w64Live": w64_live_bundle,
                "w64Alt": w64_alt_bundle,
                "w64Imm": w64_imm_bundle,
                "w64Legacy": w64_legacy_bundle,
                "w64Unavail": w64_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave65_37th_38th_disjoint_and_3tx_pbs_pure_dom_e2e_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 65: 37th & 38th render pure-DOM cards/badges with 0 innerHTML & fail-closed wipe."""
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    node = shutil.which("node")
    assert node is not None, "node is required for console DOM E2E verification"
    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full live Wave 65 bundle (35th + 36th + 37th live same-block + 38th 5-pool RW PBS).
    w65_live_report = _v2_report()
    w65_live_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="cross_block_drift_plus3_eval_bytecode"
    )
    w65_live_report["reth_fluid_wsteth_probe"] = _valid_reth_fluid_wsteth_probe(
        variant="live_2rpc_ekubo_56eth_crossover_112eth_cliff"
    )
    w65_live_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="live_same_block_companion_verdict"
    )
    w65_live_report["reth_tri_deep_3tx_shadow_bundle"] = _valid_reth_tri_deep_3tx_shadow_bundle(
        variant="fluid_disjoint_reverse_waterfall"
    )
    w65_live_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w65-live",
        w65_live_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": w65_live_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_fluid_wsteth_probe_sha256": w65_live_report["reth_fluid_wsteth_probe"][
                "report_sha256"
            ],
            "reth_tri_deep_fluid_disjoint_sha256": w65_live_report["reth_tri_deep_fluid_disjoint"][
                "report_sha256"
            ],
            "reth_tri_deep_3tx_shadow_bundle_sha256": w65_live_report[
                "reth_tri_deep_3tx_shadow_bundle"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w65_live_dir) as client:
        w65_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Alternate: offline cross-block monolithic expanded + 4-pool shared Ekubo 2-builder PBS.
    w65_alt_report = _v2_report()
    w65_alt_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="offline_cross_block_monolithic_expanded"
    )
    w65_alt_report["reth_tri_deep_3tx_shadow_bundle"] = _valid_reth_tri_deep_3tx_shadow_bundle(
        variant="shared_ekubo_reverse_waterfall"
    )
    w65_alt_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w65-alt",
        w65_alt_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": w65_alt_report["reth_tri_deep_fluid_disjoint"][
                "report_sha256"
            ],
            "reth_tri_deep_3tx_shadow_bundle_sha256": w65_alt_report[
                "reth_tri_deep_3tx_shadow_bundle"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w65_alt_dir) as client:
        w65_alt_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Keep 2-tx only + proportional fluid disjoint coverage.
    w65_keep_report = _v2_report()
    w65_keep_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="offline_keep_2tx_only"
    )
    w65_keep_report["reth_tri_deep_3tx_shadow_bundle"] = _valid_reth_tri_deep_3tx_shadow_bundle(
        variant="fluid_disjoint_proportional"
    )
    w65_keep_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w65-keep",
        w65_keep_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": w65_keep_report["reth_tri_deep_fluid_disjoint"][
                "report_sha256"
            ],
            "reth_tri_deep_3tx_shadow_bundle_sha256": w65_keep_report[
                "reth_tri_deep_3tx_shadow_bundle"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w65_keep_dir) as client:
        w65_keep_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Legacy 45-key Wave 64 bundle (35th & 36th present, 37th & 38th omitted).
    w65_legacy_report = _v2_report()
    w65_legacy_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="cross_block_drift_plus3_eval_bytecode"
    )
    w65_legacy_report["reth_fluid_wsteth_probe"] = _valid_reth_fluid_wsteth_probe(
        variant="live_2rpc_ekubo_56eth_crossover_112eth_cliff"
    )
    w65_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w65-legacy45",
        w65_legacy_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": w65_legacy_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_fluid_wsteth_probe_sha256": w65_legacy_report["reth_fluid_wsteth_probe"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w65_legacy_dir) as client:
        w65_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Explicit unavailable sentinels (`available: false`) for both 37th & 38th.
    w65_unavail_report = _v2_report()
    w65_unavail_report["reth_tri_deep_curve_eval"] = _valid_reth_tri_deep_curve_eval(
        variant="cross_block_drift_plus3_eval_bytecode"
    )
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w65_unavail_report["reth_tri_deep_fluid_disjoint"] = dict(unavail_sentinel)
    w65_unavail_report["reth_tri_deep_3tx_shadow_bundle"] = dict(unavail_sentinel)
    w65_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w65-unavail",
        w65_unavail_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": w65_unavail_report["reth_tri_deep_curve_eval"][
                "report_sha256"
            ],
            "reth_tri_deep_fluid_disjoint_sha256": None,
            "reth_tri_deep_3tx_shadow_bundle_sha256": None,
        },
    )
    with _radar_client(tmp_path, w65_unavail_dir) as client:
        w65_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {parseJsonExact} from './core.js';

const {w65Live, w65Alt, w65Keep, w65Legacy, w65Unavail} = JSON.parse(fs.readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';

class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.className = '';
  }
  appendChild(child) {
    this.children.push(...(child.tag === '#fragment' ? child.children : [child]));
    return child;
  }
  append(...items) {
    for (const item of items) this.appendChild(item);
  }
  replaceChildren(...items) {
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.append(...items);
  }
  renderText() {
    if (this.children.length) return this.children.map(c => c.renderText()).join('\\n');
    return this.textContent || this.innerHTML;
  }
}

const ids = [
  'radar-status',
  'radar-stats',
  'radar-capacity',
  'radar-reth-status',
  'radar-reth-stats',
  'radar-reth-detail',
  'radar-reth-gates',
  'radar-catalyst-status',
  'radar-catalysts',
  'radar-portfolio',
  'radar-engines',
];
const elements = Object.fromEntries(ids.map(id => [id, new FakeNode(id)]));
globalThis.document = {
  getElementById: id => elements[id],
  createElement: tag => new FakeNode(tag),
  createDocumentFragment: () => new FakeNode('#fragment'),
};

const {loadRadar} = await import('./radar.js');
const text = name => elements[`radar-${name}`].renderText();
const details = () =>
  ['stats', 'capacity', 'reth-stats', 'reth-detail', 'reth-gates', 'portfolio', 'engines']
    .map(text)
    .join('\\n');

let bundle = w65Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Live Wave 65 bundle renders 37th & 38th pure-DOM cards, details & badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(
  stats,
  /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval \\(5-Pool \\/ D vs C \\/ EIP-170 Verdict\\)/,
);
assert.match(stats, /5-pool disjoint=true \\(5 unique, 0 shared\\)/);
assert.match(stats, /evaluate_companion_tx3_fluid_curve_executor/);
assert.match(stats, /EVALUATE COMPANION-TX3 FLUID\\+CURVE/);
assert.match(stats, /Monolithic margin=329 B · Companion-Tx3 margin=18,076 B/);
assert.match(stats, /same_block_all_four=true \\(blk 26,762,000, drift=0\\)/);
assert.match(stats, /reqs=14 \\(live_same_block\\)/);

assert.match(
  stats,
  /3-Tx Non-Splitting PBS Shadow Bundle Spec \\(5-Pool Disjoint \\/ Builders \\/ Conservation\\)/,
);
assert.match(stats, /tri_deep_fluid_disjoint_3tx \\(5-POOL FLUID DISJOINT 3-TX\\)/);
assert.match(
  stats,
  /tx=3 · builders=4\\/4 · pools=5 unique \\/ 0 overlap \\(disjoint=true, collisions=0/,
);
assert.match(stats, /reverse_waterfall_final_tx \\(REVERSE-WATERFALL FINAL-TX3\\)/);
assert.match(stats, /unsigned_only=true · raw_signed=false · broadcast=false · 0 RPC · USD 0/);

assert.match(
  detail,
  /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval \\[shadow_only \\/ non-direct-gate\\]/,
);
assert.match(
  detail,
  /3-Tx Non-Splitting PBS Shadow Bundle Spec \\[shadow_only \\/ non-direct-gate\\]/,
);
assert.match(gates, /<span class="badge[^"]*">EVALUATE COMPANION-TX3 FLUID\\+CURVE<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">5-POOL DISJOINT \\(0 SHARED\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">SAME-BLOCK 4\\/4 \\(26,762,000\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">5-POOL FLUID DISJOINT 3-TX<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">REVERSE-WATERFALL FINAL-TX3<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">BUILDERS 4\\/4<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">UNSIGNED \\/ 0 RPC \\/ USD 0<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 2. Alternate: offline cross-block monolithic expanded + 4-pool shared Ekubo 2-builder PBS.
bundle = w65Alt;
await loadRadar();
assert.match(text('reth-stats'), /EVALUATE MONOLITHIC \\(MARGIN EXPANDED\\)/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">MAX BLOCK DRIFT \\+/);
assert.match(text('reth-stats'), /4-POOL SHARED EKUBO 3-TX/);
assert.match(text('reth-stats'), /builders=2\\/4 · pools=4 unique \\/ 1 overlap/);
assert.match(text('reth-stats'), /fluid_gain_vs_shared=n\\/a \\(shared_ekubo\\)/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">BUILDERS 2\\/4<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 3. Keep 2-tx only + proportional policy render cleanly.
bundle = w65Keep;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">KEEP DUAL-DEEP 2-TX ONLY<\\/span>/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">PROPORTIONAL NET-PROFIT<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 4. Legacy 45-key bundle omitting 37th & 38th renders 35th/36th cleanly without 37th/38th panels.
bundle = w65Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Tri-Deep Curve 2nd-Leg Eval/);
assert.match(text('reth-stats'), /Fluid DEX Pool #1 wstETH\\/ETH Probe/);
assert.doesNotMatch(details(), /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval/);
assert.doesNotMatch(details(), /3-Tx Non-Splitting PBS Shadow Bundle Spec/);
assert.doesNotMatch(details(), /undefined/);

// 5. Explicit unavailable sentinels render graceful Not loaded empty state.
bundle = w65Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval: Not loaded/);
assert.match(text('reth-detail'), /3-Tx Non-Splitting PBS Shadow Bundle Spec: Not loaded/);
assert.match(
  text('reth-gates'),
  /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval\\n<span class="badge[^"]*">Not loaded<\\/span>/,
);
assert.match(
  text('reth-gates'),
  /3-Tx Non-Splitting PBS Shadow Bundle Spec\\n<span class="badge[^"]*">Not loaded<\\/span>/,
);

// 6. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const dKey = 'reth_tri_deep_fluid_disjoint';
const bKey = 'reth_tri_deep_3tx_shadow_bundle';
const badBundles = [
  mutateAllThree(w65Live, dKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w65Live, dKey, m => { m.status = 'ok'; }),
  mutateAllThree(w65Live, dKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w65Live, dKey, m => { m.release_permitted = true; }),
  mutateAllThree(w65Live, dKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w65Live, dKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w65Live, dKey, m => { m.shadow_only = false; }),
  mutateAllThree(w65Live, dKey, m => { m.observation_only = false; }),
  mutateAllThree(w65Live, dKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w65Live, dKey, m => { m.cl_probe_block_number = 26762000.5; }),
  mutateAllThree(w65Live, dKey, m => { m.rpc_requests_used = 0; }),
  mutateAllThree(w65Live, dKey, m => { m.same_block_all_four = false; m.max_block_drift = 1; }),
  mutateAllThree(w65Live, dKey, m => { m.candidate_d_shared_pool_count = 1; }),
  mutateAllThree(w65Live, dKey, m => { m.candidate_d_unique_pool_count = 4; }),
  mutateAllThree(w65Live, dKey, m => { m.candidate_d_disjoint_pools_verified = false; }),
  mutateAllThree(w65Live, dKey, m => { m.incumbent_win_count += 1; }),
  mutateAllThree(w65Live, dKey, m => { m.max_candidate_d_gain_vs_candidate_c_wei = '0'; }),
  mutateAllThree(w65Live, dKey, m => { m.companion_post_margin_bytes = -1; }),
  mutateAllThree(w65Live, dKey, m => { m.eip170_architecture_verdict = 'deploy_now'; }),
  mutateAllThree(w65Live, dKey, m => { m.extra_field = 1; }),
  mutateOne(w65Live, 'summary', dKey, m => { m.rpc_requests_used = 15; }),
  mutateAllThree(w65Unavail, dKey, m => { m.total_cells = 6; }),

  mutateAllThree(w65Live, bKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w65Live, bKey, m => { m.status = 'ok'; }),
  mutateAllThree(w65Live, bKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w65Live, bKey, m => { m.release_permitted = true; }),
  mutateAllThree(w65Live, bKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w65Live, bKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w65Live, bKey, m => { m.shadow_only = false; }),
  mutateAllThree(w65Live, bKey, m => { m.observation_only = false; }),
  mutateAllThree(w65Live, bKey, m => { m.unsigned_only = false; }),
  mutateAllThree(w65Live, bKey, m => { m.raw_signed_tx_present = true; }),
  mutateAllThree(w65Live, bKey, m => { m.broadcast_attempted = true; }),
  mutateAllThree(w65Live, bKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w65Live, bKey, m => { m.total_gas_used = 968455.5; }),
  mutateAllThree(w65Live, bKey, m => { m.tx_count = 2; }),
  mutateAllThree(w65Live, bKey, m => { m.builder_count = 5; }),
  mutateAllThree(w65Live, bKey, m => { m.self_bid_collisions_admitted = 1; }),
  mutateAllThree(w65Live, bKey, m => { m.sequential_depletion_accounted = false; }),
  mutateAllThree(w65Live, bKey, m => { m.pool_overlap_count = 1; }),
  mutateAllThree(w65Live, bKey, m => { m.fluid_disjoint_net_gain_vs_shared_wei = null; }),
  mutateAllThree(w65Live, bKey, m => {
    m.total_policy_bribe_wei = (BigInt(m.total_policy_bribe_wei) + 1n).toString();
  }),
  mutateAllThree(w65Live, bKey, m => {
    m.final_tx3_bribe_share_bps = 100;
    m.bribe_concentration_lift_bps = 200;
  }),
  mutateAllThree(w65Live, bKey, m => { m.extra_field = 1; }),
  mutateOne(w65Live, 'summary', bKey, m => { m.builder_count = 3; }),
  mutateAllThree(w65Unavail, bKey, m => { m.tx_count = 3; }),
  {...w65Live, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w65Live;
  await loadRadar();
  assert.match(text('reth-gates'), /EVALUATE COMPANION-TX3 FLUID\\+CURVE/);
  assert.match(text('reth-gates'), /5-POOL FLUID DISJOINT 3-TX/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval/);
  assert.doesNotMatch(details(), /3-Tx Non-Splitting PBS Shadow Bundle Spec/);
  assert.doesNotMatch(details(), /EVALUATE COMPANION-TX3 FLUID\\+CURVE/);
  assert.doesNotMatch(details(), /5-POOL FLUID DISJOINT 3-TX/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w65Live": w65_live_bundle,
                "w65Alt": w65_alt_bundle,
                "w65Keep": w65_keep_bundle,
                "w65Legacy": w65_legacy_bundle,
                "w65Unavail": w65_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave66_39th_tri_deep_fluid_monitor_pure_dom_e2e_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 66: 39th monitor renders pure-DOM cards/badges with 0 innerHTML & fail-closed wipe."""
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    node = shutil.which("node")
    assert node is not None, "node is required for console DOM E2E verification"
    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 66 live 3-block monolithic-first bundle (37th + 38th + 39th).
    w66_live_report = _v2_report()
    w66_live_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="live_same_block_companion_verdict"
    )
    w66_live_report["reth_tri_deep_3tx_shadow_bundle"] = _valid_reth_tri_deep_3tx_shadow_bundle(
        variant="fluid_disjoint_reverse_waterfall"
    )
    w66_live_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="live_3block_monolithic_first"
    )
    w66_live_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-live",
        w66_live_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": w66_live_report["reth_tri_deep_fluid_disjoint"][
                "report_sha256"
            ],
            "reth_tri_deep_3tx_shadow_bundle_sha256": w66_live_report[
                "reth_tri_deep_3tx_shadow_bundle"
            ]["report_sha256"],
            "reth_tri_deep_fluid_monitor_sha256": w66_live_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w66_live_dir) as client:
        w66_live_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Mixed 4-block companion-tx3 bundle (with 1 cross-block drift sample).
    w66_mixed_report = _v2_report()
    w66_mixed_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="mixed_4block_companion_tx3"
    )
    w66_mixed_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-mixed",
        w66_mixed_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w66_mixed_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w66_mixed_dir) as client:
        w66_mixed_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Offline 3-block hold-incumbent bundle.
    w66_hold_report = _v2_report()
    w66_hold_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="offline_3block_hold_incumbent"
    )
    w66_hold_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-hold",
        w66_hold_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w66_hold_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w66_hold_dir) as client:
        w66_hold_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. Offline insufficient-samples bundle.
    w66_insuff_report = _v2_report()
    w66_insuff_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="offline_2block_insufficient"
    )
    w66_insuff_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-insuff",
        w66_insuff_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w66_insuff_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w66_insuff_dir) as client:
        w66_insuff_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Legacy 47-key Wave 65 bundle (37th & 38th present, 39th omitted).
    w66_legacy_report = _v2_report()
    w66_legacy_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="live_same_block_companion_verdict"
    )
    w66_legacy_report["reth_tri_deep_3tx_shadow_bundle"] = _valid_reth_tri_deep_3tx_shadow_bundle(
        variant="fluid_disjoint_reverse_waterfall"
    )
    w66_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-legacy47",
        w66_legacy_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": w66_legacy_report[
                "reth_tri_deep_fluid_disjoint"
            ]["report_sha256"],
            "reth_tri_deep_3tx_shadow_bundle_sha256": w66_legacy_report[
                "reth_tri_deep_3tx_shadow_bundle"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w66_legacy_dir) as client:
        w66_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 6. Explicit unavailable sentinel (`available: false`) for 39th.
    w66_unavail_report = _v2_report()
    w66_unavail_report["reth_tri_deep_fluid_disjoint"] = _valid_reth_tri_deep_fluid_disjoint(
        variant="live_same_block_companion_verdict"
    )
    w66_unavail_report["reth_tri_deep_fluid_monitor"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w66_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w66-unavail",
        w66_unavail_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": w66_unavail_report[
                "reth_tri_deep_fluid_disjoint"
            ]["report_sha256"],
            "reth_tri_deep_fluid_monitor_sha256": None,
        },
    )
    with _radar_client(tmp_path, w66_unavail_dir) as client:
        w66_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {parseJsonExact} from './core.js';

const {w66Live, w66Mixed, w66Hold, w66Insuff, w66Legacy, w66Unavail} = JSON.parse(
  fs.readFileSync(0, 'utf8'),
);
const rethBurnPath = '/api/v1/radar/reth-burn';

class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.className = '';
  }
  appendChild(child) {
    this.children.push(...(child.tag === '#fragment' ? child.children : [child]));
    return child;
  }
  append(...items) {
    for (const item of items) this.appendChild(item);
  }
  replaceChildren(...items) {
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.append(...items);
  }
  renderText() {
    if (this.children.length) return this.children.map(c => c.renderText()).join('\\n');
    return this.textContent || this.innerHTML;
  }
}

const ids = [
  'radar-status',
  'radar-stats',
  'radar-capacity',
  'radar-reth-status',
  'radar-reth-stats',
  'radar-reth-detail',
  'radar-reth-gates',
  'radar-catalyst-status',
  'radar-catalysts',
  'radar-portfolio',
  'radar-engines',
];
const elements = Object.fromEntries(ids.map(id => [id, new FakeNode(id)]));
globalThis.document = {
  getElementById: id => elements[id],
  createElement: tag => new FakeNode(tag),
  createDocumentFragment: () => new FakeNode('#fragment'),
};

const {loadRadar} = await import('./radar.js');
const text = name => elements[`radar-${name}`].renderText();
const details = () =>
  ['stats', 'capacity', 'reth-stats', 'reth-detail', 'reth-gates', 'portfolio', 'engines']
    .map(text)
    .join('\\n');

let bundle = w66Live;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Live 3-block monolithic-first bundle renders pure-DOM cards, details & badges.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(
  stats,
  /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor \\(Span \\/ Cohort \\/ EIP-170 Regime\\)/,
);
assert.match(stats, /blocks=26,762,000\\.\\.26,762,020 \\(span=20\\)/);
assert.match(stats, /same_block=3\\/3 \\(all_same_block=true, drift=0\\)/);
assert.match(
  stats,
  /prioritize_monolithic_curve_only_first \\(PRIORITIZE MONOLITHIC CURVE-ONLY FIRST\\)/,
);
assert.match(stats, /mono=3\\/3 \\(100\\.00%\\) · companion_tx3=0\\/3 \\(0\\.00%\\)/);
assert.match(
  stats,
  /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor \\(Median Depths & Cand C \\/ D Gains\\)/,
);
assert.match(stats, /med_ekubo=.* wstETH · med_fluid=.* wstETH · med_curve=.* rETH/);
assert.match(
  stats,
  /med_C=.* ETH · med_D=.* ETH · med_D_vs_C=.* ETH · reqs=43 \\(live_multi_block\\)/,
);

assert.match(
  detail,
  /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor \\[shadow_only \\/ non-direct-gate\\]/,
);
assert.match(
  gates,
  /<span class="badge[^"]*">PRIORITIZE MONOLITHIC CURVE-ONLY FIRST<\\/span>/,
);
assert.match(
  gates,
  /<span class="badge[^"]*">SPAN 26,762,000\\.\\.26,762,020 \\(3\\/3 SAME-BLOCK\\)<\\/span>/,
);
assert.match(gates, /<span class="badge[^"]*">MONO 100\\.00% \\/ COMP 0\\.00%<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">ALL SAME-BLOCK 4\\/4 \\(DRIFT 0\\)<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 2. Mixed 4-block companion-tx3 bundle renders companion badge + cross-block drift badge.
bundle = w66Mixed;
await loadRadar();
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">PRIORITIZE COMPANION-TX3 FLUID\\+CURVE<\\/span>/,
);
assert.match(text('reth-gates'), /<span class="badge[^"]*">CROSS-BLOCK 1 \\(DRIFT \\+/);
assert.match(text('reth-stats'), /same_block=3\\/4 \\(cross_block=1/);
assert.match(text('reth-stats'), /mixed_offline_and_live/);
assert.doesNotMatch(details(), /undefined/);

// 3. Offline 3-block hold-incumbent bundle renders hold badge with 0 RPCs.
bundle = w66Hold;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">HOLD DUAL-DEEP 2-TX INCUMBENT<\\/span>/);
assert.match(text('reth-stats'), /reqs=0 \\(offline_eval_reports\\)/);
assert.doesNotMatch(details(), /undefined/);

// 4. Offline insufficient-samples bundle renders insufficient badge cleanly.
bundle = w66Insuff;
await loadRadar();
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">INSUFFICIENT SAMPLES \\(CONTINUE SHADOW\\)<\\/span>/,
);
assert.doesNotMatch(details(), /undefined/);

// 5. Legacy 47-key bundle omitting 39th renders 37th & 38th cleanly without 39th panel.
bundle = w66Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Tri-Deep 4-Strategy Fluid\\+Curve Disjoint Eval/);
assert.match(text('reth-stats'), /3-Tx Non-Splitting PBS Shadow Bundle Spec/);
assert.doesNotMatch(details(), /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor/);
assert.doesNotMatch(details(), /undefined/);

// 6. Explicit unavailable sentinel renders clean Not loaded empty state.
bundle = w66Unavail;
await loadRadar();
assert.match(
  text('reth-detail'),
  /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor: Not loaded/,
);
assert.match(
  text('reth-gates'),
  new RegExp(
    'Multi-Block Rolling 4-Protocol Fluid\\\\+Curve Monitor\\n' +
      '<span class="badge[^"]*">Not loaded<\\/span>',
  ),
);
assert.doesNotMatch(details(), /undefined/);

// 7. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const mKey = 'reth_tri_deep_fluid_monitor';
const badBundles = [
  mutateAllThree(w66Live, mKey, m => { m.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w66Live, mKey, m => { m.status = 'ok'; }),
  mutateAllThree(w66Live, mKey, m => { m.execution_eligible = true; }),
  mutateAllThree(w66Live, mKey, m => { m.release_permitted = true; }),
  mutateAllThree(w66Live, mKey, m => { m.promotion_evaluated = true; }),
  mutateAllThree(w66Live, mKey, m => { m.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w66Live, mKey, m => { m.shadow_only = false; }),
  mutateAllThree(w66Live, mKey, m => { m.observation_only = false; }),
  mutateAllThree(w66Live, mKey, m => { m.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w66Live, mKey, m => { m.block_span = 20.5; }),
  mutateAllThree(w66Live, mKey, m => { m.total_monitor_rpc_requests_used = 0; }),
  mutateAllThree(w66Live, mKey, m => { m.same_block_sample_count = 2; }),
  mutateAllThree(w66Live, mKey, m => { m.block_span = 19; }),
  mutateAllThree(w66Live, mKey, m => { m.all_same_block_all_four = false; }),
  mutateAllThree(w66Live, mKey, m => {
    m.companion_tx3_same_block_count = 1;
    m.companion_tx3_same_block_rate_bps = 3333;
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.monolithic_curve_only_same_block_rate_bps = 9999;
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.rolling_architecture_recommendation = 'hold_dual_deep_2tx_incumbent';
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.rolling_architecture_recommendation = 'prioritize_companion_tx3_fluid_curve_executor';
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.rolling_architecture_recommendation = 'deploy_now';
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.ekubo_capacity_median_wsteth_wei = '-1';
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.ekubo_capacity_median_wsteth_wei = (1n << 256n).toString();
  }),
  mutateAllThree(w66Live, mKey, m => {
    m.samples_candidate_d_beats_c_count = 0;
    m.samples_candidate_d_beats_c_rate_bps = 0;
    m.candidate_d_vs_c_gain_median_wei = '1';
  }),
  mutateAllThree(w66Live, mKey, m => { m.extra_field = 1; }),
  mutateOne(w66Live, 'summary', mKey, m => { m.total_monitor_rpc_requests_used = 44; }),
  mutateAllThree(w66Unavail, mKey, m => { m.sample_count = 3; }),
  {...w66Live, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w66Live;
  await loadRadar();
  assert.match(text('reth-gates'), /PRIORITIZE MONOLITHIC CURVE-ONLY FIRST/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor/);
  assert.doesNotMatch(details(), /PRIORITIZE MONOLITHIC CURVE-ONLY FIRST/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w66Live": w66_live_bundle,
                "w66Mixed": w66_mixed_bundle,
                "w66Hold": w66_hold_bundle,
                "w66Insuff": w66_insuff_bundle,
                "w66Legacy": w66_legacy_bundle,
                "w66Unavail": w66_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_wave67_40th_and_41st_50key_finale_pure_dom_e2e_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Wave 67: 40th & 41st render pure-DOM cards/badges with 0 innerHTML & fail-closed wipe."""
    sources = dashboard_sources()
    assert "innerHTML" not in sources["radar.js"]

    node = shutil.which("node")
    assert node is not None, "node is required for console DOM E2E verification"
    radar_js_path = Path(__file__).parents[2] / "src/oasis_agent/server/static/radar.js"
    syntax = subprocess.run(
        [node, "--check", str(radar_js_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 1. Full Wave 67 bundle (39th + 40th headroom/0-wei + 41st ready monolithic prototype).
    w67_full_report = _v2_report()
    w67_full_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="live_3block_monolithic_first"
    )
    w67_full_report["reth_curve_osaka_gas_drill"] = _valid_reth_curve_osaka_gas_drill(
        variant="live_osaka_headroom_with_probe"
    )
    w67_full_report["reth_curve_adapter_eip170_audit"] = _valid_reth_curve_adapter_eip170_audit(
        variant="ready_monolithic_with_monitor"
    )
    w67_full_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-full",
        w67_full_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w67_full_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
            "reth_curve_osaka_gas_drill_sha256": w67_full_report["reth_curve_osaka_gas_drill"][
                "report_sha256"
            ],
            "reth_curve_adapter_eip170_audit_sha256": w67_full_report[
                "reth_curve_adapter_eip170_audit"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w67_full_dir) as client:
        w67_full_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 2. Exact 470k drill (no probe) + Hold (monitor absent) audit bundle.
    w67_exact_hold_report = _v2_report()
    w67_exact_hold_report["reth_curve_osaka_gas_drill"] = _valid_reth_curve_osaka_gas_drill(
        variant="offline_exact_470k_no_probe"
    )
    w67_exact_hold_report["reth_curve_adapter_eip170_audit"] = (
        _valid_reth_curve_adapter_eip170_audit(variant="hold_monitor_absent")
    )
    w67_exact_hold_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-exact-hold",
        w67_exact_hold_report,
        manifest_overrides={
            "reth_curve_osaka_gas_drill_sha256": w67_exact_hold_report[
                "reth_curve_osaka_gas_drill"
            ]["report_sha256"],
            "reth_curve_adapter_eip170_audit_sha256": w67_exact_hold_report[
                "reth_curve_adapter_eip170_audit"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w67_exact_hold_dir) as client:
        w67_exact_hold_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 3. Raise >470k partial drift drill + Defer companion-tx3 audit bundle.
    w67_raise_defer_report = _v2_report()
    w67_raise_defer_report["reth_curve_osaka_gas_drill"] = _valid_reth_curve_osaka_gas_drill(
        variant="offline_raise_above_470k_partial_drift"
    )
    w67_raise_defer_report["reth_curve_adapter_eip170_audit"] = (
        _valid_reth_curve_adapter_eip170_audit(variant="defer_companion_tx3_monitor")
    )
    w67_raise_defer_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-raise-defer",
        w67_raise_defer_report,
        manifest_overrides={
            "reth_curve_osaka_gas_drill_sha256": w67_raise_defer_report[
                "reth_curve_osaka_gas_drill"
            ]["report_sha256"],
            "reth_curve_adapter_eip170_audit_sha256": w67_raise_defer_report[
                "reth_curve_adapter_eip170_audit"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w67_raise_defer_dir) as client:
        w67_raise_defer_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 4. EIP-170 floor-breached audit bundle.
    w67_breached_report = _v2_report()
    w67_breached_report["reth_curve_adapter_eip170_audit"] = _valid_reth_curve_adapter_eip170_audit(
        variant="defer_eip170_margin_breached"
    )
    w67_breached_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-breached",
        w67_breached_report,
        manifest_overrides={
            "reth_curve_adapter_eip170_audit_sha256": w67_breached_report[
                "reth_curve_adapter_eip170_audit"
            ]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, w67_breached_dir) as client:
        w67_breached_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 5. Legacy 48-key Wave 66 bundle (39th present, 40th & 41st omitted).
    w67_legacy_report = _v2_report()
    w67_legacy_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="live_3block_monolithic_first"
    )
    w67_legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-legacy48",
        w67_legacy_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w67_legacy_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
        },
    )
    with _radar_client(tmp_path, w67_legacy_dir) as client:
        w67_legacy_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    # 6. Explicit unavailable sentinels (`available: false`) for both 40th & 41st.
    w67_unavail_report = _v2_report()
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    w67_unavail_report["reth_tri_deep_fluid_monitor"] = _valid_reth_tri_deep_fluid_monitor(
        variant="live_3block_monolithic_first"
    )
    w67_unavail_report["reth_curve_osaka_gas_drill"] = dict(unavail_sentinel)
    w67_unavail_report["reth_curve_adapter_eip170_audit"] = dict(unavail_sentinel)
    w67_unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-ui-w67-unavail",
        w67_unavail_report,
        manifest_overrides={
            "reth_tri_deep_fluid_monitor_sha256": w67_unavail_report["reth_tri_deep_fluid_monitor"][
                "report_sha256"
            ],
            "reth_curve_osaka_gas_drill_sha256": None,
            "reth_curve_adapter_eip170_audit_sha256": None,
        },
    )
    with _radar_client(tmp_path, w67_unavail_dir) as client:
        w67_unavail_bundle = {path: client.get(path).text for path in RADAR_ROUTES}

    program = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {parseJsonExact} from './core.js';

const {
  w67Full,
  w67ExactHold,
  w67RaiseDefer,
  w67Breached,
  w67Legacy,
  w67Unavail,
} = JSON.parse(fs.readFileSync(0, 'utf8'));
const rethBurnPath = '/api/v1/radar/reth-burn';

class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.className = '';
  }
  appendChild(child) {
    this.children.push(...(child.tag === '#fragment' ? child.children : [child]));
    return child;
  }
  append(...items) {
    for (const item of items) this.appendChild(item);
  }
  replaceChildren(...items) {
    this.children = [];
    this.textContent = '';
    this.innerHTML = '';
    this.append(...items);
  }
  renderText() {
    if (this.children.length) return this.children.map(c => c.renderText()).join('\\n');
    return this.textContent || this.innerHTML;
  }
}

const ids = [
  'radar-status',
  'radar-stats',
  'radar-capacity',
  'radar-reth-status',
  'radar-reth-stats',
  'radar-reth-detail',
  'radar-reth-gates',
  'radar-catalyst-status',
  'radar-catalysts',
  'radar-portfolio',
  'radar-engines',
];
const elements = Object.fromEntries(ids.map(id => [id, new FakeNode(id)]));
globalThis.document = {
  getElementById: id => elements[id],
  createElement: tag => new FakeNode(tag),
  createDocumentFragment: () => new FakeNode('#fragment'),
};

const {loadRadar} = await import('./radar.js');
const text = name => elements[`radar-${name}`].renderText();
const details = () =>
  ['stats', 'capacity', 'reth-stats', 'reth-detail', 'reth-gates', 'portfolio', 'engines']
    .map(text)
    .join('\\n');

let bundle = w67Full;
globalThis.fetch = async path => {
  const payload = bundle[path];
  if (payload === 503) {
    return new Response(
      JSON.stringify({detail: 'opportunity radar bundle unavailable or corrupt'}),
      {status: 503, headers: {'Content-Type': 'application/json'}},
    );
  }
  return new Response(payload, {status: 200, headers: {'Content-Type': 'application/json'}});
};

const mutateAllThree = (src, key, fn) => {
  const out = {...src};
  for (const routeName of ['summary', 'engines', 'reth-burn']) {
    const path = '/api/v1/radar/' + routeName;
    const parsed = parseJsonExact(out[path]);
    const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
    fn(target);
    out[path] = JSON.stringify(parsed);
  }
  return out;
};

const mutateOne = (src, routeName, key, fn) => {
  const path = '/api/v1/radar/' + routeName;
  const parsed = parseJsonExact(src[path]);
  const target = routeName === 'engines' ? parsed.engines[key] : parsed[key];
  fn(target);
  return {...src, [path]: JSON.stringify(parsed)};
};

// 1. Full 50-key-era bundle renders cards, details & badges for BOTH 40th and 41st.
await loadRadar();
const stats = text('reth-stats');
const detail = text('reth-detail');
const gates = text('reth-gates');

assert.match(stats, /Curve CryptoSwap \\+ rETH\\.burn Osaka Gas & 0-Wei Parity Drill/);
assert.match(stats, /fork=26,762,000 \\(osaka, live_osaka_fork\\)/);
assert.match(stats, /executed=6\\/6 \\(all=true\\)/);
assert.match(stats, /0wei_parity=true/);
assert.match(stats, /vs 470,000 -> rec=410,000 \\(-60,000\\)/);
assert.match(stats, /conservative_470k_has_headroom \\(470K HAS HEADROOM\\)/);

assert.match(stats, /Pre-Contract Curve Adapter EIP-170 Bytecode Audit/);
assert.match(stats, /runtime=22,147\\/24,576 B \\(rem=\\+2,429 B\\)/);
assert.match(
  stats,
  /budget=\\+1,200 B -> proj=23,347 B \\(proj_rem=\\+1,229 B vs floor=1,024 B, fits=true\\)/,
);
assert.match(stats, /codec=0xbb890557 \\(146 B, saved=210 B vs ABI, non_colliding=true\\)/);
assert.match(stats, /ready_for_isolated_anvil_prototype \\(READY FOR ISOLATED ANVIL PROTOTYPE\\)/);
assert.match(stats, /contract_modified=false/);

assert.match(
  detail,
  /Curve CryptoSwap \\+ rETH\\.burn Osaka Gas Drill \\[shadow_only \\/ non-direct-gate\\]/,
);
assert.match(
  detail,
  /Pre-Contract Curve Adapter EIP-170 Audit \\[shadow_only \\/ non-direct-gate\\]/,
);

assert.match(gates, /<span class="badge[^"]*">470K HAS HEADROOM<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">FORK #26,762,000 \\(OSAKA\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">0-WEI PARITY \\(6\\/6\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">REC 410,000 \\(-60,000 vs 470K\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">LOCAL-FORK ONLY<\\/span>/);

assert.match(gates, /<span class="badge[^"]*">READY FOR ISOLATED ANVIL PROTOTYPE<\\/span>/);
assert.match(
  gates,
  /<span class="badge[^"]*">EIP-170 22,147-&gt;23,347 B \\(REM \\+1,229 B vs 1,024 B\\)<\\/span>/,
);
assert.match(gates, /<span class="badge[^"]*">PACKED 146 B \\(0xbb890557\\)<\\/span>/);
assert.match(gates, /<span class="badge[^"]*">CONTRACT_MODIFIED=FALSE<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 2. Exact 470k drill + Hold (monitor absent) audit render cleanly.
bundle = w67ExactHold;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">470K CALIBRATED EXACT<\\/span>/);
assert.match(text('reth-stats'), /probe_0wei=n\\/a/);
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">HOLD PENDING MULTIBLOCK EVIDENCE<\\/span>/,
);
assert.match(text('reth-stats'), /monitor=absent/);
assert.doesNotMatch(details(), /undefined/);

// 3. Raise >470k partial drift + Defer companion-tx3 audit render cleanly.
bundle = w67RaiseDefer;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">RAISE GAS ABOVE 470K<\\/span>/);
assert.match(text('reth-gates'), /<span class="badge[^"]*">DRIFT 1 BPS \\(5\\/6\\)<\\/span>/);
assert.match(
  text('reth-gates'),
  /<span class="badge[^"]*">REC 485,000 \\(\\+15,000 vs 470K\\)<\\/span>/,
);
assert.match(text('reth-gates'), /<span class="badge[^"]*">DEFER TO COMPANION-TX3 DESIGN<\\/span>/);
assert.doesNotMatch(details(), /undefined/);

// 4. EIP-170 floor-breached audit renders breached margin & DEFER badge cleanly.
bundle = w67Breached;
await loadRadar();
assert.match(text('reth-gates'), /<span class="badge[^"]*">DEFER TO COMPANION-TX3 DESIGN<\\/span>/);
assert.match(text('reth-stats'), /proj_rem=\\+576 B vs floor=1,024 B, fits=false/);
assert.doesNotMatch(details(), /undefined/);

// 5. Legacy 48-key Wave 66 bundle omitting 40th & 41st renders 39th cleanly without 40th/41st.
bundle = w67Legacy;
await loadRadar();
assert.match(text('reth-stats'), /Multi-Block Rolling 4-Protocol Fluid\\+Curve Monitor/);
assert.doesNotMatch(details(), /Curve CryptoSwap \\+ rETH\\.burn Osaka Gas/);
assert.doesNotMatch(details(), /Pre-Contract Curve Adapter EIP-170 Audit/);
assert.doesNotMatch(details(), /undefined/);

// 6. Explicit unavailable sentinels render clean Not loaded empty states.
bundle = w67Unavail;
await loadRadar();
assert.match(text('reth-detail'), /Curve CryptoSwap \\+ rETH\\.burn Osaka Gas Drill: Not loaded/);
assert.match(text('reth-detail'), /Pre-Contract Curve Adapter EIP-170 Audit: Not loaded/);
assert.match(
  text('reth-gates'),
  new RegExp(
    'Curve CryptoSwap \\\\+ rETH\\\\.burn Osaka Gas Drill\\n' +
      '<span class="badge[^"]*">Not loaded<\\/span>',
  ),
);
assert.match(
  text('reth-gates'),
  new RegExp(
    'Pre-Contract Curve Adapter EIP-170 Audit\\n' +
      '<span class="badge[^"]*">Not loaded<\\/span>',
  ),
);
assert.doesNotMatch(details(), /undefined/);

// 7. Fail-closed JS tamper & HTTP 503 matrix wipes ALL stale DOM!
const dKey = 'reth_curve_osaka_gas_drill';
const aKey = 'reth_curve_adapter_eip170_audit';
const badBundles = [
  // 40th tampers
  mutateAllThree(w67Full, dKey, d => { d.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w67Full, dKey, d => { d.status = 'ok'; }),
  mutateAllThree(w67Full, dKey, d => { d.execution_eligible = true; }),
  mutateAllThree(w67Full, dKey, d => { d.release_permitted = true; }),
  mutateAllThree(w67Full, dKey, d => { d.promotion_evaluated = true; }),
  mutateAllThree(w67Full, dKey, d => { d.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w67Full, dKey, d => { d.shadow_only = false; }),
  mutateAllThree(w67Full, dKey, d => { d.observation_only = false; }),
  mutateAllThree(w67Full, dKey, d => { d.local_fork_only = false; }),
  mutateAllThree(w67Full, dKey, d => { d.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w67Full, dKey, d => { d.delta_vs_470k_gas = -60_000.5; }),
  mutateAllThree(w67Full, dKey, d => { d.executed_size_count = 5; }),
  mutateAllThree(w67Full, dKey, d => { d.all_sizes_executed = false; }),
  mutateAllThree(w67Full, dKey, d => { d.all_exact_0wei_parity = false; }),
  mutateAllThree(w67Full, dKey, d => {
    d.max_curve_exchange_gas = d.median_curve_exchange_gas - 1;
  }),
  mutateAllThree(w67Full, dKey, d => { d.delta_vs_470k_gas = -61_000; }),
  mutateAllThree(w67Full, dKey, d => {
    d.gas_calibration_verdict = 'raise_gas_assumption_above_470k';
  }),
  mutateAllThree(w67Full, dKey, d => { d.extra_field = 1; }),
  mutateOne(w67Full, 'summary', dKey, d => { d.fork_block_number = 26_762_001; }),
  mutateAllThree(w67Unavail, dKey, d => { d.size_count = 6; }),
  // 41st tampers
  mutateAllThree(w67Full, aKey, a => { a.schema = 'oasis.wrong.v1'; }),
  mutateAllThree(w67Full, aKey, a => { a.status = 'ok'; }),
  mutateAllThree(w67Full, aKey, a => { a.execution_eligible = true; }),
  mutateAllThree(w67Full, aKey, a => { a.release_permitted = true; }),
  mutateAllThree(w67Full, aKey, a => { a.promotion_evaluated = true; }),
  mutateAllThree(w67Full, aKey, a => { a.counts_toward_direct_5bps_gate = true; }),
  mutateAllThree(w67Full, aKey, a => { a.contract_modified = true; }),
  mutateAllThree(w67Full, aKey, a => { a.rpc_requests_used = 1; }),
  mutateAllThree(w67Full, aKey, a => { a.rpc_cost_usd_micros = 1; }),
  mutateAllThree(w67Full, aKey, a => { a.projected_remaining_margin_bytes = 1229.5; }),
  mutateAllThree(w67Full, aKey, a => { a.remaining_eip170_margin_bytes = 2430; }),
  mutateAllThree(w67Full, aKey, a => { a.projected_runtime_bytes = 23348; }),
  mutateAllThree(w67Full, aKey, a => { a.selector_hex = '0xdeadbeef'; }),
  mutateAllThree(w67Full, aKey, a => { a.packed_calldata_bytes = 164; }),
  mutateAllThree(w67Full, aKey, a => { a.selector_non_collision_verified = false; }),
  mutateAllThree(w67Full, aKey, a => { a.eip7623_calldata_floor_gas += 10; }),
  mutateAllThree(w67Full, aKey, a => { a.monitor_verified = false; }),
  mutateAllThree(w67Full, aKey, a => { a.safety_invariants_all_passed = false; }),
  mutateAllThree(w67Full, aKey, a => { a.readiness_reason = 'monitor_report_absent'; }),
  mutateAllThree(w67Full, aKey, a => { a.extra_field = 1; }),
  mutateOne(w67Full, 'engines', aKey, a => { a.runtime_bytecode_bytes = 22148; }),
  mutateAllThree(w67Unavail, aKey, a => { a.packed_calldata_bytes = 146; }),
  // HTTP 503 failure
  {...w67Full, [rethBurnPath]: 503},
];

for (const bad of badBundles) {
  bundle = w67Full;
  await loadRadar();
  assert.match(text('reth-gates'), /470K HAS HEADROOM/);
  assert.match(text('reth-gates'), /READY FOR ISOLATED ANVIL PROTOTYPE/);
  bundle = bad;
  await loadRadar();
  assert.match(text('status'), /校验/);
  assert.doesNotMatch(details(), /Curve CryptoSwap \\+ rETH\\.burn Osaka Gas/);
  assert.doesNotMatch(details(), /470K HAS HEADROOM/);
  assert.doesNotMatch(details(), /Pre-Contract Curve Adapter EIP-170 Audit/);
  assert.doesNotMatch(details(), /READY FOR ISOLATED ANVIL PROTOTYPE/);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        cwd=Path(__file__).parents[2] / "src/oasis_agent/server/static",
        text=True,
        input=json.dumps(
            {
                "w67Full": w67_full_bundle,
                "w67ExactHold": w67_exact_hold_bundle,
                "w67RaiseDefer": w67_raise_defer_bundle,
                "w67Breached": w67_breached_bundle,
                "w67Legacy": w67_legacy_bundle,
                "w67Unavail": w67_unavail_bundle,
            }
        ),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
