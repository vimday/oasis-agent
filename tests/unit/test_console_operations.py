"""Exercise the installed operation handlers with delayed, synthetic HTTP responses."""

import shutil
import subprocess
from pathlib import Path

_STATIC = Path(__file__).parents[2] / "src/oasis_agent/server/static"
_HARNESS = r"""
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {wireOperations, loadCampaigns, loadConfiguration, loadApprovals} from "./operations.js";

const elements = new Map(), actions = new Map(), requests = [];
function element() {
  const listeners = new Map();
  return {
    value: "", textContent: "", innerHTML: "", checked: false, disabled: false,
    addEventListener(name, fn) {
      if (!listeners.has(name)) listeners.set(name, []);
      listeners.get(name).push(fn);
    },
    fire(name) { for (const fn of listeners.get(name) ?? []) fn(); },
    appendChild() {}, replaceChildren() {},
  };
}
function $(id) {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
}
globalThis.document = {getElementById: $, querySelector: $, querySelectorAll: () => [],
  createElement: element,
  createDocumentFragment: element};
globalThis.window = {confirm: () => false};
globalThis.fetch = (path, options) => new Promise(resolve => {
  requests.push({path, body: options.body && JSON.parse(options.body),
    reply(data, status = 200) { resolve(Response.json(data, {status})); }});
});
const flush = () => new Promise(resolve => setImmediate(resolve));
function take(suffix) {
  const index = requests.findIndex(request => request.path.endsWith(suffix));
  assert.notEqual(index, -1, JSON.stringify(requests.map(request => request.path)));
  return requests.splice(index, 1)[0];
}
function head(name, revision = 1) {
  return {name, kind: "spot", mode: "shadow", execution_eligible: false,
    desired_revision: revision, applied_revision: 1, status: "idle", run: null,
    configuration_plan: {execution_eligible: false, revision: 1},
    document: JSON.stringify({policy: name + "-policy", kind: "spot", mode: "shadow",
      cycles: 5, timeout_seconds: 900, events: false})};
}
function listing(item) {
  return {items: [item], rpc_profiles: [], input_sources: [], max_active: 4,
    execution_eligible: false};
}
const snapshot = name => ({execution_eligible: false, status: "retained",
  document: JSON.stringify({status: "retained", execution_eligible: false, items: [name]})});
const act = (name, button = {}) => actions.get(name)(button);
const select = name => act("campaign-select", {dataset: {name}});
async function selected(name) {
  select(name);
  take("/" + name).reply(head(name));
  await flush();
  take("/" + name + "/snapshot").reply(snapshot(name));
  await flush();
}
function edit(id, value) {
  $(id).value = value;
  $(id).fire("input");
}
const register = (name, fn) => actions.set(name, fn);
wireOperations(register, register);
"""


def _exercise(script: str) -> None:
    node = shutil.which("node")
    assert node, "Node.js is required"
    result = subprocess.run(
        [node, "--input-type=module", "-e", _HARNESS + script + '\nclearTimeout($("toast")._t);'],
        cwd=_STATIC,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_campaign_selection_discards_stale_heads_and_clears_failed_snapshots():
    _exercise(
        r"""
select("old");
const old = take("/old");
await selected("new");
old.reply(head("old"));
await flush();
assert.equal($("campaign-name").value, "new");
assert.match($("campaign-output").textContent, /"new"/);
assert.equal($("campaign-discovery-options").hidden, true);
assert.match($("campaign-cycles-label").textContent, /千/);

select("slow");
take("/slow").reply(head("slow"));
await flush();
const late = take("/slow/snapshot");
select("broken");
take("/broken").reply(head("broken"));
await flush();
take("/broken/snapshot").reply({}, 422);
await flush();
late.reply(snapshot("slow"));
await flush();
assert.equal($("campaign-name").value, "broken");
assert.match($("campaign-output").textContent, /不可用|失败/);
assert.doesNotMatch($("campaign-output").textContent, /"new"|"slow"/);
"""
    )


def test_selection_and_runtime_refresh_preserve_unsaved_policy():
    _exercise(
        r"""
await selected("live");
select("other");
edit("campaign-policy", "draft");
take("/other").reply(head("other"));
await flush();
assert.equal($("campaign-policy").value, "draft");
assert.equal($("campaign-name").value, "live");
select("other"); // Declined discard confirmation.
act("campaign-start");
assert.equal(requests.length, 0);
act("campaign-stop");
take("/live/stop").reply(head("live"));
await flush();
take("/campaigns").reply(listing(head("live")));
await flush();
assert.equal($("campaign-policy").value, "draft");
act("campaign-apply");
assert.ok(!requests.some(request => request.path.endsWith("/apply")));
"""
    )


def test_post_completion_supersedes_inflight_reads_but_preserves_newer_edits():
    _exercise(
        r"""
await selected("alpha");
loadCampaigns();
const old = take("/campaigns");
edit("campaign-policy", "submitted");
act("campaign-save");
const save = take("/alpha/configuration");
assert.equal(save.body.expected_revision, 1);
assert.equal(JSON.parse(save.body.document).policy, "submitted");
edit("campaign-policy", "later");
save.reply(head("alpha", 2));
await flush();
take("/campaigns").reply(listing(head("alpha", 2)));
take("/alpha/snapshot").reply(snapshot("new"));
await flush();
old.reply(listing(head("alpha")));
await flush();
assert.equal($("campaign-policy").value, "later");
assert.match($("campaign-revision").textContent, /v2/);
assert.doesNotMatch($("campaign-revision").textContent, /最新 v1/);
act("campaign-save");
assert.equal(take("/alpha/configuration").body.expected_revision, 2);
"""
    )


def test_failed_campaign_listing_invalidates_pending_snapshot_and_applied_version():
    _exercise(
        r"""
select("demo");
take("/demo").reply(head("demo"));
await flush();
const late = take("/demo/snapshot");
const listingRequest = loadCampaigns();
take("/campaigns").reply({}, 503);
await listingRequest;
late.reply(snapshot("old"));
await flush();
assert.doesNotMatch($("campaign-output").textContent, /"old"/);
assert.equal($("campaign-policy").value, "demo-policy");
act("campaign-start");
assert.equal(requests.length, 0);
"""
    )


def test_configuration_validation_expires_on_edits_and_failed_capability_read():
    _exercise(
        r"""
$("configuration-kind").value = "spot";
const document = '{"amount":9007199254740993}';
const result = {schema: "oasis.server.configuration-validation.v1", kind: "spot", document,
  execution_eligible: false, applied: false, filename: "spot-agent-config.json",
  digest: createHash("sha256").update(document).digest("hex")};
const button = {}, download = $("configuration-download");
edit("configuration-document", document);
const pending = act("configuration-validate", button);
edit("configuration-document", "edited");
edit("configuration-document", document);
take("/validate").reply(result);
await pending;
await flush();
assert.equal(download.disabled, true);
const valid = act("configuration-validate", button);
take("/validate").reply(result);
await valid;
await flush();
assert.equal(download.disabled, false);
const failed = loadConfiguration();
take("/configuration").reply({}, 422);
await failed;
assert.equal(download.disabled, true);
act("configuration-template");
assert.equal($("configuration-document").value, document);
const invalid = act("configuration-validate", button);
take("/validate").reply({...result, execution_eligible: true});
await invalid;
assert.equal(download.disabled, true);
const tampered = act("configuration-validate", button);
take("/validate").reply({...result, document: "{}"});
await tampered;
assert.equal(download.disabled, true);
"""
    )


def test_approval_preserves_large_row_id_and_rejects_invalid_identifiers():
    _exercise(
        r"""
const confirm = id => act("confirm-approval", {dataset: {gate: "wp0_correctness", id}});
confirm("9007199254740993");
take("/approval/9007199254740993/confirm");
for (const id of ["-1", "0", "1/2", "1e3", "2.1", "new"]) confirm(id);
assert.equal(requests.length, 0);
"""
    )


def test_approval_submission_keeps_next_reason_and_refreshes_after_pending_read():
    _exercise(
        r"""
loadApprovals();
const old = take("/p2/gates");
$("approval-gate").value = "wp0_correctness";
$("approval-reason").value = "first";
act("request-approval");
const request = take("/approval?reason=first");
$("approval-reason").value = "next";
request.reply({status: "pending"});
await flush();
assert.equal($("approval-reason").value, "next");
take("/p2/gates").reply({items: []});
old.reply({}, 422);
await flush();
"""
    )


def test_run_controls_track_token_locally_and_ignore_reads_before_stop():
    _exercise(
        r"""
const start = $('[data-action="trigger-run"]');
const stop = {dataset: {runId: "sample", status: "running"}, disabled: true};
globalThis.document.querySelectorAll = () => [stop];
const caps = loadConfiguration();
take("/configuration").reply({schema:"oasis.server.configuration.v1", templates: {},
  shadow_start_available:true, shadow_stop_available:true, execution_eligible:false});
await caps;
assert.ok(start.disabled && stop.disabled);
edit("ops-token", "synthetic");
assert.equal(requests.length, 0);
assert.ok(!start.disabled && !stop.disabled);
const {loadRuns} = await import("./operations.js");
const poll = loadRuns();
const old = take("/runs?limit=20");
const stopping = act("stop-run", stop);
edit("ops-token", "new");
assert.ok(stop.disabled);
take("/sample/stop").reply({status:"stopped", run_id:"sample", schema:"oasis.server.run.v1"});
await flush();
take("/runs?limit=20").reply({schema:"oasis.server.runs.v1", items:[]});
await stopping;
old.reply({}, 503);
await poll;
edit("ops-token", "");
assert.ok(stop.disabled && start.disabled);
assert.equal(requests.length, 0);
"""
    )
