import json
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
import pypdfium2

from app.clinical.events import extract_events, stated_time
from app.clinical.models import Entity
from app.encounters import Encounters
from app.reporting import generate
from app.simulator import measurements
from app.storage import Store


def known_medications(text):
    """Explicit unit-test substitute for the local classifiers."""
    names = ("aspirin", "morphine")
    entities = []
    for name in names:
        start = text.casefold().find(name)
        if start >= 0:
            entities.append(Entity("medication", "DRUG_NAME", text[start:start + len(name)],
                                   start, start + len(name), "unit-test", "fixture"))
    return entities


@pytest.fixture
def workflow(tmp_path):
    return Encounters(Store(tmp_path), known_medications)


@pytest.mark.parametrize("text,status", [
    ("No chest pain.", "negated"),
    ("Might administer aspirin.", "uncertain"),
    ("Patient previously received aspirin yesterday.", "historical"),
    ("Will give aspirin.", "planned"),
    ("Aspirin was administered.", "completed"),
])
def test_preserve_assertion_and_unknown_time(text, status):
    events = extract_events(text, known_medications(text))
    assert events[0]["assertion"] == status
    assert events[0]["clinical_time"] is None
    assert events[0]["span"][1] <= len(text)


def test_doses_are_not_assigned_across_multiple_medications():
    text = "Aspirin and morphine were administered, 1.5 mg by mouth."
    events = extract_events(text, known_medications(text))
    assert len(events) == 2
    assert all(event["fields"] == {} for event in events)
    assert all("dose" in event["unresolved"] for event in events)


def test_model_spans_require_real_words_and_keep_stated_laterality():
    text = "Patient reports right elbow pain. Aspirin was administered."
    pain = text.index("elbow pain")
    tablet = text.index("Aspirin")
    signal = text.index("reports")
    entities = [
        Entity("finding", "CLINICAL_FINDING", "elbow pain", pain, pain + 10, "unit-test", "fixture"),
        Entity("finding", "CLINICAL_FINDING", "reports", signal, signal + 7, "unit-test", "fixture"),
        Entity("medication", "DRUG_NAME", "As", tablet, tablet + 2, "unit-test", "fixture"),
    ]
    finding, other = extract_events(text, entities)
    assert finding["label"] == "right elbow pain"
    assert other["kind"] == "medication" and other["label"] == "Aspirin"
    assert other["extraction_method"] == "RxNorm ingredient"
    assert any(span["text"] == "As" for span in other["entities"])


def test_noncausal_relative_time():
    identifier = str(uuid4())
    prior = {"id": identifier, **stated_time("At 14:10 oxygen was started", None)}
    change = stated_time("Five minutes later breathing was easier", prior)
    assert change == {"clinical_time": "14:15", "related_event_id": identifier, "relative_minutes": 5,
                      "time_source": "relative_to_stated_clock"}
    assert stated_time("Five minutes later breathing was easier", None)["clinical_time"] is None
    assert stated_time("At 14.10 a splint was applied", None)["clinical_time"] == "14:10"
    assert stated_time("At 2:10 pm a splint was applied", None)["clinical_time"] == "14:10"


def test_vital_explicit_units_and_unconfirmed_unknown_unit():
    events = extract_events("Blood pressure was 120 over 80. Heart rate was 92 bpm.", [])
    assert events[0]["fields"] == {"value": "120/80", "systolic": "120", "diastolic": "80"}
    assert events[0]["unresolved"] == ["unit"]
    assert events[1]["fields"] == {"unit": "bpm", "value": "92"}
    assert not events[1]["unresolved"]


def test_corrected_medication_preserves_original(workflow):
    workflow.handle("Start a new encounter")
    workflow.handle("Aspirin was administered by mouth")
    assert "Please provide" in workflow.handle("confirm").text
    first = workflow.active()["events"][0]
    workflow.handle("Correction, the dose was 5 milligrams, not 15 milligrams")
    assert workflow.active()["events"][0]["verification"] == "pending"
    assert "confirmed" in workflow.handle("confirm").text
    original, replacement = workflow.active()["events"]
    assert original["verification"] == "superseded"
    assert replacement["supersedes"] == first["id"]
    assert replacement["fields"] == {"dose": "5", "dose_unit": "mg", "route": "by mouth"}
    assert replacement["verification"] == "confirmed"


def test_ambiguous_correction_requires_reference(workflow):
    workflow.handle("Start a new encounter")
    workflow.handle("Aspirin and morphine were provided")
    assert "Please name" in workflow.handle("Correction, 5 milligrams").text
    assert "Several entries" in workflow.handle("confirm").text
    assert len(workflow.active()["events"]) == 2


def test_transcription_variant_preserves_readback_intent(workflow):
    workflow.handle("Start a new encounter")
    workflow.handle("No chest pain")
    assert workflow.handle("ReadVac pending entries").text.startswith("No chest pain.")
    assert workflow.store.audit(workflow.active_id)[-1]["action"] == "entry_read_back"
    assert len(workflow.active()["events"]) == 1


def test_missing_units_can_be_corrected_with_full_reading(workflow):
    workflow.handle("Start a new encounter")
    workflow.handle("Heart rate was 92")
    assert "Please provide" in workflow.handle("confirm").text
    workflow.handle("Correct the last vital sign")
    workflow.handle("Heart rate is 92 beats per minute")
    assert "confirmed" in workflow.handle("confirm").text
    original, corrected = workflow.active()["events"]
    assert original["verification"] == "superseded"
    assert corrected["fields"]["unit"] == "beats per minute"


def test_active_encounter_recovery_and_safe_close(workflow, tmp_path):
    workflow.handle("Start a new encounter")
    workflow.handle("No chest pain")
    resumed = Encounters(Store(tmp_path), known_medications)
    assert resumed.active_id == workflow.active_id
    assert "Say close encounter first" in resumed.handle("confirm close").text
    resumed.handle("We might close encounter")
    assert resumed.active()["status"] == "active"
    resumed.handle("close encounter")
    assert resumed.handle("confirm close").operation == "closed"
    closed = resumed.current()
    assert closed["status"] == "closed"
    assert closed["events"][0]["verification"] == "pending"
    assert resumed.handle("start new encounter").text.startswith("New synthetic")


def test_reports_preserve_draft_and_simulation_provenance(workflow, tmp_path):
    workflow.handle("Start a new encounter")
    workflow.handle("Connect simulator")
    workflow.add_measurements(measurements(0))
    workflow.handle("Disconnect simulator")
    workflow.add_measurements(measurements(3))
    workflow.handle("No chest pain")
    workflow.handle("Close encounter")
    workflow.handle("Confirm close")
    result = generate(workflow.store, workflow.last_id, tmp_path / "exports")
    assert result.status == "DRAFT / UNRESOLVED"
    assert (result.folder / "handover.pdf").read_bytes().startswith(b"%PDF-")
    assert (result.folder / "supplement.pdf").is_file()
    payload = json.loads((result.folder / "encounter.json").read_text(encoding="utf-8"))
    device = [event for event in payload["encounter"]["events"] if event["kind"] == "device"]
    assert len(device) == 6
    assert all(event["verification"] == "simulated" and event["simulation"] for event in device)
    bundle = json.loads((result.folder / "fhir-lite.json").read_text(encoding="utf-8"))
    assert bundle["resourceType"] == "Bundle" and bundle["meta"]["tag"][0]["code"] == "fhir-lite"
    assert workflow.store.audit(workflow.last_id)[-1]["action"] == "report_exported"


def test_entire_encounter_interventions_are_listed_in_handover_and_summary(workflow, tmp_path):
    workflow.handle("Start a new encounter")
    statements = [f"At 14:{minute:02d} ondansetron 4 mg was administered intravenously."
                  for minute in range(1, 10)]
    statements.extend(("Oxygen was administered.", "A tourniquet was applied.",
                       "Aspirin was not given.", "The patient reports left leg pain."))
    for statement in statements:
        workflow.handle(statement)
        assert workflow.handle("Confirm").text.startswith("Entry confirmed.")
    workflow.handle("A splint was applied.")
    summary = workflow.handle("Patient summary").text
    assert summary.count("ondansetron") == 9
    assert "Medications administered." in summary and "Procedures performed." in summary
    assert "Oxygen administration" in summary and "Tourniquet application" in summary
    assert "Splint application" not in summary

    workflow.handle("Close encounter")
    workflow.handle("Confirm close")
    export = generate(workflow.store, workflow.last_id, tmp_path / "exports")
    with closing(pypdfium2.PdfDocument(str(export.folder / "handover.pdf"))) as pdf:
        assert len(pdf) == 1
        handover = pdf[0].get_textpage().get_text_bounded()
    assert "MEDICATIONS ADMINISTERED" in handover
    assert "Ondansetron — 4 mg, IV" in handover
    assert "PROCEDURES PERFORMED" in handover
    assert "Oxygen administration" in handover and "Tourniquet application" in handover
    assert "INTERVENTIONS TO VERIFY" in handover
    assert "more listed in the detailed supplement" in handover
    with closing(pypdfium2.PdfDocument(str(export.folder / "supplement.pdf"))) as pdf:
        supplement = "\n".join(page.get_textpage().get_text_bounded() for page in pdf)
    completed = supplement.split("Full encounter timeline", 1)[0]
    assert completed.count("Ondansetron — 4 mg, IV") == 9
    assert "14:01" in completed and "14:09" in completed
    assert "Aspirin" not in completed and "Splint application" not in completed


def test_encrypted_payload_and_tampered_audit(workflow):
    workflow.handle("Start a new encounter")
    phrase = "Unique synthetic complaint for ciphertext test"
    workflow.handle(phrase)
    with closing(sqlite3.connect(workflow.store.path)) as connection, connection:
        payload = connection.execute("SELECT payload FROM encounters").fetchone()[0]
        assert phrase.encode() not in payload
        connection.execute("UPDATE audit SET mac=? WHERE revision=1", (b"changed",))
    with pytest.raises(ValueError, match="failed verification"):
        workflow.store.audit(workflow.active_id)
