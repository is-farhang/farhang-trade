"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  snapshot: null, view: "overview", token: null,
  settingsDirty: false, eventsDirty: false, busy: false,
};

const settingFields = [
  ["POSITION_CHECK_INTERVAL_SECONDS", "Position check", "seconds", "5–60"],
  ["ANALYSIS_INTERVAL_SECONDS", "Analysis cycle", "seconds", "30–300"],
  ["MIN_SIGNAL_STRENGTH", "Entry threshold", "%", "50–90"],
  ["TECHNICAL_WEIGHT", "Technical weight", "ratio", "Weights must total 1.0"],
  ["MACRO_WEIGHT", "Macro weight", "ratio", "Weights must total 1.0"],
  ["NEWS_WEIGHT", "News weight", "ratio", "Weights must total 1.0"],
  ["MIN_TRADE_USD", "Minimum margin", "USD", "$50–$100"],
  ["MAX_TRADE_USD", "Maximum margin", "USD", "$50–$100"],
  ["MAX_OPEN_POSITIONS", "Total position cap", "count", "1–15"],
  ["MAX_POSITIONS_PER_ASSET", "Per-asset cap", "count", "1–15"],
  ["MAX_SAME_DIRECTION_POSITIONS", "Same-side cap", "count", "1–15"],
  ["DYNAMIC_STOP_MIN_USD", "Minimum max-loss", "USD", "$0.25–$5"],
  ["MAX_POSITION_LOSS_USD", "Maximum max-loss", "USD", "$0.25–$5"],
  ["EARLY_PROFIT_ARM_USD", "First lock arms", "USD", "Current $0.50"],
  ["EARLY_PROFIT_FLOOR_USD", "First profit floor", "USD", "Current $0.25"],
  ["SECOND_PROFIT_ARM_USD", "Second lock arms", "USD", "Current $0.75"],
  ["SECOND_PROFIT_FLOOR_USD", "Second profit floor", "USD", "Current $0.50"],
  ["TAKE_PROFIT_USD", "Full take profit", "USD", "Current $0.99"],
  ["OPPOSITE_REVERSAL_EXIT_THRESHOLD", "Opposite reversal", "ratio", "0.50–1.00"],
  ["MAX_RATE_AGE_SECONDS", "Maximum quote age", "seconds", "5–120"],
  ["MAX_ENTRY_SPREAD_PERCENT", "Maximum spread", "%", "0.01–1.00"],
  ["MAX_ENTRY_PRICE_JUMP_PERCENT", "Maximum price jump", "%", "0.05–5.00"],
  ["PRICE_JUMP_COOLDOWN_SECONDS", "Gap cooldown", "minutes", "1–60", 60],
  ["HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS", "Event block before", "minutes", "1–240", 60],
  ["HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS", "Event block after", "minutes", "1–240", 60],
  ["HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS", "Event force-exit lead", "minutes", "0–60", 60],
  ["CATASTROPHIC_LOSS_MULTIPLIER", "Circuit loss multiplier", "ratio", "1.0–10.0"],
  ["REAL_MAX_TRADE_USD", "Maximum Real margin", "USD", "$50–$100; Real amount is capped here"],
  ["REAL_MAX_OPEN_POSITIONS", "Maximum Real positions", "count", "1–3"],
  ["REAL_DAILY_LOSS_LIMIT_USD", "Daily Real loss cap", "USD", "$0.99–$100 gross realized loss"],
  ["REAL_AUTHORIZATION_HOURS", "Real authorization lifetime", "hours", "1–24; expiry blocks new entries"],
];

const money = (value) => {
  const number = Number(value || 0);
  return `${number >= 0 ? "+" : "−"}$${Math.abs(number).toFixed(2)}`;
};
const number = (value, digits = 2) => value == null ? "—" : Number(value).toFixed(digits);
const percent = (value, digits = 1) => `${Number(value || 0).toFixed(digits)}%`;
const signed = (value) => {
  const numeric = Number(value || 0);
  return `${numeric >= 0 ? "+" : ""}${numeric.toFixed(2)}`;
};
const shortTime = (value) => {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Dubai", day: "2-digit", month: "short",
    hour: "2-digit", minute: "2-digit", second: "2-digit"
  }).format(parsed);
};
const setTone = (element, value) => {
  element.classList.remove("positive", "negative", "warning-text");
  if (Number(value) > 0) element.classList.add("positive");
  if (Number(value) < 0) element.classList.add("negative");
};
const setStatus = (element, good, label) => {
  element.classList.toggle("good", Boolean(good));
  element.classList.toggle("bad", !good);
  element.querySelector("span").textContent = label;
};
const cell = (text, className = "") => {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
};

function renderPositions(rows) {
  const targets = [
    { body: $("positions-body"), empty: $("positions-empty"), detail: false },
    { body: $("positions-detail-body"), empty: $("positions-detail-empty"), detail: true },
  ];
  targets.forEach(({ body, empty, detail }) => {
    body.replaceChildren();
    empty.classList.toggle("visible", rows.length === 0);
    rows.forEach((position) => {
      const tr = document.createElement("tr");
      const sideClass = position.direction === "BUY" ? "side-buy" : "side-sell";
      if (detail) {
        tr.append(
          cell(String(position.positionId || "—")), cell(position.asset || "GOLD"),
          cell(position.direction || "—", sideClass), cell(number(position.entryPrice)),
          cell(number(position.currentBrokerStop)), cell(money(position.currentProfit), Number(position.currentProfit) >= 0 ? "positive" : "negative"),
          cell(money(position.peakProfit)), cell(position.profitFloor == null ? "Not armed" : money(position.profitFloor)),
          cell(position.state || "—")
        );
      } else {
        tr.append(
          cell(String(position.positionId || "—")), cell(position.direction || "—", sideClass),
          cell(money(position.margin)), cell(money(position.currentProfit), Number(position.currentProfit) >= 0 ? "positive" : "negative"),
          cell(money(position.peakProfit)), cell(position.profitFloor == null ? "—" : money(position.profitFloor)),
          cell(money(position.maxLossUsd), "negative"), cell(position.state || "—")
        );
      }
      body.append(tr);
    });
  });
}

function renderHistory(metrics) {
  const body = $("history-body");
  body.replaceChildren();
  const rows = metrics.recent || [];
  $("history-empty").classList.toggle("visible", rows.length === 0);
  rows.forEach((trade) => {
    const tr = document.createElement("tr");
    tr.append(
      cell(String(trade.positionId || "—")),
      cell(trade.direction || "—", trade.direction === "BUY" ? "side-buy" : "side-sell"),
      cell(money(trade.margin)), cell(number(trade.entryPrice)), cell(number(trade.exitPrice)),
      cell(money(trade.finalPnL), Number(trade.finalPnL) >= 0 ? "positive" : "negative"),
      cell(trade.closeReason || "—"), cell(shortTime(trade.closeTimestamp))
    );
    body.append(tr);
  });
}

function renderChart(points) {
  const canvas = $("equity-chart");
  const ratio = window.devicePixelRatio || 1;
  const width = Math.max(300, canvas.clientWidth);
  const height = 250;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  ctx.clearRect(0, 0, width, height);
  ctx.strokeStyle = "#252d38";
  ctx.lineWidth = 1;
  for (let line = 1; line < 4; line += 1) {
    const y = (height / 4) * line;
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke();
  }
  if (!points || points.length < 2) {
    ctx.fillStyle = "#8e99a8"; ctx.font = "14px system-ui";
    ctx.fillText("More closed trades are needed for a curve.", 16, height / 2);
    return;
  }
  const values = points.map((point) => Number(point.value));
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
  const span = Math.max(1, max - min);
  const coords = values.map((value, index) => ({
    x: 8 + (index / (values.length - 1)) * (width - 16),
    y: 12 + ((max - value) / span) * (height - 24),
  }));
  const gradient = ctx.createLinearGradient(0, 0, 0, height);
  gradient.addColorStop(0, "rgba(231,189,99,.28)");
  gradient.addColorStop(1, "rgba(231,189,99,0)");
  ctx.beginPath(); ctx.moveTo(coords[0].x, height - 8);
  coords.forEach((point) => ctx.lineTo(point.x, point.y));
  ctx.lineTo(coords[coords.length - 1].x, height - 8); ctx.closePath();
  ctx.fillStyle = gradient; ctx.fill();
  ctx.beginPath(); coords.forEach((point, index) => index ? ctx.lineTo(point.x, point.y) : ctx.moveTo(point.x, point.y));
  ctx.strokeStyle = "#e7bd63"; ctx.lineWidth = 2; ctx.stroke();
}

function renderDefinitionList(element, entries) {
  element.replaceChildren();
  entries.forEach(([term, description]) => {
    const row = document.createElement("div");
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = term; dd.textContent = description;
    row.append(dt, dd); element.append(row);
  });
}

function setDirectionalTone(element, label) {
  const normalized = String(label || "").toUpperCase();
  element.classList.remove("positive", "negative", "warning-text");
  if (normalized === "BUY" || normalized === "STRONG BUY" || normalized === "BULLISH") element.classList.add("positive");
  else if (normalized === "SELL" || normalized === "STRONG SELL" || normalized === "BEARISH") element.classList.add("negative");
  else element.classList.add("warning-text");
}

function scoreRecommendation(score) {
  const numeric = Number(score || 0);
  if (numeric >= 0.60) return "STRONG BUY";
  if (numeric >= 0.20) return "BUY";
  if (numeric <= -0.60) return "STRONG SELL";
  if (numeric <= -0.20) return "SELL";
  return "WAIT";
}

function setObserverHealth(id, status) {
  const element = $(id);
  const normalized = String(status || "waiting").toUpperCase();
  element.textContent = normalized === "OK" ? "LIVE" : normalized.replace("_", " ");
  element.className = `health-badge ${normalized === "OK" ? "" : normalized === "ERROR" ? "danger" : "warning"}`;
}

function renderEth(observer) {
  const technical = observer.technical || {};
  const macro = observer.macro || {};
  const news = observer.news || {};
  const alignment = observer.alignment || {};
  const technicalSignal = technical.signal || "WAIT";
  const macroBias = macro.bias || "NEUTRAL";
  const newsBias = news.bias || "NEUTRAL";
  const alignmentScore = Number(alignment.score || 0);
  const alignmentConfidence = Number(alignment.confidence || 0);
  const alignmentDirection = alignment.direction || "NEUTRAL";

  $("eth-ring-score").textContent = `${alignmentConfidence.toFixed(0)}%`;
  $("eth-score-ring").style.background = `conic-gradient(#8c8cff ${Math.min(100, alignmentConfidence) * 3.6}deg, #252d38 0deg)`;
  const alignmentComponents = alignment.components || {};
  [["eth-tech", alignmentComponents.technical], ["eth-macro", alignmentComponents.macro], ["eth-news", alignmentComponents.news]].forEach(([name, value]) => {
    const numeric = Number(value || 0);
    $(`${name}-bar`).style.width = `${Math.abs(numeric) * 100}%`;
    $(`${name}-bar`).style.background = numeric < 0 ? "#ff6675" : numeric > 0 ? "#4bd49b" : "#8e99a8";
    $(`${name}-value`).textContent = signed(numeric);
  });
  $("eth-alignment-updated").textContent = `Updated ${shortTime(alignment.updated_at)}`;
  $("eth-alignment-reason").textContent = `${alignmentDirection} · ${signed(alignmentScore)} · ${alignment.reason || "Waiting for all three live ETH inputs"}`;
  setDirectionalTone($("eth-alignment-reason"), alignmentDirection);

  $("eth-price").textContent = technical.mid == null
    ? "—"
    : `$${Number(technical.mid).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  $("eth-spread").textContent = technical.spread_percent == null
    ? "Spread —"
    : `Spread ${number(technical.spread_percent, 4)}%`;

  [["eth-technical-summary", technicalSignal], ["eth-technical-signal", technicalSignal],
   ["eth-macro-summary", macroBias], ["eth-macro-bias", macroBias],
   ["eth-news-summary", newsBias], ["eth-news-bias", newsBias]].forEach(([id, value]) => {
    $(id).textContent = value;
    setDirectionalTone($(id), value);
  });

  $("eth-technical-updated").textContent = `Updated ${shortTime(technical.updated_at)}`;
  $("eth-macro-updated").textContent = `Updated ${shortTime(macro.updated_at)}`;
  $("eth-news-updated").textContent = `Updated ${shortTime(news.updated_at)}`;
  setObserverHealth("eth-technical-health", technical.status);
  setObserverHealth("eth-macro-health", macro.status);
  setObserverHealth("eth-news-health", news.status);

  renderDefinitionList($("eth-technical-details"), [
    ["Score", signed(technical.score)],
    ["RSI", number(technical.rsi)],
    ["4-minute momentum", technical.momentum == null ? "—" : `${number(technical.momentum, 4)}%`],
    ["1-minute volatility", technical.volatility == null ? "—" : `${number(technical.volatility, 4)}%`],
    ["Completed candles", technical.samples ?? "—"],
    ["Source", technical.data_source || "—"],
    ["Reason", technical.reason || "Waiting for ETH data"],
  ]);
  renderDefinitionList($("eth-macro-details"), [
    ["Score", signed(macro.score)],
    ["USD index", macro.macro?.USD_BROAD_INDEX?.latest?.value ?? "—"],
    ["US 10Y", macro.macro?.US_10Y_YIELD?.latest?.value ?? "—"],
    ["Fed funds", macro.macro?.FED_FUNDS_RATE?.latest?.value ?? "—"],
    ["10Y breakeven", macro.macro?.BREAKEVEN_INFLATION_10Y?.latest?.value ?? "—"],
    ["Reason", macro.reason || "Waiting for ETH macro data"],
  ]);
  renderDefinitionList($("eth-news-details"), [
    ["Score", signed(news.score)],
    ["Confidence", percent(news.confidence)],
    ["Headlines", news.headline_count ?? "—"],
    ["Model", news.model || "—"],
    ["Reason", news.reason || "Waiting for ETH news data"],
  ]);
}

function renderBtc(observer) {
  const technical = observer.btcTechnical || {};
  const macro = observer.macro || {};
  const news = observer.btcNews || {};
  const alignment = observer.btcAlignment || {};
  const plan = observer.btcTradePlan || {};
  const technicalSignal = technical.status === "ok" ? (technical.signal || "WAIT") : "WAIT";
  const macroBias = macro.bias || "NEUTRAL";
  const newsBias = news.bias || "NEUTRAL";
  const alignmentScore = Number(alignment.score || 0);
  const alignmentConfidence = Number(alignment.confidence || 0);
  const alignmentDirection = alignment.direction || "WAIT";

  $("btc-alignment-direction").textContent = alignmentDirection;
  setDirectionalTone($("btc-alignment-direction"), alignmentDirection);
  $("btc-ring-score").textContent = `${alignmentConfidence.toFixed(0)}%`;
  $("btc-score-ring").style.background = `conic-gradient(#8c8cff ${Math.min(100, alignmentConfidence) * 3.6}deg, #252d38 0deg)`;
  const alignmentComponents = alignment.components || {};
  [["btc-tech", alignmentComponents.technical], ["btc-macro", alignmentComponents.macro], ["btc-news", alignmentComponents.news]].forEach(([name, value]) => {
    const numeric = Number(value || 0);
    $(`${name}-bar`).style.width = `${Math.abs(numeric) * 100}%`;
    $(`${name}-bar`).style.background = numeric < 0 ? "#ff6675" : numeric > 0 ? "#4bd49b" : "#8e99a8";
    $(`${name}-value`).textContent = signed(numeric);
  });
  $("btc-alignment-updated").textContent = `Updated ${shortTime(alignment.updated_at)}`;
  $("btc-alignment-reason").textContent = `${alignmentDirection} · ${signed(alignmentScore)} · ${alignment.reason || "Waiting for all three live BTC inputs"}`;
  setDirectionalTone($("btc-alignment-reason"), alignmentDirection);

  const btcPrice = (value) => value == null
    ? "—"
    : `$${Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const entryRange = plan.entry_low == null || plan.entry_high == null
    ? "—"
    : `${btcPrice(plan.entry_low)} – ${btcPrice(plan.entry_high)}`;
  $("btc-plan-status").textContent = plan.entry_status || "WAIT";
  setDirectionalTone($("btc-plan-status"), plan.entry_status === "ENTRY READY" ? plan.direction : "WAIT");
  $("btc-plan-direction").textContent = plan.direction || "WAIT";
  setDirectionalTone($("btc-plan-direction"), plan.direction);
  $("btc-plan-timeframe").textContent = plan.timeframe || "NONE";
  $("btc-plan-hold").textContent = plan.expected_hold || "—";
  $("btc-plan-up").textContent = `${number(plan.up_pressure, 1)}%`;
  $("btc-plan-down").textContent = `${number(plan.down_pressure, 1)}%`;
  $("btc-plan-up").className = "positive";
  $("btc-plan-down").className = "negative";
  $("btc-plan-updated").textContent = `Updated ${shortTime(plan.updated_at)}`;
  renderDefinitionList($("btc-plan-details"), [
    ["Entry zone", entryRange],
    ["Stop / invalidation", btcPrice(plan.stop_loss)],
    ["Take profit 1", `${btcPrice(plan.take_profit_1)}${plan.risk_reward_1 == null ? "" : ` · ${number(plan.risk_reward_1, 1)}R`}`],
    ["Take profit 2", `${btcPrice(plan.take_profit_2)}${plan.risk_reward_2 == null ? "" : ` · ${number(plan.risk_reward_2, 1)}R`}`],
    ["ATR(14)", btcPrice(plan.atr14)],
    ["Exit rule", plan.exit_condition || "No entry while signals are incomplete or conflicting."],
    ["Why", plan.reason || "Waiting for the weighted overview and completed candles"],
  ]);

  $("btc-live-price").textContent = technical.mid == null
    ? "—"
    : `$${Number(technical.mid).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  $("btc-live-spread").textContent = technical.spread_percent == null
    ? "Spread —"
    : `Spread ${number(technical.spread_percent, 4)}%`;
  [["btc-technical-summary", technicalSignal], ["btc-technical-signal", technicalSignal],
   ["btc-macro-summary", macroBias], ["btc-macro-bias", macroBias],
   ["btc-news-summary", newsBias], ["btc-news-bias", newsBias]].forEach(([id, value]) => {
    $(id).textContent = value;
    setDirectionalTone($(id), value);
  });
  $("btc-technical-updated").textContent = `Updated ${shortTime(technical.updated_at)}`;
  $("btc-macro-updated").textContent = `Updated ${shortTime(macro.updated_at)}`;
  $("btc-news-updated").textContent = `Updated ${shortTime(news.updated_at)}`;
  setObserverHealth("btc-technical-health", technical.status);
  setObserverHealth("btc-macro-health", macro.status);
  setObserverHealth("btc-news-health", news.status);

  renderDefinitionList($("btc-technical-details"), [
    ["Score", signed(technical.score)],
    ["RSI", number(technical.rsi)],
    ["4-minute momentum", technical.momentum == null ? "—" : `${number(technical.momentum, 4)}%`],
    ["1-minute volatility", technical.volatility == null ? "—" : `${number(technical.volatility, 4)}%`],
    ["Completed candles", technical.samples ?? "—"],
    ["Latest completed candle", shortTime(technical.latest_completed_candle)],
    ["Source", technical.data_source || "—"],
    ["Reason", technical.reason || "Waiting for BTC technical data"],
  ]);
  renderDefinitionList($("btc-macro-details"), [
    ["Score", signed(macro.score)],
    ["USD index", macro.macro?.USD_BROAD_INDEX?.latest?.value ?? "—"],
    ["US 10Y", macro.macro?.US_10Y_YIELD?.latest?.value ?? "—"],
    ["Fed funds", macro.macro?.FED_FUNDS_RATE?.latest?.value ?? "—"],
    ["10Y breakeven", macro.macro?.BREAKEVEN_INFLATION_10Y?.latest?.value ?? "—"],
    ["Reason", macro.reason || "Waiting for BTC macro data"],
  ]);
  renderDefinitionList($("btc-news-details"), [
    ["Score", signed(news.score)],
    ["Confidence", percent(news.confidence)],
    ["Headlines", news.headline_count ?? "—"],
    ["Model", news.model || "—"],
    ["Reason", news.reason || "Waiting for BTC AI News data"],
  ]);
}

function renderLongTermAsset(prefix, asset) {
  let direction = asset.bias || "WAITING";
  let reason = asset.reason || "Waiting for completed candles.";
  if (prefix === "btc" && ["ok", "partial"].includes(asset.status)) {
    const fourHour = Number(asset.timeframes?.["4h"]?.score || 0);
    const daily = Number(asset.timeframes?.["1d"]?.score || 0);
    const trendConflict = Math.abs(fourHour) >= 0.20 && Math.abs(daily) >= 0.20 && fourHour * daily < 0;
    direction = trendConflict ? "WAIT" : scoreRecommendation(asset.score);
    if (trendConflict) reason = "4-hour and Daily trends conflict; waiting for alignment.";
  }
  $(`lt-${prefix}-bias`).textContent = direction;
  setDirectionalTone($(`lt-${prefix}-bias`), direction);
  setObserverHealth(`lt-${prefix}-health`, asset.status);
  $(`lt-${prefix}-strength`).textContent = `${Number(asset.strength || 0).toFixed(0)}%`;
  $(`lt-${prefix}-score`).textContent = signed(asset.score);
  setTone($(`lt-${prefix}-score`), asset.score);
  $(`lt-${prefix}-updated`).textContent = shortTime(asset.updated_at);
  $(`lt-${prefix}-reason`).textContent = reason;

  const labels = { "15m": "15 minutes", "1h": "1 hour", "4h": "4 hours", "1d": "Daily" };
  const container = $(`lt-${prefix}-timeframes`);
  container.replaceChildren();
  Object.entries(labels).forEach(([key, label]) => {
    const timeframe = asset.timeframes?.[key] || {};
    const card = document.createElement("div");
    card.className = "timeframe-card";
    const top = document.createElement("div");
    top.className = "timeframe-heading";
    const title = document.createElement("span");
    title.textContent = label;
    const direction = document.createElement("strong");
    const directionLabel = prefix === "btc"
      ? (timeframe.status === "ok" ? scoreRecommendation(timeframe.score) : "WAIT")
      : (timeframe.bias || "WAIT");
    direction.textContent = directionLabel;
    setDirectionalTone(direction, directionLabel);
    top.append(title, direction);
    const score = document.createElement("small");
    score.textContent = `Score ${signed(timeframe.score)} · Strength ${Number(timeframe.strength || 0).toFixed(0)}%`;
    const indicators = document.createElement("small");
    indicators.textContent = timeframe.status === "ok"
      ? `RSI ${number(timeframe.rsi)} · 5-bar ${number(timeframe.momentum5, 2)}% · 20-bar ${number(timeframe.change20, 2)}%`
      : timeframe.reason || "Waiting for data";
    card.append(top, score, indicators);
    container.append(card);
  });
}

function renderLongTerm(observer) {
  const longTerm = observer.longTerm || {};
  const assets = longTerm.assets || {};
  renderLongTermAsset("gold", assets.GOLD || {});
  renderLongTermAsset("eth", assets.ETH || {});
  renderLongTermAsset("btc", assets.BTC || {});
}

function renderSettings(settings) {
  if (state.settingsDirty || $("settings-grid").childElementCount) return;
  const grid = $("settings-grid");
  settingFields.forEach(([key, label, unit, hint, scale = 1]) => {
    const item = document.createElement("div"); item.className = "setting-field";
    const labelElement = document.createElement("label"); labelElement.htmlFor = `setting-${key}`;
    labelElement.textContent = `${label} · ${unit}`;
    let input;
    if (unit === "boolean") {
      input = document.createElement("select");
      [["false", "OFF"], ["true", "ON"]].forEach(([value, text]) => {
        const option = document.createElement("option"); option.value = value; option.textContent = text; input.append(option);
      });
      input.value = String(Boolean(settings[key]));
    } else {
      input = document.createElement("input"); input.type = "number"; input.step = unit === "count" || unit === "seconds" ? "1" : "0.01";
      input.value = settings[key] == null ? "" : Number(settings[key]) / scale;
    }
    input.id = `setting-${key}`; input.dataset.setting = key; input.dataset.scale = String(scale);
    input.addEventListener("input", () => { state.settingsDirty = true; });
    const small = document.createElement("small"); small.textContent = hint;
    item.append(labelElement, input, small); grid.append(item);
  });
}

function collectSettings() {
  const values = {};
  document.querySelectorAll("[data-setting]").forEach((input) => {
    values[input.dataset.setting] = input.tagName === "SELECT"
      ? input.value === "true"
      : Number(input.value) * Number(input.dataset.scale || 1);
  });
  return values;
}

function renderAudit(rows) {
  const body = $("audit-body"); body.replaceChildren();
  const reversed = [...(rows || [])].reverse();
  $("audit-empty").classList.toggle("visible", reversed.length === 0);
  reversed.forEach((row) => {
    const tr = document.createElement("tr");
    const detail = JSON.stringify(row.details || {});
    tr.append(cell(shortTime(row.timestampUTC)), cell(row.action || "—"), cell(row.outcome || "—", row.outcome === "accepted" ? "positive" : "negative"), cell(detail.length > 180 ? `${detail.slice(0, 177)}…` : detail));
    body.append(tr);
  });
}

function renderControls(snapshot) {
  const paused = Boolean(snapshot.operatorControl?.entriesPaused);
  const running = Boolean(snapshot.runner.running);
  const safe = snapshot.positionSummary.managedOpen === 0 && !snapshot.order.pending && !snapshot.order.submissionUncertain;
  $("pause-button").disabled = paused || state.busy;
  const selectedReal = snapshot.mode.selected === "REAL";
  const realArmed = Boolean(snapshot.mode.realAuthorization?.armed);
  $("resume-button").disabled = !paused || !snapshot.mode.executionEnabled || (selectedReal && !realArmed) || state.busy;
  $("start-button").disabled = running || state.busy;
  $("stop-button").disabled = !running || !safe || state.busy;
  $("restart-button").disabled = !running || !safe || state.busy;
  $("circuit-button").disabled = !snapshot.risk.circuitTripped || running || !paused || !safe || state.busy;
  $("control-health").textContent = paused ? "ENTRIES PAUSED" : "ENTRIES ACTIVE";
  $("control-health").className = `health-badge ${paused ? "warning" : ""}`;
  $("control-state").textContent = paused
    ? `New entries are paused: ${snapshot.operatorControl.reason}`
    : "Operator entry control is clear. Event, circuit, price, spread, and exposure guards still apply.";
  $("resume-button").querySelector("span").textContent = `Resume ${snapshot.mode.selected} entries`;
  $("select-demo-button").classList.toggle("selected", snapshot.mode.selected === "DEMO");
  $("select-real-button").classList.toggle("selected", selectedReal);
  const modeSwitchSafe = !running && paused && safe;
  $("select-demo-button").disabled = !modeSwitchSafe || (snapshot.mode.selected === "DEMO" && snapshot.mode.executionEnabled) || state.busy;
  $("select-real-button").disabled = !modeSwitchSafe || selectedReal || state.busy;
  $("arm-real-button").disabled = !modeSwitchSafe || !selectedReal || realArmed || !$("real-risk-ack").checked || state.busy;
  $("disable-execution-button").disabled = !snapshot.mode.executionEnabled && !realArmed || state.busy;
  $("mode-health").textContent = `${snapshot.mode.selected} · ${snapshot.mode.executionEnabled ? "EXECUTION ON" : "EXECUTION OFF"}`;
  $("mode-health").className = `health-badge ${selectedReal ? (realArmed ? "danger" : "warning") : ""}`;
  $("real-auth-detail").textContent = realArmed
    ? `Armed until ${shortTime(snapshot.mode.realAuthorization.expiresAtUTC)} Dubai`
    : snapshot.mode.realAuthorization?.reason || "Not armed";
  $("real-max-trade").textContent = money(snapshot.operatorSettings.REAL_MAX_TRADE_USD).replace("+", "");
  $("real-max-positions").textContent = String(snapshot.operatorSettings.REAL_MAX_OPEN_POSITIONS);
  $("real-daily-cap").textContent = money(snapshot.operatorSettings.REAL_DAILY_LOSS_LIMIT_USD).replace("+", "");
  $("real-auth-hours").textContent = `${snapshot.operatorSettings.REAL_AUTHORIZATION_HOURS}h`;
  renderAudit(snapshot.audit);
}

function render(snapshot) {
  state.snapshot = snapshot;
  setStatus($("runner-status"), snapshot.runner.running, `Runner ${snapshot.runner.running ? "LIVE" : "STOPPED"}`);
  const modeReady = snapshot.mode.selected === "DEMO" || snapshot.mode.realAuthorization?.armed;
  setStatus($("mode-status"), modeReady, `${snapshot.mode.selected} selected`);
  setStatus($("execution-status"), snapshot.mode.executionEnabled, `Execution ${snapshot.mode.executionEnabled ? "ON" : "OFF"}`);
  $("mode-eyebrow").textContent = `LIVE GOLD ${snapshot.mode.selected} OPERATIONS`;
  $("dubai-clock").textContent = `Dubai ${shortTime(snapshot.generatedAtUTC).split(", ").pop()}`;

  const performance = snapshot.performance.sinceSafetyReset;
  $("floating-pnl").textContent = money(snapshot.positionSummary.floatingPnL);
  setTone($("floating-pnl"), snapshot.positionSummary.floatingPnL);
  $("open-count").textContent = `${snapshot.positionSummary.managedOpen} managed position${snapshot.positionSummary.managedOpen === 1 ? "" : "s"}`;
  $("reset-pnl").textContent = money(performance.totalPnL); setTone($("reset-pnl"), performance.totalPnL);
  $("reset-count").textContent = `${performance.count} closed trade${performance.count === 1 ? "" : "s"}`;
  $("win-rate").textContent = percent(performance.winRate);
  $("win-loss").textContent = `${performance.wins} wins · ${performance.losses} losses`;

  const decision = snapshot.decision || {};
  const confidence = Number(decision.signal_strength || 0);
  $("decision-label").textContent = decision.decision || "WAIT";
  $("decision-label").className = decision.decision === "BUY" ? "positive" : decision.decision === "SELL" ? "negative" : "warning-text";
  $("decision-score").textContent = `${confidence.toFixed(1)}% confidence`;
  $("ring-score").textContent = `${confidence.toFixed(0)}%`;
  $("score-ring").style.background = `conic-gradient(#e7bd63 ${Math.min(100, confidence) * 3.6}deg, #252d38 0deg)`;
  const scores = [["tech", decision.technical_score], ["macro", decision.macro_score], ["news", decision.news_score]];
  scores.forEach(([name, value]) => {
    const numeric = Number(value || 0);
    $(`${name}-bar`).style.width = `${Math.abs(numeric) * 100}%`;
    $(`${name}-bar`).style.background = numeric < 0 ? "#ff6675" : numeric > 0 ? "#4bd49b" : "#8e99a8";
    $(`${name}-value`).textContent = signed(numeric);
  });
  $("decision-reason").textContent = decision.block_reason || decision.technical_reason || "Fresh decision is eligible.";
  $("decision-freshness").textContent = `Updated ${shortTime(snapshot.decisionMeta.updatedAt)}`;

  const risk = snapshot.risk;
  const risky = risk.circuitTripped || risk.event.entryBlocked || snapshot.order.safetyBlock;
  $("risk-health").textContent = risky ? "PROTECTED" : "CLEAR";
  $("risk-health").className = `health-badge ${risky ? "warning" : ""}`;
  $("circuit-value").textContent = risk.circuitTripped ? "TRIPPED" : "CLEAR";
  $("circuit-value").className = risk.circuitTripped ? "negative" : "positive";
  $("event-value").textContent = risk.event.entryBlocked ? "ENTRY BLOCKED" : "CLEAR";
  $("event-value").className = risk.event.entryBlocked ? "warning-text" : "positive";
  $("next-event-value").textContent = risk.nextEvent ? `${risk.nextEvent.name} · ${shortTime(risk.nextEvent.timestampUTC)}` : "No future event in calendar";
  $("pending-value").textContent = snapshot.order.pending ? "PENDING" : "NONE";
  $("event-callout").querySelector("strong").textContent = `${snapshot.settings.eventBlockBeforeMinutes}m before · ${snapshot.settings.eventBlockAfterMinutes}m after · exit ${snapshot.settings.eventForceExitBeforeMinutes}m before`;

  renderPositions(snapshot.positions || []);
  renderHistory(performance);
  renderChart(performance.equityCurve);
  $("profit-factor").textContent = performance.profitFactor == null ? "—" : number(performance.profitFactor);
  [["average-win", performance.averageWin], ["average-loss", performance.averageLoss], ["best-trade", performance.bestTrade], ["worst-trade", performance.worstTrade], ["today-pnl", performance.todayPnL]].forEach(([id, value]) => {
    $(id).textContent = money(value); setTone($(id), value);
  });

  const tech = snapshot.technical || {};
  $("technical-signal").textContent = tech.signal || "WAIT";
  renderDefinitionList($("technical-details"), [["RSI", number(tech.rsi)], ["Score", signed(tech.score)], ["Momentum", tech.momentum == null ? "—" : `${number(tech.momentum, 4)}%`], ["Source", tech.data_source || "—"], ["Reason", tech.reason || "—"]]);
  const news = snapshot.news || {};
  $("news-bias").textContent = news.bias || "NEUTRAL";
  renderDefinitionList($("news-details"), [["Score", signed(news.score)], ["Confidence", percent(news.confidence)], ["Model", news.model || "—"], ["Updated", shortTime(news.updatedAt)], ["Reason", news.reason || "—"]]);
  const macro = snapshot.macro || {};
  renderDefinitionList($("macro-details"), [["Updated", shortTime(macro.updated_at)], ["USD index", macro.macro?.USD_BROAD_INDEX?.latest?.value ?? "—"], ["US 10Y", macro.macro?.US_10Y_YIELD?.latest?.value ?? "—"], ["Fed funds", macro.macro?.FED_FUNDS_RATE?.latest?.value ?? "—"], ["10Y breakeven", macro.macro?.BREAKEVEN_INFLATION_10Y?.latest?.value ?? "—"]]);
  renderEth(snapshot.ethObserver || {});
  renderBtc(snapshot.ethObserver || {});
  renderLongTerm(snapshot.ethObserver || {});

  const riskRows = [
    ["Runner process", snapshot.runner.running ? `LIVE · PID ${snapshot.runner.pid}` : "STOPPED"],
    ["Selected environment", `${snapshot.mode.selected} · ${snapshot.mode.stateNamespace} state`],
    ["Execution", snapshot.mode.executionEnabled ? "ENABLED" : "DISABLED"],
    ["Real authorization", snapshot.mode.realAuthorization?.armed ? `ACTIVE UNTIL ${shortTime(snapshot.mode.realAuthorization.expiresAtUTC)}` : "NOT ARMED"],
    ["Real daily realized loss", money(snapshot.mode.realDailyRealizedLoss)],
    ["Risk circuit", risk.circuitTripped ? risk.circuitReason || "TRIPPED" : "CLEAR"],
    ["Event guard", risk.event.reason || "—"],
    ["Order safety block", snapshot.order.safetyBlock ? "ACTIVE" : "CLEAR"],
    ["Submission uncertainty", snapshot.order.submissionUncertain ? "ACTIVE" : "CLEAR"],
  ];
  const riskList = $("risk-detail-list"); riskList.replaceChildren();
  riskRows.forEach(([label, value]) => {
    const row = document.createElement("div"); const span = document.createElement("span"); const strong = document.createElement("strong");
    span.textContent = label; strong.textContent = value; row.append(span, strong); riskList.append(row);
  });
  const eventDetail = $("event-detail"); eventDetail.replaceChildren();
  const eventStrong = document.createElement("strong"); const eventSpan = document.createElement("span");
  eventStrong.textContent = risk.nextEvent?.name || "No future event";
  eventSpan.textContent = risk.nextEvent ? `${shortTime(risk.nextEvent.timestampUTC)} Dubai · ${Math.round(risk.nextEvent.minutesAway)} minutes away` : "Update the protected-event calendar before its coverage ends.";
  eventDetail.append(eventStrong, eventSpan);

  renderSettings(snapshot.operatorSettings || {});
  renderControls(snapshot);
  if (!state.eventsDirty && !$("event-editor").value) {
    $("event-editor").value = JSON.stringify(snapshot.eventSchedule || {}, null, 2);
  }
  $("event-count-label").textContent = `${snapshot.eventSchedule?.events?.length || 0} protected events · coverage ${shortTime(snapshot.eventSchedule?.coverageThroughUTC)}`;
  const trailingName = snapshot.mode.selected === "REAL" ? "real_position_trailing_state.json" : "position_trailing_state.json";
  $("positions-updated").textContent = `Updated ${shortTime(snapshot.freshness[trailingName]?.exists ? snapshot.generatedAtUTC : null)}`;
  $("last-refresh").textContent = `Dashboard refreshed ${shortTime(snapshot.generatedAtUTC)}`;
  $("connection-banner").classList.toggle("hidden", snapshot.errors.length === 0);
  if (snapshot.errors.length) $("connection-banner").textContent = snapshot.errors.join(" · ");
}

async function refresh() {
  try {
    const response = await fetch("/api/snapshot", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
    $("connection-banner").classList.add("hidden");
  } catch (error) {
    $("connection-banner").textContent = `Dashboard data unavailable: ${error.message}. Retrying…`;
    $("connection-banner").classList.remove("hidden");
  }
}

function showToast(message, error = false) {
  const toast = $("toast"); toast.textContent = message;
  toast.className = `toast${error ? " error" : ""}`;
  window.setTimeout(() => toast.classList.add("hidden"), 6000);
}

async function ensureSession() {
  if (state.token) return;
  const response = await fetch("/api/session", { cache: "no-store" });
  if (!response.ok) throw new Error("Could not establish a local control session");
  state.token = (await response.json()).controlToken;
}

async function post(path, payload) {
  await ensureSession();
  state.busy = true;
  if (state.snapshot) renderControls(state.snapshot);
  try {
    const response = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json", "X-Dashboard-Token": state.token },
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || `HTTP ${response.status}`);
    showToast("Action completed safely.");
    await refresh();
    return result.result;
  } finally {
    state.busy = false;
    if (state.snapshot) renderControls(state.snapshot);
  }
}

async function runAction(path, confirmation = null, extra = {}) {
  const payload = { ...extra };
  if (confirmation) {
    const entered = window.prompt(`Type ${confirmation} to continue:`);
    if (entered === null) return;
    payload.confirmation = entered;
  }
  try { await post(path, payload); } catch (error) { showToast(error.message, true); }
}

$("pause-button").addEventListener("click", () => runAction("/api/control/pause", null, { reason: "Paused from local dashboard" }));
$("resume-button").addEventListener("click", () => runAction("/api/control/resume"));
$("start-button").addEventListener("click", () => runAction("/api/control/start", "START"));
$("stop-button").addEventListener("click", () => runAction("/api/control/stop", "STOP"));
$("restart-button").addEventListener("click", () => runAction("/api/control/restart", "RESTART"));
$("circuit-button").addEventListener("click", () => runAction("/api/control/reset-circuit", "RESET CIRCUIT"));
$("select-demo-button").addEventListener("click", () => runAction("/api/mode/select", "SELECT DEMO", { mode: "DEMO" }));
$("select-real-button").addEventListener("click", () => runAction("/api/mode/select", "SELECT REAL", { mode: "REAL" }));
$("real-risk-ack").addEventListener("change", () => { if (state.snapshot) renderControls(state.snapshot); });
$("arm-real-button").addEventListener("click", () => {
  if (!$("real-risk-ack").checked) { showToast("Acknowledge real-money risk first.", true); return; }
  runAction("/api/mode/arm-real", "ENABLE REAL GOLD", { acknowledgeRealMoneyRisk: true });
});
$("disable-execution-button").addEventListener("click", () => runAction("/api/mode/disable", "DISABLE EXECUTION"));

$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const confirmation = window.prompt("Type APPLY SETTINGS to validate and save:");
  if (confirmation === null) return;
  try {
    await post("/api/settings/apply", { confirmation, settings: collectSettings() });
    state.settingsDirty = false;
    $("settings-grid").replaceChildren();
    await refresh();
  } catch (error) { showToast(error.message, true); }
});

$("event-editor").addEventListener("input", () => { state.eventsDirty = true; });
$("save-events-button").addEventListener("click", async () => {
  let schedule;
  try { schedule = JSON.parse($("event-editor").value); } catch (error) { showToast(`Invalid JSON: ${error.message}`, true); return; }
  const confirmation = window.prompt("Type APPLY EVENTS to validate and save:");
  if (confirmation === null) return;
  try {
    await post("/api/events/apply", { confirmation, schedule });
    state.eventsDirty = false;
    await refresh();
  } catch (error) { showToast(error.message, true); }
});

document.querySelectorAll(".nav-item").forEach((button) => {
  button.addEventListener("click", () => {
    state.view = button.dataset.view;
    document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item === button));
    document.querySelectorAll(".view").forEach((panel) => panel.classList.toggle("active", panel.dataset.panel === state.view));
    $("view-title").textContent = button.textContent;
    if (state.view === "performance" && state.snapshot) renderChart(state.snapshot.performance.sinceSafetyReset.equityCurve);
  });
});

window.addEventListener("resize", () => {
  if (state.snapshot && state.view === "performance") renderChart(state.snapshot.performance.sinceSafetyReset.equityCurve);
});

ensureSession().catch((error) => showToast(error.message, true));
refresh();
setInterval(refresh, 2000);
