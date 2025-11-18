(async () => {
  const $ = (id) => document.getElementById(id);

  async function fetchToday() {
    // super endpoint
    let r = await fetch("/api/analytics/today");
    if (r.status === 403) {
      r = await fetch("/api/operator/analytics/today");
    }
    const js = await r.json().catch(() => ({}));
    if (!r.ok || js.ok === false) throw new Error(js.error || "Failed");
    return js;
  }


  function number(n) { return (n ?? 0).toLocaleString(); }

  let hourlyChart, deviceChart;

  function renderCards(sum, date) {
    $("dashDate").textContent = date;
    $("kpiTurnstiles").textContent = number(sum.total_turnstiles);
    $("kpiConnected").textContent = number(sum.devices_connected);
    $("kpiEntry").textContent = number(sum.entry_total);
    $("kpiExit").textContent = number(sum.exit_total);
    $("kpiAvgEntry").textContent = sum.avg_entry_per_hour.toFixed(2);
    $("kpiAvgExit").textContent = sum.avg_exit_per_hour.toFixed(2);
  }

  function renderHourly(labels, entries, exits) {
    const ctx = $("#chartHourly");
    if (hourlyChart) hourlyChart.destroy();
    hourlyChart = new Chart(ctx, {
      type: "line",
      data: { labels, datasets: [{ label: "Entry", data: entries }, { label: "Exit", data: exits }] },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        tension: .25,
        scales: { x: { ticks: { maxRotation: 0 } }, y: { beginAtZero: true, precision: 0 } },
        plugins: { legend: { display: true, position: "bottom" } }
      }
    });
  }

  function renderDevices(perDevice) {
    const top = perDevice.slice(0, 8);
    const labels = top.map(d => d.device_name || "Device");
    const totals = top.map(d => d.total || 0);
    const ctx = $("#chartDevices");
    if (deviceChart) deviceChart.destroy();
    deviceChart = new Chart(ctx, {
      type: "bar",
      data: { labels, datasets: [{ label: "Total", data: totals }] },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: { y: { beginAtZero: true, precision: 0 } },
        plugins: { legend: { display: false } }
      }
    });

    // mini table
    const tbl = $("#deviceTable");
    tbl.innerHTML = "";
    perDevice.slice(0, 12).forEach(d => {
      const row = document.createElement("div");
      row.className = "mini-row";
      row.innerHTML = `
        <div class="name">${d.device_name || "Device"}</div>
        <div class="pill">Entry: <b>${number(d.entry)}</b></div>
        <div class="pill">Exit: <b>${number(d.exit)}</b></div>
        <div class="pill">Total: <b>${number(d.total)}</b></div>`;
      tbl.appendChild(row);
    });
  }

  try {
    const data = await fetchToday();
    renderCards(data.summary, data.date);
    renderHourly(data.hourly.labels, data.hourly.entries, data.hourly.exits);
    renderDevices(data.per_device);
  } catch (e) {
    console.error(e);
    alert(e.message || e);
  }
})();
/* End of admin_dash.js */