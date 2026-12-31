from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import ThreadingHTTPServer

import pytest

from app.exchange import (
    ExchangeService,
    HandoverRelay,
    RelayHTTPClient,
    create_jury_demo_encounters,
    make_relay_handler,
)
from app.reporting import fhir_document, validate_fhir_document
from app.settings import Settings
from app.storage import Store


def test_fhir_document_starts_with_composition_and_excludes_raw_transcripts(tmp_path):
    store = Store(tmp_path)
    enc1, _ = create_jury_demo_encounters(store)
    record = store.get(enc1)
    bundle = fhir_document(record, "pkg-1", record["closed_at"])
    validate_fhir_document(bundle)
    assert bundle["type"] == "document"
    assert bundle["entry"][0]["resource"]["resourceType"] == "Composition"
    raw = json.dumps(bundle)
    assert "The patient reports severe right shoulder pain." not in raw
    assert "Aspirin 300 mg was given orally." not in raw
    assert "utterances" not in raw


def test_encrypted_outbox_retry_versioning_and_privacy_boundary(tmp_path):
    store = Store(tmp_path / "data")
    enc1, enc2 = create_jury_demo_encounters(store)
    service = ExchangeService(store, tmp_path / "data")

    # 1. Simulate offline outbox queuing + retry
    service.relay_online = False
    queued = service.queue_handover(enc1, "HOSP-EHOSP")
    assert queued["delivery_state"] == "retry_scheduled"
    assert queued["version"] == 1
    assert b"aspirin" not in service.outbox.path.read_bytes().lower()

    service.relay_online = True
    retried = service.retry_pending()
    assert len(retried) == 1
    assert retried[0]["delivery_state"] == "uploaded_to_relay"

    # Verify raw audio/transcripts/audit are absent from relay package
    pkg = service.relay.packages[queued["package_id"]]
    assert "utterances" not in pkg
    assert "audit" not in pkg
    assert "encounter" not in pkg

    # 2. Consent gate before retrieval
    service.request_hospital_pull(queued["package_id"])
    with pytest.raises(PermissionError):
        service.hospital_retrieve_and_ack(queued["package_id"])

    service.approve_simulated_consent(queued["package_id"])
    acked1, imported1 = service.hospital_retrieve_and_ack(queued["package_id"])
    assert acked1["delivery_state"] == "acknowledged"
    assert acked1["ack_mode"] == "fhir_import"
    assert acked1["hospital_chart_ref"].startswith("EHOSP-")
    assert imported1["composition_title"] == "Prehospital Clinical Handover Document"

    # 3. Later correction to same hospital creates version 2
    v2 = service.queue_handover(enc1, "HOSP-EHOSP")
    assert v2["version"] == 2

    # 4. Second encounter to PDF-only hospital with manual acknowledgment
    pdf_entry = service.queue_handover(enc2, "HOSP-PDF")
    service.request_hospital_pull(pdf_entry["package_id"])
    service.approve_simulated_consent(pdf_entry["package_id"])
    acked2, imported2 = service.hospital_retrieve_and_ack(pdf_entry["package_id"], "HMIS-PDF-4029")
    assert acked2["delivery_state"] == "acknowledged"
    assert acked2["ack_mode"] == "pdf_manual"
    assert acked2["hospital_chart_ref"] == "HMIS-PDF-4029"
    assert imported2["pdf_bytes"] > 500


def test_standalone_http_relay_round_trip(tmp_path):
    store = Store(tmp_path / "data")
    enc1, _ = create_jury_demo_encounters(store)
    relay = HandoverRelay()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(relay))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        service = ExchangeService(store, tmp_path / "data", relay=RelayHTTPClient(f"http://127.0.0.1:{port}"))
        entry = service.queue_handover(enc1, "HOSP-ESUSH")
        assert entry["delivery_state"] == "uploaded_to_relay"
        service.request_hospital_pull(entry["package_id"])
        service.approve_simulated_consent(entry["package_id"])
        acked, _ = service.hospital_retrieve_and_ack(entry["package_id"])
        assert acked["delivery_state"] == "acknowledged"
        assert acked["hospital_chart_ref"].startswith("ESUSH-")
    finally:
        server.shutdown()
        server.server_close()


def test_hospital_exchange_ui_workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    import requests as http_requests
    from PySide6.QtWidgets import QApplication
    from app.handover_transfer import LOCAL_RELAY_CREDENTIALS
    from app.transfer_relay import RelayServer, RelayStore
    from app.ui import HOSPITAL_EXCHANGE_PAGE, PAGES, Window
    from scripts.handover_demo import CREDENTIALS_FILE, credentials

    auth = credentials(tmp_path)
    store = RelayStore(tmp_path / "relay.sqlite3", bytes.fromhex(auth["key"]))
    server = RelayServer(0, store, auth["sender"], auth["hospitals"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("SECVERSE_RELAY_URL", url)
        monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
        monkeypatch.setenv(LOCAL_RELAY_CREDENTIALS, str(tmp_path / CREDENTIALS_FILE))

        app = QApplication.instance() or QApplication([])
        assert app
        assert "Hospital exchange" in PAGES
        window = Window(replace(Settings.local(), data=tmp_path), listen=False, start_worker=False)
        try:
            window._seed_demo_handover_encounters()
            window.navigate(HOSPITAL_EXCHANGE_PAGE)
            assert window.transfer_panel is not None
            monkeypatch.setattr(window.transfer_panel, "confirm", lambda *_: True)
            for _ in range(40):
                app.processEvents()
                if window.transfer_panel.encounter.count() >= 1 and window.transfer_panel.future is None:
                    break
                threading.Event().wait(0.05)
            assert window.transfer_panel.encounter.count() >= 1
            encounter_id = window.transfer_panel.encounter.currentData()
            window.transfer_panel.facility.setCurrentIndex(0)
            window.transfer_panel.queue_transfer()
            for _ in range(40):
                app.processEvents()
                if window.transfer_panel.rows.get(encounter_id, {}).get("state") == "awaiting_request":
                    break
                threading.Event().wait(0.05)
            assert window.transfer_panel.rows[encounter_id]["state"] == "awaiting_request"

            hdrs = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            with http_requests.Session() as session:
                session.trust_env = False
                req = session.post(f"{url}/api/inbox/{encounter_id}/request", json={"version": 1}, headers=hdrs, timeout=5)
                assert req.status_code == 200
                assert req.json()["state"] == "consent_requested"
                window.transfer_panel.start()
                for _ in range(40):
                    app.processEvents()
                    if (window.transfer_panel.rows.get(encounter_id, {}).get("state") == "consent_requested"
                            and window.transfer_panel.future is None):
                        break
                    threading.Event().wait(0.05)
                window.transfer_panel.approve_request()
                for _ in range(40):
                    app.processEvents()
                    if window.transfer_panel.rows.get(encounter_id, {}).get("state") == "available":
                        break
                    threading.Event().wait(0.05)
                assert window.transfer_panel.rows[encounter_id]["state"] == "available"
                fhir_resp = session.post(f"{url}/api/inbox/{encounter_id}/fhir", json={"version": 1}, headers=hdrs, timeout=5)
                assert fhir_resp.status_code == 200
                assert fhir_resp.json()["entry"][0]["resource"]["resourceType"] == "Composition"
                imp = session.post(f"{url}/api/inbox/{encounter_id}/import", json={"version": 1}, headers=hdrs, timeout=5)
                assert imp.status_code == 200
                assert imp.json()["state"] == "accepted"
        finally:
            window.close()
    finally:
        server.shutdown()
        thread.join()


def test_dispatch_linked_auto_handover_for_fhir_and_pdf(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.encounters import Encounters
    from app.handover_transfer import LOCAL_RELAY_CREDENTIALS, Outbox, RelayClient, auto_deliver_handover
    from app.transfer_relay import RelayServer, RelayStore
    from app.ui import DISPATCH_PAGE, Window
    from scripts.handover_demo import CREDENTIALS_FILE, credentials, seed_encounter

    auth = credentials(tmp_path)
    relay_store = RelayStore(tmp_path / "relay.sqlite3", bytes.fromhex(auth["key"]))
    server = RelayServer(0, relay_store, auth["sender"], auth["hospitals"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("SECVERSE_RELAY_URL", url)
        monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
        monkeypatch.setenv(LOCAL_RELAY_CREDENTIALS, str(tmp_path / CREDENTIALS_FILE))

        # 1. Verify direct automated helper works for PDF hospital (e.g. KIMS -> demo-pdf)
        pdf_data = tmp_path / "pdf_work"
        pdf_store = Store(pdf_data)
        seed_encounter(pdf_store)
        pdf_enc_id = pdf_store.records()[0]["id"]
        row = auto_deliver_handover(
            Outbox(pdf_data), RelayClient(url, auth["sender"]), pdf_enc_id, "demo-pdf", auth["hospitals"]
        )
        assert row is not None
        assert row["state"] == "accepted"
        assert row["facility"] == "demo-pdf"
        assert row["message"].startswith("Receipt HMIS-PDF-")

        # 2. Verify Dispatch auto-targets FHIR/PDF hospitals & sends closed encounter in 1 click
        app = QApplication.instance() or QApplication([])
        desktop_data = tmp_path / "desktop_dispatch"
        desktop_store = Store(desktop_data)
        wf = Encounters(desktop_store, lambda _: [])
        for phrase in (
            "Start a new encounter",
            "At 14:15 aspirin 300 mg was given orally.",
            "Confirm",
            "Close encounter",
            "Confirm close",
        ):
            wf.handle(phrase)
        closed_record = desktop_store.get(wf.last_id)

        window = Window(replace(Settings.local(), data=desktop_data), listen=False, start_worker=False)
        try:
            window.navigate(DISPATCH_PAGE)
            # Route call to HOSP-01 (Medicover -> demo-fhir)
            window.selected_hospital_id = "HOSP-01"
            window.route_to_selected_hospital()
            assert window.transfer_panel.facility.currentData() == "demo-fhir"
            assert "Medicover Hospitals Madhapur" in window.transfer_panel.dispatch_banner.text()

            # Trigger auto-transfer on closed encounter via update_snapshot
            window.update_snapshot(closed_record)
            for _ in range(60):
                app.processEvents()
                if (window.transfer_panel.rows.get(closed_record["id"], {}).get("state") == "accepted"
                        and window.transfer_panel.future is None):
                    break
                threading.Event().wait(0.05)
            delivered = window.transfer_panel.rows.get(closed_record["id"])
            assert delivered is not None
            assert delivered["state"] == "accepted"
            assert f"SIM-CHART-{closed_record['id']}" in delivered["message"]
            assert "SIM-CHART-" in window.dispatch_handover_status.text()
        finally:
            window.close()
    finally:
        server.shutdown()
        thread.join()
