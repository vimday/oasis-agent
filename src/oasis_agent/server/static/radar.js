import { $, apiGet, badgeHtml, esc, fmtInt, renderStats, renderTable, short } from "./core.js";

const columns = ["事件 ID", "标的", "类型", "方向", "置信度 (bps)", "风险冻结"];
const rethGateColumns = ["门禁", "状态", "详情"];
const expired = "雷达快照已过期，旧数据已清除。";
const shadowNonDirectBadge = "shadow_only / non-direct-gate";
const sha256Pattern = /^[0-9a-f]{64}$/;
const uintStrPattern = /^(?:0|[1-9][0-9]*)$/;
const posUintStrPattern = /^[1-9][0-9]*$/;
const gweiDecimalPattern = /^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/;
const minipoolShareSources = new Set([
  "onchain_multicall_verified",
  "offline_protocol_formula_diagnostic",
  "mixed",
]);
const routeArbiterSchemas = new Set([
  "oasis.reth-route-arbiter-analysis.v1",
  "oasis.reth-joint-arbiter-replay.v1",
]);
const lifecycleTiers = [
  "fast_only",
  "bounded_combo",
  "deep_combo",
  "insufficient_evidence",
];
const lifecycleTierSet = new Set(lifecycleTiers);
const read = path => apiGet(path, { fresh: true, quiet: true });
let generation = 0;
let expiryTimer;

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isNonNegSafeInt(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

function isBpsInt(value) {
  return isNonNegSafeInt(value) && value <= 10_000;
}

function isOptBpsInt(value) {
  return value === null || isBpsInt(value);
}

function hasNonIntegerNumber(value) {
  if (typeof value === "number") return !Number.isSafeInteger(value);
  if (Array.isArray(value)) return value.some(hasNonIntegerNumber);
  if (isPlainObject(value)) return Object.values(value).some(hasNonIntegerNumber);
  return false;
}

function isSha256(value) {
  return typeof value === "string" && sha256Pattern.test(value);
}

function isRatioDictOrNull(value) {
  return value === null || (
    isPlainObject(value) &&
    typeof value.numerator === "string" && uintStrPattern.test(value.numerator) &&
    typeof value.denominator === "string" && posUintStrPattern.test(value.denominator)
  );
}

function isWaveNonAuthority(section) {
  return isPlainObject(section) &&
    typeof section.available === "boolean" &&
    section.execution_eligible === false &&
    section.release_permitted === false &&
    section.promotion_evaluated === false &&
    section.counts_toward_direct_5bps_gate === false;
}

function isValidMinipoolOracle(section) {
  if (!isWaveNonAuthority(section)) return false;
  if (!section.available) return section.report_sha256 == null;
  const within1 = section.within_1_bps_hits;
  return section.schema === "oasis.reth-minipool-oracle-backtest.v1" &&
    isSha256(section.report_sha256) &&
    minipoolShareSources.has(section.share_source) &&
    typeof section.strictly_causal_onchain_verified === "boolean" &&
    (!section.strictly_causal_onchain_verified ||
      section.share_source === "onchain_multicall_verified") &&
    isNonNegSafeInt(section.transactions) &&
    isNonNegSafeInt(section.floor_exact_hits) &&
    isNonNegSafeInt(section.any_candidate_exact_hits) &&
    isNonNegSafeInt(section.natural_32_exact_hits) &&
    section.floor_exact_hits <= section.any_candidate_exact_hits &&
    section.any_candidate_exact_hits <= section.transactions &&
    section.natural_32_exact_hits <= section.transactions &&
    (within1 == null || (
      isNonNegSafeInt(within1) &&
      within1 >= section.any_candidate_exact_hits &&
      within1 <= section.transactions
    ));
}

function isValidNaturalV4(nat) {
  if (nat == null) return true;
  if (!isPlainObject(nat)) return false;
  if (
    nat.execution_eligible !== false ||
    nat.release_permitted !== false ||
    nat.promotion_evaluated !== false ||
    nat.counts_toward_direct_5bps_gate !== false ||
    nat.counts_toward_two_hop_threshold !== false
  ) {
    return false;
  }
  if (
    !isNonNegSafeInt(nat.total_natural_buys) ||
    !isNonNegSafeInt(nat.timely_paired_buys) ||
    nat.timely_paired_buys > nat.total_natural_buys ||
    !isRatioDictOrNull(nat.median_leg2_error_bps) ||
    !isRatioDictOrNull(nat.max_leg2_error_bps)
  ) {
    return false;
  }
  const pairMetricsOk = nat.timely_paired_buys === 0
    ? nat.median_leg2_error_bps === null && nat.max_leg2_error_bps === null
    : nat.median_leg2_error_bps !== null && nat.max_leg2_error_bps !== null;
  if (!pairMetricsOk) return false;
  if (nat.by_pool == null) return true;
  if (!isPlainObject(nat.by_pool)) return false;
  const entries = Object.values(nat.by_pool);
  let sumTotal = 0;
  let sumPaired = 0;
  for (const entry of entries) {
    if (!isPlainObject(entry)) return false;
    if (
      !isNonNegSafeInt(entry.total_natural_buys) ||
      !isNonNegSafeInt(entry.timely_paired_buys) ||
      entry.timely_paired_buys > entry.total_natural_buys ||
      !isRatioDictOrNull(entry.median_leg2_error_bps) ||
      !isRatioDictOrNull(entry.max_leg2_error_bps)
    ) {
      return false;
    }
    const poolMetricsOk = entry.timely_paired_buys === 0
      ? entry.median_leg2_error_bps === null && entry.max_leg2_error_bps === null
      : entry.median_leg2_error_bps !== null && entry.max_leg2_error_bps !== null;
    if (!poolMetricsOk) return false;
    sumTotal += entry.total_natural_buys;
    sumPaired += entry.timely_paired_buys;
  }
  return entries.length === 0 || (
    sumTotal === nat.total_natural_buys && sumPaired === nat.timely_paired_buys
  );
}

function isValidWstethForward(section) {
  if (!isWaveNonAuthority(section)) return false;
  if (!section.available) return section.report_sha256 == null;
  return section.schema === "oasis.reth-wsteth-forward-replay.v1" &&
    isSha256(section.report_sha256) &&
    isNonNegSafeInt(section.blocks_verified) && section.blocks_verified >= 1 &&
    isNonNegSafeInt(section.timely_publication_confirmed_pairs) &&
    section.timely_publication_confirmed_pairs <= section.blocks_verified - 1 &&
    isNonNegSafeInt(section.total_two_hop_fills) &&
    isNonNegSafeInt(section.parent_predicted_exact_hits) &&
    section.parent_predicted_exact_hits <= section.total_two_hop_fills &&
    isValidNaturalV4(section.natural_v4_swap_validation);
}

function isValidRouteArbiter(section) {
  if (!isWaveNonAuthority(section)) return false;
  if (!section.available) return section.report_sha256 == null;
  if (
    !routeArbiterSchemas.has(section.schema) ||
    !isSha256(section.report_sha256) ||
    !isNonNegSafeInt(section.blocks_evaluated) ||
    !isNonNegSafeInt(section.overlap_blocks_count) ||
    section.overlap_blocks_count > section.blocks_evaluated ||
    !isNonNegSafeInt(section.self_bid_collisions_admitted) ||
    !isPlainObject(section.route_win_counts) ||
    !isPlainObject(section.crossover_medians_gwei)
  ) {
    return false;
  }
  let totalWins = 0;
  for (const count of Object.values(section.route_win_counts)) {
    if (!isNonNegSafeInt(count)) return false;
    totalWins += count;
  }
  if (totalWins > section.blocks_evaluated) return false;
  if (Object.hasOwn(section.route_win_counts, "none") && totalWins !== section.blocks_evaluated) {
    return false;
  }
  return Object.values(section.crossover_medians_gwei).every(
    value => typeof value === "string" && gweiDecimalPattern.test(value)
  );
}

function isCleanNonEmptyStr(value) {
  if (typeof value !== "string" || !value || value !== value.trim()) return false;
  for (let i = 0; i < value.length; i += 1) {
    if (value.charCodeAt(i) < 32) return false;
  }
  return true;
}

function isValidOpportunityLifecycle(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (section.requests_used != null && section.requests_used !== 0) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.model_sha256 == null &&
      section.merged_blocks_count == null &&
      section.pool_count == null &&
      section.slow_to_fast_flips == null &&
      (section.tier_counts == null ||
        (isPlainObject(section.tier_counts) && Object.keys(section.tier_counts).length === 0)) &&
      (section.pools_summary == null ||
        (isPlainObject(section.pools_summary) && Object.keys(section.pools_summary).length === 0));
  }
  if (
    section.schema !== "oasis.opportunity-lifecycle-report.v1" ||
    !isSha256(section.report_sha256) ||
    !isSha256(section.model_sha256) ||
    !isNonNegSafeInt(section.merged_blocks_count) ||
    !isNonNegSafeInt(section.pool_count) ||
    !isNonNegSafeInt(section.slow_to_fast_flips) ||
    section.slow_to_fast_flips > section.merged_blocks_count ||
    !isPlainObject(section.tier_counts) ||
    !isPlainObject(section.pools_summary)
  ) {
    return false;
  }
  const tierKeys = Object.keys(section.tier_counts);
  if (tierKeys.length !== lifecycleTiers.length) return false;
  let tierSum = 0;
  for (const tier of lifecycleTiers) {
    if (!Object.hasOwn(section.tier_counts, tier) || !isNonNegSafeInt(section.tier_counts[tier])) {
      return false;
    }
    tierSum += section.tier_counts[tier];
  }
  if (tierSum !== section.pool_count) return false;

  const poolEntries = Object.entries(section.pools_summary);
  if (poolEntries.length !== section.pool_count) return false;
  const countedTiers = {
    fast_only: 0,
    bounded_combo: 0,
    deep_combo: 0,
    insufficient_evidence: 0,
  };
  for (const [poolId, pool] of poolEntries) {
    if (!isCleanNonEmptyStr(poolId) || !isPlainObject(pool) || !isCleanNonEmptyStr(pool.venue)) {
      return false;
    }
    if (
      !isNonNegSafeInt(pool.observations_count) ||
      pool.observations_count < 1 ||
      pool.observations_count > section.merged_blocks_count ||
      !lifecycleTierSet.has(pool.scheduling_tier) ||
      !isOptBpsInt(pool.price_change_rate_bps) ||
      !isOptBpsInt(pool.liquidity_change_rate_bps) ||
      !isBpsInt(pool.burn_competition_rate_bps) ||
      !isOptBpsInt(pool.lag1_survival_net_rate_bps) ||
      !isOptBpsInt(pool.lag5_survival_net_rate_bps)
    ) {
      return false;
    }
    countedTiers[pool.scheduling_tier] += 1;
  }
  return lifecycleTiers.every(tier => countedTiers[tier] === section.tier_counts[tier]);
}

function waveSectionsAgree(summary, engines, rethBurn) {
  const specs = [
    ["reth_minipool_oracle", isValidMinipoolOracle],
    ["reth_wsteth_forward", isValidWstethForward],
    ["reth_route_arbiter", isValidRouteArbiter],
    ["opportunity_lifecycle", isValidOpportunityLifecycle],
  ];
  for (const [key, validate] of specs) {
    const inSummary = Object.hasOwn(summary, key);
    const inEngines = Object.hasOwn(engines.engines, key);
    const inRethBurn = Object.hasOwn(rethBurn, key);
    if (!inSummary && !inEngines && !inRethBurn) continue;
    if (!(inSummary && inEngines && inRethBurn)) return false;
    const sSec = summary[key];
    const eSec = engines.engines[key];
    const rSec = rethBurn[key];
    if (!validate(sSec) || !validate(eSec) || !validate(rSec)) return false;
    const canonical = JSON.stringify(eSec);
    if (JSON.stringify(sSec) !== canonical || JSON.stringify(rSec) !== canonical) {
      return false;
    }
  }
  return true;
}

function digestHtml(sha) {
  if (typeof sha !== "string" || !sha) return esc("Unknown");
  return `<span class="digest" title="${esc(sha)}">${esc(short(sha, 12))}</span>`;
}

function formatRatioBps(ratio) {
  if (!isPlainObject(ratio)) return "Unknown";
  return ratio.denominator === "1"
    ? `${fmtInt(ratio.numerator)} bps`
    : `${fmtInt(ratio.numerator)}/${fmtInt(ratio.denominator)} bps`;
}

function formatCrossoverMedians(crossovers) {
  const canonicalPairs = [
    ["direct vs 2-hop", ["direct_single__vs__wsteth_two_hop", "wsteth_two_hop__vs__direct_single"]],
    ["inv vs 2-hop", ["light_inventory__vs__wsteth_two_hop", "wsteth_two_hop__vs__light_inventory"]],
    ["inv vs direct", ["direct_single__vs__light_inventory", "light_inventory__vs__direct_single"]],
  ];
  const seen = new Set();
  const parts = [];
  for (const [label, keys] of canonicalPairs) {
    const matched = keys.find(key => Object.hasOwn(crossovers, key));
    if (matched) {
      seen.add(matched);
      parts.push(`${label}: ${crossovers[matched]} gwei`);
    } else {
      parts.push(`${label}: Unknown`);
    }
  }
  for (const key of Object.keys(crossovers).sort()) {
    if (!seen.has(key)) parts.push(`${key}: ${crossovers[key]} gwei`);
  }
  return parts.join(" · ");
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
    rethValid &&
    waveSectionsAgree(summary, engines, rethBurn);
  if (!verified || !compatible || !complete) {
    throw new Error("inconsistent radar snapshot");
  }
}

function expireAt(deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) clearRadar(expired);
  else expiryTimer = setTimeout(() => expireAt(deadline), Math.min(remaining, 2_147_483_647));
}

function formatNaturalV4Summary(nat) {
  if (!isPlainObject(nat)) return "Insufficient evidence";
  if (nat.timely_paired_buys <= 0) {
    return `${fmtInt(nat.timely_paired_buys)}/${fmtInt(nat.total_natural_buys)} buys (Insufficient evidence)`;
  }
  return `${fmtInt(nat.timely_paired_buys)}/${fmtInt(nat.total_natural_buys)} buys · median ${formatRatioBps(nat.median_leg2_error_bps)}`;
}

function formatRouteWins(routeWinCounts) {
  const entries = Object.entries(routeWinCounts).sort(([a], [b]) => a.localeCompare(b));
  return entries.length
    ? entries.map(([family, count]) => `${family}=${fmtInt(count)}`).join(", ")
    : "none";
}

function formatOptBps(value) {
  return value == null ? "Unknown" : `${fmtInt(value)} bps`;
}

function formatTierCounts(tierCounts) {
  return lifecycleTiers.map(tier => `${tier}=${fmtInt(tierCounts[tier])}`).join(", ");
}

function renderRethBurn(rethBurn) {
  const mp = rethBurn.reth_minipool_oracle ?? null;
  const wf = rethBurn.reth_wsteth_forward ?? null;
  const ra = rethBurn.reth_route_arbiter ?? null;
  const ol = rethBurn.opportunity_lifecycle ?? null;
  const hasWaveSections = Boolean(mp?.available || wf?.available || ra?.available || ol?.available);
  if (!rethBurn.available && !hasWaveSections) {
    $("radar-reth-status").textContent = "当前快照未包含 rETH Burn 研究遥测（只读，无执行权限）。";
    $("radar-reth-detail").textContent = "";
    renderStats("radar-reth-stats", []);
    renderTable("radar-reth-gates", rethGateColumns, [], "快照未包含 rETH Burn 门禁明细");
    return;
  }
  const { campaign, direct_quote_validation: dq, split_routing: sp } = rethBurn;
  const statusParts = ["只读研究 · execution_eligible=false · promotion_evaluated=false"];
  if (hasWaveSections) {
    statusParts.push("counts_toward_direct_5bps_gate=false");
  }
  if (campaign.available) {
    statusParts.push(
      `区块 ${fmtInt(campaign.from_block)}–${fmtInt(campaign.to_block)}（跨度 ${fmtInt(campaign.block_span)}，分片 ${fmtInt(campaign.input_slices)}，请求 ${fmtInt(campaign.requests_used)}）`
    );
    if (campaign.dashboard_sha256) statusParts.push(`仪表盘 SHA-256 ${campaign.dashboard_sha256}`);
  } else {
    statusParts.push("活动面板未提供");
  }
  $("radar-reth-status").textContent = statusParts.join(" · ");

  const statsCards = [];
  if (rethBurn.available) {
    statsCards.push(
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
    );
  }
  if (mp?.available) {
    const within1Suffix = mp.within_1_bps_hits != null ? ` (<=1bps: ${fmtInt(mp.within_1_bps_hits)})` : "";
    statsCards.push({
      label: "Minipool Oracle (Exact / Tx)",
      value: `${fmtInt(mp.any_candidate_exact_hits)} / ${fmtInt(mp.transactions)}${within1Suffix}`,
    });
  }
  if (wf?.available) {
    statsCards.push({
      label: "wstETH 2-Hop (Timely / Blk)",
      value: `${fmtInt(wf.timely_publication_confirmed_pairs)} / ${fmtInt(wf.blocks_verified)}`,
    });
  }
  if (ra?.available) {
    statsCards.push({
      label: "Route Arbiter (Overlap / Blk)",
      value: `${fmtInt(ra.overlap_blocks_count)} / ${fmtInt(ra.blocks_evaluated)}`,
    });
  }
  if (ol?.available) {
    statsCards.push({
      label: "Opportunity Lifecycle (Pools / Blk)",
      value: `${fmtInt(ol.pool_count)} / ${fmtInt(ol.merged_blocks_count)} (flips: ${fmtInt(ol.slow_to_fast_flips)})`,
    });
  }
  renderStats("radar-reth-stats", statsCards);

  const detailLines = [];
  if (rethBurn.available) {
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
  }

  const tableRows = campaign.available ? Object.entries(campaign.gates).map(rethGateRow) : [];
  if (hasWaveSections) {
    if (mp?.available) {
      const within1Text = mp.within_1_bps_hits != null ? fmtInt(mp.within_1_bps_hits) : "Unknown";
      const mpDetail = [
        `share_source=${mp.share_source}`,
        `strictly_causal_onchain_verified=${mp.strictly_causal_onchain_verified}`,
        `exact floor=${fmtInt(mp.floor_exact_hits)} / any=${fmtInt(mp.any_candidate_exact_hits)} / nat32=${fmtInt(mp.natural_32_exact_hits)} (tx=${fmtInt(mp.transactions)})`,
        `within_1_bps=${within1Text}`,
      ].join(" · ");
      detailLines.push(`Minipool Oracle [${shadowNonDirectBadge}] · ${mpDetail} · sha256=${short(mp.report_sha256, 12)}`);
      const causalBadge = badgeHtml(
        mp.strictly_causal_onchain_verified ? "causal_verified" : "diagnostic_only"
      );
      tableRows.push([
        esc("Minipool Oracle"),
        `${badgeHtml(shadowNonDirectBadge)} ${causalBadge}`,
        `${esc(mpDetail)} · ${digestHtml(mp.report_sha256)}`,
      ]);
    } else {
      detailLines.push("Minipool Oracle: Not loaded");
      tableRows.push([esc("Minipool Oracle"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (wf?.available) {
      const natText = formatNaturalV4Summary(wf.natural_v4_swap_validation);
      const wfDetail = [
        `blocks=${fmtInt(wf.blocks_verified)}`,
        `timely_pairs=${fmtInt(wf.timely_publication_confirmed_pairs)}`,
        `two_hop_fills=${fmtInt(wf.total_two_hop_fills)} (parent_exact=${fmtInt(wf.parent_predicted_exact_hits)})`,
        `natural_v4=${natText}`,
      ].join(" · ");
      detailLines.push(`wstETH 2-Hop Forward [${shadowNonDirectBadge}] · ${wfDetail} · sha256=${short(wf.report_sha256, 12)}`);
      tableRows.push([
        esc("wstETH 2-Hop Forward"),
        badgeHtml(shadowNonDirectBadge),
        `${esc(wfDetail)} · ${digestHtml(wf.report_sha256)}`,
      ]);
    } else {
      detailLines.push("wstETH 2-Hop Forward: Not loaded");
      tableRows.push([esc("wstETH 2-Hop Forward"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ra?.available) {
      const winsText = formatRouteWins(ra.route_win_counts);
      const crossoversText = formatCrossoverMedians(ra.crossover_medians_gwei);
      const raDetail = [
        `blocks=${fmtInt(ra.blocks_evaluated)}`,
        `overlap=${fmtInt(ra.overlap_blocks_count)}`,
        `wins=[${winsText}]`,
        `self_bid_collisions_admitted=${fmtInt(ra.self_bid_collisions_admitted)}`,
        `crossovers(${crossoversText})`,
      ].join(" · ");
      detailLines.push(`Route Arbiter [${shadowNonDirectBadge}] · ${raDetail} · sha256=${short(ra.report_sha256, 12)}`);
      const collisionBadge = ra.self_bid_collisions_admitted === 0
        ? badgeHtml("0 collisions")
        : badgeHtml("fail");
      tableRows.push([
        esc("Route Arbiter"),
        `${badgeHtml(shadowNonDirectBadge)} ${collisionBadge}`,
        `${esc(raDetail)} · ${digestHtml(ra.report_sha256)}`,
      ]);
    } else {
      detailLines.push("Route Arbiter: Not loaded");
      tableRows.push([esc("Route Arbiter"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ol?.available) {
      const tiersText = formatTierCounts(ol.tier_counts);
      const olDetail = [
        `blocks=${fmtInt(ol.merged_blocks_count)}`,
        `pools=${fmtInt(ol.pool_count)}`,
        `tiers=[${tiersText}]`,
        `slow_to_fast_flips=${fmtInt(ol.slow_to_fast_flips)}`,
      ].join(" · ");
      detailLines.push(
        `Opportunity Lifecycle [${shadowNonDirectBadge}] · ${olDetail} · report_sha256=${short(ol.report_sha256, 12)} · model_sha256=${short(ol.model_sha256, 12)}`
      );
      tableRows.push([
        esc("Opportunity Lifecycle"),
        `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`flips=${fmtInt(ol.slow_to_fast_flips)}`)}`,
        `${esc(olDetail)} · report ${digestHtml(ol.report_sha256)} · model ${digestHtml(ol.model_sha256)}`,
      ]);
      for (const [poolId, pool] of Object.entries(ol.pools_summary).sort(([a], [b]) => a.localeCompare(b))) {
        const poolLabel = `${esc(pool.venue)} (<span class="digest" title="${esc(poolId)}">${esc(short(poolId, 14))}</span>)`;
        const poolDetail = [
          `obs=${fmtInt(pool.observations_count)}`,
          `price_churn=${formatOptBps(pool.price_change_rate_bps)}`,
          `liq_churn=${formatOptBps(pool.liquidity_change_rate_bps)}`,
          `burn_comp=${formatOptBps(pool.burn_competition_rate_bps)}`,
          `lag1_surv=${formatOptBps(pool.lag1_survival_net_rate_bps)}`,
          `lag5_surv=${formatOptBps(pool.lag5_survival_net_rate_bps)}`,
        ].join(" · ");
        tableRows.push([
          poolLabel,
          `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(pool.scheduling_tier)}`,
          esc(poolDetail),
        ]);
      }
    } else {
      detailLines.push("Opportunity Lifecycle: Not loaded");
      tableRows.push([esc("Opportunity Lifecycle"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }
  }
  $("radar-reth-detail").textContent = detailLines.join("\n");

  renderTable(
    "radar-reth-gates",
    rethGateColumns,
    tableRows,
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
