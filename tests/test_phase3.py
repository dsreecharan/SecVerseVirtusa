from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from app.audio.readback import speech_form
from app.clinical.events import extract_events
from app.clinical.medication import medication_fields
from app.clinical.models import Entity
from app.encounters import Encounters
from app.reporting import generate, validate_fhir_lite, verify_export
from app.retention import expired_exports
from app.storage import Store


@pytest.fixture
def workflow(tmp_path):
    item = Encounters(Store(tmp_path), lambda _: [])
    item.start()
    return item


@pytest.mark.parametrize("statement, expected", [
    (".05mg", {"dose": "0.05", "dose_unit": "mg"}),
    ("fentanyl.025MG", {"dose": "0.025", "dose_unit": "mg"}),
    ("point zero five grams", {"dose": "0.05", "dose_unit": "g"}),
    ("one half milligram", {"dose": "0.5", "dose_unit": "mg"}),
    ("one third milligram", {"dose": "1/3", "dose_unit": "mg"}),
    ("1/2mg", {"dose": "0.5", "dose_unit": "mg"}),
    ("1/0 mg", {}),
    ("twenty-five micrograms", {"dose": "25", "dose_unit": "mcg"}),
    ("5 IU", {"dose": "5", "dose_unit": "IU"}),
    ("five or fifty mg", {}),
    ("2-4 mg", {}),
    ("minus 5 mg", {}),
    ("-5 mg", {}),
    ("5 mg/dL", {}),
    ("2 mL", {"volume": "2", "volume_unit": "mL"}),
    ("5 milligrams per 2 mL", {"concentration": "5", "concentration_unit": "mg/mL", "concentration_denominator": "2"}),
    ("dose 4 mg, volume 2 mL, concentration 2 mg per mL", {
        "dose": "4", "dose_unit": "mg", "volume": "2", "volume_unit": "mL",
        "concentration": "2", "concentration_unit": "mg/mL",
    }),
])
def test_stated_medication_quantities_are_dimensionally_distinct(statement, expected):
    assert medication_fields(statement) == expected


def test_rxnorm_brand_relationship_preserves_original_identity_and_route():
    recorded, = extract_events("Narcan 2mg was delivered via the nose.", [])
    assert recorded["label"] == "naloxone"
    assert recorded["medication_identity"] == {
        "original": "Narcan", "candidate": "naloxone", "method": "RxNorm brand relationship",
    }
    assert recorded["fields"] == {"dose": "2", "dose_unit": "mg", "route": "via the nose"}
    assert recorded["normalized_route"] == "intranasal"


def test_unknown_ner_medication_stays_unresolved_until_explicitly_named(workflow):
    text = "Ondincetron 2 mg was given orally."
    workflow.extract = lambda _: [Entity("medication", "DRUG_NAME", "Ondincetron", 0, 11, "test", "test")]
    workflow.handle(text)
    initial = workflow.active()["events"][-1]
    assert initial["medication_identity"]["candidate"] is None
    assert "medication identity" in initial["unresolved"]
    workflow.handle("Confirm that entry.")
    assert workflow.active()["events"][-1]["verification"] == "pending"
    workflow.handle("The medication was ondansetron.")
    workflow.handle("Confirm that entry.")
    prior, replacement = workflow.active()["events"]
    assert prior["label"] == "Ondincetron" and prior["verification"] == "superseded"
    assert replacement["label"] == "ondansetron" and replacement["verification"] == "confirmed"


def test_two_clinical_clocks_and_different_medication_routes():
    first, second = extract_events(
        "At 14:10 atropine 1 mg was given intravenously and at 14:15 ketamine 2 mg was given intramuscularly.", [])
    assert (first["label"], first["clinical_time"], first["normalized_route"]) == ("atropine", "14:10", "intravenous")
    assert (second["label"], second["clinical_time"], second["normalized_route"]) == ("ketamine", "14:15", "intramuscular")


def test_scope_and_unknown_readings():
    terms = ("Nitroglycerin was withheld. Paramedic observed wheezing. "
             "Blood pressure was unavailable. Glucose is 5 or 15 mmol/L. "
             "Blood glucose is 67 milligrams per deciliter.")
    rows = extract_events(terms, [])
    assert [item["assertion"] for item in rows] == ["withheld", "observed", "unknown", "reported", "reported"]
    assert rows[3]["fields"] == {}
    assert rows[4]["fields"] == {"value": "67", "unit": "mg/dL"}


def test_considered_medication_and_numeric_model_predicts_no_extra_drug():
    text = "At 13:11, ondansetron was considered, but aspirin 4 mg was given orally."
    start = text.index("11")
    result = extract_events(text, [Entity("medication", "DRUG_NAME", "11", start, start + 2, "test", "test")])
    assert [(row["label"], row["assertion"]) for row in result] == [("ondansetron", "planned"), ("aspirin", "completed")]


def test_possessive_summary_command_stays_out_of_the_record(workflow):
    reply = workflow.handle("Give me the patient's summary.")
    assert "entries await verification." in reply.text
    assert workflow.active()["events"] == []


@pytest.mark.parametrize("text, assertion", [
    ("Aspirin wasn't administered.", "negated"),
    ("Morphine couldn’t be given.", "negated"),
    ("Ondansetron should be administered.", "planned"),
    ("A splint was planned but it wasn't placed.", "planned"),
    ("IV insertion wasn't attempted.", "negated"),
])
def test_contractions_and_future_qualifiers_never_create_completion(text, assertion):
    row, = extract_events(text, [])
    assert row["assertion"] == assertion


def test_microphone_confirmation_is_bound_to_delivered_version(workflow):
    earlier = "2000-01-01T00:00:00+00:00"
    future = "2099-01-01T00:00:00+00:00"
    old = workflow.handle("Aspirin 2mg was given orally.")
    workflow.mark_readback_delivered(old.review_target)
    new = workflow.handle("Correction, the dose was 3 milligrams.")
    workflow.handle("Confirm.", {"source": "microphone", "captured_at": future})
    assert workflow.active()["events"][-1]["verification"] == "pending"
    workflow.mark_readback_delivered(new.review_target)
    workflow.handle("Confirm.", {"source": "microphone", "captured_at": earlier})
    assert workflow.active()["events"][-1]["verification"] == "pending"
    workflow.handle("Confirm.", {"source": "microphone", "captured_at": future})
    assert workflow.active()["events"][-1]["verification"] == "confirmed"


def test_close_rejects_buffered_confirmation_and_requires_fresh_prompt(workflow):
    reply = workflow.handle("Close encounter.")
    workflow.mark_readback_delivered(reply.review_target)
    assert workflow.handle("Confirm close.", {"source": "microphone", "captured_at": "2000"}).operation is None
    assert workflow.active()["status"] == "active"
    assert workflow.handle("Confirm close.", {"source": "microphone", "captured_at": "2099"}).operation == "closed"


def test_readback_formats_without_changing_the_stored_text():
    original = "Pain medication 0.05 mg, blood pressure 120/80 mmHg and dose 1/3 g."
    assert speech_form(original) == ("Pain medication 0 point zero five milligrams, "
                                     "blood pressure 120 over 80 millimeters of mercury and dose 1 over 3 grams.")


def test_encryption_and_export_integrity_and_exact_fraction(workflow, tmp_path):
    workflow.handle("Lidocaine one third milligram was given intravenously.")
    workflow.handle("Confirm that entry.")
    workflow.handle("Finish the encounter.")
    workflow.handle("Confirm close.")
    report = generate(workflow.store, workflow.last_id, tmp_path / "exports")
    audit = workflow.store.audit(workflow.last_id)
    assert verify_export(report.folder, audit[-1]["details"]["sha256"])
    bundle = json.loads((report.folder / "fhir-lite.json").read_bytes())
    validate_fhir_lite(bundle)
    medication = next(item["resource"] for item in bundle["entry"] if item["resource"]["resourceType"] == "MedicationAdministration")
    assert medication["dosage"]["text"] == "Exact stated dose 1/3 mg"
    assert b"Lidocaine" not in workflow.store.path.read_bytes()
    (report.folder / "fhir-lite.json").write_text("{}")
    assert not verify_export(report.folder, audit[-1]["details"]["sha256"])
    medication["context"]["reference"] = "Encounter/missing"
    with pytest.raises(ValueError, match="Unresolved reference"):
        validate_fhir_lite(bundle)


@pytest.mark.parametrize("sql, message", [
    ("DELETE FROM metadata WHERE name='data-key'", "missing its encryption key"),
    ("UPDATE metadata SET value=x'0001' WHERE name='data-key'", "Windows could not unlock"),
    ("UPDATE encounters SET payload=zeroblob(64)", "failed authentication"),
])
def test_corruption_fails_closed_and_preserves_database(workflow, sql, message):
    with sqlite3.connect(workflow.store.path) as conn:
        conn.execute(sql)
    with pytest.raises((RuntimeError, ValueError), match=message):
        Store(workflow.store.path.parent).get(workflow.last_id)
    assert workflow.store.path.is_file()


def test_a_failed_atomic_write_preserves_previous_snapshot_and_audit(workflow):
    old = workflow.current()
    with sqlite3.connect(workflow.store.path) as conn:
        conn.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        workflow.handle("Patient reports nausea.")
    assert workflow.current() == old
    assert workflow.store.audit(old["id"])[-1]["action"] == "encounter_started"


def test_opt_in_export_retention_leaves_open_and_encrypted_records(workflow, tmp_path):
    output = tmp_path / "exports"
    report = generate(workflow.store, workflow.last_id, output)
    later = datetime.now(timezone.utc) + timedelta(days=31)
    assert expired_exports(workflow.store, output, 30, now=later) == []
    workflow.handle("Finish the encounter.")
    workflow.handle("Confirm close.")
    preview, = expired_exports(workflow.store, output, 30, now=later)
    assert not preview["removed"] and report.folder.is_dir()
    removed, = expired_exports(workflow.store, output, 30, apply=True, now=later)
    assert removed["removed"] and not report.folder.exists()
    assert workflow.current()["status"] == "closed"
    assert workflow.store.audit(workflow.last_id)[-1]["action"] == "export_expired"


def test_sqlite_recovers_an_interrupted_process_transaction(workflow):
    prior = workflow.current()
    script = ("import os,sqlite3,sys; db=sqlite3.connect(sys.argv[1]); "
              "db.execute('BEGIN IMMEDIATE'); db.execute('UPDATE encounters SET payload=zeroblob(40)'); os._exit(13)")
    result = subprocess.run([sys.executable, "-c", script, str(workflow.store.path)], check=False)
    assert result.returncode == 13
    recovered = Store(workflow.store.path.parent)
    assert recovered.get(prior["id"]) == prior
    assert recovered.integrity() == "ok"


def test_full_database_rolls_back_only_the_isolated_write(workflow):
    with sqlite3.connect(workflow.store.path) as conn:
        paged = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count={paged}")
        with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
            conn.execute("UPDATE encounters SET payload=zeroblob(1048576)")
    assert workflow.current()["status"] == "active"
    assert workflow.store.integrity() == "ok"


def test_a4_printing_preserves_source_on_missing_destination(workflow, tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtPrintSupport import QPrinter
    from PySide6.QtWidgets import QApplication
    from app.ui import paint_print_job

    application = QApplication.instance() or QApplication([])
    assert application
    export = generate(workflow.store, workflow.last_id, tmp_path / "exports")
    source = export.folder / "handover.pdf"
    printer = QPrinter()
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "missing" / "print.pdf"))
    assert not paint_print_job(source, printer)
    output = tmp_path / "printed.pdf"
    printer.setOutputFileName(str(output))
    assert paint_print_job(source, printer)
    assert source.is_file() and output.is_file()


def test_print_pdf_skips_virtual_and_offline_printers_fast(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
    import app.ui_report as report_mod
    from app.encounters import parse_intent

    assert parse_intent("Print clinical report.") == "print"
    assert parse_intent("Print the handover.") == "print"
    assert parse_intent("Print summary.") == "print"

    monkeypatch.setattr(QPrinterInfo, "defaultPrinter", staticmethod(
        lambda: SimpleNamespace(isNull=lambda: False, printerName=lambda: "Microsoft Print to PDF",
                                state=lambda: QPrinter.PrinterState.Idle)
    ))
    assert "already saved locally" in report_mod.print_pdf(tmp_path / "handover.pdf")

    monkeypatch.setattr(QPrinterInfo, "defaultPrinter", staticmethod(
        lambda: SimpleNamespace(isNull=lambda: False, printerName=lambda: "Canon TS3300",
                                state=lambda: QPrinter.PrinterState.Error)
    ))
    assert "offline or unavailable" in report_mod.print_pdf(tmp_path / "handover.pdf")


def test_stylesheet_avoids_negative_point_size_and_multiple_printers_prompt(tmp_path, monkeypatch):
    import re
    from types import SimpleNamespace
    from PySide6.QtCore import Qt, qInstallMessageHandler
    from PySide6.QtGui import QFont
    from PySide6.QtPrintSupport import QPrinterInfo
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QListWidgetItem, QPushButton, QVBoxLayout, QWidget
    import app.ui as ui_mod
    from app.ui_components import THEMES, EventList, stylesheet

    app = QApplication.instance() or QApplication([])
    if app.font().pointSizeF() <= 0:
        app.setFont(QFont("Segoe UI", 10))
    css = stylesheet(THEMES["Clinical Navy"])
    assert re.search(r"font-size:\s*[^;}]*px", css) is None
    assert "font-size: 10.5pt;" in css

    warnings: list[str] = []
    previous = qInstallMessageHandler(lambda _mode, _ctx, msg: warnings.append(msg))
    try:
        host = QWidget()
        host.setStyleSheet(css)
        layout = QVBoxLayout(host)
        combo = QComboBox(host)
        combo.addItem("Default")
        btn = QPushButton("Print", host)
        events = EventList()
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, {
            "tone": "positive", "icon": "stethoscope", "kind": "Finding", "time": "12:00",
            "status": "Confirmed", "summary": "Test entry",
        })
        events.addItem(item)
        layout.addWidget(combo)
        layout.addWidget(btn)
        layout.addWidget(events)
        host.resize(400, 300)
        host.grab()
        app.processEvents()
        assert not any("Point size <= 0" in msg for msg in warnings), warnings
    finally:
        qInstallMessageHandler(previous)

    monkeypatch.setattr(
        QPrinterInfo,
        "availablePrinters",
        staticmethod(lambda: [QPrinterInfo(), QPrinterInfo()]),
    )
    opened: list[bool] = []
    started: list[tuple] = []

    class FakeDialog:
        def __init__(self, printer, parent=None):
            self.printer = printer
            self.parent = parent

        def setWindowTitle(self, _title):
            pass

        def exec(self):
            opened.append(True)
            return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ui_mod, "QPrintDialog", FakeDialog)
    fake_window = SimpleNamespace(
        report_status=SimpleNamespace(setText=lambda txt: started.append(("status", txt))),
        reports_print=SimpleNamespace(setEnabled=lambda _v: None),
        start_document_job=lambda req, fn: started.append((req, fn)),
    )
    ui_mod.Window.start_print(fake_window, tmp_path / "handover.pdf", "print")
    assert opened == [True]
    assert started == [("status", "Print canceled.")]

    # Accept dialog submits the configured printer
    class AcceptingDialog(FakeDialog):
        def exec(self):
            opened.append(True)
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ui_mod, "QPrintDialog", AcceptingDialog)
    started.clear()
    ui_mod.Window.start_print(fake_window, tmp_path / "handover.pdf", "print")
    assert len(opened) == 2
    assert any(isinstance(item[0], tuple) and item[0][0] == "print" for item in started)


def test_emergency_handover_pdf_filters_voice_chatter_and_highlights_clinical_facts(tmp_path):
    from contextlib import closing
    import pypdfium2
    from app.reporting import summary_pdf

    record = {
        "id": "3d091c24-0bbf-4dde-8ad5-4cf2c3e3944e",
        "status": "closed",
        "started_at": "2027-01-01T01:13:15.773+00:00",
        "closed_at": "2027-01-01T01:23:38.961+00:00",
        "utterances": [
            {"id": "u1", "text": "The location fell from a bicycle", "captured_at": "2027-01-01T01:14:27+00:00"},
            {"id": "u2", "text": "No known allergies", "captured_at": "2027-01-01T01:14:50+00:00"},
            {"id": "u3", "text": "Patient reports severe left shoulder pain", "captured_at": "2027-01-01T01:15:08+00:00"},
            {"id": "u4", "text": "There is no chest pain", "captured_at": "2027-01-01T01:15:40+00:00"},
            {"id": "u5", "text": "Epinephrine 1mg pushed intravenously", "captured_at": "2027-01-01T01:17:43+00:00"},
        ],
        "patient": {"id": "SIM-3D091C24", "age": "44"},
        "events": [
            {"id": "e1", "kind": "observation", "label": "Confirm the entry", "text": "Confirm the entry",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "verbatim",
             "fields": {}, "unresolved": [], "created_at": "2027-01-01T01:13:31+00:00", "clinical_time": "2027-01-01T01:13:31+00:00", "time_source": "narration"},
            {"id": "e1b", "kind": "finding", "label": "Confirm", "text": "Confirm all",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "partial",
             "fields": {}, "unresolved": [], "created_at": "2027-01-01T01:14:50+00:00", "clinical_time": "2027-01-01T01:14:50+00:00", "time_source": "narration"},
            {"id": "e2", "kind": "observation", "label": "Fun", "text": "Fun",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "verbatim",
             "fields": {}, "unresolved": [], "created_at": "2027-01-01T01:14:10+00:00", "clinical_time": "2027-01-01T01:14:10+00:00", "time_source": "narration"},
            {"id": "e3", "utterance_id": "u1", "kind": "observation", "label": "Incident", "text": "The location fell from a bicycle",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "structured",
             "fields": {"category": "incident"}, "unresolved": [], "created_at": "2027-01-01T01:14:27+00:00", "clinical_time": "2027-01-01T01:14:27+00:00", "time_source": "narration"},
            {"id": "e4", "utterance_id": "u2", "kind": "observation", "label": "Allergies", "text": "No known allergies",
             "verification": "confirmed", "assertion": "negated", "documentation_quality": "structured",
             "fields": {"category": "allergies"}, "unresolved": [], "created_at": "2027-01-01T01:14:50+00:00", "clinical_time": "2027-01-01T01:14:50+00:00", "time_source": "narration"},
            {"id": "e5", "utterance_id": "u3", "kind": "finding", "label": "left shoulder pain", "text": "Patient reports severe left shoulder pain",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "structured",
             "fields": {"laterality": "left", "severity": "severe", "site": "shoulder"}, "unresolved": [],
             "created_at": "2027-01-01T01:15:08+00:00", "clinical_time": "2027-01-01T01:15:08+00:00", "time_source": "narration"},
            {"id": "e5b", "utterance_id": "u4", "kind": "finding", "label": "is", "text": "There is no chest pain",
             "verification": "confirmed", "assertion": "negated", "documentation_quality": "partial",
             "fields": {}, "unresolved": [], "created_at": "2027-01-01T01:15:40+00:00", "clinical_time": "2027-01-01T01:15:40+00:00", "time_source": "narration"},
            {"id": "e5c", "utterance_id": "u4", "kind": "finding", "label": "chest pain", "text": "There is no chest pain",
             "verification": "confirmed", "assertion": "negated", "documentation_quality": "structured",
             "fields": {"site": "chest"}, "unresolved": [], "created_at": "2027-01-01T01:15:40+00:00", "clinical_time": "2027-01-01T01:15:40+00:00", "time_source": "narration"},
            {"id": "e6", "kind": "vital", "label": "Blood Pressure", "text": "Blood pressure is 120 over 80 mmHg",
             "verification": "confirmed", "assertion": "reported", "documentation_quality": "structured",
             "fields": {"value": "120/80", "unit": "mmHg"}, "unresolved": [],
             "created_at": "2027-01-01T01:16:50+00:00", "clinical_time": "2027-01-01T01:16:50+00:00", "time_source": "narration"},
            {"id": "d1", "kind": "device", "label": "Heart rate", "text": "Heart rate 103 bpm",
             "verification": "simulated", "assertion": "measured", "documentation_quality": "structured",
             "fields": {"value": 103, "unit": "bpm"}, "unresolved": [],
             "created_at": "2027-01-01T01:21:27+00:00", "clinical_time": "2027-01-01T01:21:27+00:00", "time_source": "device"},
            {"id": "d2", "kind": "device", "label": "Heart rate", "text": "Heart rate 97 bpm",
             "verification": "simulated", "assertion": "measured", "documentation_quality": "structured",
             "fields": {"value": 97, "unit": "bpm"}, "unresolved": [],
             "created_at": "2027-01-01T01:22:20+00:00", "clinical_time": "2027-01-01T01:22:20+00:00", "time_source": "device"},
            {"id": "e7", "utterance_id": "u5", "kind": "medication", "label": "Epinephrine", "text": "Epinephrine 1mg pushed intravenously",
             "verification": "pending", "assertion": "completed", "documentation_quality": "structured",
             "fields": {"dose": "1", "dose_unit": "mg", "route": "intravenously"}, "unresolved": [],
             "created_at": "2027-01-01T01:17:43+00:00", "clinical_time": "2027-01-01T01:17:43+00:00", "time_source": "narration"},
        ],
    }
    pdf_path = tmp_path / "handover.pdf"
    summary_pdf(pdf_path, record, "DRAFT / UNRESOLVED", "ed490128-04d4-4d71-aa69-94a19c8779f8", "2027-01-01T06:17:10+00:00")
    with closing(pypdfium2.PdfDocument(str(pdf_path))) as pdf:
        full_text = "\n".join(page.get_textpage().get_text_bounded() for page in pdf)
    assert "AMBULANCE HANDOVER" in full_text
    assert "5. EVENT TIMELINE (IST)" in full_text
    assert "01 Jan 06:45:08 IST" in full_text
    assert "Confirm" not in full_text.split("5. EVENT TIMELINE")[0]
    assert "Fell from a bicycle" in full_text
    assert "No known allergies" in full_text
    assert "120/80 mmHg" in full_text
    assert "MAJOR VITAL CHANGES / ALERTS:" in full_text
    assert "[MAJOR VITAL]" in full_text
    assert "[MAJOR]" in full_text
    assert "Epinephrine 1mg pushed intravenously" in full_text
    assert full_text.split("5. EVENT TIMELINE")[0].count("There is no chest pain") == 1
    assert full_text.split("5. EVENT TIMELINE")[1].count("There is no chest pain") == 1
    assert "Chest pain denied [NONE]" in full_text
