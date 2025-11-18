// frs-reg.js — Guided 3-angle capture with OVAL ROI, strong blur outside,
// and "single-subject" gating using a fast skin-mask blob counter.

(() => {
  const video = document.getElementById('video');
  const cLeft = document.getElementById('cLeft');
  const cRight = document.getElementById('cRight');
  const cFront = document.getElementById('cFront');
  const hud = document.getElementById('hud');

  // Tweak how tight the oval is around the face
  const ROI = { cxRatio: 0.50, cyRatio: 0.50, rRatio: 0.34 };

  const COUNTDOWN_SECS = 3;
  const BETWEEN_STEPS_MS = 280;

  /* ---------- Utils ---------- */
  function speak(t) { try { speechSynthesis.cancel(); speechSynthesis.speak(new SpeechSynthesisUtterance(t)); } catch { } }
  async function ensureVideoReady() { if (video.readyState >= 2) return; await new Promise(res => video.addEventListener('loadeddata', res, { once: true })); }
  function setHUD(text) { hud.textContent = text || ''; hud.style.opacity = text ? '1' : '0'; }

  async function initCamera() {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false
    });
    video.srcObject = stream;
    const fm = (stream.getVideoTracks()[0].getSettings().facingMode || 'user').toLowerCase();
    const mirror = (fm === 'user' || !fm);
    video.classList.toggle('mirrored', mirror);
    [cLeft, cRight, cFront].forEach(cv => cv.classList.toggle('mirrored', mirror));
  }

  /* ---------- Capture helpers ---------- */
  function drawSquareROITo(canvas) {
    const vw = video.videoWidth || 640;
    const vh = video.videoHeight || 480;
    const minDim = Math.min(vw, vh);
    const half = ROI.rRatio * minDim;
    const side = Math.round(half * 2);
    const cx = ROI.cxRatio * vw, cy = ROI.cyRatio * vh;
    let sx = Math.round(cx - half), sy = Math.round(cy - half);
    sx = Math.max(0, Math.min(vw - side, sx));
    sy = Math.max(0, Math.min(vh - side, sy));
    canvas.width = side; canvas.height = side;
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(video, sx, sy, side, side, 0, 0, side, side);
  }

  function applyOvalMask(canvas) {
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    const w = canvas.width, h = canvas.height;
    const tmp = document.createElement('canvas'); tmp.width = w; tmp.height = h;
    const g = tmp.getContext('2d', { willReadFrequently: true });
    g.drawImage(canvas, 0, 0);
    g.globalCompositeOperation = 'destination-in';
    g.beginPath(); g.ellipse(w / 2, h / 2, w * 0.49, h * 0.49, 0, 0, Math.PI * 2); g.fill();
    // outside-oval → black (JPEG-safe)
    ctx.save();
    ctx.fillStyle = '#000'; ctx.fillRect(0, 0, w, h);
    ctx.drawImage(tmp, 0, 0); ctx.restore();
  }

  // Very fast "how many face-sized blobs" estimate inside the oval.
  // YCbCr-skin mask → downscale → count connected components above area threshold.
  function estimateSubjectCount(canvas) {
    const src = canvas;
    const w = 160, h = 160; // small for speed
    const small = document.createElement('canvas'); small.width = w; small.height = h;
    const sctx = small.getContext('2d', { willReadFrequently: true });
    sctx.drawImage(src, 0, 0, w, h);
    const { data } = sctx.getImageData(0, 0, w, h);

    // skin mask
    const mask = new Uint8Array(w * h);
    for (let i = 0, j = 0; i < data.length; i += 4, j++) {
      const R = data[i], G = data[i + 1], B = data[i + 2];
      // YCbCr conversion
      const Cb = (-0.168736 * R) + (-0.331264 * G) + (0.5 * B) + 128;
      const Cr = (0.5 * R) + (-0.418688 * G) + (-0.081312 * B) + 128;
      // loose skin window
      mask[j] = (Cb > 77 && Cb < 127 && Cr > 133 && Cr < 173) ? 1 : 0;
    }

    // simple morphology: 3x3 closing
    const mm = new Uint8Array(mask);
    const idx = (x, y) => y * w + x;
    for (let y = 1; y < h - 1; y++) {
      for (let x = 1; x < w - 1; x++) {
        let sum = 0;
        for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) sum += mask[idx(x + dx, y + dy)];
        mm[idx(x, y)] = (sum >= 5) ? 1 : 0; // majority
      }
    }

    // flood-fill components and count large ones
    const seen = new Uint8Array(w * h);
    let blobs = 0;
    const qx = new Int32Array(w * h), qy = new Int32Array(w * h);
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const id = idx(x, y);
        if (!mm[id] || seen[id]) continue;
        // BFS
        let head = 0, tail = 0; qx[tail] = x; qy[tail] = y; tail++; seen[id] = 1;
        let area = 0, xmin = x, xmax = x, ymin = y, ymax = y;
        while (head < tail) {
          const cx = qx[head], cy = qy[head]; head++;
          area++; xmin = Math.min(xmin, cx); xmax = Math.max(xmax, cx);
          ymin = Math.min(ymin, cy); ymax = Math.max(ymax, cy);
          for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
            if (!dx && !dy) continue;
            const nx = cx + dx, ny = cy + dy;
            if (nx < 0 || ny < 0 || nx >= w || ny >= h) continue;
            const nid = idx(nx, ny);
            if (mm[nid] && !seen[nid]) { seen[nid] = 1; qx[tail] = nx; qy[tail] = ny; tail++; }
          }
        }
        const bw = (xmax - xmin + 1), bh = (ymax - ymin + 1);
        const bboxArea = bw * bh;
        // heuristic thresholds tuned for 160x160; treat blobs that look "face sized"
        if (area > 350 && bboxArea > 1500) blobs++;
      }
    }
    return blobs;
  }

  function quickQuality(canvas) {
    const d = canvas.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, canvas.width, canvas.height).data;
    let sum = 0, sum2 = 0, n = 0;
    for (let i = 0; i < d.length; i += 4) {
      const y = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]; sum += y; sum2 += y * y; n++;
    }
    const mean = sum / n, std = Math.sqrt(Math.max(0, (sum2 / n) - mean * mean));
    return { bright: mean / 255, gradStd: std / 255 };
  }

  function captureOvalTo(canvas) {
    drawSquareROITo(canvas);
    applyOvalMask(canvas);
    const q = quickQuality(canvas);
    const MIN_BRIGHT = 0.12, MAX_BRIGHT = 0.92, MIN_GRAD = 0.08;
    if (q.bright < MIN_BRIGHT || q.bright > MAX_BRIGHT || q.gradStd < MIN_GRAD) return { ok: false, reason: 'low_quality' };
    // single-subject gate
    const subjects = estimateSubjectCount(canvas);
    if (subjects > 1) return { ok: false, reason: 'multi' };
    if (subjects === 0) return { ok: false, reason: 'no_face' };
    return { ok: true };
  }

  async function countdownAndSnap(prompt, canvas) {
    for (let i = COUNTDOWN_SECS; i >= 1; i--) { setHUD(`${prompt}  •  ${i}`); speak(`${i}`); await new Promise(r => setTimeout(r, 1000)); }
    await new Promise(r => setTimeout(r, BETWEEN_STEPS_MS));
    return captureOvalTo(canvas);
  }

  /* ---------- Flow ---------- */
  async function autoCaptureSequence() {
    const box = document.getElementById('result');
    box.className = 'result-box'; box.textContent = 'Guided capture in progress...';
    await ensureVideoReady();

    const L = await countdownAndSnap('Turn LEFT', cLeft);
    if (!L.ok) return handleGateFail(L, box);
    const R = await countdownAndSnap('Turn RIGHT', cRight);
    if (!R.ok) return handleGateFail(R, box);
    const F = await countdownAndSnap('Look STRAIGHT', cFront);
    if (!F.ok) return handleGateFail(F, box);

    setHUD('');
    box.className = 'result-box'; box.textContent = 'Captured. Click Verify to match.';
  }

  function handleGateFail(gate, box) {
    setHUD('');
    const reason = gate.reason || 'low_quality';
    let msg = 'Low light or blur detected. Hold steady and retry.';
    if (reason === 'multi') msg = 'Too many faces detected in the oval. Clear the area and try again.';
    if (reason === 'no_face') msg = 'No face detected in the oval. Align your face and try again.';
    box.className = 'result-box result-bad';
    box.innerHTML = `<div class="alert error">${msg}</div>`;
    if (window.Swal) Swal.fire({ icon: 'warning', title: 'Try again', text: msg, confirmButtonText: 'OK' });
    return;
  }

  document.getElementById('autoCapture').addEventListener('click', autoCaptureSequence);

  document.getElementById('startNew').addEventListener('click', () => {
    [cLeft, cRight, cFront].forEach(cv => { cv.width = 0; cv.height = 0; });
    const box = document.getElementById('result');
    box.className = 'result-box'; box.innerHTML = '<p>Waiting for verification...</p>';
    setHUD(''); try { speechSynthesis.cancel(); } catch { }
  });

  document.getElementById('verify').addEventListener('click', async () => {
    const box = document.getElementById('result');
    box.className = 'result-box'; box.textContent = 'Verifying...';

    // Final single-subject gate before upload (use the "front" frame if present)
    if (cFront && cFront.width > 0) {
      const subjects = estimateSubjectCount(cFront);
      if (subjects !== 1) {
        const msg = subjects > 1 ? 'Too many faces detected in the oval. Clear the area and try again.'
          : 'No face detected in the oval. Align your face and try again.';
        box.className = 'result-box result-bad';
        box.innerHTML = `<div class="alert error">${msg}</div>`;
        if (window.Swal) Swal.fire({ icon: 'warning', title: 'Hold up', text: msg, confirmButtonText: 'OK' });
        return;
      }
    }

    const canvases = [['left', cLeft], ['right', cRight], ['front', cFront]];
    const fd = new FormData(); let any = false;
    for (const [name, cv] of canvases) {
      if (cv && cv.width > 0) { any = true; const blob = await new Promise(res => cv.toBlob(res, 'image/jpeg', 0.95)); fd.append(name, blob, `${name}.jpg`); }
    }
    if (!any) { box.className = 'result-box result-bad'; box.innerHTML = '<div class="alert error">Run auto-capture first.</div>'; return; }

    try {
      const r = await fetch('/api/verify', { method: 'POST', body: fd });
      const js = await r.json();

      if (!js.ok) {
        box.className = 'result-box result-bad';
        box.innerHTML = `<div class="result-head"><span class="badge-fail">Failed</span><span>${js.error || js.reason || 'Unknown error'}</span></div>`;
        return;
      }

      const per = js.per_angle_similarity || {};
      const p = js.person || {};
      const cap = js.captured || {};
      const pct = v => (v == null ? '-' : Math.round(v * 100));
      const chip = (label, src) => src ? `<div class="result-chip"><div class="cap">${label}</div><img src="${src}" alt="${label}"></div>` : '';

      let chips = ''; if (js.verified && p.photo) chips += chip('Original Photo', p.photo);
      chips += chip(js.verified ? `Left (${pct(per.left)}%)` : 'Left', cap.left);
      chips += chip(js.verified ? `Right (${pct(per.right)}%)` : 'Right', cap.right);
      chips += chip(js.verified ? `Front (${pct(per.front)}%)` : 'Front', cap.front);
      const photos = `<div class="result-strip">${chips}</div>`;

      if (js.verified) {
        box.className = 'result-box result-ok';
        box.innerHTML = `
          <div class="result-head">
            <span class="badge-verified">Verified</span>
            <div>Fused match: <b>${Math.round(js.similarity * 100)}%</b> (≥ ${Math.round(js.threshold * 100)}%)</div>
          </div>${photos}
          <div class="detail-grid">
            <div>Name</div><div><b>${p.name || ''}</b></div>
            <div>Company</div><div>${p.company || ''}</div>
            <div>Purpose</div><div>${p.purpose || ''}</div>
            <div>Contact</div><div>${p.contact || ''}</div>
            <div>Address</div><div>${p.address || ''}</div>
            <div>Email</div><div>${p.email || ''}</div>
          </div>`;
      } else {
        const reason = js.reason ? ` • ${js.reason}` : '';
        box.className = 'result-box result-bad';
        box.innerHTML = `
          <div class="result-head">
            <span class="badge-fail">Not verified</span>
            <div>Fused match: <b>${Math.round(js.similarity * 100)}%</b> (&lt; ${Math.round(js.threshold * 100)}%)${reason}</div>
          </div>${photos}`;
      }

      if (window.loadPeople) window.loadPeople();
    } catch (e) {
      box.className = 'result-box result-bad';
      box.innerHTML = `<div class="result-head"><span class="badge-fail">Error</span><span>${e?.message || 'Network error'}</span></div>`;
    }
  });

  /* -------- People (soft refresh) -------- */
  async function loadPeople() {
    const tbody = document.querySelector('#peopleTable tbody');
    if (!tbody) return;
    tbody.innerHTML = '<tr><td colspan="7">Loading...</td></tr>';
    try {
      const r = await fetch('/api/people'); const js = await r.json();
      if (!js.ok) { tbody.innerHTML = '<tr><td colspan="7">Error</td></tr>'; return; }
      const rows = (js.data || []).map(p => `
        <tr>
          <td>${p.photo ? `<img src="${p.photo}" alt="photo">` : ''}</td>
          <td>${p.name || ''}</td><td>${p.company || ''}</td><td>${p.purpose || ''}</td>
          <td>${p.contact || ''}</td><td>${p.address || ''}</td><td>${p.email || ''}</td>
        </tr>`).join('');
      tbody.innerHTML = rows || '<tr><td colspan="7">No records yet</td></tr>';
    } catch { tbody.innerHTML = '<tr><td colspan="7">Error</td></tr>'; }
  }
  window.loadPeople = loadPeople;

  /* -------- Boot -------- */
  window.addEventListener('load', async () => {
    try {
      await initCamera(); await ensureVideoReady(); await loadPeople();
      setHUD('Center your face inside the oval');
    } catch { alert('Camera access denied or unavailable.'); }
  });
})();
//----- END OF FILE -----//