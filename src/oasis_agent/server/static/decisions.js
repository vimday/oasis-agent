import { $, badgeHtml, CHART_MAX_POINTS, esc } from "./core.js";

// Shadow journals record integer LP fee pips at decision time. Missing or
// inconsistent bands leave a gap in the historical series.
function feeQuote(decision) {
  const quote = decision.fee_quote;
  if (!quote) return null;
  const {min_fee, effective_fee, max_fee, valid_until_timestamp} = quote;
  if (![min_fee, effective_fee, max_fee, valid_until_timestamp, decision.observed_at].every(Number.isSafeInteger) ||
      decision.observed_at < 0 || valid_until_timestamp < decision.observed_at ||
      min_fee < 0 || min_fee > effective_fee || effective_fee > max_fee || max_fee > 1_000_000) {
    return null;
  }
  return quote;
}

export function decisionRow(decision) {
  const quote = feeQuote(decision);
  const action = decision.range_action?.action_type;
  const proposed = action && action !== "hold";
  const gate = decision.rebalance_allowed === false ? "门禁未通过" : "门禁状态未知";
  return [
    esc(decision.seq),
    badgeHtml(decision.decision),
    esc(quote ? quote.effective_fee : decision.fee_quote == null ? "–" : "无效报价"),
    esc(action ?? "–") + (proposed && decision.rebalance_allowed !== true ? " · " + gate : ""),
    `<button type="button" class="action" data-action="decision-detail" data-seq="${esc(decision.seq)}" data-digest="${esc(decision.digest)}">查看原因与证据</button>`,
  ];
}

const series = [
  ["min_fee", "min", "#a0b2b1", [4, 4]],
  ["max_fee", "max", "#e3b341", [4, 4]],
  ["effective_fee", "effective", "#8be0bd", []],
];

export function drawFeeChart(items) {
  const canvas = $("fee-chart");
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const dpr = window.devicePixelRatio || 1;
  const {width} = canvas.getBoundingClientRect();
  const height = 220;
  canvas.width = Math.max(1, Math.round(width * dpr));
  canvas.height = Math.round(height * dpr);
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);
  ctx.font = "11px monospace";
  ctx.fillStyle = "#a0b2b1";

  const rows = items.slice(-CHART_MAX_POINTS);
  const quotes = rows.map(feeQuote);
  const valid = quotes.filter(Boolean);
  if (!valid.length) {
    const message = rows.length ? "本页无有效费率报价" : "无决策数据";
    canvas.setAttribute("aria-label", message);
    ctx.fillText(message, 12, height / 2);
    return;
  }
  const low = Math.min(...valid.map(q => q.min_fee));
  const high = Math.max(...valid.map(q => q.max_fee));
  canvas.setAttribute("aria-label",
    `本页 ${rows.length} 条决策中有 ${valid.length} 条历史报价，费率上下限为 ${low} 至 ${high} pips`);
  const left = 56, right = Math.max(left, width - 12), top = 32, bottom = height - 24;
  const x = i => rows.length === 1 ? (left + right) / 2 : left + i * (right - left) / (rows.length - 1);
  const y = v => high === low ? (top + bottom) / 2 : top + (high - v) * (bottom - top) / (high - low);

  ctx.strokeStyle = "#30363d";
  ctx.beginPath();
  for (let g = 0; g <= 4; g++) {
    const line = top + (bottom - top) * g / 4;
    ctx.moveTo(left, line);
    ctx.lineTo(right, line);
  }
  ctx.stroke();
  ctx.fillText(String(high), 2, y(high) + 4);
  if (high !== low) ctx.fillText(String(low), 2, y(low) + 4);
  ctx.fillText("#" + rows[0].seq, x(0), height - 4);
  if (rows.length > 1) {
    ctx.textAlign = "right";
    ctx.fillText("#" + rows.at(-1).seq, right, height - 4);
    ctx.textAlign = "left";
  }

  // A filter can remove intermediate decisions even when all visible rows
  // have quotes. Only draw segments between consecutive journal records.
  const connected = i => quotes[i] && quotes[i - 1] && rows[i].seq === rows[i - 1].seq + 1;
  series.forEach(([key, label, color, dash], index) => {
    ctx.fillStyle = ctx.strokeStyle = color;
    ctx.fillText(label, left + index * 48, 14);
    ctx.setLineDash(dash);
    ctx.beginPath();
    quotes.forEach((quote, i) => {
      if (!quote) return;
      if (connected(i)) ctx.lineTo(x(i), y(quote[key]));
      else ctx.moveTo(x(i), y(quote[key]));
    });
    ctx.stroke();
    quotes.forEach((quote, i) => {
      if (!quote || connected(i) || connected(i + 1)) return;
      ctx.beginPath();
      ctx.arc(x(i), y(quote[key]), 3, 0, Math.PI * 2);
      ctx.fill();
    });
  });
}
