// static/js/live.js  (use as gate_live.js if your template imports that)
// Live auto-scan + anti-spoof liveness + auto-open turnstile (ENTRY/EXIT)

(() => {
  /* ---------- Config ---------- */
  const MAX_SEND_PX = 480;            // max side sent to server
  const TICK_MS = 320;                // scan cadence (only used for small timers)
  const COOLDOWN_AFTER_OPEN_MS = 1200;
  const ERROR_BACKOFF_MS = 1400;

  // ROI: centered square (in video native pixels). Keep generous; server crops further.
  const ROI = { cxRatio: 0.50, cyRatio: 0.53, rRatio: 0.34 }; // ~68% face box

  // Liveness policy (client gate). Tune as you like.
  const LIVENESS = {
    durationMs: 5200,
    blinkMin: 0.45,
    yawTarget: 0.08,
    depthMin: 0.012,
    minScore: 0.60,         // hard floor
  };

  /* ---------- DOM ---------- */
  const scriptEl = document.currentScript;
  const MODE = (scriptEl.dataset.mode || "entry").toLowerCase();      // 'entry' | 'exit'
  const TURN_ID = scriptEl.dataset.turnstileId || "";

  const video = document.getElementById('video');
  const hud = document.getElementById('hud');
  const statusBox = document.getElementById('status');
  const strip = document.getElementById('strip');
  const personCard = document.getElementById('personCard');
  const veil = document.querySelector(".video-wrap.oval"); // may be null

  /* ---------- State ---------- */
  let inflight = false;
  let hold = false;                 // true after a commit; wait a bit before scanning again
  let nextAllowedTs = 0;

  /* ---------- Utils ---------- */
  function speak(t) {
    try {
      speechSynthesis.cancel();
      speechSynthesis.speak(new SpeechSynthesisUtterance(t));
    } catch { /* noop */ }
  }
  function setHUD(text) {
    hud.textContent = text || '';
    hud.style.opacity = text ? '1' : '0';
  }
  function setStatus(html, ok = null) {
    statusBox.className = 'result-box';
    if (ok === true) statusBox.classList.add('result-ok');
    if (ok === false) statusBox.classList.add('result-bad');
    statusBox.innerHTML = html;
  }
  function now() { return performance.now(); }

  async function ensureVideoReady() {
    if (video.readyState >= 2) return;
    await new Promise(res => video.addEventListener('loadeddata', res, { once: true }));
  }

  async function initCamera() {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: 'user' }, audio: false
      });
      video.srcObject = stream;

      // Mirror the UI for selfie cameras so LEFT looks left on screen.
      const fm = (stream.getVideoTracks()[0].getSettings().facingMode || 'user').toLowerCase();
      const shouldMirror = (fm === 'user' || fm === '' || fm === undefined);
      video.classList.toggle('mirrored', shouldMirror);
    } catch (e) {
      setStatus('<div class="alert error">Camera access denied or not available.</div>', false);
      throw e;
    }
  }

  // Capture a clean SQUARE ROI
  function captureSquareTo(canvas, forThumb = false) {
    const vw = video.videoWidth || 640;
    const vh = video.videoHeight || 480;
    const minDim = Math.min(vw, vh);
    const half = ROI.rRatio * minDim;
    const side = Math.round(half * 2);
    const cx = ROI.cxRatio * vw, cy = ROI.cyRatio * vh;

    let sx = Math.round(cx - half);
    let sy = Math.round(cy - half);
    sx = Math.max(0, Math.min(vw - side, sx));
    sy = Math.max(0, Math.min(vh - side, sy));

    // scale to MAX_SEND_PX (keep square)
    const outSide = forThumb ? 200 : Math.min(MAX_SEND_PX, side);
    canvas.width = outSide;
    canvas.height = outSide;

    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(video, sx, sy, side, side, 0, 0, outSide, outSide);
  }

  function canvasBlob(canvas, type = 'image/jpeg', quality = 0.92) {
    return new Promise(res => canvas.toBlob(res, type, quality));
  }

  function chip(label, url) {
    if (!url) return '';
    return `
      <div class="result-chip">
        <div class="cap">${label}</div>
        <img src="${url}" alt="${label}">
      </div>`;
  }

  function pct(v) { return (v == null ? '-' : Math.round(v * 100)); }

  function personCardHTML(p = {}, js = {}) {
    const lines = [
      ['Name', `<b>${p.name || ''}</b>`],
      ['Company', p.company || ''],
      ['Purpose', p.purpose || ''],
      ['Contact', p.contact || ''],
      ['Address', p.address || ''],
      ['Email', p.email || ''],
    ].map(([k, v]) => `<div>${k}</div><div>${v}</div>`).join('');

    const badge = js.verified ? `<span class="badge-verified">✅ Verified</span>` : `<span class="badge-fail">⚠️ Not verified</span>`;
    const sim = `Match: <b>${Math.round(js.similarity * 100)}%</b> ${js.verified ? `(≥ ${Math.round(js.threshold * 100)}%)` : `(&lt; ${Math.round(js.threshold * 100)}%)`}`;
    return `
      <div class="result-head">
        ${badge}
        <div>${sim}</div>
      </div>
      <div class="detail-grid">${lines}</div>
    `;
  }

  async function openGate(side, turnstileId) {
    try {
      const r = await fetch('/api/turnstile/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ side, turnstile_id: turnstileId })
      });
      const js = await r.json().catch(() => ({}));
      if (!r.ok || js.ok === false) throw new Error(js.error || 'Gate open failed');
      return true;
    } catch (e) {
      console.warn('Gate open error:', e);
      return false;
    }
  }

  /* ---------- Liveness ---------- */
  async function runLiveness() {
    if (!window.AntiSpoof || !window.AntiSpoof.run) {
      setStatus(`<div class="alert error">Liveness engine not loaded. Include <code>antispoof.js</code>.</div>`, false);
      return { passed: false, reason: 'no_engine' };
    }
    setStatus(`Perform liveness: <b>Blink</b>, then follow head turn prompts…`);
    const live = await window.AntiSpoof.run(video, {
      durationMs: LIVENESS.durationMs,
      blinkMin: LIVENESS.blinkMin,
      yawTarget: LIVENESS.yawTarget,
      depthMin: LIVENESS.depthMin,
      setHUD: setHUD,
      speak: speak
    });
    setHUD('');
    if (!live.passed || live.liveness_score < LIVENESS.minScore) {
      const f = live.flags || {};
      setStatus(`
        <div class="result-head">
          <span class="badge-fail">❌ Liveness failed</span>
          <div>Score: <b>${(live.liveness_score * 100 | 0)}%</b> (need ≥ ${Math.round(LIVENESS.minScore * 100)}%)</div>
        </div>
        <ul class="mini">
          <li>Depth: ${f.depthOk ? 'OK' : 'FLAT (screen/print?)'}</li>
          <li>Blink: ${f.blinkOk ? 'OK' : 'NO BLINK'}</li>
          <li>Yaw: ${f.yawOk ? 'OK' : 'TURN MORE'}</li>
          <li>Flicker: ${f.flickerOk ? 'OK' : `SUSPECT (${(f.flickerScore || 0).toFixed(1)})`}</li>
        </ul>
        <div class="hint">Tip: avoid showing a photo/video to the camera; ensure good lighting.</div>`, false);
      return { passed: false, reason: 'liveness' };
    }
    return { passed: true, live };
  }

  /* ---------- Core: one-shot verify ---------- */
  async function oneScanAttempt() {
    // 1) Liveness check
    const live = await runLiveness();
    if (!live.passed) return;

    // 2) Capture ROI frame
    const sendC = document.createElement('canvas');
    captureSquareTo(sendC, false);
    const blob = await canvasBlob(sendC, 'image/jpeg', 0.95);
    if (!blob) {
      setStatus(`<div class="alert error">Capture failed.</div>`, false);
      return;
    }

    // 3) Send to server
    const fd = new FormData();
    fd.append('frame', blob, 'frame.jpg');
    fd.append('mode', MODE);                 // 'entry' | 'exit'
    if (TURN_ID) fd.append('turnstile_id', TURN_ID);
    fd.append('liveness', JSON.stringify(live.live || {}));

    setStatus('Matching face…');
    inflight = true;
    try {
      const r = await fetch('/api/verify', { method: 'POST', body: fd });
      const js = await r.json();

      if (!js.ok) {
        setStatus(`
          <div class="result-head">
            <span class="badge-fail">Failed</span>
            <div>${js.error || js.reason || 'Unknown error'}</div>
          </div>`, false);
        return;
      }

      // 4) UI: chips/strip
      const capURL = js.captured?.front || js.captured?.frame || js.captured?.left || '';
      const refURL = js.person?.photo || '';
      const perAngle = js.per_angle_similarity || {};
      strip.innerHTML = `
        ${chip('Live', capURL)}
        ${chip('DB', refURL)}
        ${perAngle.front != null ? `<div class="chip-inline">${pct(perAngle.front)}%</div>` : ''}
      `;

      // 5) Person card
      personCard.innerHTML = personCardHTML(js.person || {}, js);

      // 6) Gate + status
      if (js.verified) {
        setStatus(`<div class="result-head"><span class="badge-verified">✅ Verified</span><div>Opening ${MODE.toUpperCase()} gate…</div></div>`, true);
        speak('Access granted.');
        hold = true;
        // fire-and-forget gate open (server may also open it already)
        await openGate(MODE, TURN_ID);
        // Cooldown and then resume scanning
        nextAllowedTs = now() + COOLDOWN_AFTER_OPEN_MS;
        setTimeout(() => { hold = false; setStatus('Area clear. Ready.'); }, COOLDOWN_AFTER_OPEN_MS);
      } else {
        const reason = js.reason ? ` • ${js.reason}` : '';
        setStatus(`
          <div class="result-head">
            <span class="badge-fail">⚠️ Not verified</span>
            <div>Match ${Math.round(js.similarity * 100)}% &lt; ${Math.round(js.threshold * 100)}%${reason}</div>
          </div>`, false);
        speak('Access denied.');
      }

    } catch (e) {
      console.error(e);
      setStatus(`<div class="result-head"><span class="badge-fail">Error</span><span>Network issue.</span></div>`, false);
      await new Promise(r => setTimeout(r, ERROR_BACKOFF_MS));
    } finally {
      inflight = false;
    }
  }

  /* ---------- Scan loop ---------- */
  async function loop() {
    if (!hold && !inflight && now() >= nextAllowedTs) {
      // Try one full attempt (liveness + verify)
      await oneScanAttempt();
      // throttle slightly between attempts if not holding
      if (!hold) nextAllowedTs = now() + 500;
    }
    setTimeout(loop, TICK_MS);
  }

  /* ---------- Boot ---------- */
  window.addEventListener('load', async () => {
    try {
      setHUD('Initializing camera…'); setStatus('Starting…');
      await initCamera();
      await ensureVideoReady();
      setHUD(''); setStatus(`Ready — Mode: <b>${MODE.toUpperCase()}</b>`);
      // Hint
      if (veil) speak(`Mode ${MODE}. Please face the camera.`);
      loop();
    } catch { /* handled in init */ }
  });

})();
