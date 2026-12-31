"use strict";

const form = document.querySelector("#signin");
const tokenField = document.querySelector("#token");
const inbox = document.querySelector("#inbox");
const hospital = document.querySelector("#hospital");
const transfers = document.querySelector("#transfers");
const chartSection = document.querySelector("#chart-section");
const charts = document.querySelector("#charts");
const status = document.querySelector("#status");
let token = "";
let busy = false;

const labels = {
    awaiting_request: "Waiting for hospital request",
    consent_requested: "Waiting for simulated consent",
    available: "Ready to retrieve",
    retrieved: "Retrieved · awaiting acknowledgment",
    accepted: "Acknowledged by this hospital",
};

async function call(path, body) {
    const headers = {Authorization: "Bearer " + token};
    const options = {headers, cache: "no-store", signal: AbortSignal.timeout(10000)};
    if (body) {
        headers["Content-Type"] = "application/json";
        options.method = "POST";
        options.body = JSON.stringify(body);
    }
    const result = await fetch(path, options);
    if (!result.ok) {
        const data = await result.json();
        throw new Error(data.error);
    }
    return result;
}

function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

async function download(response, filename) {
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function run(action) {
    if (busy) return;
    busy = true;
    status.textContent = "";
    document.querySelectorAll("button").forEach(node => { node.disabled = true; });
    try {
        await action();
    } catch (error) {
        status.textContent = error.message;
    } finally {
        busy = false;
        document.querySelectorAll("button").forEach(node => { node.disabled = false; });
    }
}

async function load() {
    const data = await (await call("/api/inbox")).json();
    hospital.textContent = data.hospital;
    transfers.replaceChildren(...data.transfers.map(transfer => card(transfer, data.mode)));
    if (!data.transfers.length) transfers.append(element("p", "No assigned handovers."));
    charts.replaceChildren(...data.charts.map(chart => {
        const row = element("li", chart.reference + " ");
        const button = element("button", "Download imported chart");
        button.type = "button";
        button.addEventListener("click", () => run(async () => {
            await download(await call("/api/charts/" + chart.encounter), "imported-handover.fhir.json");
        }));
        row.append(button);
        return row;
    }));
    chartSection.hidden = !data.charts.length;
    inbox.hidden = false;
    form.hidden = true;
}

function card(transfer, mode) {
    const item = document.createElement("article");
    const actions = document.createElement("div");
    actions.className = "controls";
    item.append(element("h3", "Encounter " + transfer.encounter),
        element("p", labels[transfer.state] + " · Handover version " + transfer.version), actions);
    const reference = document.createElement("input");
    reference.placeholder = "Receiving encounter reference";
    reference.setAttribute("aria-label", "Synthetic receiving encounter reference");
    reference.maxLength = 64;
    const downloads = {pdf: "handover.pdf", fhir: "handover.fhir.json", supplement: "supplement.pdf"};

    function button(title, action) {
        const control = element("button", title);
        control.type = "button";
        control.addEventListener("click", () => run(async () => {
            const body = {version: transfer.version};
            if (action === "accept") body.receipt = reference.value.trim();
            const response = await call("/api/inbox/" + transfer.encounter + "/" + action, body);
            if (downloads[action]) {
                await download(response, downloads[action]);
            }
            await load();
        }));
        actions.append(control);
    }

    if (transfer.state === "awaiting_request") button("Request handover", "request");
    if (["available", "retrieved", "accepted"].includes(transfer.state)) {
        if (mode === "fhir") button("Retrieve FHIR document", "fhir");
        button("Download handover PDF", "pdf");
        if (transfer.has_supplement) button("Download supplement", "supplement");
    }
    if (transfer.state === "retrieved" && mode === "fhir") {
        button("Import into demo chart", "import");
    }
    if (transfer.state === "retrieved" && mode === "pdf") {
        actions.append(reference);
        button("Acknowledge receipt", "accept");
    }
    if (transfer.receipt) item.append(element("p", "Receiving reference " + transfer.receipt));
    return item;
}

form.addEventListener("submit", event => {
    event.preventDefault();
    run(async () => {
        token = tokenField.value.trim();
        tokenField.value = "";
        try {
            await load();
        } catch (error) {
            token = "";
            throw error;
        }
    });
});
document.querySelector("#refresh").addEventListener("click", () => run(load));
document.querySelector("#signout").addEventListener("click", () => {
    token = "";
    transfers.replaceChildren();
    charts.replaceChildren();
    chartSection.hidden = true;
    inbox.hidden = true;
    form.hidden = false;
    status.textContent = "";
    tokenField.focus();
});
