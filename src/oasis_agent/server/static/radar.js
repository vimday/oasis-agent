import { $, apiGet, esc, fmtInt, renderStats, renderTable } from "./core.js";

const columns = ["事件 ID", "标的", "类型", "方向", "置信度 (bps)", "风险冻结"];
const expired = "雷达快照已过期，旧数据已清除。";
const read = path => apiGet(path, { fresh: true, quiet: true });
let generation = 0;
let expiryTimer;

function clearRadar(message) {
  clearTimeout(expiryTimer);
  $("radar-status").textContent = message;
  $("radar-capacity").textContent = "";
  $("radar-catalyst-status").textContent = "";
  $("radar-portfolio").textContent = "";
  $("radar-engines").textContent = "";
  renderStats("radar-stats", []);
  renderTable("radar-catalysts", columns, [], "暂无可用事件");
}

function catalystRow(item) {
  const symbols = Array.isArray(item.symbols) ? item.symbols.join(" / ") : item.symbol;
  return [
    item.id ?? item.item_id ?? "–",
    symbols || "–",
    item.kind ?? "–",
    item.direction ?? "–",
    fmtInt(item.confidence_bps),
    item.risk_freeze === true ? "冻结" : item.risk_freeze === false ? "否" : "未知",
  ].map(esc);
}

// Each route reopens the bundle. A change between reads invalidates the entire view.
function verifySnapshot(summary, catalysts, engines, portfolio, capacity) {
  const digest = summary.radar_report_sha256;
  const { integrity, freshness } = capacity;
  const verified = typeof digest === "string" && /^[0-9a-f]{64}$/.test(digest) &&
    [summary, catalysts, engines, portfolio, capacity].every(part =>
      part.execution_eligible === false && part.radar_report_sha256 === digest) &&
    capacity.release_permitted === false && integrity.status === "verified" &&
    integrity.manifest_verified === true && integrity.radar_report_sha256 === digest;
  const compatible = ["synthetic", "public-shadow"].includes(summary.mode) &&
    ["oasis-opportunity-radar-v1", "oasis-opportunity-radar-v2"].includes(summary.schema_version) &&
    engines.schema_version === summary.schema_version && capacity.schema_version === summary.schema_version &&
    capacity.mode === summary.mode && Number.isSafeInteger(summary.observed_at_ms) && summary.observed_at_ms > 0 &&
    summary.observed_at_ms === capacity.observed_at_ms && summary.observed_at_ms === freshness.observed_at_ms;
  const complete = typeof freshness.stale === "boolean" && Array.isArray(catalysts.items) &&
    Number.isSafeInteger(catalysts.matching_count) && catalysts.matching_count >= catalysts.items.length &&
    catalysts.truncated === (catalysts.matching_count > catalysts.items.length) &&
    summary.engine_count === Object.keys(engines.engines).length &&
    summary.portfolio_available === portfolio.available &&
    portfolio.available === (portfolio.portfolio !== null);
  if (!verified || !compatible || !complete) {
    throw new Error("inconsistent radar snapshot");
  }
}

function expireAt(deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) clearRadar(expired);
  else expiryTimer = setTimeout(() => expireAt(deadline), Math.min(remaining, 2_147_483_647));
}

function renderRadar(summary, catalysts, engines, portfolio, capacity) {
  const { freshness, headroom, oos_telemetry: oos, pair_capacities: pairs } = capacity;
  const mode = summary.mode === "synthetic" ? "合成样本" : "公开影子观测（含合成演练）";
  const when = new Date(summary.observed_at_ms).toISOString();
  const ageLimit = freshness.max_age_seconds;
  const now = Date.now();
  if (summary.observed_at_ms > now ||
      (ageLimit !== null && (!Number.isSafeInteger(ageLimit) || ageLimit < 0))) {
    throw new Error("invalid radar clock");
  }
  const deadline = ageLimit === null ? Infinity : summary.observed_at_ms + ageLimit * 1000;
  if (freshness.stale || ["stale", "expired"].includes(freshness.status) || deadline <= now) {
    clearRadar(expired);
    return;
  }
  clearTimeout(expiryTimer);
  const allocation = portfolio.portfolio;
  $("radar-status").textContent = [
    mode, when, ageLimit === null ? "时效未知" : `时限 ${fmtInt(ageLimit)} 秒`,
    `报告 SHA-256 ${summary.radar_report_sha256}`,
  ].join(" · ");
  renderStats("radar-stats", [
    { label: "报告引擎", value: fmtInt(summary.engine_count) },
    { label: "来源事件", value: fmtInt(catalysts.item_count) },
    { label: "风险冻结事件", value: fmtInt(catalysts.risk_freeze_count) },
    { label: "模拟分配 (微美元)", value: fmtInt(allocation?.allocated_total_usd_micros ?? allocation?.allocated_usd_micros) },
  ]);
  $("radar-capacity").textContent = [
    headroom.available ? `报告名义额 ${fmtInt(headroom.deployable_notional_usd_micros)} 微美元` : "名义额未知",
    pairs.available ? `容量记录 ${fmtInt(pairs.pair_count)} 对` : "交易对容量未知",
    oos.available ? `样本外交易 ${fmtInt(oos.oos_trades_count)} 笔，净优势下界 ${oos.oos_lcb_net_edge_bps ?? "–"} bps` : "样本外数据未知",
  ].join(" · ");
  $("radar-catalyst-status").textContent =
    `EQN ${catalysts.status ?? "未知"} · 重点事件 ${fmtInt(catalysts.items.length)} / ${fmtInt(catalysts.matching_count)}` +
    (catalysts.truncated ? "（其余条目见引擎明细）" : "");
  renderTable("radar-catalysts", columns, catalysts.items.map(catalystRow), "快照未包含事件明细");
  $("radar-portfolio").textContent = JSON.stringify({ portfolio: allocation, capacity }, null, 2);
  $("radar-engines").textContent = JSON.stringify(engines.engines, null, 2);
  // Expire the retained view even when polling is paused.
  if (Number.isFinite(deadline)) expireAt(deadline);
}

export async function loadRadar() {
  const request = ++generation;
  $("radar-status").textContent = "正在核验雷达快照…";
  let summary;
  try {
    summary = await read("/api/v1/radar/summary");
    if (request !== generation) return;
    const [catalysts, engines, portfolio, capacity] = await Promise.all([
      read("/api/v1/radar/catalysts"),
      read("/api/v1/radar/engines"),
      read("/api/v1/radar/portfolio"),
      read("/api/v1/radar/capacity"),
    ]);
    if (request !== generation) return;
    verifySnapshot(summary, catalysts, engines, portfolio, capacity);
    renderRadar(summary, catalysts, engines, portfolio, capacity);
  } catch (error) {
    if (request !== generation) return;
    clearRadar(!summary && error.status === 404
      ? "未配置机会雷达目录（databases.radar_run）。"
      : "雷达读取失败或快照校验异常，旧数据已清除。");
  }
}
