// Vigil Capital dashboard controller. ES module (loaded with type="module").
import { applyLook, openAppearance } from "./appearance.js";
import { initAsk, loadAsk } from "./ask.js";
import { openConnections } from "./connections.js";
import { drawDonut, lineChart, proximityBar, sparkSvg } from "./chart.js";

const PORTFOLIO_MS = 20 * 60 * 1000;
const NEWS_MS = 30 * 60 * 1000;
const CALENDAR_DAYS = 150;
const TAB_STORAGE_KEY = "vigil_active_tab";
const VIEW_STORAGE_KEY = "vigil_history_view";
const NEWS_SHOWN = 12;
// Tab name -> the part of the address after "#".
const TABS = { swing: "#swing", dividend: "#dividends", income: "#income", ask: "#ask" };
const ACCOUNT_LABEL = { GIA: "Invest (GIA)", ISA: "Stocks ISA", SIPP: "SIPP", CASH_ISA: "Cash ISA" };
const CHART_HUES = 8;  // --c1 to --c8 in themes.css

const state = {
  activeTab: "swing",
  portfolio: null,
  swingPortfolio: null,
  realised: null,
  realisedBook: "all",
  realisedTimeframe: "all",
  realisedBreakdown: "month",
  news: null,
  newsAll: false,
  history: null,
  historyDays: 365,
  historyView: "value",
  twice: new Set(),  // tickers held in more than one account
};
try {
  if (localStorage.getItem(VIEW_STORAGE_KEY) === "compare") state.historyView = "compare";
} catch { /* ignore storage restrictions */ }
// Overlapping loads of the same view: only the newest may draw. Without this a
// slow earlier reply overwrites the one the user is waiting for.
const loads = {};
function newestLoad(key) {
  const n = (loads[key] = (loads[key] || 0) + 1);
  return () => loads[key] === n;
}
const $ = (sel, root = document) => root.querySelector(sel);
const el = (id) => document.getElementById(id);

// --------------------------------------------------------------------------
// Formatting helpers
// --------------------------------------------------------------------------
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
// Only allow http/https hrefs (block javascript:/data: etc.). Server validates
// too; this is defence-in-depth on the rendering sink.
function safeHref(u) {
  try {
    const p = new URL(u, location.href);
    return (p.protocol === "http:" || p.protocol === "https:") ? p.href : "#";
  } catch { return "#"; }
}
function num(n, dp = 2) {
  if (n == null || isNaN(n)) return "—";
  return Number(n).toLocaleString("en-GB", { minimumFractionDigits: dp, maximumFractionDigits: dp });
}
function gbp(n, dp = 2) { return n == null || isNaN(n) ? "—" : "£" + num(n, dp); }
// Local calendar date as YYYY-MM-DD (the default for trade/dividend dates).
function todayISO() {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}
// Format a price/amount in its native quote currency. UK trusts (BRSC.L) quote
// in pence ("GBp"/"GBX" → trailing "p"); USD/GBP get a leading symbol.
function nativePrice(n, currency, dp = 2) {
  if (n == null || isNaN(n)) return "—";
  const c = currency || "USD";
  if (c === "GBp" || c === "GBX") return num(n, dp) + "p";
  const sym = c === "GBP" ? "£" : c === "USD" ? "$" : "";
  return sym + num(n, dp) + (sym ? "" : " " + esc(c));  // esc: c is upstream data
}
// Short unit label for the currency a quote/target is expressed in.
function curUnit(currency) {
  const c = currency || "USD";
  if (c === "GBp" || c === "GBX") return "p";
  return c === "GBP" ? "£" : c === "USD" ? "$" : esc(c);
}
// <option>s for a purchase price-currency <select>, pre-selecting `sel`.
function priceCurrencyOptions(sel) {
  const s = sel === "GBX" ? "GBp" : sel;
  return [
    ["GBP", "GBP (£ paid)"],
    ["GBp", "GBp (pence paid)"],
    ["USD", "USD ($ quote)"],
  ].map(([v, l]) => `<option value="${v}"${v === s ? " selected" : ""}>${l}</option>`).join("");
}
function pct(n, dp = 2) { return n == null || isNaN(n) ? "—" : num(n, dp) + "%"; }
function shares(n) {
  if (n == null || isNaN(n)) return "—";
  return Number(n).toLocaleString("en-GB", { maximumFractionDigits: 4 });
}
function signClass(n) { return n == null ? "flat" : n > 0 ? "pos" : n < 0 ? "neg" : "flat"; }
function signed(n, fmt) {
  if (n == null || isNaN(n)) return `<span class="flat">—</span>`;
  const sign = n > 0 ? "+" : "";
  return `<span class="${signClass(n)}">${sign}${fmt(Math.abs(n)).replace(/^([£$])/, n < 0 ? "-$1" : "$1")}</span>`;
}
function signedPct(n) {
  if (n == null || isNaN(n)) return `<span class="flat">—</span>`;
  const sign = n > 0 ? "+" : "";
  return `<span class="${signClass(n)}">${sign}${num(n)}%</span>`;
}
function shortDate(s) {
  if (!s) return "—";
  const day = s.length === 10;  // a date alone is the same day everywhere; a time is local
  const d = new Date(s + (day ? "T00:00:00Z" : ""));
  if (isNaN(d)) return esc(s);
  return d.toLocaleDateString("en-GB",
    { day: "2-digit", month: "short", ...(day && { timeZone: "UTC" }) });
}
// Keeps "ex 18 Dec 2025" on one line when the text around it has to wrap.
const unbroken = (s) => s.replace(/ /g, "\u00a0");
// With the year: for ledgers that span more than one.
function fullDate(s) {
  if (!s) return "—";
  const d = new Date(s + "T00:00:00Z");
  if (isNaN(d)) return esc(s);
  return d.toLocaleDateString("en-GB",
    { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" });
}
const TIMEFRAME_LABEL = {
  month: "this month",
  "30d": "last 30d",
  "90d": "last 90d",
  ytd: "this year",
  tax_year: "UK tax year",
  "1y": "last 12m",
  all: "all time",
};
function formatMonth(ym) {
  if (!ym) return "—";
  const d = new Date(ym + "-01T00:00:00Z");
  if (isNaN(d)) return esc(ym);
  return d.toLocaleDateString("en-GB", { month: "short", year: "numeric", timeZone: "UTC" });
}
const ALERT_LABEL = {
  none: "—", target_hit: "Target hit", approaching_target: "Near target",
  approaching_stop: "Near stop", stop_breached: "Stop breached",
};

// --------------------------------------------------------------------------
// Shared pieces of markup
// --------------------------------------------------------------------------
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"></use></svg>`;

// The big figure at the top of a tab. `value` and each delta are ready-made HTML.
// A delta with nothing to show (false) is left out.
function renderHero(id, { label, value, deltas }) {
  el(id).innerHTML = `
    <p class="hero-label">${esc(label)}</p>
    <p class="hero-value">${value}</p>
    <p class="hero-deltas">${deltas.filter(([v]) => v).map(([v, note]) => `<span><b>${v}</b> ${esc(note)}</span>`).join("")}</p>`;
}
// The row of smaller figures below it.
function renderCards(id, cards) {
  el(id).innerHTML = cards.map((c) => `
    <div class="card">
      <div class="label">${esc(c.label)}</div>
      <div class="value">${c.html || esc(c.value)}</div>
      <div class="sub2">${c.sub || "&nbsp;"}</div>
    </div>`).join("");
}
const acctBadge = (type) =>
  `<span class="badge ${esc((type || "").toLowerCase())}">${esc(type)}</span>`;
// The ticker, with its account where the same share is held in another one too.
const inAccount = (ticker, type) =>
  esc(ticker) + (state.twice.has(ticker) ? ` <span class="muted">${esc(type)}</span>` : "");
function noteTwice(p) { state.twice = new Set(p.in_two_accounts || []); }
// A cell that can name itself when the table is shown as cards.
const cell = (label, html, cls = "num") =>
  `<td role="cell" class="${cls}" data-l="${esc(label)}">${html}</td>`;
// Widths and positions from data. The CSP forbids style attributes, so markup
// carries data-w and this sets the value through the CSSOM.
function applyWidths(root) {
  root.querySelectorAll("[data-w]").forEach((x) => { x.style.width = x.dataset.w + "%"; });
  root.querySelectorAll("[data-x]").forEach((x) => { x.style.left = x.dataset.x + "%"; });
}
// Marks one button of a group as the chosen one.
function pressOne(buttons, isOn) {
  buttons.forEach((b) => {
    b.classList.toggle("active", isOn(b));
    b.setAttribute("aria-pressed", String(isOn(b)));
  });
}
// Shows a button as working; returns the function that puts it back.
function setBusy(btn, text) {
  const label = $(".lbl", btn), before = label.textContent;
  btn.disabled = true;
  btn.classList.add("is-busy");
  label.textContent = text;
  return () => {
    btn.disabled = false;
    btn.classList.remove("is-busy");
    label.textContent = before;
  };
}

// --------------------------------------------------------------------------
// API
// --------------------------------------------------------------------------
// A redirect from the API means the login gate in front of the app (Authentik,
// Cloudflare Access) wants a new sign-in. Reloading the page takes the user there,
// but not while a form is open or being saved, as that would lose what they typed.
const RELOAD_KEY = "vigil_signin_reload";
function signInAgain(method) {
  let last = 0;
  try { last = Number(sessionStorage.getItem(RELOAD_KEY)) || 0; } catch { /* ignore */ }
  if (method === "GET" && el("modal-overlay").hidden && Date.now() - last > 60000) {
    try { sessionStorage.setItem(RELOAD_KEY, String(Date.now())); } catch { /* ignore */ }
    location.reload();
  }
  throw new Error("your sign-in has expired — reload the page to sign in again");
}
async function api(method, url, body) {
  const res = await request(method, url, body);
  let json = null;
  try { json = await res.json(); } catch { /* something other than Vigil answered */ }
  if (!json || json.success === false) {
    throw new Error((json && json.error) || "unexpected reply from the server");
  }
  return json.data;
}
// The checked response itself, for replies that arrive bit by bit.
async function request(method, url, body, signal) {
  const opts = { method, headers: {}, redirect: "manual", signal };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  if (res.type === "opaqueredirect") signInAgain(method);
  if (res.status === 401) {  // login enabled and the session has expired
    location.assign("/login?next=" + encodeURIComponent(location.pathname));
    throw new Error("login required");
  }
  if (!res.ok) {
    let json = null;
    try { json = await res.json(); } catch { /* non-JSON */ }
    throw new Error((json && json.error) || `${res.status} ${res.statusText}`);
  }
  return res;
}
const getJSON = (u) => api("GET", u);

let toastTimer = null;
function toast(msg, kind = "ok") {
  const t = el("toast");
  t.textContent = msg;
  t.className = "toast " + kind;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3200);
}

// --------------------------------------------------------------------------
// Tab switching & persistence
// --------------------------------------------------------------------------
function tabFromHash() {
  const h = (location.hash || "").toLowerCase();
  if (h === "#income" || h === "#realised") return "income";
  if (h === "#dividends" || h === "#dividend") return "dividend";
  if (h === "#swing") return "swing";
  if (h === "#ask") return "ask";
  return null;
}

function getInitialTab() {
  const fromHash = tabFromHash();
  if (fromHash) return fromHash;
  try {
    const saved = localStorage.getItem(TAB_STORAGE_KEY);
    if (saved in TABS) return saved;
  } catch { /* ignore storage restrictions */ }
  return "swing";
}

function switchTab(tab, { updateHash = true, load = true } = {}) {
  const next = tab in TABS ? tab : "swing";
  state.activeTab = next;
  try { localStorage.setItem(TAB_STORAGE_KEY, next); } catch { /* ignore */ }

  el("tab-swing").hidden = next !== "swing";
  el("tab-dividend").hidden = next !== "dividend";
  el("tab-income").hidden = next !== "income";
  el("tab-ask").hidden = next !== "ask";

  const btns = {
    swing: el("tab-btn-swing"),
    dividend: el("tab-btn-dividend"),
    income: el("tab-btn-income"),
    ask: el("tab-btn-ask"),
  };
  for (const [k, btn] of Object.entries(btns)) {
    if (!btn) continue;
    btn.classList.toggle("active", k === next);
    btn.setAttribute("aria-selected", k === next ? "true" : "false");
  }

  if (updateHash) {
    const targetHash = TABS[next];
    if (location.hash !== targetHash) {
      try { history.replaceState(null, "", targetHash); } catch { /* ignore */ }
    }
  }
  if (load) loadActiveTab();
}

function updateBookCounts(p) {
  const counts = (p && p.book_counts) || {};
  const sw = el("tab-count-swing");
  const dv = el("tab-count-dividend");
  if (sw) sw.textContent = counts.swing != null ? String(counts.swing) : "";
  if (dv) dv.textContent = counts.dividend != null ? String(counts.dividend) : "";
}

function updateIncomeBadge(totalGbp) {
  const inc = el("tab-count-income");
  if (!inc || totalGbp == null || isNaN(totalGbp)) return;
  const sign = totalGbp < 0 ? "-" : "";
  inc.textContent = `${sign}£${Math.round(Math.abs(totalGbp)).toLocaleString("en-GB")}`;
}

// --------------------------------------------------------------------------
// Rendering — Swing tab
// --------------------------------------------------------------------------
function renderSwingSummary(p) {
  const s = p.summary;
  const closedCount = s.closed_trades_count ?? 0;
  renderHero("swing-hero", {
    label: "Swing book value", value: gbp(s.total_value_gbp),
    deltas: [[signed(s.price_gain_gbp, gbp), "open"], [s.price_gain_pct != null && signedPct(s.price_gain_pct), "on cost"],
      [gbp(s.total_cost_gbp), "paid"]],
  });
  renderCards("swing-summary-cards", [
    { label: "Realised profit", html: signed(s.realised_gain_gbp, gbp),
      sub: `Dividends ${gbp(s.dividends_received_gbp_all_time)}` },
    { label: "Total return", html: signed(s.total_return_gbp, gbp),
      sub: signedPct(s.total_return_pct) },
    { label: "Win rate", value: s.win_rate_pct != null ? pct(s.win_rate_pct, 1) : "—",
      sub: closedCount > 0 ? `${s.winning_trades ?? 0} won, ${s.losing_trades ?? 0} lost` : "No closed trades" },
    { label: "Closed trades", value: String(closedCount), sub: "All time" },
  ]);
}

// Open profit and loss, one bar per position from a shared zero line.
function renderSwingPnl(active) {
  const box = el("swing-pnl");
  const rows = active.filter((h) => h.price_gain_gbp != null)
    .sort((a, b) => b.price_gain_gbp - a.price_gain_gbp);
  if (!rows.length) {
    box.innerHTML = `<div class="pnl-none"><p>${active.length ? "No prices yet." : "No open swing positions."}</p>${
      active.length ? "" : `<button class="btn" data-action="add-holding">${icon("plus")}<span>Add holding</span></button>`}</div>`;
    return;
  }
  const lo = Math.min(0, ...rows.map((h) => h.price_gain_gbp));
  const hi = Math.max(0, ...rows.map((h) => h.price_gain_gbp));
  const at = (v) => ((v - lo) / ((hi - lo) || 1)) * 100;
  box.innerHTML = rows.map((h) => {
    const v = h.price_gain_gbp;
    return `
    <button class="pnl-row" data-action="manage" data-id="${h.id}" title="Manage ${esc(h.ticker)}">
      <strong>${inAccount(h.ticker, h.account_type)}</strong>
      <span class="pnl-track"><i class="${v < 0 ? "is-loss" : "is-gain"}"
        data-x="${at(Math.min(0, v)).toFixed(2)}" data-w="${Math.max(0.6, at(Math.abs(v) + lo)).toFixed(2)}"></i>
        <em data-x="${at(0).toFixed(2)}"></em></span>
      <span class="pnl-num">${signed(v, gbp)}<small>${signedPct(h.price_gain_pct)}</small></span>
    </button>`;
  }).join("");
  applyWidths(box);
}

function alertPill(h) {
  const s = h.split_waiting;
  return (s ? `<span class="alert-pill split_waiting" title="Split on ${esc(s.split_date)}. The price is for new shares and your number is still of old ones. Record the split, or sync Trading 212.">${splitText(s)} split</span>` : "")
    + (h.alert_state && h.alert_state !== "none"
      ? `<span class="alert-pill ${esc(h.alert_state)}">${ALERT_LABEL[h.alert_state] || "—"}</span>` : "");
}

function renderProximity(h) {
  if (h.split_waiting && h.split_waiting.held_alert) return `<div class="prox-cell">${alertPill(h)}</div>`;
  const bar = proximityBar(h.range_position_pct, h.alert_state);
  const parts = [];
  if (h.target_distance_pct != null) {
    parts.push(h.target_distance_pct <= 0
      ? "target hit"
      : `${num(h.target_distance_pct, 1)}% below target`);
  }
  if (h.stop_distance_pct != null) {
    parts.push(h.stop_distance_pct <= 0
      ? "stop hit"
      : `${num(h.stop_distance_pct, 1)}% above stop`);
  }
  const pill = alertPill(h);
  if (!bar && !parts.length && !pill) return `<span class="muted">—</span>`;
  return `
    <div class="prox-cell">
      ${bar}${pill}
      ${parts.length ? `<small class="prox-meta">${esc(parts.join(", "))}</small>` : ""}
    </div>`;
}

// Marks a cost that isn't settled yet: a dollar trade with no exchange rate stored.
function fxMark(h) {
  return h.fx_approximate
    ? ` <span class="muted" title="Approximate: the exchange rate for a dollar trade isn't known yet, so today's is used. It is filled in automatically.">≈</span>` : "";
}

function renderSwingHoldings(p) {
  const body = el("swing-holdings-body");
  const active = (p.holdings || []).filter(
    (h) => (h.shares || 0) > 0 || (h.closed_trades_count || 0) === 0
  );
  el("swing-holdings-count").textContent =
    `${active.length} position${active.length === 1 ? "" : "s"}`;
  renderSwingPnl(active);
  if (!active.length) {
    body.innerHTML = `<tr><td colspan="9" class="empty">No active swing positions. Use “Add holding” to start one.</td></tr>`;
    return;
  }
  body.innerHTML = active.map((h) => {
    const acct = acctBadge(h.account_type);
    const isAged = h.days_held != null && h.days_held >= 14;
    const daysHtml = h.days_held != null
      ? `<span class="days-pill${isAged ? " aged" : ""}" title="${isAged ? "Held 14+ days: review the reason for the trade" : `Opened ${esc(h.opened_date || "")}`}">${isAged ? icon("warn") : ""}${h.days_held}d</span>`
      : `<span class="muted">—</span>`;
    return `
    <tr role="row" class="row-alert-${esc(h.alert_state)}">
      <td role="cell" class="cell-id">
        <div class="ticker-cell">
          <strong>${esc(h.ticker)} ${acct}</strong>
          <span class="co">${esc(h.name || "")}</span>
        </div>
      </td>
      ${cell("Shares", shares(h.shares))}
      ${cell("Average cost", gbp(h.avg_cost_gbp_per_share, 4) + fxMark(h))}
      ${cell("Price", nativePrice(h.current_price_usd, h.quote_currency) + staleMark(h))}
      ${cell("Value", gbp(h.current_value_gbp), "num cell-value")}
      ${cell("Open profit", `<div class="dual">${signed(h.price_gain_gbp, gbp)}<small>${signedPct(h.price_gain_pct)}</small></div>`)}
      ${cell("Held", daysHtml)}
      ${cell("Stop to target", renderProximity(h), "cell-prox")}
      <td role="cell" class="cell-act"><div class="row-actions"><button class="btn btn-sm" data-action="manage" data-id="${h.id}">Manage</button></div></td>
    </tr>`;
  }).join("");
}

// --------------------------------------------------------------------------
// Rendering — Money Made tab
// --------------------------------------------------------------------------
function renderIncomeSummary(data) {
  const s = (data && data.summary) || {};
  const closedCount = s.closed_trades_count ?? 0;
  const divCount = s.dividends_count ?? 0;
  const tf = data && data.timeframe;
  const book = { swing: "Swing book, ", dividend: "Dividend book, " }[data && data.book] || "";
  const when = TIMEFRAME_LABEL[tf] || tf || "all time";
  renderHero("income-hero", {
    label: `Money made, ${book ? book.toLowerCase() : ""}${when}`,
    value: signed(s.total_realised_gbp, gbp),
    deltas: [[signed(s.realised_stock_gain_gbp, gbp), "from selling"],
      [gbp(s.realised_dividends_gbp), "from dividends"],
      [s.interest_gbp ? gbp(s.interest_gbp) : false, "interest"]],
  });
  renderCards("income-summary-cards", [
    { label: "Profit from selling", html: signed(s.realised_stock_gain_gbp, gbp),
      sub: closedCount ? `Sold for ${gbp(s.total_proceeds_gbp)}, cost ${gbp(s.total_cost_gbp)}` : "No closed sales" },
    { label: "From dividends", value: gbp(s.realised_dividends_gbp),
      sub: s.tax_withheld_gbp > 0 ? `After about ${gbp(s.tax_withheld_gbp)} US tax`
        : `${divCount} payment${divCount === 1 ? "" : "s"} received` },
    { label: "Win rate", value: s.win_rate_pct != null ? pct(s.win_rate_pct, 1) : "—",
      sub: closedCount > 0 ? `${s.winning_trades ?? 0} won, ${s.losing_trades ?? 0} lost` : "No closed trades" },
    { label: "Closed trades", value: String(closedCount),
      sub: closedCount ? "Matched by HMRC rules" : "Record a sale under Manage" },
  ]);
}

const gbpAxis = (v) => {
  const a = Math.abs(v), sign = v < 0 ? "-£" : "£";
  return a >= 10000 ? `${sign}${num(a / 1000, a % 1000 ? 1 : 0)}K`
    : sign + Number(a.toFixed(2)).toLocaleString("en-GB");
};
const signedGbp = (v) => (v > 0 ? "+" : v < 0 ? "-" : "") + gbp(Math.abs(v));

// Running total of money made. One event is drawn as a rise from £0 the day before.
function drawRealised(series) {
  let rows = (series || []).filter((r) => r && r.date);
  if (rows.length === 1) {
    const before = new Date(Date.parse(rows[0].date + "T00:00:00Z") - 86400000).toISOString().slice(0, 10);
    rows = [{ date: before, cumulative_total_gbp: 0, cumulative_stock_gain_gbp: 0, cumulative_dividends_gbp: 0, cumulative_interest_gbp: 0 }, ...rows];
  }
  const line = (key) => rows.map((r) => ({ date: r.date, value: r[key] || 0 }));
  lineChart(el("realised-chart"), rows.length ? [
    { name: "Total", cls: "s-main", area: true, points: line("cumulative_total_gbp") },
    { name: "Selling", cls: "s-sell", points: line("cumulative_stock_gain_gbp") },
    { name: "Dividends", cls: "s-div", dash: true, points: line("cumulative_dividends_gbp") },
    ...(rows.some((r) => r.cumulative_interest_gbp)
      ? [{ name: "Interest", cls: "s-ref", dots: true, points: line("cumulative_interest_gbp") }] : []),
  ] : [], { zero: true, format: signedGbp, axis: gbpAxis, key: el("realised-key"),
    label: "Running total of money made", empty: "No sales or dividends in this period" });
}

function renderIncomePeriods(data) {
  const rows = (data && data.periods) || [];
  const body = el("income-periods-body");
  if (!body) return;
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="7" class="empty">No period summary available.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((p) => {
    const wl = p.closed_trades_count > 0 ? `${p.winning_trades}, ${p.losing_trades}` : "—";
    const active = p.timeframe === state.realisedTimeframe ? " active" : "";
    return `
    <tr class="period-row${active}" data-action="set-realised-timeframe" data-tf="${esc(p.timeframe)}">
      <td>${esc(p.label)}</td>
      <td class="num">${p.closed_trades_count}</td>
      <td class="num muted">${esc(wl)}</td>
      <td class="num"><strong>${signed(p.realised_stock_gain_gbp, gbp)}</strong></td>
      <td class="num">${gbp(p.realised_dividends_gbp)}</td>
      <td class="num">${gbp(p.interest_gbp)}</td>
      <td class="num">${signed(p.total_realised_gbp, gbp)}</td>
    </tr>`;
  }).join("");
}

function renderIncomeBreakdown(data) {
  const isYear = state.realisedBreakdown === "year";
  const col = el("income-breakdown-col");
  if (col) col.textContent = isYear ? "Year" : "Month";
  const rows = (data && (isYear ? data.by_year : data.by_month)) || [];
  const body = el("income-breakdown-body");
  if (!body) return;
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="7" class="empty">No realised sales or dividends in this filter.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((r) => {
    const label = isYear ? esc(r.year) : esc(formatMonth(r.month));
    const wl = r.closed_trades_count > 0 ? `${r.winning_trades}, ${r.losing_trades}` : "—";
    return `
    <tr>
      <td><strong>${label}</strong></td>
      <td class="num">${r.closed_trades_count}</td>
      <td class="num muted">${esc(wl)}</td>
      <td class="num"><strong>${signed(r.realised_stock_gain_gbp, gbp)}</strong></td>
      <td class="num">${gbp(r.realised_dividends_gbp)}</td>
      <td class="num">${gbp(r.interest_gbp)}</td>
      <td class="num">${signed(r.total_realised_gbp, gbp)}</td>
    </tr>`;
  }).join("");
}

function renderIncomeByTicker(data) {
  const rows = (data && data.by_ticker) || [];
  el("income-by-ticker-summary").textContent =
    `${rows.length} ticker${rows.length === 1 ? "" : "s"} with realised income`;
  const body = el("income-by-ticker-body");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="6" class="empty">No realised sales or received dividends in this filter.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((r) => {
    const bookBadge = `<span class="badge ${r.book === "swing" ? "swing" : "dividend"}">${esc(r.book)}</span>`;
    return `
    <tr>
      <td><strong>${esc(r.ticker)}</strong> ${acctBadge(r.account_type)} ${bookBadge}</td>
      <td class="num">${r.closed_trades_count}</td>
      <td class="num">${signed(r.realised_stock_gain_gbp, gbp)}</td>
      <td class="num">${gbp(r.realised_dividends_gbp)}</td>
      <td class="num">${signed(r.total_realised_gbp, gbp)}</td>
      <td><div class="row-actions"><button class="btn btn-sm" data-action="manage" data-id="${r.holding_id}">Manage</button></div></td>
    </tr>`;
  }).join("");
}

function renderClosedTrades(data) {
  const s = (data && data.summary) || {};
  const trades = (data && data.closed_trades) || [];
  const cnt = s.closed_trades_count ?? 0;
  el("closed-trades-summary").innerHTML =
    `${cnt} trade${cnt === 1 ? "" : "s"}, ${signed(s.realised_stock_gain_gbp, gbp)}`;

  const body = el("closed-trades-body");
  if (!trades.length) {
    body.innerHTML = `<tr><td colspan="9" class="empty">No closed trades in this filter.</td></tr>`;
    return;
  }
  body.innerHTML = trades.map((t) => {
    const bookBadge = `<span class="badge ${t.book === "swing" ? "swing" : "dividend"}">${esc(t.book)}</span>`;
    return `
    <tr>
      <td><strong>${esc(t.ticker)}</strong> ${acctBadge(t.account_type)} ${bookBadge}</td>
      <td>${fullDate(t.open_date)}</td>
      <td>${fullDate(t.close_date)}</td>
      <td class="num">${t.holding_days != null ? `${t.holding_days}d` : "—"}</td>
      <td class="num">${shares(t.shares)}</td>
      <td class="num">${gbp(t.cost_gbp)}</td>
      <td class="num">${gbp(t.proceeds_gbp)}</td>
      <td class="num"><div class="dual">${signed(t.realised_pnl_gbp, gbp)}<small>${signedPct(t.realised_pnl_pct)}</small></div></td>
      <td><div class="row-actions"><button class="btn btn-sm" data-action="manage" data-id="${t.holding_id}">Manage</button></div></td>
    </tr>`;
  }).join("");
}

function renderReceivedDividends(data) {
  const s = (data && data.summary) || {};
  const rows = (data && data.received_dividends) || [];
  const cnt = rows.length;
  el("received-dividends-summary").innerHTML =
    `${cnt} payment${cnt === 1 ? "" : "s"}, ${gbp(s.realised_dividends_gbp)}`;
  const body = el("received-dividends-body");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="7" class="empty">No received dividends in this filter.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((d) => {
    const bookBadge = `<span class="badge ${d.book === "swing" ? "swing" : "dividend"}">${esc(d.book)}</span>`;
    const meta = [d.source, d.note].filter(Boolean).join(", ");
    return `
    <tr>
      <td><strong>${esc(d.ticker)}</strong> ${acctBadge(d.account_type)} ${bookBadge}</td>
      <td>${fullDate(d.pay_date || d.date)}</td>
      <td>${fullDate(d.ex_date)}</td>
      <td class="num">${shares(d.shares)}</td>
      <td class="num"${d.tax_withheld_gbp > 0 ? ` title="After about ${gbp(d.tax_withheld_gbp)} US tax"` : ""}>${signed(d.amount_gbp, gbp)}</td>
      <td class="muted">${esc(meta || "—")}</td>
      <td><div class="row-actions"><button class="btn btn-sm" data-action="manage" data-id="${d.holding_id}">Manage</button></div></td>
    </tr>`;
  }).join("");
}

// --------------------------------------------------------------------------
// Rendering — Dividends tab (preserved layout)
// --------------------------------------------------------------------------
function renderSummary(p) {
  const s = p.summary;
  const left = s.xirr_excluded_tickers || [];
  renderHero("dividend-hero", {
    label: "Portfolio value", value: gbp(s.total_value_gbp),
    deltas: [[signed(s.price_gain_gbp, gbp), "on price"], [s.price_gain_pct != null && signedPct(s.price_gain_pct), "on cost"],
      [gbp(s.total_cost_gbp), "paid"]],
  });
  renderCards("summary-cards", [
    { label: "Return with dividends", html: signed(s.total_return_gbp, gbp),
      sub: signedPct(s.total_return_pct) + (s.xirr_pct == null ? "" : `, ${pct(s.xirr_pct)} a year`)
        + (left.length ? ` <span title="Holdings with an undated trade or no current price can't be time-weighted">(without ${esc(left.join(", "))})</span>` : "") },
    { label: "Realised gain", html: signed(s.realised_gain_gbp, gbp),
      sub: `Dividends ${gbp(s.dividends_received_gbp_all_time)}` },
    { label: "Projected income a year", value: gbp(s.projected_annual_income_gbp),
      sub: s.projected_withheld_gbp > 0 ? `After ${gbp(s.projected_withheld_gbp)} US tax`
        : `${gbp(s.projected_annual_income_gbp == null ? null : s.projected_annual_income_gbp / 12)} a month` },
    { label: "Yield on cost", value: pct(s.blended_yield_on_cost_pct),
      sub: `${pct(s.blended_yield_on_value_pct)} on value` },
    { label: "Income, last 12 months", value: gbp(s.income_12m_gbp),
      sub: `All time ${gbp(s.income_all_time_gbp)}` },
    { label: "Income, last 30 days", value: gbp(s.income_30d_gbp), sub: "Received" },
  ]);
}

function renderHoldings(p) {
  const body = el("holdings-body");
  el("holdings-count").textContent = `${p.holdings.length} position${p.holdings.length === 1 ? "" : "s"}`;
  if (!p.holdings.length) {
    body.innerHTML = `<tr><td colspan="10" class="empty">No dividend holdings yet. Use “Add holding” to start.</td></tr>`;
    return;
  }
  body.innerHTML = p.holdings.map((h) => {
    const acct = acctBadge(h.account_type);
    const sold = (h.shares || 0) === 0 && (h.closed_trades_count || 0) > 0;
    const alert = alertPill(h);
    const soldBadge = sold
      ? ` <span class="badge closed" title="Position closed: see Money made">Sold</span>` : "";
    const yoc = h.yield_on_cost_pct == null ? "—"
      : `<span class="${h.beats_mortgage ? "beat" : "miss"}">${num(h.yield_on_cost_pct)}%</span>`;
    const yov = h.yield_on_value_pct == null ? "—" : `${num(h.yield_on_value_pct)}%`;
    return `
    <tr role="row" class="row-alert-${esc(h.alert_state)}${sold ? " row-sold" : ""}">
      <td role="cell" class="cell-id">
        <div class="ticker-cell">
          <strong>${esc(h.ticker)} ${acct}${soldBadge}</strong>
          <span class="co">${esc(h.name || "")}</span>
          ${alert}
        </div>
      </td>
      ${cell("Shares", shares(h.shares))}
      ${cell("Average cost", gbp(h.avg_cost_gbp_per_share, 4) + fxMark(h))}
      ${cell("Price", nativePrice(h.current_price_usd, h.quote_currency) + staleMark(h))}
      <td role="cell" class="num spark" data-l="30 days" data-spark="${esc(h.ticker)}"></td>
      ${cell("Value", `<div class="dual">${gbp(h.current_value_gbp)}<small class="muted">${sold ? "sold" : pct(h.allocation_pct, 1)}</small></div>`, "num cell-value")}
      ${cell("Price gain", `<div class="dual">${signed(h.price_gain_gbp, gbp)}<small>${signedPct(h.price_gain_pct)}</small></div>`)}
      ${cell("Total return", `<div class="dual">${signed(h.total_return_gbp, gbp)}<small>${signedPct(h.total_return_pct)}</small></div>`)}
      ${cell("Yield on cost, value", `<div class="dual"${h.withholding_pct > 0 ? ` title="After ${num(h.withholding_pct, 0)}% tax taken before it's paid"` : ""}>${yoc}<small class="muted">${yov}</small></div>`)}
      <td role="cell" class="cell-act"><div class="row-actions"><button class="btn btn-sm" data-action="manage" data-id="${h.id}">Manage</button></div></td>
    </tr>`;
  }).join("");
}

// A holding keeps its colour whatever its size: the first eight added get a hue
// each, any more share the neutral one (they are still named in the list).
function renderAllocation(p) {
  const slot = {};
  [...p.holdings].sort((a, b) => a.id - b.id)
    .forEach((h, i) => { slot[h.id] = i < CHART_HUES ? i + 1 : 0; });
  const items = p.holdings.filter((h) => (h.current_value_gbp || 0) > 0)
    .sort((a, b) => (slot[a.id] || 99) - (slot[b.id] || 99) || a.id - b.id);
  drawDonut(el("alloc-chart"),
    items.map((h) => ({ label: state.twice.has(h.ticker) ? `${h.ticker} ${h.account_type}` : h.ticker, value: h.current_value_gbp, slot: slot[h.id] })),
    { total: items.length ? gbp(p.summary.total_value_gbp, 0) : "", caption: "total" });
  el("alloc-legend").innerHTML = items.length
    ? items.map((h) => `
      <li data-part="${esc(state.twice.has(h.ticker) ? `${h.ticker} ${h.account_type}` : h.ticker)}"><span class="sw c${slot[h.id]}"></span>
        <span>${inAccount(h.ticker, h.account_type)}</span> <span class="lpct">${pct(h.allocation_pct, 1)}</span></li>`).join("")
    : `<li class="empty">No valued holdings</li>`;
}

function renderBenchmarks(p) {
  const b = p.benchmarks, s = p.summary;
  const cmp = (v, t) => v == null ? "" :
    `<span class="cmp ${v >= t ? "beat" : "miss"}" title="${v >= t ? "Beats" : "Below"} ${pct(t)}">${icon(v >= t ? "check" : "close")}<span class="sr-only">${v >= t ? "beats it" : "below it"}</span></span>`;
  el("benchmarks-list").innerHTML = `
    <li><span>Mortgage rate</span><span class="bval">${pct(b.mortgage_pct)}</span></li>
    <li><span>ISA / savings rate</span><span class="bval">${pct(b.isa_pct)}</span></li>
    <li><span>Your yield on cost ${cmp(s.blended_yield_on_cost_pct, b.mortgage_pct)}</span>
        <span class="bval">${pct(s.blended_yield_on_cost_pct)}</span></li>
    <li><span>Your yield on value ${cmp(s.blended_yield_on_value_pct, b.isa_pct)}</span>
        <span class="bval">${pct(s.blended_yield_on_value_pct)}</span></li>`;
}

// A moment: the time alone if it was today, else with its day.
function moment(iso) {
  const t = new Date(iso || "");
  if (isNaN(t)) return "";
  const time = t.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  return t.toDateString() === new Date().toDateString() ? time : `${shortDate(iso)}, ${time}`;
}
const staleMark = (h) => h.price_stale
  ? ` <span class="muted" title="${esc(h.price_as_of ? `Price from ${moment(h.price_as_of)}` : "Cached price")}">∗</span>` : "";

function renderStatus(p) {
  const s = p.summary, old = s.stale_prices || [];
  const from = moment(s.prices_as_of).split(", ")[0];  // an older day needs no time
  el("status-line").innerHTML =
    `${from ? `<span title="When Yahoo was last asked">Prices from ${esc(from)}</span>` : ""}<span class="status-fx">${from ? ", " : ""}$1 is £${num(s.fx_gbp_per_usd, 4)}</span>`;
  const banner = el("alert-banner");
  if (s.values_incomplete) {
    banner.hidden = false;
    banner.className = "banner warn";
    const tickers = (s.unpriced_tickers || []).join(", ");
    banner.textContent = `No live price for ${tickers || "some holdings"} — totals, gain/loss and allocation cover only priced positions. Try Refresh.`;
  } else if (s.fx_fallback) {
    banner.hidden = false;
    banner.className = "banner warn";
    banner.textContent = "No live or cached FX rate — £ values for USD holdings use an approximate rate and today's history point was not recorded. Try Refresh.";
  } else if (s.prices_stale || s.fx_stale) {
    banner.hidden = false;
    banner.className = "banner warn";
    const oldest = moment(old.map((r) => r.as_of).sort()[0]);
    banner.textContent = old.length
      ? `Yahoo didn't answer for ${old.length > 4 ? `${old.length} holdings` : old.map((r) => r.ticker).join(", ")}, so ${
        old.length === 1 ? "its price is" : "some prices are"} from ${oldest}. Try Refresh.`
      : "The exchange rate couldn't be updated, so the last one is used. Try Refresh.";
  } else {
    banner.hidden = true;
  }
}

function receiveButton(r) {
  return `<button class="btn btn-sm cal-receive" data-action="receive-dividend"
      data-hid="${r.holding_id}" data-ticker="${esc(r.ticker)}"
      data-shares="${r.shares ?? ""}" data-proj="${r.projected_amount_gbp ?? ""}" data-tax="${r.withholding_pct || ""}"
      data-aps="${r.amount_per_share ?? ""}" data-cur="${esc(r.currency || "")}"
      data-ex="${esc(r.ex_date || "")}" data-pay="${esc(r.pay_date || "")}"
      title="Record this dividend as received">${icon("check")}<span>Received</span></button>`;
}

const taxNote = (r) => r.withholding_pct > 0
  ? `Estimate, after ${num(r.withholding_pct, 0)}% US tax (${gbp(r.projected_gross_gbp)} before it)` : "Estimate";

// Payments recorded as the amount before US tax.
function renderBeforeTax(rows) {
  const over = rows.reduce((t, r) => t + r.amount_gbp - r.after_tax_gbp, 0);
  el("before-tax-panel").hidden = !rows.length;
  el("before-tax-summary").textContent = `${rows.length}, about ${gbp(over)} too much`;
  el("before-tax-list").innerHTML = rows.map((r) => `
    <li>
      <span class="cal-date">${r.date ? shortDate(r.date) : "No date"}</span>
      <div class="cal-main">
        <strong>${inAccount(r.ticker, r.account_type)}</strong>
        <small>recorded as ${gbp(r.amount_gbp)}</small>
      </div>
      <span class="cal-amt" title="After ${num(r.withholding_pct, 0)}% tax">${gbp(r.after_tax_gbp)}</span>
      <div class="cal-actions">
        <button class="btn btn-sm" data-action="settle-tax" data-id="${r.id}" data-deduct="1">Take off ${num(r.withholding_pct, 0)}%</button>
        <button class="btn btn-sm btn-ghost" data-action="settle-tax" data-id="${r.id}" title="The recorded amount is what arrived">It's right</button>
      </div>
    </li>`).join("");
}
async function loadBeforeTax() {
  const newest = newestLoad("before-tax");
  try {
    const rows = await getJSON("/api/dividends/before-tax");
    if (newest()) renderBeforeTax(rows);
  } catch { if (newest()) el("before-tax-panel").hidden = true; }
}

const splitText = (s) => `${num(s.new_shares, 4).replace(/\.?0+$/, "")} for ${num(s.old_shares, 4).replace(/\.?0+$/, "")}`;

// What a new split did to the target and stop-loss, to add to a sentence.
const splitLevels = (s) => s.target_price || s.stop_loss ? "; target and stop-loss changed to match"
  : s.levels_kept ? "; check your target and stop-loss, which weren't changed" : "";

// Splits that Yahoo lists and the user hasn't settled.
async function loadSplits() {
  const newest = newestLoad("splits");
  let rows = [];
  try { rows = await getJSON("/api/splits/suggested"); } catch { /* only a suggestion */ }
  if (!newest()) return;
  el("splits-panel").hidden = !rows.length;
  el("splits-summary").textContent = String(rows.length || "");
  el("splits-list").innerHTML = rows.map((r) => {
    const data = `data-id="${r.holding_id}" data-day="${esc(r.split_date)}" data-new="${r.new_shares}" data-old="${r.old_shares}"`;
    return `
    <li>
      <div class="cal-main">
        <strong>${inAccount(r.ticker, r.account_type)}, ${splitText(r)}</strong>
        <small>${unbroken(fullDate(r.split_date))}: ${shares(r.shares_now)} shares would become ${shares(r.shares_then)}</small>
      </div>
      <div class="cal-actions cal-end">
        <button class="btn btn-sm" data-action="settle-split" ${data}>Record split</button>
        <button class="btn btn-sm btn-ghost" data-action="settle-split" data-ignore ${data} title="The number you typed in already allows for it">Already counted</button>
      </div>
    </li>`;
  }).join("");
}

// Past dividends with nothing recorded against them yet.
function renderUnconfirmed(rows) {
  const total = rows.reduce((s, r) => s + (r.projected_amount_gbp || 0), 0);
  el("unconfirmed-panel").hidden = !rows.length;
  el("unconfirmed-summary").textContent = `${rows.length}, about ${gbp(total)}`;
  el("unconfirmed-list").innerHTML = rows.map((r) => `
    <li>
      <span class="cal-date">${shortDate(r.pay_date || r.ex_date)}</span>
      <div class="cal-main">
        <strong>${inAccount(r.ticker, r.account_type)}</strong>
        <small>${shares(r.shares)} shares${r.ex_date ? ", " + unbroken("ex " + fullDate(r.ex_date)) : ""}</small>
      </div>
      <span class="cal-amt pending" title="${taxNote(r)}">${
        r.projected_amount_gbp != null ? "~" + gbp(r.projected_amount_gbp)
          : nativePrice(r.amount_per_share, r.currency, 4)}</span>
      <div class="cal-actions">
        ${receiveButton(r)}
        <button class="btn btn-sm btn-ghost" data-action="dismiss-dividend" data-id="${r.id}"
          data-ticker="${esc(r.ticker)}" title="This wasn't paid to me: stop asking">Not paid</button>
      </div>
    </li>`).join("");
}

function renderCalendar(rows) {
  const list = el("calendar-list");
  if (!rows.length) { list.innerHTML = `<li class="empty">No upcoming dividends</li>`; return; }
  list.innerHTML = rows.map((r) => {
    // Once ex has passed, the next event is the payment — lead with the pay date.
    const primary = r.awaiting_payment ? (r.pay_date || r.ex_date) : (r.ex_date || r.pay_date);
    const amt = r.projected_amount_gbp != null ? gbp(r.projected_amount_gbp)
      : nativePrice(r.amount_per_share, r.currency, 4);
    const btn = receiveButton(r);
    return `
    <li>
      <span class="cal-date">${shortDate(primary)}</span>
      <div class="cal-main">
        <strong>${inAccount(r.ticker, r.account_type)}</strong>
        <small${r.awaiting_payment ? ' class="is-pending"' : ""}>${[r.awaiting_payment && "awaiting payment",
          r.ex_date && unbroken("ex " + shortDate(r.ex_date)),
          r.pay_date && unbroken("pays " + shortDate(r.pay_date))].filter(Boolean).join(", ")}</small>
      </div>
      <span class="cal-amt${r.awaiting_payment ? " pending" : ""}" title="${taxNote(r)}">${amt}</span>
      ${btn}
    </li>`;
  }).join("");
}

// Pre-filled "record received" modal launched from a calendar row.
function openReceiveDividend(d) {
  // Vigil keeps trade prices in pounds, pence or dollars: anything else is typed in pounds.
  const dripCur = ["USD", "GBP", "GBp", "GBX"].includes(d.cur) ? d.cur : "GBP";
  const proj = d.proj !== "" ? d.proj : "";
  openModal(`Record ${d.ticker} dividend received`, `
    <form data-form="dividend-receive" data-id="${esc(d.hid)}"
          data-ex="${esc(d.ex)}" data-pay="${esc(d.pay)}"
          data-aps="${esc(d.aps)}" data-cur="${esc(d.cur)}" data-drip-cur="${dripCur}">
      <p class="hint">Confirm what reached your account (£). Filled in with the estimate${
        d.ex ? ` for the ${esc(d.ex)} ex-date` : ""}${d.tax ? `, after ${num(d.tax, 0)}% US tax` : ""}.</p>
      <div class="row2">
        <div class="field"><label>Amount received (£)</label>
          <input name="amount_received_gbp" type="number" step="any" value="${esc(proj)}" required></div>
        <div class="field"><label>Shares at record</label>
          <input name="shares_at_record" type="number" step="any" value="${esc(d.shares)}"></div>
      </div>
      <div class="row2">
        <div class="field"><label>Pay date</label>
          <input name="pay_date" type="date" value="${esc(d.pay)}"></div>
        <div class="field"><label>Note</label>
          <input name="note" type="text" placeholder="optional"></div>
      </div>
      <div class="section-title">Reinvested? (DRIP — optional)</div>
      <div class="row2">
        <div class="field"><label>Reinvested shares</label>
          <input name="drip_shares" type="number" step="any" placeholder="0"></div>
        <div class="field"><label>at price / share (${curUnit(dripCur)})</label>
          <input name="drip_price" type="number" step="any"></div>
      </div>
      <p class="hint">If you reinvested this dividend, enter the shares &amp; price
        and a matching purchase tranche is added automatically.</p>
      <div class="form-error" data-err></div>
      <div class="actions">
        <button type="button" class="btn" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Record received</button>
      </div>
    </form>`);
}

function renderNews(feed) {
  const list = el("news-list");
  el("news-status").textContent = feed.stale ? "cached" : "";
  if (!feed.items || !feed.items.length) {
    el("news-more").hidden = true;
    list.innerHTML = `<li class="empty">No recent news for your tickers</li>`;
    return;
  }
  const items = feed.items.slice(0, 40);
  const more = el("news-more");
  more.hidden = items.length <= NEWS_SHOWN;
  more.textContent = state.newsAll ? "Show fewer" : `Show all ${items.length}`;
  list.innerHTML = items.slice(0, state.newsAll ? 40 : NEWS_SHOWN).map((n) => `
    <li>
      <span class="n-tick">${esc(n.ticker)}</span>
      <a href="${esc(safeHref(n.link))}" target="_blank" rel="noopener noreferrer">${esc(n.title)}</a>
      <span class="n-meta">${esc(n.publisher || "")}${n.published ? ", " + shortDate(n.published) : ""}</span>
    </li>`).join("");
}

// --------------------------------------------------------------------------
// Loaders
// --------------------------------------------------------------------------
async function refreshIncomeBadge() {
  try {
    const r = await getJSON("/api/realised?book=all&timeframe=all");
    updateIncomeBadge(r && r.summary && r.summary.total_realised_gbp);
  } catch { /* non-fatal */ }
}

async function loadSwing() {
  const newest = newestLoad("swing");
  try {
    const p = await getJSON("/api/portfolio?book=swing");
    if (!newest()) return;
    state.swingPortfolio = p;
    noteTwice(p);
    updateBookCounts(p);
    renderStatus(p);
    renderSwingSummary(p);
    renderSwingHoldings(p);
    refreshIncomeBadge();
  } catch (e) {
    toast("Failed to load swing book: " + e.message, "err");
  }
}

async function loadRealised() {
  const newest = newestLoad("realised");
  el("tab-income").classList.add("is-loading");  // keeps the old figures, dimmed
  try {
    const url = `/api/realised?book=${encodeURIComponent(state.realisedBook)}`
      + `&timeframe=${encodeURIComponent(state.realisedTimeframe)}`;
    const data = await getJSON(url);
    if (!newest()) return;
    state.realised = data;
    renderIncomeSummary(data);
    renderIncomePeriods(data);
    renderIncomeBreakdown(data);
    drawRealised(data.series);
    renderIncomeByTicker(data);
    renderClosedTrades(data);
    renderReceivedDividends(data);
    if (state.realisedBook === "all" && state.realisedTimeframe === "all") {
      updateIncomeBadge(data && data.summary && data.summary.total_realised_gbp);
    }
  } catch (e) {
    if (!newest()) return;
    drawRealised([]);
    toast("Failed to load money made history: " + e.message, "err");
  } finally {
    if (newest()) el("tab-income").classList.remove("is-loading");
  }
}

async function loadIncome() {
  await Promise.all([loadRealised(), loadAccounts()]);
  await loadHeader();
}

// The counts and status line, on tabs that don't load a portfolio of their own.
async function loadHeader() {
  if (el("status-line").textContent !== "Loading…" && el("tab-count-swing").textContent !== "") return;
  try {
    const p = await getJSON("/api/portfolio?book=all");
    noteTwice(p);
    updateBookCounts(p);
    renderStatus(p);
    refreshIncomeBadge();
  } catch { /* non-fatal */ }
}

async function loadDividend() {
  const newest = newestLoad("dividend");
  try {
    const p = await getJSON("/api/portfolio?book=dividend");
    if (!newest()) return;
    state.portfolio = p;
    noteTwice(p);
    updateBookCounts(p);
    renderSummary(p); renderHoldings(p); renderAllocation(p);
    renderBenchmarks(p); renderStatus(p);
    renderSectors(p); renderConcentration(p); renderTax(p);
    loadCalendar("dividend");
    loadUnconfirmed("dividend");
    loadBeforeTax();
    loadHistory("dividend");
    loadSparklines("dividend");
    loadNews("dividend");
    refreshIncomeBadge();
  } catch (e) {
    toast("Failed to load portfolio: " + e.message, "err");
  }
}

async function loadActiveTab() {
  loadSplits();
  if (state.activeTab === "dividend") {
    await loadDividend();
  } else if (state.activeTab === "income") {
    await loadIncome();
  } else if (state.activeTab === "ask") {
    await Promise.all([loadAsk(), loadHeader()]);
  } else {
    await loadSwing();
  }
}

function renderSectors(p) {
  const list = el("sector-list");
  const rows = p.sector_allocation || [];
  if (!rows.length) { list.innerHTML = `<li class="empty">—</li>`; return; }
  list.innerHTML = rows.map((r) => `
    <li><span>${esc(r.sector)}</span> <span class="lpct">${pct(r.pct, 1)}</span>
      <span class="meter"><i data-w="${Math.max(0, Math.min(100, r.pct || 0)).toFixed(2)}"></i></span></li>`).join("");
  applyWidths(list);
}

function renderTax(p) {
  const rows = p.tax_years || [];
  const panel = el("tax-panel");
  if (!rows.length) { panel.hidden = true; return; }
  panel.hidden = false;
  el("tax-body").innerHTML = rows.map((r) => `
    <tr>
      <td>${esc(r.tax_year)}</td>
      <td class="num">${gbp(r.dividend_income_gbp)}</td>
      <td class="num muted">${gbp(r.foreign_tax_gbp)}</td>
      <td class="num muted">${gbp(r.dividend_allowance_gbp)}</td>
      <td class="num">${gbp(r.taxable_dividend_gbp)}</td>
      <td class="num">${gbp(r.interest_gbp)}</td>
      <td class="num">${signed(r.realised_gain_gbp, gbp)}</td>
      <td class="num muted">${gbp(r.cgt_allowance_gbp)}</td>
      <td class="num">${gbp(r.taxable_gain_gbp)}</td>
    </tr>`).join("");
}

function renderConcentration(p) {
  const banner = el("concentration-note");
  const w = (p.summary && p.summary.concentration_warnings) || [];
  if (!w.length) { banner.hidden = true; return; }
  const parts = w.map((x) => x.type === "holding"
    ? `${x.label} is ${num(x.pct, 1)}% of the book`
    : `the ${x.label} sector is ${num(x.pct, 1)}% of it`);
  banner.hidden = false;
  banner.textContent = "Concentration: " + parts.join(", ");
}

// Growth of the book excluding money added or withdrawn: each day's return is
// the change in total return (gains + dividends) over the previous day's value,
// chained. Raw value would count every new purchase as "performance".
function performanceIndex(snaps) {
  const out = [];
  let idx = 100, prev = null;
  for (const s of snaps) {
    if (s.total_value_gbp == null || s.total_return_gbp == null) continue;
    if (prev && prev.total_value_gbp > 0) {
      idx *= 1 + (s.total_return_gbp - prev.total_return_gbp) / prev.total_value_gbp;
    }
    out.push({ date: s.date, value: idx });
    prev = s;
  }
  return out;
}

async function loadHistory(book = "dividend") {
  const newest = newestLoad("history");
  try {
    const snaps = await getJSON(`/api/snapshots?days=${state.historyDays}&book=${encodeURIComponent(book)}`);
    let bench = { points: [] };
    if (snaps.length >= 2) {
      // Ask for the benchmark over the span we actually have history for (so
      // "All" isn't compared against decades of SPY), then clip to it.
      const spanDays = Math.ceil(
        (Date.now() - Date.parse(snaps[0].date + "T00:00:00Z")) / 86400000) + 7;
      bench = await getJSON(`/api/benchmark?days=${spanDays}`).catch(() => ({ points: [] }));
    }
    if (!newest()) return;
    state.history = { snaps, bench };
  } catch {
    if (!newest()) return;
    state.history = { snaps: [], bench: { points: [] } };
  }
  drawHistory();
}

// Percentage change from the first point.
function rebased(points) {
  const first = points.length && points[0].value;
  return first ? points.map((p) => ({ date: p.date, value: (p.value / first - 1) * 100 })) : [];
}

// Two views of the same days: what the book was worth, or how it performed next to
// the benchmark. They need different scales, so they are never on one chart.
function drawHistory() {
  const { snaps, bench } = state.history || { snaps: [], bench: { points: [] } };
  const name = bench.ticker || "benchmark";
  const from = snaps.length ? snaps[0].date : "";
  const perf = rebased(performanceIndex(snaps));
  const index = rebased((bench.points || []).filter((p) => p.date >= from)
    .map((p) => ({ date: p.date, value: p.close })));
  const canCompare = perf.length >= 2 && index.length >= 2;
  const compare = canCompare && state.historyView === "compare";
  const button = el("history-compare");
  button.textContent = `Against ${name}`;
  button.disabled = !canCompare;
  pressOne(document.querySelectorAll("[data-action=set-history-view]"),
    (b) => (b.dataset.view === "compare") === compare);
  el("history-title").textContent = compare ? "Performance, without money added" : "Portfolio value";
  // The figure beside it already says "Portfolio value"; the heading is for screen readers then.
  el("history-title").classList.toggle("is-plain", !compare);
  const signedP = (v) => (v > 0 ? "+" : "") + num(v, 1) + "%";
  if (compare) {
    lineChart(el("history-chart"), [
      { name: "Portfolio", cls: "s-main", area: true, points: perf },
      { name, cls: "s-ref", points: index },
    ], { zero: true, format: signedP, axis: (v) => (v > 0 ? "+" : "") + Number(v.toFixed(2)) + "%",
      key: el("history-key"), label: `Performance against ${name}` });
  } else {
    lineChart(el("history-chart"), [{ name: "Value", cls: "s-main", area: true,
      points: snaps.map((r) => ({ date: r.date, value: r.total_value_gbp })) }],
    { format: gbp, axis: gbpAxis, key: el("history-key"), label: "Portfolio value",
      empty: "Not enough history yet. A point is added each day." });
  }
}

function setHistoryView(view) {
  state.historyView = view === "compare" ? "compare" : "value";
  try { localStorage.setItem(VIEW_STORAGE_KEY, state.historyView); } catch { /* ignore */ }
  drawHistory();
}

async function loadSparklines(book = "dividend") {
  const newest = newestLoad("sparklines");
  try {
    const data = await getJSON(`/api/sparklines?book=${encodeURIComponent(book)}`);
    if (!newest()) return;
    document.querySelectorAll("[data-spark]").forEach((cell) => {
      const s = data[cell.getAttribute("data-spark")];
      cell.innerHTML = s ? sparkSvg(s.points) : `<span class="muted">—</span>`;
    });
  } catch { /* leave cells blank */ }
}

function setHistoryRange(days, btn) {
  state.historyDays = parseInt(days, 10) || 0;
  pressOne(document.querySelectorAll("[data-action=set-range]"), (b) => b === btn);
  loadHistory();
}

function setRealisedBook(book, btn) {
  state.realisedBook = book || "all";
  pressOne(document.querySelectorAll("[data-action=set-realised-book]"), (b) => b === btn);
  loadRealised();
}

function setRealisedTimeframe(tf) {
  state.realisedTimeframe = tf || "all";
  pressOne(document.querySelectorAll("#income-controls [data-tf]"),
    (b) => b.dataset.tf === state.realisedTimeframe);
  loadRealised();
}

function setBreakdownGranularity(gran) {
  state.realisedBreakdown = gran === "year" ? "year" : "month";
  pressOne(document.querySelectorAll("#income-breakdown-panel [data-gran]"),
    (b) => b.dataset.gran === state.realisedBreakdown);
  renderIncomeBreakdown(state.realised);
}

async function loadCalendar(book = "dividend") {
  const newest = newestLoad("calendar");
  el("calendar-window").textContent = `next ${CALENDAR_DAYS} days`;
  try {
    const rows = await getJSON(
      `/api/dividends/calendar?days=${CALENDAR_DAYS}&book=${encodeURIComponent(book)}`);
    if (newest()) renderCalendar(rows);
  } catch {
    if (newest()) el("calendar-list").innerHTML = `<li class="empty">Calendar unavailable</li>`;
  }
}

async function loadUnconfirmed(book = "dividend") {
  const newest = newestLoad("unconfirmed");
  try {
    const rows = await getJSON(`/api/dividends/unconfirmed?book=${encodeURIComponent(book)}`);
    if (newest()) renderUnconfirmed(rows);
  } catch { if (newest()) el("unconfirmed-panel").hidden = true; }
}

async function loadNews(book = "dividend") {
  const newest = newestLoad("news");
  try {
    const f = await getJSON(`/api/news?book=${encodeURIComponent(book)}`);
    if (!newest()) return;
    state.news = f;
    renderNews(f);
  } catch {
    if (newest()) el("news-list").innerHTML = `<li class="empty">News unavailable</li>`;
  }
}

// --------------------------------------------------------------------------
// Modals
// --------------------------------------------------------------------------
// Ties each label to its box: clicking it then works, and screen readers name the box.
let fieldCount = 0;
function labelFields(root) {
  root.querySelectorAll(".field").forEach((field) => {
    const label = $("label", field), box = $("input, select, textarea", field);
    if (!label || !box) return;
    box.id = box.id || `field-${fieldCount += 1}`;
    label.htmlFor = box.id;
  });
}
let modalOpener = null;  // gets the keyboard focus back when the dialog closes
function openModal(title, bodyHTML, { sheet = false } = {}) {
  if (el("modal-overlay").hidden) modalOpener = document.activeElement;
  el("modal-title").textContent = title;
  el("modal-body").innerHTML = bodyHTML;
  labelFields(el("modal-body"));
  el("modal-overlay").classList.toggle("is-sheet", sheet);  // to one side, page visible
  el("modal-overlay").hidden = false;
  const first = $("input, select, textarea", el("modal-body")) || $(".modal .icon-btn");
  if (first) first.focus();
}
function closeModal() {
  el("modal-overlay").hidden = true;
  el("modal-body").innerHTML = "";
  let back = modalOpener;
  if (back && !back.isConnected && back.dataset.action) {
    // Saving redraws the table behind the dialog: find the same button again.
    back = [...document.querySelectorAll(`[data-action="${back.dataset.action}"]`)]
      .find((x) => x.dataset.id === back.dataset.id && x.className === back.className && x.offsetParent);
  }
  if (back && back.isConnected) back.focus();
  modalOpener = null;
}
// Tab and Shift+Tab stay inside the open dialog.
function keepFocusInModal(e) {
  const items = [...document.querySelectorAll(
    ".modal a[href], .modal button, .modal input, .modal select, .modal textarea")]
    .filter((x) => !x.disabled && x.type !== "hidden" && x.offsetParent);
  if (!items.length) return;
  const first = items[0], last = items[items.length - 1];
  const inside = items.includes(document.activeElement);
  if (e.shiftKey && (document.activeElement === first || !inside)) {
    e.preventDefault(); last.focus();
  } else if (!e.shiftKey && (document.activeElement === last || !inside)) {
    e.preventDefault(); first.focus();
  }
}

function fieldsHolding(h = {}) {
  const defaultBook = state.activeTab === "dividend" ? "dividend" : "swing";
  const book = h.book || defaultBook;
  return `
    <div class="row2">
      <div class="field"><label>Book</label>
        <select name="book">
          <option value="swing"${book === "swing" ? " selected" : ""}>Short-Term / Swing</option>
          <option value="dividend"${book === "dividend" ? " selected" : ""}>Dividends</option>
        </select></div>
      <div class="field"><label>Account type</label>
        <select name="account_type">
          <option value="GIA"${h.account_type === "GIA" ? " selected" : ""}>Invest (GIA)</option>
          <option value="ISA"${h.account_type === "ISA" ? " selected" : ""}>Stocks ISA</option>
          <option value="SIPP"${h.account_type === "SIPP" ? " selected" : ""}>SIPP</option>
        </select></div>
    </div>
    <div class="row2">
      <div class="field"><label>Target price (${curUnit(h.currency)})</label>
        <input name="target_price" type="number" step="any" min="0" value="${esc(h.target_price ?? "")}"></div>
      <div class="field"><label>Stop-loss (${curUnit(h.currency)})</label>
        <input name="stop_loss" type="number" step="any" min="0" value="${esc(h.stop_loss ?? "")}"></div>
    </div>
    <div class="row2">
      <div class="field"><label>Alert band %</label>
        <input name="alert_threshold_pct" type="number" step="any" min="0" max="100"
          value="${esc(h.alert_threshold_pct ?? "")}" placeholder="blank = default"></div>
      <div class="field"><label>Tax on dividends %</label>
        <input name="withholding_pct" type="number" step="any" min="0" max="100"
          value="${esc(h.withholding_pct ?? "")}" placeholder="blank = automatic"
          title="Taken abroad before you're paid. Automatic: the US rate from Settings for US companies, except in a SIPP. Set it for other countries, or for US property trusts (REITs) in a SIPP."></div>
    </div>
    <div class="field"><label>Notes</label>
      <textarea name="notes" rows="2">${esc(h.notes || "")}</textarea></div>`;
}

// The fields of one purchase or sale. `t` is the trade being edited, if any.
function tradeFields({ sharesLabel, dateLabel, dateName, cur, t = {}, required = true, dateRequired = false }) {
  const must = required ? " required" : "", usd = cur === "USD";
  return `
    <div class="row2">
      <div class="field"><label>${sharesLabel}</label>
        <input name="shares" type="number" step="any" min="0" value="${esc(t.shares ?? "")}"${must}></div>
      <div class="field"><label>Price / share</label>
        <input name="price_per_share" type="number" step="any" min="0" value="${esc(t.price_per_share ?? "")}"${must}></div>
    </div>
    <div class="row2">
      <div class="field"><label>Currency</label>
        <select name="price_currency">${priceCurrencyOptions(cur)}</select></div>
      <div class="field"><label>${dateLabel}</label>
        <input name="${dateName}" type="date" max="${todayISO()}" value="${esc(t.id ? t[dateName] ?? "" : todayISO())}"${dateRequired ? " required" : ""}></div>
    </div>
    <div class="row2">
      <div class="field"><label>Fees (£)</label>
        <input name="fees" type="number" step="any" min="0" value="${esc(t.fees || "")}" placeholder="0"
          title="Commission, stamp duty and exchange fees, in pounds"></div>
      <div class="field" data-usd${usd ? "" : " hidden"}><label>Exchange rate (£ per $)</label>
        <input name="fx_rate" type="number" step="any" min="0" value="${t.fx_rate ? Number(t.fx_rate.toFixed(6)) : ""}" placeholder="blank = that day's"${usd ? "" : " disabled"}
          title="What one dollar cost you in pounds, e.g. 0.79"></div>
    </div>`;
}
// The exchange rate only matters for a price in dollars.
function showRate(select) {
  const field = select.form.querySelector("[data-usd]");
  if (!field) return;
  field.hidden = select.value !== "USD";
  field.querySelector("input").disabled = field.hidden;
}

function openAddHolding() {
  openModal("Add holding", `
    <form data-form="holding-create">
      <div class="field"><label>Ticker <span class="muted">(Yahoo symbol — e.g. MAIN, NVDA, IMB.L for LSE)</span></label>
        <input name="ticker" required autocomplete="off" placeholder="NVDA"></div>
      ${fieldsHolding()}
      <div class="section-title">Opening purchase (optional)</div>
      ${tradeFields({ sharesLabel: "Shares", dateLabel: "Purchase date", dateName: "purchase_date", cur: "GBP", required: false })}
      <p class="hint">Tip: enter what you actually paid per share. For UK stocks quoted in pence (e.g. BRSC.L, IMB.L) pick <strong>GBP (£ paid)</strong> if entering £, or <strong>GBp (pence paid)</strong> if entering pence. Use USD only if you know the dollar price and FX rate.</p>
      <div class="form-error" data-err></div>
      <div class="actions">
        <button type="button" class="btn" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Add holding</button>
      </div>
    </form>`);
}

function t212Tag(row) {
  return row && row.external_id ? ` <span class="badge t212">T212</span>` : "";
}

function fmtTradePrice(row) {
  const cur = row.price_currency === "GBX" ? "GBp" : row.price_currency;
  const base = `${num(row.price_per_share, 4)} ${esc(row.price_currency)}`;
  if (cur === "GBp") return `${base} <span class="muted">(£${num(row.price_per_share / 100, 2)})</span>`;
  if (cur === "USD") {
    return base + (row.fx_rate
      ? ` <span class="muted">(at ${num(row.fx_rate, 4)} £/$)</span>`
      : ` <span class="muted" title="The rate for this date isn't known yet; today's is used until it is">(rate pending)</span>`);
  }
  return base;
}

// Edit and delete for one row. What came from Trading 212 stays as the broker has it.
function rowActions(kind, name, row) {
  const synced = !!row.external_id;
  return `<div class="row-actions">${synced ? ""
    : `<button type="button" class="btn btn-sm btn-ghost" data-action="edit-row" data-kind="${kind}" data-id="${row.id}" aria-expanded="false" aria-label="Edit ${name}" title="Edit">${icon("edit")}</button>`}
    <button type="button" class="btn btn-sm btn-danger" data-action="del-${kind}" data-id="${row.id}"${synced ? " data-synced" : ""} aria-label="Delete ${name}" title="Delete">${icon("close")}</button></div>`;
}

function purchaseRows(purchases) {
  if (!purchases.length) return `<tr><td colspan="5" class="empty">No tranches</td></tr>`;
  return purchases.map((p) => `
    <tr>
      <td>${shares(p.shares)}</td>
      <td>${fmtTradePrice(p)}</td>
      <td>${esc(p.purchase_date || "—")}${t212Tag(p)}</td>
      <td>${num(p.fees)}</td>
      <td>${rowActions("purchase", "purchase", p)}</td>
    </tr>`).join("");
}
function saleRows(sales) {
  if (!sales || !sales.length) return `<tr><td colspan="5" class="empty">No disposals</td></tr>`;
  return sales.map((s) => `
    <tr>
      <td>${shares(s.shares)}</td>
      <td>${fmtTradePrice(s)}</td>
      <td>${esc(s.sale_date || "—")}${t212Tag(s)}</td>
      <td>${num(s.fees)}</td>
      <td>${rowActions("sale", "sale", s)}</td>
    </tr>`).join("");
}
// Default purchase/sale currency select value from the user's most recent
// purchase tranche so GBP-paid holdings don't silently flip to GBp (pence).
function defaultTradeCurrency(purchases) {
  if (purchases && purchases.length) {
    const last = purchases[purchases.length - 1];
    if (last && last.price_currency) {
      return last.price_currency === "GBX" ? "GBp" : last.price_currency;
    }
  }
  return "GBP";
}
function dividendRows(divs) {
  if (!divs.length) return `<tr><td colspan="6" class="empty">No dividend records</td></tr>`;
  return divs.map((d) => `
    <tr>
      <td>${esc(d.ex_date || "—")}</td>
      <td>${esc(d.pay_date || "—")}</td>
      <td>${d.amount_per_share != null ? nativePrice(d.amount_per_share, d.currency, 4) : "—"}</td>
      <td>${d.amount_received_gbp != null ? "£" + num(d.amount_received_gbp) : "—"}</td>
      <td><span class="cal-tag">${d.dismissed ? "not paid" : esc(d.status)}/<wbr>${esc(d.source)}</span>${t212Tag(d)}</td>
      <td>${d.source === "manual"
        ? rowActions("dividend", "dividend", d)
        : d.dismissed
          ? `<button class="btn btn-sm" data-action="undismiss-dividend" data-id="${d.id}" title="Ask about this dividend again">Undo</button>` : ""}</td>
    </tr>`).join("");
}

function splitRows(splits) {
  return splits.map((s) => `
    <tr>
      <td>${esc(s.split_date)}</td>
      <td>${splitText(s)}</td>
      <td class="muted">${s.applied ? (s.source === "t212" ? "matched to Trading 212" : "") : "already in your figures"}</td>
      <td><div class="row-actions"><button type="button" class="btn btn-sm btn-danger" data-action="del-split" data-id="${s.id}" aria-label="Delete split" title="Delete">${icon("close")}</button></div></td>
    </tr>`).join("");
}

// Opens a form under the row, or closes it if it is open.
const EDITS = { purchase: "purchases", sale: "sales", dividend: "dividends" };
function toggleEdit(button) {
  const { kind, id } = button.dataset, row = button.closest("tr"), open = row.nextElementSibling;
  if (open && open.classList.contains("edit-row")) {
    open.remove();
    button.setAttribute("aria-expanded", "false");
    return;
  }
  const { holding, ...lists } = state.managing;
  const t = lists[EDITS[kind]].find((x) => String(x.id) === id);
  const fields = kind === "dividend" ? `
      <div class="row2">
        <div class="field"><label>Pay date</label><input name="pay_date" type="date" value="${esc(t.pay_date ?? "")}"></div>
        <div class="field"><label>Ex-dividend date</label><input name="ex_date" type="date" value="${esc(t.ex_date ?? "")}"></div>
      </div>
      <div class="row2">
        <div class="field"><label>£ received</label><input name="amount_received_gbp" type="number" step="any" min="0" value="${esc(t.amount_received_gbp ?? "")}"></div>
        <div class="field"><label>${curUnit(t.currency || holding.currency)} / share</label><input name="amount_per_share" type="number" step="any" min="0" value="${esc(t.amount_per_share ?? "")}"></div>
      </div>
      <div class="field"><label>Shares at record</label><input name="shares_at_record" type="number" step="any" min="0" value="${esc(t.shares_at_record ?? "")}"></div>`
    : tradeFields({ sharesLabel: "Shares", dateLabel: "Date", t, cur: t.price_currency,
      dateName: kind === "sale" ? "sale_date" : "purchase_date", dateRequired: kind === "sale" });
  row.insertAdjacentHTML("afterend", `
    <tr class="edit-row"><td colspan="${row.cells.length}">
      <form data-form="row-edit" data-kind="${kind}" data-id="${id}">${fields}
        <div class="form-error" data-err></div>
        <div class="actions">
          <button type="button" class="btn btn-sm" data-action="cancel-edit">Cancel</button>
          <button type="submit" class="btn btn-sm btn-primary">Save changes</button>
        </div>
      </form></td></tr>`);
  button.setAttribute("aria-expanded", "true");
  labelFields(row.nextElementSibling);
  row.nextElementSibling.querySelector("input").focus();
}
// Only what was changed: an untouched exchange rate must not pin the old day's rate.
function changedFields(form) {
  const out = {};
  for (const f of form.elements) {
    if (!f.name || f.disabled) continue;
    const before = f.tagName === "SELECT"
      ? ([...f.options].find((o) => o.defaultSelected) || f.options[0]).value : f.defaultValue;
    if (f.value !== before) out[f.name] = f.value.trim();
  }
  return out;
}

async function openManage(holdingId) {
  let detail;
  try { detail = await getJSON(`/api/holdings/${holdingId}`); }
  catch (e) { toast("Could not load holding: " + e.message, "err"); return; }
  state.managing = detail;
  const h = detail.holding;
  const tradeCur = defaultTradeCurrency(detail.purchases);
  const remainingShares = detail.shares_held;
  const sellAllAttr = Number(remainingShares.toFixed(8));
  const sellAllBtn = remainingShares > 1e-9
    ? `<button type="button" class="btn btn-sm sell-all-btn" data-action="fill-sell-all" data-shares="${sellAllAttr}">Sell all (${shares(remainingShares)})</button>`
    : "";

  openModal(`Manage ${h.ticker}`, `
    <form data-form="holding-edit" data-id="${h.id}">
      <div class="field"><label>Ticker <span class="muted">(use the Yahoo symbol, e.g. BRSC.L, IMB.L for LSE)</span></label>
        <input name="ticker" autocomplete="off" value="${esc(h.ticker)}"></div>
      ${fieldsHolding(h)}
      <div class="actions">
        <button type="button" class="btn btn-danger" data-action="delete-holding" data-id="${h.id}">Delete holding</button>
        <button type="submit" class="btn btn-primary">Save</button>
      </div>
      <div class="form-error" data-err></div>
    </form>

    <div class="section-title">Tranches (weighted-average cost)</div>
    <table class="subtable"><thead><tr><th>Shares</th><th>Price</th><th>Date</th><th>Fees £</th><th></th></tr></thead>
      <tbody>${purchaseRows(detail.purchases)}</tbody></table>
    <form data-form="purchase-add" data-id="${h.id}" class="subform">
      ${tradeFields({ sharesLabel: "Add shares", dateLabel: "Date", dateName: "purchase_date", cur: tradeCur })}
      <div class="actions"><button type="submit" class="btn btn-sm">+ Add tranche</button></div>
    </form>

    <div class="section-title">Share splits</div>
    <p class="hint">Purchases and sales keep the shares and price of their day. Vigil counts any later split for you: you now hold ${shares(detail.shares_held)}.</p>
    ${detail.splits.length ? `<table class="subtable"><thead><tr><th>Date</th><th>Split</th><th></th><th></th></tr></thead>
      <tbody>${splitRows(detail.splits)}</tbody></table>` : ""}
    <form data-form="split-add" data-id="${h.id}" class="subform">
      <div class="row2">
        <div class="field"><label>New shares</label><input name="new_shares" type="number" step="any" min="0" required placeholder="3"></div>
        <div class="field"><label>For every old</label><input name="old_shares" type="number" step="any" min="0" required value="1"></div>
      </div>
      <div class="row2">
        <div class="field"><label>First day as new shares</label><input name="split_date" type="date" max="${todayISO()}" required></div>
        ${h.target_price || h.stop_loss ? `<p class="hint">Your target and stop-loss change to match, unless you've set them since that day.</p>` : ""}
      </div>
      <div class="form-error" data-err></div>
      <div class="actions"><button type="submit" class="btn btn-sm">+ Record split</button></div>
    </form>

    <div class="section-title">Disposals (sells — weighted-average realised gain)</div>
    <p class="hint">Keep original purchase tranches when recording a sale — Vigil matches them to calculate your realised profit.</p>
    <table class="subtable"><thead><tr><th>Shares</th><th>Price</th><th>Date</th><th>Fees £</th><th></th></tr></thead>
      <tbody>${saleRows(detail.sales)}</tbody></table>
    <form data-form="sale-add" data-id="${h.id}" class="subform">
      ${tradeFields({ sharesLabel: "Sell shares", dateLabel: "Date", dateName: "sale_date", cur: tradeCur, dateRequired: true })}
      <div class="actions">${sellAllBtn}<button type="submit" class="btn btn-sm">+ Record sale</button></div>
    </form>

    <div class="section-title">Dividends received (manual entry for accuracy)</div>
    <table class="subtable"><thead><tr><th>Ex</th><th>Pay</th><th>Per share</th><th>Paid £</th><th>Type</th><th><span class="sr-only">Actions</span></th></tr></thead>
      <tbody>${dividendRows(detail.dividends)}</tbody></table>
    <form data-form="dividend-add" data-id="${h.id}" class="subform">
      <div class="row2">
        <div class="field"><label>Pay date</label><input name="pay_date" type="date" required></div>
        <div class="field"><label>Ex-dividend date (optional)</label><input name="ex_date" type="date"></div>
      </div>
      <div class="field"><label>£ actually received</label><input name="amount_received_gbp" type="number" step="any" min="0"></div>
      <p class="hint">Enter the real £ amount that hit your account. (Or leave £ blank and enter the per-share amount in ${curUnit(h.currency)} to estimate; shares default to those held before the ex-date.)</p>
      <div class="row2">
        <div class="field"><label>${curUnit(h.currency)} / share (optional)</label><input name="amount_per_share" type="number" step="any" min="0"></div>
        <div class="field"><label>Shares at record (optional)</label><input name="shares_at_record" type="number" step="any" min="0"></div>
      </div>
      <input type="hidden" name="currency" value="${esc(h.currency || "USD")}">
      <input type="hidden" name="status" value="received">
      <div class="actions"><button type="submit" class="btn btn-sm">+ Record dividend</button></div>
    </form>`);
}

function checksStatus(c) {
  if (!c) return "";
  if (!c.enabled) return "Background checks are off, so alerts and the daily value only update while this page is open.";
  const every = `Checked in the background every ${c.interval_minutes} min on weekdays, whether or not this page is open.`;
  if (!c.last) return `${every} First check pending.`;
  const t = new Date(c.last.ran_at);
  const when = t.toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  return `${every} Last check ${esc(when)}${c.last.ok ? "" : " — it failed, see the server log"}.`;
}

async function openSettings() {
  let s = {}, checks = null;
  try { s = await getJSON("/api/settings"); } catch { /* defaults */ }
  try { checks = await getJSON("/api/checks"); } catch { /* status is optional */ }
  openModal("Settings", `
    <div class="setting-row">
      <div><strong>Connections</strong><p class="hint">Keys for Trading 212 and the AI review</p></div>
      <button type="button" class="btn btn-sm" data-action="connections">Open</button>
    </div>
    <form data-form="settings">
      <div class="row2">
        <div class="field"><label>Mortgage benchmark %</label>
          <input name="benchmark_mortgage" type="number" step="any" value="${esc(s.benchmark_mortgage ?? 5)}"></div>
        <div class="field"><label>ISA benchmark %</label>
          <input name="benchmark_isa" type="number" step="any" value="${esc(s.benchmark_isa ?? 3.6)}"></div>
      </div>
      <div class="row2">
        <div class="field"><label>Default alert band %</label>
          <input name="alert_threshold_pct" type="number" step="any" value="${esc(s.alert_threshold_pct ?? 5)}"></div>
        <div class="field"><label>US tax on dividends %</label>
          <input name="us_withholding_pct" type="number" step="any" min="0" max="100" value="${esc(s.us_withholding_pct ?? 15)}"></div>
      </div>
      <p class="hint">US companies' dividends are taxed before you're paid, in an ISA too: 15% with a W-8BEN form, 30% without. A SIPP pays none.</p>
      <div class="row2">
        <div class="field"><label>Price cache (min)</label>
          <input name="price_cache_minutes" type="number" step="1" value="${esc(s.price_cache_minutes ?? 20)}"></div>
        <div class="field"><label>News cache (min)</label>
          <input name="news_cache_minutes" type="number" step="1" value="${esc(s.news_cache_minutes ?? 30)}"></div>
      </div>
      <div class="field"><label>Dividend cache (min)</label>
        <input name="dividend_cache_minutes" type="number" step="1" value="${esc(s.dividend_cache_minutes ?? 360)}"></div>

      <div class="section-title">Benchmark</div>
      <div class="field"><label>Comparison ticker <span class="muted">(Yahoo symbol, e.g. SPY, ISF.L)</span></label>
        <input name="benchmark_ticker" autocomplete="off" value="${esc(s.benchmark_ticker ?? "SPY")}"></div>

      <div class="section-title">Notifications</div>
      <div class="row2">
        <div class="field"><label>Webhook type</label>
          <select name="notify_webhook_type">
            ${["none", "mattermost", "discord"].map((v) =>
              `<option value="${v}"${(s.notify_webhook_type || "none") === v ? " selected" : ""}>${v}</option>`).join("")}
          </select></div>
        <div class="field"><label>Test</label>
          <button type="button" class="btn btn-sm" data-action="notify-test">Send test</button></div>
      </div>
      <div class="field"><label>Webhook URL</label>
        <input name="notify_webhook_url" autocomplete="off" placeholder="https://…/hooks/…" value="${esc(s.notify_webhook_url ?? "")}"></div>
      <p class="hint">Alerts fire when a target is hit or stop-loss breached (at most once a day each). Save the URL, then Send test.</p>
      <p class="hint" id="checks-status">${checksStatus(checks)}</p>

      <div class="section-title">Backup</div>
      <div class="row2">
        <div class="field"><label>Download</label>
          <a class="btn btn-sm" href="/api/backup">Download backup</a></div>
        <div class="field"><label>Restore (replaces all data)</label>
          <input type="file" id="restore-file" accept="application/json">
          <button type="button" class="btn btn-sm btn-danger" data-action="restore-backup">Restore</button></div>
      </div>

      <div class="form-error" data-err></div>
      <div class="actions">
        <button type="button" class="btn" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Save settings</button>
      </div>
    </form>`);
}

// --------------------------------------------------------------------------
// Form handling
// --------------------------------------------------------------------------
function formData(form) {
  const obj = {};
  new FormData(form).forEach((v, k) => { obj[k] = typeof v === "string" ? v.trim() : v; });
  return obj;
}
function setErr(form, msg) {
  const e = form.querySelector("[data-err]");
  if (e) e.textContent = msg || "";
}

async function handleSubmit(form) {
  if (form.dataset.busy) return;  // a second click while saving would add it twice
  form.dataset.busy = "1";
  const buttons = [...form.querySelectorAll("button[type=submit]")];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    await submitForm(form);
  } finally {
    delete form.dataset.busy;
    buttons.forEach((b) => { b.disabled = false; });
  }
}

async function submitForm(form) {
  const kind = form.getAttribute("data-form");
  const id = form.getAttribute("data-id");
  const d = formData(form);
  setErr(form, "");
  try {
    if (kind === "dividend-receive" && !d.drip_shares !== !d.drip_price) {
      throw new Error("for a reinvested dividend, enter both the shares and the price");
    }
    if (kind === "holding-create") {
      await api("POST", "/api/holdings", d);
      closeModal(); toast("Holding added");
      if (d.book && d.book !== state.activeTab) {
        switchTab(d.book);
      } else {
        await loadActiveTab();
      }
    } else if (kind === "holding-edit") {
      await api("PUT", `/api/holdings/${id}`, d);
      toast("Saved"); await loadActiveTab(); openManage(id);
    } else if (kind === "purchase-add") {
      await api("POST", `/api/holdings/${id}/purchases`, d);
      toast("Tranche added"); await loadActiveTab(); openManage(id);
    } else if (kind === "sale-add") {
      await api("POST", `/api/holdings/${id}/sales`, d);
      toast("Sale recorded"); await loadActiveTab(); openManage(id);
    } else if (kind === "split-add") {
      const made = await api("POST", `/api/holdings/${id}/splits`, d);
      toast(`Split recorded${splitLevels(made)}`); await loadActiveTab(); openManage(id);
    } else if (kind === "dividend-add") {
      await api("POST", `/api/holdings/${id}/dividends`, d);
      toast("Dividend recorded"); await loadActiveTab(); openManage(id);
    } else if (kind === "row-edit") {
      const what = form.getAttribute("data-kind"), changed = changedFields(form);
      if (Object.keys(changed).length) {
        await api("PUT", `/api/${EDITS[what]}/${id}`, changed);
        toast("Saved"); await loadActiveTab();
      }
      openManage(state.managing.holding.id);
    } else if (kind === "dividend-receive") {
      // Carry the announced row's ex/pay/amount-per-share/currency (from the
      // form's data-* attrs) into the received record so it reconciles cleanly.
      const payload = {
        status: "received",
        amount_received_gbp: d.amount_received_gbp,
        shares_at_record: d.shares_at_record || null,
        ex_date: form.getAttribute("data-ex") || null,
        pay_date: d.pay_date || form.getAttribute("data-pay") || null,
        amount_per_share: form.getAttribute("data-aps") || null,
        currency: form.getAttribute("data-cur") || null,
        note: d.note || null,
      };
      await api("POST", `/api/holdings/${id}/dividends`, payload);
      // Optional DRIP: also add a purchase tranche for the reinvested shares. The
      // dividend is saved by now, so a failure here must not invite a resubmit.
      let dripError = "";
      if (d.drip_shares && d.drip_price) {
        try {
          await api("POST", `/api/holdings/${id}/purchases`, {
            shares: d.drip_shares, price_per_share: d.drip_price,
            price_currency: form.getAttribute("data-drip-cur"),
            purchase_date: d.pay_date || form.getAttribute("data-pay") || null,
            note: "DRIP reinvestment",
          });
        } catch (e) { dripError = e.message; }
      }
      closeModal();
      if (dripError) toast(`Dividend recorded, but the reinvested shares were not: ${dripError}. Add them under Manage.`, "err");
      else toast("Dividend recorded as received");
      await loadActiveTab();
    } else if (kind === "account") {
      await api("PUT", `/api/accounts/${id}`, d);
      toast("Saved"); await loadActiveTab(); openAccount(id);
    } else if (kind === "interest") {
      await api("POST", `/api/accounts/${id}/interest`, d);
      toast("Interest added"); await loadActiveTab(); openAccount(id);
    } else if (kind === "settings") {
      await api("PUT", "/api/settings", d);
      closeModal(); toast("Settings saved"); loadActiveTab();
    }
  } catch (e) {
    setErr(form, e.message);
    toast(e.message, "err");
  }
}

async function doRestore() {
  const input = el("restore-file");
  const file = input && input.files && input.files[0];
  if (!file) { toast("Choose a backup file first", "err"); return; }
  if (!confirm("Restore REPLACES all current holdings, purchases, sales, "
    + "dividends and settings with the backup. Continue?")) return;
  try {
    const data = JSON.parse(await file.text());
    const r = await api("POST", "/api/restore", data);
    const total = Object.values(r.restored || {}).reduce((a, b) => a + b, 0);
    closeModal();
    const reset = r.settings_reset || [];
    if (reset.length) toast(`Restored ${total} rows. Set back to the default, as the backup's value can't be used: ${reset.join(", ")}`, "err");
    else toast(`Restored ${total} rows`);
    applyLook(await getJSON("/api/settings"));  // the backup's own layout and theme
    await loadActiveTab();
  } catch (e) {
    toast("Restore failed: " + e.message, "err");
  }
}

// --------------------------------------------------------------------------
// Refresh & Trading 212 sync
// --------------------------------------------------------------------------
// What the sync couldn't settle by itself, for the user to look at.
function showT212Issues(r) {
  const review = (r && r.needs_review) || [], off = (r && r.mismatches) || [];
  const asked = (r && r.conflicts) || [], failed = (r && r.errors) || [], split = (r && r.splits) || [];
  const both = asked.filter((c) => c.kind === "trades"), where = asked.filter((c) => c.kind === "account");
  const paid = (r && r.dividends_matched) || [];
  if (![review, off, asked, failed, split, paid].some((x) => x.length)) return false;
  const count = (t) => `${shares(t.shares)} shares in ${t.trades} trade${t.trades === 1 ? "" : "s"}`;
  const check = review.length + off.length + asked.length + failed.length;
  const choice = (c, about, [no, noText], [yes, yesText]) => `
      <div class="choice">
        <p><strong>${esc(c.ticker)}</strong> ${acctBadge(c.account_type)}</p>
        <p class="hint">${about}</p>
        <div class="actions">
          <button type="button" class="btn btn-sm" data-action="trades-source" data-id="${c.holding_id}" data-use="${no}" data-ticker="${esc(c.ticker)}">${noText}</button>
          <button type="button" class="btn btn-sm btn-primary" data-action="trades-source" data-id="${c.holding_id}" data-use="${yes}" data-ticker="${esc(c.ticker)}">${yesText}</button>
        </div>
      </div>`;
  openModal(check ? "Trading 212: please check" : "Trading 212 synced", `
    ${split.length ? `<div class="section-title">Share splits recorded</div>
      <ul class="plain-list">${split.map((s) => `<li>${esc(s.ticker)}, ${splitText(s)} on ${fullDate(s.split_date)}${splitLevels(s)}</li>`).join("")}</ul>
      <p class="hint">With these, your share counts match Trading 212's. You can remove one under Manage.</p>` : ""}
    ${failed.length ? `<div class="section-title">Couldn't be synced</div>
      <ul class="plain-list">${failed.map((f) => `<li>${esc(ACCOUNT_LABEL[f.account_type])}: ${esc(f.error)}</li>`).join("")}</ul>` : ""}
    ${both.length ? `<div class="section-title">Trades you typed in</div>
      <p class="hint">Trading 212's trades for these don't line up with yours, so nothing was imported for them: adding both would count the same shares twice.</p>
      ${both.map((c) => choice(c, `Yours: ${count(c.yours)}. Trading 212: ${count(c.broker)}.`,
        ["both", "Keep both"], ["broker", "Use Trading 212's"])).join("")}` : ""}
    ${where.length ? `<div class="section-title">Which account?</div>
      <p class="hint">You typed these in under one account and Trading 212 has them in the other. Nothing was imported for them, in case they're the same shares.</p>
      ${where.map((c) => choice(c, `Yours: ${count(c.yours)}, under ${esc(ACCOUNT_LABEL[c.account_type])}. Trading 212: ${shares(c.broker.shares)} shares now, in your ${esc(ACCOUNT_LABEL[c.broker_account])}.`,
        ["apart", "I hold both"], ["move", `Move mine to ${c.broker_account === "ISA" ? "the ISA" : "Invest"}`])).join("")}` : ""}
    ${paid.length ? `<div class="section-title">Dividends you had typed in</div>
      <ul class="plain-list">${paid.map((d) => `<li>${esc(d.ticker)}, paid ${fullDate(d.pay_date)}: ${gbp(d.was_gbp)} is now ${gbp(d.now_gbp)}, as Trading 212 paid it</li>`).join("")}</ul>` : ""}
    ${off.length ? `<div class="section-title">Share counts that differ</div>
      <table class="subtable"><thead><tr><th>Ticker</th><th>Vigil</th><th>Trading 212</th></tr></thead>
        <tbody>${off.map((m) => `<tr><td>${esc(m.ticker)}</td><td>${shares(m.vigil_shares)}</td><td>${shares(m.broker_shares)}</td></tr>`).join("")}</tbody></table>
      <p class="hint">Usually shares from a spin-off or merger, a transfer in, or shares you also hold elsewhere.</p>` : ""}
    ${review.length ? `<div class="section-title">Not imported, or needs a look</div>
      <ul class="plain-list">${review.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
    <div class="actions"><button type="button" class="btn btn-primary" data-action="close-modal">OK</button></div>`);
  return true;
}

// A key was added or removed under Connections.
function connectionsChanged(rows) {
  const on = ["t212-gia", "t212-isa"].some((id) => rows[id].state !== "off");
  el("sync-t212-btn").hidden = !on;
  el("connect-t212-btn").hidden = on;
  if (state.activeTab === "ask") loadAsk();
}

async function doSyncT212() {
  const btn = el("sync-t212-btn");
  if (!btn) return;
  const done = setBusy(btn, "Syncing…");
  try {
    const r = await api("POST", "/api/sync/t212", {});
    const parts = [];
    if (r.holdings_created) parts.push(`${r.holdings_created} holding${r.holdings_created === 1 ? "" : "s"}`);
    if (r.purchases_added) parts.push(`${r.purchases_added} buy${r.purchases_added === 1 ? "" : "s"}`);
    if (r.sales_added) parts.push(`${r.sales_added} sell${r.sales_added === 1 ? "" : "s"}`);
    if (r.interest_added) parts.push(`${r.interest_added} interest`);
    if (r.dividends_added) parts.push(`${r.dividends_added} div${r.dividends_added === 1 ? "" : "s"}`);
    toast(parts.length ? "T212 synced: +" + parts.join(", ") : "Trading 212 up to date");
    await loadActiveTab();
    showT212Issues(r);
  } catch (e) {
    toast("T212 sync failed: " + e.message, "err");
  } finally {
    done();
  }
}

async function chooseTrades(btn) {
  const { id, use, ticker } = btn.dataset;
  const ask = {
    broker: `Replace the trades you typed for ${ticker} with Trading 212's? Your target, notes and dividends stay.`,
    both: `Keep your ${ticker} trades and add Trading 212's to them? Choose this only if you hold ${ticker} somewhere else as well.`,
    move: `Move your ${ticker} holding to the account Trading 212 has it in, with its target, notes and dividends?`,
    apart: `Keep your ${ticker} holding and add Trading 212's beside it? Choose this only if you hold ${ticker} in both accounts.`,
  }[use];
  if (!confirm(ask)) return;
  document.querySelectorAll("[data-action=trades-source]").forEach((b) => { b.disabled = true; });
  try {
    const r = await api("PUT", `/api/holdings/${id}/trades-source`, { use });
    closeModal();
    toast(`${ticker} updated`);
    await loadActiveTab();
    showT212Issues(r);
  } catch (e) {
    document.querySelectorAll("[data-action=trades-source]").forEach((b) => { b.disabled = false; });
    toast(e.message, "err");
  }
}

// --------------------------------------------------------------------------
// Accounts and cash
// --------------------------------------------------------------------------
async function loadAccounts() {
  try {
    const rows = await getJSON("/api/accounts");
    state.accounts = rows;
    el("accounts-panel").hidden = false;
    el("accounts-body").innerHTML = rows.map((a) => `
      <tr>
        <td><strong>${esc(a.label)}</strong></td>
        <td class="num">${a.account_type === "CASH_ISA" ? "—" : gbp(a.shares_gbp)}</td>
        <td class="num"${a.cash_updated_at ? ` title="${a.cash_source === "t212" ? "From Trading 212" : "Entered"} ${shortDate(a.cash_updated_at.slice(0, 10))}"` : ""}>${gbp(a.cash_gbp)}</td>
        <td class="num">${pct(a.interest_rate_pct)}</td>
        <td class="num">${gbp(a.interest_12m_gbp)}</td>
        <td class="num">${gbp(a.interest_all_gbp)}</td>
        <td class="num"><strong>${gbp(a.total_gbp)}</strong></td>
        <td><div class="row-actions"><button class="btn btn-sm" data-action="account" data-id="${esc(a.account_type)}">Cash</button></div></td>
      </tr>`).join("") || `<tr><td colspan="8" class="empty">No accounts yet. Add a holding, or a cash account.</td></tr>`;
  } catch { el("accounts-panel").hidden = true; }
}

function openAddAccount() {
  const used = new Set((state.accounts || []).filter((a) => a.cash_gbp != null).map((a) => a.account_type));
  const left = Object.entries(ACCOUNT_LABEL).filter(([k]) => !used.has(k));
  if (!left.length) { toast("Every account already has its cash recorded"); return; }
  openModal("Add cash account", `
    <p class="hint">Record the cash in an account and the interest on it.</p>
    <div class="account-picks">${left.map(([k, label]) =>
      `<button type="button" class="btn" data-action="account" data-id="${k}">${esc(label)}</button>`).join("")}</div>`);
}

async function openAccount(kind) {
  let a;
  try { a = await getJSON(`/api/accounts/${kind}`); } catch (e) { toast(e.message, "err"); return; }
  const cash = a.cash || {};
  const yearly = cash.cash_gbp != null && cash.interest_rate_pct != null
    ? `<p class="hint">About ${gbp(cash.cash_gbp * cash.interest_rate_pct / 100)} a year at this rate.</p>` : "";
  openModal(`${a.label}: cash and interest`, `
    <form data-form="account" data-id="${esc(kind)}">
      <div class="row2">
        <div class="field"><label>Cash (£)</label>
          <input name="cash_gbp" type="number" step="any" min="0" value="${esc(cash.cash_gbp ?? "")}"${a.synced ? " disabled" : ""}></div>
        <div class="field"><label>Interest rate %</label>
          <input name="interest_rate_pct" type="number" step="any" min="0" max="100" value="${esc(cash.interest_rate_pct ?? "")}"></div>
      </div>
      ${yearly}
      <div class="actions"><button type="submit" class="btn btn-primary">Save</button></div>
      <div class="form-error" data-err></div>
    </form>
    <div class="section-title">Interest received</div>
    ${a.synced ? `<p class="hint">Trading 212 records this account's cash and interest at each sync.</p>` : `
    <form data-form="interest" data-id="${esc(kind)}" class="subform">
      <div class="row2">
        <div class="field"><label>Amount (£)</label><input name="amount_gbp" type="number" step="any" min="0" required></div>
        <div class="field"><label>Date paid</label><input name="paid_date" type="date" value="${todayISO()}" max="${todayISO()}" required></div>
      </div>
      <div class="actions"><button type="submit" class="btn btn-sm">+ Add interest</button></div>
      <div class="form-error" data-err></div>
    </form>`}
    ${a.months.length ? `<table class="subtable"><thead><tr><th>Month</th><th>Payments</th><th>Interest</th></tr></thead>
      <tbody>${a.months.slice(0, 24).map((m) => `<tr><td>${formatMonth(m.month)}</td><td>${m.payments}</td><td>${gbp(m.amount_gbp)}</td></tr>`).join("")}</tbody></table>` : `<p class="hint">None recorded yet.</p>`}
    ${a.entries.length ? `<div class="section-title">Entries you typed</div>
      <table class="subtable"><tbody>${a.entries.slice(0, 50).map((i) => `<tr><td>${fullDate(i.paid_date)}</td><td>${gbp(i.amount_gbp)}</td>
        <td><button class="btn btn-sm btn-danger" data-action="del-interest" data-id="${i.id}" data-kind="${esc(kind)}" aria-label="Delete interest">${icon("close")}</button></td></tr>`).join("")}</tbody></table>` : ""}`);
}

async function doRefresh() {
  const btn = el("refresh-btn");
  const done = setBusy(btn, "Refreshing…");
  try {
    const res = await api("POST", "/api/refresh", {});
    await loadActiveTab();
    if (res && res.t212 && res.t212.synced === false) {
      toast(`Refreshed (T212 sync skipped: ${res.t212.error})`, "err");
    } else {
      toast("Refreshed");
      if (res) showT212Issues(res.t212);
    }
  } catch (e) {
    toast("Refresh failed: " + e.message, "err");
  } finally {
    done();
  }
}

// --------------------------------------------------------------------------
// Event wiring (delegation — CSP-safe, no inline handlers)
// --------------------------------------------------------------------------
function confirmDelete(what, btn) {
  return confirm(`Delete this ${what}? This can't be undone.`
    + (btn.hasAttribute("data-synced")
      ? " It came from Trading 212, so a later sync may add it back." : ""));
}

function showExportMenu(open) {
  el("export-menu").hidden = !open;
  $("[data-action=toggle-export]").setAttribute("aria-expanded", String(open));
}

document.addEventListener("click", async (e) => {
  const target = e.target.closest("[data-action]");
  // Close export menu on any outside click.
  const menu = el("export-menu");
  if (menu && !e.target.closest(".menu")) showExportMenu(false);
  if (!target) return;
  const action = target.getAttribute("data-action");
  const id = target.getAttribute("data-id");
  switch (action) {
    case "switch-tab": switchTab(target.dataset.tab); break;
    case "add-holding": openAddHolding(); break;
    case "settings": openSettings(); break;
    case "appearance": openAppearance({ openModal, api, toast }); break;
    case "connections":
      openConnections({ openModal, closeModal, api, toast, sync: doSyncT212, changed: connectionsChanged });
      break;
    case "set-history-view": setHistoryView(target.dataset.view); break;
    case "more-news": state.newsAll = !state.newsAll; renderNews(state.news); break;
    case "sync-t212": doSyncT212(); break;
    case "refresh": doRefresh(); break;
    case "manage": openManage(id); break;
    case "receive-dividend": openReceiveDividend(target.dataset); break;
    case "set-range": setHistoryRange(target.dataset.range, target); break;
    case "set-realised-book": setRealisedBook(target.dataset.book, target); break;
    case "set-realised-timeframe": setRealisedTimeframe(target.dataset.tf); break;
    case "set-breakdown-granularity": setBreakdownGranularity(target.dataset.gran); break;
    case "fill-sell-all": {
      const modal = el("modal-body");
      const inp = modal && modal.querySelector('form[data-form="sale-add"] input[name="shares"]');
      if (inp) { inp.value = target.dataset.shares || ""; inp.focus(); }
      break;
    }
    case "notify-test":
      try { const r = await api("POST", "/api/notify/test", {});
        toast("Test sent: " + (r.detail || "ok")); }
      catch (err) { toast("Test failed: " + err.message, "err"); }
      break;
    case "restore-backup": await doRestore(); break;
    case "close-modal": closeModal(); break;
    case "toggle-export": showExportMenu(menu.hidden); break;
    case "delete-holding":
      if (confirm("Delete this holding and all its tranches & dividends?"
        + ([...state.managing.purchases, ...state.managing.dividends].some((x) => x.external_id)
          ? " The next sync will add back what Trading 212 has." : ""))) {
        try { await api("DELETE", `/api/holdings/${id}`); closeModal(); toast("Deleted"); loadActiveTab(); }
        catch (err) { toast(err.message, "err"); }
      }
      break;
    case "account": openAccount(id); break;
    case "add-account": openAddAccount(); break;
    case "trades-source": chooseTrades(target); break;
    case "settle-split":
      target.disabled = true;
      try {
        const made = await api("POST", `/api/holdings/${id}/splits`, {
          split_date: target.dataset.day, new_shares: target.dataset.new, old_shares: target.dataset.old,
          ignore: target.hasAttribute("data-ignore") });
        toast(target.hasAttribute("data-ignore") ? "Left as it is" : `Split recorded${splitLevels(made)}`);
        await loadActiveTab();
      }
      catch (err) { target.disabled = false; toast(err.message, "err"); }
      break;
    case "del-split":
      if (!confirmDelete("split", target)) break;
      try { await api("DELETE", `/api/splits/${id}`); toast("Split removed");
        await loadActiveTab(); openManage(state.managing.holding.id); }
      catch (err) { toast(err.message, "err"); }
      break;
    case "settle-tax":
      target.disabled = true;
      try { await api("PUT", `/api/dividends/${id}/tax`, { deduct: Boolean(target.dataset.deduct) });
        toast(target.dataset.deduct ? "Tax taken off" : "Kept as it is"); await loadActiveTab(); }
      catch (err) { target.disabled = false; toast(err.message, "err"); }
      break;
    case "del-interest":
      if (!confirmDelete("interest", target)) break;
      try { await api("DELETE", `/api/interest/${id}`); toast("Interest removed");
        await loadActiveTab(); openAccount(target.dataset.kind); }
      catch (err) { toast(err.message, "err"); }
      break;
    case "dismiss-dividend":
      if (!confirm(`Stop asking about this ${target.dataset.ticker} dividend? `
        + "Use this if it wasn't paid to you. You can undo it under Manage.")) break;
      target.disabled = true;
      try { await api("PUT", `/api/dividends/${id}/dismissed`, { dismissed: true });
        toast("Marked as not paid"); await loadUnconfirmed(); }
      catch (err) { target.disabled = false; toast(err.message, "err"); }
      break;
    case "undismiss-dividend":
      try { await api("PUT", `/api/dividends/${id}/dismissed`, { dismissed: false });
        const hid0 = el("modal-body").querySelector("[data-id]").getAttribute("data-id");
        await loadActiveTab(); openManage(hid0); }
      catch (err) { toast(err.message, "err"); }
      break;
    case "edit-row": toggleEdit(target); break;
    case "cancel-edit": {
      const row = target.closest("tr"), button = $("[data-action=edit-row]", row.previousElementSibling);
      toggleEdit(button); button.focus();
      break;
    }
    case "del-purchase":
      if (!confirmDelete("purchase", target)) break;
      try { await api("DELETE", `/api/purchases/${id}`); toast("Tranche removed");
        const hid = el("modal-body").querySelector("[data-id]").getAttribute("data-id");
        await loadActiveTab(); openManage(hid); }
      catch (err) { toast(err.message, "err"); }
      break;
    case "del-dividend":
      if (!confirmDelete("dividend", target)) break;
      try { await api("DELETE", `/api/dividends/${id}`); toast("Dividend removed");
        const hid2 = el("modal-body").querySelector("[data-id]").getAttribute("data-id");
        await loadActiveTab(); openManage(hid2); }
      catch (err) { toast(err.message, "err"); }
      break;
    case "del-sale":
      if (!confirmDelete("sale", target)) break;
      try { await api("DELETE", `/api/sales/${id}`); toast("Sale removed");
        const hid3 = el("modal-body").querySelector("[data-id]").getAttribute("data-id");
        await loadActiveTab(); openManage(hid3); }
      catch (err) { toast(err.message, "err"); }
      break;
  }
});

// Close modal when clicking the dimmed overlay (but not the dialog itself).
el("modal-overlay").addEventListener("click", (e) => {
  if (e.target === el("modal-overlay")) closeModal();
});
// Left/Right (or Up/Down in a side menu) move between tabs, as a tab list should.
$(".tab-bar").addEventListener("keydown", (e) => {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
  const tabs = [...document.querySelectorAll(".tab-btn")], at = tabs.indexOf(document.activeElement);
  if (!step || at < 0) return;
  e.preventDefault();
  const next = tabs[(at + step + tabs.length) % tabs.length];
  next.focus();
  switchTab(next.dataset.tab);
});
// Pointing at a slice picks out its line in the list, and the other way round.
$(".alloc-wrap").addEventListener("pointerover", (e) => {
  const hit = e.target.closest("[data-part]"), part = hit && hit.dataset.part;
  document.querySelectorAll(".alloc-wrap [data-part]").forEach((x) =>
    x.classList.toggle("is-dim", Boolean(part) && x.dataset.part !== part));
});
$(".alloc-wrap").addEventListener("pointerleave", () =>
  document.querySelectorAll(".alloc-wrap .is-dim").forEach((x) => x.classList.remove("is-dim")));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !el("export-menu").hidden) showExportMenu(false);
  if (el("modal-overlay").hidden) return;
  if (e.key === "Escape") closeModal();
  else if (e.key === "Tab") keepFocusInModal(e);
});
document.addEventListener("change", (e) => {
  if (e.target.name === "price_currency") showRate(e.target);
});
document.addEventListener("submit", (e) => {
  if (e.target.matches("form[data-form]")) { e.preventDefault(); handleSubmit(e.target); }
});
window.addEventListener("hashchange", () => {
  const fromHash = tabFromHash();
  if (fromHash && fromHash !== state.activeTab) {
    switchTab(fromHash, { updateHash: false });
  }
});

// --------------------------------------------------------------------------
// Init
// --------------------------------------------------------------------------
initAsk({ api, toast, post: (url, body, signal) => request("POST", url, body, signal) });
switchTab(getInitialTab(), { updateHash: false, load: true });
setInterval(() => { if (state.activeTab !== "ask") loadActiveTab(); }, PORTFOLIO_MS);
setInterval(() => {
  if (state.activeTab === "dividend") loadNews("dividend");
}, NEWS_MS);
