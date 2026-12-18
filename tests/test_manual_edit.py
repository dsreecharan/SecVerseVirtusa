from pathlib import Path

import pytest

from app.encounters import Encounters, ManualEdit
from app.reporting import generate, verify_export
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
