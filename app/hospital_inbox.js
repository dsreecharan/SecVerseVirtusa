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
const hospIncomingCard = document.querySelector("#hosp-incoming-card");
const hospIncomingBody = document.querySelector("#hosp-incoming-body");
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
const opToggleSim = document.querySelector("#op-toggle-sim");
const opSoundToggle = document.querySelector("#op-sound-toggle");
const opIntakeToggle = document.querySelector("#op-intake-toggle");
const opIntakeCard = document.querySelector("#op-intake-card");
const opCallDetail = document.querySelector("#op-call-detail");
const opUnitSelect = document.querySelector("#op-unit-select");
const opEncounterSelect = document.querySelector("#op-encounter");
const opFacilitySelect = document.querySelector("#op-facility");
const cadCanvas = document.querySelector("#cad-map");
const mapHud = document.querySelector("#map-hud");

// Ambulance in-vehicle MDT elements
const ambulanceDash = document.querySelector("#ambulance-dashboard");
const ambMapStyle = document.querySelector("#amb-map-style");
const ambGpsBtn = document.querySelector("#amb-gps-btn");
const ambNavLeg = document.querySelector("#amb-nav-leg");
const ambNavInstruction = document.querySelector("#amb-nav-instruction");
const ambNavSub = document.querySelector("#amb-nav-sub");
const ambUnitHeading = document.querySelector("#amb-unit-heading");
const ambCallDetail = document.querySelector("#amb-call-detail");
const ambArrivedSceneBtn = document.querySelector("#amb-arrived-scene");
const ambBeginTransportBtn = document.querySelector("#amb-begin-transport");
const ambArrivedHospBtn = document.querySelector("#amb-arrived-hosp");
const ambHospDetail = document.querySelector("#amb-hosp-detail");
const ambHospitalSelect = document.querySelector("#amb-hospital-select");
const ambSetHospBtn = document.querySelector("#amb-set-hosp-btn");
const ambEncounterSelect = document.querySelector("#amb-encounter");
const ambAutoDeliverBtn = document.querySelector("#amb-auto-deliver");
const ambQueueTransferBtn = document.querySelector("#amb-queue-transfer");
const ambCanvas = document.querySelector("#amb-map");
const ambMapHud = document.querySelector("#amb-map-hud");
const hospCanvas = document.querySelector("#hosp-map");
const hospMapHud = document.querySelector("#hosp-map-hud");

const launcherSection = document.querySelector("#portal-launcher");
const PORTAL_MODE = window.location.pathname.startsWith("/operator") ? "operator"
    : window.location.pathname.startsWith("/hospital") ? "hospital"
    : window.location.pathname.startsWith("/ambulance") ? "ambulance" : "launcher";

let token = "";
let sessionInfo = null;

function applyPortalChrome() {
    if (PORTAL_MODE === "launcher") {
        pageTitle.textContent = "SecVerse Edge · Role App Launcher";
        pageSubtitle.textContent = "Open each emergency role in its own separate Web App tab";
        if (launcherSection) launcherSection.hidden = false;
        form.hidden = true;
    } else if (PORTAL_MODE === "operator") {
        pageTitle.textContent = "112 Operator Web App";
        pageSubtitle.textContent = "Operator POV · Live CAD dispatch, manual ambulance assignment & clinical feed";
        if (launcherSection) launcherSection.hidden = true;
        form.hidden = false;
        const t = document.querySelector("#signin-title");
        const s = document.querySelector("#signin-subtitle");
        if (t) t.textContent = "Operator Web App Sign-In";
        if (s) s.textContent = "Sign in with your 112 Operator token (copied when launched from SecVerse Desktop → Settings).";
    } else if (PORTAL_MODE === "hospital") {
        pageTitle.textContent = "Hospital Staff Web App";
        pageSubtitle.textContent = "Hospital POV · Incoming ambulance map, ED capacity & FHIR/PDF handover receiving";
        if (launcherSection) launcherSection.hidden = true;
        form.hidden = false;
        const t = document.querySelector("#signin-title");
        const s = document.querySelector("#signin-subtitle");
        if (t) t.textContent = "Hospital ED Web App Sign-In";
        if (s) s.textContent = "Sign in with your Hospital Staff token (Medicover/Apollo FHIR or KIMS PDF) to monitor arriving units.";
    } else if (PORTAL_MODE === "ambulance") {
        pageTitle.textContent = "Ambulance Web MDT";
        pageSubtitle.textContent = "Mobile crew backup MDT · Live dispatch & navigation (Primary crew view is Windows Desktop App)";
        if (launcherSection) launcherSection.hidden = true;
        form.hidden = false;
        const t = document.querySelector("#signin-title");
        if (t) t.textContent = "Ambulance Unit Sign-In";
    }
    sessionBar.hidden = !sessionInfo;
    operatorDash.hidden = !sessionInfo || sessionInfo.role !== "operator";
    hospitalDash.hidden = !sessionInfo || sessionInfo.role !== "hospital";
    ambulanceDash.hidden = !sessionInfo || sessionInfo.role !== "ambulance";
}
applyPortalChrome();

let busy = false;
let pollTimer = null;
let hospFilter = "all";
let latestHospitalData = null;

// Operator & Ambulance shared map/state tracking
let opState = null;
let ambState = null;
let lastAmbCallId = null;
let ambSirenMuted = false;
let selectedCallId = null;
let selectedHospitalId = null;
let opSoundEnabled = false;
let seenOpP1Calls = new Set();
let hospCapHydratedFor = "";
let mapStyle = "street";
let mapZoom = 13;
let viewLat = 17.4425;
let viewLon = 78.3845;
let mapInitializedCenter = false;
let ambZoom = 14;
let ambViewLat = 17.4425;
let ambViewLon = 78.3845;
let ambFollowUnit = true;
let gpsWatchId = null;
let dragOrigin = null;
let dragTarget = null;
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
    sessionInfo = await (await api(`/api/session?portal=${PORTAL_MODE}&client=web-app`)).json();
    try { sessionStorage.setItem("secverse_token_" + PORTAL_MODE, token); } catch (_) {}
    form.hidden = true;
    sessionBar.hidden = false;
    if (sessionInfo.role === "operator") {
        hospitalDash.hidden = true;
        ambulanceDash.hidden = true;
        operatorDash.hidden = false;
        pageTitle.textContent = "112 Operator Dispatch & Transfer Control";
        pageSubtitle.textContent = "RBAC Role: Operator · Live emergency CAD & clinical handover routing";
        rolePill.textContent = "ROLE · OPERATOR";
        await loadOperator();
        startPolling(2000);
    } else if (sessionInfo.role === "ambulance") {
        hospitalDash.hidden = true;
        operatorDash.hidden = true;
        ambulanceDash.hidden = false;
        pageTitle.textContent = "Ambulance In-Vehicle MDT (" + sessionInfo.unit_id + ")";
        pageSubtitle.textContent = "RBAC Role: Ambulance Crew · " + (sessionInfo.tier || "EMS") + " · " + (sessionInfo.crew || "Active Unit");
        rolePill.textContent = "ROLE · AMBULANCE (" + sessionInfo.unit_id + ")";
        await loadAmbulance();
        startPolling(1500);
    } else {
        operatorDash.hidden = true;
        ambulanceDash.hidden = true;
        hospitalDash.hidden = false;
        pageTitle.textContent = "Hospital Dashboard";
        pageSubtitle.textContent = "RBAC Role: Hospital Staff · Incoming ambulance clinical handovers";
        rolePill.textContent = "ROLE · HOSPITAL STAFF (" + sessionInfo.mode.toUpperCase() + ")";
        await loadHospital();
        startPolling(2000);
    }
}

function startPolling(ms) {
    stopPolling();
    pollTimer = setInterval(() => {
        if (!token || busy) return;
        run(async () => {
            if (sessionInfo && sessionInfo.role === "operator") await loadOperator();
            else if (sessionInfo && sessionInfo.role === "ambulance") await loadAmbulance();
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

function stopGpsWatch() {
    if (gpsWatchId !== null && navigator.geolocation) {
        navigator.geolocation.clearWatch(gpsWatchId);
        gpsWatchId = null;
    }
    if (ambGpsBtn) ambGpsBtn.textContent = "Use live GPS";
}

function signOut() {
    stopPolling();
    stopGpsWatch();
    try { sessionStorage.removeItem("secverse_token_" + PORTAL_MODE); } catch (_) {}
    token = "";
    sessionInfo = null;
    opState = null;
    ambState = null;
    latestHospitalData = null;
    mapInitializedCenter = false;
    ambFollowUnit = true;
    hospitalDash.hidden = true;
    operatorDash.hidden = true;
    ambulanceDash.hidden = true;
    sessionBar.hidden = true;
    chartDetail.hidden = true;
    applyPortalChrome();
    if (PORTAL_MODE !== "launcher") form.hidden = false;
    statusNode.textContent = "";
    if (PORTAL_MODE !== "launcher") tokenField.focus();
}

/* ── HOSPITAL STAFF DASHBOARD ─────────────────────────────────────────────── */

function playAlertBeep() {
    try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        const ctx = new Ctx();
        [880, 1046].forEach((freq, idx) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.frequency.value = freq;
            gain.gain.value = 0.08;
            osc.connect(gain);
            gain.connect(ctx.destination);
            const t0 = ctx.currentTime + idx * 0.14;
            osc.start(t0);
            osc.stop(t0 + 0.11);
        });
    } catch (_) {}
}

function renderMilestonesAndNotes(callObj, milestoneEl, noteListEl) {
    if (milestoneEl) {
        const rows = callObj && Array.isArray(callObj.milestones) ? callObj.milestones : [];
        milestoneEl.replaceChildren(...rows.map(m => {
            const tag = el("span", `${m.state} · ${(m.at || "").slice(11, 19)}`, "step done");
            tag.title = `${m.actor || ""} ${m.detail || ""}`.trim();
            return tag;
        }));
    }
    if (noteListEl) {
        const notes = callObj && Array.isArray(callObj.notes) ? callObj.notes : [];
        noteListEl.replaceChildren(...notes.slice(-8).map(n =>
            el("div", `[${(n.at || "").slice(11, 19)}] ${n.author}: ${n.text}`, "note-row")
        ));
    }
}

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

    const incoming = data.incoming_units || [];
    const p1Incoming = incoming.find(u => (u.priority || "").includes("P1"));
    const preBanner = document.querySelector("#hosp-prearrival-banner");
    if (preBanner) {
        preBanner.hidden = !p1Incoming;
        if (p1Incoming) {
            document.querySelector("#hosp-prearrival-title").textContent =
                `${p1Incoming.unit_id} (${p1Incoming.tier}) · ${p1Incoming.priority} · ETA ${p1Incoming.eta_min ?? "—"} min`;
            document.querySelector("#hosp-prearrival-sub").textContent =
                `${p1Incoming.complaint || "Critical incoming patient"} → ${p1Incoming.hospital_name}`;
        }
    }

    const capSel = document.querySelector("#hosp-cap-unit");
    const capStatus = document.querySelector("#hosp-cap-status");
    const edInput = document.querySelector("#hosp-ed-beds");
    const icuInput = document.querySelector("#hosp-icu-beds");
    const ownHospitals = (data.map_data && data.map_data.hospitals) || [];
    if (capSel && ownHospitals.length) {
        const prev = capSel.value;
        capSel.replaceChildren(...ownHospitals.map(h => {
            const opt = el("option", `${h.name} (${h.status})`);
            opt.value = h.hospital_id;
            return opt;
        }));
        if (prev && ownHospitals.some(h => h.hospital_id === prev)) capSel.value = prev;
        const chosen = ownHospitals.find(h => h.hospital_id === capSel.value) || ownHospitals[0];
        if (chosen && hospCapHydratedFor !== chosen.hospital_id) {
            hospCapHydratedFor = chosen.hospital_id;
            capStatus.value = chosen.status || "Open";
            edInput.value = String(chosen.ed_beds_free ?? 0);
            icuInput.value = String(chosen.icu_beds_free ?? 0);
        }
    }

    const hospNoteCall = document.querySelector("#hosp-note-call");
    if (hospNoteCall) {
        const prevCall = hospNoteCall.value;
        hospNoteCall.replaceChildren(...incoming.filter(u => u.call_id).map(u => {
            const opt = el("option", `${u.call_id} (${u.unit_id})`);
            opt.value = u.call_id;
            return opt;
        }));
        if (prevCall && incoming.some(u => u.call_id === prevCall)) hospNoteCall.value = prevCall;
    }

    hospIncomingBody.replaceChildren(...incoming.map(u => {
        const tr = document.createElement("tr");
        const actTag = [u.ed_activation, u.ed_bay].filter(Boolean).join(" / ");
        const complaintText = (u.priority ? u.priority + " · " : "") + (u.complaint || "Active call")
            + (actTag ? ` [${actTag}]` : "");
        const etaText = u.eta_min !== null && u.eta_min !== undefined ? u.eta_min + " min" : "—";
        const lc = u.live_clinical;
        const clinicalSummary = lc
            ? [
                lc.incident || "",
                ...(lc.vitals || []).map(v => `${v.label}: ${v.value} ${v.unit}`.trim()),
                `${lc.confirmed_count || 0} confirmed / ${lc.pending_count || 0} pending`,
              ].filter(Boolean).join(" · ")
            : "Awaiting clinical feed";
        tr.append(
            el("td", u.unit_id),
            el("td", u.tier),
            el("td", u.status),
            el("td", complaintText),
            el("td", clinicalSummary),
            el("td", u.hospital_name),
            el("td", etaText),
        );
        return tr;
    }));
    hospIncomingCard.hidden = !incoming.length;

    const hospLoginBody = document.querySelector("#hosp-login-body");
    if (hospLoginBody) {
        hospLoginBody.replaceChildren(...(data.logins || []).map(l => {
            const tr = document.createElement("tr");
            tr.append(el("td", l.at), el("td", l.actor), el("td", l.portal), el("td", l.status), el("td", l.client_ip), el("td", l.detail));
            return tr;
        }));
    }
    drawHospMap();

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
    if (opToggleSim) opToggleSim.textContent = d.auto_simulate ? "Sim: Auto" : "Sim: Manual";
    const slaBar = document.querySelector("#op-sla-bar");
    if (slaBar && opState.sla) {
        const s = opState.sla;
        slaBar.textContent = `CAD SLA · Active: ${s.active_calls} (P1: ${s.p1_active}, Escalated: ${s.escalated_calls}) · `
            + `Avg ACK: ${s.avg_ack_sec !== null ? s.avg_ack_sec + " s" : "—"} · `
            + `Avg Scene Time: ${s.avg_scene_min !== null ? s.avg_scene_min + " min" : "—"}`;
    }

    const protoSel = document.querySelector("#intake-protocol");
    if (protoSel && !protoSel.options.length && Array.isArray(opState.protocols)) {
        opState.protocols.forEach(p => {
            const opt = el("option", `${p.code} · ${p.title}`);
            opt.value = p.id;
            protoSel.append(opt);
        });
        updateIntakePaiPreview();
    }

    if (opSoundEnabled) {
        const newP1 = activeCalls.some(c => c.priority === "P1 Critical" && !seenOpP1Calls.has(c.call_id));
        if (newP1) playAlertBeep();
    }
    activeCalls.forEach(c => { if (c.priority === "P1 Critical") seenOpP1Calls.add(c.call_id); });

    const selCall = d.calls.find(c => c.call_id === selectedCallId);
    const selHosp = d.hospitals.find(h => h.hospital_id === (selCall && selCall.hospital_id ? selCall.hospital_id : selectedHospitalId)) || d.hospitals[0];
    if (selCall) {
        const ackTag = selCall.assigned_unit_id ? (selCall.acknowledged ? "Crew ACK" : "Awaiting ACK") : "Unassigned";
        const phoneTag = selCall.caller_phone ? ` · ANI: ${selCall.caller_phone}` : "";
        const detTag = selCall.determinant_code ? ` [${selCall.determinant_code}]` : "";
        const escTag = selCall.escalation_level && selCall.escalation_level !== "Standard" ? ` · ${selCall.escalation_level}` : "";
        const backupTag = selCall.backup_unit_ids && selCall.backup_unit_ids.length ? ` + Backup: ${selCall.backup_unit_ids.join(",")}` : "";
        const edTag = [selCall.ed_activation, selCall.ed_bay].filter(Boolean).join(" / ");
        opCallDetail.textContent = selCall.call_id + detTag + " (" + selCall.priority + " · " + ackTag + escTag + ") · " + selCall.location +
            phoneTag + " · Unit: " + (selCall.assigned_unit_id || "Unassigned") + backupTag +
            " · Hospital: " + (selHosp ? selHosp.name + " (" + selHosp.exchange_mode.toUpperCase() + ")" : "Nearest") +
            (edTag ? ` · ED: ${edTag}` : "");
    } else {
        opCallDetail.textContent = "No active 112 calls. Click '+ 112 Intake' to log a real emergency.";
    }
    const opPaiList = document.querySelector("#op-pai-list");
    if (opPaiList) {
        const pais = (selCall && selCall.pai_instructions) || [];
        opPaiList.replaceChildren(...pais.map((line, i) => el("div", `PAI ${i + 1}: ${line}`, "note-row")));
    }
    renderMilestonesAndNotes(selCall, document.querySelector("#op-milestones"), document.querySelector("#op-note-list"));

    const prevUnit = opUnitSelect.value;
    opUnitSelect.replaceChildren();
    const autoOpt = el("option", "Nearest suitable available");
    autoOpt.value = "";
    opUnitSelect.append(autoOpt);
    d.ambulances.forEach(u => {
        const isCurrent = selCall && u.unit_id === selCall.assigned_unit_id;
        if (u.status === "Available" || isCurrent) {
            const label = u.unit_id + " (" + u.tier + " · " + u.status + ")";
            const opt = el("option", label);
            opt.value = u.unit_id;
            opUnitSelect.append(opt);
        }
    });
    if (prevUnit && Array.from(opUnitSelect.options).some(o => o.value === prevUnit)) {
        opUnitSelect.value = prevUnit;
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
        const oosTd = document.createElement("td");
        if (u.status === "Available" || u.status === "Out of Service") {
            const btn = el("button", u.status === "Out of Service" ? "Return" : "Set OOS", "secondary");
            btn.type = "button";
            btn.addEventListener("click", () => run(() => operatorPost({
                action: "toggle_unit_oos", unit_id: u.unit_id, out_of_service: u.status === "Available",
            })));
            oosTd.append(btn);
        } else {
            oosTd.textContent = "On call";
        }
        tr.append(el("td", u.unit_id), el("td", u.tier), el("td", u.status),
            el("td", u.speed_kmh + " km/h"), el("td", u.assigned_call_id || "Patrol"),
            el("td", u.eta_min !== null ? u.eta_min + " min" : "—"), oosTd);
        return tr;
    }));

    // Merge duplicate call selector
    const mergeSel = document.querySelector("#op-merge-select");
    const mergeBtn = document.querySelector("#op-merge-btn");
    if (mergeSel) {
        const candidates = activeCalls.filter(c => c.call_id !== selectedCallId);
        mergeSel.replaceChildren(...candidates.map(c => {
            const opt = el("option", `Merge ${c.call_id}: ${c.complaint} (${c.location})`);
            opt.value = c.call_id;
            return opt;
        }));
        if (mergeBtn) mergeBtn.disabled = !selectedCallId || !candidates.length;
    }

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

    // Login & Access Audit table
    const loginsBody = document.querySelector("#op-logins-body");
    if (loginsBody) {
        loginsBody.replaceChildren(...(opState.logins || []).map(l => {
            const tr = document.createElement("tr");
            tr.append(el("td", l.at), el("td", l.role), el("td", l.actor), el("td", l.portal),
                el("td", l.status), el("td", l.client_ip), el("td", l.detail));
            return tr;
        }));
    }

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
    renderOperatorLiveClinical();
}

function renderOperatorLiveClinical() {
    const container = document.querySelector("#op-live-clinical");
    if (!container || !opState) return;
    const feed = opState.live_clinical || [];
    if (!feed.length) {
        container.replaceChildren(el("p", "No live ambulance clinical extractions streamed yet. Narrate in the SecVerse Desktop ambulance app to stream live extractions here.", "muted"));
        return;
    }
    container.replaceChildren(...feed.map(item => {
        const box = el("div", null, "live-clinical-card");
        const header = `${item.unit_id} · ${item.patient_id}`
            + (item.call_id ? ` · ${item.call_id}` : "")
            + ` (${item.status || "active"} · rev ${item.revision || 1})`;
        box.append(el("h3", header));
        box.append(el("p", `${item.confirmed_count || 0} confirmed · ${item.pending_count || 0} pending verification`
            + (item.incident ? ` · ${item.incident}` : ""), "muted"));
        if (item.allergies && item.allergies.length) {
            box.append(el("p", "Allergies: " + item.allergies.map(a => a.text || a.allergen).filter(Boolean).join("; "), "accent-text"));
        }
        if (item.vitals && item.vitals.length) {
            const strip = el("div", null, "vital-chips");
            item.vitals.forEach(v => strip.append(el("span", `${v.label}: ${v.value} ${v.unit || ""}`.trim(), "vital-chip")));
            box.append(strip);
        }
        const meds = (item.medications || []).map(m => `${m.label} ${m.dose || ""}${m.dose_unit || ""} ${m.route || ""} [${m.verification}]`.trim());
        const procs = (item.procedures || []).map(p => `${p.label}${p.site ? " (" + [p.laterality, p.site].filter(Boolean).join(" ") + ")" : ""} [${p.verification}]`);
        const fnds = (item.findings || []).map(f => `${f.label} (${f.assertion}) [${f.verification}]`);
        if (meds.length) box.append(el("p", "Medications: " + meds.join(" · ")));
        if (procs.length) box.append(el("p", "Procedures: " + procs.join(" · ")));
        if (fnds.length) box.append(el("p", "Findings: " + fnds.join(" · ")));
        return box;
    }));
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

function requestTile(style, z, x, y, rolePrefix = "operator") {
    const key = `${style}/${z}/${x}_${y}`;
    if (tileBitmaps.has(key) || tilePending.has(key)) return;
    tilePending.add(key);
    fetch(`/api/${rolePrefix}/tile/${style}/${z}/${x}_${y}.png`, {
        headers: {Authorization: "Bearer " + token}, cache: "force-cache",
    }).then(r => (r.ok ? r.blob() : null))
      .then(blob => (blob ? createImageBitmap(blob) : null))
      .then(bmp => {
          tilePending.delete(key);
          if (bmp) {
              tileBitmaps.set(key, bmp);
              if (!operatorDash.hidden) drawCadMap();
              if (!ambulanceDash.hidden) drawAmbMap();
              if (!hospitalDash.hidden) drawHospMap();
          }
      }).catch(() => tilePending.delete(key));
}

function renderMapCanvas(canvas, hudNode, cfg) {
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    ctx.fillStyle = "#0b1e3b";
    ctx.fillRect(0, 0, w, h);

    const zoom = cfg.zoom;
    const [cx, cy] = latLonToWorld(cfg.centerLat, cfg.centerLon, zoom);
    const left = cx - w / 2;
    const top = cy - h / 2;
    const maxTiles = 1 << zoom;
    const x0 = Math.floor(left / 256);
    const x1 = Math.floor((left + w) / 256);
    const y0 = Math.max(0, Math.floor(top / 256));
    const y1 = Math.min(maxTiles - 1, Math.floor((top + h) / 256));

    for (let ty = y0; ty <= y1; ty++) {
        for (let tx = x0; tx <= x1; tx++) {
            const wx = ((tx % maxTiles) + maxTiles) % maxTiles;
            const key = `${cfg.style}/${zoom}/${wx}_${ty}`;
            const px = Math.round(tx * 256 - left);
            const py = Math.round(ty * 256 - top);
            const bmp = tileBitmaps.get(key);
            if (bmp) {
                ctx.drawImage(bmp, px, py, 256, 256);
            } else {
                ctx.strokeStyle = "rgba(125, 211, 252, 0.2)";
                ctx.strokeRect(px, py, 256, 256);
                requestTile(cfg.style, zoom, wx, ty, cfg.rolePrefix);
            }
        }
    }

    function toCanvas(lat, lon) {
        const [wx, wy] = latLonToWorld(lat, lon, zoom);
        return [wx - left, wy - top];
    }

    (cfg.routes || []).forEach(r => {
        if (r.points && r.points.length > 1) {
            ctx.beginPath();
            ctx.strokeStyle = r.color || "#38bdf8";
            ctx.lineWidth = r.width || 3.5;
            r.points.forEach((pt, idx) => {
                const [px, py] = toCanvas(pt[0], pt[1]);
                if (idx === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            });
            ctx.stroke();
        }
    });

    ctx.font = "600 11px Segoe UI, sans-serif";
    (cfg.hospitals || []).forEach(hosp => {
        const [px, py] = toCanvas(hosp.lat, hosp.lon);
        const sel = hosp.hospital_id === cfg.selectedHospitalId;
        ctx.fillStyle = hosp.status === "Divert" ? "#7a2c38" : sel ? "#1d4ed8" : "#0f3460";
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 2;
        ctx.fillRect(px - 10, py - 10, 20, 20);
        ctx.strokeRect(px - 10, py - 10, 20, 20);
        ctx.fillStyle = "#ffffff";
        ctx.fillText("H", px - 4, py + 4);
        ctx.fillStyle = "rgba(7, 19, 38, .88)";
        ctx.fillRect(px + 13, py - 9, ctx.measureText(hosp.name).width + 8, 18);
        ctx.fillStyle = "#e6f2fa";
        ctx.fillText(hosp.name, px + 17, py + 3);
    });

    (cfg.calls || []).forEach(c => {
        const [px, py] = toCanvas(c.lat, c.lon);
        const sel = c.call_id === cfg.selectedCallId;
        ctx.beginPath();
        ctx.arc(px, py, sel ? 10 : 7.5, 0, Math.PI * 2);
        ctx.fillStyle = c.priority === "P1 Critical" ? "#ff4d5a" : "#f5a623";
        ctx.fill();
        ctx.lineWidth = sel ? 3 : 1.5;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
        ctx.fillStyle = "rgba(7, 19, 38, .88)";
        const lbl = c.call_id + " · " + c.priority.split(" ")[0];
        ctx.fillRect(px + 12, py - 9, ctx.measureText(lbl).width + 8, 18);
        ctx.fillStyle = "#ffd9dc";
        ctx.fillText(lbl, px + 16, py + 3);
    });

    (cfg.ambulances || []).forEach(u => {
        const [px, py] = toCanvas(u.lat, u.lon);
        ctx.beginPath();
        ctx.arc(px, py, u.highlight ? 10 : 7.5, 0, Math.PI * 2);
        ctx.fillStyle = u.highlight ? "#38bdf8" : (u.status === "Available" ? "#60a5fa" : "#2563eb");
        ctx.fill();
        ctx.lineWidth = 2;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
        const lbl = u.unit_id;
        ctx.fillStyle = "rgba(7, 19, 38, .9)";
        ctx.fillRect(px + 11, py - 9, ctx.measureText(lbl).width + 8, 18);
        ctx.fillStyle = "#bae6fd";
        ctx.fillText(lbl, px + 15, py + 3);
    });

    hudNode.textContent = cfg.hudText;
}

function drawCadMap() {
    if (!opState || operatorDash.hidden) return;
    const d = opState.dispatch;
    const routes = d.ambulances
        .filter(u => u.route_points && u.route_points.length > 1)
        .map(u => ({points: u.route_points, color: u.status === "Transporting" ? "#7dd3fc" : "#38bdf8"}));
    renderMapCanvas(cadCanvas, mapHud, {
        rolePrefix: "operator",
        style: mapStyle,
        zoom: mapZoom,
        centerLat: viewLat,
        centerLon: viewLon,
        routes,
        hospitals: d.hospitals,
        calls: d.calls.filter(c => c.status !== "Cleared"),
        ambulances: d.ambulances,
        selectedCallId,
        selectedHospitalId,
        hudText: `Zoom ${mapZoom} · Layer: ${d.tile_styles[mapStyle] || mapStyle} · Drag to pan, scroll to zoom`,
    });
}

function drawHospMap() {
    if (!latestHospitalData || !latestHospitalData.map_data || hospitalDash.hidden || !hospCanvas) return;
    const m = latestHospitalData.map_data;
    const style = m.map_style || mapStyle;
    const routes = (m.ambulances || [])
        .filter(u => u.route_points && u.route_points.length > 1)
        .map(u => ({points: u.route_points, color: u.status === "Transporting" ? "#7dd3fc" : "#38bdf8", width: 4}));
    renderMapCanvas(hospCanvas, hospMapHud, {
        rolePrefix: "inbox",
        style,
        zoom: 13,
        centerLat: m.center[0],
        centerLon: m.center[1],
        routes,
        hospitals: m.hospitals || [],
        calls: m.calls || [],
        ambulances: m.ambulances || [],
        selectedCallId: null,
        selectedHospitalId: m.hospitals && m.hospitals[0] ? m.hospitals[0].hospital_id : null,
        hudText: `Hospital Live Map · Layer: ${(m.tile_styles && m.tile_styles[style]) || style} · Incoming units: ${(m.ambulances || []).length}`,
    });
}

/* ── AMBULANCE IN-VEHICLE MDT VIEW ─────────────────────────────────────────── */

function playWebDispatchSiren() {
    try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        const now = ctx.currentTime;
        [[880, 0, 0.14], [660, 0.14, 0.14], [880, 0.32, 0.14], [660, 0.46, 0.14]].forEach(([freq, offset, dur]) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = "triangle";
            osc.frequency.value = freq;
            gain.gain.setValueAtTime(0.12, now + offset);
            gain.gain.exponentialRampToValueAtTime(0.001, now + offset + dur);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(now + offset);
            osc.stop(now + offset + dur);
        });
    } catch (_) {}
}

async function loadAmbulance() {
    const offlineBanner = document.querySelector("#amb-offline-banner");
    try {
        ambState = await (await api("/api/ambulance/state")).json();
        try { localStorage.setItem("secverse_amb_cache", JSON.stringify(ambState)); } catch (_) {}
        if (offlineBanner) offlineBanner.hidden = true;
    } catch (err) {
        let cached = null;
        try { cached = JSON.parse(localStorage.getItem("secverse_amb_cache") || "null"); } catch (_) {}
        if (cached) {
            ambState = cached;
            if (offlineBanner) offlineBanner.hidden = false;
        } else {
            throw err;
        }
    }
    const cid = ambState && ambState.active_call ? ambState.active_call.call_id : null;
    if (cid && cid !== lastAmbCallId) {
        lastAmbCallId = cid;
        ambSirenMuted = false;
        const alertBox = document.querySelector("#amb-alert-banner");
        const c = ambState.active_call;
        if (alertBox) {
            document.querySelector("#amb-alert-title").textContent = `${c.call_id} · ${c.priority} Assigned`;
            document.querySelector("#amb-alert-sub").textContent = `${c.complaint} · ${c.location}`;
            alertBox.hidden = false;
        }
        if (!ambSirenMuted) playWebDispatchSiren();
    } else if (!cid) {
        lastAmbCallId = null;
        const alertBox = document.querySelector("#amb-alert-banner");
        if (alertBox) alertBox.hidden = true;
    }
    renderAmbulance();
}

async function ambulancePost(payload) {
    ambState = await (await api("/api/ambulance/action", payload)).json();
    renderAmbulance();
}

function renderAmbulance() {
    if (!ambState) return;
    const u = ambState.unit;
    const call = ambState.active_call;
    const hosp = ambState.target_hospital;
    const nav = ambState.navigation;

    if (ambFollowUnit) {
        ambViewLat = u.lat;
        ambViewLon = u.lon;
    }
    if (!ambMapStyle.options.length) {
        Object.entries(ambState.tile_styles).forEach(([k, label]) => {
            const opt = el("option", label);
            opt.value = k;
            ambMapStyle.append(opt);
        });
        ambMapStyle.value = mapStyle;
    }

    document.querySelector("#kpi-amb-status").textContent = u.status;
    document.querySelector("#kpi-amb-leg").textContent = nav.leg;
    document.querySelector("#kpi-amb-dist").textContent = (nav.distance_km || 0) + " km";
    document.querySelector("#kpi-amb-eta").textContent = nav.eta_min !== null && nav.eta_min !== undefined ? nav.eta_min + " min" : "—";

    ambNavLeg.textContent = "ACTIVE NAVIGATION · " + nav.leg.toUpperCase();
    ambNavInstruction.textContent = nav.instruction;
    ambNavSub.textContent = hosp
        ? `Destination ED: ${hosp.name} (${hosp.exchange_mode.toUpperCase()}) · Bearing ${nav.bearing_deg}° ${nav.direction}`
        : `Bearing ${nav.bearing_deg}° ${nav.direction} · Unit speed ${u.speed_kmh} km/h`;

    ambUnitHeading.textContent = call ? `${call.call_id} · ${call.priority}` : `${u.unit_id} · Standby`;
    const ambPhone = call && call.caller_phone ? ` · Callback: ${call.caller_phone}` : "";
    const ambAck = call ? (call.acknowledged ? " · Crew ACK" : " · Awaiting ACK") : "";
    ambCallDetail.textContent = call
        ? `${call.complaint} · ${call.location}${ambPhone}${ambAck} · Call status: ${call.status}`
        : "No active emergency call assigned. Monitor radio or wait for 112 dispatch.";
    renderMilestonesAndNotes(call, document.querySelector("#amb-milestones"), document.querySelector("#amb-note-list"));

    const ambAckBtn = document.querySelector("#amb-ack-btn");
    if (ambAckBtn) ambAckBtn.disabled = !call || Boolean(call.acknowledged);
    const ambContactBtn = document.querySelector("#amb-contact-btn");
    if (ambContactBtn) ambContactBtn.disabled = !call || Boolean(call.patient_contact_at);
    const ambBackupBtn = document.querySelector("#amb-backup-btn");
    if (ambBackupBtn) ambBackupBtn.disabled = !call;
    const ambMciBtn = document.querySelector("#amb-mci-btn");
    if (ambMciBtn) ambMciBtn.disabled = !call;
    const ambOosBtn = document.querySelector("#amb-oos-btn");
    if (ambOosBtn) {
        ambOosBtn.textContent = u.status === "Out of Service" ? "Return to service" : "Set OOS";
        ambOosBtn.disabled = u.status !== "Available" && u.status !== "Out of Service";
    }
    if (hosp && hosp.status === "Divert") {
        ambNavSub.textContent = `⚠ ED DIVERT ALERT: ${hosp.name} went on Divert — select another open ED below!`;
    }
    ambArrivedSceneBtn.disabled = !call || u.status !== "En Route";
    ambBeginTransportBtn.disabled = !call || (u.status !== "On Scene" && u.status !== "En Route");
    ambArrivedHospBtn.disabled = !call;

    const prevHosp = ambHospitalSelect.value;
    ambHospitalSelect.replaceChildren();
    ambState.hospitals.filter(h => h.status !== "Divert").forEach(h => {
        const opt = el("option", `${h.name} (${h.exchange_mode.toUpperCase()} · ED ${h.ed_beds_free})`);
        opt.value = h.hospital_id;
        ambHospitalSelect.append(opt);
    });
    if (hosp && Array.from(ambHospitalSelect.options).some(o => o.value === hosp.hospital_id)) {
        ambHospitalSelect.value = hosp.hospital_id;
    } else if (prevHosp && Array.from(ambHospitalSelect.options).some(o => o.value === prevHosp)) {
        ambHospitalSelect.value = prevHosp;
    }
    ambHospDetail.textContent = hosp
        ? `${hosp.name} · ${hosp.capability} · Exchange: ${hosp.exchange_mode.toUpperCase()}`
        : "No destination hospital assigned yet.";
    ambSetHospBtn.disabled = !call || !ambHospitalSelect.options.length;

    const prevEnc = ambEncounterSelect.value;
    ambEncounterSelect.replaceChildren();
    ambState.encounters.forEach(enc => {
        const tag = enc.reviewed ? "Reviewed" : "Needs review";
        const opt = el("option", enc.patient_id + " · " + enc.id.slice(0, 8) + " (" + tag + ")");
        opt.value = enc.id;
        ambEncounterSelect.append(opt);
    });
    if (!ambState.encounters.length) {
        const opt = el("option", "No linked desktop encounters available");
        opt.value = "";
        ambEncounterSelect.append(opt);
    } else if (prevEnc && ambState.encounters.some(e => e.id === prevEnc)) {
        ambEncounterSelect.value = prevEnc;
    }
    const canTransfer = Boolean(ambState.desktop_linked && ambEncounterSelect.value);
    ambAutoDeliverBtn.disabled = !canTransfer;
    ambQueueTransferBtn.disabled = !canTransfer;

    drawAmbMap();
}

function drawAmbMap() {
    if (!ambState || ambulanceDash.hidden) return;
    const u = ambState.unit;
    const nav = ambState.navigation;
    const routes = nav.route_points && nav.route_points.length > 1
        ? [{points: nav.route_points, color: u.status === "Transporting" ? "#93c5fd" : "#38bdf8", width: 4.5}]
        : [];
    renderMapCanvas(ambCanvas, ambMapHud, {
        rolePrefix: "ambulance",
        style: mapStyle,
        zoom: ambZoom,
        centerLat: ambViewLat,
        centerLon: ambViewLon,
        routes,
        hospitals: ambState.hospitals,
        calls: ambState.active_call ? [ambState.active_call] : [],
        ambulances: [{...u, highlight: true}],
        selectedCallId: ambState.active_call ? ambState.active_call.call_id : null,
        selectedHospitalId: ambState.target_hospital ? ambState.target_hospital.hospital_id : null,
        hudText: `MDT Zoom ${ambZoom} · ${nav.leg} · ${ambFollowUnit ? "Following unit" : "Manual pan"}`,
    });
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
    if (sessionInfo && sessionInfo.role === "operator") return loadOperator();
    if (sessionInfo && sessionInfo.role === "ambulance") return loadAmbulance();
    return loadHospital();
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
opMapStyle.addEventListener("change", () => {
    mapStyle = opMapStyle.value;
    drawCadMap();
    run(() => operatorPost({action: "set_map_style", style: mapStyle}), true);
});
document.querySelector("#op-refresh-hosp").addEventListener("click", () => run(() => operatorPost({action: "refresh_hospitals"})));
document.querySelector("#op-toggle-cad").addEventListener("click", () => run(() => operatorPost({action: "toggle_cad"})));
if (opToggleSim) opToggleSim.addEventListener("click", () => run(() => operatorPost({action: "toggle_simulation"})));
if (opSoundToggle) {
    opSoundToggle.addEventListener("click", () => {
        opSoundEnabled = !opSoundEnabled;
        opSoundToggle.textContent = opSoundEnabled ? "P1 Audio: On" : "P1 Audio: Off";
        if (opSoundEnabled) playAlertBeep();
    });
}
function updateIntakePaiPreview() {
    const protoSel = document.querySelector("#intake-protocol");
    const box = document.querySelector("#intake-pai-preview");
    if (!protoSel || !box || !opState || !Array.isArray(opState.protocols)) return;
    const chosen = opState.protocols.find(p => p.id === protoSel.value);
    if (!chosen) return;
    const prioSel = document.querySelector("#intake-priority");
    const breathing = document.querySelector("#intake-breathing") ? document.querySelector("#intake-breathing").checked : true;
    const conscious = document.querySelector("#intake-conscious") ? document.querySelector("#intake-conscious").checked : true;
    const bleeding = document.querySelector("#intake-bleeding") ? document.querySelector("#intake-bleeding").checked : false;
    if (prioSel) {
        if (!breathing || !conscious || bleeding) prioSel.value = "P1 Critical";
        else prioSel.value = chosen.default_priority;
    }
    const items = (chosen.pai || []).map((line, i) => el("div", `PAI ${i + 1}: ${line}`, "note-row"));
    box.replaceChildren(...items);
}

if (opIntakeToggle && opIntakeCard) {
    opIntakeToggle.addEventListener("click", () => { opIntakeCard.hidden = !opIntakeCard.hidden; updateIntakePaiPreview(); });
    ["#intake-protocol", "#intake-conscious", "#intake-breathing", "#intake-bleeding"].forEach(sel => {
        const node = document.querySelector(sel);
        if (node) node.addEventListener("change", updateIntakePaiPreview);
    });
    opIntakeCard.addEventListener("submit", ev => {
        ev.preventDefault();
        run(async () => {
            await operatorPost({
                action: "create_call",
                caller_phone: document.querySelector("#intake-phone").value,
                triage_protocol: document.querySelector("#intake-protocol").value,
                priority: document.querySelector("#intake-priority").value,
                complaint: document.querySelector("#intake-complaint").value,
                location: document.querySelector("#intake-location").value,
                lat: document.querySelector("#intake-lat").value,
                lon: document.querySelector("#intake-lon").value,
                conscious: document.querySelector("#intake-conscious").checked,
                breathing: document.querySelector("#intake-breathing").checked,
                severe_bleeding: document.querySelector("#intake-bleeding").checked,
                triage_notes: document.querySelector("#intake-notes").value,
                auto_dispatch: document.querySelector("#intake-auto-dispatch").checked,
            });
            opIntakeCard.reset();
            opIntakeCard.hidden = true;
            statusNode.textContent = "112 incident logged and synced.";
        });
    });
}
const opPrefetchBtn = document.querySelector("#op-prefetch-btn");
if (opPrefetchBtn) opPrefetchBtn.addEventListener("click", () => run(() => operatorPost({action: "prefetch_tiles"})));
const opExportCsv = document.querySelector("#op-export-csv");
if (opExportCsv) opExportCsv.addEventListener("click", () => run(async () => {
    await download(await api("/api/operator/incidents.csv"), "secverse-cad-incidents.csv");
}));
document.querySelector("#op-new-call").addEventListener("click", () => run(() => operatorPost({action: "new_call"})));
document.querySelector("#op-note-send").addEventListener("click", () => {
    const inp = document.querySelector("#op-note-text");
    const txt = inp ? inp.value.trim() : "";
    if (!txt || !selectedCallId) return;
    run(async () => {
        await operatorPost({action: "add_note", call_id: selectedCallId, text: txt});
        inp.value = "";
    });
});
const hospCapSave = document.querySelector("#hosp-cap-save");
if (hospCapSave) {
    hospCapSave.addEventListener("click", () => run(async () => {
        latestHospitalData = await (await api("/api/inbox/capacity", {
            hospital_id: document.querySelector("#hosp-cap-unit").value,
            status: document.querySelector("#hosp-cap-status").value,
            ed_beds_free: Number(document.querySelector("#hosp-ed-beds").value || 0),
            icu_beds_free: Number(document.querySelector("#hosp-icu-beds").value || 0),
        })).json();
        renderHospital();
        statusNode.textContent = "Hospital ED status & bed capacity updated across 112 dispatch.";
    }));
}
const hospCapUnit = document.querySelector("#hosp-cap-unit");
if (hospCapUnit) {
    hospCapUnit.addEventListener("change", () => { hospCapHydratedFor = ""; renderHospital(); });
}
const hospNoteSend = document.querySelector("#hosp-note-send");
if (hospNoteSend) {
    hospNoteSend.addEventListener("click", () => {
        const callSel = document.querySelector("#hosp-note-call");
        const inp = document.querySelector("#hosp-note-text");
        if (!callSel || !callSel.value || !inp || !inp.value.trim()) return;
        run(async () => {
            latestHospitalData = await (await api("/api/inbox/note", {
                call_id: callSel.value, text: inp.value.trim(),
            })).json();
            inp.value = "";
            renderHospital();
        });
    });
}
const hospActSave = document.querySelector("#hosp-act-save");
if (hospActSave) {
    hospActSave.addEventListener("click", () => {
        const callSel = document.querySelector("#hosp-note-call");
        if (!callSel || !callSel.value) return;
        run(async () => {
            latestHospitalData = await (await api("/api/inbox/activation", {
                call_id: callSel.value,
                ed_activation: document.querySelector("#hosp-act-type").value,
                ed_bay: document.querySelector("#hosp-act-bay").value,
            })).json();
            renderHospital();
            statusNode.textContent = "ED activation & receiving bay updated across ambulance and CAD.";
        });
    });
}
document.querySelector("#op-dispatch-btn").addEventListener("click", () => run(() => operatorPost({
    action: "dispatch_nearest", call_id: selectedCallId, unit_id: opUnitSelect.value || null,
})));
const opBackupBtn = document.querySelector("#op-backup-btn");
if (opBackupBtn) opBackupBtn.addEventListener("click", () => run(() => operatorPost({
    action: "dispatch_backup", call_id: selectedCallId, unit_id: opUnitSelect.value || null,
})));
const opRecallBtn = document.querySelector("#op-recall-btn");
if (opRecallBtn) opRecallBtn.addEventListener("click", () => run(() => operatorPost({
    action: "recall_unit", call_id: selectedCallId, unit_id: opUnitSelect.value || null,
})));
const opMergeBtn = document.querySelector("#op-merge-btn");
if (opMergeBtn) opMergeBtn.addEventListener("click", () => {
    const dup = document.querySelector("#op-merge-select");
    if (!dup || !dup.value || !selectedCallId) return;
    run(() => operatorPost({
        action: "merge_calls", primary_call_id: selectedCallId, duplicate_call_id: dup.value,
    }));
});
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
    ["#tab-logins", "#op-logins-wrap"],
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
cadCanvas.addEventListener("mousedown", ev => { dragOrigin = {x: ev.clientX, y: ev.clientY, startX: ev.clientX, startY: ev.clientY}; dragTarget = "operator"; });
cadCanvas.addEventListener("click", ev => {
    if (!opIntakeCard || opIntakeCard.hidden) return;
    const rect = cadCanvas.getBoundingClientRect();
    const scale = 256 * Math.pow(2, mapZoom);
    const siny = Math.sin((viewLat * Math.PI) / 180);
    const cpx = ((viewLon + 180) / 360) * scale;
    const cpy = (0.5 - Math.log((1 + siny) / (1 - siny)) / (4 * Math.PI)) * scale;
    const wx = cpx - rect.width / 2 + (ev.clientX - rect.left);
    const wy = cpy - rect.height / 2 + (ev.clientY - rect.top);
    const lon = (wx / scale) * 360 - 180;
    const n = Math.PI - (2 * Math.PI * wy) / scale;
    const lat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    document.querySelector("#intake-lat").value = lat.toFixed(5);
    document.querySelector("#intake-lon").value = lon.toFixed(5);
});
ambCanvas.addEventListener("wheel", ev => {
    ev.preventDefault();
    ambZoom = Math.min(17, Math.max(4, ambZoom + (ev.deltaY < 0 ? 1 : -1)));
    drawAmbMap();
}, {passive: false});
ambCanvas.addEventListener("mousedown", ev => {
    dragOrigin = {x: ev.clientX, y: ev.clientY};
    dragTarget = "ambulance";
    ambFollowUnit = false;
});
window.addEventListener("mouseup", () => { dragOrigin = null; dragTarget = null; });
window.addEventListener("mousemove", ev => {
    if (!dragOrigin) return;
    const dx = ev.clientX - dragOrigin.x;
    const dy = ev.clientY - dragOrigin.y;
    dragOrigin = {x: ev.clientX, y: ev.clientY};
    const isAmb = dragTarget === "ambulance";
    const zoom = isAmb ? ambZoom : mapZoom;
    const lat = isAmb ? ambViewLat : viewLat;
    const scale = 256 * Math.pow(2, zoom);
    const nextLon = (isAmb ? ambViewLon : viewLon) - (dx / scale) * 360;
    const siny = Math.sin((lat * Math.PI) / 180);
    const yNorm = 0.5 - Math.log((1 + siny) / (1 - siny)) / (4 * Math.PI) - dy / scale;
    const clipped = Math.min(0.99, Math.max(0.01, yNorm));
    const n = Math.PI - 2 * Math.PI * clipped;
    const nextLat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    if (isAmb) {
        ambViewLat = nextLat;
        ambViewLon = nextLon;
        drawAmbMap();
    } else {
        viewLat = nextLat;
        viewLon = nextLon;
        drawCadMap();
    }
});

// Ambulance MDT controls
ambMapStyle.addEventListener("change", () => { mapStyle = ambMapStyle.value; drawAmbMap(); });
document.querySelector("#amb-zoom-in").addEventListener("click", () => { ambZoom = Math.min(17, ambZoom + 1); drawAmbMap(); });
document.querySelector("#amb-zoom-out").addEventListener("click", () => { ambZoom = Math.max(4, ambZoom - 1); drawAmbMap(); });
document.querySelector("#amb-recenter").addEventListener("click", () => {
    if (ambState) {
        ambFollowUnit = true;
        ambViewLat = ambState.unit.lat;
        ambViewLon = ambState.unit.lon;
        ambZoom = 14;
        drawAmbMap();
    }
});
const ambAckBtn = document.querySelector("#amb-ack-btn");
if (ambAckBtn) ambAckBtn.addEventListener("click", () => run(() => ambulancePost({action: "acknowledge"})));
const ambContactBtn = document.querySelector("#amb-contact-btn");
if (ambContactBtn) ambContactBtn.addEventListener("click", () => run(() => ambulancePost({action: "patient_contact"})));
const ambBackupBtn = document.querySelector("#amb-backup-btn");
if (ambBackupBtn) ambBackupBtn.addEventListener("click", () => run(() => ambulancePost({action: "request_backup"})));
const ambMciBtn = document.querySelector("#amb-mci-btn");
if (ambMciBtn) ambMciBtn.addEventListener("click", () => run(() => ambulancePost({action: "escalate_mci"})));
const ambOosBtn = document.querySelector("#amb-oos-btn");
if (ambOosBtn) ambOosBtn.addEventListener("click", () => run(() => ambulancePost({action: "toggle_oos"})));
const ambNoteSend = document.querySelector("#amb-note-send");
if (ambNoteSend) {
    ambNoteSend.addEventListener("click", () => {
        const inp = document.querySelector("#amb-note-text");
        if (!inp || !inp.value.trim()) return;
        run(async () => {
            await ambulancePost({action: "add_note", text: inp.value.trim()});
            inp.value = "";
        });
    });
}
ambArrivedSceneBtn.addEventListener("click", () => run(() => ambulancePost({action: "arrived_scene"})));
ambBeginTransportBtn.addEventListener("click", () => run(() => ambulancePost({
    action: "begin_transport", hospital_id: ambHospitalSelect.value || null,
})));
ambArrivedHospBtn.addEventListener("click", () => run(() => ambulancePost({action: "arrived_hospital"})));
ambSetHospBtn.addEventListener("click", () => run(() => ambulancePost({
    action: "set_hospital", hospital_id: ambHospitalSelect.value,
})));
ambAutoDeliverBtn.addEventListener("click", () => run(() => {
    const hosp = ambState && ambState.target_hospital;
    return ambulancePost({
        action: "auto_deliver",
        encounter_id: ambEncounterSelect.value,
        facility: hosp ? hosp.exchange_facility : "demo-fhir",
    });
}));
ambQueueTransferBtn.addEventListener("click", () => run(() => {
    const hosp = ambState && ambState.target_hospital;
    return ambulancePost({
        action: "queue_transfer",
        encounter_id: ambEncounterSelect.value,
        facility: hosp ? hosp.exchange_facility : "demo-fhir",
    });
}));
const ambDismissBtn = document.querySelector("#amb-alert-dismiss");
if (ambDismissBtn) {
    ambDismissBtn.addEventListener("click", () => {
        ambSirenMuted = true;
        document.querySelector("#amb-alert-banner").hidden = true;
    });
}
ambGpsBtn.addEventListener("click", () => {
    if (gpsWatchId !== null) {
        stopGpsWatch();
        statusNode.textContent = "Live browser GPS stopped.";
        return;
    }
    if (!navigator.geolocation) {
        statusNode.textContent = "Browser geolocation unavailable on this device.";
        return;
    }
    ambGpsBtn.textContent = "Stop live GPS";
    statusNode.textContent = "Waiting for device GPS fix...";
    gpsWatchId = navigator.geolocation.watchPosition(
        pos => {
            const c = pos.coords;
            run(() => ambulancePost({
                action: "update_location",
                lat: c.latitude,
                lon: c.longitude,
                speed_kmh: c.speed !== null && c.speed >= 0 ? Math.round(c.speed * 3.6) : null,
                heading_deg: c.heading !== null && !Number.isNaN(c.heading) ? c.heading : null,
            }), true);
        },
        err => {
            statusNode.textContent = "GPS error: " + err.message;
            stopGpsWatch();
        },
        {enableHighAccuracy: true, maximumAge: 3000, timeout: 10000}
    );
});

[
    ["#launch-operator-tab", "/operator"],
    ["#launch-hospital-tab", "/hospital"],
    ["#launch-ambulance-tab", "/ambulance"],
].forEach(([sel, route]) => {
    const btn = document.querySelector(sel);
    if (btn) btn.addEventListener("click", () => { window.open(route, "_blank", "noopener"); });
});

if (PORTAL_MODE !== "launcher") {
    try {
        const saved = sessionStorage.getItem("secverse_token_" + PORTAL_MODE);
        if (saved) {
            token = saved;
            run(() => signIn()).catch(() => {
                token = "";
                try { sessionStorage.removeItem("secverse_token_" + PORTAL_MODE); } catch (_) {}
            });
        }
    } catch (_) {}
}
