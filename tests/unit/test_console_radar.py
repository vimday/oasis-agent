"""Drive the radar view with the exact JSON bytes returned by its six GET endpoints."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.models.common import sha256_hex
from scripts.check_dashboard import dashboard_sources

from .test_server_radar_api import (
    NOW_MS,
    RADAR_ROUTES,
    _radar_client,
    _v1_report,
    _v2_report,
    _valid_reth_minipool_oracle,
    _valid_reth_route_arbiter,
    _valid_reth_wsteth_forward,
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
