// static/js/gate_live.js
// Fast scan loop, no post-verify "clear" waiting, explicit re-entry/exit block UX.
// Relies on server to actually enforce business rules; we mirror that in UI.

(() => {
  /* ---------- DOM ---------- */
  const video = document.getElementById("video");
  const hud = document.getElementById("hud");
  const veil = document.querySelector(".oval-veil");
  const videoWrap = document.querySelector(".video-wrap");

  // Status card lives under the video (centered)
  let statusBox = document.getElementById("status");
  if (!statusBox) {
    statusBox = document.createElement("div");
    statusBox.id = "status";
    statusBox.className = "result-box status-under";
    videoWrap?.parentElement?.appendChild(statusBox);
  }

  // Optional person details card; if present we’ll fill it
  const personCard = document.getElementById("personCard");
  const strip = document.getElementById("strip");

  // Optional setup modal
  const setupModal = document.getElementById("setupModal");
  const setupClose = document.getElementById("setupClose");
  const setupMsg = document.getElementById("setupMsg");
  const turnstileSel = document.getElementById("turnstile");
  const btnChange = document.getElementById("btnChange");

  /* ---------- Tunables (fast + sane) ---------- */
  const TICK_MS = 70;             // main loop cadence (fast)
  const MAX_SEND_PX = 320;        // shrink to keep upload small
  const SEND_COOLDOWN_MS = 280;   // minimal spacing between requests
  const ERROR_BACKOFF_MS = 1000;  // on API error

  // Simple quality gate (masked crop)
  const MIN_BRIGHT = 0.12, MAX_BRIGHT = 0.92, MIN_GRAD = 0.09;

  // Extra short UI lock when server blocks (make message readable)
  const BLOCKED_MIN_SHOW_MS = 2200;

  /* ---------- State ---------- */
  let inflight = false;
  let nextAllowedTs = 0;
  let MODE = null;        // "entry" | "exit"
  let TURN_ID = null;     // turnstile id
  let blockedUntil = 0;   // local UI cooldown for blocked cases

  // Work canvas
  const cap = document.createElement("canvas");
  const ctx = cap.getContext("2d", { willReadFrequently: true });

  /* ---------- UI helpers ---------- */
  const setHUD = (t) => { if (hud) { hud.textContent = t || ""; hud.style.opacity = t ? "1" : "0"; } };
  function setStatus(html, good = false, bad = false) {
    if (!statusBox) return;
    statusBox.className = "result-box status-under" + (good ? " result-ok" : bad ? " result-bad" : "");
    statusBox.innerHTML = html;
  }
  const clearPersonCard = () => {
    if (!personCard) return;
    personCard.innerHTML = `<div class="ghost">Waiting for person…</div>`;
  };
  function renderPersonCard(p, similarity, opened) {
    if (!personCard) return;
    const badge = opened
      ? `<span class="badge-verified">${(MODE || "entry").toUpperCase()} PERMITTED</span>`
      : `<span class="badge-verified">Verified</span>`;
    const photo = p?.photo ? `<img class="avatar" src="${p.photo}" alt="photo">` : `<div class="avatar ghost"></div>`;
    personCard.innerHTML = `
      <div class="card-head">
        ${photo}
        <div class="meta">
          <div class="name">${p?.name || "Authorized Person"}</div>
          <div class="sub">${[p?.company, p?.purpose].filter(Boolean).join(" • ")}</div>
        </div>
      </div>
      <div class="kvs">
        <div><span>Contact</span><b>${p?.contact || "-"}</b></div>
        <div><span>Email</span><b>${p?.email || "-"}</b></div>
        <div><span>Match</span><b>${Math.round((similarity || 0) * 100)}%</b></div>
      </div>
      <div class="granted">${badge}</div>
    `;
  }

  /* ---------- Camera + Crop ---------- */
  async function initCamera() {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: "user", width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false
    });
    video.srcObject = stream;
    await new Promise((r) => video.addEventListener("loadeddata", r, { once: true }));
    const fm = (stream.getVideoTracks()[0].getSettings().facingMode || "user").toLowerCase();
    video.classList.toggle("mirrored", (fm === "user" || !fm));
  }

  function readOval() {
    if (!veil) return { cx: 0.5, cy: 0.5, rx: 0.42, ry: 0.52 };
    const cs = getComputedStyle(veil);
    const p = (k) => parseFloat(cs.getPropertyValue(k).trim().replace("%", "")) / 100;
    return { cx: p("--cx") || 0.5, cy: p("--cy") || 0.5, rx: p("--rx") || 0.42, ry: p("--ry") || 0.52 };
  }

  // Square crop around oval
  function getSquareCrop() {
    const { cx, cy, rx, ry } = readOval();
    const vw = video.videoWidth || 640, vh = video.videoHeight || 480;
    const r = Math.min(rx * vw, ry * vh);
    const side = Math.round(2 * r);
    let sx = Math.round(cx * vw - side / 2);
    let sy = Math.round(cy * vh - side / 2);
    sx = Math.max(0, Math.min(vw - side, sx));
    sy = Math.max(0, Math.min(vh - side, sy));
    cap.width = side; cap.height = side;
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(video, sx, sy, side, side, 0, 0, side, side);
    return cap;
  }

  function maskEllipseInCrop(src) {
    const d = document.createElement("canvas");
    d.width = src.width; d.height = src.height;
    const g = d.getContext("2d");
    g.drawImage(src, 0, 0);
    g.globalCompositeOperation = "destination-in";
    g.beginPath();
    const rx = (src.width * 0.49);
    const ry = (src.height * 0.49);
    g.ellipse(src.width / 2, src.height / 2, rx, ry, 0, 0, Math.PI * 2);
    g.fill();
    g.globalCompositeOperation = "source-over";
    return d;
  }

  function quickQuality(canvas) {
    const g = canvas.getContext('2d', { willReadFrequently: true });
    const d = g.getImageData(0, 0, canvas.width, canvas.height).data;
    let sum = 0, sum2 = 0, n = 0;
    for (let i = 0; i < d.length; i += 4) {
      const y = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
      sum += y; sum2 += y * y; n++;
    }
    const mean = sum / n;
    const std = Math.sqrt(Math.max(0, (sum2 / n) - mean * mean));
    return { bright: mean / 255, gradStd: std / 255 };
  }

  async function canvasToJpegBlobMasked(srcCanvas, q = 0.65) {
    const { width, height } = srcCanvas;
    const side = Math.max(width, height);
    let scaled = srcCanvas;
    if (side > MAX_SEND_PX) {
      const scale = MAX_SEND_PX / side;
      const w = Math.round(width * scale), h = Math.round(height * scale);
      const d = document.createElement("canvas");
      d.width = w; d.height = h;
      d.getContext("2d").drawImage(srcCanvas, 0, 0, w, h);
      scaled = d;
    }
    const masked = maskEllipseInCrop(scaled);
    return new Promise(res => masked.toBlob(res, "image/jpeg", q));
  }

  /* ---------- Session + API ---------- */
  async function getSession() {
    try {
      const r = await fetch("/api/gate/session");
      const js = await r.json().catch(() => ({}));
      if (!r.ok || js.ok === false) return null;
      return js;
    } catch { return null; }
  }
  async function setSession(turnstile_id, mode) {
    const r = await fetch("/api/gate/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ turnstile_id, mode })
    });
    const js = await r.json().catch(() => ({}));
    if (!r.ok || js.ok === false) throw new Error(js.error || "Failed to save session");
    return js;
  }
  async function listTurnstiles() {
    const r = await fetch("/api/turnstiles_public");
    const js = await r.json().catch(() => ({}));
    if (!r.ok || js.ok === false) throw new Error(js.error || "Could not load turnstiles");
    return js.data || [];
  }
  async function openWithBlob(blob) {
    const fd = new FormData();
    fd.append("frame", blob, "open.jpg");
    if (MODE) fd.append("mode", MODE);
    if (TURN_ID) fd.append("turnstile_id", TURN_ID);
    const r = await fetch("/api/gate/verify_open", { method: "POST", body: fd });
    const js = await r.json().catch(() => ({ ok: false, error: "bad json" }));
    return { ok: r.ok && js.ok !== false, js };
  }

  /* ---------- Server message interpreters ---------- */
  function isReentryBlocked(js) {
    const err = (js && js.turnstile && (js.turnstile.error || js.turnstile.err)) || "";
    const reason = (js && js.reason) || "";
    const s = (err + " " + reason).toLowerCase();
    // ENTRY attempted while already inside
    return s.includes("already inside") ||
      s.includes("blocked_reentry_already_inside") ||
      s.includes("duplicate entry");
  }
  function isExitBlocked(js) {
    const err = (js && js.turnstile && (js.turnstile.error || js.turnstile.err)) || "";
    const reason = (js && js.reason) || "";
    const s = (err + " " + reason).toLowerCase();
    // EXIT attempted while not inside
    return s.includes("not inside") ||
      s.includes("blocked_exit_not_inside") ||
      s.includes("no active entry");
  }

  /* ---------- Effects ---------- */
  function ensureBurst() {
    if (!videoWrap) return null;
    let b = videoWrap.querySelector(".verify-burst");
    if (b) return b;
    b = document.createElement("div");
    b.className = "verify-burst vb-rings";
    b.innerHTML = `
      <div class="vb-check">
        <svg viewBox="0 0 120 120" aria-hidden="true">
          <circle class="vb-circle" cx="60" cy="60" r="52" />
          <path class="vb-path" d="M34 64 L54 82 L88 42" />
        </svg>
      </div>`;
    videoWrap.appendChild(b);
    return b;
  }
  function burstCheck() {
    const b = ensureBurst();
    if (!b) return;
    b.classList.remove("show");
    void b.offsetWidth;
    b.classList.add("show");
    setTimeout(() => b.classList.remove("show"), 900);
  }

  /* ---------- Setup ---------- */
  function openSetup() { if (setupModal) setupModal.classList.remove("hidden"); }
  function closeSetup() { if (setupModal) setupModal.classList.add("hidden"); }
  async function bootSetupFlow(force = false) {
    const me = document.currentScript || document.querySelector('script[src*="gate_live.js"]');
    if (me && me.dataset) {
      MODE = (me.dataset.mode || MODE || "").toLowerCase() || MODE;
      TURN_ID = me.dataset.turnstileId || TURN_ID;
    }
    if (!force) {
      const sess = await getSession();
      if (sess && sess.mode && sess.turnstile_id) {
        MODE = String(sess.mode || "entry").toLowerCase();
        TURN_ID = String(sess.turnstile_id || "");
        setStatus(`Ready — Mode: <b>${MODE.toUpperCase()}</b>`);
        return;
      }
    }
    if (!setupModal || !turnstileSel) { setStatus(`Set device/mode from admin.`); return; }
    openSetup();
    if (setupMsg) setupMsg.textContent = "Loading devices…";
    try {
      const list = await listTurnstiles();
      turnstileSel.innerHTML = list.map(d => `<option value="${d._id}">${d.name} — ${d.base_url || ""}</option>`).join("");
      if (setupMsg) setupMsg.textContent = "Pick mode and continue.";
    } catch (e) {
      if (setupMsg) setupMsg.textContent = e.message || "Failed to load devices.";
    }
    setupModal.querySelectorAll(".controls .btn").forEach(btn => {
      btn.onclick = async () => {
        const mode = (btn.dataset.mode || "entry").toLowerCase();
        const tid = turnstileSel.value || "";
        if (setupMsg) setupMsg.textContent = "Saving…";
        try {
          await setSession(tid, mode);
          MODE = mode; TURN_ID = tid;
          if (setupMsg) setupMsg.textContent = "Saved.";
          closeSetup();
          setStatus(`Ready — Mode: <b>${MODE.toUpperCase()}</b>`);
        } catch (e) {
          if (setupMsg) setupMsg.textContent = e.message || "Failed to save.";
        }
      };
    });
    if (setupClose) setupClose.onclick = () => closeSetup();
  }
  if (btnChange) btnChange.onclick = () => bootSetupFlow(true);

  /* ---------- Main loop (fast) ---------- */
  async function loop() {
    const now = Date.now();
    if (now < nextAllowedTs || inflight || !MODE || !TURN_ID) return;

    // When server blocked re-entry/exit, hold brief UI lock to avoid spam
    if (now < blockedUntil) return;

    inflight = true;

    try {
      const crop = getSquareCrop();
      const masked = maskEllipseInCrop(crop);
      const q = quickQuality(masked);

      // Minimal gating: only quality; no multi-frame stability; we want speed
      if (q.bright < MIN_BRIGHT || q.bright > MAX_BRIGHT || q.gradStd < MIN_GRAD) {
        setStatus(`<div class="result-head"><span class="badge-fail">Adjust</span><div>Hold steady / better light</div></div>`);
        nextAllowedTs = now + 180; // tiny pause
        inflight = false;
        return;
      }

      setHUD("Scanning…");
      const blob = await canvasToJpegBlobMasked(crop, 0.65);
      const r = await openWithBlob(blob);
      if (!r.ok) {
        setStatus(`<div class="result-head"><span class="badge-fail">Error</span><div>${(r.js && (r.js.error || r.js.reason)) || "Network"}</div></div>`, false, true);
        nextAllowedTs = now + ERROR_BACKOFF_MS;
        inflight = false;
        return;
      }

      const js = r.js;

      if (!js.verified) {
        // Face not verified → short cooldown
        setStatus(
          `<div class="result-head"><span class="badge-fail">Not verified</span>
             <div>${js.reason ? js.reason : `Match ${Math.round((js.similarity || 0) * 100)}% &lt; ${Math.round((js.threshold || 0) * 100)}%`}</div>
           </div>`,
          false, true
        );
        nextAllowedTs = now + 320;
        inflight = false;
        return;
      }

      // Verified – reflect server’s business rules
      renderPersonCard(js.person || {}, js.similarity, !!js.opened);

      const blockedReentry = (MODE === "entry") && isReentryBlocked(js);
      const blockedExit = (MODE === "exit") && isExitBlocked(js);

      if (js.opened) {
        // Gate actually opened
        burstCheck();
        setStatus(
          `<div class="result-head">
             <span class="badge-verified">Gate Opened (${MODE.toUpperCase()})</span>
             <div>Match <b>${Math.round((js.similarity || 0) * 100)}%</b> ≥ ${Math.round((js.threshold || 0) * 100)}%</div>
           </div>`,
          true, false
        );
        nextAllowedTs = now + SEND_COOLDOWN_MS;
      } else if (blockedReentry) {
        const msg = (js.turnstile && (js.turnstile.error || js.turnstile.err)) || "Already inside — exit first.";
        setStatus(`<div class="result-head"><span class="badge-fail">Re-entry blocked</span><div>${msg}</div></div>`, false, true);
        blockedUntil = now + BLOCKED_MIN_SHOW_MS;
        nextAllowedTs = blockedUntil;
      } else if (blockedExit) {
        const msg = (js.turnstile && (js.turnstile.error || js.turnstile.err)) || "No active entry — cannot exit.";
        setStatus(`<div class="result-head"><span class="badge-fail">Exit blocked</span><div>${msg}</div></div>`, false, true);
        blockedUntil = now + BLOCKED_MIN_SHOW_MS;
        nextAllowedTs = blockedUntil;
      } else {
        // Verified but device didn’t open (relay/device issue etc.)
        const err = (js.turnstile && (js.turnstile.error || js.turnstile.err)) || "Device not ready";
        setStatus(`<div class="result-head"><span class="badge-verified">Verified</span><div>But gate not opened: ${err}</div></div>`, false, true);
        nextAllowedTs = now + 420;
      }

      if (js.snapshot && strip) {
        strip.innerHTML = `
          <div class="result-chip">
            <div class="cap">Last Capture</div>
            <img src="${js.snapshot}" alt="snapshot">
          </div>`;
      }
    } catch (e) {
      setStatus(`<div class="result-head"><span class="badge-fail">Error</span><div>${e.message || e}</div></div>`, false, true);
      nextAllowedTs = Date.now() + ERROR_BACKOFF_MS;
    } finally {
      setHUD("");
      inflight = false;
    }
  }

  /* ---------- Boot ---------- */
  window.addEventListener("load", async () => {
    try {
      setHUD("Initializing camera…");
      await initCamera();
      setHUD("");
    } catch {
      setStatus("Camera access denied or unavailable.", false, true);
      return;
    }
    await bootSetupFlow(false);
    setStatus("Ready — hold face in the oval.");
    setInterval(loop, TICK_MS);
  });

  // Session heartbeat + release
  async function heartbeat() {
    if (!TURN_ID || !MODE) return;
    try {
      await fetch("/api/session/heartbeat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ turnstile_id: TURN_ID, mode: MODE })
      });
    } catch { /* ignore */ }
  }
  window.addEventListener("beforeunload", () => {
    if (TURN_ID && MODE) {
      navigator.sendBeacon("/api/session/release", JSON.stringify({ turnstile_id: TURN_ID, mode: MODE }));
    }
  });
  setInterval(heartbeat, 15000);
})();
