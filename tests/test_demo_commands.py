from __future__ import annotations

from dataclasses import replace

from app.encounters import Encounters
from app.settings import Settings
from app.storage import Store


def test_screenshot_demo_command_flow_and_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app.ui import Window

    encounters = Encounters(Store(tmp_path), lambda _: [])
    assert encounters.handle("Please open a fresh patient chart.").text == "New synthetic patient encounter started."

    r1 = encounters.handle("Incident. The patient fell from a bicycle.",
                           {"source": "synthetic_audio", "captured_at": "2026-12-23T14:05:00+00:00"})
    assert r1.review_target is not None
    assert encounters.handle("Yes, that's correct.").text == "Entry confirmed."

    r2 = encounters.handle("The patient reports severe left shoulder pain.")
    assert "left shoulder pain" in r2.text
    r3 = encounters.handle("Correction, the pain was in the right shoulder.")
    assert "right shoulder pain" in r3.text
    assert encounters.handle("Yes, that's correct.").text == "Entry confirmed."

    r4 = encounters.handle("At fourteen ten, a splint was applied.")
    assert "Splint application" in r4.text
    assert encounters.handle("Yes, that's correct.").text == "Entry confirmed."

    r5 = encounters.handle("There is no chest pain.")
    assert "chest pain" in r5.text.lower()
    assert encounters.handle("Yes, that's correct.").text == "Entry confirmed."

    r6 = encounters.handle("Heart rate was 102 beats per minute.")
    assert "102 beats per minute" in r6.text
    assert encounters.handle("Yes, that's correct.").text == "Entry confirmed."

    summary = encounters.handle("Please give me a patient summary.")
    assert "0 entries await verification." in summary.text
    assert "right shoulder pain" in summary.text
    assert "Splint application" in summary.text
    assert "Heart Rate" in summary.text

    record = encounters.current()
    confirmed = [e for e in record["events"] if e["verification"] == "confirmed"]
    superseded = [e for e in record["events"] if e["verification"] == "superseded"]
    assert len(confirmed) == 5
    assert len(superseded) == 1
    assert confirmed[2]["clinical_time"] == "14:10"
    assert confirmed[3]["assertion"] == "negated"
    assert confirmed[4]["fields"] == {"value": "102", "unit": "beats per minute"}

    app = QApplication.instance() or QApplication([])
    assert app
    window = Window(replace(Settings.local(), data=tmp_path), listen=False, start_worker=False)
    try:
        window.update_snapshot(record)
        times = [window.timeline.item(r).data(Qt.ItemDataRole.UserRole)["time"]
                 for r in range(window.timeline.count())]
        assert any("14:10" in t for t in times)
        assert any("(narration)" in t for t in times)
        assert window.raw_button.text() == "Show raw evidence"
        assert window.documented_vitals.rowCount() == 1
        assert "102 beats per minute" in window.documented_vitals.item(0, 2).text()
        assert window.documented_vitals.item(0, 3).text() == "Confirmed"
        assert window.start_encounter_btn.text() == "Start new encounter"
        assert window.manual_input is not None
        assert window.timeline_confirm_btn.text() == "Confirm"
        assert window.edit_button.text() == "Edit entry"
    finally:
        window.close()


def test_whisper_filler_variants_and_manual_edit(tmp_path):
    from app.audio.models import extract_wake_command

    matched, cmd = extract_wake_command("Hey SecVerse, please open a fresh patient chart.", "Hey SecVerse")
    assert matched and cmd == "please open a fresh patient chart."
    matched_var, cmd_var = extract_wake_command("Hey sec first.", "Hey SecVerse")
    assert matched_var and cmd_var == ""
    matched_fuzzy, cmd_fuzzy = extract_wake_command("Hey six verse, open a fresh patient chart.", "Hey SecVerse")
    assert matched_fuzzy and cmd_fuzzy == "open a fresh patient chart."
    non_wake, _ = extract_wake_command("The patient reports severe chest pain.", "Hey SecVerse")
    assert not non_wake

    encounters = Encounters(Store(tmp_path), lambda _: [])
    assert encounters.handle("Hey SecVerse, please open a fresh patient chart.").text == "New synthetic patient encounter started."
    assert encounters.handle("Hey SecVerse, close encounter.").text == "0 entries remain unverified. Say confirm close to finish, or cancel close to continue."
    assert encounters.handle("Cancel close.").text == "Encounter closure cancelled."
    encounters.handle("At 14 10, a splint was applied.")
    assert encounters.handle("Okay, yes, that's right.").text == "Entry confirmed."
    splint = encounters.active()["events"][-1]
    assert splint["clinical_time"] == "14:10"

    edited = encounters.manual_edit(splint["id"], "At 14:15, traction splint applied.", "14:15")
    assert "Manual edit saved as pending." in edited.text
    assert encounters.manual_review(None, "confirm").text == "Entry confirmed."
    old, new = encounters.active()["events"]
    assert old["verification"] == "superseded"
    assert new["verification"] == "confirmed"
    assert new["clinical_time"] == "14:15"
    assert "Splint application" in encounters.handle("What findings have we confirmed?").text


def test_windows_audio_devices_filters_non_wasapi_and_virtual_extras(monkeypatch):
    import sounddevice as sd
    from app.audio.capture import windows_audio_devices

    monkeypatch.setattr(sd, "query_hostapis", lambda: [
        {"name": "MME", "default_input_device": 0, "default_output_device": 1},
        {"name": "Windows WASAPI", "default_input_device": 3, "default_output_device": 4},
        {"name": "Windows WDM-KS", "default_input_device": 5, "default_output_device": 6},
    ])
    monkeypatch.setattr(sd, "query_devices", lambda: [
        {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0},
        {"name": "Speakers (Realtek)", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2},
        {"name": "Stereo Mix (Realtek)", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0},
        {"name": "Headset (OnePlus Nord Buds 3r)", "hostapi": 1, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Headphones (OnePlus Nord Buds 3r)", "hostapi": 1, "max_input_channels": 0, "max_output_channels": 2},
        {"name": "PC Speaker (Realtek SST)", "hostapi": 2, "max_input_channels": 1, "max_output_channels": 2},
    ])
    inputs, outputs = windows_audio_devices()
    assert inputs == [{"index": 3, "name": "Headset (OnePlus Nord Buds 3r)", "api": "Windows WASAPI", "default": True}]
    assert outputs == [{"index": 4, "name": "Headphones (OnePlus Nord Buds 3r)", "api": "Windows WASAPI", "default": True}]


def test_hey_secverse_wakeword_model_multi_pitch_and_negatives():
    import numpy as np
    from scipy.signal import resample_poly
    from app.audio.models import RATE, Piper, WakeWord, uses_native_wake_model

    settings = Settings.local()
    assert settings.wake_model == "hey_secverse_v0.1.onnx"
    assert uses_native_wake_model(settings)
    if not (settings.models / "wakeword" / "hey_secverse_v0.1.onnx").is_file():
        pytest.skip("Local wakeword ONNX assets not provisioned in this environment")

    piper = Piper(settings)
    wake = WakeWord(settings)
    pad = np.zeros(RATE, dtype=np.int16)

    def peak_for(pcm: np.ndarray) -> float:
        wake.reset()
        clip = np.concatenate((pad, pcm, pad))
        return max(wake.score(clip[i:i + 1280]) for i in range(0, len(clip) - 1279, 1280))

    base = piper.sample("Hey SecVerse")
    assert peak_for(base) >= 0.85
    # Male low-pitch simulation (-2.5 semitones) and female high-pitch simulation (+2.5 semitones)
    male_low = np.clip(resample_poly(base.astype(np.float32), 115, 100), -32768, 32767).astype(np.int16)
    female_high = np.clip(resample_poly(base.astype(np.float32), 86, 100), -32768, 32767).astype(np.int16)
    assert peak_for(male_low) >= 0.85
    assert peak_for(female_high) >= 0.85
    # Hard clinical negatives and silence must stay well below wake threshold
    assert peak_for(piper.sample("The patient reports severe chest pain.")) < 0.2
    assert peak_for(piper.sample("Emergency services notified.")) < 0.2
    assert peak_for(np.zeros(RATE, dtype=np.int16)) < 0.05
