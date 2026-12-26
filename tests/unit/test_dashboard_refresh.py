"""Execute dashboard refresh behavior in Node, without network or browser timing."""

import shutil
import subprocess

from scripts.check_dashboard import dashboard_source


def test_dashboard_inflight_reads_and_failed_status():
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the frontend behavior gate"
    script = dashboard_source()
    client = script[script.index("const pendingReads") : script.index("const apiPost")]
    status = script[
        script.index("function decisionExplanation") : script.index("async function loadGates")
    ]
    escaping = script[script.index("const ESCAPES") : script.index("function short")]
    tick = script[script.index("function tick()") : script.index("function startPolling()")]
    program = (
        r"""
const assert = require('node:assert/strict');
let calls = 0, settle, reject;
function api() {
  calls++;
  return new Promise((resolve, fail) => { settle = resolve; reject = fail; });
}
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {textContent: '', innerHTML: ''});
  return nodes.get(id);
};
function setBadge(node, label) { node.textContent = label; }
const fmtInt = String;
let stats;
const invalidations = [];
const decisionPage = {invalidate: () => invalidations.push('decisions')};
const observationsPage = {invalidate: () => invalidations.push('observations')};
function renderStats(id, value) { stats = value; }
const document = {hidden: false};
let tab = 'overview', loads = 0;
const currentTab = () => tab;
const views = new Map([['overview', {poll: true, load() { loads++; }}]]);
"""
        + client
        + escaping
        + status
        + tick
        + r"""
(async () => {
  const first = apiGet('/status');
  assert.equal(apiGet('/status'), first);
  assert.equal(calls, 1);
  settle({verified: true});
  await first;
  const second = apiGet('/status');
  assert.notEqual(second, first);
  assert.equal(calls, 2);
  reject(new Error('offline'));
  await assert.rejects(second);
  assert.equal(pendingReads.size, 0);
  // Failure must clear earlier optimistic status instead of just showing a toast.
  $('st-halt').textContent = 'halt clear';
  const loading = loadStatus();
  reject(new Error('offline'));
  await loading;
  assert.equal($('st-halt').textContent, 'halt 未知');
  assert.equal($('st-eligible').textContent, 'eligible 未验证');
  assert.match($('latest-decision').textContent, /暂不可用/);
  const recovered = loadStatus();
  settle({execution_eligible: null, latest_health: null, halt_latched: false});
  await recovered;
  assert.equal($('st-halt').textContent, 'halt 未知');
  assert.equal($('st-eligible').textContent, 'eligible 未验证');
  assert.equal(stats[3].value, '未知');
  assert.equal(stats[2].value, '未知');
  assert.equal($('st-decisions').textContent, '决策数量未知');
  const empty = loadStatus();
  settle({shadow_integrity:'verified', latest_health:null, health_count:0,
          decision_count:0, latest_decision:null, halt_latched:null});
  await empty;
  assert.equal(stats[2].value, '0 / 0');
  assert.match($('latest-decision').textContent, /尚无/);
  invalidations.length = 0;
  const broken = loadStatus();
  settle({shadow_integrity:'corrupt', latest_health:{decision:'HOLD'}, halt_latched:false,
          decision_count:12, health_count:14});
  await broken;
  assert.deepEqual(invalidations, ['decisions', 'observations']);
  assert.equal(stats[2].value, '未知');
  assert.match($('latest-decision').textContent, /校验失败/);
  assert.equal($('st-halt').textContent, 'halt 未知');
  assert.match(decisionExplanation({}), /记录未提供原因/);
  const explanation = decisionExplanation({
    reasons: ['stale', '<script>'], rebalance_reasons: ['stale'],
    strategy_qualification: '<unsafe>'
  });
  assert.equal(explanation.split('stale').length, 2);
  assert.ok(!explanation.includes('<script>'));
  assert.ok(explanation.includes('&lt;unsafe&gt;'));
  const before = calls;
  tick();
  assert.equal(loads, 1);
  assert.equal(calls, before); // overview owns its status refresh
  document.hidden = true;
  tick();
  assert.equal(loads, 1);
  tab = 'decisions';
  views.set('decisions', {poll: false, load() { loads++; }});
  refreshVisibleViews();
  assert.equal(loads, 1);
  document.hidden = false;
  refreshVisibleViews();
  assert.equal(loads, 2); // recover notifications missed while the tab was hidden
  settle({execution_eligible: null, latest_health: null});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr


def test_transport_respects_refresh_boundaries_and_does_not_replay_probes_or_writes():
    node = shutil.which("node")
    assert node
    program = r"""
import assert from 'node:assert/strict';
import {apiGet, apiPost, state} from './src/oasis_agent/server/static/core.js';
const calls = [], toast = {};
globalThis.document = {getElementById: () => toast};
globalThis.setTimeout = (fn, ms) => { if (ms < 4000) queueMicrotask(fn); };
globalThis.fetch = (path, options) => new Promise((resolve, reject) => {
  calls.push({path, options, resolve, reject});
});

const old = apiGet('/api/v1/campaigns');
const fresh = apiGet('/api/v1/campaigns', {fresh:true});
assert.notEqual(old, fresh);
calls[0].resolve(Response.json({version:1}));
await old;
assert.equal(apiGet('/api/v1/campaigns'), fresh);
calls[1].resolve(Response.json({version:2}));
assert.equal((await fresh).version, 2);
assert.equal(calls.length, 2);
let attempts = 0;
state.token = "synthetic";
globalThis.fetch = async (path, opts) => {
  attempts++;
  if (opts.method !== 'POST') assert.equal(opts.headers.Authorization, undefined);
  if (path.endsWith('/pool')) throw new Error("connection lost");
  if (path.endsWith('/summary')) return Response.json({}, {status:404});
  return Response.json({code:'corrupt'}, {status:503});
};
await assert.rejects(apiGet('/api/v1/radar/summary', {quiet:true}), {status:404});
assert.equal(toast.textContent, undefined);
await assert.rejects(apiGet('/api/v1/chains/8453/chain'), {status:503});
await assert.rejects(apiGet('/api/v1/chains/8453/pool'), /connection lost/);
await assert.rejects(apiPost('/api/v1/runs/shadow'), {status:503});
await assert.rejects(apiGet('/api/v1/readiness'), {code:'corrupt'});
assert.equal(attempts, 5);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_probe_sequence_stops_on_first_failure_or_chain_mismatch():
    node = shutil.which("node")
    assert node
    script = dashboard_source()
    probes = script[
        script.index("async function probeChain") : script.index("function renderChainProbes")
    ]
    program = (
        r"""
import assert from 'node:assert/strict';
const state = {chainProbes: new Map()};
const renderChainProbes = () => {};
const esc = String, fmtInt = String;
class ApiError extends Error {}
const large = '9007199254740993';
const calls = [];
let outcome;
async function apiGet(path) {
  if (path === '/api/v1/chains') {
    return {schema:'oasis.server.chains.v1',
      items:[large,1,2].map(chain_id => ({chain_id, rpc_configured:true}))};
  }
  const id = path.split('/')[4];
  calls.push(id);
  if (outcome === 'failure') throw new ApiError();
  return {schema:'oasis.server.chain-status.v1',chain_id:id,
    rpc_chain_id:outcome === 'mismatch' ? 10 : id,block_number:100,sample_balance_wei:0};
}
"""
        + probes
        + r"""
for (outcome of ['ok', 'mismatch', 'failure']) {
  calls.length = 0;
  await probeAllChains();
  assert.deepEqual(calls, outcome === 'ok' ? [large,'1','2'] : [large]);
  const result = state.chainProbes.get(large);
  if (outcome === 'ok') assert.match(result.extra, /chainId 匹配/);
  else assert.equal(result.tone, 'danger');
}
"""
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_transport_bounds_decoded_bytes_and_never_sends_credentials_to_research():
    node = shutil.which("node")
    assert node
    program = r"""
import assert from 'node:assert/strict';
import {apiGet, apiPost, parseJsonExact, scoreResearch, state}
  from './src/oasis_agent/server/static/core.js';
state.token = "test-only";
let count = 0;
globalThis.fetch = async (path, opts) => {
  count++;
  assert.equal(opts.redirect, 'error');
  assert.equal(opts.credentials, 'omit');
  assert.equal(opts.mode, 'same-origin');
  if (path === '/api/v1/runs/shadow') assert.equal(opts.headers.Authorization, 'Bearer test-only');
  else assert.equal(opts.headers.Authorization, undefined);
  return new Response('{"amount":9007199254740993}');
};
await assert.rejects(apiPost('https://example.invalid/api/v1/runs/shadow'), TypeError);
await assert.rejects(apiPost('/api/v1/%2e%2e/other'), TypeError);
assert.equal(count, 0);
await apiPost('/api/v1/runs/shadow');
assert.equal((await scoreResearch('batch', '{}')).amount, '9007199254740993');
assert.equal((await scoreResearch('token', '{}')).amount, '9007199254740993');
assert.throws(() => parseJsonExact('{"price":1e400}'), RangeError);
assert.equal(count, 3);
const url = '/api/v1/decisions';
let cancelled = 0;
for (const headers of [{}, {'Content-Length':'17000000'}]) {
  const block = new Uint8Array(1024 * 1024);
  globalThis.fetch = async () => new Response(new ReadableStream({
    pull(ctrl) { ctrl.enqueue(block); },
    cancel() { cancelled++; },
  }), {headers});
  await assert.rejects(apiGet(url), /response too large/);
}
assert.equal(cancelled, 2);
globalThis.fetch = async () => new Response(new Uint8Array([34, 255, 34]));
await assert.rejects(apiGet(url), TypeError);
const bytes = new TextEncoder().encode('"数据恢复"');
globalThis.fetch = async () => new Response(new ReadableStream({
  start(ctrl) {
    ctrl.enqueue(bytes.subarray(0, 2)); ctrl.enqueue(bytes.subarray(2)); ctrl.close();
  },
}));
assert.equal(await apiGet(url), '数据恢复');
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
