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
    from PySide6.QtWidgets import QApplication
    from app.ui import PAGES, Window

    app = QApplication.instance() or QApplication([])
    assert app
    assert "Hospital exchange" in PAGES
    window = Window(replace(Settings.local(), data=tmp_path), listen=False, start_worker=False)
    try:
        window.create_demo_exchange_encounters()
        assert window.exch_encounter.count() == 2
        window.queue_exchange_handover()
        assert window.exch_table.rowCount() == 1
        window.exchange_request_pull()
        window.exchange_approve_consent()
        window.exchange_retrieve_and_ack()
        assert window.exch_table.item(0, 4).text() == "Acknowledged"
        assert "Composition" in window.exch_fhir_view.toPlainText()
    finally:
        window.close()
