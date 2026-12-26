
"use strict";

/* =====================================================================
 * Oasis Agent · Observation Console
 *
 * Shared transport, formatting and rendering for the dependency-free console:
 *
 *   utilities -> formatters -> api client -> renderers
 *              -> view registry -> navigation
 *              -> websocket / polling -> action & form registries
 *
 * Extensibility contract: adding a console section means (1) adding the tab
 * markup and (2) registering a view (plus any actions/forms). The core never
 * changes. Every dynamic value is escaped before entering the DOM; only
 * whitelisted helpers may emit markup.
 * ===================================================================== */

/* ---------- constants ---------- */
const FETCH_TIMEOUT_MS = 15000;
const POLL_SECONDS = 30;
const WS_RECONNECT_MS = 5000;
const RETRY_BASE_MS = 400;
const RETRY_MAX_MS = 3200;
const RETRY_ATTEMPTS = 2;
const TOKEN_STORAGE_KEY = "oasis_ops_token";
const CHART_MAX_POINTS = 80;

/* ---------- tiny DOM / string helpers ---------- */
const $ = (id) => document.getElementById(id);
const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ESCAPES[c]);
}

function short(value, n) {
  const s = String(value == null ? "" : value);
  return s.length > n ? s.slice(0, n) + "…" : s;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/* Debounce a function; only the trailing invocation runs. */
function debounce(fn, waitMs) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => { timer = null; fn(...args); }, waitMs);
  };
}

/* ---------- Intl formatters (locale-aware, cached) ---------- */
const dateTimeFmt = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" });
const numberFmt = new Intl.NumberFormat("zh-CN");

function fmtTime(value) {
  const ts = typeof value === "number" ? value * 1000 : Date.parse(String(value ?? ""));
  const date = new Date(ts);
  return Number.isNaN(date.getTime()) ? "–" : dateTimeFmt.format(date);
}

function fmtInt(value) {
  if (typeof value === "string" && /^-?\d+$/.test(value)) return numberFmt.format(BigInt(value));
  const n = Number(value);
  return value != null && Number.isSafeInteger(n) ? numberFmt.format(n) : String(value ?? "–");
}

// The reviver's source is the original JSON token, before IEEE-754 rounding.
// Fail closed on unsafe numeric values in browsers without source context.
function parseJsonExact(text) {
  return JSON.parse(text, (_key, value, context) => {
    if (typeof value !== "number") return value;
    if (Number.isSafeInteger(value)) return value;
    if (context?.source && /^-?\d+$/.test(context.source)) return context.source;
    if (!Number.isFinite(value) || Number.isInteger(value)) {
      throw new RangeError("inexact numeric response");
    }
    return value;
  });
}

function gateState(gate, asOf) {
  const expiry = Date.parse(gate.expires_at), evaluated = Date.parse(asOf);
  if (!Number.isFinite(expiry) || !Number.isFinite(evaluated)) return "unresolved";
  return expiry <= evaluated ? "expired" : gate.status;
}

/* ---------- app state (single mutable holder) ---------- */
const state = {
  token: "",
  chartItems: [],
  chainProbes: new Map(),
  ws: null,
  pollTimer: null,
  chartPending: false,
};

/* ---------- toast ---------- */
function toast(message, error) {
  const node = $("toast");
  node.textContent = message;
  node.className = "toast show" + (error ? " error" : "");
  clearTimeout(node._t);
  node._t = setTimeout(() => { node.className = "toast"; }, 4200);
}

/* ---------- api client (bounded retry with exponential backoff) ---------- */
class ApiError extends Error {
  constructor(status, detail, code) {
    super("http " + status);
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

// Count decompressed bytes even when Content-Length is missing or misleading.
async function readJson(response, limit) {
  const reader = response.body?.getReader();
  if (!reader) throw new TypeError("missing response body");
  const decoder = new TextDecoder("utf-8", {fatal: true});
  const chunks = [];
  let remaining = limit;
  try {
    if (Number(response.headers.get("Content-Length")) > limit) throw new RangeError("response too large");
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      remaining -= value.byteLength;
      if (remaining < 0) throw new RangeError("response too large");
      chunks.push(decoder.decode(value, {stream: true}));
    }
    chunks.push(decoder.decode());
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
  return parseJsonExact(chunks.join(""));
}

async function api(path, { method = "GET", body, quiet = false, authorize = false } = {}, attempt = 0) {
  if (typeof path !== "string" || !path.startsWith("/api/v1/") ||
      new URL(path, "https://console.invalid").pathname !== path.split("?")[0]) {
    throw new TypeError("invalid console API path");
  }
  // A GET probe can spend provider quota. Only retry transient transport
  // failures on local reads, never probes, writes or server integrity errors.
  const retryable = method === "GET" && !path.startsWith("/api/v1/chains/") && attempt < RETRY_ATTEMPTS;
  const retry = async () => {
    await sleep(Math.min(RETRY_BASE_MS * 2 ** attempt, RETRY_MAX_MS));
    return api(path, {method, body, quiet, authorize}, attempt + 1);
  };
  const headers = { "Accept": "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (authorize && state.token && method === "POST") headers["Authorization"] = "Bearer " + state.token;
  let res;
  try {
    res = await fetch(path, {
      method, body, headers, cache: "no-store", credentials: "omit", redirect: "error",
      mode: "same-origin", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });
  } catch (err) {
    if (retryable) return retry();
    if (!quiet) toast(err?.name === "TimeoutError" ? "请求超时" : "网络错误", true);
    throw err;
  }
  if (retryable && [502, 504].includes(res.status)) {
    await res.body?.cancel().catch(() => {});
    return retry();
  }
  if (!res.ok) {
    const error = await readJson(res, 64 * 1024).catch(() => ({}));
    const detail = typeof error?.detail === "string" ? error.detail : "";
    if (!quiet) toast(res.status === 401 ? "未授权，请检查操作 Token" : "请求失败 " + (detail || res.status), true);
    throw new ApiError(res.status, detail, typeof error?.code === "string" ? error.code : "");
  }
  return readJson(res, 16 * 1024 * 1024);
}

// Share only in-flight reads. Settled values are never cached: the next read
// must recheck server integrity and freshness. Writes always remain separate.
const pendingReads = new Map();
function apiGet(path, {fresh = false, quiet = false} = {}) {
  if (!fresh && pendingReads.has(path)) return pendingReads.get(path);
  const pending = api(path, {quiet}).finally(() => {
    if (pendingReads.get(path) === pending) pendingReads.delete(path);
  });
  pendingReads.set(path, pending);
  return pending;
}
const apiPost = (path, body = {}) => api(path, { method: "POST", authorize: true, body: JSON.stringify(body) });

// Research imports retain the original decimal tokens and never receive the operator token.
function scoreResearch(kind, body) {
  if (kind !== "token" && kind !== "batch") throw new TypeError("unknown scoring endpoint");
  return api(`/api/v1/research/${kind}-score`, {method: "POST", body, quiet: true});
}

/* ---------- status badges ---------- */
const BADGE_MAP = {
  expired: ["b-red", "已过期"],
  pass: ["b-green", "通过"], fail: ["b-red", "未过"], unresolved: ["b-amber", "未决"],
  HOLD: ["b-green", "HOLD"], HALT: ["b-red", "HALT"], hold: ["b-green", "hold"], halt: ["b-red", "halt"],
  running: ["b-amber", "运行中"], succeeded: ["b-green", "成功"], failed: ["b-red", "失败"], queued: ["b-gray", "排队"],
  stopping: ["b-amber", "停止中"], stopped: ["b-gray", "已停止"],
  pending: ["b-amber", "待确认"], approved: ["b-green", "已确认"],
};

function badgeHtml(status) {
  const [cls, label] = Object.hasOwn(BADGE_MAP, status) ? BADGE_MAP[status] : ["b-gray", status];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

function setBadge(node, text, tone) {
  node.textContent = text;
  node.className = "badge " + tone;
}

/* ---------- renderers (DocumentFragment batching) ---------- */

/* Rebuild a table from column labels and pre-escaped cell markup. Cells may
 * contain trusted markup (badges/digests/actions); everything dynamic has
 * already passed through esc(). A single fragment is appended once so the
 * browser performs one layout pass. */
function renderTable(id, columns, rows, emptyText) {
  const table = $(id);
  const fragment = document.createDocumentFragment();
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const label of columns) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = label;
    headRow.appendChild(th);
  }
  thead.appendChild(headRow);
  fragment.appendChild(thead);
  const tbody = document.createElement("tbody");
  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = columns.length;
    td.className = "empty";
    td.textContent = emptyText;
    tr.appendChild(td);
    tbody.appendChild(tr);
  } else {
    for (const cells of rows) {
      const tr = document.createElement("tr");
      for (const cell of cells) {
        const td = document.createElement("td");
        td.innerHTML = cell;
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }
  fragment.appendChild(tbody);
  table.replaceChildren(fragment);
}

/* Rebuild a stats grid from plain-text card descriptors (never markup). */
function renderStats(id, cards) {
  const grid = $(id);
  const fragment = document.createDocumentFragment();
  for (const card of cards) {
    const stat = document.createElement("div");
    stat.className = "stat" + (card.tone ? " " + card.tone : "");
    const num = document.createElement("div");
    num.className = "num";
    num.textContent = String(card.value == null ? "–" : card.value);
    const label = document.createElement("div");
    label.className = "lbl";
    label.textContent = card.label;
    stat.append(num, label);
    fragment.appendChild(stat);
  }
  grid.replaceChildren(fragment);
}


export { $, esc, short, debounce, fmtTime, fmtInt, parseJsonExact, gateState, state, toast, apiGet, apiPost, ApiError, badgeHtml, setBadge, renderTable, renderStats, POLL_SECONDS, WS_RECONNECT_MS, TOKEN_STORAGE_KEY, CHART_MAX_POINTS, scoreResearch };
