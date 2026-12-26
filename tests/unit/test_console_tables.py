"""Exercise the actual table and detail modules with synthetic observation API responses."""

import json
import shutil
import subprocess
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from oasis_agent.evidence.store import EvidenceStore
from oasis_agent.execution.lp_state_machine import LpState
from oasis_agent.models.common import canonical_json
from oasis_agent.models.v4 import SwapDirection

from .server_helpers import make_server_config
from .test_lp_durable_journal import EVIDENCE, journal, recovery_proof
from .test_lp_state_machine import make_intent
from .test_server_api import client_for
from .test_shadow_lp_runner import blocks, pool_state, recenter_candidates, runner

_STATIC = Path(__file__).parents[2] / "src/oasis_agent/server/static"
_HARNESS = r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {parseJsonExact} from "./core.js";
import {createPagedView, setPageLimit, showDetail} from "./tables.js";

const fixtures = parseJsonExact(readFileSync(0, "utf8"));
const nodes = new Map();
const element = () => ({
  children: [], textContent: "", innerHTML: "", open: false,
  append(...items) { this.children.push(...items); },
  appendChild(child) { this.children.push(child); },
  replaceChildren(...children) { this.children = children; this.innerHTML = ""; },
  setAttribute(name, value) { this[name] = value; },
  showModal() { this.open = true; },
  close() { this.open = false; },
});
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, element());
  return nodes.get(id);
};
globalThis.document = {
  getElementById: $, createElement: element, createDocumentFragment: element,
};
const pending = [];
globalThis.fetch = path => new Promise(resolve => pending.push({
  url: new URL(path, "http://localhost"),
  reply: value => resolve(new Response(typeof value === "string" ? value : JSON.stringify(value))),
}));
const reply = (value, index = 0) => pending.splice(index, 1)[0].reply(value);
const page = (options = {}) => createPagedView("test", "/api/v1/decisions", {
  columns: ["seq"], row: item => [String(item.seq)], ...options,
});
const dataRows = () => $("test-table").children[0].children[1].children;
const dialog = $("record-dialog"), detail = $("detail-document");
const openDecision = () => showDetail(
  "决策", "/api/v1/decisions/1", fixtures.decision.decision.digest,
);
"""


@pytest.fixture
def records(tmp_path: Path) -> dict[str, object]:
    config = make_server_config(tmp_path)
    assert config.databases.evidence is not None
    with closing(EvidenceStore(config.databases.evidence)) as store:
        store.put("uint256", canonical_json({"wei": 2**256 - 1}), None, "rpc-a")
    with client_for(tmp_path, config=config) as client:
        evidence = client.get("/api/v1/evidence?kind=uint256").json()
        key = evidence["items"][0]["evidence_key"]
        return {
            "decisions": client.get("/api/v1/decisions").json(),
            "observations": client.get("/api/v1/observations").json(),
            "events": client.get("/api/v1/journal/lp/events").json(),
            "evidence": evidence,
            "decision": client.get("/api/v1/decisions/1").json(),
            "proof": client.get(f"/api/v1/evidence/{key}").text,
        }


def _run(records: dict[str, object], program: str) -> None:
    node = shutil.which("node")
    assert node, "Node.js is required"
    result = subprocess.run(
        [node, "--input-type=module", "-e", _HARNESS + program],
        cwd=_STATIC,
        input=json.dumps(records),
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_paged_view_discards_out_of_order_responses_and_clears_failed_data(records):
    _run(
        records,
        r"""
setPageLimit(2);
let filter = "", items;
const view = page({query: () => ({decision: filter}), onData: value => { items = value; }});
const old = view.load();
filter = "hold";
const fresh = view.load({reset: true});
assert.equal(pending[1].url.searchParams.get("limit"), "2");
const row = fixtures.decisions.items[0];
reply({...fixtures.decisions, items: [{...row, seq: 2}, row], total: 3}, 1);
await fresh;
reply(fixtures.decisions);
await old;
assert.deepEqual(items.map(item => item.seq), [2, 1]);
assert.equal(dataRows().length, 2);
const next = view.load({delta: 1});
assert.equal(pending[0].url.searchParams.get("offset"), "2");
reply("corrupt");
await next;
assert.deepEqual(items, []);
assert.match(dataRows()[0].children[0].textContent, /旧记录已清除/);
assert.match($("test-status").textContent, /失败/);
assert.match($("test-pager").innerHTML, /重试/);
""",
    )


def test_filter_or_limit_change_drops_old_offset_even_on_pager_click(records):
    _run(
        records,
        r"""
let source;
const view = createPagedView("test", "/api/v1/evidence", {
  query: () => ({source}), columns: ["id"], row: item => [item.evidence_key],
});
for (const [filter, limit, delta, offset] of [
  ["rpc-a", 1, 0, 0], ["rpc-a", 1, 1, 1], ["rpc-b", 1, 1, 0],
  ["rpc-b", 1, 1, 1], ["rpc-b", 2, 1, 0],
]) {
  source = filter;
  setPageLimit(limit);
  const loading = view.load({delta});
  assert.equal(pending[0].url.searchParams.get("offset"), String(offset));
  assert.equal(pending[0].url.searchParams.get("source"), source);
  const items = Array.from({length: limit}, (_, i) => ({
    ...fixtures.evidence.items[0], source, evidence_key: String(offset + i + 1).padStart(64, "0"),
  }));
  reply({...fixtures.evidence, total: 3, items});
  await loading;
  assert.match($("test-status").textContent, /成功/);
}
""",
    )


def test_pages_reject_broken_envelopes_and_invalidation_wins_over_inflight_reads(records):
    _run(
        records,
        r"""
for (const [route, good] of [
  ["observations", fixtures.observations], ["journal/lp/events", fixtures.events],
  ["decisions", fixtures.decisions], ["evidence", fixtures.evidence],
]) {
  let items;
  const view = createPagedView("test", "/api/v1/" + route, {
    columns: ["id"], row: item => [String(item.seq ?? item.evidence_key)],
    onData: value => { items = value; },
  });
  const load = async response => {
    const loading = view.load();
    reply(response);
    await loading;
  };
  await load(good);
  assert.equal(items.length, 1);
  assert.match($("test-status").textContent, /成功/);
  for (const patch of [
    {schema: "other"}, {total: 0}, {total: 2}, {total: -1}, {items: [{}]},
    {integrity: "corrupt"}, ...(route === "evidence" ? [] : [{integrity: undefined}]),
    ...(route === "decisions" ? [{items: fixtures.observations.items}] : []),
    ...(route === "observations" ? [{items: fixtures.decisions.items}] : []),
  ]) {
    await load({...good, ...patch});
    assert.deepEqual(items, [], JSON.stringify(patch));
    assert.match($("test-status").textContent, /失败/);
  }
  await load({...good, items: [], total: 0});
  assert.match($("test-status").textContent, /成功/);
  assert.match(dataRows()[0].children[0].textContent, /暂无记录/);
  const late = view.load();
  view.invalidate();
  reply(good);
  await late;
  assert.deepEqual(items, []);
  assert.equal($("test-table")["aria-busy"], "false");
  assert.match($("test-status").textContent, /失败/);
  assert.equal($("test-pager").innerHTML, "");
}
""",
    )


def test_bound_detail_documents_keep_integer_literals_and_reject_conflicts(records):
    _run(
        records,
        r"""
const decision = fixtures.decision, proof = fixtures.evidence.items[0];
const path = "/api/v1/evidence/" + proof.evidence_key;
const old = openDecision();
const fresh = showDetail("证据", path, proof.content_hash);
const amount = String(2n ** 256n - 1n);
reply(fixtures.proof, 1);
await fresh;
reply(decision);
await old;
assert.equal(detail.textContent, JSON.parse(fixtures.proof).document);
assert.ok(detail.textContent.includes(amount));
const good = openDecision();
reply(decision);
await good;
assert.equal(detail.textContent, decision.document);
for (const patch of [
  {schema: "other"}, {document: null}, {document: "{}"}, {linked_health: null},
  {decision: {...decision.decision, seq: 2}},
  {document: decision.document.replace(decision.decision.health_digest, "wrong")},
]) {
  const loading = openDecision();
  reply({...decision, ...patch});
  await loading;
  assert.match(detail.textContent, /校验失败/, JSON.stringify(patch));
}
const selected = showDetail("证据", path, "f".repeat(64));
reply(fixtures.proof);
await selected;
assert.match(detail.textContent, /校验失败/);
const closed = openDecision();
dialog.close();
reply(decision);
await closed;
assert.ok(!detail.textContent.includes(decision.decision.digest));
""",
    )


def test_invalidated_reads_cannot_repopulate_matching_pages_or_dialogs(records):
    _run(
        records,
        r"""
const view = page();
const old = view.load();
const detailRequest = openDecision();
view.invalidate();
const retry = view.load();
assert.equal(pending.length, 3);
reply({...fixtures.decisions, items: [], total: 0}, 2);
await retry;
reply(fixtures.decisions);
reply(fixtures.decision);
await Promise.all([old, detailRequest]);
assert.match(dataRows()[0].children[0].textContent, /暂无记录/);
assert.match(detail.textContent, /校验失败/);
""",
    )


def test_review_verdict_and_non_document_detail_contracts(records):
    _run(
        records,
        r"""
const hash = "a".repeat(64);
const pkg = {
  schema: "oasis.research-desk-package.v1", package_id: "test", execution_eligible: false,
  status: "blocked", package_sha256: hash, reasons: [],
  document: JSON.stringify({package_sha256: hash}),
};
const load = async (path, data, digest) => {
  const request = showDetail("查看", "/api/v1/" + path, digest);
  reply(data);
  await request;
};
const path = "research/desk/packages/test";
await load(path, pkg, hash);
assert.equal(detail.textContent, pkg.document);
assert.match($("detail-title").textContent, /阻塞/);
await load(path, {...pkg, status: "refused", reasons: ["bad_hash"]}, hash);
assert.match($("detail-title").textContent, /拒/);
await load(path, {...pkg, execution_eligible: true}, hash);
assert.match(detail.textContent, /校验失败/);
await load("runs/test", {schema: "oasis.server.run-detail.v1", run_id: "test", status: "queued"});
assert.match(detail.textContent, /queued/);
const pool = {schema: "oasis.server.chain-pool.v1", data: {chain_id: 4663, rpc_chain_id: 4663}};
await load("chains/4663/pool", pool);
assert.equal(JSON.parse(detail.textContent).data.chain_id, 4663);
await load("chains/8453/pool", pool);
assert.match(detail.textContent, /校验失败/);
""",
    )


def test_desk_refresh_invalidates_only_stale_review_dialogs(records):
    _run(
        records,
        r"""
import {loadResearchDesk} from "./research-desk.js";
const hash = "a".repeat(64), title = $("detail-title");
const row = {package_id: "spot", package_sha256: hash, status: "verified"};
const good = {
  schema: "oasis.research-desk-snapshot.v1", execution_eligible: false,
  configured: true, integrity: "verified", packages: [row], snapshot_sha256: "b".repeat(64),
};
const pkg = {
  ...row, schema: "oasis.research-desk-package.v1", execution_eligible: false,
  document: JSON.stringify({package_sha256: hash}),
};
const open = () => showDetail("评审包", "/api/v1/research/desk/packages/spot", hash);
const refresh = async (snapshot, index = 0) => {
  const loading = loadResearchDesk();
  reply(snapshot, index);
  await loading;
};
const checkCleared = () => {
  assert.match(detail.textContent, /校验失败/);
  assert.equal(title.textContent, "评审包");
};
for (const changed of [
  "corrupt", {...good, configured: false}, {...good, packages: []},
  {...good, integrity: "corrupt"}, {...good, packages: [row, row]},
  {...good, packages: [{...row, package_sha256: "b".repeat(64)}]},
  {...good, packages: [{...row, status: "blocked"}]},
]) {
  await refresh(good);
  const loading = open();
  reply(pkg);
  await loading;
  await refresh(good);
  assert.equal(detail.textContent, pkg.document);
  assert.match(title.textContent, /已校验/);
  await refresh(changed);
  checkCleared();

  await refresh(good);
  const slow = open();
  await refresh(changed, 1);
  reply(pkg);
  await slow;
  checkCleared();
}
const decision = openDecision();
await refresh("corrupt", 1);
reply(fixtures.decision);
await decision;
assert.equal(detail.textContent, fixtures.decision.document);
""",
    )


def test_runner_decisions_reach_fee_chart_and_detail_with_proposal_and_gaps(tmp_path):
    config = make_server_config(tmp_path)
    journal = tmp_path / "runner"
    journal.mkdir()
    shadow = runner(journal, min_benefit=Decimal(0))
    with closing(shadow.journal), closing(EvidenceStore(journal / "evidence.db")) as store:
        for header, now in zip(blocks(), (100, 150), strict=True):
            shadow.decide(
                header=header,
                evidence=store.put(
                    "shadow_lp_header",
                    b"fixture",
                    header.ref,
                    "fixture",
                    request={"block": header.ref.number},
                    raw_response={"hash": header.ref.block_hash},
                    interpretation={"fixture": True},
                ),
                state=pool_state(block=header.ref, observed_at_timestamp=header.ref.timestamp),
                direction=SwapDirection.ZERO_FOR_ONE,
                amount_specified=100_000,
                exact_input=True,
                now=now,
                candidates=recenter_candidates(),
            )
    databases = replace(
        config.databases, shadow=journal / "shadow.db", evidence=journal / "evidence.db"
    )
    with client_for(tmp_path, config=replace(config, databases=databases)) as client:
        page = client.get("/api/v1/decisions?order=asc").json()
        detail = client.get("/api/v1/decisions/1").json()
    _run(
        {"page": page, "decision": detail},
        r"""
import {decisionRow, drawFeeChart} from "./decisions.js";
const [hold, halt] = fixtures.page.items;
const quote = hold.fee_quote;
assert.equal(hold.decision, "hold");
assert.equal(hold.rebalance_allowed, false);
assert.equal(halt.decision, "halt");
assert.equal(halt.fee_quote, null);
const cells = decisionRow(hold);
assert.equal(cells[2], String(quote.effective_fee));
assert.match(cells[3], /recenter.*未通过/);
assert.ok(cells[4].includes('data-digest="' + hold.digest + '"'));
const loading = openDecision();
reply(fixtures.decision);
await loading;
assert.equal(detail.textContent, fixtures.decision.document);

const canvas = $("fee-chart"), labels = [], points = [], segments = [];
const ctx = {
  scale(){}, clearRect(){}, beginPath(){}, stroke(){}, fill(){}, setLineDash(){},
  fillText(text) { labels.push(String(text)); },
  moveTo(x, y) { assert.ok(Number.isFinite(x) && Number.isFinite(y)); },
  lineTo(x, y) {
    assert.ok(Number.isFinite(x) && Number.isFinite(y));
    if (this.strokeStyle !== "#30363d") segments.push([x,y]);
  },
  arc(x, y) { assert.ok(Number.isFinite(x) && Number.isFinite(y)); points.push([x, y]); },
};
globalThis.window = {devicePixelRatio: 2};
canvas.getContext = () => ctx;
canvas.getBoundingClientRect = () => ({width: 320});
drawFeeChart([hold]);
assert.equal(points.length, 3);
assert.ok(labels.includes(String(quote.min_fee)) && labels.includes(String(quote.max_fee)));
for (const patch of [
  {effective_fee: "123"}, {min_fee: -1}, {max_fee: 1_000_001},
  {effective_fee: 999.99}, {max_fee: quote.effective_fee - 1},
  {valid_until_timestamp: hold.observed_at - 1}, {valid_until_timestamp: null},
]) {
  const bad = {...hold, fee_quote: {...quote, ...patch}};
  assert.match(decisionRow(bad)[2], /无效/);
  drawFeeChart([bad, halt]);
}
drawFeeChart([]);
drawFeeChart([halt]);
assert.equal(points.length, 3);
assert.ok(labels.every(label => !/NaN|Infinity/.test(label)));
assert.match(canvas["aria-label"], /无.*报价/);
points.length = 0;
drawFeeChart([hold, halt, {...hold, seq: 3}]);
assert.equal(segments.length, 0);
assert.equal(points.length, 6);
drawFeeChart([hold, {...hold, seq: 2}]);
assert.equal(segments.length, 3);
drawFeeChart([hold, {...hold, seq: 3}]);
assert.equal(segments.length, 3);
const zero = {...hold, fee_quote: {...quote, min_fee: 0, effective_fee: 0, max_fee: 0}};
assert.equal(decisionRow(zero)[2], "0");
drawFeeChart([zero]);
assert.match(canvas["aria-label"], /0 至 0 pips/);
""",
    )


def test_stream_refresh_does_not_reuse_a_pre_notification_page(records):
    _run(
        records,
        r"""
const view = page();
const old = view.load();
const refreshed = view.load({fresh: true});
assert.equal(pending.length, 2);
reply(fixtures.decisions, 1);
await refreshed;
reply({...fixtures.decisions, items: [], total: 0});
await old;
assert.match(dataRows()[0].children[0].innerHTML, /1/);
""",
    )


def test_recovery_view_reports_recorded_facts_without_inferring_exposure(tmp_path):
    config = make_server_config(tmp_path)
    path = tmp_path / "recovery.db"
    with journal(path) as db:
        reserved = db.reserve(make_intent())
        halted = db.advance(
            reserved.intent_hash,
            expected_digest=reserved.digest,
            target=LpState.HALTED,
            evidence_hash=EVIDENCE,
        )
        closed = db.recover_halted(
            halted.intent_hash, expected_digest=halted.digest, proof=recovery_proof()
        )
        assert closed.state is LpState.CLOSED
    databases = replace(config.databases, execution=path)
    with client_for(tmp_path, config=replace(config, databases=databases)) as client:
        result = client.get("/api/v1/p2/halt-proofs").json()
    assert result["total"] == 1
    assert "closes_exposure" not in result["items"][0]["recovery"]
    _run(
        result,
        r"""
import {loadHaltProofs} from "./tables.js";
const proof = fixtures.items[0], recovery = proof.recovery;
const read = async (data = fixtures) => {
  const loading = loadHaltProofs();
  assert.equal(pending.at(-1).url.pathname, "/api/v1/p2/halt-proofs");
  reply(data, pending.length - 1);
  await loading;
  const [head, body] = $("halt-table").children[0].children;
  const columns = head.children[0].children.map(cell => cell.textContent);
  const values = body.children[0].children.map(cell => cell.innerHTML);
  assert.doesNotMatch([...columns, ...values].join(" "), /敞口|未关闭|closes_exposure/);
  return Object.fromEntries(columns.map((name, index) => [name, values[index]]));
};
const change = patch => read({...fixtures, items: [{...proof, recovery: patch}]});
const actual = await read();
assert.ok(actual["意图哈希"].includes(proof.intent_hash));
assert.equal(actual["日志状态"], "closed");
assert.ok(actual["恢复交易哈希"].includes(recovery.recovery_transaction_hash));
assert.ok(actual["区块哈希"].includes(recovery.finalized_block.block_hash));
assert.equal(actual["链 ID"], "4663");
assert.equal(actual["最终区块"], "100");
assert.equal(actual["剩余流动性"], "0");
const flags = ["收据成功", "余额已对账", "授权已撤销"];
for (const name of flags) assert.equal(actual[name], "是");
for (const claimed of [true, false]) {
  assert.deepEqual(await change({...recovery, closes_exposure: claimed}), actual);
}
const denied = await change({
  ...recovery, closes_exposure: true, receipt_success: false, token_balances_reconciled: false,
  approvals_revoked: false, position_liquidity_after: 123,
});
for (const name of flags) assert.equal(denied[name], "否");
assert.equal(denied["剩余流动性"], "123");
const conflict = await change({...recovery, chain_id: 8453, position_liquidity_after: -1});
for (const name of ["链 ID", "最终区块", "区块哈希", "剩余流动性"]) {
  assert.equal(conflict[name], "未知");
}
for (const bad of [null, {recovery_ready: true}, {
  receipt_success: "false", token_balances_reconciled: 1, approvals_revoked: [],
  position_liquidity_after: "0", recovery_transaction_hash: "<script>",
  chain_id: "4663", finalized_block: {number: true, block_hash: "<script>"},
}]) {
  const unknown = await change(bad);
  for (const name of [...flags, "恢复交易哈希", "链 ID", "最终区块", "区块哈希", "剩余流动性"]) {
    assert.equal(unknown[name], "未知", name);
  }
}
const stale = loadHaltProofs();
await read({...fixtures, items: [], total: 0});
reply(fixtures);
await stale;
const message = () => $("halt-table").children[0].children[1].children[0].children[0].textContent;
assert.match(message(), /无恢复证明/);
await read({...fixtures, total: 2});
assert.match(message(), /读取失败/);
""",
    )
