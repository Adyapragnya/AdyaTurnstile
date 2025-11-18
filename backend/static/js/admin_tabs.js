/* static/js/admin_dash.js
   Live / Offline analytics + notifications + verified table + person modal
*/
(() => {
  "use strict";

  // ───────────── Utils ─────────────
  const $id = (id) => document.getElementById(id);
  const qs = (sel, root = document) => root.querySelector(sel);
  const number = (n) => (n ?? 0).toLocaleString();
  const safeFixed = (x, d = 2) => (isFinite(+x) ? (+x).toFixed(d) : "0.00");
  const todayISO = () => new Date().toISOString().slice(0, 10);
  const now = () => Date.now();
  const fmtTs = (s) => (s ? new Date(s).toLocaleString() : "-");
  function debounce(fn, ms = 300) {
    let t;
    return (...a) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...a), ms);
    };
  }

  // ───────────── Loader ─────────────
  let _pendingLoads = 0;
  function showPageLoader(text = "Loading…") {
    const pl = $id("pageLoader");
    if (!pl) return;
    _pendingLoads++;
    pl.classList.add("show");
    const t = pl.querySelector(".loader-text");
    if (t) t.textContent = text;
  }
  function hidePageLoader() {
    const pl = $id("pageLoader");
    if (!pl) return;
    _pendingLoads = Math.max(0, _pendingLoads - 1);
    if (_pendingLoads === 0) pl.classList.remove("show");
  }

  // ───────────── Fetch helper (ETag + timeout) ─────────────
  function toParams(obj) {
    const p = new URLSearchParams();
    Object.entries(obj || {}).forEach(([k, v]) => {
      if (v === undefined || v === null || v === "") return;
      p.set(k, v);
    });
    return p.toString();
  }

  async function getJSONE(
    url,
    { method = "GET", headers = {}, body, timeoutMs = 15000 } = {},
    etag = ""
  ) {
    const ctrl = new AbortController();
    const h = {
      Accept: "application/json",
      ...(etag ? { "If-None-Match": etag } : {}),
      ...headers,
    };
    const to = setTimeout(() => ctrl.abort("timeout"), timeoutMs);
    try {
      const r = await fetch(url, {
        method,
        headers: h,
        body,
        credentials: "same-origin",
        cache: "no-store",
        signal: ctrl.signal,
      });
      const resEtag = r.headers.get("ETag") || "";
      if (r.status === 304)
        return { ok: true, status: 304, data: null, etag: resEtag, notModified: true };
      let data = null;
      try {
        data = await r.json();
      } catch {
        /* ignore */
      }
      return {
        ok: r.ok,
        status: r.status,
        data,
        etag: resEtag,
        notModified: false,
      };
    } finally {
      clearTimeout(to);
    }
  }

  async function getAnalytics(path, params, etag = "") {
    const q = params ? `?${toParams(params)}` : "";
    let res = await getJSONE(`/api${path}${q}`, {}, etag);
    if (!res.ok && res.status === 403) {
      res = await getJSONE(`/api/operator${path}${q}`, {}, etag);
    }
    return res;
  }

  // ───────────── Global state ─────────────
  let hourlyChart = null;
  const INTERVAL_VISIBLE = 15000;
  const INTERVAL_HIDDEN = 45000;
  let analyticsTimer = 0;
  let verifiedTimer = 0;
  let etagAnalytics = "";
  let etagVerified = "";
  let cursorVerified = "";
  let analyticsMode = "live"; // "live" | "offline"

  let userBusyUntil = 0;
  const userIsInteracting = () => now() < userBusyUntil;
  const markInteracting = (ms = 1500) => {
    userBusyUntil = now() + ms;
  };

  // ───────────── Header widgets (notifications) ─────────────
  async function loadHeaderSummary() {
    // set date label immediately
    $id("superDashDate")?.replaceChildren(document.createTextNode(todayISO()));

    const [sum, nonver, logins] = await Promise.allSettled([
      getJSONE("/api/notifications/summary"),
      getJSONE("/api/alerts/nonverified_recent?limit=12"),
      getJSONE("/api/operators/logins_recent?limit=12"),
    ]);

    const s = sum.value;
    if (s?.ok && (s.value?.data || s.data)) {
      const d = s.value?.data || s.data;
      const c = (d.nonverified_last2h ?? 0) + (d.logins_last2h ?? 0);
      $id("bellCount")?.replaceChildren(document.createTextNode(number(c)));
    }

    const nonverList = $id("nonverList");
    if (nonverList) {
      const r = nonver.value;
      if (r?.ok && Array.isArray(r.data?.data)) {
        nonverList.innerHTML =
          r.data.data
            .map(
              (v) => `
          <div class="item" style="display:flex;gap:8px;align-items:center;margin:4px 0">
            <div style="width:8px;height:8px;border-radius:999px;background:#e55"></div>
            <div class="small">${(v.reason || "Not verified")} • ${v.device_name || ""
                } • ${v.timestamp || ""}</div>
          </div>`
            )
            .join("") || `<div class="muted small">No recent non-verified</div>`;
      } else {
        nonverList.innerHTML = `<div class="muted small">Failed to load</div>`;
      }
    }

    const loginList = $id("loginList");
    if (loginList) {
      const r = logins.value;
      if (r?.ok && Array.isArray(r.data?.data)) {
        loginList.innerHTML =
          r.data.data
            .map(
              (u) =>
                `<div class="item small" style="margin:4px 0">${u.username ||
                ""} • ${u.role || ""} • ${u.timestamp || ""}</div>`
            )
            .join("") || `<div class="muted small">No recent logins</div>`;
      } else {
        loginList.innerHTML = `<div class="muted small">Failed to load</div>`;
      }
    }
  }

  // ───────────── Analytics: KPIs + hourly chart ─────────────
  function setText(id, v) {
    const el = $id(id);
    if (el) el.textContent = v ?? "";
  }

  function ensureCtx(canvasId) {
    const c = $id(canvasId);
    return !c || !c.getContext ? null : c.getContext("2d");
  }

  function renderKpis(sum, dateStr) {
    setText("kpiTurnstiles", number(sum.total_turnstiles));
    setText("kpiConnected", number(sum.devices_connected));
    setText("kpiEntry", number(sum.entry_total));
    setText("kpiExit", number(sum.exit_total));
    setText("kpiAvgEntry", safeFixed(sum.avg_entry_per_hour, 2));
    setText("kpiAvgExit", safeFixed(sum.avg_exit_per_hour, 2));
    setText("superDashDate", dateStr || todayISO());
  }

  function drawHourly(labels = [], entries = [], exits = []) {
    if (typeof window.Chart !== "function") return;
    const ctx = ensureCtx("chartHourly");
    if (!ctx) return;

    const data = {
      labels,
      datasets: [
        { label: "Entries", data: entries },
        { label: "Exits", data: exits },
      ],
    };

    if (hourlyChart) {
      hourlyChart.data = data;
      hourlyChart.update();
      return;
    }

    hourlyChart = new Chart(ctx, {
      type: "line",
      data,
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: true, position: "bottom" },
        },
        scales: {
          y: { beginAtZero: true, ticks: { precision: 0 } },
        },
      },
    });
  }

  async function fetchTodayAnalytics(etag = "") {
    return await getAnalytics("/analytics/today", null, etag);
  }

  async function fetchRangeAnalytics(from, to) {
    const res = await getAnalytics("/analytics/range", { from, to });
    if (!res.ok || res.data?.ok === false) {
      throw new Error(res.data?.error || `HTTP ${res.status}`);
    }
    return res.data;
  }

  async function loadEntryExit(showLoader = true) {
    const wrap = qs(".card-body");
    const modeSel = $id("dashMode");
    if (modeSel) {
      analyticsMode = (modeSel.value || "live").toLowerCase();
    }

    if (showLoader) showPageLoader("Loading analytics…");

    try {
      if (analyticsMode === "offline") {
        const from = $id("fromDate")?.value;
        const to = $id("toDate")?.value || from;
        if (!from) throw new Error("Pick a 'From' date.");

        const js = await fetchRangeAnalytics(from, to);
        const s = js.summary || {};
        renderKpis(
          {
            total_turnstiles: s.total_turnstiles || 0,
            devices_connected: s.devices_connected || 0,
            entry_total: s.entry_total || 0,
            exit_total: s.exit_total || 0,
            avg_entry_per_hour: s.entry_total ? s.entry_total / 24.0 : 0,
            avg_exit_per_hour: s.exit_total ? s.exit_total / 24.0 : 0,
          },
          (js.range && js.range.from && js.range.to
            ? `${js.range.from} → ${js.range.to}`
            : from) + " • Offline"
        );
        const H = js.series || { labels: [], entries: [], exits: [] };
        drawHourly(H.labels || [], H.entries || [], H.exits || []);
        return;
      }

      // live mode
      const r = await fetchTodayAnalytics(etagAnalytics);
      if (r.notModified) return;
      if (!r.ok || r.data?.ok === false) {
        throw new Error(r.data?.error || `HTTP ${r.status}`);
      }
      etagAnalytics = r.etag || etagAnalytics;
      const js = r.data;
      renderKpis(js.summary || {}, (js.date || todayISO()) + " • Live");
      const H = js.hourly || { labels: [], entries: [], exits: [] };
      drawHourly(H.labels || [], H.entries || [], H.exits || []);
    } catch (e) {
      console.error(e);
      if (wrap && !wrap.querySelector(".muted.small")) {
        const alertBox = document.createElement("div");
        alertBox.className = "muted small";
        alertBox.textContent = `Failed to load analytics: ${e.message || e}`;
        wrap.prepend(alertBox);
      }
    } finally {
      if (showLoader) hidePageLoader();
    }
  }

  function clearAnalyticsTimer() {
    if (analyticsTimer) {
      clearTimeout(analyticsTimer);
      analyticsTimer = 0;
    }
  }

  function scheduleAnalytics() {
    clearAnalyticsTimer();
    if (analyticsMode !== "live") return;
    const ms = document.hidden ? INTERVAL_HIDDEN : INTERVAL_VISIBLE;
    analyticsTimer = setTimeout(() => {
      loadEntryExit(false).finally(() => {
        scheduleAnalytics();
      });
    }, ms);
  }

  // ───────────── Verified table + modal ─────────────
  const verifiedState = { rows: [], groups: [], lastSearch: "" };
  const PLACEHOLDER_AVATAR =
    "data:image/svg+xml;utf8," +
    encodeURIComponent(
      `<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96">
        <defs>
          <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#2a2d33"/>
            <stop offset="1" stop-color="#1d2025"/>
          </linearGradient>
        </defs>
        <rect rx="14" ry="14" width="96" height="96" fill="url(#g)"/>
        <circle cx="48" cy="40" r="18" fill="#3b3f46"/>
        <rect x="18" y="62" width="60" height="22" rx="11" fill="#33373d"/>
      </svg>`
    );

  const bestPhoto = (obj) =>
    obj?.photo ||
    obj?.snapshot ||
    obj?.front ||
    obj?.captured_urls?.front ||
    obj?.captured_urls?.right ||
    obj?.captured_urls?.left ||
    "";

  function groupVerified(rows) {
    const map = new Map();
    for (const v of rows) {
      const key = v.person_id || `name::${(v.name || "").trim().toLowerCase()}`;
      const g =
        map.get(key) || {
          key,
          person_id: v.person_id || "",
          name: v.name || "Person",
          company: v.company || "",
          contact: v.contact || "",
          email: v.email || "",
          photo: bestPhoto(v) || "",
          latest_ts: v.timestamp || "",
          count: 0,
          rows: [],
        };
      g.rows.push(v);
      g.count++;
      if (!g.latest_ts || String(v.timestamp) > String(g.latest_ts)) {
        g.latest_ts = v.timestamp;
      }
      if (!g.photo && bestPhoto(v)) g.photo = bestPhoto(v);
      map.set(key, g);
    }
    const groups = [...map.values()];
    groups.sort((a, b) =>
      String(b.latest_ts).localeCompare(String(a.latest_ts))
    );
    return groups;
  }

  function groupRowHTML(g) {
    const imgSrc = g.photo || PLACEHOLDER_AVATAR;
    const action = `<button class="btn-sm see-timeline" data-view="${g.person_id ||
      ""}" ${g.person_id ? "" : "disabled"}>See Timeline</button>`;
    return `
      <tr class="group-row" data-group="${g.key}">
        <td>
          <button class="toggle-btn" data-toggle="${g.key}" aria-expanded="false">▸</button>
        </td>
        <td>
          <img src="${imgSrc}" class="avatar" alt="snapshot" loading="lazy"
               onerror="this.onerror=null;this.src='${PLACEHOLDER_AVATAR}'">
        </td>
        <td>${g.name || ""}</td>
        <td>${g.company || ""}</td>
        <td>${g.contact || ""}</td>
        <td>${g.email || ""}</td>
        <td>${fmtTs(g.latest_ts) || ""}</td>
        <td>${action}</td>
      </tr>`;
  }

  function expanderRowHTML(g) {
    const pid = g.person_id || "";
    const imgSrc = g.photo || PLACEHOLDER_AVATAR;
    const card = `
      <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;">
        <div style="--s:84px;width:var(--s);height:var(--s);border-radius:14px;padding:2px;
                    background: conic-gradient(from 180deg at 50% 50%, #7a5cff, #42b8ff, #7a5cff);
                    box-shadow:0 10px 24px rgba(0,0,0,.35);transform:translateZ(0);">
          <img src="${imgSrc}" alt="photo"
               style="width:100%;height:100%;border-radius:12px;object-fit:cover;display:block;background:#232326"
               onerror="this.onerror=null;this.src='${PLACEHOLDER_AVATAR}'" loading="lazy">
        </div>
        <div style="min-width:240px">
          <div style="font-weight:800;font-size:18px;margin-bottom:2px">${g.name ||
      "Person"}</div>
          <div class="small" style="opacity:.9">
            ${[g.company, g.email, g.contact].filter(Boolean).join(" • ")}
          </div>
          <div class="small" style="opacity:.75;margin-top:4px">
            Last verified • ${fmtTs(g.latest_ts) || "-"}
          </div>
          <div style="margin-top:8px;display:flex;gap:8px">
            <button class="btn-sm see-timeline" data-view="${pid}" ${pid
        ? ""
        : "disabled"}>See Timeline</button>
            <button class="btn-sm exp-close" data-close="${g.key}">Close</button>
          </div>
        </div>
      </div>`;
    return `
      <tr class="child-row" data-child="${g.key}">
        <td colspan="8" style="padding:0;border-bottom:none;">
          <div class="expander" data-expander="${g.key}"
               style="overflow:hidden;max-height:0;transition:max-height 240ms ease;padding:0 12px;">
            <div style="padding:10px 0;border-top:1px dashed rgba(255,255,255,.12);">
              ${card}
            </div>
          </div>
        </td>
      </tr>`;
  }

  function renderVerified(groups) {
    const tb = $id("verifiedTbody");
    if (!tb) return;
    const wrap = $id("verifiedWrap");
    const prevScroll = wrap ? wrap.scrollTop : 0;

    const frag = document.createDocumentFragment();
    const temp = document.createElement("tbody");
    let html = "";
    for (const g of groups) {
      html += groupRowHTML(g) + expanderRowHTML(g);
    }
    temp.innerHTML = html;
    while (temp.firstChild) frag.appendChild(temp.firstChild);
    tb.replaceChildren(frag);

    // expanders
    tb.querySelectorAll("[data-toggle]").forEach((btn) => {
      const key = btn.getAttribute("data-toggle");
      const exp = tb.querySelector(`.expander[data-expander="${key}"]`);
      btn.addEventListener("click", () => {
        const expanded = btn.getAttribute("aria-expanded") === "true";
        btn.setAttribute("aria-expanded", expanded ? "false" : "true");
        btn.textContent = expanded ? "▸" : "▾";
        if (!exp) return;
        if (expanded) exp.style.maxHeight = "0px";
        else {
          tb.querySelectorAll(".expander").forEach((x) => {
            if (x !== exp) x.style.maxHeight = "0px";
          });
          exp.style.maxHeight = exp.scrollHeight + "px";
        }
      });
    });

    // see timeline
    tb.querySelectorAll(".see-timeline").forEach((b) => {
      b.addEventListener("click", () => {
        const pid = b.getAttribute("data-view");
        if (!pid) return;
        openPersonModal(pid);
      });
    });

    // close expander
    tb.querySelectorAll(".exp-close").forEach((b) => {
      b.addEventListener("click", () => {
        const key = b.getAttribute("data-close");
        const btn = tb.querySelector(`[data-toggle="${key}"]`);
        const exp = tb.querySelector(`.expander[data-expander="${key}"]`);
        if (btn) {
          btn.setAttribute("aria-expanded", "false");
          btn.textContent = "▸";
        }
        if (exp) exp.style.maxHeight = "0px";
      });
    });

    if (wrap) wrap.scrollTop = prevScroll;
  }

  function filterGroups(groups, q) {
    if (!q) return groups;
    const s = q.toLowerCase();
    return groups.filter(
      (g) =>
        (g.name || "").toLowerCase().includes(s) ||
        (g.company || "").toLowerCase().includes(s) ||
        (g.email || "").toLowerCase().includes(s) ||
        (g.contact || "").toLowerCase().includes(s)
    );
  }

  async function loadVerifiedTable(searchText = "") {
    const tb = $id("verifiedTbody");
    const msg = $id("verifiedMsg");
    if (!tb) return;

    tb.innerHTML = `<tr><td colspan="8"><span class="spinner inline"></span> Loading…</td></tr>`;
    if (msg) msg.textContent = "";

    const q = toParams({
      limit: verifiedState.rows.length ? 120 : 60,
      after: cursorVerified || "",
    });

    let res = await getJSONE(`/api/verified_recent?${q}`, {}, etagVerified);
    if (!res.ok && res.status === 403) {
      res = await getJSONE(`/api/operator/verified_recent?${q}`, {}, etagVerified);
    }

    if (res.notModified) {
      const filtered = filterGroups(
        verifiedState.groups,
        searchText || verifiedState.lastSearch || ""
      );
      queueMicrotask(() => renderVerified(filtered));
      return;
    }

    if (!res.ok || !Array.isArray(res.data?.data)) {
      tb.innerHTML = `<tr><td colspan="8">Failed to load</td></tr>`;
      if (msg) {
        msg.textContent =
          (res.data && (res.data.error || res.data.reason)) ||
          `HTTP ${res.status}`;
      }
      return;
    }

    etagVerified = res.etag || etagVerified;
    const { data: rows, cursor } = res.data || {};
    if (Array.isArray(rows) && rows.length) {
      const seen = new Set(verifiedState.rows.map((r) => String(r._id || "")));
      const fresh = rows.filter((r) => !seen.has(String(r._id || "")));
      if (fresh.length) verifiedState.rows = [...fresh, ...verifiedState.rows];
      cursorVerified = (cursor && cursor.last_ts) || cursorVerified || "";
    }
    if (userIsInteracting()) return;

    verifiedState.groups = groupVerified(verifiedState.rows);
    verifiedState.lastSearch = searchText || verifiedState.lastSearch || "";
    const filtered = filterGroups(verifiedState.groups, verifiedState.lastSearch);
    queueMicrotask(() => renderVerified(filtered));
    if (msg) msg.textContent = "";
  }

  // ───────────── Person modal ─────────────
  function showModal() {
    const ov = $id("personModal");
    if (!ov) return;
    ov.removeAttribute("hidden");
    document.documentElement.classList.add("no-scroll");
    document.body.classList.add("no-scroll");
    ov.classList.add("show");
    const modal = ov.querySelector(".modal");
    if (modal?.animate) {
      modal.animate(
        [
          { opacity: 0, transform: "scale(.98)" },
          { opacity: 1, transform: "scale(1)" },
        ],
        { duration: 160, easing: "ease-out" }
      );
    }
  }

  function hideModal() {
    const ov = $id("personModal");
    if (!ov) return;
    ov.classList.remove("show");
    ov.setAttribute("hidden", "");
    document.documentElement.classList.remove("no-scroll");
    document.body.classList.remove("no-scroll");
    $id("personBody")?.replaceChildren();
  }

  async function openPersonModal(pid) {
    const body = $id("personBody");
    if (!body) return;

    // skeleton with two columns
    body.innerHTML = `
      <div class="person-card">
        <div class="person-photo skel"></div>
        <div style="flex:1;min-width:0">
          <div class="skel block" style="width:160px;height:16px"></div>
          <div class="skel block" style="width:220px"></div>
        </div>
      </div>
      <div class="muted small" style="margin-top:8px">Recent movement</div>
      <div class="timeline-columns">
        <div class="timeline-col">
          <div class="timeline-heading">
            <span class="skel block" style="width:70px;height:12px;margin:0"></span>
          </div>
          <div class="timeline-vertical">
            <div class="t-item"><span class="t-dot"></span><div class="t-card skel" style="min-height:60px"></div></div>
            <div class="t-item"><span class="t-dot"></span><div class="t-card skel" style="min-height:60px"></div></div>
          </div>
        </div>
        <div class="timeline-col">
          <div class="timeline-heading">
            <span class="skel block" style="width:70px;height:12px;margin:0"></span>
          </div>
          <div class="timeline-vertical">
            <div class="t-item"><span class="t-dot"></span><div class="t-card skel" style="min-height:60px"></div></div>
            <div class="t-item"><span class="t-dot"></span><div class="t-card skel" style="min-height:60px"></div></div>
          </div>
        </div>
      </div>`;
    showModal();

    let r;
    try {
      r = await getJSONE(`/api/person/${encodeURIComponent(pid)}/timeline`);
    } catch {
      r = { ok: false };
    }

    if (!r.ok || r.data?.ok === false) {
      body.innerHTML = `<div class="muted small">Failed to load person details.</div>`;
      return;
    }

    const p = r.data.person || {};
    const last = r.data.last_verification || {};
    const tl = Array.isArray(r.data.timeline) ? r.data.timeline.slice() : [];

    let best =
      bestPhoto(p) ||
      last.front ||
      last?.captured_urls?.front ||
      last?.captured_urls?.right ||
      last?.captured_urls?.left ||
      bestPhoto(last) ||
      "";

    if (!best && Array.isArray(verifiedState.rows) && verifiedState.rows.length) {
      const found = verifiedState.rows.find(
        (row) => row.person_id === pid && bestPhoto(row)
      );
      if (found) best = bestPhoto(found);
    }
    if (!best) best = PLACEHOLDER_AVATAR;

    // Details header
    const infoRows = [
      p.company ? `<div class="k">Company</div><div class="v">${p.company}</div>` : "",
      p.email ? `<div class="k">Email</div><div class="v">${p.email}</div>` : "",
      p.contact ? `<div class="k">Contact</div><div class="v">${p.contact}</div>` : "",
      p.address ? `<div class="k">Address</div><div class="v">${p.address}</div>` : "",
      p.purpose ? `<div class="k">Purpose</div><div class="v">${p.purpose}</div>` : "",
    ]
      .filter(Boolean)
      .join("");

    const headHTML = `
      <div class="person-card">
        <img src="${best}" class="person-photo" alt="photo"
             onerror="this.onerror=null;this.src='${PLACEHOLDER_AVATAR}'" loading="lazy">
        <div>
          <div class="person-name">${p.name || "Person"}</div>
          <div class="person-meta-grid">
            ${infoRows ||
      `<div class="k">ID</div><div class="v">${p.person_id || pid}</div>`
      }
          </div>
        </div>
      </div>`;

    // Split timeline
    const sortByTs = (a, b) =>
      String(b.timestamp || "").localeCompare(String(a.timestamp || ""));
    const entries = tl
      .filter((v) => (v.type || "").toLowerCase() === "entry")
      .sort(sortByTs);
    const exits = tl
      .filter((v) => (v.type || "").toLowerCase() === "exit")
      .sort(sortByTs);

    const renderItems = (list) => {
      if (!list.length) return `<div class="muted small">No records.</div>`;
      return list
        .map((v) => {
          const t = (v.type || "").toLowerCase();
          const cls = t === "entry" ? "entry" : "exit";
          const sim = isFinite(+v.similarity)
            ? `${Math.round(+v.similarity * 100)}%`
            : "";
          return `
        <div class="t-item ${cls}">
          <span class="t-dot"></span>
          <div class="t-card">
            <div class="t-head" style="justify-content:space-between">
              <div class="t-title">${t.toUpperCase()}</div>
              ${sim
              ? `<span class="t-chip" title="Match score"><i class="fa-solid fa-bolt"></i> ${sim}</span>`
              : ""
            }
            </div>
            <div class="t-meta"><i class="fa-solid fa-microchip"></i> ${v.device_name || ""
            }</div>
            <div class="t-meta"><i class="fa-regular fa-clock"></i> ${fmtTs(
              v.timestamp
            )}</div>
          </div>
        </div>`;
        })
        .join("");
    };

    const entryCol = `
      <div class="timeline-col">
        <div class="timeline-heading">
          <span class="tag entry">Entry</span>
        </div>
        <div class="timeline-vertical">
          ${renderItems(entries)}
        </div>
      </div>`;
    const exitCol = `
      <div class="timeline-col">
        <div class="timeline-heading">
          <span class="tag exit">Exit</span>
        </div>
        <div class="timeline-vertical">
          ${renderItems(exits)}
        </div>
      </div>`;

    body.innerHTML = `
      ${headHTML}
      <div class="muted small" style="margin-top:8px">Recent movement</div>
      <div class="timeline-columns">
        ${entryCol}
        ${exitCol}
      </div>`;
  }

  // Modal close handlers
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $id("personModal")?.classList.contains("show")) {
      hideModal();
    }
  });
  $id("personClose")?.addEventListener("click", hideModal);
  $id("personModal")?.addEventListener("click", (e) => {
    if (e.target === e.currentTarget) hideModal();
  });

  // ───────────── Export helpers ─────────────
  function flattenForExport(groups) {
    const out = [];
    for (const g of groups) {
      out.push({
        Name: g.name || "",
        Company: g.company || "",
        Contact: g.contact || "",
        Email: g.email || "",
        Records: g.count || 0,
        "Last Verified": g.latest_ts || "",
      });
    }
    return out;
  }

  function exportCSV(groups) {
    const rows = flattenForExport(groups);
    if (!rows.length) return alert("Nothing to export.");
    const headers = Object.keys(rows[0]);
    const csv = [
      headers.join(","),
      ...rows.map((r) =>
        headers
          .map((h) => {
            const val = (r[h] ?? "").toString().replaceAll('"', '""');
            return /[",\n]/.test(val) ? `"${val}"` : val;
          })
          .join(",")
      ),
    ].join("\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `verified_${todayISO()}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  function exportXLSX(groups) {
    if (!window.XLSX) return alert("Excel export engine missing.");
    const rows = flattenForExport(groups);
    if (!rows.length) return alert("Nothing to export.");
    const wb = XLSX.utils.book_new();
    const ws = XLSX.utils.json_to_sheet(rows);
    XLSX.utils.book_append_sheet(wb, ws, "Verified");
    XLSX.writeFile(wb, `verified_${todayISO()}.xlsx`);
  }

  function exportPDF(groups) {
    if (!window.jspdf || !window.jspdf.jsPDF)
      return alert("PDF engine missing.");
    const rows = flattenForExport(groups);
    if (!rows.length) return alert("Nothing to export.");
    const { jsPDF } = window.jspdf;
    const doc = new jsPDF({ orientation: "landscape" });
    doc.text(`Verified (${todayISO()})`, 14, 12);
    const body = rows.map((r) => Object.values(r));
    const headers = [Object.keys(rows[0])];
    if (doc.autoTable) {
      doc.autoTable({
        head: headers,
        body,
        startY: 16,
        styles: { fontSize: 9, overflow: "linebreak" },
        headStyles: { fillColor: [22, 22, 22] },
      });
    }
    doc.save(`verified_${todayISO()}.pdf`);
  }

  function clearVerifiedTimer() {
    if (verifiedTimer) {
      clearTimeout(verifiedTimer);
      verifiedTimer = 0;
    }
  }

  function scheduleVerified() {
    clearVerifiedTimer();
    const ms = document.hidden ? INTERVAL_HIDDEN : INTERVAL_VISIBLE;
    const vSearch = $id("verifiedSearch");
    verifiedTimer = setTimeout(() => {
      loadVerifiedTable(vSearch?.value || "").finally(() => {
        scheduleVerified();
      });
    }, ms);
  }

  // ───────────── Wiring on load ─────────────
  window.addEventListener("load", async () => {
    // keep modal hidden initially
    $id("personModal")?.setAttribute("hidden", "");

    // bell toggle
    const bell = $id("bell");
    const panel = $id("notifPanel");
    if (bell && panel) {
      bell.addEventListener("click", (e) => {
        e.stopPropagation();
        panel.classList.toggle("show");
      });
      document.addEventListener("click", (e) => {
        if (!panel.classList.contains("show")) return;
        if (!bell.contains(e.target)) panel.classList.remove("show");
      });
    }

    // mark interactions for verified list
    const wrap = $id("verifiedWrap");
    if (wrap) {
      ["wheel", "keydown", "touchstart", "pointerdown", "mousemove"].forEach(
        (evt) => {
          wrap.addEventListener(evt, () => markInteracting(1500), {
            passive: true,
          });
        }
      );
    }

    showPageLoader("Loading dashboard…");
    try {
      await loadHeaderSummary();

      // Mode select
      const modeSel = $id("dashMode");
      const offlineWrap = $id("offlineRange");
      const fromEl = $id("fromDate");
      const toEl = $id("toDate");

      if (fromEl && !fromEl.value) fromEl.value = todayISO();
      if (toEl && !toEl.value) toEl.value = todayISO();

      if (modeSel) {
        analyticsMode = (modeSel.value || "live").toLowerCase();
        if (offlineWrap) {
          offlineWrap.style.display =
            analyticsMode === "live" ? "none" : "inline-flex";
        }

        modeSel.addEventListener("change", () => {
          analyticsMode = (modeSel.value || "live").toLowerCase();
          const live = analyticsMode === "live";
          if (offlineWrap)
            offlineWrap.style.display = live ? "none" : "inline-flex";
          if (live) {
            // restart polling
            loadEntryExit(true).then(() => scheduleAnalytics());
          } else {
            clearAnalyticsTimer();
            if (fromEl && !fromEl.value) fromEl.value = todayISO();
            if (toEl && !toEl.value) toEl.value = todayISO();
          }
        });
      }

      $id("btnLoadRange")?.addEventListener("click", () => {
        analyticsMode = "offline";
        if (modeSel) modeSel.value = "offline";
        loadEntryExit(true);
      });

      await loadEntryExit(true);
      scheduleAnalytics();

      await loadVerifiedTable();
      scheduleVerified();

      const vSearch = $id("verifiedSearch");
      if (vSearch) {
        vSearch.addEventListener(
          "input",
          debounce(() => {
            verifiedState.lastSearch = vSearch.value || "";
            const filtered = filterGroups(
              verifiedState.groups,
              verifiedState.lastSearch
            );
            renderVerified(filtered);
          }, 250)
        );
      }
      $id("btnRefreshVerified")?.addEventListener("click", () =>
        loadVerifiedTable($id("verifiedSearch")?.value || "")
      );
      $id("btnExportCSV")?.addEventListener("click", () =>
        exportCSV(filterGroups(verifiedState.groups, verifiedState.lastSearch))
      );
      $id("btnExportXLSX")?.addEventListener("click", () =>
        exportXLSX(filterGroups(verifiedState.groups, verifiedState.lastSearch))
      );
      $id("btnExportPDF")?.addEventListener("click", () =>
        exportPDF(filterGroups(verifiedState.groups, verifiedState.lastSearch))
      );
    } finally {
      hidePageLoader();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (analyticsMode === "live") scheduleAnalytics();
    scheduleVerified();
  });

  window.addEventListener("beforeunload", () => {
    clearAnalyticsTimer();
    clearVerifiedTimer();
  });
})();
