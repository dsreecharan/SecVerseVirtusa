"use strict";

const form = document.querySelector("#signin");
const tokenField = document.querySelector("#token");
const sessionBar = document.querySelector("#session-bar");
const rolePill = document.querySelector("#role-pill");
const pageTitle = document.querySelector("#page-title");
const pageSubtitle = document.querySelector("#page-subtitle");
const statusNode = document.querySelector("#status");

// Hospital dashboard elements
const hospitalDash = document.querySelector("#hospital-dashboard");
const hospitalName = document.querySelector("#hospital-name");
const hospitalMode = document.querySelector("#hospital-mode");
const transfersNode = document.querySelector("#transfers");
const chartSection = document.querySelector("#chart-section");
const chartsNode = document.querySelector("#charts");
const chartDetail = document.querySelector("#chart-detail");
const chartDetailTitle = document.querySelector("#chart-detail-title");
const chartDetailMeta = document.querySelector("#chart-detail-meta");
const chartDetailBody = document.querySelector("#chart-detail-body");
const hospSearch = document.querySelector("#hosp-search");

// Operator dashboard elements
const operatorDash = document.querySelector("#operator-dashboard");
const opSearch = document.querySelector("#op-search");
const opMapStyle = document.querySelector("#op-map-style");
const opToggleCad = document.querySelector("#op-toggle-cad");
const opCallDetail = document.querySelector("#op-call-detail");
const opEncounterSelect = document.querySelector("#op-encounter");
const opFacilitySelect = document.querySelector("#op-facility");
const cadCanvas = document.querySelector("#cad-map");
const mapHud = document.querySelector("#map-hud");

let token = "";
let sessionInfo = null;
let busy = false;
let pollTimer = null;
let hospFilter = "all";
let latestHospitalData = null;

// Operator local UI & map state
let opState = null;
let selectedCallId = null;
let selectedHospitalId = null;
let mapStyle = "street";
let mapZoom = 13;
let viewLat = 17.4425;
let viewLon = 78.3845;
let mapInitializedCenter = false;
let dragOrigin = null;
const tileBitmaps = new Map();
const tilePending = new Set();

const STATE_LABELS = {
    awaiting_request: "Waiting for hospital pull request",
    consent_requested: "Waiting for responder consent approval",
    available: "Available for hospital retrieval",
    retrieved: "Retrieved · awaiting chart import / ack",
    accepted: "Accepted & acknowledged by hospital",
};

function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
}

async function api(path, body, method = null) {
    const headers = {Authorization: "Bearer " + token};
    const options = {headers, cache: "no-store", signal: AbortSignal.timeout(10000)};
    if (body !== undefined) {
        headers["Content-Type"] = "application/json";
        options.method = method || "POST";
        options.body = JSON.stringify(body);
    } else if (method) {
        options.method = method;
    }
    const resp = await fetch(path, options);
    if (!resp.ok) {
        let message = "HTTP " + resp.status;
        try {
            const err = await resp.json();
            if (err.error) message = err.error;
        } catch (_) {}
        throw new Error(message);
    }
    return resp;
}

async function download(resp, filename) {
    const url = URL.createObjectURL(await resp.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function run(fn, silent = false) {
    if (busy) return;
    busy = true;
    if (!silent) statusNode.textContent = "";
    const controls = silent ? [] : Array.from(document.querySelectorAll("button"));
    controls.forEach(b => { b.disabled = true; });
    try {
        await fn();
    } catch (error) {
        statusNode.textContent = error.message;
    } finally {
        busy = false;
        controls.forEach(b => { b.disabled = false; });
    }
}

async function signIn() {
    sessionInfo = await (await api("/api/session")).json();
    form.hidden = true;
    sessionBar.hidden = false;
    if (sessionInfo.role === "operator") {
        hospitalDash.hidden = true;
        operatorDash.hidden = false;
        pageTitle.textContent = "112 Operator Dispatch & Transfer Control";
        pageSubtitle.textContent = "RBAC Role: Operator · Live emergency CAD & clinical handover routing";
        rolePill.textContent = "ROLE · OPERATOR";
        await loadOperator();
        startPolling(2000);
    } else {
        operatorDash.hidden = true;
        hospitalDash.hidden = false;
        pageTitle.textContent = "Hospital Dashboard";
        pageSubtitle.textContent = "RBAC Role: Hospital Staff · Incoming ambulance clinical handovers";
        rolePill.textContent = "ROLE · HOSPITAL STAFF (" + sessionInfo.mode.toUpperCase() + ")";
        await loadHospital();
        startPolling(4000);
    }
}

function startPolling(ms) {
    stopPolling();
    pollTimer = setInterval(() => {
        if (!token || busy) return;
        run(async () => {
            if (sessionInfo && sessionInfo.role === "operator") await loadOperator();
            else if (sessionInfo && sessionInfo.role === "hospital") await loadHospital();
        }, true);
    }, ms);
}

function stopPolling() {
    if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
    }
}

function signOut() {
    stopPolling();
    token = "";
    sessionInfo = null;
    opState = null;
    latestHospitalData = null;
    mapInitializedCenter = false;
    hospitalDash.hidden = true;
    operatorDash.hidden = true;
    sessionBar.hidden = true;
    chartDetail.hidden = true;
    form.hidden = false;
    pageTitle.textContent = "Hospital Dashboard";
    pageSubtitle.textContent = "ABDM / FHIR handover exchange & 112 operator control";
    statusNode.textContent = "";
    tokenField.focus();
}

/* ── HOSPITAL STAFF DASHBOARD ─────────────────────────────────────────────── */

async function loadHospital() {
    latestHospitalData = await (await api("/api/inbox")).json();
    renderHospital();
}

function renderHospital() {
    if (!latestHospitalData) return;
    const data = latestHospitalData;
    hospitalName.textContent = data.hospital;
    hospitalMode.textContent = data.mode === "fhir"
        ? "ABDM / FHIR R4 clinical document import with verified consent"
        : "Direct PDF handover download with local HMIS manual chart receipt";

    const list = data.transfers;
    document.querySelector("#kpi-hosp-total").textContent = String(list.length);
    document.querySelector("#kpi-hosp-ready").textContent = String(
        list.filter(t => ["awaiting_request", "available", "retrieved"].includes(t.state)).length
    );
    document.querySelector("#kpi-hosp-consent").textContent = String(
        list.filter(t => t.state === "consent_requested").length
    );
    document.querySelector("#kpi-hosp-accepted").textContent = String(
        list.filter(t => t.state === "accepted").length
    );

    const query = hospSearch.value.trim().toLowerCase();
    const filtered = list.filter(t => {
        if (hospFilter === "pending" && t.state === "accepted") return false;
        if (hospFilter === "accepted" && t.state !== "accepted") return false;
        if (query && !t.encounter.toLowerCase().includes(query)
            && !(t.receipt || "").toLowerCase().includes(query)) return false;
        return true;
    });

    transfersNode.replaceChildren(...filtered.map(t => hospitalTransferCard(t, data.mode)));
    if (!filtered.length) transfersNode.append(el("p", "No handovers match the current filter.", "muted"));

    chartsNode.replaceChildren(...data.charts.map(chart => {
        const card = document.createElement("article");
        card.append(el("h3", chart.reference));
        card.append(el("p", "Encounter " + chart.encounter + " · Document " + chart.document_id + " · Imported " + chart.imported, "muted"));
        const actions = el("div", null, "controls");
        const viewBtn = el("button", "Inspect structured chart", "primary");
        viewBtn.type = "button";
        viewBtn.addEventListener("click", () => run(() => openChartDetail(chart.encounter)));
        const dlBtn = el("button", "Download FHIR JSON");
        dlBtn.type = "button";
        dlBtn.addEventListener("click", () => run(async () => {
            await download(await api("/api/charts/" + chart.encounter), "imported-handover.fhir.json");
        }));
        actions.append(viewBtn, dlBtn);
        card.append(actions);
        return card;
    }));
    chartSection.hidden = !data.charts.length;
}

function hospitalTransferCard(transfer, mode) {
    const item = document.createElement("article");
    item.append(el("h3", "Encounter " + transfer.encounter));
    item.append(el("p", (STATE_LABELS[transfer.state] || transfer.state) + " · Version " + transfer.version, "muted"));

    const stepper = el("div", null, "stepper");
    const steps = mode === "fhir"
        ? [["awaiting_request", "Assigned"], ["consent_requested", "Consent"], ["available", "Available"], ["retrieved", "Retrieved"], ["accepted", "Imported"]]
        : [["available", "Available"], ["retrieved", "Downloaded"], ["accepted", "Acknowledged"]];
    const currentIdx = steps.findIndex(s => s[0] === transfer.state);
    steps.forEach((s, idx) => {
        const cls = idx < currentIdx || transfer.state === "accepted" ? "step done"
            : idx === currentIdx ? "step active" : "step";
        stepper.append(el("span", s[1], cls));
    });
    item.append(stepper);

    const actions = el("div", null, "controls");
    const reference = document.createElement("input");
    reference.placeholder = "Local HMIS chart receipt";
    reference.maxLength = 64;
    const downloads = {pdf: "handover.pdf", fhir: "handover.fhir.json", supplement: "supplement.pdf"};

    function actionBtn(title, action, cls) {
        const btn = el("button", title, cls);
        btn.type = "button";
        btn.addEventListener("click", () => run(async () => {
            const body = {version: transfer.version};
            if (action === "accept") body.receipt = reference.value.trim();
            const resp = await api("/api/inbox/" + transfer.encounter + "/" + action, body);
            if (downloads[action]) await download(resp, downloads[action]);
            await loadHospital();
        }));
        actions.append(btn);
    }

    if (transfer.state === "awaiting_request") actionBtn("Request handover", "request", "primary");
    if (["available", "retrieved", "accepted"].includes(transfer.state)) {
        if (mode === "fhir") actionBtn("Retrieve FHIR document", "fhir", transfer.state === "available" ? "primary" : "");
        actionBtn("Download handover PDF", "pdf", mode === "pdf" && transfer.state === "available" ? "primary" : "");
        if (transfer.has_supplement) actionBtn("Download supplement PDF", "supplement");
    }
    if (transfer.state === "retrieved" && mode === "fhir") actionBtn("Import into hospital chart", "import", "primary");
    if (transfer.state === "retrieved" && mode === "pdf") {
        actions.append(reference);
        actionBtn("Acknowledge receipt", "accept", "primary");
    }
    item.append(actions);
    if (transfer.receipt) item.append(el("p", "Receiving reference: " + transfer.receipt, "accent-text"));
    return item;
}

async function openChartDetail(encounter) {
    const detail = await (await api("/api/charts/" + encounter + "/detail")).json();
    chartDetailTitle.textContent = detail.title + " · Patient " + detail.patient_id;
    chartDetailMeta.textContent = "Document ID " + detail.document_id + " · Recorded " + detail.timestamp;
    chartDetailBody.replaceChildren();

    function addGroup(title, rows) {
        const box = el("div", null, "chart-group");
        box.append(el("h3", title));
        if (!rows.length) box.append(el("p", "None documented.", "muted"));
        else rows.forEach(text => box.append(el("p", "• " + text)));
        chartDetailBody.append(box);
    }
    addGroup("Administered medications", detail.medications.map(m => [m.name, m.dose, m.route].filter(Boolean).join(" — ")));
    addGroup("Procedures performed", detail.procedures.map(p => p.name));
    addGroup("Clinical observations & vitals", detail.observations.map(o => o.name + ": " + o.value));
    chartDetail.hidden = false;
}

/* ── 112 OPERATOR DISPATCH & HANDOVER CONTROL ─────────────────────────────── */

async function loadOperator() {
    opState = await (await api("/api/operator/state")).json();
    renderOperator();
}

async function operatorPost(payload) {
    opState = await (await api("/api/operator/dispatch", payload)).json();
    renderOperator();
}

function renderOperator() {
    if (!opState) return;
    const d = opState.dispatch;
    if (!mapInitializedCenter) {
        viewLat = d.center[0];
        viewLon = d.center[1];
        mapInitializedCenter = true;
    }
    if (!opMapStyle.options.length) {
        Object.entries(d.tile_styles).forEach(([k, label]) => {
            const opt = el("option", label);
            opt.value = k;
            opMapStyle.append(opt);
        });
        opMapStyle.value = mapStyle;
    }

    const activeCalls = d.calls.filter(c => c.status !== "Cleared");
    if (!selectedCallId || !activeCalls.some(c => c.call_id === selectedCallId)) {
        selectedCallId = activeCalls.length ? activeCalls[0].call_id : null;
    }
    if (!selectedHospitalId || !d.hospitals.some(h => h.hospital_id === selectedHospitalId)) {
        selectedHospitalId = d.hospitals.length ? d.hospitals[0].hospital_id : null;
    }

    document.querySelector("#kpi-op-calls").textContent = String(activeCalls.length);
    document.querySelector("#kpi-op-avail").textContent = String(d.ambulances.filter(u => u.status === "Available").length);
    document.querySelector("#kpi-op-active").textContent = String(d.ambulances.filter(u => u.status !== "Available").length);
    document.querySelector("#kpi-op-hospitals").textContent = String(d.hospitals.filter(h => h.status !== "Divert").length);
    opToggleCad.textContent = d.running ? "Pause CAD" : "Resume CAD";

    const selCall = d.calls.find(c => c.call_id === selectedCallId);
    const selHosp = d.hospitals.find(h => h.hospital_id === (selCall && selCall.hospital_id ? selCall.hospital_id : selectedHospitalId)) || d.hospitals[0];
    if (selCall) {
        opCallDetail.textContent = selCall.call_id + " (" + selCall.priority + ") · " + selCall.location +
            " · Unit: " + (selCall.assigned_unit_id || "Unassigned") +
            " · Hospital: " + (selHosp ? selHosp.name + " (" + selHosp.exchange_mode.toUpperCase() + ")" : "Nearest");
    } else {
        opCallDetail.textContent = "No active 112 calls. Click '+ 112 Call' to create one.";
    }

    // Calls table
    const callsBody = document.querySelector("#op-calls-body");
    callsBody.replaceChildren(...activeCalls.map(c => {
        const tr = document.createElement("tr");
        if (c.call_id === selectedCallId) tr.className = "selected";
        tr.append(el("td", c.call_id), el("td", c.priority), el("td", c.complaint + " · " + c.location),
            el("td", c.status), el("td", c.assigned_unit_id || "—"));
        tr.addEventListener("click", () => {
            selectedCallId = c.call_id;
            if (c.hospital_id) selectedHospitalId = c.hospital_id;
            renderOperator();
        });
        return tr;
    }));

    // Units table
    const unitsBody = document.querySelector("#op-units-body");
    unitsBody.replaceChildren(...d.ambulances.map(u => {
        const tr = document.createElement("tr");
        tr.append(el("td", u.unit_id), el("td", u.tier), el("td", u.status),
            el("td", u.speed_kmh + " km/h"), el("td", u.assigned_call_id || "Patrol"),
            el("td", u.eta_min !== null ? u.eta_min + " min" : "—"));
        return tr;
    }));

    // Hospitals table
    const hospBody = document.querySelector("#op-hospitals-body");
    hospBody.replaceChildren(...d.hospitals.map(h => {
        const tr = document.createElement("tr");
        if (h.hospital_id === selectedHospitalId) tr.className = "selected";
        const routeTd = document.createElement("td");
        const routeBtn = el("button", "Route here", "secondary");
        routeBtn.type = "button";
        routeBtn.disabled = h.status === "Divert" || !selectedCallId;
        routeBtn.addEventListener("click", ev => {
            ev.stopPropagation();
            selectedHospitalId = h.hospital_id;
            run(() => operatorPost({action: "assign_hospital", call_id: selectedCallId, hospital_id: h.hospital_id}));
        });
        routeTd.append(routeBtn);
        tr.append(el("td", h.name), el("td", h.capability), el("td", h.exchange_mode.toUpperCase()),
            el("td", h.status), el("td", h.ed_beds_free + " / " + h.icu_beds_free), routeTd);
        tr.addEventListener("click", () => {
            selectedHospitalId = h.hospital_id;
            renderOperator();
        });
        return tr;
    }));

    // Audit table
    const auditBody = document.querySelector("#op-audit-body");
    auditBody.replaceChildren(...opState.audit.map(a => {
        const tr = document.createElement("tr");
        tr.append(el("td", a.at), el("td", a.encounter.slice(0, 8)), el("td", a.facility), el("td", a.actor), el("td", a.action));
        return tr;
    }));

    // Encounter & Facility selectors for Operator Transfer controls
    const prevEnc = opEncounterSelect.value;
    opEncounterSelect.replaceChildren();
    opState.encounters.forEach(enc => {
        const tag = enc.reviewed ? "Reviewed" : "Needs review";
        const opt = el("option", enc.patient_id + " · " + enc.id.slice(0, 8) + " (" + tag + ")");
        opt.value = enc.id;
        opEncounterSelect.append(opt);
    });
    if (!opState.encounters.length) {
        const opt = el("option", "No closed encounters (load sample or close active encounter)");
        opt.value = "";
        opEncounterSelect.append(opt);
    } else if (prevEnc && opState.encounters.some(e => e.id === prevEnc)) {
        opEncounterSelect.value = prevEnc;
    }

    const prevFac = opFacilitySelect.value;
    opFacilitySelect.replaceChildren();
    Object.entries(opState.facilities).forEach(([code, meta]) => {
        const opt = el("option", meta.name + " · " + meta.mode.toUpperCase());
        opt.value = code;
        opFacilitySelect.append(opt);
    });
    if (selHosp && opState.facilities[selHosp.exchange_facility]) {
        opFacilitySelect.value = selHosp.exchange_facility;
    } else if (prevFac && opState.facilities[prevFac]) {
        opFacilitySelect.value = prevFac;
    }

    // Relay transfers table with Consent Approval right in Operator Dashboard
    const transBody = document.querySelector("#op-transfers-body");
    transBody.replaceChildren(...opState.transfers.map(t => {
        const tr = document.createElement("tr");
        const actTd = document.createElement("td");
        if (t.state === "consent_requested") {
            const approveBtn = el("button", "Approve consent", "primary");
            approveBtn.type = "button";
            approveBtn.addEventListener("click", () => run(() => operatorPost({
                action: "approve_consent", encounter_id: t.encounter, version: t.version,
            })));
            actTd.append(approveBtn);
        } else {
            actTd.textContent = t.receipt || "v" + t.version;
        }
        tr.append(el("td", t.encounter.slice(0, 8)), el("td", t.facility_name + " (" + t.facility_mode.toUpperCase() + ")"),
            el("td", STATE_LABELS[t.state] || t.state), actTd);
        return tr;
    }));

    drawCadMap();
}

/* ── RBAC SLIPPY CANVAS MAP FOR OPERATOR DASHBOARD ────────────────────────── */

function latLonToWorld(lat, lon, zoom) {
    const siny = Math.min(Math.max(Math.sin((lat * Math.PI) / 180), -0.9999), 0.9999);
    const n = 256 * Math.pow(2, zoom);
    return [
        n * ((lon + 180) / 360),
        n * (0.5 - Math.log((1 + siny) / (1 - siny)) / (4 * Math.PI)),
    ];
}

function requestTile(style, z, x, y) {
    const key = `${style}/${z}/${x}_${y}`;
    if (tileBitmaps.has(key) || tilePending.has(key)) return;
    tilePending.add(key);
    fetch(`/api/operator/tile/${style}/${z}/${x}_${y}.png`, {
        headers: {Authorization: "Bearer " + token}, cache: "force-cache",
    }).then(r => (r.ok ? r.blob() : null))
      .then(blob => (blob ? createImageBitmap(blob) : null))
      .then(bmp => {
          tilePending.delete(key);
          if (bmp) {
              tileBitmaps.set(key, bmp);
              drawCadMap();
          }
      }).catch(() => tilePending.delete(key));
}

function drawCadMap() {
    if (!opState || operatorDash.hidden) return;
    const d = opState.dispatch;
    const ctx = cadCanvas.getContext("2d");
    const w = cadCanvas.width;
    const h = cadCanvas.height;
    ctx.fillStyle = "#0e1722";
    ctx.fillRect(0, 0, w, h);

    const [cx, cy] = latLonToWorld(viewLat, viewLon, mapZoom);
    const left = cx - w / 2;
    const top = cy - h / 2;
    const maxTiles = 1 << mapZoom;
    const x0 = Math.floor(left / 256);
    const x1 = Math.floor((left + w) / 256);
    const y0 = Math.max(0, Math.floor(top / 256));
    const y1 = Math.min(maxTiles - 1, Math.floor((top + h) / 256));

    for (let ty = y0; ty <= y1; ty++) {
        for (let tx = x0; tx <= x1; tx++) {
            const wx = ((tx % maxTiles) + maxTiles) % maxTiles;
            const key = `${mapStyle}/${mapZoom}/${wx}_${ty}`;
            const px = Math.round(tx * 256 - left);
            const py = Math.round(ty * 256 - top);
            const bmp = tileBitmaps.get(key);
            if (bmp) {
                ctx.drawImage(bmp, px, py, 256, 256);
            } else {
                ctx.strokeStyle = "rgba(80, 120, 150, 0.22)";
                ctx.strokeRect(px, py, 256, 256);
                requestTile(mapStyle, mapZoom, wx, ty);
            }
        }
    }

    function toCanvas(lat, lon) {
        const [wx, wy] = latLonToWorld(lat, lon, mapZoom);
        return [wx - left, wy - top];
    }

    // Active routes
    d.ambulances.forEach(u => {
        if (u.route_points && u.route_points.length > 1) {
            ctx.beginPath();
            ctx.strokeStyle = u.status === "Transporting" ? "#41a4ff" : "#35e2c4";
            ctx.lineWidth = 3.5;
            u.route_points.forEach((pt, idx) => {
                const [px, py] = toCanvas(pt[0], pt[1]);
                if (idx === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            });
            ctx.stroke();
        }
    });

    // Hospitals
    ctx.font = "600 11px Segoe UI, sans-serif";
    d.hospitals.forEach(hosp => {
        const [px, py] = toCanvas(hosp.lat, hosp.lon);
        const sel = hosp.hospital_id === selectedHospitalId;
        ctx.fillStyle = hosp.status === "Divert" ? "#7a2c38" : sel ? "#1e88e5" : "#165094";
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 2;
        ctx.fillRect(px - 10, py - 10, 20, 20);
        ctx.strokeRect(px - 10, py - 10, 20, 20);
        ctx.fillStyle = "#ffffff";
        ctx.fillText("H", px - 4, py + 4);
        ctx.fillStyle = "rgba(12, 19, 27, .85)";
        ctx.fillRect(px + 13, py - 9, ctx.measureText(hosp.name).width + 8, 18);
        ctx.fillStyle = "#e6f2fa";
        ctx.fillText(hosp.name, px + 17, py + 3);
    });

    // 112 Calls
    d.calls.filter(c => c.status !== "Cleared").forEach(c => {
        const [px, py] = toCanvas(c.lat, c.lon);
        const sel = c.call_id === selectedCallId;
        ctx.beginPath();
        ctx.arc(px, py, sel ? 10 : 7.5, 0, Math.PI * 2);
        ctx.fillStyle = c.priority === "P1 Critical" ? "#ff4d5a" : "#f5a623";
        ctx.fill();
        ctx.lineWidth = sel ? 3 : 1.5;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
        ctx.fillStyle = "rgba(12, 19, 27, .85)";
        const lbl = c.call_id + " · " + c.priority.split(" ")[0];
        ctx.fillRect(px + 12, py - 9, ctx.measureText(lbl).width + 8, 18);
        ctx.fillStyle = "#ffd9dc";
        ctx.fillText(lbl, px + 16, py + 3);
    });

    // Ambulances
    d.ambulances.forEach(u => {
        const [px, py] = toCanvas(u.lat, u.lon);
        ctx.beginPath();
        ctx.arc(px, py, 7.5, 0, Math.PI * 2);
        ctx.fillStyle = u.status === "Available" ? "#26c485" : "#40a9ff";
        ctx.fill();
        ctx.lineWidth = 2;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
        const lbl = u.unit_id;
        ctx.fillStyle = "rgba(12, 19, 27, .88)";
        ctx.fillRect(px + 11, py - 9, ctx.measureText(lbl).width + 8, 18);
        ctx.fillStyle = "#9ef5df";
        ctx.fillText(lbl, px + 15, py + 3);
    });

    mapHud.textContent = `Zoom ${mapZoom} · Layer: ${d.tile_styles[mapStyle] || mapStyle} · Drag to pan, scroll to zoom`;
}

/* ── EVENT LISTENERS ──────────────────────────────────────────────────────── */

form.addEventListener("submit", event => {
    event.preventDefault();
    run(async () => {
        token = tokenField.value.trim();
        tokenField.value = "";
        try {
            await signIn();
        } catch (error) {
            token = "";
            throw error;
        }
    });
});

document.querySelector("#refresh").addEventListener("click", () => run(() => {
    return sessionInfo && sessionInfo.role === "operator" ? loadOperator() : loadHospital();
}));
document.querySelector("#signout").addEventListener("click", signOut);
document.querySelector("#chart-detail-close").addEventListener("click", () => { chartDetail.hidden = true; });
hospSearch.addEventListener("input", renderHospital);
document.querySelectorAll("#hosp-filters .tab").forEach(btn => {
    btn.addEventListener("click", () => {
        hospFilter = btn.dataset.filter;
        document.querySelectorAll("#hosp-filters .tab").forEach(b => b.classList.toggle("active", b === btn));
        renderHospital();
    });
});

// Operator dispatch & transfer controls
document.querySelector("#op-search-btn").addEventListener("click", () => run(() => operatorPost({action: "search", query: opSearch.value})));
opSearch.addEventListener("keydown", ev => {
    if (ev.key === "Enter") {
        ev.preventDefault();
        run(() => operatorPost({action: "search", query: opSearch.value}));
    }
});
opMapStyle.addEventListener("change", () => { mapStyle = opMapStyle.value; drawCadMap(); });
document.querySelector("#op-refresh-hosp").addEventListener("click", () => run(() => operatorPost({action: "refresh_hospitals"})));
document.querySelector("#op-toggle-cad").addEventListener("click", () => run(() => operatorPost({action: "toggle_cad"})));
document.querySelector("#op-new-call").addEventListener("click", () => run(() => operatorPost({action: "new_call"})));
document.querySelector("#op-dispatch-btn").addEventListener("click", () => run(() => operatorPost({action: "dispatch_nearest", call_id: selectedCallId})));
document.querySelector("#op-route-btn").addEventListener("click", () => run(() => operatorPost({action: "assign_hospital", call_id: selectedCallId, hospital_id: selectedHospitalId})));
document.querySelector("#op-clear-btn").addEventListener("click", () => run(() => operatorPost({action: "clear_call", call_id: selectedCallId})));
document.querySelector("#op-seed-btn").addEventListener("click", () => run(() => operatorPost({action: "seed_encounter"})));
document.querySelector("#op-auto-deliver").addEventListener("click", () => run(() => operatorPost({
    action: "auto_deliver", encounter_id: opEncounterSelect.value, facility: opFacilitySelect.value,
})));
document.querySelector("#op-queue-transfer").addEventListener("click", () => run(() => operatorPost({
    action: "queue_transfer", encounter_id: opEncounterSelect.value, facility: opFacilitySelect.value,
})));

// Operator sub-tabs
const tabGroups = [
    ["#tab-units", "#op-units-wrap"],
    ["#tab-hospitals", "#op-hospitals-wrap"],
    ["#tab-audit", "#op-audit-wrap"],
];
tabGroups.forEach(([tabSel, wrapSel]) => {
    document.querySelector(tabSel).addEventListener("click", () => {
        tabGroups.forEach(([t, w]) => {
            document.querySelector(t).classList.toggle("active", t === tabSel);
            document.querySelector(w).hidden = w !== wrapSel;
        });
    });
});

// Map zoom & drag
document.querySelector("#map-zoom-in").addEventListener("click", () => { mapZoom = Math.min(17, mapZoom + 1); drawCadMap(); });
document.querySelector("#map-zoom-out").addEventListener("click", () => { mapZoom = Math.max(4, mapZoom - 1); drawCadMap(); });
document.querySelector("#map-recenter").addEventListener("click", () => {
    if (opState) {
        viewLat = opState.dispatch.center[0];
        viewLon = opState.dispatch.center[1];
        mapZoom = 13;
        drawCadMap();
    }
});
cadCanvas.addEventListener("wheel", ev => {
    ev.preventDefault();
    mapZoom = Math.min(17, Math.max(4, mapZoom + (ev.deltaY < 0 ? 1 : -1)));
    drawCadMap();
}, {passive: false});
cadCanvas.addEventListener("mousedown", ev => { dragOrigin = {x: ev.clientX, y: ev.clientY}; });
window.addEventListener("mouseup", () => { dragOrigin = null; });
window.addEventListener("mousemove", ev => {
    if (!dragOrigin) return;
    const dx = ev.clientX - dragOrigin.x;
    const dy = ev.clientY - dragOrigin.y;
    dragOrigin = {x: ev.clientX, y: ev.clientY};
    const scale = 256 * Math.pow(2, mapZoom);
    viewLon -= (dx / scale) * 360;
    const siny = Math.sin((viewLat * Math.PI) / 180);
    const yNorm = 0.5 - Math.log((1 + siny) / (1 - siny)) / (4 * Math.PI) - dy / scale;
    const clipped = Math.min(0.99, Math.max(0.01, yNorm));
    const n = Math.PI - 2 * Math.PI * clipped;
    viewLat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    drawCadMap();
});
