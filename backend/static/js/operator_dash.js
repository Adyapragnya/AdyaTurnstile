/* static/js/operator_dash.js
   Operator dashboard: KPIs + charts + per-device table + QR scan → entry/exit open
*/
(() => {
    "use strict";

    // ------- DOM helpers -------
    const $id = (id) => document.getElementById(id);
    const qs = (sel, root = document) => root.querySelector(sel);
    const number = (n) => (n ?? 0).toLocaleString();

    const opDateEl = $id("opDate");
    const summaryEl = $id("summary");
    const tblDevicesBody = qs("#tblDevices tbody");

    let lineChart = null;
    let pieChart = null;

    // ------- Backend endpoints -------
    // URL is injected from Flask: window.OP_QR_OPEN_URL = url_for('turn.api_gate_qr_open')
    // Fallback assumes no blueprint prefix.
    const QR_OPEN_URL = (window.OP_QR_OPEN_URL || "/api/gate/qr_open");

    // ------- Fetch helpers -------
    async function getJSON(url, opts = {}) {
        const res = await fetch(url, opts);
        let js = null;
        try {
            js = await res.json();
        } catch (e) {
            throw new Error(`Bad JSON from ${url}`);
        }
        if (!res.ok || js.ok === false) {
            throw new Error(js?.error || `HTTP ${res.status}`);
        }
        return js;
    }

    // ------- Charts + KPIs -------
    function renderSummary(summary = {}) {
        if (!summaryEl) return;

        // Fallback-safe helpers for scanned counts
        const scannedEntryTotal =
            summary.scanned_entry_total ??
            summary.qr_entry_total ??
            summary.qr_entries_total ??
            0;

        const scannedExitTotal =
            summary.scanned_exit_total ??
            summary.qr_exit_total ??
            summary.qr_exits_total ??
            0;

        const rows = [
            ["Total Turnstiles", summary.total_turnstiles],
            ["Devices Connected", summary.devices_connected],
            ["Entries Today", summary.entry_total],
            ["Exits Today", summary.exit_total],
            ["Scanned Entries (QR)", scannedEntryTotal],
            ["Scanned Exits (QR)", scannedExitTotal],
            // ⬆️ avg cards removed
        ];

        summaryEl.innerHTML = rows
            .map(
                ([label, value]) => `
      <div class="card kpi">
        <div class="kpi-title">${label}</div>
        <div class="kpi-value">${number(value)}</div>
      </div>`
            )
            .join("");
    }


    function renderEntriesExitsLine(hourly = {}) {
        const canvas = $id("chartEntriesExits");
        if (!canvas || typeof window.Chart !== "function") return;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;

        if (lineChart) lineChart.destroy();

        const labels = hourly.labels || [];
        const datasets = [];

        // Base totals (all sources combined)
        if (Array.isArray(hourly.entries)) {
            datasets.push({
                label: "Entries (Total)",
                data: hourly.entries,
                borderWidth: 2,
                tension: 0.25,
            });
        }
        if (Array.isArray(hourly.exits)) {
            datasets.push({
                label: "Exits (Total)",
                data: hourly.exits,
                borderWidth: 2,
                tension: 0.25,
            });
        }

        // Scanned / QR-specific series (optional, only if backend provides)
        const scannedEntries =
            hourly.scanned_entries ??
            hourly.qr_entries ??
            hourly.entries_scanned ??
            null;

        const scannedExits =
            hourly.scanned_exits ??
            hourly.qr_exits ??
            hourly.exits_scanned ??
            null;

        if (Array.isArray(scannedEntries)) {
            datasets.push({
                label: "Scanned Entries (QR)",
                data: scannedEntries,
                borderWidth: 2,
                tension: 0.25,
            });
        }

        if (Array.isArray(scannedExits)) {
            datasets.push({
                label: "Scanned Exits (QR)",
                data: scannedExits,
                borderWidth: 2,
                tension: 0.25,
            });
        }

        // If somehow no datasets, don't crash
        if (!datasets.length) return;

        lineChart = new window.Chart(ctx, {
            type: "line",
            data: {
                labels,
                datasets,
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        display: true,
                    },
                },
                scales: {
                    x: {
                        ticks: {
                            maxTicksLimit: 6,
                        },
                    },
                    y: {
                        beginAtZero: true,
                        ticks: {
                            precision: 0,
                        },
                    },
                },
            },
        });
    }

    function renderSummaryPie(summary = {}) {
        const canvas = $id("chartSummary");
        if (!canvas || typeof window.Chart !== "function") return;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;

        if (pieChart) pieChart.destroy();

        const entries = summary.entry_total ?? 0;
        const exits = summary.exit_total ?? 0;
        const total = entries + exits;
        if (!total) {
            pieChart = new window.Chart(ctx, {
                type: "doughnut",
                data: {
                    labels: ["No Data"],
                    datasets: [{ data: [1] }],
                },
                options: { plugins: { legend: { display: false } } },
            });
            return;
        }

        pieChart = new window.Chart(ctx, {
            type: "doughnut",
            data: {
                labels: ["Entry", "Exit"],
                datasets: [
                    {
                        data: [entries, exits],
                    },
                ],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
            },
        });
    }

    function fillTable(rows) {
        if (!tblDevicesBody) return;
        if (!Array.isArray(rows) || !rows.length) {
            tblDevicesBody.innerHTML =
                '<tr><td colspan="5" class="muted small">No data for today.</td></tr>';
            return;
        }

        tblDevicesBody.innerHTML = rows
            .map((r) => {
                //  FIX: be flexible about the field name coming from backend
                const id =
                    r.turnstile_id || // e.g. aggregated as turnstile_id
                    r.device_id ||    // older naming
                    r._id ||          // if you just send _id
                    "";

                const name = r.device_name || r.name || "Device";

                return `
        <tr>
          <td>${name}</td>
          <td>${number(r.entry)}</td>
          <td>${number(r.exit)}</td>
          <td>${number(r.total)}</td>
          <td>
            <button
              type="button"
              class="btn-scan-qr btn btn-sm"
              data-device-id="${id}"
              data-device-name="${name}"
            >
              Scan QR
            </button>
          </td>
        </tr>`;
            })
            .join("");

        tblDevicesBody
            .querySelectorAll(".btn-scan-qr")
            .forEach((btn) =>
                btn.addEventListener("click", () => {
                    const id = btn.getAttribute("data-device-id") || "";
                    const name = btn.getAttribute("data-device-name") || "";
                    console.log("Scan QR for device:", { id, name }); // debug
                    openQrModal(id, name);
                })
            );
    }


    async function loadToday() {
        try {
            const js = await getJSON("/operator/api/analytics/today");
            if (opDateEl && js.date) opDateEl.textContent = js.date;
            renderSummary(js.summary || {});
            renderEntriesExitsLine(js.hourly || {});
            renderSummaryPie(js.summary || {});
            fillTable(js.per_device || []);
        } catch (err) {
            console.error("operator analytics failed:", err);
            if (summaryEl) {
                summaryEl.innerHTML =
                    '<div class="muted small">Failed to load analytics.</div>';
            }
        }
    }

    // ------- QR scan modal + camera -------
    const qrModal = $id("qrModal");
    const qrVideo = $id("qrVideo");
    const qrCanvas = $id("qrCanvas");
    const qrDeviceLabel = $id("qrDeviceLabel");
    const qrDeviceIdInput = $id("qrDeviceId");
    const qrStatus = $id("qrStatus");
    const qrForm = $id("qrForm");
    const qrMode = $id("qrMode");
    const qrCloseBtn = $id("qrClose");
    const qrValueInput = $id("qrValue");
    const qrPersonBox = $id("qrPerson");
    const qrPersonName = $id("qrPersonName");
    const qrPersonCompany = $id("qrPersonCompany");
    const qrPersonContact = $id("qrPersonContact");

    let qrStream = null;
    let qrScanning = false;

    function openQrModal(deviceId, deviceName) {
        if (!qrModal) return;
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            alert("Camera not supported in this browser.");
            return;
        }
        qrDeviceLabel.textContent = deviceName || deviceId;
        if (qrDeviceIdInput) qrDeviceIdInput.value = deviceId || "";
        if (qrValueInput) qrValueInput.value = "";
        if (qrPersonBox) qrPersonBox.style.display = "none";
        if (qrForm) qrForm.style.display = "none";
        if (qrStatus) {
            qrStatus.textContent =
                "Starting camera… Allow access and place the QR in front of the camera.";
        }
        qrModal.removeAttribute("hidden");
        startCamera();
    }

    function closeQrModal() {
        stopCamera();
        if (qrModal) qrModal.setAttribute("hidden", "hidden");
    }

    function stopCamera() {
        qrScanning = false;
        if (qrStream) {
            qrStream.getTracks().forEach((t) => t.stop());
            qrStream = null;
        }
        if (qrVideo) qrVideo.srcObject = null;
    }

    async function startCamera() {
        if (!qrVideo || !qrCanvas) return;
        try {
            qrStream = await navigator.mediaDevices.getUserMedia({
                video: { facingMode: "environment" },
            });
            qrVideo.srcObject = qrStream;
            qrVideo.setAttribute("playsinline", "true");
            await qrVideo.play().catch(() => { });
            qrScanning = true;
            if (qrStatus) {
                qrStatus.textContent = "Scanning… Hold the QR steady.";
            }
            window.requestAnimationFrame(tickScan);
        } catch (err) {
            console.error("camera error:", err);
            if (qrStatus) {
                qrStatus.textContent = "Camera error. Check permissions.";
            }
        }
    }

    function tickScan() {
        if (!qrScanning || !qrVideo || !qrCanvas) return;
        if (qrVideo.readyState !== qrVideo.HAVE_ENOUGH_DATA) {
            window.requestAnimationFrame(tickScan);
            return;
        }

        const width = qrVideo.videoWidth;
        const height = qrVideo.videoHeight;
        if (!width || !height) {
            window.requestAnimationFrame(tickScan);
            return;
        }

        qrCanvas.width = width;
        qrCanvas.height = height;
        const ctx = qrCanvas.getContext("2d");
        if (!ctx) {
            window.requestAnimationFrame(tickScan);
            return;
        }
        ctx.drawImage(qrVideo, 0, 0, width, height);
        const imgData = ctx.getImageData(0, 0, width, height);

        const hasJsQR = typeof window.jsQR === "function";
        if (!hasJsQR) {
            if (qrStatus) {
                qrStatus.textContent =
                    "QR library not loaded. Check network and refresh.";
            }
            return;
        }

        const code = window.jsQR(imgData.data, imgData.width, imgData.height);
        if (code && code.data) {
            console.log("DECODED QR:", JSON.stringify(code.data));
            onQrDecoded(code.data);
            return;
        }
        window.requestAnimationFrame(tickScan);
    }

    function onQrDecoded(value) {
        qrScanning = false;
        stopCamera();
        const qr = (value || "").trim();
        if (qrStatus) {
            qrStatus.textContent = `QR: ${qr || "(empty)"}`;
        }
        if (qrValueInput) qrValueInput.value = qr;
        if (!qr) return;
        lookupPersonByQr(qr);
    }

    function setPersonInfo(person) {
        if (!qrPersonBox) return;
        qrPersonName.textContent = person?.name || "";
        qrPersonCompany.textContent = person?.company || "";
        qrPersonContact.textContent = person?.contact || "";
        qrPersonBox.style.display = "block";
    }

    async function lookupPersonByQr(qr) {
        if (qrStatus) qrStatus.textContent = "Looking up person…";

        try {
            const res = await fetch("/operator/api/qr_lookup", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ qr }),
            });

            let js = {};
            try {
                js = await res.json();
            } catch (e) {
                js = {};
            }

            // Case 1: QR not registered in DB
            if (res.status === 404) {
                if (qrStatus) {
                    qrStatus.textContent =
                        js.error || "QR not linked to any person.";
                }
                if (qrForm) qrForm.style.display = "none";

                // resume scanning so operator can try another QR
                qrScanning = true;
                startCamera();
                return;
            }

            // Case 2: some other server error
            if (!res.ok || js.ok === false) {
                if (qrStatus) {
                    qrStatus.textContent =
                        js.error || `QR lookup failed (HTTP ${res.status}).`;
                }
                if (qrForm) qrForm.style.display = "none";

                // small delay then re-scan
                setTimeout(() => {
                    qrScanning = true;
                    startCamera();
                }, 1500);
                return;
            }

            // Case 3: success, person found
            if (js.person) {
                setPersonInfo(js.person);
                if (qrStatus) {
                    qrStatus.textContent =
                        "QR matched. Choose Entry or Exit and click Open Gate.";
                }
                if (qrForm) qrForm.style.display = "block";
                // Note: we KEEP camera stopped here, waiting for form submit
                return;
            }

            // Case 4: no person in payload even though response is ok
            if (qrStatus) qrStatus.textContent = "QR not linked to any person.";
            if (qrForm) qrForm.style.display = "none";
            qrScanning = true;
            startCamera();
        } catch (err) {
            console.error("qr lookup failed:", err);
            if (qrStatus) qrStatus.textContent = "QR lookup failed (network).";
            if (qrForm) qrForm.style.display = "none";

            // re-start scanning on network error too
            setTimeout(() => {
                qrScanning = true;
                startCamera();
            }, 1500);
        }
    }

    // Form submit → open gate via backend
    if (qrForm) {
        qrForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            const qr = (qrValueInput?.value || "").trim();
            const mode = (qrMode?.value || "entry").toLowerCase();
            const turnstileId = (qrDeviceIdInput?.value || "").trim();

            if (!qr || !turnstileId) {
                if (qrStatus) qrStatus.textContent = "Missing QR or device id.";
                return;
            }

            if (qrStatus) qrStatus.textContent = "Opening gate…";
            const btn = qrForm.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;

            try {
                const res = await fetch(QR_OPEN_URL, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        qr,
                        mode,
                        turnstile_id: turnstileId,
                    }),
                });

                let js = {};
                try {
                    js = await res.json();
                } catch (e) {
                    js = {};
                }

                // inside qrForm submit handler, where you already have:
                if (!res.ok || js.ok === false) {
                    const msg =
                        (js.turnstile && js.turnstile.error) ||
                        js.error ||
                        `Failed to open gate (HTTP ${res.status}).`;
                    if (qrStatus) qrStatus.textContent = msg;
                    console.error("qr_open error:", res.status, js); //  add this
                    return;
                }


                const opened =
                    !!js.opened || !!(js.turnstile && js.turnstile.gate_opened);

                if (opened) {
                    if (qrStatus) qrStatus.textContent = "Gate opened.";
                    setTimeout(loadToday, 1000);
                    setTimeout(closeQrModal, 800);
                } else {
                    const msg =
                        (js.turnstile && js.turnstile.error) ||
                        js.error ||
                        "Could not open gate.";
                    if (qrStatus) qrStatus.textContent = msg;
                }
            } catch (err) {
                console.error("qr open failed:", err);
                if (qrStatus) qrStatus.textContent =
                    "Failed to open gate (network).";
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    }

    if (qrCloseBtn) {
        qrCloseBtn.addEventListener("click", closeQrModal);
    }
    if (qrModal) {
        qrModal.addEventListener("click", (e) => {
            if (e.target === qrModal) closeQrModal();
        });
    }
    window.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && qrModal && !qrModal.hasAttribute("hidden")) {
            closeQrModal();
        }
    });

    // ------- Init -------
    document.addEventListener("DOMContentLoaded", () => {
        loadToday();
        setInterval(loadToday, 60 * 1000);
    });
})();
// end of operator_dash.js
