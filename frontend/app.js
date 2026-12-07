"use strict";

const API = window.FRE_API_BASE || "";
const NODES = ["assess", "reroute", "verify", "brief"];
const SEVERITY_TONE = { LOW: "good", MODERATE: "warning", HIGH: "serious", CRITICAL: "critical" };
const DECISION_TONE = { REROUTE: "good", HOLD: "warning", ESCALATE: "critical" };

const state = { incident: null, busy: false, epoch: null };

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function usd(value, signed = false) {
  if (value === null || value === undefined) return "--";
  const abs = Math.abs(value);
  const text = abs >= 1e6 ? `${(abs / 1e6).toFixed(2)}M` : abs >= 1e4 ? `${(abs / 1e3).toFixed(1)}K` : abs.toFixed(0);
  const sign = value < 0 ? "-" : signed && value > 0 ? "+" : "";
  return `${sign}USD ${text}`;
}

function minutes(value) {
  if (value === null || value === undefined) return "--";
  const sign = value < 0 ? "-" : "";
  const abs = Math.abs(value);
  const h = Math.floor(abs / 60);
  const m = abs % 60;
  return h ? `${sign}${h}h ${String(m).padStart(2, "0")}m` : `${sign}${m}m`;
}

function zulu(iso) {
  if (!iso) return "--";
  const d = new Date(iso);
  const day = String(d.getUTCDate()).padStart(2, "0");
  return `${day} ${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")}Z`;
}

const path = (hops) => (hops && hops.length ? hops.map(esc).join(" &gt; ") : '<span class="muted">unassigned</span>');

async function api(method, url, body) {
  const response = await fetch(API + url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(typeof detail.detail === "string" ? detail.detail : `${method} ${url} failed (${response.status})`);
  }
  return response.json();
}

function setBusy(busy) {
  state.busy = busy;
  document.querySelectorAll(".scenario, #custom-form button, #replan-btn").forEach((el) => { el.disabled = busy; });
}

function logEvent(name, payload) {
  const list = $("events");
  const item = document.createElement("li");
  const summary = payload.trace ? payload.trace.summary : payload.incident_id || payload.sim_time || "";
  item.innerHTML = `<span class="muted">${esc(zulu(payload.emitted_at))}</span> <span class="ev-name">${esc(name)}</span> ${esc(summary)}`;
  item.title = `${name} ${summary}`;
  list.prepend(item);
  while (list.children.length > 150) list.lastChild.remove();
}

function resetPipeline() {
  document.querySelectorAll("#pipeline li").forEach((li) => {
    li.className = "";
    li.querySelector(".detail").textContent = "";
  });
  $("pipeline").querySelector('[data-node="assess"]').classList.add("running");
}

function markNode(node, trace) {
  const key = node === "hold" ? "reroute" : node === "repair" ? "verify" : node;
  const li = $("pipeline").querySelector(`[data-node="${key}"]`);
  if (!li) return;
  li.classList.remove("running");
  li.classList.add(node === "hold" ? "skipped" : "done");
  li.querySelector(".detail").textContent = node === "hold" ? "held: below threshold" : `${trace.duration_ms.toFixed(0)} ms | ${trace.summary}`;
  const next = NODES[NODES.indexOf(key) + 1];
  if (next) {
    const nextLi = $("pipeline").querySelector(`[data-node="${next}"]`);
    if (!nextLi.classList.contains("done")) nextLi.classList.add("running");
  }
}

function badge(el, label, tone) {
  el.hidden = false;
  el.className = `badge ${tone}`;
  el.textContent = label;
}

function renderIncident(report) {
  state.incident = report;
  const hubs = [...new Set(report.disruptions.map((d) => d.hub))].join(", ");
  $("incident-title").textContent = `${report.incident_id} | ${hubs}`;
  badge($("decision-badge"), report.decision, DECISION_TONE[report.decision] || "");
  $("accept-btn").hidden = report.decision !== "REROUTE";
  $("accept-btn").disabled = false;
  $("accept-btn").textContent = "Accept reroute";

  document.querySelectorAll("#pipeline li").forEach((li) => li.classList.remove("running"));
  for (const entry of report.trace) markNode(entry.node, entry);
  $("pipeline").querySelectorAll("li").forEach((li) => li.classList.remove("running"));

  const sev = report.severity;
  $("kpi-severity").innerHTML = `<span class="badge ${SEVERITY_TONE[sev.level]}">${esc(sev.level)}</span> ${sev.score.toFixed(1)}`;
  $("kpi-severity-sub").textContent = `${(sev.sla_risk_ratio * 100).toFixed(1)}% express revenue at risk, ${sev.affected_awbs.length} AWB affected`;

  const cmp = report.comparison;
  if (cmp) {
    const cost = $("kpi-cost");
    cost.textContent = usd(cmp.cost_delta_usd, true);
    cost.className = `tile-value ${cmp.cost_delta_usd < 0 ? "delta-good" : cmp.cost_delta_usd > 0 ? "delta-bad" : ""}`;
    $("kpi-cost-sub").textContent = `${usd(cmp.original_route.total_cost_usd)} to ${usd(cmp.rerouted_path.total_cost_usd)}`;
    const time = $("kpi-time");
    time.textContent = minutes(cmp.time_saved_minutes);
    time.className = `tile-value ${cmp.time_saved_minutes > 0 ? "delta-good" : cmp.time_saved_minutes < 0 ? "delta-bad" : ""}`;
    $("kpi-time-sub").textContent = `${cmp.original_route.breached_awbs.length} late before, ${cmp.rerouted_path.breached_awbs.length} after`;
    $("kpi-solver").textContent = `${cmp.solver_execution_ms.toFixed(0)} ms`;
    $("kpi-solver-sub").textContent = cmp.solver_status;
    renderComparison(cmp);
  } else {
    for (const id of ["kpi-cost", "kpi-time", "kpi-solver"]) { $(id).textContent = "--"; $(id).className = "tile-value"; }
    $("kpi-cost-sub").textContent = "no re-solve: plan held";
    $("kpi-time-sub").textContent = "summed across waybills";
    $("kpi-solver-sub").textContent = "not invoked";
    $("compare-units").innerHTML = '<tr><td colspan="7" class="muted">Exposure below reroute threshold; incumbent plan held.</td></tr>';
    $("waybills").innerHTML = "";
    $("waybill-sub").textContent = "";
  }

  const brief = report.brief;
  $("brief").hidden = false;
  $("brief-headline").textContent = brief.headline;
  $("brief-body").textContent = brief.body;
  $("brief-actions").innerHTML = brief.actions.map((a) => `<li>${esc(a)}</li>`).join("");
  $("brief-by").textContent = `generated by ${brief.generated_by}`;

  const findings = report.verification ? report.verification.violations : [];
  $("findings").innerHTML = report.verification
    ? (findings.length
      ? findings.map((v) => `<li><span class="badge ${v.severity === "BLOCKING" ? "critical" : "warning"}">${esc(v.severity)}</span> ${esc(v.code)} ${esc(v.hub || "")} ${esc(v.awb || v.unit_id || "")}<div class="muted">${esc(v.detail)}</div></li>`).join("")
      : `<li><span class="badge good">PASS</span> ${report.verification.checked_legs} legs, ${report.verification.checked_waybills} waybills checked</li>`)
    : '<li class="muted">Not run: plan held.</li>';
}

function renderComparison(cmp) {
  const original = Object.fromEntries(cmp.original_route.routes.map((r) => [r.unit_id, r]));
  const rerouted = Object.fromEntries(cmp.rerouted_path.routes.map((r) => [r.unit_id, r]));
  const units = [...new Set([...Object.keys(original), ...Object.keys(rerouted)])].sort();
  $("compare-units").innerHTML = units.map((unit) => {
    const before = original[unit];
    const after = rerouted[unit];
    const ref = after || before;
    const changed = !before || !after || before.stops.join() !== after.stops.join() || before.departs_at !== after.departs_at;
    return `<tr class="${changed ? "changed" : ""}">
      <td class="mono">${esc(unit)}</td><td>${esc(ref.equipment)}</td>
      <td class="path">${before ? path(before.stops) : '<span class="muted">not flown</span>'}<div class="muted small">${before ? "dep " + zulu(before.departs_at) : ""}</div></td>
      <td class="path">${after ? path(after.stops) : '<span class="muted">stood down</span>'}<div class="muted small">${after ? "dep " + zulu(after.departs_at) : ""}</div></td>
      <td class="num mono">${after ? after.load_kg.toLocaleString() : "--"}</td>
      <td class="num mono">${after ? (after.utilisation * 100).toFixed(0) + "%" : "--"}</td>
      <td class="num mono">${before ? before.operating_cost_usd.toLocaleString(undefined, { maximumFractionDigits: 0 }) : "--"} / ${after ? after.operating_cost_usd.toLocaleString(undefined, { maximumFractionDigits: 0 }) : "--"}</td>
    </tr>`;
  }).join("");
  $("compare-sub").textContent = `objective ${cmp.objective_value.toLocaleString()} | ${Object.keys(cmp.unroutable).length} unroutable`;

  const rows = [...cmp.shipments].sort((a, b) =>
    (b.original_lateness_minutes - b.rerouted_lateness_minutes) - (a.original_lateness_minutes - a.rerouted_lateness_minutes)
    || Number(b.changed) - Number(a.changed));
  const changed = rows.filter((r) => r.changed).length;
  $("waybill-sub").textContent = `${changed} of ${rows.length} change unit or path`;
  $("waybills").innerHTML = rows.map((r) => {
    const delta = r.rerouted_penalty_usd - r.original_penalty_usd;
    const moved = r.changed || r.original_lateness_minutes !== r.rerouted_lateness_minutes;
    return `<tr class="${moved ? "changed" : ""}">
      <td class="mono">${esc(r.awb)}</td><td class="small">${esc(r.service_level)}</td>
      <td class="path">${path(r.original_path)}</td><td class="path">${path(r.rerouted_path)}</td>
      <td class="num mono">${minutes(r.original_lateness_minutes)}</td>
      <td class="num mono">${minutes(r.rerouted_lateness_minutes)}</td>
      <td class="num mono ${delta < 0 ? "delta-good" : delta > 0 ? "delta-bad" : ""}">${delta === 0 ? "0" : delta.toLocaleString(undefined, { maximumFractionDigits: 0, signDisplay: "always" })}</td>
    </tr>`;
  }).join("");
}

async function loadPlan() {
  const plan = await api("GET", "/api/plan");
  state.epoch = plan.epoch;
  const ev = plan.evaluation;
  $("plan-sub").textContent = `${plan.manifest.length} AWB | epoch ${zulu(plan.epoch)} | ${usd(ev.total_cost_usd)} | ${ev.breached_awbs.length} late`;
  $("plan-units").innerHTML = ev.routes.map((r) => `<tr>
    <td class="mono">${esc(r.unit_id)}</td><td>${esc(r.equipment)}</td><td class="path">${path(r.stops)}</td>
    <td class="mono">${zulu(r.departs_at)}</td><td class="mono">${zulu(r.last_arrival_at)}</td>
    <td class="num mono">${r.awbs.length}</td><td class="num mono">${(r.utilisation * 100).toFixed(0)}%</td></tr>`).join("");
}

async function loadIncidents() {
  const incidents = await api("GET", "/api/incidents?limit=20");
  $("incidents").innerHTML = incidents.length ? incidents.map((i) => `<li data-id="${esc(i.incident_id)}">
      <div class="row"><span class="mono">${esc(i.incident_id)}</span><span class="badge ${DECISION_TONE[i.decision] || ""}">${esc(i.decision)}</span></div>
      <div class="row small muted"><span>${esc(i.hubs.join(", "))} | ${esc(i.severity)}</span><span class="mono">${usd(i.cost_delta_usd, true)} | ${minutes(i.time_saved_minutes)}</span></div>
    </li>`).join("") : '<li class="muted">No incidents yet.</li>';
}

function renderTelemetry(observations, simTime) {
  if (simTime) $("sim-clock").textContent = zulu(simTime);
  $("telemetry").innerHTML = observations.map((o) => {
    const tone = o.visibility_m < 150 ? "critical" : o.visibility_m < 550 ? "serious" : o.condition_code < 300 ? "warning" : "";
    return `<tr><td class="mono">${esc(o.hub)}</td>
      <td class="num mono">${tone ? `<span class="badge ${tone}">${o.visibility_m}</span>` : o.visibility_m}</td>
      <td class="num mono">${o.wind_speed_mps.toFixed(0)}</td><td>${esc(o.condition)}</td>
      <td class="muted small">${o.source === "openweathermap" ? "OWM" : "clim"}</td></tr>`;
  }).join("");
}

async function runTriage(request) {
  if (state.busy) return;
  setBusy(true);
  resetPipeline();
  try {
    const report = await request();
    renderIncident(report);
    await loadIncidents();
  } catch (error) {
    logEvent("client.error", { summary: error.message, emitted_at: new Date().toISOString(), incident_id: error.message });
  } finally {
    setBusy(false);
  }
}

function connectStream() {
  const source = new EventSource(`${API}/api/events`);
  const chip = $("chip-stream");
  source.onopen = () => { chip.classList.add("live"); chip.lastElementChild.textContent = "stream live"; };
  source.onerror = () => { chip.classList.remove("live"); chip.lastElementChild.textContent = "reconnecting"; };
  const handlers = {
    "telemetry.tick": (p) => renderTelemetry(p.observations, p.sim_time),
    "incident.opened": () => { if (!state.busy) resetPipeline(); },
    "triage.assess": (p) => markNode("assess", p.trace),
    "triage.reroute": (p) => markNode("reroute", p.trace),
    "triage.hold": (p) => markNode("hold", p.trace),
    "triage.verify": (p) => markNode("verify", p.trace),
    "triage.repair": (p) => markNode("repair", p.trace),
    "triage.brief": (p) => markNode("brief", p.trace),
    "incident.closed": (p) => { if (!state.busy) { renderIncident(p); loadIncidents(); } },
    "plan.adopted": () => loadPlan(),
    "plan.rebuilt": () => loadPlan(),
  };
  for (const [name, handler] of Object.entries(handlers)) {
    source.addEventListener(name, (message) => {
      const payload = JSON.parse(message.data);
      if (name !== "telemetry.tick") logEvent(name, payload);
      handler(payload);
    });
  }
}

async function init() {
  const health = await api("GET", "/healthz");
  $("gateway").textContent = health.gateway;
  $("chip-brief").textContent = `brief: ${health.brief_writer}`;
  $("chip-weather").textContent = `wx: ${health.weather_source}`;
  $("chip-store").textContent = `ledger: ${health.incident_store}`;

  const [scenarios, network, telemetry] = await Promise.all([
    api("GET", "/api/scenarios"), api("GET", "/api/network"), api("GET", "/api/telemetry"),
  ]);
  $("scenarios").innerHTML = scenarios.map((s) => `<li><button class="scenario" data-key="${esc(s.key)}">
      <span class="hub">${esc(s.hub)}</span><span class="title">${esc(s.title)}</span>
      <span class="meta">${esc(s.kind)} T+${s.start_offset_hours}h ${s.duration_hours}h</span></button></li>`).join("");
  $("hub-select").innerHTML = network.hubs.map((h) => `<option value="${esc(h.iata)}">${esc(h.iata)} ${esc(h.name)}</option>`).join("");
  $("autopilot").checked = telemetry.autopilot;
  renderTelemetry(telemetry.observations, telemetry.sim_time);

  $("scenarios").addEventListener("click", (event) => {
    const button = event.target.closest(".scenario");
    if (button) runTriage(() => api("POST", `/api/scenarios/${button.dataset.key}/inject`));
  });
  $("custom-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    const body = {
      hub: form.get("hub"), kind: form.get("kind"),
      start_offset_hours: Number(form.get("start_offset_hours")),
      duration_hours: Number(form.get("duration_hours")),
      added_dwell_minutes: Number(form.get("added_dwell_minutes")),
      clearance_delay_minutes: Number(form.get("clearance_delay_minutes")),
      closes_hub: form.get("closes_hub") === "on",
      narrative: "operator entry",
    };
    runTriage(() => api("POST", "/api/disruptions", body));
  });
  $("accept-btn").addEventListener("click", async () => {
    if (!state.incident) return;
    $("accept-btn").disabled = true;
    try {
      await api("POST", `/api/incidents/${state.incident.incident_id}/accept`);
      $("accept-btn").textContent = "Reroute adopted";
    } catch (error) {
      $("accept-btn").textContent = "Superseded";
    }
  });
  $("replan-btn").addEventListener("click", async () => {
    setBusy(true);
    try { await api("POST", "/api/plan/rebuild", { shipments: 60, seed: Math.floor(Math.random() * 1000) }); }
    finally { setBusy(false); }
  });
  $("autopilot").addEventListener("change", (event) => api("POST", "/api/telemetry/autopilot", { enabled: event.target.checked }));
  $("incidents").addEventListener("click", async (event) => {
    const item = event.target.closest("li[data-id]");
    if (item) renderIncident(await api("GET", `/api/incidents/${item.dataset.id}`));
  });

  await Promise.all([loadPlan(), loadIncidents()]);
  connectStream();
}

init().catch((error) => {
  $("incident-title").textContent = `Backend unreachable: ${error.message}`;
});
