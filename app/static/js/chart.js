// Hand-drawn SVG charts, no dependencies. ES module.
//
// Colour never appears here: marks get a class (s-main, s-ref, s-sell, s-div) and
// style.css maps it to the theme's variables, so a new theme repaints every chart
// at once without redrawing. Text that comes from data goes in as textContent.

const SVG_NS = "http://www.w3.org/2000/svg";
const TAU = Math.PI * 2;

function mk(tag, attrs = {}, parent = null) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (parent) parent.appendChild(node);
  return node;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

// Timestamp for a YYYY-MM-DD date. Series are positioned by date, not by array
// index, so gaps (weekends, days before the app ran) don't distort the time axis
// and two series line up.
const ts = (d) => Date.parse(d + "T00:00:00Z");
const DAY = 86400000;
export function chartDate(d, withYear = true) {
  return new Date(ts(d)).toLocaleDateString("en-GB", {
    day: "numeric", month: "short", timeZone: "UTC", ...(withYear ? { year: "numeric" } : {}) });
}

// Charts are drawn at their real on-screen size. A fixed viewBox stretched to fit
// distorted the text; this redraws instead when the element changes size.
const drawn = new WeakMap();
const watcher = typeof ResizeObserver === "undefined" ? null : new ResizeObserver((entries) => {
  for (const e of entries) {
    const d = drawn.get(e.target);
    const w = Math.round(e.contentRect.width), h = Math.round(e.contentRect.height);
    if (d && w && h && (w !== d.w || h !== d.h)) d.redraw();
  }
});
function fit(svg, redraw) {
  const box = svg.getBoundingClientRect();
  const w = Math.round(box.width) || 640, h = Math.round(box.height) || 200;
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  drawn.set(svg, { w, h, redraw });
  if (watcher) watcher.observe(svg);
  return [w, h];
}

// Round axis steps (1, 2, 2.5 or 5 × a power of ten) covering [min, max].
function ticks(min, max, want) {
  const raw = (max - min) / want || 1;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= raw * 0.999);
  const out = [];
  for (let v = Math.ceil(min / step - 1e-9) * step; v <= max + step * 1e-6; v += step) {
    out.push(Math.abs(v) < step * 1e-6 ? 0 : v);
  }
  return out;
}

// The last value at or before `t` (a day with no quote keeps the previous one).
function valueAt(points, t) {
  let found = null;
  for (const p of points) {
    if (p.t > t) break;
    found = p;
  }
  return found;
}

/**
 * Line chart with an axis, a legend for two or more lines, and a readout that
 * follows the pointer or the arrow keys.
 *
 * series: [{ name, cls, points: [{date, value}], area?, dash?, dots? }], the first being
 *         the one the crosshair snaps to and the one drawn on top.
 * opts:   { format(value) for the readout, axis(value) for the scale, zero: keep 0
 *         in view, key: <ul> for the legend, label: accessible name, empty: text }
 */
export function lineChart(svg, series, opts = {}) {
  clear(svg);
  const host = svg.parentElement;
  const old = host.querySelector(".chart-tip");
  if (old) old.remove();
  host.onpointermove = host.onpointerleave = host.onpointerdown = host.onkeydown = host.onblur = null;

  const [W, H] = fit(svg, () => lineChart(svg, series, opts));
  const lines = series.map((s) => ({
    ...s,
    points: (s.points || []).filter((p) => p.value != null && !isNaN(p.value))
      .map((p) => ({ ...p, t: ts(p.date) })),
  })).filter((s) => s.points.length >= 2);
  drawKey(opts.key, lines, opts.format);
  svg.setAttribute("role", "img");
  if (!lines.length) {
    svg.setAttribute("aria-label", opts.empty || "No data");
    mk("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "ch-empty" }, svg)
      .textContent = opts.empty || "Not enough history yet";
    host.removeAttribute("tabindex");
    return;
  }

  const padT = 16, padB = 24;
  const all = lines.flatMap((s) => s.points);
  const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t));
  let lo = Math.min(...all.map((p) => p.value)), hi = Math.max(...all.map((p) => p.value));
  if (opts.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  if (hi === lo) { hi += Math.abs(hi) * 0.01 || 1; lo -= Math.abs(lo) * 0.01 || 1; }
  const room = (hi - lo) * 0.06;
  if (!opts.zero || lo < 0) lo = lo >= 0 ? Math.max(0, lo - room) : lo - room;
  hi += room;
  // The line runs from edge to edge, less room for the end dot.
  const x = (t) => 1 + ((t - t0) / ((t1 - t0) || 1)) * (W - 8);
  const y = (v) => padT + (1 - (v - lo) / (hi - lo)) * (H - padT - padB);

  // ----- scale -----
  const axis = opts.axis || String;
  const levels = ticks(lo, hi, Math.max(3, Math.round((H - padT - padB) / 56)));
  for (const v of levels) {
    mk("line", { x1: 0, x2: W, y1: y(v).toFixed(1), y2: y(v).toFixed(1),
      class: v === 0 && opts.zero ? "ch-zero" : "ch-grid" }, svg);
  }

  // ----- lines -----
  const id = svg.id || "chart";
  for (const s of [...lines].reverse()) {
    const g = mk("g", { class: s.cls }, svg);
    const path = s.points.map((p) => `${x(p.t).toFixed(1)},${y(p.value).toFixed(1)}`).join(" ");
    const last = s.points[s.points.length - 1];
    if (s.area) {
      const grad = mk("linearGradient", { id: `${id}-fade`, x1: 0, x2: 0, y1: 0, y2: 1 }, g);
      mk("stop", { offset: "0", class: "ch-fade-a" }, grad);
      mk("stop", { offset: "1", class: "ch-fade-b" }, grad);
      const foot = y(opts.zero ? 0 : lo).toFixed(1);
      mk("polygon", { points: `${x(s.points[0].t).toFixed(1)},${foot} ${path} ${x(last.t).toFixed(1)},${foot}`,
        fill: `url(#${id}-fade)` }, g);
    }
    mk("polyline", { points: path, class: `ch-line${s.dash ? " ch-dash" : s.dots ? " ch-dots" : ""}` }, g);
    mk("circle", { cx: x(last.t).toFixed(1), cy: y(last.value).toFixed(1), r: 4, class: "ch-dot" }, g);
  }

  // ----- labels, above the lines with a halo so both stay readable -----
  for (const v of levels) {
    if (y(v) < padT - 4) continue;
    mk("text", { x: 8, y: (y(v) - 5).toFixed(1), class: "ch-label" }, svg).textContent = axis(v);
  }
  const span = (t1 - t0) / DAY;
  const count = Math.max(2, Math.min(6, Math.floor(W / 130)));
  const seen = new Set();
  for (let i = 0; i < count; i++) {
    const iso = new Date(t0 + Math.round((span * i) / (count - 1)) * DAY).toISOString().slice(0, 10);
    if (seen.has(iso)) continue;
    seen.add(iso);
    const anchor = i === 0 ? "start" : i === count - 1 ? "end" : "middle";
    const at = i === 0 ? 8 : i === count - 1 ? W - 8 : x(ts(iso));
    mk("text", { x: at.toFixed(1), y: H - 7, "text-anchor": anchor, class: "ch-label" }, svg)
      .textContent = chartDate(iso, span > 330);
  }

  // ----- readout -----
  const lead = lines.find((s) => s.name === series[0].name) || lines[0];
  const format = opts.format || String;
  const cross = mk("g", { class: "ch-cross", visibility: "hidden" }, svg);
  const rule = mk("line", { y1: padT - 8, y2: H - padB }, cross);
  const dots = lines.map((s) => mk("circle", { r: 4.5, class: `ch-dot ${s.cls}` }, cross));
  const tip = document.createElement("div");
  tip.className = "chart-tip";
  tip.setAttribute("role", "status");
  tip.hidden = true;
  host.appendChild(tip);
  let at = lead.points.length - 1;

  const show = (i) => {
    at = Math.max(0, Math.min(lead.points.length - 1, i));
    const p = lead.points[at], px = x(p.t);
    rule.setAttribute("x1", px); rule.setAttribute("x2", px);
    cross.setAttribute("visibility", "visible");
    clear(tip);
    const when = document.createElement("span");
    when.className = "tip-date";
    when.textContent = chartDate(p.date);
    tip.appendChild(when);
    // Listed in the order they were given: the lead first.
    lines.forEach((s, n) => {
      const q = valueAt(s.points, p.t);
      dots[n].setAttribute("visibility", q ? "inherit" : "hidden");
      if (!q) return;
      dots[n].setAttribute("cx", px); dots[n].setAttribute("cy", y(q.value));
      const row = document.createElement("span");
      row.className = `tip-row ${s.cls}`;
      const key = document.createElement("i"), val = document.createElement("b");
      val.textContent = format(q.value);
      row.append(key, val, lines.length > 1 ? s.name : "");
      tip.appendChild(row);
    });
    tip.hidden = false;
    // Beside the crosshair, never over the point it describes.
    const wide = tip.offsetWidth, gap = 14;
    const left = px + gap + wide > W ? px - gap - wide : px + gap;
    tip.style.left = `${Math.max(4, Math.min(W - wide - 4, left))}px`;
  };
  const hide = () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; };
  const nearest = (clientX) => {
    const px = clientX - svg.getBoundingClientRect().left;
    let best = 0, gap = Infinity;
    lead.points.forEach((p, i) => {
      const d = Math.abs(x(p.t) - px);
      if (d < gap) { gap = d; best = i; }
    });
    return best;
  };

  svg.setAttribute("aria-label", summary(lines, format, opts.label));
  host.tabIndex = 0;
  host.setAttribute("role", "group");
  host.setAttribute("aria-label", `${opts.label || "Chart"}. Use the left and right arrow keys to read each day.`);
  host.onpointermove = host.onpointerdown = (e) => show(nearest(e.clientX));
  host.onpointerleave = hide;
  host.onblur = hide;
  host.onkeydown = (e) => {
    const step = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: lead.points.length - 1 }[e.key];
    if (step !== undefined) { e.preventDefault(); show(step); }
  };
}

function summary(lines, format, label) {
  const parts = lines.map((s) => {
    const a = s.points[0], b = s.points[s.points.length - 1];
    return `${s.name}: ${format(a.value)} on ${chartDate(a.date)}, ${format(b.value)} on ${chartDate(b.date)}`;
  });
  return `${label ? label + ". " : ""}${parts.join(". ")}`;
}

// The legend: one entry per line, with its latest value. A single line needs none.
function drawKey(list, lines, format = String) {
  if (!list) return;
  clear(list);
  list.hidden = lines.length < 2;
  if (list.hidden) return;
  for (const s of lines) {
    const li = document.createElement("li");
    li.className = s.cls;
    const key = document.createElement("i"), val = document.createElement("b");
    if (s.dash || s.dots) key.className = s.dash ? "dash" : "dots";
    val.textContent = format(s.points[s.points.length - 1].value);
    li.append(key, `${s.name} `, val);
    list.appendChild(li);
  }
}

// --------------------------------------------------------------------------
// Allocation donut
// --------------------------------------------------------------------------
function arc(r, a, b) {
  const large = b - a > Math.PI ? 1 : 0;
  const pt = (t) => `${(60 + r * Math.cos(t)).toFixed(3)} ${(60 + r * Math.sin(t)).toFixed(3)}`;
  return `M ${pt(a)} A ${r} ${r} 0 ${large} 1 ${pt(b)}`;
}

/**
 * segments: [{ label, value, slot }], drawn in that order. slot is a chart hue 1–8,
 * or 0 for the neutral one; it belongs to the holding, not to its rank, so a price
 * move never repaints the chart. total and caption are written in the middle.
 */
export function drawDonut(svg, segments, { total = "", caption = "" } = {}) {
  clear(svg);
  const live = segments.filter((s) => s.value > 0);
  const sum = live.reduce((t, s) => t + s.value, 0);
  const R = 50, gap = live.length > 1 ? 2 / R : 0;
  if (!sum) mk("circle", { cx: 60, cy: 60, r: R, class: "donut-none" }, svg);
  let a = -Math.PI / 2;
  const middle = mk("text", { x: 60, y: 60, "text-anchor": "middle", class: "donut-total" });
  const under = mk("text", { x: 60, y: 73, "text-anchor": "middle", class: "donut-caption" });
  const rest = () => { middle.textContent = total; under.textContent = caption; };
  for (const s of live) {
    const sweep = (s.value / sum) * TAU;
    // A full circle can't be drawn as one arc; a sliver must keep some width.
    const end = a + Math.max(0.012, Math.min(sweep, TAU - 1e-3) - gap);
    const path = mk("path", { d: arc(R, a + gap / 2, end + gap / 2), class: `donut-part c${s.slot}`, "data-part": s.label }, svg);
    mk("title", {}, path).textContent = `${s.label}: ${(s.value / sum * 100).toFixed(1)}%`;
    path.addEventListener("pointerenter", () => {
      middle.textContent = `${(s.value / sum * 100).toFixed(1)}%`; under.textContent = s.label;
    });
    path.addEventListener("pointerleave", rest);
    a += sweep;
  }
  rest();
  svg.append(middle, under);
}

// --------------------------------------------------------------------------
// Small marks, returned as markup. Only numbers go in, so they are safe to inject.
// --------------------------------------------------------------------------
// 30-day trend for one holding. `points` is an array of closing prices.
export function sparkSvg(points) {
  if (!points || points.length < 2) return '<span class="muted">—</span>';
  const w = 72, h = 24, pad = 2;
  const min = Math.min(...points), max = Math.max(...points), span = (max - min) || 1;
  const pts = points.map((v, i) =>
    `${(pad + (i / (points.length - 1)) * (w - 2 * pad)).toFixed(1)},`
    + `${(pad + (1 - (v - min) / span) * (h - 2 * pad)).toFixed(1)}`).join(" ");
  const up = points[points.length - 1] >= points[0];
  return `<svg class="spark-svg ${up ? "is-up" : "is-down"}" viewBox="0 0 ${w} ${h}"`
    + ` preserveAspectRatio="none" aria-hidden="true"><polyline points="${pts}"/></svg>`;
}

// Where the price sits between the stop-loss (left) and the target (right).
export function proximityBar(rangePct, alertState) {
  if (rangePct == null || isNaN(rangePct)) return "";
  const at = Math.max(0, Math.min(100, Number(rangePct))).toFixed(1);
  const state = ["stop_breached", "target_hit", "approaching_target", "approaching_stop"]
    .includes(alertState) ? alertState : "none";
  return `<svg class="prox-svg is-${state}" height="14" aria-hidden="true">`
    + `<line x1="0" x2="100%" y1="7" y2="7" class="prox-track"/>`
    + `<line x1="0" x2="${at}%" y1="7" y2="7" class="prox-fill"/>`
    + `<circle cx="${at}%" cy="7" r="5"/></svg>`;
}
