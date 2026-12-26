import { $, apiGet, esc, fmtInt, renderStats, renderTable, short } from "./core.js";
import { reconcileDeskDetail } from "./tables.js";

// Read-only Research Desk view (/api/v1/research/desk).
// Re-displays backend-verified hash chains and package verdicts; never implies
// trading eligibility, statistical edge or live deployment authorization.
const DESK_SCHEMA = "oasis.research-desk-snapshot.v1";

const INTEGRITY_LABEL = {
  verified: ["哈希链与评审包已校验（不具备交易资格）", "b-green"],
  verified_with_blocked: ["哈希链已校验，但存在阻塞或未决评审包", "b-amber"],
  empty: ["研究台目录为空（尚无账本、计划注册或评审包）", "b-gray"],
  package_refused: ["存在校验被拒的评审包，请立即检查原因", "b-red"],
  conflict: ["账本与计划注册表存在交叉核验冲突", "b-red"],
  unconfigured: ["未配置研究台目录（databases.research_desk）", "b-gray"],
};

const PKG_STATUS = {
  verified: ["已校验（已关闭）", "b-green"],
  blocked: ["已阻塞（未关闭）", "b-amber"],
  refused: ["校验被拒", "b-red"],
};

const BINDING_STATUS = {
  bound_and_recorded: "计划已绑定且已入账",
  bound_only: "仅计划注册，未入账",
  recorded_without_registry: "已入账但缺计划注册",
  unbound: "未绑定计划注册表",
  conflict: "绑定冲突",
  unverified: "未校验",
};

const DESK_FAILURE = {
  missing: "研究台目录不存在或不可访问，已清除旧展示。",
  corrupt: "研究台账本或计划注册表哈希链校验失败，已清除旧展示。",
  busy: "服务器读取队列已满，本次未刷新研究台，已清除旧展示。",
};

const own = (table, key) => (typeof key === "string" && Object.hasOwn(table, key) ? table[key] : undefined);

function statusBadge(table, value) {
  const pair = own(table, value);
  const [label, cls] = pair || [String(value ?? "未知"), "b-gray"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

export function deskFailureMessage(error) {
  const code = error && typeof error.code === "string" ? error.code : "";
  return own(DESK_FAILURE, code) || "研究台读取失败或校验异常，旧结果已清除。";
}

function clearDeskViews(emptyText) {
  reconcileDeskDetail([]);
  renderStats("research-desk-stats", []);
  $("research-desk-gate").textContent = emptyText;
  $("research-desk-conflicts").textContent = "";
  renderTable("research-desk-packages", ["评审包", "校验状态", "关闭状态", "计划协议", "缺口 / 未决", "绑定与试验", "原文"], [], emptyText);
  renderTable("research-desk-trials", ["序号", "试验 ID", "类别", "结果", "样本分母 / 未决", "独立窗口", "计划摘要", "收益声明"], [], emptyText);
}

let deskGeneration = 0;

export async function loadResearchDesk() {
  const request = ++deskGeneration;
  $("research-desk-status").textContent = "正在读取并重算研究台哈希链与评审包…";
  try {
    const data = await apiGet("/api/v1/research/desk", {fresh: true, quiet: true});
    if (request !== deskGeneration) return;
    if (!data || data.schema !== DESK_SCHEMA || data.execution_eligible !== false) {
      throw new Error("unexpected desk payload or authority");
    }
    if (data.configured === false) {
      $("research-desk-status").textContent = "未配置研究台目录（在服务端配置 databases.research_desk 后可只读查看试验账本、计划注册表与评审包）。";
      clearDeskViews("未配置研究台目录");
      return;
    }

    const integrityInfo = own(INTEGRITY_LABEL, data.integrity);
    const packages = data.packages;
    if (data.configured !== true || !integrityInfo || data.integrity === "unconfigured" ||
        typeof data.snapshot_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(data.snapshot_sha256) ||
        !Array.isArray(packages) || new Set(packages.map(pkg => pkg.package_id)).size !== packages.length ||
        packages.some(pkg => typeof pkg.package_id !== "string" || !own(PKG_STATUS, pkg.status))) {
      throw new Error("invalid research desk snapshot");
    }
    reconcileDeskDetail(packages);
    const ledger = data.trial_ledger || {};
    const registry = data.plan_registry || {};
    const pkgSummary = data.packages_summary || {};
    const conflicts = Array.isArray(data.cross_check_conflicts) ? data.cross_check_conflicts : [];
    const entries = Array.isArray(ledger.entries) ? ledger.entries : [];

    $("research-desk-status").textContent =
      `${integrityInfo[0]} · 快照 ${short(data.snapshot_sha256 || "–", 16)}` +
      ` · 独立性 ${data.independence || "–"} · 时间证明 ${data.independent_time_proof || "–"}` +
      ` · 原始字节核验 ${data.raw_root_checked ? "已开启" : "未提供 raw/"}`;

    renderStats("research-desk-stats", [
      { label: "试验账本记录", value: fmtInt(ledger.trials_total ?? 0) },
      { label: "计划注册绑定", value: fmtInt(registry.bindings_total ?? 0) },
      { label: "已关闭评审包", value: fmtInt(pkgSummary.verified ?? 0), tone: (pkgSummary.verified ?? 0) > 0 ? "ok" : "" },
      { label: "阻塞评审包", value: fmtInt(pkgSummary.blocked ?? 0), tone: (pkgSummary.blocked ?? 0) > 0 ? "warn" : "" },
      { label: "被拒评审包", value: fmtInt(pkgSummary.refused ?? 0), tone: (pkgSummary.refused ?? 0) > 0 ? "bad" : "" },
      { label: "执行资格", value: "false" },
    ]);

    const gate = ledger.multiple_testing_gate;
    if (gate) {
      const reasons = Array.isArray(gate.reasons) && gate.reasons.length ? gate.reasons.join(", ") : "无";
      const dsr = gate.deflated_sharpe_ratio;
      const pbo = gate.probability_of_backtest_overfitting;
      const ci = gate.paired_cluster_ci;
      const metrics = gate.status === "estimated" && dsr && pbo
        ? ` · DSR ${fmtInt(dsr.dsr_bps)} bps · PBO ${fmtInt(pbo.pbo_bps)} bps` +
          (ci && ci.status === "estimated"
            ? ` · 聚类CI [${fmtInt(ci.ci_low_bps)}, ${fmtInt(ci.ci_high_bps)}] bps (${fmtInt(ci.effective_clusters)}聚类)`
            : "")
        : "";
      $("research-desk-gate").textContent =
        `多重检验门：${gate.status}${metrics} · 声明的独立留出窗口 ${fmtInt(gate.independent_final_holdout_windows)}` +
        ` · 预注册下限 ${gate.preregistered_minimum_independent_holdout_windows == null ? "未注册（OWNER DECISION）" : fmtInt(gate.preregistered_minimum_independent_holdout_windows)}` +
        ` · DSR/PBO 估计量：${gate.estimators} · 原因：${reasons} · edge_claim=not_supported`;
    } else {
      $("research-desk-gate").textContent = "多重检验门：尚未检测到 trial_ledger.jsonl。";
    }

    if (conflicts.length > 0) {
      $("research-desk-conflicts").textContent =
        `发现 ${fmtInt(conflicts.length)} 项账本与计划注册冲突：` +
        conflicts.map(c => `${c.kind}(${c.trial_id || "–"})`).join("；");
    } else {
      $("research-desk-conflicts").textContent = pkgSummary.truncated > 0
        ? `提示：packages/ 目录超出上限，有 ${fmtInt(pkgSummary.truncated)} 个文件未展开。`
        : "账本与计划注册表交叉核验无冲突。";
    }

    renderTable(
      "research-desk-packages",
      ["评审包", "校验状态", "关闭状态", "计划协议", "缺口 / 未决", "绑定与试验", "原文"],
      packages.map(pkg => {
        const reasons = Array.isArray(pkg.reasons) && pkg.reasons.length
          ? `<div class="muted">${esc(pkg.reasons.join(", "))}</div>` : "";
        const closeText = pkg.close_status
          ? `${esc(pkg.close_status)}<div class="muted">${esc(pkg.close_recovery || "–")}</div>`
          : "–";
        const gapText = pkg.gaps_count == null && pkg.unresolved_count == null
          ? "–"
          : `缺口 ${fmtInt(pkg.gaps_count)} / 未决 ${fmtInt(pkg.unresolved_count)}`;
        const bindLabel = own(BINDING_STATUS, pkg.binding_status) || String(pkg.binding_status || "–");
        const trialTag = pkg.ledger_trial_id || pkg.registry_trial_id || "–";
        const detailBtn = !pkg.package_sha256
          ? `<span class="muted">不可用</span>`
          : `<button type="button" class="action" data-action="research-package-detail" data-package-id="${esc(pkg.package_id)}" data-digest="${esc(pkg.package_sha256)}">查看原文</button>`;
        return [
          `<code>${esc(pkg.package_id)}</code>`,
          statusBadge(PKG_STATUS, pkg.status) + reasons,
          closeText,
          esc(pkg.plan_schema_id || "–"),
          esc(gapText),
          `${esc(bindLabel)}<div class="muted">${esc(trialTag)}</div>`,
          detailBtn,
        ];
      }),
      "尚无评审包",
    );

    renderTable(
      "research-desk-trials",
      ["序号", "试验 ID", "类别", "结果", "样本分母 / 未决", "独立窗口", "计划摘要", "收益声明"],
      entries.map(entry => {
        const den = entry.denominators || {};
        return [
          esc(fmtInt(entry.sequence)),
          `<code>${esc(entry.trial_id)}</code>`,
          esc(entry.trial_class),
          esc(entry.outcome),
          `${esc(fmtInt(den.sample_denominator))} / ${esc(fmtInt(den.unresolved_samples))} (${esc(den.sample_unit || "–")})`,
          esc(fmtInt(den.independent_windows)),
          `<code>${esc(short(entry.plan_sha256 || "–", 16))}</code>`,
          esc(entry.edge_claim || "–"),
        ];
      }),
      "尚无试验记录",
    );
  } catch (error) {
    if (request !== deskGeneration) return;
    const message = deskFailureMessage(error);
    $("research-desk-status").textContent = message;
    clearDeskViews("数据不可用；旧记录已清除");
  }
}
