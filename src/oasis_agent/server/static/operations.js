import { $, apiGet, apiPost, esc, short, fmtTime, parseJsonExact, state, toast, badgeHtml, renderTable } from "./core.js";

let runTriggerPending = false;
let runCapabilities = null;
let runsGeneration = 0;
const stoppingRuns = new Set();

// A token change should affect visible controls immediately, without fetching
// templates on each keystroke. Only the server can authenticate the token.
function updateRunControls() {
  document.querySelector('[data-action="trigger-run"]').disabled =
    runTriggerPending || !state.token || runCapabilities?.shadow_start_available !== true;
  for (const button of document.querySelectorAll('[data-action="stop-run"]')) {
    button.disabled = !state.token || runCapabilities?.shadow_stop_available !== true ||
      button.dataset.status === "stopping" || stoppingRuns.has(button.dataset.runId);
  }
}

async function triggerRun(button) {
  if (button.disabled || runTriggerPending) return;
  runTriggerPending = true;
  button.disabled = true;
  try {
    const r = await apiPost("/api/v1/runs/shadow");
    toast("运行已排队: " + r.run_id);
    await loadRuns({fresh: true});
  } catch { /* toast */ }
  finally { runTriggerPending = false; updateRunControls(); }
}

async function stopRun(button) {
  const id = button.dataset.runId;
  if (button.disabled || stoppingRuns.has(id)) return;
  stoppingRuns.add(id);
  button.disabled = true;
  try {
    const result = await apiPost(`/api/v1/runs/${encodeURIComponent(id)}/stop`);
    if (result.schema !== "oasis.server.run.v1" || result.run_id !== id) throw new Error("run mismatch");
    toast(result.status === "stopped" ? "观测进程已停止" : "停止请求已接受，等待进程退出");
  } catch {
    toast("停止结果未确认，请核对观测进程状态", true);
  } finally {
    await loadRuns({fresh: true});
    stoppingRuns.delete(id);
    updateRunControls();
  }
}

let campaignHead = null;
let snapshotOwner = null;
let listingGeneration = 0;
let selectionGeneration = 0;
let editGeneration = 0;
let campaignMutation = false;
let campaignEditorDirty = false;

function markCampaignEdited() {
  editGeneration++;
  campaignEditorDirty = true;
  if (campaignHead && campaignHead.name !== $("campaign-name").value) {
    snapshotOwner = null;
    $("campaign-output").textContent = "任务 ID 已更改，尚未载入任务快照";
    $("campaign-revision").textContent = "当前任务 ID 未验证";
  }
}

function campaignKindChanged() {
  const launch = $("campaign-kind").value === "launch";
  const archive = $("campaign-kind").value === "archive";
  const market = $("campaign-kind").value === "market" || archive;
  const spot = $("campaign-kind").value === "spot";
  $("campaign-launch-fields").hidden = !(launch || market);
  $("campaign-wallet").hidden = !launch;
  $("campaign-wallet-label").hidden = !launch;
  $("campaign-lp-fields").hidden = launch || (market && !archive);
  $("campaign-source").hidden = archive || spot;
  $("campaign-source-label").hidden = archive || spot;
  $("campaign-discovery-options").hidden = !launch;
  $("campaign-cycles-label").textContent = spot ? "全程调用预算（千次，OKX + GMGN，1–200）"
    : archive ? "本次最多片段（1–1,000）" : "本次最多周期（1–10,000）";
}

function updateCampaignOptions(id, items) {
  const select = $(id);
  const selected = select.value;
  const missing = selected && !items.includes(selected);
  const markup = '<option value="">请选择</option>'
    + items.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join("")
    + (missing ? `<option disabled value="${esc(selected)}">${esc(selected)}（未配置）</option>` : "");
  if (select.innerHTML !== markup) {
    select.innerHTML = markup;
    select.value = selected;
  }
}

async function loadCampaigns({fresh = false} = {}) {
  const generation = ++listingGeneration;
  try {
    const data = await apiGet("/api/v1/campaigns", {fresh});
    if (generation !== listingGeneration) return;
    if (data.execution_eligible !== false || !Array.isArray(data.items)) throw new Error("任务列表不完整");
    $("campaign-capabilities").textContent = "可运行：LP 市场分析 / 可恢复历史采集 / LP Shadow / Launch Observe / 自主交易影子 · 最多 " + data.max_active
      + " 个并行任务 · 实盘阻断：独立签名服务及目标发布门禁未通过";
    updateCampaignOptions("campaign-primary", data.rpc_profiles.map(x => x.name));
    updateCampaignOptions("campaign-secondary", data.rpc_profiles.map(x => x.name));
    updateCampaignOptions("campaign-source", data.input_sources);
    renderTable("campaign-table", ["任务", "模式", "已保存", "已应用", "本次运行版本", "状态", "编辑"],
      data.items.map(x => [esc(x.name), esc(x.mode), esc(x.desired_revision), esc(x.applied_revision ?? "–"),
        esc(x.run?.revision ?? "–"), badgeHtml(x.status),
        `<button class="action" type="button" data-action="campaign-select" data-name="${esc(x.name)}">查看 / 编辑</button>`]), "尚无独立任务");
    if (campaignHead && campaignHead.name === $("campaign-name").value) {
      const current = data.items.find(x => x.name === campaignHead.name);
      acceptCampaign(campaignHead.name, current);
      if (snapshotOwner && (snapshotOwner.run?.run_id !== current.run?.run_id
          || snapshotOwner.applied_revision !== current.applied_revision)) {
        snapshotOwner = null;
        $("campaign-output").textContent = "运行或已应用版本已变更，请重新载入任务快照";
      }
    }
  } catch {
    if (generation !== listingGeneration) return;
    $("campaign-capabilities").textContent = "运行管理不可用，请检查服务状态";
    renderTable("campaign-table", [], [], "任务状态未验证");
    if (campaignHead) {
      snapshotOwner = null;
      campaignHead = {...campaignHead, applied_revision: null};
      $("campaign-revision").textContent = "任务状态未验证，编辑内容已保留";
      $("campaign-output").textContent = "任务输出不可用";
    }
  }
}

function populateEditor(head) {
  const spec = parseJsonExact(head.document); // The policy remains an unparsed string.
  if (spec.kind !== head.kind || spec.mode !== head.mode || typeof spec.policy !== "string") {
    throw new Error("任务配置与所选版本不一致");
  }
  campaignEditorDirty = false;
  $("campaign-name").value = head.name;
  $("campaign-kind").value = spec.kind;
  $("campaign-wallet").value = spec.wallet || "";
  $("campaign-primary").value = spec.rpc_primary || "";
  $("campaign-secondary").value = spec.rpc_secondary || "";
  $("campaign-source").value = spec.input_source || "";
  $("campaign-cycles").value = spec.cycles;
  $("campaign-timeout").value = spec.timeout_seconds;
  $("campaign-policy").value = spec.policy;
  $("campaign-discovery").value = spec.discovery_from_block ?? "";
  $("campaign-events").checked = spec.events;
  $("campaign-apply-revision").value = head.desired_revision;
  campaignKindChanged();
}

function acceptCampaign(name, head, {updateBase = false, replaceEditor = false} = {}) {
  if (head?.name !== name || head.execution_eligible !== false || !Number.isSafeInteger(head.desired_revision)
      || head.desired_revision < 1 || head.desired_revision > 10000
      || (campaignHead?.name === name && head.desired_revision < campaignHead.desired_revision)
      || (head.applied_revision !== null && (!Number.isSafeInteger(head.applied_revision)
        || head.applied_revision < 1 || head.applied_revision > head.desired_revision))) {
    throw new Error("无法核验任务版本");
  }
  if (replaceEditor) populateEditor(head);
  // Only selection and a confirmed save advance the editor's optimistic base.
  const base = updateBase ? head.desired_revision : campaignHead.desired_revision;
  campaignHead = {name, desired_revision: base, applied_revision: head.applied_revision};
  $("campaign-revision").textContent = "编辑基于 v" + base + " · 后端最新 v" + head.desired_revision
    + " · 已应用 " + (head.applied_revision ?? "无") + " · " + head.status;
}

async function loadSnapshot(head) {
  snapshotOwner = head;
  const output = $("campaign-output");
  output.textContent = "正在读取任务快照…";
  try {
    const path = `/api/v1/campaigns/${encodeURIComponent(head.name)}/snapshot`;
    const snapshot = await apiGet(path, {fresh: true});
    if (snapshotOwner !== head) return;
    if (snapshot.execution_eligible !== false || typeof snapshot.document !== "string" || !snapshot.document) {
      throw new Error("任务快照不完整");
    }
    output.textContent = "任务 " + head.name + " · 读取时状态：" + head.status + "\n"
      + (head.run?.stdout_tail || "") + "\n" + (head.run?.stderr_tail || "")
      + "\n配置计划（不代表实盘许可）：\n" + JSON.stringify(head.configuration_plan, null, 2) + "\n" + snapshot.document;
  } catch {
    if (snapshotOwner === head) output.textContent = "任务快照读取失败，旧证据已清除";
  }
}

async function selectCampaign(name) {
  if (campaignEditorDirty && !window.confirm("载入任务将丢弃未保存的编辑。继续载入？")) return;
  const generation = ++selectionGeneration, edits = editGeneration;
  snapshotOwner = null;
  $("campaign-output").textContent = "正在读取任务…";
  try {
    const head = await apiGet(`/api/v1/campaigns/${encodeURIComponent(name)}`, {fresh: true});
    if (generation !== selectionGeneration) return;
    if (edits !== editGeneration) {
      $("campaign-output").textContent = "读取期间已修改配置，未替换编辑内容";
      return;
    }
    acceptCampaign(name, head, {updateBase: true, replaceEditor: true});
    $("campaign-result").textContent = "已载入任务 " + name;
    await loadSnapshot(head);
  } catch {
    if (generation === selectionGeneration) {
      $("campaign-output").textContent = "任务读取失败，旧证据已清除";
      $("campaign-result").textContent = "未能载入 " + name + "，已保留原编辑内容";
    }
  }
}

function campaignInteger(id, min, max) {
  const raw = $(id).value;
  if (!/^[0-9]+$/.test(raw)) throw new Error("请输入整数：" + id);
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value < min || value > max) throw new Error("数值超出范围：" + id);
  return value;
}

async function campaignAction(action) {
  if (campaignMutation) return;
  campaignMutation = true;
  const name = $("campaign-name").value, edits = editGeneration;
  const generation = ++selectionGeneration;
  try {
    if (!/^[a-z][a-z0-9_-]{0,63}$/.test(name)) throw new Error("任务 ID 需为小写英文、数字、下划线或短横线，并以字母开头");
    const base = `/api/v1/campaigns/${encodeURIComponent(name)}`;
    let head;
    if (action === "save") {
      const kind = $("campaign-kind").value;
      const spec = {kind, mode: kind === "lp" || kind === "spot" ? "shadow" : "observe", policy: $("campaign-policy").value,
        timeout_seconds: campaignInteger("campaign-timeout", 10, kind === "spot" ? 345600 : 86400)};
      if (kind === "market" || kind === "archive") {
        Object.assign(spec, {rpc_primary: $("campaign-primary").value, rpc_secondary: $("campaign-secondary").value});
        if (kind === "archive") spec.cycles = campaignInteger("campaign-cycles", 1, 1000);
      } else if (kind === "launch") {
        Object.assign(spec, {wallet: $("campaign-wallet").value.toLowerCase(), rpc_primary: $("campaign-primary").value,
          rpc_secondary: $("campaign-secondary").value, events: $("campaign-events").checked});
        if ($("campaign-discovery").value) spec.discovery_from_block = campaignInteger("campaign-discovery", 0, Number.MAX_SAFE_INTEGER);
      } else if (kind === "spot") {
        // cycles = provider-call budget in thousands (OKX + GMGN, whole run).
        spec.cycles = campaignInteger("campaign-cycles", 1, 200);
      } else Object.assign(spec, {input_source: $("campaign-source").value, cycles: campaignInteger("campaign-cycles", 1, 10000)});
      head = await apiPost(base + "/configuration", {expected_revision: campaignHead?.name === name ? campaignHead.desired_revision : 0,
        document: JSON.stringify(spec)});
    } else {
      if (!campaignHead || campaignHead.name !== name) throw new Error("请先保存或选择任务");
      if (action !== "stop" && campaignEditorDirty) throw new Error("编辑内容尚未保存，请先保存新版本或重新载入任务");
      if (action === "apply") head = await apiPost(base + "/apply", {expected_revision: campaignHead.desired_revision,
        revision: campaignInteger("campaign-apply-revision", 1, campaignHead.desired_revision)});
      if (action === "start") {
        if (!campaignHead.applied_revision) throw new Error("请先应用一个已保存版本");
        head = await apiPost(base + "/start", {revision: campaignHead.applied_revision, request_id: crypto.randomUUID().replaceAll("-", "")});
      }
      if (action === "stop") head = await apiPost(base + "/stop");
    }
    // The POST already returns the authoritative head. A pre-write GET cannot
    // refresh it, and edits made after submission must remain unsaved.
    loadCampaigns({fresh: true});
    if (generation !== selectionGeneration || name !== $("campaign-name").value) return;
    acceptCampaign(name, head, {updateBase: action === "save", replaceEditor: action === "save" && edits === editGeneration});
    $("campaign-result").textContent = {save:"配置已保存，需应用后才用于启动", apply:"版本已应用，下次启动将使用该版本",
      start:"启动已受理；历史采集将从该版本的已完成片段和原预算继续", stop:"停止请求已受理，等待进程退出"}[action];
    if (campaignEditorDirty) $("campaign-result").textContent += " · 当前编辑尚未保存";
    loadSnapshot(head);
  } catch (error) {
    if (generation === selectionGeneration) {
      $("campaign-result").textContent = error.detail || error.message || "操作失败，请刷新状态";
    }
  } finally { campaignMutation = false; }
}

async function saveCampaignRpc() {
  const name = $("campaign-rpc-name").value;
  const url = $("campaign-rpc-url").value;
  $("campaign-rpc-url").value = "";
  try {
    await apiPost(`/api/v1/campaigns/rpc/${encodeURIComponent(name)}`, {url});
    await loadCampaigns({fresh: true});
    $("campaign-result").textContent = "RPC 已保存到当前服务内存；已有运行保持原端点";
  } catch { $("campaign-result").textContent = "RPC 未保存，请检查名称和 URL"; }
}

let configurationTemplates = {};
let validatedConfiguration = null;
let configurationGeneration = 0;
async function loadConfiguration() {
  try {
    const info = await apiGet("/api/v1/configuration");
    if (info.schema !== "oasis.server.configuration.v1" || info.execution_eligible !== false || !info.templates) throw new Error("配置能力未验证");
    configurationTemplates = info.templates;
    runCapabilities = info;
    $("configuration-capabilities").textContent = "兼容命令启停：" + (info.shadow_start_available ? "已配置，需操作 Token" : "未配置")
      + " · 此高级入口仅校验/导出；任务配置请使用上方独立任务管理";
  } catch {
    runCapabilities = null;
    configurationTemplates = {};
    invalidateConfiguration("后端能力未验证，需要重新校验");
    $("configuration-capabilities").textContent = "后端能力读取失败，启动不可用";
  }
  updateRunControls();
}

function invalidateConfiguration(message = "配置已更改，需要重新校验") {
  configurationGeneration++;
  validatedConfiguration = null;
  $("configuration-download").disabled = true;
  $("configuration-result").textContent = message;
}

async function validateConfiguration(button) {
  if (button.disabled) return;
  button.disabled = true;
  invalidateConfiguration("正在校验配置…");
  const generation = configurationGeneration;
  const kind = $("configuration-kind").value;
  const document = $("configuration-document").value;
  try {
    const result = await apiPost("/api/v1/configuration/validate", {kind, document});
    if (result.schema !== "oasis.server.configuration-validation.v1" || result.kind !== kind
        || result.applied !== false || result.execution_eligible !== false
        || typeof result.document !== "string" || !result.document
        || !/^[\w-]+\.(json|toml)$/.test(result.filename)) throw new Error("导出文件信息不完整");
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(result.document));
    const digest = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
    if (digest !== result.digest) throw new Error("导出摘要不符");
    if (generation !== configurationGeneration || kind !== $("configuration-kind").value
        || document !== $("configuration-document").value) return;
    validatedConfiguration = {...result, input: document};
    $("configuration-download").disabled = false;
    $("configuration-result").textContent = "校验通过，尚未应用。配置摘要：" + result.digest;
  } catch {
    if (generation === configurationGeneration) invalidateConfiguration("校验失败，不能下载配置");
  }
  finally { button.disabled = false; }
}

function downloadConfiguration() {
  if (!validatedConfiguration) return;
  if (validatedConfiguration.kind !== $("configuration-kind").value
      || validatedConfiguration.input !== $("configuration-document").value) {
    invalidateConfiguration();
    return;
  }
  const url = URL.createObjectURL(new Blob([validatedConfiguration.document], {type: "text/plain;charset=utf-8"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = validatedConfiguration.filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function loadRuns({fresh = false} = {}) {
  const generation = ++runsGeneration;
  try {
    const r = await apiGet("/api/v1/runs?limit=20", {fresh, quiet: true});
    if (generation !== runsGeneration) return;
    if (r.schema !== "oasis.server.runs.v1" || !Array.isArray(r.items)) throw new Error("invalid runs");
    const rows = r.items.map((x) => [
      `<button type="button" class="action" data-action="run-detail" data-id="${esc(x.run_id)}">${esc(short(x.run_id, 12))}</button>`,
      badgeHtml(x.status),
      esc(short(x.command_digest, 18)),
      esc(x.exit_code ?? "–"),
      esc(fmtTime(x.finished_at || x.created_at)),
      ["queued", "running", "stopping"].includes(x.status)
        ? `<button type="button" class="action" data-action="stop-run" data-run-id="${esc(x.run_id)}" data-status="${esc(x.status)}" disabled>停止观测</button>` : "–",
    ]);
    renderTable("runs-table", ["run_id", "状态", "command_digest", "exit", "时间", "控制"], rows, "无运行记录");
    updateRunControls();
  } catch {
    if (generation === runsGeneration) renderTable("runs-table", [], [], "读取失败，旧结果已清除");
  }
}

async function loadOps() {
  try {
    const r = await apiGet("/api/v1/ops?limit=50");
    const rows = r.items.map((o) => [
      esc(o.seq),
      esc(o.action),
      esc(o.actor),
      badgeHtml(o.result),
      esc(short(o.detail, 40)),
      esc(fmtTime(o.ts)),
    ]);
    renderTable("ops-table", ["seq", "action", "actor", "result", "detail", "ts"], rows, "无操作记录");
  } catch { renderTable("ops-table", [], [], "读取失败，旧结果已清除"); }
}

let approvalPending = false;
let approvalsGeneration = 0;

async function requestApproval() {
  if (approvalPending) return;
  const gate = $("approval-gate").value;
  const reason = $("approval-reason").value.trim();
  if (!reason) { toast("请填写审批理由"); return; }
  approvalPending = true;
  try {
    await apiPost(`/api/v1/p2/gates/${encodeURIComponent(gate)}/approval?reason=${encodeURIComponent(reason)}`);
    toast("审批请求已记录");
    if ($("approval-gate").value === gate && $("approval-reason").value.trim() === reason) {
      $("approval-reason").value = "";
    }
    loadApprovals({fresh: true});
  } catch { /* toast */ }
  finally { approvalPending = false; }
}

function validApprovalId(id) {
  return (typeof id === "string" || Number.isSafeInteger(id))
    && /^[1-9]\d{0,18}$/.test(id) && BigInt(id) <= 9223372036854775807n;
}

async function confirmApproval(button) {
  const {gate, id} = button.dataset;
  if (button.disabled || !validApprovalId(id)) return;
  button.disabled = true;
  try {
    await apiPost(`/api/v1/p2/gates/${encodeURIComponent(gate)}/approval/${id}/confirm`);
    toast("已由第二操作者确认");
    loadApprovals({fresh: true});
  } catch { button.disabled = false; }
}

async function loadApprovals({fresh = false} = {}) {
  const generation = ++approvalsGeneration;
  try {
    const r = await apiGet("/api/v1/p2/gates", {fresh});
    if (generation !== approvalsGeneration) return;
    const rows = r.items.map((a) => [
      esc(a.gate),
      badgeHtml(a.status),
      esc(a.requested_by),
      esc(short(a.requested_reason, 30)),
      esc(a.confirmed_by || "–"),
      a.status === "pending" && validApprovalId(a.id)
        ? `<button type="button" class="action" data-action="confirm-approval" data-gate="${esc(a.gate)}" data-id="${esc(a.id)}">确认</button>`
        : "–",
    ]);
    renderTable("approvals-table", ["gate", "状态", "请求人", "理由", "确认人", ""], rows, "无审批记录");
  } catch {
    if (generation === approvalsGeneration) renderTable("approvals-table", [], [], "读取失败，旧结果已清除");
  }
}


function loadTemplate(kind, target, changed) {
  const template = configurationTemplates[$(kind).value];
  if (!template) return toast("配置示例不可用，已保留原编辑内容", true);
  $(target).value = template;
  changed();
}

export function wireOperations(registerAction, registerForm) {
  const tokenInput = $("ops-token");
  tokenInput.value = state.token;
  tokenInput.addEventListener("input", () => {
    state.token = tokenInput.value;
    updateRunControls();
  });
  registerAction("trigger-run", triggerRun);
  registerAction("stop-run", stopRun);
  registerAction("configuration-template", () =>
    loadTemplate("configuration-kind", "configuration-document", invalidateConfiguration));
  registerAction("configuration-validate", validateConfiguration);
  registerAction("configuration-download", downloadConfiguration);
  registerAction("campaign-select", button => selectCampaign(button.dataset.name));
  registerAction("campaign-template", () =>
    loadTemplate("campaign-kind", "campaign-policy", markCampaignEdited));
  for (const action of ["save", "apply", "start", "stop"]) {
    registerAction("campaign-" + action, () => campaignAction(action));
  }
  registerAction("campaign-rpc-save", saveCampaignRpc);
  campaignKindChanged();
  $("campaign-kind").addEventListener("change", campaignKindChanged);
  for (const field of ["name", "kind", "wallet", "primary", "secondary", "source", "cycles",
    "timeout", "policy", "discovery", "events"]) {
    $("campaign-" + field).addEventListener("input", markCampaignEdited);
    $("campaign-" + field).addEventListener("change", markCampaignEdited);
  }
  $("configuration-document").addEventListener("input", () => invalidateConfiguration());
  $("configuration-kind").addEventListener("change", () => invalidateConfiguration());
  registerAction("confirm-approval", confirmApproval);
  registerForm("request-approval", requestApproval);
}

export { loadCampaigns, loadConfiguration, loadRuns, loadOps, loadApprovals };
