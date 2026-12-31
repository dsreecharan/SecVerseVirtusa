from contextlib import closing
import json
from pathlib import Path

import pypdfium2
import pytest

from app.encounters import Encounters, ManualEdit
from app.reporting import generate, supplement_pdf, verify_export
from app.settings import Settings
from app.storage import Store
from app.voice import VoiceService


@pytest.fixture
def workflow(tmp_path: Path):
    instance = Encounters(Store(tmp_path), lambda _: [])
    instance.start()
    instance.handle("Patient reports left shoulder pain.",
                    {"source": "synthetic_audio", "captured_at": "2026-12-15T10:11:12+00:00",
                     "asr": {"raw_text": "patient reports left shoulder pain"}})
    return instance


def prepare(workflow, text, clock=""):
    record = workflow.current()
    return workflow.prepare_manual_edit(ManualEdit(record["id"], record["events"][0]["id"], text, clock))


def test_manual_revision_retains_source_and_updates_confirmed_entry(workflow):
    workflow.handle("Confirm.")
    original = workflow.current()
    preview = prepare(workflow, "Patient denies right shoulder pain.", "14:30")
    assert preview.entry["assertion"] == "negated"
    assert preview.entry["clinical_time"] == "14:30"
    assert workflow.current() == original

    updated, identifier = workflow.save_manual_edit(preview)
    first, replacement = updated["events"]
    assert first["verification"] == "superseded"
    assert first["text"] == original["events"][0]["text"]
    assert replacement["id"] == identifier and replacement["version"] == 2
    assert replacement["verification"] == "confirmed"
    assert replacement["fields"]["laterality"] == "right"
    assert updated["utterances"][0] == original["utterances"][0]
    assert updated["utterances"][1]["source"] == "manual_edit"
    assert workflow.store.audit(updated["id"])[-1]["action"] == "entry_manually_edited"


def test_manual_draft_replaces_pending_version_and_keeps_spoken_review(workflow):
    workflow.save_manual_edit(prepare(workflow, "Patient reports right shoulder pain."))
    first, replacement = workflow.current()["events"]
    assert first["verification"] == "superseded"
    assert replacement["verification"] == "pending"
    assert replacement["clinical_time"] == first["clinical_time"]
    spoken = {"source": "microphone", "captured_at": "2099-12-15T10:11:12+00:00"}
    assert "read back" in workflow.handle("Confirm.", spoken).text
    assert workflow.current()["events"][-1]["verification"] == "pending"
    workflow.mark_readback_delivered(workflow.target(replacement))
    assert workflow.handle("Confirm.", spoken).text == "Entry confirmed."


def test_manual_edit_refuses_stale_preview_and_invalid_input(workflow):
    original = workflow.current()
    with pytest.raises(ValueError, match="HH:MM"):
        prepare(workflow, "Patient reports dizziness.", "44:25")
    with pytest.raises(ValueError, match="one clinical entry"):
        prepare(workflow, "Patient reports dizziness. Patient reports nausea.")
    assert workflow.current() == original
    first_preview = prepare(workflow, "Patient reports dizziness.")
    workflow.save_manual_edit(prepare(workflow, "Patient reports nausea."))
    with pytest.raises(ValueError, match="changed"):
        workflow.save_manual_edit(first_preview)


def test_closed_encounter_edit_requires_new_handover(workflow, tmp_path):
    workflow.handle("Confirm.")
    workflow.handle("Finish the encounter.")
    workflow.handle("Confirm close.")
    record = workflow.current()
    service = VoiceService.__new__(VoiceService)
    service.settings = Settings(models=tmp_path, data=tmp_path)
    service.store = workflow.store
    previous = generate(workflow.store, record["id"], tmp_path / "exports")
    hashes = workflow.store.audit(record["id"])[-1]["details"]["sha256"]
    assert service.report_path(record["id"]) == previous.folder / "handover.pdf"

    updated, _ = workflow.save_manual_edit(prepare(workflow, "Patient reports right shoulder pain."))
    assert updated["status"] == "closed"
    assert updated["closed_at"] == record["closed_at"]
    assert service.report_path(record["id"]) is None
    assert verify_export(previous.folder, hashes)
    revised = generate(workflow.store, record["id"], tmp_path / "exports")
    assert service.report_path(record["id"]) == revised.folder / "handover.pdf"


def test_manual_medication_name_converts_verbatim_note_and_flags_missing_route(workflow):
    workflow.handle("Patient received Hiperol at a dose of 500 mg.")
    workflow.handle("Confirm.")
    original = workflow.current()["events"][-1]
    assert original["kind"] == "observation"
    preview = workflow.prepare_manual_edit(ManualEdit(workflow.active_id, original["id"], original["text"],
                                                     medication_name="paracetamol"))
    assert preview.entry["kind"] == "medication"
    assert preview.entry["label"] == "paracetamol"
    assert preview.entry["fields"] == {"dose": "500", "dose_unit": "mg"}
    assert preview.entry["unresolved"] == ["route"]
    record, _ = workflow.save_manual_edit(preview)
    assert record["events"][-1]["verification"] == "pending"
    assert record["events"][-2]["text"] == original["text"]
    assert record["events"][-2]["verification"] == "superseded"
    assert record["utterances"][-1]["corrected_medication_name"] == "paracetamol"


def test_regenerated_handover_highlights_corrected_medication(workflow, tmp_path):
    workflow.handle("The patient received Hiperol at a dose of 4 mg intravenously.")
    workflow.handle("Confirm.")
    record = workflow.current()
    original = record["events"][-1]
    previous = generate(workflow.store, record["id"], tmp_path / "exports")
    correction = workflow.prepare_manual_edit(ManualEdit(record["id"], original["id"], original["text"],
                                                         medication_name="ondansetron"))
    updated, _ = workflow.save_manual_edit(correction)
    assert updated["events"][-2]["verification"] == "superseded"
    assert updated["events"][-1]["verification"] == "confirmed"
    regenerated = generate(workflow.store, record["id"], tmp_path / "exports")
    with closing(pypdfium2.PdfDocument(str(regenerated.folder / "handover.pdf"))) as pdf:
        text = pdf[0].get_textpage().get_text_bounded()
    assert "Ondansetron — 4 mg, IV" in text
    assert "Hiperol" not in text
    assert previous.folder != regenerated.folder


def test_delete_saved_entry_removes_it_from_handover_and_keeps_audit(workflow, tmp_path):
    workflow.handle("Confirm.")
    workflow.handle("The patient was given 4 mg of ondansetron intravenously.")
    workflow.handle("Confirm.")
    workflow.handle("Finish the encounter.")
    workflow.handle("Confirm close.")
    original = workflow.current()
    entry = original["events"][-1]
    service = VoiceService.__new__(VoiceService)
    service.settings = Settings(models=tmp_path, data=tmp_path)
    service.store = workflow.store
    previous = generate(workflow.store, original["id"], tmp_path / "exports")

    deleted = workflow.delete_entry(original["id"], entry["id"])

    assert deleted["status"] == "closed" and deleted["closed_at"] == original["closed_at"]
    assert deleted["events"][0] == original["events"][0]
    assert deleted["events"][-1]["verification"] == "deleted"
    assert deleted["utterances"] == original["utterances"]
    assert workflow.store.audit(original["id"])[-1]["action"] == "entry_manually_deleted"
    assert workflow.delete_entry(original["id"], entry["id"])["revision"] == deleted["revision"]
    with pytest.raises(ValueError, match="deleted"):
        workflow.prepare_manual_edit(ManualEdit(original["id"], entry["id"], "A medication was given."))
    assert service.report_path(original["id"]) is None
    assert (previous.folder / "handover.pdf").is_file()

    regenerated = generate(workflow.store, original["id"], tmp_path / "exports")
    supplement = tmp_path / "supplement.pdf"
    supplement_pdf(supplement, deleted)
    for path in (regenerated.folder / "handover.pdf", supplement):
        with closing(pypdfium2.PdfDocument(str(path))) as pdf:
            text = " ".join(page.get_textpage().get_text_bounded() for page in pdf).lower()
        assert "ondansetron" not in text
    payload = json.loads((regenerated.folder / "encounter.json").read_text(encoding="utf-8"))
    assert entry["id"] not in {item["id"] for item in payload["encounter"]["events"]}
    bundle = json.loads((regenerated.folder / "fhir-lite.json").read_text(encoding="utf-8"))
    assert not any(item["resource"]["resourceType"] == "MedicationAdministration" for item in bundle["entry"])


def test_deleting_focused_entry_clears_readback_and_preserves_other_drafts(workflow):
    audio = {"source": "microphone", "captured_at": "2099-01-01T00:00:00+00:00"}
    draft = workflow.handle("The patient reports nausea.", audio)
    workflow.mark_readback_delivered(draft.review_target)
    current = workflow.active()
    deleted_id = current["focus"]
    updated = workflow.delete_entry(current["id"], deleted_id)
    assert updated["focus"] == current["events"][0]["id"]
    assert "read back" in workflow.handle("Confirm.", audio).text
    assert [event["verification"] for event in workflow.active()["events"]] == ["pending", "deleted"]
