import { $, apiGet, badgeHtml, esc, fmtInt, renderStats, renderTable } from "./core.js";

const columns = ["事件 ID", "标的", "类型", "方向", "置信度 (bps)", "风险冻结"];
const rethGateColumns = ["门禁", "状态", "详情"];
const expired = "雷达快照已过期，旧数据已清除。";
const read = path => apiGet(path, { fresh: true, quiet: true });
let generation = 0;
let expiryTimer;

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function clearRadar(message) {
  clearTimeout(expiryTimer);
  $("radar-status").textContent = message;
  $("radar-capacity").textContent = "";
  $("radar-reth-status").textContent = "";
  $("radar-reth-detail").textContent = "";
  $("radar-catalyst-status").textContent = "";
  $("radar-portfolio").textContent = "";
  $("radar-engines").textContent = "";
  renderStats("radar-stats", []);
  renderStats("radar-reth-stats", []);
  renderTable("radar-reth-gates", rethGateColumns, [], "暂无可用门禁");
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

function rethGateRow([name, gate]) {
  const badge = gate.passed === true ? badgeHtml("pass") : gate.passed === false ? badgeHtml("fail") : esc("未知");
  const detail = gate.detail ?? (gate.value != null ? fmtInt(gate.value) : gate.status ?? "–");
  return [esc(name), badge, esc(detail)];
}

// Each route reopens the bundle. A change between reads invalidates the entire view.
function verifySnapshot(summary, catalysts, engines, portfolio, capacity, rethBurn) {
  const digest = summary.radar_report_sha256;
  const { integrity, freshness } = capacity;
  const verified = typeof digest === "string" && /^[0-9a-f]{64}$/.test(digest) &&
    [summary, catalysts, engines, portfolio, capacity, rethBurn].every(part =>
      isPlainObject(part) && part.execution_eligible === false && part.radar_report_sha256 === digest) &&
    capacity.release_permitted === false && rethBurn.release_permitted === false &&
    rethBurn.promotion_evaluated === false &&
    isPlainObject(integrity) && integrity.status === "verified" &&
    integrity.manifest_verified === true && integrity.radar_report_sha256 === digest;
  const compatible = ["synthetic", "public-shadow"].includes(summary.mode) &&
    ["oasis-opportunity-radar-v1", "oasis-opportunity-radar-v2"].includes(summary.schema_version) &&
    engines.schema_version === summary.schema_version &&
    capacity.schema_version === summary.schema_version &&
    rethBurn.schema_version === summary.schema_version &&
    capacity.mode === summary.mode && rethBurn.mode === summary.mode &&
    Number.isSafeInteger(summary.observed_at_ms) && summary.observed_at_ms > 0 &&
    summary.observed_at_ms === capacity.observed_at_ms &&
    summary.observed_at_ms === freshness.observed_at_ms &&
    summary.observed_at_ms === rethBurn.observed_at_ms;
  const rethValid = typeof rethBurn.available === "boolean" &&
    isPlainObject(rethBurn.campaign) && typeof rethBurn.campaign.available === "boolean" &&
    rethBurn.campaign.promotion_evaluated === false &&
    isPlainObject(rethBurn.campaign.gates) &&
    Object.values(rethBurn.campaign.gates).every(
      gate => isPlainObject(gate) && typeof gate.passed === "boolean"
    ) &&
    isPlainObject(rethBurn.direct_quote_validation) &&
    typeof rethBurn.direct_quote_validation.available === "boolean" &&
    (!rethBurn.direct_quote_validation.available ||
      ["within_threshold", "outside_threshold", "insufficient_evidence"].includes(
        rethBurn.direct_quote_validation.status
      )) &&
    Array.isArray(rethBurn.direct_quote_validation.fixed_size_blockers) &&
    rethBurn.direct_quote_validation.fixed_size_blockers.every(item => typeof item === "string") &&
    isPlainObject(rethBurn.split_routing) &&
    typeof rethBurn.split_routing.available === "boolean" &&
    rethBurn.available === (
      rethBurn.campaign.available ||
      rethBurn.direct_quote_validation.available ||
      rethBurn.split_routing.available
    ) &&
    (!rethBurn.available || (isPlainObject(engines.engines) && Object.hasOwn(engines.engines, "reth_burn_research")));
  const complete = isPlainObject(freshness) && typeof freshness.stale === "boolean" &&
    Array.isArray(catalysts.items) &&
    Number.isSafeInteger(catalysts.matching_count) && catalysts.matching_count >= catalysts.items.length &&
    catalysts.truncated === (catalysts.matching_count > catalysts.items.length) &&
    isPlainObject(engines.engines) &&
    summary.engine_count === Object.keys(engines.engines).length &&
    summary.portfolio_available === portfolio.available &&
    portfolio.available === (portfolio.portfolio !== null) &&
    rethValid;
  if (!verified || !compatible || !complete) {
    throw new Error("inconsistent radar snapshot");
  }
}

function expireAt(deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) clearRadar(expired);
  else expiryTimer = setTimeout(() => expireAt(deadline), Math.min(remaining, 2_147_483_647));
}

function renderRethBurn(rethBurn) {
  if (!rethBurn.available) {
    $("radar-reth-status").textContent = "当前快照未包含 rETH Burn 研究遥测（只读，无执行权限）。";
    $("radar-reth-detail").textContent = "";
    renderStats("radar-reth-stats", []);
    renderTable("radar-reth-gates", rethGateColumns, [], "快照未包含 rETH Burn 门禁明细");
    return;
  }
  const { campaign, direct_quote_validation: dq, split_routing: sp } = rethBurn;
  const statusParts = ["只读研究 · execution_eligible=false · promotion_evaluated=false"];
  if (campaign.available) {
    statusParts.push(
      `区块 ${fmtInt(campaign.from_block)}–${fmtInt(campaign.to_block)}（跨度 ${fmtInt(campaign.block_span)}，分片 ${fmtInt(campaign.input_slices)}，请求 ${fmtInt(campaign.requests_used)}）`
    );
    if (campaign.dashboard_sha256) statusParts.push(`仪表盘 SHA-256 ${campaign.dashboard_sha256}`);
  } else {
    statusParts.push("活动面板未提供");
  }
  $("radar-reth-status").textContent = statusParts.join(" · ");

  renderStats("radar-reth-stats", [
    {
      label: "Phase 1 门禁",
      value: campaign.available && campaign.phase1_gates_passed != null && campaign.phase1_gates_total != null
        ? `${fmtInt(campaign.phase1_gates_passed)} / ${fmtInt(campaign.phase1_gates_total)}`
        : "未知",
    },
    {
      label: "Burns / 收据",
      value: campaign.available ? `${fmtInt(campaign.burns)} / ${fmtInt(campaign.receipts)}` : "未知",
    },
    {
      label: "直接报价验证",
      value: dq.available ? (dq.status ?? "未知") : "未知",
    },
    {
      label: "拆分路由节省 (wei)",
      value: sp.available ? fmtInt(sp.savings_vs_best_single_wei) : "未知",
    },
  ]);

  const detailLines = [];
  if (dq.available) {
    const pin = dq.plan_pin_matched === true
      ? "计划钉扎匹配"
      : dq.plan_pin_matched === false
        ? "计划钉扎未匹配"
        : "计划钉扎未知";
    const blockers = dq.fixed_size_blockers.length
      ? `阻塞项 ${dq.fixed_size_blockers.join(", ")}`
      : "无固定规格阻塞项";
    detailLines.push([
      `直接报价验证：${dq.status ?? "未知"}`,
      pin,
      `精确档位 ${fmtInt(dq.level_matches)} / 曲线配对 ${fmtInt(dq.curve_pairs)} / 已配对 ${fmtInt(dq.paired_transactions)} / 已知直连 ${fmtInt(dq.known_direct_transactions)}`,
      `配对占比 ${fmtInt(dq.paired_share_of_known_direct_bps)} bps`,
      `合并中位绝对误差 ${fmtInt(dq.pooled_median_abs_error_bps)} bps`,
      blockers,
    ].join(" · "));
  } else {
    detailLines.push("直接报价验证：未提供");
  }
  if (sp.available) {
    detailLines.push([
      `拆分路由回测：评估 ${fmtInt(sp.burns_evaluated)} 笔`,
      `多档可行 ${fmtInt(sp.multitick_feasible)} / 单档可行 ${fmtInt(sp.single_tick_feasible)}`,
      `挽救大额 Burn ${fmtInt(sp.mega_burns_rescued)}`,
      `拆分胜出 ${fmtInt(sp.split_wins_count)}`,
      `三路 Gas ${fmtInt(sp.tri_split_3leg_gas)}`,
      `相对最佳单路节省 ${fmtInt(sp.savings_vs_best_single_wei)} wei`,
      `Rust 校验差异 ${fmtInt(sp.rust_parity_mismatches)}`,
    ].join(" · "));
  } else {
    detailLines.push("拆分路由回测：未提供");
  }
  $("radar-reth-detail").textContent = detailLines.join("\n");

  const gateEntries = campaign.available ? Object.entries(campaign.gates) : [];
  renderTable(
    "radar-reth-gates",
    rethGateColumns,
    gateEntries.map(rethGateRow),
    "快照未包含 rETH Burn 门禁明细"
  );
}

function renderRadar(summary, catalysts, engines, portfolio, capacity, rethBurn) {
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
  renderRethBurn(rethBurn);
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
    const [catalysts, engines, portfolio, capacity, rethBurn] = await Promise.all([
      read("/api/v1/radar/catalysts"),
      read("/api/v1/radar/engines"),
      read("/api/v1/radar/portfolio"),
      read("/api/v1/radar/capacity"),
      read("/api/v1/radar/reth-burn"),
    ]);
    if (request !== generation) return;
    verifySnapshot(summary, catalysts, engines, portfolio, capacity, rethBurn);
    renderRadar(summary, catalysts, engines, portfolio, capacity, rethBurn);
  } catch (error) {
    if (request !== generation) return;
    clearRadar(!summary && error.status === 404
      ? "未配置机会雷达目录（databases.radar_run）。"
      : "雷达读取失败或快照校验异常，旧数据已清除。");
  }
}
