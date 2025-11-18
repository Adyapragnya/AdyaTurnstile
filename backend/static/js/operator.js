// static/js/operator_dash.js
const $ = (sel) => document.querySelector(sel);
const number = (n) => (n ?? 0).toLocaleString(undefined, { maximumFractionDigits: 2 });

async function getJSON(url, opts) { const r = await fetch(url, opts); let js = null; try { js = await r.json(); } catch { } return { ok: r.ok, status: r.status, data: js }; }

function card(label, value) {
    const div = document.createElement("div");
    div.className = "card kpi";
    div.innerHTML = `<div class="kpi-top"><i class="fa-solid fa-circle-info"></i></div><div class="kpi-title">${label}</div><div class="kpi-value">${value}</div>`;
    return div;
}
function drawLine(canvasSel, labels, data, title) {
    const ctx = $(canvasSel); if (!ctx) return;
    new Chart(ctx, {
        type: "line",
        data: { labels, datasets: [{ label: title, data }] },
        options: {
            responsive: true, maintainAspectRatio: false, tension: .25,
            scales: { y: { beginAtZero: true, ticks: { precision: 0 } } },
            plugins: { legend: { display: true, position: "bottom" } }
        },
    });
}
function fillTable(rows) {
    const tb = $("#tblDevices tbody"); if (!tb) return;
    tb.innerHTML = rows.map(r => `<tr><td data-label="Device">${r.device_name}</td><td data-label="Entry">${number(r.entry)}</td><td data-label="Exit">${number(r.exit)}</td><td data-label="Total"><b>${number(r.total)}</b></td></tr>`).join("");
}

async function fetchToday() {
    let r = await fetch("/operator/api/analytics/today"); const js = await r.json().catch(() => ({}));
    if (!r.ok || js.ok === false) throw new Error(js.error || "Load failed");
    return js;
}

/* groups */
async function listTurnstileGroups() {
    const r = await getJSON("/api/groups?type=turnstile");
    const pick = $("#opGroupPicker"); if (!pick) return;
    pick.innerHTML = `<option value="">-- Select Saved Group --</option>`;
    if (!r.ok || !r.data || r.data.ok === false) return;
    (r.data.data || []).forEach(g => {
        const o = document.createElement("option"); o.value = g._id; o.textContent = g.name; pick.appendChild(o);
    });
}
async function saveTurnstileGroup(name, members) {
    await getJSON("/api/groups", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, type: "turnstile", members }) });
    await listTurnstileGroups();
}
async function applyTurnstileGroup(id) {
    if (!id) return null;
    const r = await getJSON(`/api/analytics/groups/today?group_id=${encodeURIComponent(id)}`);
    if (!r.ok || !r.data || r.data.ok === false) return null;
    return r.data;
}

(async () => {
    try {
        const js = await fetchToday();
        $("#opDate").textContent = js.date || "";

        const s = js.summary || {}, wrap = $("#summary"); wrap.innerHTML = "";
        wrap.append(card("Turnstiles Enabled", number(s.total_turnstiles)));
        wrap.append(card("Devices Connected", number(s.devices_connected)));
        wrap.append(card("Entries Today", number(s.entry_total)));
        wrap.append(card("Exits Today", number(s.exit_total)));
        wrap.append(card("Avg Entry / hr", number(s.avg_entry_per_hour)));
        wrap.append(card("Avg Exit / hr", number(s.avg_exit_per_hour)));

        const H = js.hourly || {};
        drawLine("#chartEntries", H.labels || [], H.entries || [], "Entries");
        drawLine("#chartExits", H.labels || [], H.exits || [], "Exits");

        fillTable(js.per_device || []);

        await listTurnstileGroups();
        $("#opSaveGroup")?.addEventListener("click", () => {
            const name = ($("#opGroupName")?.value || "").trim();
            const members = (js.per_device || []).map(d => String(d.device_id));
            if (!name || !members.length) { alert("Need a name and devices"); return; }
            saveTurnstileGroup(name, members);
            $("#opGroupName").value = "";
        });
        $("#opApplyGroup")?.addEventListener("click", async () => {
            const id = $("#opGroupPicker")?.value; if (!id) return;
            const g = await applyTurnstileGroup(id); if (!g) return;
            drawLine("#chartEntries", g.hourly.labels, g.hourly.entries, "Entries");
            drawLine("#chartExits", g.hourly.labels, g.hourly.exits, "Exits");
        });

    } catch (e) {
        console.error(e);
        const wrap = $("#summary");
        if (wrap) wrap.innerHTML = '<div class="alert error">Failed to load analytics.</div>';
    }
})();
// ----- END OF FILE ----- #