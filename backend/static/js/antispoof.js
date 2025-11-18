// static/js/antispoof.js
// Browser-only anti-spoof: active (blink/yaw) + passive (depth spread + flicker)

window.AntiSpoof = (() => {
  const MP_BASE = "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@latest/wasm";
  let faceLandmarker = null, filesetResolver = null;

  async function load() {
    if (faceLandmarker) return faceLandmarker;
    const vision = await window.FilesetResolver.forVisionTasks(MP_BASE);
    filesetResolver = vision;
    faceLandmarker = await window.FaceLandmarker.createFromOptions(vision, {
      baseOptions: {
        modelAssetPath: `${MP_BASE}/face_landmarker.task`,
      },
      runningMode: "VIDEO",
      numFaces: 1,
      outputFaceBlendshapes: true,
      outputFacialTransformationMatrixes: true
    });
    return faceLandmarker;
  }

  // Small helpers
  const ts = () => performance.now();
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // Extract simple cues from landmarks
  function cuesFromLandmarks(res) {
    if (!res || !res.faceLandmarks || !res.faceLandmarks[0]) return null;
    const lm = res.faceLandmarks[0]; // 468 points
    const get = i => lm[i];

    // Key indices (MediaPipe FaceMesh):
    // nose tip 1, left eye outer 33, right eye outer 263, chin 152, forehead-ish 10
    const nose = get(1), le = get(33), re = get(263), chin = get(152), brow = get(10);

    // Yaw approx: sign and magnitude based on nose X offset from eye midpoint
    const midEyeX = (le.x + re.x) / 2;
    const yaw = (nose.x - midEyeX); // ~[-0.15, +0.15] typical

    // Pitch approx: nose Y vs mid (chin + brow)
    const midVertY = (chin.y + brow.y) / 2;
    const pitch = (nose.y - midVertY); // positive means down

    // Depth spread: stddev of Z across a subset (face center + contour points)
    const idxSubset = [1, 10, 152, 33, 263, 61, 291, 199, 4, 94, 332];
    const zs = idxSubset.map(i => lm[i].z);
    const meanZ = zs.reduce((a,b)=>a+b,0)/zs.length;
    const varZ = zs.reduce((a,b)=>a+(b-meanZ)*(b-meanZ),0)/zs.length;
    const depthSpread = Math.sqrt(varZ); // real faces show > ~0.010–0.020

    // Blendshapes (blink)
    let blink = 0;
    if (res.faceBlendshapes && res.faceBlendshapes[0]) {
      const cats = res.faceBlendshapes[0].categories;
      const byName = Object.create(null);
      for (const c of cats) byName[c.categoryName] = c.score;
      // Mediapipe names vary; these are common:
      const bl = (byName["eyeBlinkLeft"] ?? 0);
      const br = (byName["eyeBlinkRight"] ?? 0);
      blink = (bl + br) / 2;
    }

    return { yaw, pitch, depthSpread, blink, lm };
  }

  // Fast flicker heuristic: track mean luma over time; strong high-freq variance => screen replay
  function FlickerProbe(samples = 64) {
    const buf = new Float32Array(samples);
    let idx = 0, filled = 0;
    function push(mean) { buf[idx] = mean; idx = (idx+1)%samples; filled = Math.min(filled+1, samples); }
    // crude high-pass: consecutive diffs energy
    function score() {
      if (filled < samples) return 0;
      let e = 0, prev = buf[0];
      for (let i=1;i<samples;i++) { const d = buf[i]-prev; e += d*d; prev = buf[i]; }
      // normalize
      return e / samples;
    }
    return { push, score };
  }

  // Compute frame mean luma from <video> central crop
  function meanLuma(video) {
    const vw = video.videoWidth || 640, vh = video.videoHeight || 480;
    const cw = 160, ch = 160;
    const cx = (vw - cw) >> 1, cy = (vh - ch) >> 1;
    if (!meanLuma._c) {
      const c = document.createElement('canvas');
      c.width = cw; c.height = ch;
      meanLuma._c = c; meanLuma._x = c.getContext('2d', { willReadFrequently: true });
    }
    const c = meanLuma._c, x = meanLuma._x;
    x.drawImage(video, cx, cy, cw, ch, 0, 0, cw, ch);
    const d = x.getImageData(0,0,cw,ch).data;
    let sum = 0;
    for (let i=0;i<d.length;i+=4) {
      // BT.601 luma
      sum += 0.299*d[i] + 0.587*d[i+1] + 0.114*d[i+2];
    }
    return sum / (cw*ch);
  }

  // Active liveness flow
  async function run(video, opts = {}) {
    const {
      durationMs = 4500,
      wantBlink = true,
      wantYaw = true,
      yawTarget = 0.08,     // ~8% of face width left/right
      depthMin = 0.012,     // z spread threshold
      blinkMin = 0.45,      // blendshape blink threshold
      speak = (t)=>{},      // UI hook for prompts
      setHUD = (t)=>{},     // UI hook for HUD text
    } = opts;

    await load();

    const flicker = FlickerProbe(48);
    const t0 = ts();

    // Randomize challenge order to defeat pre-recording
    const acts = [];
    if (wantBlink) acts.push('blink');
    if (wantYaw) acts.push('left', 'right');
    for (let i=acts.length-1;i>0;i--){ const j = Math.floor(Math.random()*(i+1)); [acts[i],acts[j]]=[acts[j],acts[i]]; }

    let stage = 0;
    let sawBlink = false;
    let hitLeft = false, hitRight = false;
    let depthPassFrames = 0;
    const track = []; // store samples for audit/debug

    function promptFor(a){
      const words = a==='blink' ? 'Blink' : (a==='left'?'Turn LEFT':'Turn RIGHT');
      setHUD(`Do: ${words}`); speak(words);
    }
    promptFor(acts[stage]);

    while (ts() - t0 < durationMs) {
      const now = ts();
      const res = faceLandmarker.detectForVideo(video, now);
      if (res) {
        const cues = cuesFromLandmarks(res);
        if (cues) {
          // Depth check
          if (cues.depthSpread >= depthMin) depthPassFrames++;

          // Blink check
          if (acts[stage] === 'blink' && cues.blink >= blinkMin) sawBlink = true;

          // Yaw checks (nose offset sign)
          if (acts[stage] === 'left' && cues.yaw <= -yawTarget) hitLeft = true;
          if (acts[stage] === 'right' && cues.yaw >=  yawTarget) hitRight = true;

          // Advance stage when satisfied
          if (acts[stage] === 'blink' && sawBlink) { stage++; if (stage<acts.length) promptFor(acts[stage]); }
          if (acts[stage] === 'left'  && hitLeft)  { stage++; if (stage<acts.length) promptFor(acts[stage]); }
          if (acts[stage] === 'right' && hitRight) { stage++; if (stage<acts.length) promptFor(acts[stage]); }

          track.push({t: now - t0, yaw: cues.yaw, pitch: cues.pitch, blink: cues.blink, depth: cues.depthSpread});
        }
      }

      // Screen flicker sampling
      try { flicker.push(meanLuma(video)); } catch {}

      await sleep(33); // ~30 fps
    }

    // Aggregate scores
    const depthOk = depthPassFrames > 10;
    const blinkOk = !wantBlink || sawBlink;
    const yawOk   = !wantYaw  || (hitLeft && hitRight);
    const flickerScore = flicker.score();               // higher => more likely screen
    const flickerOk = flickerScore < 22;                // tune after inspecting logs

    // Weighted score
    const liveness_score = (
      (depthOk ? 0.45 : 0) +
      (blinkOk ? 0.20 : 0) +
      (yawOk   ? 0.25 : 0) +
      (flickerOk ? 0.10 : 0)
    );

    const passed = liveness_score >= 0.60;

    return {
      passed,
      liveness_score,
      flags: { depthOk, blinkOk, yawOk, flickerOk, flickerScore },
      acts, track
    };
  }

  return { run, load };
})();
