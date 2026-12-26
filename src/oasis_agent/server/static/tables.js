import { $, apiGet, esc, fmtInt, parseJsonExact, renderTable } from "./core.js";

let pageSize = 50;
export function setPageLimit(maximum) {
  if (!Number.isSafeInteger(maximum) || maximum < 1) throw new Error("无效的后端分页限制");
  pageSize = Math.min(50, maximum);
}

const pageSchemas = new Map([
  ["/api/v1/observations", "oasis.server-observations.v1"],
  ["/api/v1/decisions", "oasis.server.decisions.v1"],
  ["/api/v1/evidence", "oasis.server.evidence.v1"],
  ["/api/v1/journal/lp/events", "oasis.server.execution-events.v1"],
]);
const isDigest = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const healthSchema = "oasis.shadow-health.v1";
const decisionSchema = "oasis.shadow-lp-decision.v1";

function validShadowRecord(item, schema) {
  return item?.schema === schema && item.execution_eligible === false &&
    item.strategy_qualification === "unresolved" && typeof item.decision === "string" &&
    (schema !== decisionSchema || isDigest(item.health_digest));
}

function validPage(path, result, offset, limit) {
  if (!pageSchemas.has(path) || result?.schema !== pageSchemas.get(path) ||
      !Number.isSafeInteger(result.total) || result.total < 0 || !Array.isArray(result.items) ||
      result.items.length !== Math.max(0, Math.min(limit, result.total - offset))) return false;

  // Evidence entries are individually content-checked. Only journal endpoints
  // attest to a verified chain covering the whole page.
  if (path === "/api/v1/evidence") {
    return (!Object.hasOwn(result, "integrity") || result.integrity === "verified") &&
      result.items.every(item => isDigest(item?.evidence_key) && isDigest(item.content_hash));
  }
  if (result.integrity !== "verified") return false;
  const execution = path === "/api/v1/journal/lp/events";
  const shadowSchema = path === "/api/v1/decisions" ? decisionSchema : healthSchema;
  if (execution && !isDigest(result.policy_hash)) return false;
  return result.items.every(item => Number.isSafeInteger(item?.seq) && item.seq > 0 &&
    isDigest(item.digest) && (execution
      ? item.policy_hash === result.policy_hash && typeof item.state === "string"
      : validShadowRecord(item, shadowSchema)));
}

// Each view owns its request generation. A slow earlier filter/page response
// cannot replace a newer selection; failures remove the old verified table.
export function createPagedView(name, path, {query = () => ({}), columns, row, onData = () => {}}) {
  let offset = 0, generation = 0, selection;
  const table = name + "-table", status = name + "-status", pager = name + "-pager";

  function invalidate() {
    ++generation;
    offset = 0;
    selection = undefined;
    if (activeDetail?.path.startsWith(path + "/")) invalidateDetail();
    $(table).setAttribute("aria-busy", "false");
    $(pager).replaceChildren();
    $(status).textContent = "读取失败、未配置或校验未通过";
    renderTable(table, columns, [], "数据不可用，旧记录已清除");
    onData([]);
  }

  return {
    invalidate,
    async load({reset = false, delta = 0, fresh = false} = {}) {
      const request = ++generation, limit = pageSize;
      $(status).textContent = "正在读取并校验…";
      $(table).setAttribute("aria-busy", "true");
      $(pager).replaceChildren();
      try {
        const params = new URLSearchParams({...query(), limit});
        const selected = params.toString();
        const next = reset || selected !== selection ? 0 : Math.max(0, offset + delta * limit);
        if (!Number.isSafeInteger(next)) throw new Error("无效的分页偏移");
        const changed = selected !== selection || next !== offset;
        if (changed) {
          renderTable(table, columns, [], "正在读取…");
          onData([]);
        }
        selection = selected;
        offset = next;
        params.set("offset", offset);
        // Never reuse a read that began before invalidation or a user refresh.
        const result = await apiGet(path + "?" + params, {fresh: fresh || reset || changed, quiet: true});
        if (request !== generation) return;
        if (!validPage(path, result, next, limit)) throw new Error("列表响应不完整");
        renderTable(table, columns, result.items.map(row), "暂无记录");
        onData(result.items);
        $(status).textContent = "本次读取成功 · " + new Date().toLocaleTimeString("zh-CN");
        const start = result.items.length ? next + 1 : 0;
        const end = result.items.length ? next + result.items.length : 0;
        $(pager).innerHTML =
          `<button type="button" class="action" data-action="page" data-page="${esc(name)}" data-delta="-1" ${next === 0 ? "disabled" : ""}>上一页</button>` +
          `<span>${fmtInt(start)}–${fmtInt(end)} / ${fmtInt(result.total)}</span>` +
          `<button type="button" class="action" data-action="page" data-page="${esc(name)}" data-delta="1" ${next + result.items.length >= result.total ? "disabled" : ""}>下一页</button>` +
          `<button type="button" class="action" data-action="page-reset" data-page="${esc(name)}">刷新到首页</button>`;
      } catch {
        if (request !== generation) return;
        invalidate();
        $(pager).innerHTML = `<button type="button" class="action" data-action="page-reset" data-page="${esc(name)}">重试</button>`;
      } finally {
        if (request === generation) $(table).setAttribute("aria-busy", "false");
      }
    },
  };
}

// The selected row and the server's detail must describe the same record.
// Keep the original document text for display, including full-width integers.
function detailContent(path, record, expectedDigest) {
  const matches = digest => isDigest(digest) && digest === expectedDigest;
  const sameDocument = value => typeof record.document === "string" &&
    JSON.stringify(parseJsonExact(record.document)) === JSON.stringify(value);
  switch (record.schema) {
    case "oasis.server.decision-detail.v1": {
      const {decision, linked_health} = record;
      if (validShadowRecord(decision, decisionSchema) && validShadowRecord(linked_health, healthSchema) &&
          path === "/api/v1/decisions/" + decision.seq && matches(decision.digest) &&
          linked_health.digest === decision.health_digest && linked_health.decision === decision.health &&
          sameDocument({decision, linked_health})) return {text: record.document};
      break;
    }
    case "oasis.server.evidence-detail.v1":
      if (path === "/api/v1/evidence/" + encodeURIComponent(record.record.evidence_key) &&
          matches(record.record.content_hash) && sameDocument(record.record)) {
        return {text: record.document};
      }
      break;
    case "oasis.research-desk-package.v1": {
      const labels = {verified: "已校验", blocked: "已阻塞", refused: "校验被拒"};
      if (path === "/api/v1/research/desk/packages/" + encodeURIComponent(record.package_id) &&
          record.execution_eligible === false && typeof record.status === "string" &&
          Object.hasOwn(labels, record.status) &&
          matches(record.package_sha256) && typeof record.document === "string" &&
          parseJsonExact(record.document).package_sha256 === record.package_sha256) {
        return {text: record.document, status: labels[record.status]};
      }
      break;
    }
    case "oasis.server.run-detail.v1":
      if (path === "/api/v1/runs/" + encodeURIComponent(record.run_id)) {
        return {text: JSON.stringify(record, null, 2)};
      }
      break;
    case "oasis.server.chain-pool.v1":
      if (path === "/api/v1/chains/" + record.data.chain_id + "/pool" &&
          record.data.rpc_chain_id === record.data.chain_id) {
        return {text: JSON.stringify(record, null, 2)};
      }
      break;
  }
  throw new Error("详情与请求不一致");
}

// Object identity also guards against an older request for the same path.
let activeDetail = null;
function invalidateDetail() {
  $("detail-title").textContent = activeDetail.title;
  $("detail-document").textContent = "记录不可用或校验失败";
  activeDetail = null;
}

export function reconcileDeskDetail(packages) {
  const prefix = "/api/v1/research/desk/packages/";
  if (!activeDetail?.path.startsWith(prefix)) return;
  const row = packages.find(pkg => activeDetail.path === prefix + encodeURIComponent(pkg.package_id));
  if (!row || !isDigest(row.package_sha256) || row.package_sha256 !== activeDetail.digest ||
      (activeDetail.status !== null && row.status !== activeDetail.status)) {
    invalidateDetail();
    return;
  }
  // The snapshot may have completed while the document itself was in flight.
  activeDetail.status = row.status;
}

export async function showDetail(title, path, expectedDigest) {
  const request = {title, path, digest: expectedDigest, status: null};
  const dialog = $("record-dialog");
  activeDetail = request;
  $("detail-title").textContent = title;
  $("detail-document").textContent = "正在读取…";
  if (!dialog.open) dialog.showModal();
  try {
    const record = await apiGet(path, {fresh: !path.startsWith("/api/v1/chains/"), quiet: true});
    if (request !== activeDetail || !dialog.open) return;
    if (request.status !== null && record.status !== request.status) return invalidateDetail();
    const {text, status} = detailContent(path, record, expectedDigest);
    if (status) {
      request.status = record.status;
      $("detail-title").textContent = title + " · " + status;
    }
    $("detail-document").textContent = text;
  } catch {
    if (request === activeDetail && dialog.open) invalidateDetail();
  }
}

// Recovery events serialize the recorded facts. A journal state alone cannot
// establish the current exposure of an account.
const proofColumns = [
  "意图哈希", "日志状态", "恢复交易哈希", "收据成功", "余额已对账", "授权已撤销",
  "剩余流动性", "链 ID", "最终区块", "区块哈希",
];

function recoveryRow(event) {
  const proof = event?.recovery;
  const block = proof?.finalized_block;
  const flag = value => value === true ? "是" : value === false ? "否" : "未知";
  const hash = (value, prefix = "0x") =>
    typeof value === "string" && value.startsWith(prefix) && isDigest(value.slice(prefix.length))
      ? `<span class="digest">${esc(value)}</span>` : "未知";
  const unsigned = value => Number.isSafeInteger(value) && value >= 0 ? String(value) : "未知";
  const sameChain = Number.isSafeInteger(proof?.chain_id) && proof.chain_id > 0 &&
    block?.chain_id === proof.chain_id;
  return [
    hash(event?.intent_hash, ""),
    typeof event?.state === "string" && /^[a-z_]+$/.test(event.state) ? esc(event.state) : "未知",
    hash(proof?.recovery_transaction_hash),
    flag(proof?.receipt_success),
    flag(proof?.token_balances_reconciled),
    flag(proof?.approvals_revoked),
    unsigned(proof?.position_liquidity_after),
    sameChain ? String(proof.chain_id) : "未知",
    sameChain ? unsigned(block.number) : "未知",
    sameChain ? hash(block.block_hash) : "未知",
  ];
}

let proofGeneration = 0;
export async function loadHaltProofs() {
  const request = ++proofGeneration;
  try {
    const result = await apiGet("/api/v1/p2/halt-proofs", {fresh: true, quiet: true});
    if (request !== proofGeneration) return;
    if (result?.schema !== "oasis.server.halt-proofs.v1" || !Array.isArray(result.items) ||
        result.total !== result.items.length) throw new Error("恢复证明列表不完整");
    renderTable("halt-table", proofColumns, result.items.map(recoveryRow), "无恢复证明");
  } catch {
    if (request === proofGeneration) renderTable("halt-table", proofColumns, [], "读取失败，旧结果已清除");
  }
}
