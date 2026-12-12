"""API, config and Node.js console behavior tests for the read-only Research Desk."""

import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

import scripts.run_research_desk_iteration1 as iter1_cli
from oasis_agent.errors import ConfigurationError
from oasis_agent.server.config import load_server_config
from scripts.check_dashboard import dashboard_sources

from .server_helpers import make_server_config
from .test_server_api import client_for
from .test_spot_plan import plan_data, research_run, write_plan


def _build_iter1_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    spot_run = tmp_path / "spot-run"
    assert research_run(spot_run)["code"] == 0
    spot_plan = write_plan(tmp_path / "spot-plan.json", plan_data())
    desk_dir = tmp_path / "desk"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_research_desk_iteration1",
            "--out",
            str(desk_dir),
            "--spot-run",
            str(spot_run),
            "--spot-plan",
            str(spot_plan),
            "--spot-evidence",
            "synthetic",
        ],
    )
    assert iter1_cli.main() == 3
    return desk_dir


def test_research_desk_api_unconfigured_state(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        response = client.get("/api/v1/research/desk")
        assert response.status_code == 200
        body = response.json()
        assert body["configured"] is False
        assert body["execution_eligible"] is False
        assert body["integrity"] == "unconfigured"
        assert body["packages"] == []
        assert client.get("/api/v1/research/desk/packages/any-pkg").status_code == 404


def test_research_desk_api_serves_verified_iteration1_desk_and_package_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk_dir = _build_iter1_desk(tmp_path, monkeypatch)
    config = make_server_config(tmp_path)
    object.__setattr__(config, "databases", replace(config.databases, research_desk=desk_dir))

    with client_for(tmp_path, config=config) as client:
        response = client.get("/api/v1/research/desk")
        assert response.status_code == 200
        body = response.json()
        assert body["configured"] is True
        assert body["execution_eligible"] is False
        assert body["integrity"] == "verified_with_blocked"
        assert body["raw_root_checked"] is True
        assert body["trial_ledger"]["trials_total"] == 2
        assert body["trial_ledger"]["multiple_testing_gate"]["status"] == "not_estimable"
        assert body["plan_registry"]["bindings_total"] == 2
        assert body["packages_summary"]["verified"] == 1
        assert body["packages_summary"]["blocked"] == 1
        assert body["packages_summary"]["refused"] == 0
        assert body["cross_check_conflicts"] == []

        detail = client.get("/api/v1/research/desk/packages/spot-capture-iter1")
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["execution_eligible"] is False
        assert detail_body["status"] == "verified"
        parsed = json.loads(detail_body["document"])
        assert parsed["package_sha256"] == detail_body["package_sha256"]

        blocked_detail = client.get("/api/v1/research/desk/packages/base-retained-20261209")
        assert blocked_detail.status_code == 200
        assert blocked_detail.json()["status"] == "blocked"

        assert client.get("/api/v1/research/desk/packages/nonexistent").status_code == 404
        assert client.get("/api/v1/research/desk/packages/..%2Fsecret").status_code == 404


def test_research_desk_api_fails_closed_on_missing_corrupt_and_tampered_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Missing directory -> 503 code=missing
    config_missing = make_server_config(tmp_path)
    object.__setattr__(
        config_missing,
        "databases",
        replace(config_missing.databases, research_desk=tmp_path / "missing-desk"),
    )
    with client_for(tmp_path, config=config_missing) as client:
        res = client.get("/api/v1/research/desk")
        assert res.status_code == 503
        assert res.json()["code"] == "missing"

    # 2. Tampered package stays visible as status=refused with integrity=package_refused
    desk_dir = _build_iter1_desk(tmp_path / "tamper", monkeypatch)
    pkg_file = desk_dir / "packages" / "spot-capture-iter1.json"
    tampered = json.loads(pkg_file.read_bytes())
    tampered["package_sha256"] = "0" * 64
    pkg_file.write_text(json.dumps(tampered, sort_keys=True), encoding="utf-8")

    config_tampered = make_server_config(tmp_path)
    object.__setattr__(
        config_tampered, "databases", replace(config_tampered.databases, research_desk=desk_dir)
    )
    with client_for(tmp_path, config=config_tampered) as client:
        res = client.get("/api/v1/research/desk")
        assert res.status_code == 200
        body = res.json()
        assert body["integrity"] == "package_refused"
        assert body["packages_summary"]["refused"] == 1
        refused = next(p for p in body["packages"] if p["package_id"] == "spot-capture-iter1")
        assert refused["status"] == "refused"
        assert "package_digest_mismatch" in refused["reasons"]

    # 3. Corrupt trial ledger -> 503 code=corrupt
    (desk_dir / "trial_ledger.jsonl").write_bytes(b'{"broken":true}\n')
    with client_for(tmp_path, config=config_tampered) as client:
        res = client.get("/api/v1/research/desk")
        assert res.status_code == 503
        assert res.json()["code"] == "corrupt"


def test_server_config_accepts_research_desk_and_rejects_unknown_keys(tmp_path: Path) -> None:
    cfg = tmp_path / "server.toml"
    cfg.write_text('[databases]\nresearch_desk = "reports/desk"\n', encoding="utf-8")
    loaded = load_server_config(cfg)
    assert loaded.databases.research_desk == Path("reports/desk")

    bad = tmp_path / "bad.toml"
    bad.write_text('[databases]\nresearch_desk_typo = "reports/desk"\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="unknown databases"):
        load_server_config(bad)


def test_console_research_desk_behavior_errors_and_out_of_order_suppression() -> None:
    node = shutil.which("node")
    assert node, "Node.js is required"
    sources = dashboard_sources()
    core_url = "data:text/javascript," + quote(sources["core.js"], safe="")
    desk_source = sources["research-desk.js"].replace('"./core.js"', json.dumps(core_url))
    program = r"""
const assert = (await import('node:assert/strict')).default;
const nodes = new Map();
function makeNode() {
  return {
    textContent: '',
    innerHTML: '',
    className: '',
    children: [],
    replaceChildren(frag) { this.children = frag ? frag.children : []; },
    append(...items) { this.children.push(...items); },
    appendChild(item) { this.children.push(item); return item; },
  };
}
globalThis.document = {
  getElementById: id => {
    if (!nodes.has(id)) nodes.set(id, makeNode());
    return nodes.get(id);
  },
  createDocumentFragment: () => makeNode(),
  createElement: tag => ({ ...makeNode(), tag }),
};
const pending = [];
globalThis.fetch = (url) => new Promise(
  (resolve, reject) => pending.push({ url, resolve, reject })
);
const mod = await import('data:text/javascript,' + encodeURIComponent(SOURCE));

function okJson(obj) {
  return { ok: true, status: 200, text: async () => JSON.stringify(obj), json: async () => obj };
}
function errJson(status, code, detail) {
  const payload = { code, detail };
  return {
    ok: false,
    status,
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  };
}

// 1. Out-of-order response suppression: older slow response must not overwrite newer response.
const slow = mod.loadResearchDesk();
const fast = mod.loadResearchDesk();
assert.equal(pending.length, 1); // apiGet deduplicates identical in-flight GETs
pending.shift().resolve(okJson({
  schema: 'oasis.research-desk-snapshot.v1',
  execution_eligible: false,
  configured: false,
  integrity: 'unconfigured',
  packages: [],
  cross_check_conflicts: [],
}));
await Promise.all([slow, fast]);
assert.match(nodes.get('research-desk-status').textContent, /未配置/);

// 2. Configured verified + blocked snapshot renders counts and gate cleanly.
const load2 = mod.loadResearchDesk();
pending.shift().resolve(okJson({
  schema: 'oasis.research-desk-snapshot.v1',
  execution_eligible: false,
  configured: true,
  integrity: 'verified_with_blocked',
  snapshot_sha256: 'a'.repeat(64),
  independence: 'second_implementation_same_repo',
  independent_time_proof: 'not_established',
  raw_root_checked: true,
  trial_ledger: {
    trials_total: 2,
    entries: [{
      sequence: 1,
      trial_id: 'spot-001',
      trial_class: 'validation',
      outcome: 'completed',
      plan_sha256: 'b'.repeat(64),
      edge_claim: 'not_supported',
      denominators: {
        sample_unit: 'primary_samples',
        sample_denominator: 4,
        independent_windows: 1,
        unresolved_samples: 0,
      },
    }],
    multiple_testing_gate: {
      status: 'not_estimable',
      independent_final_holdout_windows: 0,
      preregistered_minimum_independent_holdout_windows: null,
      estimators: 'not_implemented',
      reasons: ['preregistered_minimum_unset', 'estimator_not_implemented'],
    },
  },
  plan_registry: { bindings_total: 2 },
  packages_summary: { verified: 1, blocked: 1, refused: 0, truncated: 0 },
  packages: [{
    package_id: 'spot-001',
    status: 'verified',
    reasons: [],
    package_sha256: 'c'.repeat(64),
    plan_schema_id: 'oasis.spot-experiment-plan.v1',
    close_status: 'closed',
    close_recovery: 'recompute_from_retained_bytes',
    gaps_count: 1,
    unresolved_count: 1,
    binding_status: 'bound_and_recorded',
    ledger_trial_id: 'spot-001',
  }],
  cross_check_conflicts: [],
}));
await load2;
assert.match(nodes.get('research-desk-status').textContent, /存在阻塞或未决评审包/);
assert.match(nodes.get('research-desk-gate').textContent, /OWNER DECISION/);
assert.equal(nodes.get('research-desk-stats').children.length, 6);

// 2b. Estimated gate displays DSR, PBO and cluster CI while keeping edge_claim=not_supported.
const loadEst = mod.loadResearchDesk();
pending.shift().resolve(okJson({
  schema: 'oasis.research-desk-snapshot.v1',
  execution_eligible: false,
  configured: true,
  integrity: 'verified',
  snapshot_sha256: 'd'.repeat(64),
  independence: 'second_implementation_same_repo',
  independent_time_proof: 'not_established',
  raw_root_checked: true,
  trial_ledger: {
    trials_total: 3,
    entries: [],
    multiple_testing_gate: {
      status: 'estimated',
      independent_final_holdout_windows: 4,
      preregistered_minimum_independent_holdout_windows: 4,
      estimators: 'deterministic_dsr_pbo_cluster_ci',
      deflated_sharpe_ratio: { status: 'estimated', dsr_bps: 9125 },
      probability_of_backtest_overfitting: { status: 'estimated', pbo_bps: 1250 },
      paired_cluster_ci: {
        status: 'estimated',
        ci_low_bps: 12,
        ci_high_bps: 48,
        effective_clusters: 10,
      },
      reasons: [],
    },
  },
  plan_registry: { bindings_total: 3 },
  packages_summary: { verified: 1, blocked: 0, refused: 0, truncated: 0 },
  packages: [],
  cross_check_conflicts: [],
}));
await loadEst;
assert.match(nodes.get('research-desk-gate').textContent, /DSR 9,125 bps/);
assert.match(nodes.get('research-desk-gate').textContent, /PBO 1,250 bps/);
assert.match(nodes.get('research-desk-gate').textContent, /聚类CI \[12, 48\] bps/);
assert.match(nodes.get('research-desk-gate').textContent, /edge_claim=not_supported/);

// 3. Authority violation (execution_eligible: true) fails closed and clears stale stats.
const badAuth = mod.loadResearchDesk();
pending.shift().resolve(okJson({
  schema: 'oasis.research-desk-snapshot.v1',
  execution_eligible: true,
  configured: true,
}));
await badAuth;
assert.equal(nodes.get('research-desk-stats').children.length, 0);
assert.match(nodes.get('research-desk-status').textContent, /旧结果已清除/);

// 4. Backend 404/503 failure clears stale views and reports explicit message.
const failedLoad = mod.loadResearchDesk();
pending.shift().resolve(errJson(400, 'corrupt', 'broken chain'));
await failedLoad;
assert.equal(nodes.get('research-desk-stats').children.length, 0);
assert.match(nodes.get('research-desk-status').textContent, /哈希链校验失败/);
assert.match(mod.deskFailureMessage({ code: 'corrupt' }), /哈希链校验失败/);
assert.match(mod.deskFailureMessage({ code: 'missing' }), /目录不存在/);
assert.match(mod.deskFailureMessage({ code: 'busy' }), /读取队列已满/);
""".replace("SOURCE", json.dumps(desk_source))
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
