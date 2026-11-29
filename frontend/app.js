/* Nifty 50 signal dashboard. Talks to the FastAPI backend.
 * API base: ?api=..., else same-origin if /health answers, else http://localhost:8000.
 */
(() => {
  "use strict";

  const FALLBACK_API = "http://localhost:8000";
  const DEFAULT_SECONDS = 150;
  const params = new URLSearchParams(location.search);
  const apiOverride = (params.get("api") || localStorage.getItem("apiBase") || "").replace(/\/$/, "");

  let apiBase = apiOverride; // "" means same-origin; set after resolve
  let refreshSeconds = DEFAULT_SECONDS;
  let nextReloadAt = 0;
  let stocks = [];
  let payload = null;
  let filterColor = "";
  let entryOnly = false;
  let query = "";
  let sortKey = "default";
  let sortDir = 1;
  let filterRs = "";
  let openSymbol = null;
  let tickTimer = null;
  let autoTimer = null;
  let journalEnabled = false;
  let currentView = "signals";
  let journalDay = "all";
  let journalStatus = "all";
  let detailStock = null;

  const $ = (id) => document.getElementById(id);
  const banner = $("banner");
  const wrap = $("table-wrap");

  function showBanner(msg, info) {
    banner.hidden = !msg;
    banner.textContent = msg || "";
    banner.classList.toggle("info", !!info);
  }

  function formatIST(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(d);
    const g = (t) => parts.find((p) => p.type === t)?.value || "";
    return `${g("day")} ${g("month")} ${g("year")}, ${g("hour")}:${g("minute")} IST`;
  }

  function fmtNum(n, d = 2) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    const neg = Number(n) < 0;
    const [int, frac] = Math.abs(Number(n)).toFixed(d).split(".");
    const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    const body = d > 0 ? grouped + "." + frac : grouped;
    return neg ? "-" + body : body;
  }

  function fmtPct(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    const s = `${n >= 0 ? "+" : ""}${Number(n).toFixed(2)}%`;
    return s;
  }

  function biasText(b) {
    if (!b) return "—";
    let t = `${b.bullish} Bullish / ${b.bearish} Bearish / ${b.neutral} Neutral`;
    if (b.na) t += ` / ${b.na} NA`;
    return t;
  }

  function apiUrl(path) {
    const base = apiBase || "";
    return `${base}${path}`;
  }

  async function resolveApiBase() {
    if (apiOverride) {
      apiBase = apiOverride;
      return;
    }
    if (location.protocol === "file:") {
      apiBase = FALLBACK_API;
      return;
    }
    try {
      const r = await fetch("/health", { signal: AbortSignal.timeout(2000) });
      if (r.ok) {
        apiBase = "";
        return;
      }
    } catch (_) { /* same-origin is not the API */ }
    apiBase = FALLBACK_API;
  }

  async function fetchJSON(path, opts) {
    const init = { ...(opts || {}) };
    const headers = { Accept: "application/json", ...(init.headers || {}) };
    if (init.body && typeof init.body === "object" && !(init.body instanceof FormData) && typeof init.body !== "string") {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(init.body);
    }
    const r = await fetch(apiUrl(path), { ...init, headers });
    if (!r.ok) {
      let detail = r.statusText;
      try {
        const j = await r.json();
        detail = j.detail || JSON.stringify(j);
      } catch (_) { /* ignore */ }
      throw new Error(`${r.status} ${detail}`);
    }
    if (r.status === 204) return null;
    const ct = r.headers.get("content-type") || "";
    if (!ct.includes("json")) return null;
    return r.json();
  }

  function unreachableMessage() {
    const target = apiBase || location.origin;
    return (
      `Cannot reach the backend at ${target}.\n` +
      `Start it with:  cd /workspace/nifty-signal-app && .venv/bin/uvicorn app.main:app --port 8000\n` +
      `If this page is open as a file or from another port, the UI already falls back to ${FALLBACK_API}, ` +
      `or pass ?api=http://127.0.0.1:8000`
    );
  }

  async function loadStocks() {
    const health = await fetchJSON("/health");
    if (health.refresh_seconds) refreshSeconds = health.refresh_seconds;
    journalEnabled = !!health.journal_enabled;
    applyJournalVisibility();
    if (currentView === "journal") {
      try { await loadJournal(); } catch (_) { /* journal fetch is independent of the table */ }
    }
    const data = await fetchJSON("/stocks");
    payload = data;
    stocks = data.stocks || [];
    if (data.disclaimer) {
      document.querySelector(".disclaimer").textContent = data.disclaimer;
    }
    const asOf = formatIST(data.as_of);
    const refreshed = formatIST(data.refreshed_at);
    renderSource(data.data_source || health.data_source, data.symbol_errors || {});
    $("meta-line").textContent = `As of ${asOf}  ·  refreshed ${refreshed}  ·  ${(data.data_source && data.data_source.provider) || data.data_mode || "?"} provider`;
    $("api-line").textContent = (apiBase || location.origin) + "/";
    const rule = (data.rule && data.rule.label) || (health.rule && health.rule.label) || "";
    $("rule-line").textContent = rule;
    const ds = data.data_source || {};
    if (health.last_error) {
      showBanner(`Backend last error: ${health.last_error}` + (stocks.length ? "  (showing the previous successful refresh)" : ""), false);
    } else if (ds.source === "mock_fallback") {
      showBanner(`Upstox data unavailable, showing SYNTHETIC mock data. Reason: ${ds.fallback_reason || "unknown"}`, false);
    } else if (ds.source === "upstox" && ds.market_status !== "live") {
      showBanner(ds.label || "Market closed: showing the last session", true);
    } else {
      showBanner("", false);
    }
    renderTable();
    if (openSymbol) {
      // refresh an open panel if that stock is still in the list
      openDetail(openSymbol, false);
    }
  }

  // Data-source badge: never let live and synthetic data look alike.
  function renderSource(ds, errs) {
    const el = $("source-badge");
    if (!ds) { el.hidden = true; return; }
    const st = ds.market_status || "";
    let cls = "mock", text = "MOCK DATA";
    if (ds.source === "mock_fallback") { cls = "fallback"; text = "MOCK FALLBACK"; }
    else if (ds.source === "upstox") {
      cls = st === "live" ? "live" : "closed";
      text = st === "live" ? "UPSTOX LIVE" : st === "last_session" ? `UPSTOX · LAST SESSION ${ds.session_date || ""}` : "UPSTOX · MARKET CLOSED";
    } else if (!ds.source) { cls = "closed"; text = `${(ds.provider || "").toUpperCase()} · NO DATA YET`; }
    const nerr = Object.keys(errs || {}).length;
    el.hidden = false;
    el.className = `src-badge ${cls}`;
    el.textContent = text + (nerr ? `  ·  ${nerr} errored` : "");
    el.title = (ds.label || "") + (nerr ? "\n\nErrored symbols:\n" + Object.entries(errs).map(([k, v]) => `${k}: ${v}`).join("\n") : "");
  }

  function filtered() {
    const q = query.trim().toLowerCase();
    let rows = stocks.slice();
    if (filterColor) rows = rows.filter((s) => s.color === filterColor);
    if (entryOnly) rows = rows.filter((s) => s.entry_possible);
    if (filterRs) rows = rows.filter((s) => s.rs && s.rs.label === filterRs);
    if (q) {
      rows = rows.filter((s) =>
        (s.symbol || "").toLowerCase().includes(q) || (s.sector || "").toLowerCase().includes(q)
      );
    }
    const colorRank = { GREEN: 0, RED: 1, GREY: 2 };
    const val = (s, key) => {
      switch (key) {
        case "symbol": return s.symbol || "";
        case "sector": return s.sector || "";
        case "ltp": return s.ltp ?? -Infinity;
        case "change_pct": return s.change_pct ?? -Infinity;
        case "bias": return (s.bias && s.bias.bullish - s.bias.bearish) || 0;
        case "entry": return s.entry_possible ? 1 : 0;
        case "color": return colorRank[s.color] ?? 9;
        case "rs": return (s.rs && s.rs.rs_pct != null) ? s.rs.rs_pct : -Infinity;
        case "trend": return (s.trend && s.trend.length) ? s.trend.join() : "";
        default: return 0;
      }
    };
    rows.sort((a, b) => {
      if (sortKey === "default") {
        const c = (colorRank[a.color] ?? 9) - (colorRank[b.color] ?? 9);
        if (c) return c;
        if (a.entry_possible !== b.entry_possible) return a.entry_possible ? -1 : 1;
        return (a.symbol || "").localeCompare(b.symbol || "");
      }
      const av = val(a, sortKey), bv = val(b, sortKey);
      const cmp = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return sortDir * cmp;
    });
    return rows;
  }

  function entryBadge(s) {
    if (s.entry_possible) {
      const side = s.entry_side || "";
      const cls = side === "PUT" ? "entry-put" : "entry-call";
      return `<span class="badge ${cls}">Entry ${esc(side)}</span>`;
    }
    return `<span class="badge off">—</span>`;
  }

  const RS_TIP = "Display metric only: today's % change minus Nifty's % change, both vs the previous close. This is not the Relative Strength vs Nifty & sector strategy, which also requires VWAP alignment, a minimum RS, and the sector to agree, and is the one that votes.";

  function rsCell(s) {
    const r = s.rs;
    if (!r || r.rs_pct == null) return `<span class="muted">—</span>`;
    const sign = r.rs_pct >= 0 ? "+" : "";
    const cls = r.label === "Outperforming" ? "Outperforming" : r.label === "Underperforming" ? "Underperforming" : "inline";
    const vs = r.vs || "Nifty";
    const tip = `${r.label || ""} (${sign}${Number(r.rs_pct).toFixed(2)}% vs ${vs}: stock ${fmtPct(r.stock_chg_pct)}, ${vs} ${fmtPct(r.nifty_chg_pct)}). ${RS_TIP}`;
    return `<span class="rs-badge ${cls}" title="${esc(tip)}">${sign}${fmtNum(r.rs_pct)}% vs Nifty</span><span class="rs-sub">${esc(r.label || "")}</span>`;
  }

  function trendDots(s) {
    if (!s.trend || !s.trend.length) return "";
    const tip = `Colour over the last ${s.trend.length} snapshot${s.trend.length === 1 ? "" : "s"} (oldest → newest): ${s.trend.join(" → ")}`;
    return `<span class="trend" title="${esc(tip)}">${s.trend.map((c) => `<i class="${esc(c)}"></i>`).join("")}</span>`;
  }

  function renderTable() {
    const rows = filtered();
    const n = stocks.length;
    const nGreen = stocks.filter((s) => s.color === "GREEN").length;
    const nRed = stocks.filter((s) => s.color === "RED").length;
    const nEntry = stocks.filter((s) => s.entry_possible).length;
    const nOut = stocks.filter((s) => s.rs && s.rs.label === "Outperforming").length;
    const hasRs = stocks.some((s) => s.rs && s.rs.rs_pct != null);
    const hasTrend = stocks.some((s) => s.trend && s.trend.length);
    const rsFilter = $("rs-filter");
    if (rsFilter) rsFilter.hidden = !hasRs;
    $("counts").textContent = n
      ? `${rows.length} shown of ${n}  ·  ${nGreen} green  ·  ${nRed} red  ·  ${nEntry} entry` + (hasRs ? `  ·  ${nOut} outperforming Nifty` : "")
      : "";

    if (!stocks.length) {
      wrap.innerHTML = `<div class="empty">No stocks in the cache yet.</div>`;
      return;
    }
    if (!rows.length) {
      wrap.innerHTML = `<div class="empty">No stocks match the current filters.</div>`;
      return;
    }

    const arrow = (key) => {
      if (sortKey !== key) return "";
      return `<span class="arrow">${sortDir > 0 ? "▲" : "▼"}</span>`;
    };
    const th = (key, label, cls = "") =>
      `<th data-sort="${key}" class="${cls}${sortKey === key ? " sorted" : ""}">${label}${arrow(key)}</th>`;

    const body = rows.map((s) => {
      const up = (s.change_pct || 0) > 0;
      const down = (s.change_pct || 0) < 0;
      const b = s.bias || {};
      return `<tr data-symbol="${esc(s.symbol)}" tabindex="0">
        <td><span class="sym ${esc(s.color)}">${esc(s.symbol)}</span>${hasTrend ? trendDots(s) : ""}</td>
        <td class="sector" title="${esc(s.sector || "")}">${esc(s.sector || "—")}</td>
        <td class="num" title="${s.live && s.live.ltp != null ? `live ${esc(s.live.source || "")}: ${fmtNum(s.live.ltp)} · strategies use the last closed 5m candle` : "close of the last closed 5m candle"}">${fmtNum(s.ltp)}${s.live && s.live.ltp != null && Math.abs(s.live.ltp - s.ltp) > 1e-9 ? `<span class="live-ltp">${fmtNum(s.live.ltp)}</span>` : ""}</td>
        <td class="num chg ${up ? "up" : down ? "down" : ""}">${fmtPct(s.change_pct)}</td>
        ${hasRs ? `<td class="rs">${rsCell(s)}</td>` : ""}
        <td class="bias"><b class="b">${b.bullish ?? 0}</b> Bullish / <b class="r">${b.bearish ?? 0}</b> Bearish / <b class="n">${b.neutral ?? 0}</b> Neutral${b.na ? ` / ${b.na} NA` : ""}</td>
        <td>${entryBadge(s)}</td>
      </tr>`;
    }).join("");

    wrap.innerHTML = `<table>
      <thead><tr>
        ${th("symbol", "Stock")}
        ${th("sector", "Sector")}
        ${th("ltp", "LTP", "num ")}
        ${th("change_pct", "Change", "num ")}
        ${hasRs ? th("rs", "vs Nifty", "num ") : ""}
        ${th("bias", "Bias")}
        ${th("entry", "Entry")}
      </tr></thead>
      <tbody>${body}</tbody>
    </table>`;
  }

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function openDetail(symbol, updateHash = true) {
    openSymbol = symbol;
    $("panel-root").hidden = false;
    $("panel-body").innerHTML = `<div class="loading">Loading ${esc(symbol)}…</div>`;
    $("panel-title").textContent = symbol;
    $("panel-sub").textContent = "";
    $("panel").focus();
    if (updateHash) {
      const url = new URL(location.href);
      url.hash = symbol;
      history.replaceState({ symbol }, "", url);
    }
    try {
      const d = await fetchJSON(`/stocks/${encodeURIComponent(symbol)}`);
      renderDetail(d);
    } catch (err) {
      $("panel-body").innerHTML = `<div class="banner">${esc(err.message || String(err))}</div>`;
    }
  }

  function renderDetail(d) {
    detailStock = d;
    const up = (d.change_pct || 0) > 0;
    const chgCls = up ? "GREEN" : (d.change_pct || 0) < 0 ? "RED" : "";
    $("panel-title").innerHTML = `<span class="sym ${esc(d.color)}">${esc(d.symbol)}</span>`;
    const iv = d.iv_rank == null ? "—" : `${d.iv_rank}${d.iv_rank_is_proxy ? " (proxy)" : ""}`;
    $("panel-sub").textContent = `${d.sector || ""}  ·  Nifty ${d.nifty_state || "—"}  ·  IV Rank ${iv}  ·  ${formatIST(d.as_of)}`;

    const b = d.bias || {};
    const entry = d.entry || {};
    const rs = d.rs;
    const rsKpi = (rs && rs.rs_pct != null)
      ? `<div class="kpi" title="${esc(RS_TIP)}"><span class="k">vs Nifty</span><span class="v rs-kpi ${rs.label === "Outperforming" ? "GREEN" : rs.label === "Underperforming" ? "RED" : ""}">${rs.rs_pct >= 0 ? "+" : ""}${fmtNum(rs.rs_pct)}%</span><span class="rs-sub">${esc(rs.label)} · ${esc(rs.vs || "Nifty")}</span></div>`
      : "";
    const kpis = `
      <div class="kpis${rsKpi ? " with-rs" : ""}">
        <div class="kpi"><span class="k">LTP</span><span class="v">${fmtNum(d.ltp)}</span></div>
        <div class="kpi"><span class="k">Change</span><span class="v ${chgCls}">${fmtPct(d.change_pct)}</span></div>
        ${rsKpi}
        <div class="kpi"><span class="k">Colour</span><span class="v ${esc(d.color)}">${esc(d.color)}</span></div>
        <div class="kpi"><span class="k">Active</span><span class="v">${b.active ?? "—"} / 14</span></div>
      </div>
      <p class="bias">${biasText(b)}${b.label ? `  ·  ${esc(b.label)}` : ""}</p>
    `;

    let entryHtml = `<div class="entry-box ${entry.possible ? "yes" : ""}">`;
    if (entry.possible) {
      entryHtml += `<span class="badge ${entry.side === "PUT" ? "entry-put" : "entry-call"}">Entry possible · ${esc(entry.side || "")}</span>`;
      if (entry.structure) entryHtml += ` <span class="tag">${esc(entry.structure)}</span>`;
    } else {
      entryHtml += `<strong>Entry not possible</strong>`;
    }
    if (entry.fired_triggers && entry.fired_triggers.length) {
      entryHtml += `<p class="reason">Fired triggers: ${entry.fired_triggers.map(esc).join(", ")}</p>`;
    }
    const checks = entry.checks || [];
    if (checks.length) {
      entryHtml += `<ul class="checks">` + checks.map((c) =>
        `<li><span class="mark ${c.passed ? "ok" : "no"}">${c.passed ? "✓" : "✕"}</span><span><strong>${esc(c.name)}</strong> — ${esc(c.detail)}</span></li>`
      ).join("") + `</ul>`;
    } else if (entry.blocked_by && entry.blocked_by.length) {
      entryHtml += `<ul class="checks">` + entry.blocked_by.map((x) =>
        `<li><span class="mark no">✕</span><span>${esc(x)}</span></li>`
      ).join("") + `</ul>`;
    }
    const c = entry.contract;
    if (c) {
      entryHtml += `<div class="contract">
        <div>${esc(c.side)} · ${esc(c.structure)}</div>
        <div>Expiry ${esc(c.expiry)}  ·  DTE ${esc(c.dte)}</div>
        <div>Buy ${fmtNum(c.buy_strike, 0)}${c.sell_strike != null ? ` / sell ${fmtNum(c.sell_strike, 0)}` : ""}  ·  premium ${fmtNum(c.premium)}  ·  spread ${fmtNum(c.spread_pct)}%</div>
        <div>OI ${esc(c.oi)}  ·  volume ${esc(c.volume)}</div>
      </div>`;
    }
    entryHtml += `</div>`;

    const strats = (d.strategies || []).map((s) => `
      <div class="strat">
        <div class="strat-top">
          <span class="pill ${esc(s.state)}">${esc(s.state)}</span>
          <span class="strat-name">${esc(s.name)}</span>
          <span class="tag">${esc(s.layer)}</span>
          ${s.trigger ? `<span class="tag">trigger ${esc(s.trigger)}${s.trigger_bars_ago != null ? ` · ${s.trigger_bars_ago} bar${s.trigger_bars_ago === 1 ? "" : "s"} ago` : ""}</span>` : ""}
        </div>
        <p class="reason">${esc(s.reason)}</p>
      </div>
    `).join("");

    const notes = (d.data_notes || []).length
      ? `<div class="block"><h3>Data notes</h3><ul class="checks">${d.data_notes.map((n) => `<li><span class="mark">i</span><span>${esc(n)}</span></li>`).join("")}</ul></div>`
      : "";
    const lv = d.live && d.live.ltp != null
      ? `<p class="reason">Live ${esc(d.live.source || "")}: ${fmtNum(d.live.ltp)}${d.live.cp != null ? ` · prev close ${fmtNum(d.live.cp)}` : ""} (display only)</p>`
      : "";
    $("panel-body").innerHTML = `
      ${kpis}${lv}
      <div class="block"><h3>Entry Possible</h3>${entryHtml}</div>
      ${logFormHtml(d)}
      <div class="block"><h3>Strategies (${(d.strategies || []).length})</h3>${strats || "<p class='muted'>None</p>"}</div>
      ${historyBlock(d.history || [])}
      ${notes}
    `;
  }

  function histTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(d);
  }

  function historyBlock(rows) {
    if (!rows.length) return "";
    const body = rows.map((h, i) => {
      const names = h.names || {};
      const list = (ids, cls, label) => ids && ids.length
        ? `<div class="side ${cls}">${label}</div><ul>${ids.map((id) => `<li>${esc(names[id] || id)}</li>`).join("")}</ul>`
        : `<div class="side ${cls}">${label}</div><p class="muted">None</p>`;
      const entry = h.entry
        ? `<span class="badge ${h.entry.startsWith("PUT") ? "entry-put" : "entry-call"}">${esc(h.entry)}</span>`
        : `<span class="badge off">—</span>`;
      const bar = histTime(h.as_of || h.ts);
      const rec = histTime(h.ts);
      const when = (h.as_of && h.ts && bar !== rec)
        ? `${esc(bar)}<span class="rs-sub">recorded ${esc(rec)}</span>`
        : esc(bar);
      return `<tr class="hist-row" data-i="${i}" title="Click to show which strategies were Bullish / Bearish">
          <td>${when}</td>
          <td class="bias"><b class="b">${h.bullish_count ?? 0}</b> / <b class="r">${h.bearish_count ?? 0}</b> / <b class="n">${h.neutral_count ?? 0}</b>${h.na_count ? ` / ${h.na_count} NA` : ""}</td>
          <td><span class="sym ${esc(h.color)}">${esc(h.color)}</span></td>
          <td>${entry}</td>
          <td class="note">${esc(h.note || "")}</td>
        </tr>
        <tr class="hist-exp" hidden>
          <td colspan="5">${list(h.bullish, "b", "Bullish")}${list(h.bearish, "r", "Bearish")}</td>
        </tr>`;
    }).join("");
    return `<div class="block" id="history-block">
      <h3>Signal history (${rows.length})</h3>
      <p class="hist-hint">Newest first. Click a row to see which strategies were Bullish or Bearish. Same-bar refreshes update the timestamp instead of adding a row.</p>
      <table class="hist"><thead><tr>
        <th>Bar close (IST)</th><th>Bias (bull / bear / neu)</th><th>Colour</th><th>Entry</th><th>Note</th>
      </tr></thead><tbody>${body}</tbody></table>
    </div>`;
  }

  function closePanel() {
    openSymbol = null;
    detailStock = null;
    $("panel-root").hidden = true;
    if (currentView === "journal") {
      if (location.hash.toLowerCase() !== "#journal") {
        const url = new URL(location.href);
        url.hash = "journal";
        history.replaceState(null, "", url);
      }
      return;
    }
    if (location.hash) {
      const url = new URL(location.href);
      url.hash = "";
      history.replaceState({}, "", url);
    }
  }

  function armTimers() {
    nextReloadAt = Date.now() + refreshSeconds * 1000;
    if (autoTimer) clearInterval(autoTimer);
    autoTimer = setInterval(() => { loadStocks().catch(onError); armTimers(); }, refreshSeconds * 1000);
  }

  function tick() {
    const s = Math.max(0, Math.ceil((nextReloadAt - Date.now()) / 1000));
    const m = Math.floor(s / 60);
    const r = String(s % 60).padStart(2, "0");
    $("countdown").textContent = `Next auto-refresh in ${m}:${r}`;
  }

  function onError(err) {
    const msg = (err && err.message) || String(err);
    const net = /Failed to fetch|NetworkError|Load failed|fetch/.test(msg) || msg === "Failed to fetch";
    showBanner(net ? unreachableMessage() : `Request failed: ${msg}`);
    if (!stocks.length) {
      wrap.innerHTML = `<div class="empty">Waiting for the backend.</div>`;
      $("meta-line").textContent = "Backend unreachable";
    }
  }

  async function manualRefresh() {
    const btn = $("btn-refresh");
    btn.disabled = true;
    btn.textContent = "Refreshing…";
    showBanner("POST /refresh is running (about 5 seconds in mock mode)…", true);
    try {
      await fetchJSON("/refresh", { method: "POST" });
      await loadStocks();
      armTimers();
      tick();
    } catch (err) {
      onError(err);
    } finally {
      btn.disabled = false;
      btn.textContent = "Refresh";
    }
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("theme", theme);
    $("btn-theme").textContent = theme === "dark" ? "☀" : "☾";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === "dark" ? "#0c1016" : "#f3f5f8";
  }


  function suggestedDirection(d) {
    if (d.entry_possible && d.entry_side) {
      return { dir: d.entry_side, reason: `Prefills from Entry Possible (${d.entry_side}).` };
    }
    const b = d.bias || {};
    const bull = b.bullish || 0;
    const bear = b.bearish || 0;
    if (bull > bear) {
      return { dir: "CALL", reason: `No Entry Possible; prefilled from bias majority (${bull} bullish vs ${bear} bearish).` };
    }
    if (bear > bull) {
      return { dir: "PUT", reason: `No Entry Possible; prefilled from bias majority (${bear} bearish vs ${bull} bullish).` };
    }
    return { dir: "CALL", reason: "No Entry Possible and no decisive bias — pick a direction." };
  }

  function logFormHtml(d) {
    if (!journalEnabled) return "";
    const sug = suggestedDirection(d);
    const prem = d.entry && d.entry.contract && d.entry.contract.premium != null ? d.entry.contract.premium : "";
    return `<div class="block" id="journal-log-block">
      <button type="button" class="btn primary" id="btn-log-trade">Log Paper Trade</button>
      <form id="log-trade-form" class="log-form" hidden>
        <p class="hist-hint">Paper only — no real order is placed. Bias, colour, RS and entry status are taken from the current snapshot.</p>
        <label>Direction
          <select id="log-direction">
            <option value="CALL"${sug.dir === "CALL" ? " selected" : ""}>CALL</option>
            <option value="PUT"${sug.dir === "PUT" ? " selected" : ""}>PUT</option>
          </select>
        </label>
        <p class="muted" id="log-prefill-hint">${esc(sug.reason)}</p>
        <label>Note <input id="log-note" type="text" maxlength="240" placeholder="optional short note" autocomplete="off"></label>
        <label>Current premium <input id="log-premium" type="number" step="0.05" min="0" placeholder="optional"${prem === "" ? "" : ` value="${esc(String(prem))}"`}></label>
        <div class="form-actions">
          <button type="submit" class="btn primary">Save to journal</button>
          <button type="button" class="btn" id="btn-log-cancel">Cancel</button>
        </div>
        <p class="reason" id="log-msg" hidden></p>
      </form>
    </div>`;
  }

  function applyJournalVisibility() {
    const tabs = $("view-tabs");
    if (tabs) tabs.hidden = !journalEnabled;
    if (!journalEnabled && currentView === "journal") setView("signals", true);
  }

  function setView(name, updateHash) {
    currentView = name === "journal" ? "journal" : "signals";
    $("signals-view").hidden = currentView !== "signals";
    $("journal-view").hidden = currentView !== "journal";
    document.querySelectorAll("#view-tabs .tab").forEach((t) => t.classList.toggle("on", t.dataset.view === currentView));
    if (currentView === "journal") {
      if (updateHash !== false) {
        const url = new URL(location.href);
        url.hash = "journal";
        history.replaceState(null, "", url);
      }
      loadJournal().catch((err) => {
        $("journal-wrap").innerHTML = `<div class="empty">${esc(err.message || String(err))}</div>`;
      });
    } else if (updateHash !== false && (location.hash || "").toLowerCase() === "#journal") {
      const url = new URL(location.href);
      url.hash = "";
      history.replaceState(null, "", url);
    }
  }

  function fmtWinRate(st) {
    if (st == null || st.win_rate == null) return "—";
    return `${(Number(st.win_rate) * 100).toFixed(0)}%`;
  }

  function localInputToIST(value) {
    if (!value) return null;
    return value.length === 16 ? `${value}:00+05:30` : `${value}+05:30`;
  }

  async function loadJournal() {
    if (!journalEnabled) return;
    const data = await fetchJSON(`/journal?day=${encodeURIComponent(journalDay)}&status=${encodeURIComponent(journalStatus)}`);
    renderJournal(data);
  }

  function renderJournal(data) {
    const st = data.stats || {};
    $("journal-stats").innerHTML = [
      ["Total", st.total ?? 0],
      ["Open", st.open ?? 0],
      ["Closed", st.closed ?? 0],
      ["Wins", st.wins ?? 0],
      ["Losses", st.losses ?? 0],
      ["Scratch", st.scratches ?? 0],
      ["Win rate", fmtWinRate(st)],
    ].map(([k, v]) => `<div class="j-stat"><span class="k">${esc(k)}</span><span class="v">${v}</span></div>`).join("");
    const trades = data.trades || [];
    $("journal-counts").textContent = `${trades.length} shown`;
    if (!trades.length) {
      $("journal-wrap").innerHTML = `<div class="empty">No paper trades yet. Open a stock and click Log Paper Trade.</div>`;
      return;
    }
    $("journal-wrap").innerHTML = `<table>
      <thead><tr>
        <th>Time</th><th>Stock</th><th>Direction</th><th>Bias</th><th>RS</th>
        <th>Status</th><th>Result</th><th>Notes</th><th>Premium</th><th></th>
      </tr></thead>
      <tbody>${trades.map(journalRow).join("")}</tbody>
    </table>`;
  }

  function journalRow(t) {
    const rs = t.rs_pct == null ? "—"
      : `${t.rs_pct >= 0 ? "+" : ""}${Number(t.rs_pct).toFixed(2)}%${t.rs_label ? ` ${t.rs_label}` : ""}`;
    const notes = [t.note, t.close_note].filter(Boolean).join(" · ");
    const prem = t.premium == null ? "—" : fmtNum(t.premium);
    const dirCls = t.direction === "PUT" ? "entry-put" : "entry-call";
    const actions = t.status === "Open"
      ? `<button type="button" class="btn" data-jclose="${esc(t.id)}">Close</button>`
      : "";
    const extra = (t.pnl != null || t.exit_ts || t.exit_premium != null)
      ? `<div class="rs-sub">${t.exit_ts ? "Exit " + formatIST(t.exit_ts) : ""}${t.pnl != null ? " · P&amp;L " + fmtNum(t.pnl) : ""}${t.exit_premium != null ? " · exit prem " + fmtNum(t.exit_premium) : ""}</div>`
      : "";
    return `<tr data-jid="${esc(t.id)}">
      <td>${esc(formatIST(t.ts))}</td>
      <td><button type="button" class="btn" data-jsym="${esc(t.symbol)}">${esc(t.symbol)}</button></td>
      <td><span class="badge ${dirCls}">${esc(t.direction)}</span></td>
      <td>${esc(t.bias_summary || "")}<div class="rs-sub">${esc(t.color || "")}${t.entry_possible ? " · entry " + esc(t.entry_side || "") + (t.entry_type ? " " + esc(t.entry_type) : "") : ""}</div></td>
      <td>${esc(rs)}</td>
      <td><span class="badge ${esc(t.status)}">${esc(t.status)}</span></td>
      <td>${t.result ? `<span class="badge ${esc(t.result)}">${esc(t.result)}</span>` : "—"}${extra}</td>
      <td class="note-cell">${esc(notes)}</td>
      <td>${prem}</td>
      <td class="j-actions">${actions}<button type="button" class="btn" data-jdel="${esc(t.id)}">Delete</button></td>
    </tr>
    ${t.status === "Open" ? closeFormHtml(t) : ""}`;
  }

  function closeFormHtml(t) {
    return `<tr class="close-row" data-jform="${esc(t.id)}" hidden>
      <td colspan="10">
        <form class="close-form" data-jid="${esc(t.id)}">
          <label>Result
            <select name="result" required>
              <option value="">Choose…</option>
              <option>Win</option>
              <option>Loss</option>
              <option>Scratch</option>
            </select>
          </label>
          <label>Final note <input name="close_note" type="text" maxlength="240" placeholder="optional"></label>
          <label>Exit time (IST) <input name="exit_ts" type="datetime-local"></label>
          <label>Rough P&amp;L <input name="pnl" type="number" step="0.05" placeholder="optional"></label>
          <label>Exit premium <input name="exit_premium" type="number" step="0.05" min="0" placeholder="optional"></label>
          <div class="form-actions">
            <button type="submit" class="btn primary">Close trade</button>
            <button type="button" class="btn" data-jcancel="${esc(t.id)}">Cancel</button>
          </div>
        </form>
      </td>
    </tr>`;
  }

  async function savePaperTrade() {
    const msg = $("log-msg");
    const direction = $("log-direction").value;
    const note = ($("log-note").value || "").trim();
    const premRaw = $("log-premium").value;
    const body = { symbol: openSymbol, direction, note };
    if (premRaw !== "" && !Number.isNaN(Number(premRaw))) body.premium = Number(premRaw);
    try {
      await fetchJSON("/journal", { method: "POST", body });
      if (msg) {
        msg.hidden = false;
        msg.className = "reason log-ok";
        msg.textContent = "Saved to journal (paper only).";
      }
    } catch (err) {
      if (msg) {
        msg.hidden = false;
        msg.className = "reason log-err";
        msg.textContent = err.message || String(err);
      }
    }
  }

  function bind() {
    $("search").addEventListener("input", (e) => { query = e.target.value; renderTable(); });
    $("entry-only").addEventListener("change", (e) => { entryOnly = e.target.checked; renderTable(); });
    document.querySelectorAll(".seg-btn[data-color]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-color]").forEach((b) => b.classList.toggle("on", b === btn));
        filterColor = btn.dataset.color || "";
        renderTable();
      });
    });
    document.querySelectorAll(".seg-btn[data-rs]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-rs]").forEach((b) => b.classList.toggle("on", b === btn));
        filterRs = btn.dataset.rs || "";
        renderTable();
      });
    });
    $("view-tabs").addEventListener("click", (e) => {
      const tab = e.target.closest(".tab[data-view]");
      if (tab) setView(tab.dataset.view);
    });
    document.querySelectorAll(".seg-btn[data-jday]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-jday]").forEach((b) => b.classList.toggle("on", b === btn));
        journalDay = btn.dataset.jday || "all";
        loadJournal().catch(() => {});
      });
    });
    document.querySelectorAll(".seg-btn[data-jstatus]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-jstatus]").forEach((b) => b.classList.toggle("on", b === btn));
        journalStatus = btn.dataset.jstatus || "all";
        loadJournal().catch(() => {});
      });
    });
    $("journal-wrap").addEventListener("click", (e) => {
      const sym = e.target.closest("[data-jsym]");
      if (sym) { openDetail(sym.dataset.jsym); return; }
      const closeBtn = e.target.closest("[data-jclose]");
      if (closeBtn) {
        const row = $("journal-wrap").querySelector(`[data-jform="${closeBtn.dataset.jclose}"]`);
        if (row) row.hidden = !row.hidden;
        return;
      }
      const cancel = e.target.closest("[data-jcancel]");
      if (cancel) {
        const row = $("journal-wrap").querySelector(`[data-jform="${cancel.dataset.jcancel}"]`);
        if (row) row.hidden = true;
        return;
      }
      const del = e.target.closest("[data-jdel]");
      if (del) {
        if (!confirm("Delete this paper trade? This cannot be undone.")) return;
        fetchJSON(`/journal/${del.dataset.jdel}`, { method: "DELETE" })
          .then(() => loadJournal())
          .catch((err) => { showBanner(err.message || String(err)); });
      }
    });
    $("journal-wrap").addEventListener("submit", async (e) => {
      const form = e.target.closest("form.close-form");
      if (!form) return;
      e.preventDefault();
      const fd = new FormData(form);
      const result = fd.get("result");
      if (!result) return;
      const body = { result, close_note: (fd.get("close_note") || "").toString() };
      const exit = fd.get("exit_ts");
      if (exit) body.exit_ts = localInputToIST(exit);
      const pnl = fd.get("pnl");
      if (pnl !== "" && pnl != null) body.pnl = Number(pnl);
      const ep = fd.get("exit_premium");
      if (ep !== "" && ep != null) body.exit_premium = Number(ep);
      try {
        await fetchJSON(`/journal/${form.dataset.jid}`, { method: "PATCH", body });
        await loadJournal();
      } catch (err) {
        showBanner(err.message || String(err));
      }
    });
    $("panel-body").addEventListener("submit", (e) => {
      if (e.target.id !== "log-trade-form") return;
      e.preventDefault();
      savePaperTrade();
    });
    $("panel-body").addEventListener("click", (e) => {
      if (e.target.closest("#btn-log-trade")) {
        const form = $("log-trade-form");
        if (form) form.hidden = false;
        const btn = $("btn-log-trade");
        if (btn) btn.hidden = true;
        return;
      }
      if (e.target.closest("#btn-log-cancel")) {
        const form = $("log-trade-form");
        if (form) form.hidden = true;
        const btn = $("btn-log-trade");
        if (btn) btn.hidden = false;
        return;
      }
      const row = e.target.closest(".hist-row");
      if (!row) return;
      const exp = row.nextElementSibling;
      if (!exp || !exp.classList.contains("hist-exp")) return;
      const wasOpen = !exp.hidden;
      $("panel-body").querySelectorAll(".hist-exp").forEach((x) => { x.hidden = true; });
      $("panel-body").querySelectorAll(".hist-row").forEach((x) => x.classList.remove("open"));
      if (!wasOpen) { exp.hidden = false; row.classList.add("open"); }
    });
    wrap.addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-symbol]");
      if (tr) openDetail(tr.dataset.symbol);
    });
    wrap.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        const tr = e.target.closest("tr[data-symbol]");
        if (tr) { e.preventDefault(); openDetail(tr.dataset.symbol); }
      }
    });
    wrap.addEventListener("click", (e) => {
      const th = e.target.closest("th[data-sort]");
      if (!th) return;
      const key = th.dataset.sort;
      if (sortKey === key) sortDir = -sortDir;
      else { sortKey = key; sortDir = key === "symbol" || key === "sector" ? 1 : -1; }
      renderTable();
    }, true);
    $("btn-refresh").addEventListener("click", manualRefresh);
    $("btn-close").addEventListener("click", closePanel);
    $("backdrop").addEventListener("click", closePanel);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("panel-root").hidden) closePanel();
    });
    $("btn-theme").addEventListener("click", () => {
      applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    });
  }

  async function init() {
    const savedTheme = localStorage.getItem("theme");
    applyTheme(savedTheme === "light" ? "light" : "dark");
    bind();
    await resolveApiBase();
    $("api-line").textContent = (apiBase || location.origin) + "/";
    try {
      await loadStocks();
    } catch (err) {
      onError(err);
    }
    armTimers();
    tick();
    if (tickTimer) clearInterval(tickTimer);
    tickTimer = setInterval(tick, 1000);

    const fromQuery = params.get("symbol");
    const fromHash = decodeURIComponent((location.hash || "").replace(/^#/, ""));
    const start = fromQuery || fromHash;
    const wantJournal = (params.get("view") || "").toLowerCase() === "journal" || (fromHash || "").toLowerCase() === "journal";
    if (wantJournal && journalEnabled) setView("journal", false);
    else if (start && start.toLowerCase() !== "journal") openDetail(start.toUpperCase(), false);
  }

  init();
})();
