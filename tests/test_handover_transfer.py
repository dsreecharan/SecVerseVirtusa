import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from threading import Thread

import pytest
import requests

from app.encounters import Encounters
from app.handover_transfer import LOCAL_RELAY_CREDENTIALS, Outbox, RelayClient, local_hospital_tokens, reviewed_snapshot
from app.storage import Store, dpapi
from app.transfer_relay import RelayServer, RelayStore
from scripts.handover_demo import CREDENTIALS_FILE, credentials, seed_encounter


@contextmanager
def relay(root, config, port=0):
    store = RelayStore(root / "relay.sqlite3", bytes.fromhex(config["key"]))
    with RelayServer(port, store, config["sender"], config["hospitals"]) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", server.server_port
        finally:
            server.shutdown()
            thread.join()


def hospital(url, auth, name, path="", payload=None):
    token = auth["hospitals"][name]
    with requests.Session() as session:
        session.trust_env = False
        return session.request("GET" if payload is None else "POST", url + "/api/inbox" + path, json=payload,
                               headers={"Authorization": f"Bearer {token}"}, timeout=5)


def test_fhir_handover_retries_offline_and_stays_with_original_hospital(tmp_path):
    desktop = tmp_path / "desktop"
    store = Store(desktop)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    auth = credentials(tmp_path)
    outbox = Outbox(desktop)
    outbox.queue(encounter, "demo-fhir")
    outbox.queue(encounter, "demo-fhir")
    with pytest.raises(ValueError, match="already has a receiving hospital"):
        outbox.queue(encounter, "demo-pdf")
    assert outbox.rows()[0]["version"] == 1

    with relay(tmp_path, auth) as (_, port):
        pass
    url = f"http://127.0.0.1:{port}"
    client = RelayClient(url, auth["sender"])
    outbox.sync(client)
    assert outbox.rows()[0]["state"] == "queued"
    assert "retry" in outbox.rows()[0]["message"]
    with closing(sqlite3.connect(outbox.path)) as db:
        packet = db.execute("SELECT package FROM outbox").fetchone()[0]
    assert b"Composition" not in packet
    original = json.loads(dpapi(packet, decrypt=True))
    assert "utterances" not in json.dumps(original)

    with relay(tmp_path, credentials(tmp_path), port):
        outbox = Outbox(desktop)
        outbox.sync(client)
        assert outbox.rows()[0]["state"] == "awaiting_request"
        assert hospital(url, auth, "demo-pdf").json()["transfers"] == []
        path = "/" + encounter
        assignment = {"version": 1}
        assert hospital(url, auth, "demo-fhir", path + "/pdf", assignment).status_code == 409
        assert hospital(url, auth, "demo-pdf", path + "/request", assignment).status_code == 404
        assert hospital(url, auth, "demo-fhir", path + "/request", assignment).json()["state"] == "consent_requested"
        assert hospital(url, auth, "demo-fhir", path + "/fhir", assignment).status_code == 409
        outbox.sync(client)
        outbox.approve(client, encounter, 1)
        outbox.sync(client)
        assert outbox.rows()[0]["state"] == "available"
        assert hospital(url, auth, "demo-fhir", path + "/pdf", assignment).content.startswith(b"%PDF-")
        assert hospital(url, auth, "demo-fhir", path + "/import", assignment).status_code == 409
        response = hospital(url, auth, "demo-fhir", path + "/fhir", assignment)
        assert response.status_code == 200
        assert response.headers["Content-Type"] == "application/fhir+json"
        bundle = response.json()
        assert bundle["type"] == "document" and bundle["entry"][0]["resource"]["resourceType"] == "Composition"
        assert bundle["entry"][0]["resource"]["status"] == "final"
        assert len({item["fullUrl"] for item in bundle["entry"]}) == len(bundle["entry"])
        resources = [item["resource"] for item in bundle["entry"]]
        drug = next(item for item in resources if item["resourceType"] == "MedicationAdministration")
        assert drug["medicationCodeableConcept"]["text"].lower() == "ondansetron"
        assert drug["dosage"] == {"dose": {"value": 4, "unit": "mg"}, "route": {"text": "intravenously"}}
        assert any(item["resourceType"] == "Procedure" for item in resources)
        reference = f"SIM-CHART-{encounter}"
        assert hospital(url, auth, "demo-fhir", path + "/import", assignment).json()["state"] == "accepted"
        assert hospital(url, auth, "demo-fhir", path + "/import", assignment).json()["receipt"] == reference
        charts = hospital(url, auth, "demo-fhir").json()["charts"]
        assert len(charts) == 1 and charts[0]["document_id"] == bundle["id"]
        assert hospital(url, auth, "demo-pdf").json()["charts"] == []
        outbox.sync(client)
        assert outbox.rows()[0]["message"] == f"Receipt {reference}"
        retry = {**original, "version": 1, "facility": "demo-fhir"}
        assert client.call("PUT", "/api/transfers" + path, retry)["state"] == "accepted"

        with pytest.raises(ValueError, match="409"):
            client.call("PUT", "/api/transfers" + path, {**retry, "version": 2, "facility": "demo-pdf"})
        assert hospital(url, auth, "demo-pdf").json()["transfers"] == []
        assert hospital(url, auth, "demo-pdf", path + "/pdf", assignment).status_code == 404
        assert hospital(url, auth, "demo-fhir").json()["transfers"][0]["receipt"] == reference
        assert hospital(url, auth, "demo-fhir").json()["charts"] == charts
        chart_path = url + "/api/charts" + path
        assert requests.get(chart_path, headers={"Authorization": "Bearer " + auth["hospitals"]["demo-fhir"]},
                            timeout=5).json() == bundle
        assert requests.get(chart_path, headers={"Authorization": "Bearer " + auth["hospitals"]["demo-pdf"]},
                            timeout=5).status_code == 404
        assert requests.get(url + "/", timeout=5).status_code == 200
        assert requests.get(url + "/inbox.js", timeout=5).status_code == 200
        assert requests.get(url + "/api/inbox", timeout=5).status_code == 401
    with closing(sqlite3.connect(tmp_path / "relay.sqlite3")) as db:
        events = [row[0] for row in db.execute("SELECT action FROM relay_audit ORDER BY id")]
        assert events.count("assigned") == events.count("import") == 1
        assert "amended" not in events
        assert b"Composition" not in db.execute("SELECT packet FROM transfers").fetchone()[0]
        charts = db.execute("SELECT bundle FROM demo_hospital_charts").fetchall()
        assert len(charts) == 1 and b"Composition" not in charts[0][0]


def test_pdf_handover_goes_directly_from_ambulance_to_pdf_hospital(tmp_path):
    desktop = tmp_path / "desktop"
    store = Store(desktop)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    auth = credentials(tmp_path)
    outbox = Outbox(desktop)
    outbox.queue(encounter, "demo-pdf")
    with relay(tmp_path, auth) as (url, _):
        client = RelayClient(url, auth["sender"])
        outbox.sync(client)
        assert outbox.rows()[0]["state"] == "available"
        assert hospital(url, auth, "demo-fhir").json()["transfers"] == []
        path = "/" + encounter
        assignment = {"version": 1}
        assert hospital(url, auth, "demo-pdf", path + "/fhir", assignment).status_code == 404
        document = hospital(url, auth, "demo-pdf", path + "/pdf", assignment)
        assert document.content.startswith(b"%PDF-")
        assert document.headers["Cache-Control"] == "no-store"
        assert hospital(url, auth, "demo-pdf", path + "/import", assignment).status_code == 409
        assert hospital(url, auth, "demo-pdf", path + "/accept",
                        {**assignment, "receipt": "DEMO-B-001"}).json()["state"] == "accepted"
        assert hospital(url, auth, "demo-pdf", path + "/accept",
                        {**assignment, "receipt": "DEMO-B-001"}).status_code == 200
        assert hospital(url, auth, "demo-pdf", path + "/accept",
                        {**assignment, "receipt": "DIFFERENT"}).status_code == 409
        outbox.sync(client)
        assert outbox.rows()[0]["message"] == "Receipt DEMO-B-001"
    with closing(sqlite3.connect(tmp_path / "relay.sqlite3")) as db:
        events = [row[0] for row in db.execute("SELECT action FROM relay_audit ORDER BY id")]
        assert events == ["assigned", "pdf", "accept"]


def test_legacy_pending_recipient_change_preserves_delivered_handover(tmp_path):
    desktop = tmp_path / "desktop"
    store = Store(desktop)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    auth = credentials(tmp_path)
    outbox = Outbox(desktop)
    outbox.queue(encounter, "demo-fhir")
    with relay(tmp_path, auth) as (url, _):
        client = RelayClient(url, auth["sender"])
        outbox.sync(client)
        with outbox.write() as db:
            db.execute("UPDATE outbox SET version=2,facility='demo-pdf',state='queued' WHERE encounter=?", (encounter,))
        outbox.sync(client)
        row = outbox.rows()[0]
        assert (row["facility"], row["version"], row["state"]) == ("demo-fhir", 1, "awaiting_request")
        assert hospital(url, auth, "demo-pdf").json()["transfers"] == []


def test_invalidated_revision_stays_offline_and_draft_cannot_be_queued(tmp_path):
    auth = credentials(tmp_path)
    data = tmp_path / "desktop"
    store = Store(data)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    outbox = Outbox(data)
    outbox.queue(encounter, "demo-pdf")
    record = store.get(encounter)
    record["events"][0]["label"] = "Updated synthetic observation"
    store.save(record, "entry_manually_edited", {})
    with relay(tmp_path, auth) as (url, _):
        client = RelayClient(url, auth["sender"])
        outbox.sync(client)
        assert outbox.rows()[0]["state"] == "needs_review"
        assert hospital(url, auth, "demo-pdf").json()["transfers"] == []
        outbox.queue(encounter, "demo-pdf")
        outbox.sync(client)
        assert outbox.rows()[0]["state"] == "available"

    workflow = Encounters(store, lambda _: [])
    workflow.start()
    with pytest.raises(ValueError, match="Close and review"):
        outbox.queue(workflow.active_id, "demo-fhir")


def test_updated_encounter_requires_new_version_before_consent_approval(tmp_path):
    auth = credentials(tmp_path)
    data = tmp_path / "desktop"
    store = Store(data)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    outbox = Outbox(data)
    outbox.queue(encounter, "demo-fhir")
    with relay(tmp_path, auth) as (url, _):
        client = RelayClient(url, auth["sender"])
        outbox.sync(client)
        path = "/" + encounter
        assert hospital(url, auth, "demo-fhir", path + "/request", {"version": 1}).status_code == 200
        outbox.sync(client)
        store.save(store.get(encounter), "entry_manually_edited", {})
        outbox.approve(client, encounter, 1)
        assert outbox.rows()[0]["state"] == "needs_review"
        assert hospital(url, auth, "demo-fhir", path + "/fhir", {"version": 1}).status_code == 409
        assert reviewed_snapshot(store, encounter)[1]["action"] == "entry_manually_edited"
        outbox.queue(encounter, "demo-fhir")
        outbox.sync(client)
        row = outbox.rows()[0]
        assert (row["facility"], row["version"], row["state"]) == ("demo-fhir", 2, "awaiting_request")
        assert hospital(url, auth, "demo-fhir", path + "/request", {"version": 1}).status_code == 409


def test_desktop_hospital_exchange_navigates_and_operates_transfer(tmp_path, monkeypatch):
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QApplication, QMessageBox

    from app.settings import Settings
    from app.ui import HANDOVER_PAGE, HOSPITAL_EXCHANGE_PAGE, Window

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    data = tmp_path / "desktop"
    store = Store(data)
    seed_encounter(store)
    encounter = store.records()[0]["id"]
    auth = credentials(tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)

    def finish_job(panel):
        deadline = time.monotonic() + 10
        while panel.future is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert panel.future is None

    with relay(tmp_path, auth) as (url, _):
        monkeypatch.setenv("SECVERSE_RELAY_URL", url)
        monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
        monkeypatch.setenv(LOCAL_RELAY_CREDENTIALS, str(tmp_path / CREDENTIALS_FILE))
        assert not local_hospital_tokens(("https://relay.test", auth["sender"]))
        assert not local_hospital_tokens((url, secrets.token_urlsafe(32)))
        window = Window(Settings(tmp_path / "models", data), start_worker=False)
        try:
            window.show()
            window.navigation.button(HOSPITAL_EXCHANGE_PAGE).click()
            panel = window.transfer_panel
            finish_job(panel)
            assert panel.isVisible()
            assert window.heading.text() == "Hospital exchange"
            assert panel.encounter.currentData() == encounter
            assert not panel.queue.isEnabled()
            panel.facility.setCurrentIndex(panel.facility.findData("demo-fhir"))

            panel.queue.click()
            finish_job(panel)
            assert "Waiting for the hospital" in panel.status.text()
            assert not panel.facility.isEnabled()
            assert panel.queue.text() == "Queue update"
            assert hospital(url, auth, "demo-fhir", f"/{encounter}/request", {"version": 1}).status_code == 200
            panel.sync.click()
            finish_job(panel)
            assert panel.approve.isVisible() and panel.approve.isEnabled()
            panel.approve.click()
            finish_job(panel)
            assert "Available to the assigned hospital" in panel.status.text()

            panel.copy_token_buttons["demo-fhir"].click()
            assert app.clipboard().text() == auth["hospitals"]["demo-fhir"]
            panel.open_inbox_button.click()
            assert opened == [url + "/"]
            panel.facility.setCurrentIndex(panel.facility.findData("demo-pdf"))
            assert panel.facility.currentData() == "demo-fhir"
            assert "Demo Hospital A" in panel.assignment.text()
            panel.copy_token_buttons["demo-pdf"].click()
            assert app.clipboard().text() == auth["hospitals"]["demo-pdf"]

            window.navigate(HANDOVER_PAGE)
            window.report_encounter_id = encounter
            window.transfer_button.click()
            finish_job(panel)
            assert window.stack.currentIndex() == HOSPITAL_EXCHANGE_PAGE
            assert panel.encounter.currentData() == encounter
        finally:
            app.clipboard().clear()
            window.close()
            app.processEvents()
