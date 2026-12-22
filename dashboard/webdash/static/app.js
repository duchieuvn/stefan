/* Link Dashboard — front end (vanilla JS + ECharts). */
"use strict";

(() => {
  // ------------------------------------------------------------ constants

  // Validated categorical palette (fixed order; light / dark steps of the same hues).
  const SLOTS_LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
  const SLOTS_DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];
  // Single-hue sequential ramp (blue 100 → 700).
  const RAMP = ["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced",
    "#257de0", "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"];
  const MAX_FOCUS = 8;
  const PRESETS = { "1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, all: null };
  const LIVE_INTERVAL_MS = 30000;
  const FIELD_LABELS = {
    freq_mhz: ["Frequency", "MHz"], tx_power: ["TX power", "dBm"], sf: ["Spreading factor", ""],
    bw_khz: ["Bandwidth", "kHz"], cr_denom: ["Coding rate", "4/"], lora_applied: ["LoRa applied", ""],
    port: ["Serial port", ""], baudrate: ["Baud rate", ""], measure_interval_s: ["Measure interval", "s"],
    nodes_csv: ["Nodes", ""],
  };
  const TABLE_COLS = [
    { key: "link", label: "Link", left: true },
    { key: "n", label: "Samples" },
    { key: "success_pct", label: "Success", unit: "%", metric: true },
    { key: "rssi", label: "RSSI", unit: "dBm", metric: true },
    { key: "rssi_std", label: "RSSI σ", unit: "dB", needs: "rssi" },
    { key: "snr", label: "SNR", unit: "dB", metric: true },
    { key: "e2e_ms", label: "Latency", unit: "ms", metric: true },
    { key: "_trend", label: "Trend", nosort: true },
  ];
  const ICON = {
    x: '<svg class="ico" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg>',
    folder: '<svg class="ico" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
    db: '<svg class="ico" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/></svg>',
    clock: '<svg class="ico" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
  };

  // ------------------------------------------------------------ state

  const state = {
    config: { default_db: null, browse_root: "" },
    db: null,          // absolute path of the open database
    meta: null,        // /api/open result
    mode: null,        // mode key
    metric: null,      // metric key
    range: null,       // {start, end} in epoch seconds (naive timestamps read as UTC)
    preset: "all",     // preset key, or null for a custom range
    history: [],       // previous ranges, for "Zoom out"
    data: null,        // /api/query result (+ derived caches)
    focus: new Map(),  // link "s-r" -> palette slot
    showCtx: true,
    hovered: null,
    sort: { key: "link", dir: 1 },
    search: "",
    reqId: 0,
    browseDir: null,
    liveTimer: null,
  };

  // ------------------------------------------------------------ helpers

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const pad = (n) => String(n).padStart(2, "0");

  function h(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "html") node.innerHTML = v;          // only ever used with static icon markup
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (k === "style" && typeof v === "object") Object.assign(node.style, v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c == null || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  const isDark = () => {
    const t = document.documentElement.dataset.theme;
    return t ? t === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  };
  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const slotColor = (slot) => (isDark() ? SLOTS_DARK : SLOTS_LIGHT)[slot];

  const nf0 = new Intl.NumberFormat("en-US");
  const fmtInt = (v) => (v == null ? "–" : nf0.format(Math.round(v)));
  const fmtNum = (v, d = 1) => (v == null || Number.isNaN(v) ? "–" :
    Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  const fmtCompact = (v) => new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(v);
  const fmtBytes = (b) => b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(0)} KB` :
    b < 1073741824 ? `${(b / 1048576).toFixed(1)} MB` : `${(b / 1073741824).toFixed(2)} GB`;

  function fmtTs(sec, seconds = false) {
    const d = new Date(sec * 1000);
    const s = `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
    return seconds ? `${s}:${pad(d.getUTCSeconds())}` : s;
  }
  const toIso = (sec) => fmtTs(sec, true).replace(" ", "T");
  const toInput = (sec) => fmtTs(sec).replace(" ", "T");
  function parseIso(s) {
    if (!s) return null;
    let v = s.trim().replace(" ", "T");
    if (/T\d\d:\d\d$/.test(v)) v += ":00";
    const ms = Date.parse(v + "Z");
    return Number.isNaN(ms) ? null : ms / 1000;
  }
  function fmtBucket(s) {
    if (s % 86400 === 0) return `${s / 86400} day${s > 86400 ? "s" : ""}`;
    if (s % 3600 === 0) return `${s / 3600} h`;
    return `${s / 60} min`;
  }
  function fmtDuration(s) {
    if (s == null) return "–";
    if (s < 90) return `${Math.round(s)} s`;
    if (s < 3600) { const m = Math.floor(s / 60), r = Math.round(s % 60); return r ? `${m} min ${r} s` : `${m} min`; }
    if (s < 172800) return `${fmtNum(s / 3600, s < 36000 ? 1 : 0)} h`;
    return `${fmtNum(s / 86400, 0)} days`;
  }
  const linkLabel = (link) => link.replace("-", " → ");
  const median = (arr) => {
    if (!arr.length) return null;
    const a = Float64Array.from(arr).sort();
    const m = a.length >> 1;
    return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
  };
  function debounce(fn, ms) {
    let t;
    return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
  }

  async function api(path, params = {}, opts = {}) {
    const url = `${path}?${new URLSearchParams(params)}`;
    let res;
    try { res = await fetch(url, opts); }
    catch { throw new Error("Cannot reach the dashboard server. Is it still running?"); }
    const body = await res.json().catch(() => ({ error: res.statusText }));
    if (!res.ok) throw new Error(body.error || res.statusText);
    return body;
  }

  let toastTimer;
  function toast(msg, error = false) {
    const t = $("#toast");
    t.textContent = msg;
    t.className = "toast" + (error ? " error" : "");
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, error ? 6000 : 3000);
  }

  let busyCount = 0;
  function busy(on) {
    busyCount = Math.max(0, busyCount + (on ? 1 : -1));
    $("#progress").hidden = busyCount === 0;
    $("#main").classList.toggle("loading", busyCount > 0);
  }

  const modeInfo = () => state.meta && state.meta.modes.find((m) => m.key === state.mode);
  const metricInfo = () => modeInfo()?.metrics.find((m) => m.key === state.metric);

  // ------------------------------------------------------------ URL hash

  function writeHash() {
    if (!state.db) return;
    const p = new URLSearchParams({ db: state.db, mode: state.mode ?? "", metric: state.metric ?? "" });
    if (state.preset) p.set("preset", state.preset);
    else if (state.range) { p.set("start", toIso(state.range.start)); p.set("end", toIso(state.range.end)); }
    if (state.focus.size) p.set("focus", [...state.focus.keys()].join(","));
    history.replaceState(null, "", "#" + p.toString());
  }
  const readHash = () => Object.fromEntries(new URLSearchParams(location.hash.slice(1)));

  // ------------------------------------------------------------ opening a database

  async function openDb(path, hashState = {}) {
    const err = $("#dbError"), busyEl = $("#dbBusy");
    err.hidden = true;
    busyEl.hidden = false;
    busy(true);
    try {
      const meta = await api("/api/open", { db: path });
      state.db = meta.path;
      state.meta = meta;
      state.history = [];
      addRecent(meta.path);
      if ($("#dbDialog").open) $("#dbDialog").close();
      $("#welcome").hidden = true;
      document.title = `${meta.name} · Link Dashboard`;
      renderDbChip();
      const key = meta.modes.some((m) => m.key === hashState.mode) ? hashState.mode
        : meta.modes.some((m) => m.key === state.mode) ? state.mode : meta.modes[0].key;
      selectMode(key, hashState);
      return true;
    } catch (e) {
      err.textContent = e.message;
      err.hidden = false;
      if (!$("#dbDialog").open) openDialog();
      if (/Not a file/.test(e.message)) browseTo(path);
      return false;
    } finally {
      busyEl.hidden = true;
      busy(false);
    }
  }

  function selectMode(key, hs = {}) {
    state.mode = key;
    const mi = modeInfo();
    const keys = mi.metrics.map((m) => m.key);
    state.metric = keys.includes(hs.metric) ? hs.metric : keys.includes(state.metric) ? state.metric : keys[0];

    if (hs.focus !== undefined) {
      state.focus.clear();
      hs.focus.split(",").filter(Boolean).slice(0, MAX_FOCUS).forEach((l, i) => state.focus.set(l, i));
    }
    const known = new Set(mi.links.map(([s, r]) => `${s}-${r}`));
    for (const l of [...state.focus.keys()]) if (!known.has(l)) state.focus.delete(l);

    if (hs.start && hs.end && parseIso(hs.start) != null && parseIso(hs.end) != null) {
      state.preset = null;
      state.range = { start: parseIso(hs.start), end: parseIso(hs.end) };
    } else {
      const p = hs.preset in PRESETS ? hs.preset : state.preset || "all";
      state.preset = p;
      state.range = presetRange(p);
    }
    renderModeTabs();
    renderMetricTabs();
    renderConfigs();
    renderRangeUI();
    load();
  }

  function presetRange(p) {
    const mi = modeInfo();
    const first = parseIso(mi.first), last = parseIso(mi.last);
    if (first == null || last == null) {
      const now = Math.floor(Date.now() / 1000);
      return { start: now - 86400, end: now };
    }
    const end = Math.floor(last / 60) * 60 + 60;
    return { start: p === "all" ? Math.floor(first / 60) * 60 : end - PRESETS[p], end };
  }

  function setRange(range, preset = null, remember = true) {
    if (remember && state.range) {
      state.history.push({ range: state.range, preset: state.preset });
      if (state.history.length > 30) state.history.shift();
    }
    state.range = range;
    state.preset = preset;
    renderRangeUI();
    load();
  }

  // ------------------------------------------------------------ loading data

  async function load() {
    if (!state.db || !state.range) return;
    const id = ++state.reqId;
    busy(true);
    writeHash();
    try {
      const data = await api("/api/query", {
        db: state.db, mode: state.mode, start: toIso(state.range.start), end: toIso(state.range.end),
      });
      if (id !== state.reqId) return;
      data.ptsCache = {};
      state.data = data;
      renderAll();
    } catch (e) {
      if (id === state.reqId) toast(e.message, true);
    } finally {
      busy(false);
    }
  }

  async function refresh(quiet = false) {
    if (!state.db) return;
    const btn = $("#refreshBtn");
    btn.classList.add("spin");
    try {
      const meta = await api("/api/refresh", { db: state.db }, { method: "POST" });
      state.meta = meta;
      renderDbChip();
      renderModeTabs();
      renderConfigs();
      if (state.preset) state.range = presetRange(state.preset);
      renderRangeUI();
      await load();
      if (!quiet) toast("Refreshed from the database.");
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.classList.remove("spin");
    }
  }

  // Points for one series: [ms, value] pairs, with a null inserted where the
  // gap to the previous point is much larger than the usual spacing.
  function seriesPoints(key, values) {
    const cache = state.data.ptsCache;
    const ck = `${state.metric}|${key}`;
    if (cache[ck]) return cache[ck];
    const times = state.data.times, bucket = state.data.bucket;
    const diffs = [];
    let prev = null;
    for (let i = 0; i < times.length; i++) {
      if (values[i] == null) continue;
      if (prev != null) diffs.push(times[i] - prev);
      prev = times[i];
    }
    const spacing = median(diffs) || bucket;
    const gap = Math.max(2.5 * spacing, 1.5 * bucket);
    const pts = [];
    prev = null;
    for (let i = 0; i < times.length; i++) {
      const v = values[i];
      if (v == null) continue;
      if (prev != null && times[i] - prev > gap) pts.push([((prev + times[i]) / 2) * 1000, null]);
      pts.push([times[i] * 1000, v]);
      prev = times[i];
    }
    pts.spacing = spacing;
    cache[ck] = pts;
    return pts;
  }

  // ------------------------------------------------------------ focus (highlighted links)

  function toggleFocus(link) {
    if (state.focus.has(link)) {
      state.focus.delete(link);
    } else {
      if (state.focus.size >= MAX_FOCUS) {
        toast(`Up to ${MAX_FOCUS} links can be highlighted at once. Remove one first.`);
        return;
      }
      const used = new Set(state.focus.values());
      let slot = 0;
      while (used.has(slot)) slot++;
      state.focus.set(link, slot);
    }
    writeHash();
    renderFocusViews();
  }

  function renderFocusViews() {
    renderLegend();
    renderChart();
    renderMatrix();
    renderTable();
    renderKpis();
  }

  // ------------------------------------------------------------ rendering: chrome

  function renderDbChip() {
    const m = state.meta;
    $("#dbName").textContent = m ? m.name : "No database";
    $("#dbMeta").textContent = m ? `${fmtBytes(m.size)} · ${m.path.replace(/\/[^/]*$/, "") || "/"}` : "Click to open";
    $("#dbChip").title = m ? `${m.path}\nClick to open another database` : "Open a database";
  }

  function renderModeTabs() {
    const nav = $("#modeTabs");
    nav.replaceChildren(...(state.meta?.modes ?? []).map((m) =>
      h("button", {
        type: "button", role: "tab", "aria-selected": String(m.key === state.mode),
        title: `${m.table}: ${fmtInt(m.rows)} rows`,
        onclick: () => { if (m.key !== state.mode) selectMode(m.key); },
      }, m.label, h("span", { class: "count" }, fmtCompact(m.rows)))));
    const mi = modeInfo();
    const last = mi && parseIso(mi.last);
    $("#dataThrough").textContent = last ? `Data through ${fmtTs(last)}` : "";
  }

  function renderMetricTabs() {
    const box = $("#metricTabs");
    box.replaceChildren(...(modeInfo()?.metrics ?? []).map((m) =>
      h("button", {
        type: "button", "aria-pressed": String(m.key === state.metric),
        onclick: () => {
          state.metric = m.key;
          renderMetricTabs();
          writeHash();
          if (state.data) renderAll();
        },
      }, m.label)));
  }

  function renderRangeUI() {
    document.querySelectorAll("#presets button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.preset === state.preset)));
    if (state.range) {
      $("#startInput").value = toInput(state.range.start);
      $("#endInput").value = toInput(state.range.end);
    }
    $("#zoomOutBtn").disabled = state.history.length === 0;
  }

  function renderAll() {
    renderKpis();
    renderLegend();
    renderChart();
    renderMatrix();
    renderTable();
  }

  // ------------------------------------------------------------ KPIs

  function kpi({ label, value, unit, foot, bar, onclick, title }) {
    const tag = onclick ? "button" : "div";
    return h(tag, { class: "kpi", type: onclick ? "button" : null, onclick, title },
      h("div", { class: "kpi-label" }, label),
      h("div", { class: "kpi-value" }, value, unit ? h("span", { class: "unit" }, unit) : null),
      foot ? h("div", { class: "kpi-foot" }, foot) : null,
      bar != null ? h("div", { class: "bar" }, h("span", { style: { width: `${Math.max(0, Math.min(100, bar))}%` } })) : null);
  }

  function renderKpis() {
    const d = state.data, mi = modeInfo();
    if (!d || !mi) return;
    const t = d.totals, has = (k) => mi.metrics.some((m) => m.key === k);
    const range = (k) => {
      const v = d.summary.map((s) => s[k]).filter((x) => x != null);
      return v.length ? [Math.min(...v), Math.max(...v)] : null;
    };
    const tiles = [];
    if (has("success_pct")) {
      tiles.push(kpi({
        label: "Delivery success", value: fmtNum(t.success_pct, 1), unit: "%",
        foot: t.n ? `${fmtInt(t.failed)} failed of ${fmtInt(t.n)} attempts` : "No attempts in this range",
        bar: t.n ? t.success_pct : null,
      }));
    }
    for (const [k, lab, unit, dec] of [["rssi", "Mean RSSI", "dBm", 1], ["snr", "Mean SNR", "dB", 1], ["e2e_ms", "Mean latency", "ms", 0]]) {
      if (!has(k)) continue;
      const r = range(k);
      tiles.push(kpi({
        label: lab, value: fmtNum(t[k], dec), unit,
        foot: r ? `Links range ${fmtNum(r[0], dec)} to ${fmtNum(r[1], dec)} ${unit}` : null,
      }));
    }
    tiles.push(kpi({
      label: "Samples", value: fmtInt(t.n),
      foot: `${t.active_links} of ${mi.links.length} links active · ${mi.nodes.length} nodes`,
    }));
    if (d.rounds) {
      const r = d.rounds;
      const parts = [];
      if (r.avg_duration_s != null) parts.push(`${fmtNum(r.avg_duration_s, 1)} s per round`);
      if (r.timeouts != null) parts.push(`${fmtInt(r.timeouts)} timeouts`);
      tiles.push(kpi({ label: "Rounds", value: fmtInt(r.count), foot: parts.join(" · ") }));
    }
    // Weakest link on the current metric.
    const m = metricInfo();
    const lowerBetter = m.key === "e2e_ms";
    const cand = d.summary.filter((s) => s[m.key] != null);
    if (cand.length) {
      const w = cand.reduce((a, b) => (lowerBetter ? b[m.key] > a[m.key] : b[m.key] < a[m.key]) ? b : a);
      const on = state.focus.has(w.link);
      tiles.push(kpi({
        label: `Weakest link · ${m.label}`, value: linkLabel(w.link),
        foot: `${fmtNum(w[m.key], m.key === "snr" ? 2 : 1)} ${m.unit} · ${on ? "highlighted" : "click to highlight"}`,
        onclick: () => toggleFocus(w.link), title: "Highlight this link",
      }));
    }
    $("#kpis").replaceChildren(...tiles);
  }

  // ------------------------------------------------------------ legend

  function renderLegend() {
    const d = state.data;
    if (!d) return;
    const items = [h("span", { class: "chip static" }, h("span", { class: "key", style: { color: cssVar("--ink") } }), "Network mean")];
    const focused = [...state.focus.entries()].sort((a, b) => a[1] - b[1]);
    for (const [link, slot] of focused) {
      items.push(h("span", { class: "chip" },
        h("span", { class: "key", style: { color: slotColor(slot) } }), linkLabel(link),
        h("button", { type: "button", "aria-label": `Remove ${linkLabel(link)}`, title: "Remove highlight", html: ICON.x, onclick: () => toggleFocus(link) })));
    }
    if (state.showCtx) {
      const others = d.links.filter((l) => !state.focus.has(l)).length;
      if (others) items.push(h("span", { class: "chip static" }, h("span", { class: "key faint", style: { color: cssVar("--ink-2") } }), `Other links (${others})`));
    }
    $("#legend").replaceChildren(...items);
    $("#clearFocusBtn").disabled = state.focus.size === 0;
  }

  // ------------------------------------------------------------ time-series chart

  let tsChart, matrixChart;

  function axisCommon() {
    return {
      axisLine: { lineStyle: { color: cssVar("--axis") } },
      axisTick: { show: false },
      axisLabel: { color: cssVar("--ink-2"), fontSize: 11, hideOverlap: true },
      splitLine: { lineStyle: { color: cssVar("--grid"), width: 1 } },
      nameTextStyle: { color: cssVar("--ink-2"), fontSize: 11 },
    };
  }

  function tooltipBase() {
    return {
      backgroundColor: cssVar("--surface"),
      borderColor: cssVar("--border-strong"),
      borderWidth: 1,
      padding: [10, 12],
      textStyle: { color: cssVar("--ink"), fontSize: 12 },
      extraCssText: `box-shadow:${cssVar("--shadow-pop")};border-radius:10px;`,
      confine: true,
      transitionDuration: 0,
    };
  }

  function renderChart() {
    const d = state.data, m = metricInfo(), mi = modeInfo();
    if (!d || !m) return;
    $("#chartTitle").textContent = `${m.label} over time`;
    $("#chartSub").textContent = `${m.unit} · ${fmtBucket(d.bucket)} buckets · from the ${d.source} · ${fmtTs(state.range.start)} → ${fmtTs(state.range.end)}`;
    $("#tsEmpty").hidden = d.times.length > 0;

    const ink = cssVar("--ink"), ink2 = cssVar("--ink-2");
    const ctxColor = isDark() ? `rgba(239,239,239,${state.focus.size ? 0.10 : 0.17})` : `rgba(25,25,25,${state.focus.size ? 0.08 : 0.14})`;
    const labelEnds = state.focus.size > 0 && state.focus.size <= 4;
    const endLabel = (text) => ({ show: labelEnds, formatter: text, color: ink2, fontSize: 11, distance: 6 });
    const meanPts = seriesPoints("__mean", d.mean[m.key] || []);

    // Configuration changes inside the range, as thin markers.
    const marks = (mi.configs || []).slice(1).map((c, i) => ({ t: parseIso(c.start), n: i + 2 }))
      .filter((c) => c.t > state.range.start && c.t < state.range.end)
      .map((c) => ({ xAxis: c.t * 1000, label: { formatter: `Config ${c.n}` } }));

    const series = [{
      id: "mean", name: "Network mean", type: "line", data: meanPts, showSymbol: false, symbolSize: 8,
      lineStyle: { width: 2, color: ink }, itemStyle: { color: ink }, z: 5, connectNulls: false,
      emphasis: { disabled: true }, endLabel: endLabel("Mean"),
      markLine: marks.length ? {
        symbol: "none", silent: true, animation: false,
        lineStyle: { color: cssVar("--axis"), width: 1, type: "solid" },
        label: { color: ink2, fontSize: 11, position: "insideEndTop" }, data: marks,
      } : undefined,
    }];
    if (state.showCtx) {
      for (const link of d.links) {
        if (state.focus.has(link)) continue;
        series.push({
          id: `ctx:${link}`, name: link, type: "line", data: seriesPoints(link, d.series[m.key][link]),
          showSymbol: false, symbol: "circle", symbolSize: 6, triggerLineEvent: true, z: 1,
          lineStyle: { width: 1, color: ctxColor }, itemStyle: { color: ink2 },
          emphasis: { focus: "none", lineStyle: { width: 2, color: ink2 } },
        });
      }
    }
    for (const [link, slot] of [...state.focus.entries()].sort((a, b) => a[1] - b[1])) {
      const c = slotColor(slot);
      series.push({
        id: `f:${link}`, name: link, type: "line", data: seriesPoints(link, d.series[m.key][link] || []),
        showSymbol: false, symbolSize: 8, triggerLineEvent: true, z: 10,
        lineStyle: { width: 2, color: c }, itemStyle: { color: c, borderColor: cssVar("--surface"), borderWidth: 2 },
        emphasis: { focus: "none", lineStyle: { width: 2.5 } }, endLabel: endLabel(linkLabel(link)),
      });
    }

    const tol = Math.max(d.bucket, meanPts.spacing || d.bucket) * 1000 * 0.75;
    const ext = axisExtent();
    const win = { startValue: state.range.start * 1000, endValue: state.range.end * 1000 };
    tsChart.setOption({
      animation: false,
      useUTC: true,
      textStyle: { fontFamily: cssVar("--font") },
      grid: { left: 8, right: labelEnds ? 64 : 18, top: 26, bottom: 54, containLabel: true },
      // The axis always spans the whole dataset; the loaded range is the zoom window,
      // so the slider keeps a fixed scale and can be dragged back out.
      xAxis: { type: "time", min: ext.start * 1000, max: ext.end * 1000, ...axisCommon(), splitLine: { show: false } },
      yAxis: {
        type: "value", name: m.unit, nameGap: 12, ...axisCommon(),
        ...(m.key === "success_pct" ? { min: 0, max: 100 } : { scale: true }),
      },
      tooltip: {
        ...tooltipBase(), trigger: "axis",
        axisPointer: { type: "line", lineStyle: { color: cssVar("--axis"), width: 1 }, animation: false },
        formatter: (params) => tsTooltip(params, tol),
      },
      dataZoom: [
        { type: "inside", filterMode: "none", zoomOnMouseWheel: true, moveOnMouseMove: true, ...win },
        {
          type: "slider", ...win, height: 22, bottom: 10, filterMode: "none", showDetail: false,
          borderColor: cssVar("--border"), backgroundColor: "transparent",
          fillerColor: isDark() ? "rgba(255,255,255,0.08)" : "rgba(11,11,11,0.06)",
          handleStyle: { color: cssVar("--surface"), borderColor: cssVar("--axis") },
          moveHandleStyle: { color: cssVar("--axis") },
          dataBackground: { lineStyle: { color: cssVar("--axis"), width: 1 }, areaStyle: { color: cssVar("--grid") } },
          selectedDataBackground: { lineStyle: { color: ink2, width: 1 }, areaStyle: { color: cssVar("--grid") } },
          labelFormatter: "",
        },
      ],
      series: series.map((x) => ({ ...x, labelLayout: { moveOverlap: "shiftY" } })),
    }, { notMerge: true });
  }

  function tsTooltip(params, tol) {
    if (!params.length) return "";
    const axis = params[0].axisValue;
    const m = metricInfo(), dec = m.key === "snr" ? 2 : 1;
    const near = (p) => p.value && p.value[1] != null && Math.abs(p.value[0] - axis) <= tol;
    const rows = [];
    const row = (color, label, v, faint) =>
      `<div class="tt-row"><span class="tt-key${faint ? " faint" : ""}" style="color:${color}"></span>` +
      `<span class="tt-val">${esc(fmtNum(v, dec))}</span><span class="tt-lab">${esc(label)}</span></div>`;
    const mean = params.find((p) => p.seriesId === "mean");
    const foc = params.filter((p) => p.seriesId.startsWith("f:") && near(p))
      .sort((a, b) => b.value[1] - a.value[1]);
    for (const p of foc) rows.push(row(slotColor(state.focus.get(p.seriesName)), linkLabel(p.seriesName), p.value[1]));
    if (mean && near(mean)) rows.push(row(cssVar("--ink"), "Network mean", mean.value[1]));
    if (state.hovered && !state.focus.has(state.hovered)) {
      const p = params.find((q) => q.seriesId === `ctx:${state.hovered}`);
      if (p && near(p)) rows.push(row(cssVar("--ink-2"), `${linkLabel(state.hovered)} (click to highlight)`, p.value[1], true));
    }
    if (!rows.length) return "";
    const foot = !state.focus.size && !state.hovered ? '<div class="tt-foot">Point at a grey line to identify it</div>' : "";
    return `<div class="tt"><div class="tt-head">${esc(fmtTs(axis / 1000))}<span class="tt-dim">${esc(fmtBucket(state.data.bucket))} · ${esc(m.unit)}</span></div>${rows.join("")}${foot}</div>`;
  }

  const onZoom = debounce(() => {
    const opt = tsChart.getOption();
    const dz = opt.dataZoom && opt.dataZoom[0];
    if (!dz || !state.range) return;
    const ext = axisExtent(), span = ext.end - ext.start;
    let s = dz.startValue != null ? dz.startValue / 1000 : ext.start + span * dz.start / 100;
    let e = dz.endValue != null ? dz.endValue / 1000 : ext.start + span * dz.end / 100;
    if (e - s < 600) { const c = (s + e) / 2; s = c - 300; e = c + 300; }
    s = Math.max(ext.start, Math.floor(s / 60) * 60);
    e = Math.min(ext.end, Math.ceil(e / 60) * 60);
    if (Math.abs(s - state.range.start) < 60 && Math.abs(e - state.range.end) < 60) return;
    // Zoomed all the way out: that is the "All" preset again.
    const all = presetRange("all");
    const whole = s <= all.start && e >= all.end;
    setRange({ start: s, end: e }, whole ? "all" : null, true);
  }, 650);

  // Fixed extent of the time axis: all data in the mode, widened to cover a custom range.
  function axisExtent() {
    const all = presetRange("all");
    return { start: Math.min(all.start, state.range.start), end: Math.max(all.end, state.range.end) };
  }

  // ------------------------------------------------------------ link matrix

  function renderMatrix() {
    const d = state.data, m = metricInfo(), mi = modeInfo();
    if (!d || !m) return;
    const nodes = mi.nodes.map(String);
    const idx = new Map(nodes.map((n, i) => [n, i]));
    const dec = m.key === "snr" ? 2 : 1;
    const vals = d.summary.map((s) => s[m.key]).filter((v) => v != null);
    const lo = vals.length ? Math.min(...vals) : 0, hi = vals.length ? Math.max(...vals) : 1;
    const ramp = isDark() ? [...RAMP].reverse() : RAMP;
    const data = d.summary.filter((s) => s[m.key] != null).map((s) => ({
      value: [idx.get(String(s.receiver)), idx.get(String(s.sender)), s[m.key]],
      link: s.link, n: s.n, row: s,
    }));
    // Highlighted links: a dot in the link's colour, ringed with the surface so it reads on any cell.
    const marks = d.summary.filter((s) => state.focus.has(s.link)).map((s) => ({
      value: [idx.get(String(s.receiver)), idx.get(String(s.sender))], link: s.link, row: s,
      itemStyle: { color: slotColor(state.focus.get(s.link)) },
    }));
    $("#matrixSub").textContent = `Mean ${m.label} per link, sender (rows) → receiver (columns)`;
    matrixChart.setOption({
      animation: false,
      textStyle: { fontFamily: cssVar("--font") },
      grid: { left: 10, right: 12, top: 34, bottom: 62, containLabel: true },
      xAxis: {
        type: "category", data: nodes, position: "top", name: "Receiver", nameLocation: "middle", nameGap: 26,
        ...axisCommon(), axisLine: { show: false }, splitLine: { show: false },
      },
      yAxis: {
        type: "category", data: nodes, inverse: true, name: "Sender", nameLocation: "middle", nameGap: 30,
        ...axisCommon(), axisLine: { show: false }, splitLine: { show: false },
      },
      visualMap: {
        show: vals.length > 0,
        type: "continuous", min: lo, max: hi === lo ? lo + 1 : hi, calculable: false, orient: "horizontal",
        left: "center", bottom: 4, itemWidth: 12, itemHeight: 220, precision: dec,
        text: [`${fmtNum(hi, dec)} ${m.unit}`, `${fmtNum(lo, dec)} ${m.unit}`], textGap: 8,
        textStyle: { color: cssVar("--ink-2"), fontSize: 11 }, inRange: { color: ramp },
      },
      tooltip: {
        ...tooltipBase(), trigger: "item",
        formatter: (p) => {
          const s = p.data.row;
          const lines = [`<div class="tt-head">${esc(linkLabel(s.link))}<span class="tt-dim">sender → receiver</span></div>`];
          for (const mm of mi.metrics) {
            if (s[mm.key] == null) continue;
            lines.push(`<div class="tt-row"><span class="tt-val">${esc(fmtNum(s[mm.key], mm.key === "snr" ? 2 : 1))}</span><span class="tt-lab">${esc(mm.unit)} ${esc(mm.label)}</span></div>`);
          }
          lines.push(`<div class="tt-foot">${esc(fmtInt(s.n))} samples · click to ${state.focus.has(s.link) ? "remove highlight" : "highlight"}</div>`);
          return `<div class="tt">${lines.join("")}</div>`;
        },
      },
      series: [{
        type: "heatmap", data,
        itemStyle: { borderColor: cssVar("--surface"), borderWidth: 2, borderRadius: 3 },
        emphasis: { itemStyle: { borderColor: cssVar("--ink"), borderWidth: 2 } },
      }, {
        type: "scatter", data: marks, symbol: "circle", symbolSize: 13, z: 5,
        itemStyle: { borderColor: cssVar("--surface"), borderWidth: 2.5 },
        emphasis: { scale: 1.2 },
      }],
    }, { notMerge: true });
  }

  // ------------------------------------------------------------ link table

  function sparkline(values, color) {
    const W = 96, H = 22;
    const pts = [];
    let lo = Infinity, hi = -Infinity;
    values.forEach((v, i) => { if (v != null) { pts.push([i, v]); lo = Math.min(lo, v); hi = Math.max(hi, v); } });
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", W); svg.setAttribute("height", H); svg.setAttribute("class", "spark");
    svg.setAttribute("aria-hidden", "true");
    if (pts.length < 2) return svg;
    const n = values.length - 1 || 1, span = hi - lo || 1;
    const pl = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    pl.setAttribute("points", pts.map(([i, v]) => `${(i / n * (W - 2) + 1).toFixed(1)},${(H - 2 - (v - lo) / span * (H - 4)).toFixed(1)}`).join(" "));
    pl.setAttribute("stroke", color);
    svg.append(pl);
    return svg;
  }

  function matchSearch(row) {
    const q = state.search.trim();
    if (!q) return true;
    const pair = q.match(/^(\d+)\s*(?:-|→|>|->|\s)\s*(\d+)$/);
    if (pair) return row.sender === +pair[1] && row.receiver === +pair[2];
    if (/^\d+$/.test(q)) return row.sender === +q || row.receiver === +q;
    return linkLabel(row.link).includes(q);
  }

  function renderTable() {
    const d = state.data, mi = modeInfo(), m = metricInfo();
    if (!d || !mi) return;
    const metricKeys = new Set(mi.metrics.map((x) => x.key));
    const cols = TABLE_COLS.filter((c) => (!c.metric || metricKeys.has(c.key)) && (!c.needs || metricKeys.has(c.needs)));
    const { key, dir } = state.sort;

    $("#linkTable thead").replaceChildren(h("tr", {}, ...cols.map((c) => {
      const label = c.key === "_trend" ? `Trend (${m.label})` : c.unit ? `${c.label} (${c.unit})` : c.label;
      return h("th", {
        class: c.left ? "left" : null, scope: "col",
        "aria-sort": c.key === key ? (dir > 0 ? "ascending" : "descending") : null,
        onclick: c.nosort ? null : () => {
          state.sort = { key: c.key, dir: state.sort.key === c.key ? -state.sort.dir : (c.key === "link" ? 1 : -1) };
          renderTable();
        },
        style: c.nosort ? { cursor: "default" } : null,
      }, label, c.key === key ? h("span", { class: "arrow" }, dir > 0 ? " ↑" : " ↓") : null);
    })));

    let rows = d.summary.filter(matchSearch);
    rows.sort((a, b) => {
      if (key === "link") return dir * (a.sender - b.sender || a.receiver - b.receiver);
      const av = a[key], bv = b[key];
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return dir * (av - bv);
    });

    const ink3 = cssVar("--ink-3");
    $("#linkTable tbody").replaceChildren(...rows.map((r) => {
      const slot = state.focus.get(r.link);
      const color = slot != null ? slotColor(slot) : null;
      return h("tr", {
        class: slot != null ? "focused" : null, style: color ? { "--c": color } : null,
        tabindex: "0", title: slot != null ? "Click to remove highlight" : "Click to highlight",
        onclick: () => toggleFocus(r.link),
        onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleFocus(r.link); } },
      }, ...cols.map((c) => {
        if (c.key === "link") return h("td", { class: "left" }, h("span", { class: "link-cell" }, h("span", { class: "swatch" }), linkLabel(r.link)));
        if (c.key === "n") return h("td", {}, fmtInt(r.n));
        if (c.key === "_trend") return h("td", {}, sparkline(d.series[m.key][r.link] || [], color || ink3));
        const v = r[c.key];
        return h("td", { class: v == null ? "muted" : null }, fmtNum(v, c.key === "snr" || c.key === "rssi_std" ? 2 : 1));
      }));
    }));
    $("#tableSub").textContent = `${rows.length} of ${d.summary.length} links · means over the selected range · click a row to highlight`;
  }

  // ------------------------------------------------------------ configuration history

  function fieldText(k, v) {
    if (v == null) return "–";
    const [, unit] = FIELD_LABELS[k] || [k, ""];
    if (k === "cr_denom") return `4/${v}`;
    if (k === "lora_applied") return v ? "Yes" : "No";
    if (k === "nodes_csv") return String(v).split(",").length + " (" + v + ")";
    return unit && unit !== "4/" ? `${v} ${unit}` : String(v);
  }

  function renderConfigs() {
    const list = $("#configList"), mi = modeInfo();
    const periods = mi?.configs ?? [];
    if (!periods.length) {
      list.replaceChildren(h("p", { class: "config-empty" }, mi?.has_rounds ? "No rounds recorded." : "This mode has no rounds table."));
      return;
    }
    list.replaceChildren(...periods.map((p, i) => {
      const prev = periods[i - 1];
      const s = parseIso(p.start), e = parseIso(p.end);
      const fields = Object.entries(p.fields);
      return h("button", {
        type: "button", class: "config",
        onclick: () => setRange({ start: Math.floor(s / 60) * 60, end: Math.ceil(e / 60) * 60 + 60 }, null, true),
      },
        h("div", { class: "config-head" },
          h("span", { class: "config-title" }, `Config ${i + 1}`),
          h("span", { class: "config-badge" }, `${fmtInt(p.rounds)} rounds${p.round_interval_s ? ` · every ${fmtDuration(p.round_interval_s)}` : ""}`)),
        h("div", { class: "config-when" }, `${fmtTs(s)} → ${fmtTs(e)} · ${fmtDuration(e - s)}`),
        fields.length ? h("dl", { class: "config-fields" }, ...fields.flatMap(([k, v]) => [
          h("dt", {}, (FIELD_LABELS[k] || [k])[0]),
          h("dd", { class: prev && prev.fields[k] !== v ? "changed" : null, title: prev && prev.fields[k] !== v ? `Changed from ${fieldText(k, prev.fields[k])}` : null }, fieldText(k, v)),
        ])) : null);
    }));
  }

  // ------------------------------------------------------------ database dialog

  const recent = () => { try { return JSON.parse(localStorage.getItem("ld.recent") || "[]"); } catch { return []; } };
  function addRecent(path) {
    localStorage.setItem("ld.recent", JSON.stringify([path, ...recent().filter((p) => p !== path)].slice(0, 8)));
  }
  function removeRecent(path) {
    localStorage.setItem("ld.recent", JSON.stringify(recent().filter((p) => p !== path)));
    renderRecent();
  }
  const dirname = (p) => p.replace(/\/[^/]*$/, "") || "/";
  const basename = (p) => p.replace(/^.*\//, "");

  function renderRecent() {
    const items = recent();
    $("#recentBox").hidden = items.length === 0;
    $("#recentList").replaceChildren(...items.map((p) => h("li", { class: "recent-item" },
      h("button", { type: "button", class: "file-row", title: p, onclick: () => openDb(p) },
        h("span", { html: ICON.clock, style: { display: "contents" } }),
        h("span", { class: "name" }, basename(p)),
        h("span", { class: "path" }, dirname(p))),
      h("button", { type: "button", class: "icon-btn", title: "Remove from list", "aria-label": `Remove ${basename(p)} from recent`, html: ICON.x, onclick: () => removeRecent(p) }))));
  }

  async function browseTo(dir) {
    try {
      const res = await api("/api/browse", dir ? { dir } : {});
      state.browseDir = res.dir;
      $("#browseDir").textContent = res.dir;
      $("#upBtn").disabled = !res.parent;
      $("#upBtn").onclick = () => res.parent && browseTo(res.parent);
      const rows = [
        ...res.dirs.map((d) => h("li", {}, h("button", { type: "button", class: "file-row dir", onclick: () => browseTo(d.path) },
          h("span", { html: ICON.folder, style: { display: "contents" } }), h("span", { class: "name" }, d.name)))),
        ...res.files.map((f) => h("li", {}, h("button", {
          type: "button", class: "file-row", title: f.path,
          onclick: () => { $("#pathInput").value = f.path; openDb(f.path); },
        },
          h("span", { html: ICON.db, style: { display: "contents" } }), h("span", { class: "name" }, f.name),
          h("span", { class: "meta" }, `${fmtBytes(f.size)} · ${f.modified.replace("T", " ").slice(0, 16)}`)))),
      ];
      $("#browseList").replaceChildren(...(rows.length ? rows : [h("li", { class: "file-empty" }, "No folders or database files here.")]));
    } catch (e) {
      $("#dbError").textContent = e.message;
      $("#dbError").hidden = false;
    }
  }

  function openDialog() {
    const dlg = $("#dbDialog");
    renderRecent();
    const r = recent();
    $("#pathInput").value = state.db || r[0] || "";
    browseTo(state.db ? dirname(state.db) : r[0] ? dirname(r[0]) : state.browseDir || state.config.browse_root);
    if (!dlg.open) dlg.showModal();
    $("#pathInput").focus();
    $("#pathInput").select();
  }

  // ------------------------------------------------------------ theme & live

  function applyTheme() {
    if (!state.data) return;
    renderAll();
  }

  function setLive(on) {
    clearInterval(state.liveTimer);
    state.liveTimer = on ? setInterval(() => refresh(true), LIVE_INTERVAL_MS) : null;
    localStorage.setItem("ld.live", on ? "1" : "0");
  }

  // ------------------------------------------------------------ wiring

  function bind() {
    tsChart = echarts.init($("#tsChart"));
    matrixChart = echarts.init($("#matrixChart"));
    new ResizeObserver(() => { tsChart.resize(); matrixChart.resize(); }).observe($("#main"));

    tsChart.on("mouseover", (p) => { if (p.seriesId?.startsWith("ctx:")) state.hovered = p.seriesName; });
    tsChart.on("mouseout", (p) => { if (p.seriesId?.startsWith("ctx:")) state.hovered = null; });
    tsChart.on("globalout", () => { state.hovered = null; });
    tsChart.on("click", (p) => { if (p.seriesId?.startsWith("ctx:") || p.seriesId?.startsWith("f:")) toggleFocus(p.seriesName); });
    tsChart.on("datazoom", onZoom);
    matrixChart.on("click", (p) => { if (p.data?.link) toggleFocus(p.data.link); });

    $("#dbChip").addEventListener("click", openDialog);
    $("#welcomeOpen").addEventListener("click", openDialog);
    $("#pathForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const v = $("#pathInput").value.trim();
      if (v) openDb(v);
    });

    $("#presets").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-preset]");
      if (!b || !state.meta) return;
      setRange(presetRange(b.dataset.preset), b.dataset.preset, true);
    });
    $("#rangeForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const s = parseIso($("#startInput").value), en = parseIso($("#endInput").value);
      if (s == null || en == null) return toast("Enter both a start and an end.", true);
      if (en <= s) return toast("The end must be after the start.", true);
      setRange({ start: s, end: en }, null, true);
    });
    $("#zoomOutBtn").addEventListener("click", () => {
      const prev = state.history.pop();
      if (!prev) return;
      state.range = prev.range;
      state.preset = prev.preset;
      renderRangeUI();
      load();
    });

    $("#ctxToggle").addEventListener("change", (e) => {
      state.showCtx = e.target.checked;
      renderLegend();
      renderChart();
    });
    $("#clearFocusBtn").addEventListener("click", () => {
      state.focus.clear();
      writeHash();
      renderFocusViews();
    });
    $("#linkSearch").addEventListener("input", (e) => { state.search = e.target.value; renderTable(); });

    $("#refreshBtn").addEventListener("click", () => refresh());
    $("#liveToggle").checked = localStorage.getItem("ld.live") === "1";
    $("#liveToggle").addEventListener("change", (e) => setLive(e.target.checked));
    if ($("#liveToggle").checked) setLive(true);  // refresh() is a no-op until a database is open

    $("#themeBtn").addEventListener("click", () => {
      const next = isDark() ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      localStorage.setItem("ld.theme", next);
      applyTheme();
    });
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      if (!document.documentElement.dataset.theme) applyTheme();
    });
  }

  async function init() {
    bind();
    try { state.config = await api("/api/config"); } catch (e) { toast(e.message, true); }
    const hs = readHash();
    const path = hs.db || state.config.default_db;
    if (path) {
      if (!(await openDb(path, hs))) $("#welcome").hidden = false;
    } else {
      $("#welcome").hidden = false;
      openDialog();
    }
  }

  init();
})();
