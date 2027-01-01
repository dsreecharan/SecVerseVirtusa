from queue import Queue
from threading import Event, Lock
from types import SimpleNamespace

import numpy as np
import pytest

from app.audio.capture import CHUNK, Capture, Frame, Segmenter, Utterance
from app.clinical.events import extract_events
from app.clinical.language import stated_time
from app.clinical.models import Entity
from app.encounters import Encounters, Reply, parse_intent
from app.reporting import fhir_lite, report_status
from app.settings import Settings
from app.simulator import measurements
from app.storage import Store
from app.worker import Worker


def record(workflow, text):
    previous = {event["id"] for event in workflow.active()["events"]}
    workflow.handle(text, {"source": "regression", "captured_at": "2026-12-09T10:11:12+00:00"})
    return [event for event in workflow.active()["events"] if event["id"] not in previous]


@pytest.fixture
def workflow(tmp_path):
    encounters = Encounters(Store(tmp_path), lambda _: [])
    encounters.handle("Start a patient record.")
    return encounters


def test_multi_medication_fields_bind_to_each_stated_span():
    text = ("At fourteen ten, medication A two point five milligrams was given orally. "
            "At fourteen fifteen, medication B five milligrams was administered intravenously.")
    first, second = extract_events(text, [])
    assert first["fields"] == {"dose": "2.5", "dose_unit": "mg", "route": "orally"}
    assert second["fields"] == {"dose": "5", "dose_unit": "mg", "route": "intravenously"}
    assert (first["clinical_time"], second["clinical_time"]) == ("14:10", "14:15")
    assert text[slice(*first["span"])] == "medication A"
    assert text[slice(*second["span"])] == "medication B"


def test_multiple_medications_with_only_one_set_of_attributes_remain_unresolved():
    entries = extract_events("Medication A and medication B were administered, 15 mg by mouth.", [])
    assert len(entries) == 2
    assert all(event["fields"] == {} and event["unresolved"] == ["dose", "dose_unit", "route"]
               for event in entries)


def test_dose_alternative_is_not_silently_resolved():
    event, = extract_events("Medication B was administered by mouth, five or fifteen milligrams.", [])
    assert event["fields"] == {"route": "by mouth"}
    assert set(event["unresolved"]) == {"dose", "dose_unit"}


def test_wordpiece_conjunction_and_hyphenated_doses_keep_independent_medications():
    text = "Aspirin 2-Mg was given by mouth, and morphine 11-Mg was administered intravenously."
    first = Entity("medication", "DRUG_NAME", "Aspirin", 0, 7, "fixture", "1")
    start = text.index("morphine")
    second = Entity("medication", "DRUG_NAME", "morphine", start, start + 8, "fixture", "1")
    entries = extract_events(text, [first, second])
    assert [item["fields"]["dose"] for item in entries] == ["2", "11"]
    ambiguous = "Aspirin and morphine were given by mouth."
    spans = [Entity("medication", "DRUG_NAME", "Aspirin and", 0, 11, "fixture", "1"),
             Entity("medication", "DRUG_NAME", "morphine", 12, 20, "fixture", "1")]
    entries = extract_events(ambiguous, spans)
    assert [item["label"] for item in entries] == ["Aspirin", "morphine"]
    assert all(not item["fields"] for item in entries)


def test_alternative_medication_names_do_not_establish_administration():
    entries = extract_events("Medication A or medication B was given orally.", [])
    assert len(entries) == 2
    assert all(item["assertion"] == "uncertain" and item["unresolved"] == ["medication identity"] for item in entries)


@pytest.mark.parametrize("text,labels,statuses", [
    ("No chest pain but severe abdominal pain.", ["chest pain", "abdominal pain"], ["negated", "reported"]),
    ("The patient denies nausea and reports dizziness.", ["nausea", "dizziness"], ["negated", "reported"]),
    ("Medication A was not given, but oxygen was started.",
     ["Medication A", "Oxygen administration"], ["negated", "completed"]),
    ("The patient previously had asthma.", ["asthma"], ["historical"]),
    ("Medical history, asthma.", ["asthma"], ["historical"]),
    ("Possible fracture of the left wrist.", ["fracture"], ["uncertain"]),
    ("We plan to insert an IV.", ["IV cannulation"], ["planned"]),
    ("IV insertion was attempted but not completed.", ["IV cannulation"], ["attempted"]),
    ("IV insertion was not attempted.", ["IV cannulation"], ["negated"]),
    ("The patient says medication B was taken yesterday.", ["medication B"], ["historical"]),
    ("No known allergies.", ["Allergies"], ["negated"]),
    ("Allergy status is unknown.", ["Allergies"], ["unknown"]),
])
def test_scoped_clinical_assertions(text, labels, statuses):
    events = extract_events(text, [])
    assert [event["label"] for event in events] == labels
    assert [event["assertion"] for event in events] == statuses
    assert all(text[slice(*event["assertion_span"])].strip() for event in events)


def test_two_findings_keep_their_own_laterality_and_severity():
    first, second = extract_events(
        "Patient reports severe pain in the left shoulder and mild pain in the right wrist.", [])
    assert first["fields"] == {"site": "shoulder", "laterality": "left", "severity": "severe"}
    assert second["fields"] == {"site": "wrist", "laterality": "right", "severity": "mild"}


def test_asr_punctuation_and_standalone_model_modifier_do_not_duplicate_entries():
    incident, = extract_events("Incident. Patient fell from a bicycle.", [])
    assert incident["label"] == "Incident" and "bicycle" in incident["text"]
    text = "The left shoulder pain is getting worse."
    start = text.index("worse")
    finding, = extract_events(text, [Entity("finding", "DISEASE", "worse", start, start + 5, "fixture", "1")])
    assert finding["label"] == "left shoulder pain"


@pytest.mark.parametrize("phrase,label,value,unit", [
    ("Blood pressure is one twenty over eighty.", "Blood Pressure", "120/80", None),
    ("Oxygen saturation is ninety-six percent.", "Spo2", "96", "percent"),
    ("Heart rate is one hundred and eight beats per minute.", "Heart Rate", "108", "beats per minute"),
    ("Pain score is 8 out of ten.", "Pain Score", "8", "out of ten"),
    ("Glasgow coma scale is 12 out of fifteen.", "Gcs", "12", "out of fifteen"),
    ("Blood glucose is 103 mg/dL.", "Blood Glucose", "103", "mg/dL"),
])
def test_spoken_vitals_preserve_stated_values_and_units(phrase, label, value, unit):
    event, = extract_events(phrase, [])
    assert event["label"] == label
    assert event["fields"].get("value") == value
    assert event["fields"].get("unit") == unit


def test_clock_cannot_be_mistaken_for_a_vital_value():
    event, = extract_events("Heart rate at 14:10.", [])
    assert event["clinical_time"] == "14:10"
    assert "value" not in event["fields"]


def test_midnight_and_chained_time_with_provenance(workflow):
    original, = record(workflow, "At twenty three fifty nine oxygen was started.")
    second, = record(workflow, "Five minutes after the previous intervention, the patient reported dizziness.")
    third, = record(workflow, "Ten minutes later, the patient reported nausea.")
    assert (original["clinical_time"], second["clinical_time"], third["clinical_time"]) == ("23:59", "00:04", "00:14")
    assert second["clinical_day_offset"] == third["clinical_day_offset"] == 1
    assert second["relationships"] == [{"type": "temporally_follows", "event_id": original["id"]}]
    assert third["related_event_id"] == second["id"]
    assert stated_time("Before pickup, patient reported itching.")["clinical_time"] is None


def test_unresolved_relative_time_stays_separate_from_capture_timestamp(workflow):
    event, = record(workflow, "Ten minutes later the patient reported nausea.")
    assert event["time_source"] == "relative_unresolved"
    assert event["clinical_time"] is None
    assert workflow.active()["utterances"][-1]["captured_at"] == "2026-12-09T10:11:12+00:00"


def test_time_correction_updates_only_selected_procedure_after_confirmation(workflow):
    original, = record(workflow, "At fourteen ten, a splint was applied on the right wrist.")
    workflow.handle("Confirm.")
    corrected, = record(workflow, "Correction, the procedure happened at fourteen twenty, not fourteen thirty.")
    assert corrected["verification"] == "pending"
    assert corrected["clinical_time"] == "14:20" and corrected["supersedes"] == original["id"]
    assert corrected["fields"]["laterality"] == "right"
    assert workflow.active()["events"][0]["verification"] == "confirmed"
    workflow.handle("That's correct.")
    assert [(item["verification"], item["clinical_time"]) for item in workflow.active()["events"]] == [
        ("superseded", "14:10"), ("confirmed", "14:20")]


def test_laterality_change_requires_confirmation_and_preserves_original(workflow):
    original, = record(workflow, "Patient reports right wrist pain.")
    workflow.handle("Confirm.")
    corrected, = record(workflow, "Correction, it was the left wrist.")
    assert corrected["label"] == "left wrist pain"
    assert corrected["verification"] == "pending"
    assert workflow.active()["events"][0]["fields"]["laterality"] == "right"
    assert corrected["relationships"] == [{"type": "corrects", "event_id": original["id"]}]


def test_ambiguous_reassessment_does_not_borrow_a_body_site(workflow):
    record(workflow, "Patient reports severe pain in the left shoulder and mild pain in the right wrist.")
    event, = record(workflow, "The pain is getting worse.")
    assert event["kind"] == "observation" and "referenced finding" in event["unresolved"]
    assert "site" not in event["fields"] and "relationships" not in event
    workflow.handle("Confirm.")
    assert workflow.active()["events"][-1]["verification"] == "pending"


def test_model_label_generic_pain_can_update_one_supported_finding(workflow):
    original, = record(workflow, "Patient reports right wrist pain.")
    text = "The pain has worsened."
    workflow.extract = lambda _: [Entity("finding", "CLINICAL_FINDING", "pain", 4, 8, "fixture", "1")]
    changed, = record(workflow, text)
    assert changed["label"] == original["label"]
    assert changed["fields"]["change"] == "worsened"
    assert changed["relationships"] == [{"type": "reassesses", "event_id": original["id"]}]


def test_temporal_proximity_does_not_create_a_causal_link(workflow):
    record(workflow, "At fourteen ten medication B five milligrams was given orally.")
    event, = record(workflow, "Five minutes later the patient reported dizziness.")
    assert event["clinical_time"] == "14:15"
    assert [item["type"] for item in event["relationships"]] == ["temporally_follows"]


def test_pending_correction_does_not_block_unrelated_dictation(workflow):
    record(workflow, "Medication B was given by mouth.")
    workflow.handle("Correct the last medication entry.")
    event, = record(workflow, "The patient reports dizziness.")
    assert event["kind"] == "finding" and event["label"] == "dizziness"
    assert workflow.active()["correction_target"]


def test_explicit_close_and_documentation_word_safety(workflow):
    assert parse_intent("Finish the encounter.") == "close"
    assert parse_intent("The caller asked us to finish the encounter.") is None
    assert parse_intent("No, correct that.") == "correct_focus"
    workflow.handle("Finish the encounter.")
    workflow.handle("That's correct.")
    assert workflow.active()["status"] == "active"
    workflow.handle("Confirm close.")
    assert workflow.current()["status"] == "closed"


def test_simulated_values_have_encounter_and_signal_provenance(workflow):
    workflow.handle("Connect simulator.")
    workflow.add_measurements(measurements(2, "changing-readings"))
    device = next(item for item in workflow.active()["events"] if item["label"] == "SpO2")
    assert device["fields"]["value"] is None and device["simulation"]["signal_quality"] == "weak"
    assert device["simulation"]["encounter_id"] == workflow.active_id
    assert all(item["resource"]["resourceType"] != "Observation"
               for item in fhir_lite(workflow.active(), "fixture", "2026-12-09")["entry"])
    assert report_status(workflow.active()) == "DRAFT / UNRESOLVED"


def capture_without_device():
    capture = Capture.__new__(Capture)
    capture.frames = Queue(maxsize=1)
    capture.enabled = Event()
    capture.enabled.set()
    capture.gate = Lock()
    capture.lost = False
    return capture


def test_playback_gate_rejects_echo_and_does_not_discard_queued_user_audio():
    capture = capture_without_device()
    pcm = np.ones(CHUNK, dtype=np.int16).tobytes()
    status = SimpleNamespace(input_overflow=False)
    capture._receive(pcm, CHUNK, None, status)
    assert not capture.suspend_for_playback()
    assert capture.next(0) is not None
    assert capture.suspend_for_playback()
    capture._receive(pcm, CHUNK, None, status)
    assert capture.next(0) is None
    capture.resume_buffering()
    capture._receive(pcm, CHUNK, None, status)
    assert capture.next(0) is not None


def test_overflow_is_latched_and_discards_discontinuous_buffer():
    capture = capture_without_device()
    pcm = np.ones(CHUNK, dtype=np.int16).tobytes()
    status = SimpleNamespace(input_overflow=False)
    capture._receive(pcm, CHUNK, None, status)
    capture._receive(pcm, CHUNK, None, status)
    assert capture.take_loss() and capture.next(0) is None
    assert not capture.take_loss()


def test_failed_inference_and_export_do_not_announce_success(workflow, tmp_path):
    worker = Worker(Settings(tmp_path, tmp_path), listen=False)
    worker.current = workflow.active()
    replies = []
    heard = []
    worker.response.connect(replies.append)
    worker.transcript.connect(heard.append)
    pcm = Utterance(np.zeros(CHUNK, dtype=np.int16), "fixture")

    def failed(*args):
        raise RuntimeError("local fixture failure")

    worker.service = SimpleNamespace(route=failed, encounters=workflow)
    worker.process(pcm, "synthetic_audio")
    assert not heard and "could not finish" in replies[-1]
    assert not workflow.active()["events"]
    worker.service = SimpleNamespace(route=lambda *_: (Reply("Encounter closed.", "closed"), {}),
                                     export=failed, encounters=workflow)
    worker.publish = lambda: None
    worker.process(pcm, "synthetic_audio")
    assert "could not finish" in replies[-1] and "generated" not in replies[-1]


def test_truncated_utterance_is_audited_before_inference(workflow, tmp_path):
    worker = Worker(Settings(tmp_path, tmp_path), listen=False)
    worker.segmenter = SimpleNamespace(reset=lambda: None)
    worker.service = SimpleNamespace(encounters=workflow, wake=SimpleNamespace(reset=lambda: None))
    worker.process(Utterance(np.zeros(CHUNK, dtype=np.int16), "fixture", truncated=True))
    assert workflow.store.audit(workflow.active_id)[-1]["action"] == "audio_capture_interrupted"
    assert not workflow.active()["events"]


def test_segmenter_remembers_tail_of_the_frame_it_finishes():
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: float(bool(samples.any())))
    segmenter = Segmenter(detector, silence_seconds=0.032)
    voiced = np.ones(3 * 512, dtype=np.int16)
    assert segmenter.feed(Frame(voiced, "fixture", received_tick=2.0)) is None
    result = segmenter.feed(Frame(np.zeros(700, dtype=np.int16), "fixture", received_tick=3.0))
    assert result and result.speech_end_tick == 2.0 and not result.truncated
    assert len(segmenter.remainder) == 188


def test_segmenter_ignores_low_energy_noise_and_brief_disturbances():
    # Simulate background noise that fools Silero probability (0.72) with low RMS or brief spikes
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.72)
    segmenter = Segmenter(
        detector,
        silence_seconds=0.32,
        onset_frames=4,
        start_threshold=0.68,
        sustain_threshold=0.52,
        min_voiced_frames=8,
        min_rms=140.0,
        adaptive_snr=2.0,
    )
    rng = np.random.default_rng(7)
    # 1. Ambient disturbance below energy threshold -> never starts recording
    low_noise = (rng.normal(0, 50, size=512 * 12)).astype(np.int16)
    assert segmenter.feed(Frame(low_noise, "fixture", received_tick=1.0)) is None
    assert not segmenter.started

    # 2. Brief 2-frame pop (too short for onset_frames=4) -> never starts recording
    brief_pop = np.full(512 * 2, 1200, dtype=np.int16)
    assert segmenter.feed(Frame(brief_pop, "fixture", received_tick=2.0)) is None
    assert not segmenter.started

    # 3. Genuine foreground speech above RMS & onset followed by silence -> emits 1 clean utterance
    foreground = np.full(512 * 10, 1500, dtype=np.int16)
    silence = np.zeros(512 * 12, dtype=np.int16)
    assert segmenter.feed(Frame(foreground, "fixture", received_tick=3.0)) is None
    assert segmenter.started
    utterance = segmenter.feed(Frame(silence, "fixture", received_tick=4.0))
    assert utterance is not None and not utterance.truncated
    assert not segmenter.started


def test_segmenter_adaptive_pause_and_partial_audio():
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: float(bool(samples.any())))
    segmenter = Segmenter(
        detector,
        silence_seconds=0.064,        # 2 frames for short utterances
        long_silence_seconds=0.16,    # 5 frames once utterance >= 0.16s (5 voiced frames)
        long_utterance_seconds=0.16,
    )
    # Short command (3 voiced frames) ends after 2 silent frames and provides partial buffer beforehand
    assert segmenter.feed(Frame(np.ones(3 * 512, dtype=np.int16), "fixture")) is None
    assert segmenter.current_audio() is not None and segmenter.current_audio().size >= 3 * 512
    short = segmenter.feed(Frame(np.zeros(2 * 512, dtype=np.int16), "fixture"))
    assert short is not None

    # Long narration (6 voiced frames) tolerates 3 silent frames without prematurely cutting off
    assert segmenter.feed(Frame(np.ones(6 * 512, dtype=np.int16), "fixture")) is None
    assert segmenter.feed(Frame(np.zeros(3 * 512, dtype=np.int16), "fixture")) is None
    assert segmenter.started
    long_utt = segmenter.feed(Frame(np.zeros(2 * 512, dtype=np.int16), "fixture"))
    assert long_utt is not None


def test_worker_streaming_partial_and_barge_in(workflow, tmp_path, monkeypatch):
    import app.worker as worker_mod

    settings = Settings(tmp_path, tmp_path, continuous_conversation=True, barge_in=True)
    worker = Worker(settings, listen=True)
    worker.current = workflow.active()
    partials = []
    wakes = []
    worker.partial_transcript.connect(partials.append)
    worker.wake_detected.connect(lambda: wakes.append(True))

    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.9 if samples.any() else 0.0)
    worker.segmenter = Segmenter(detector, silence_seconds=0.32, onset_frames=2, min_voiced_frames=2)

    # Verify streaming partial updates emit while speech is active
    worker._fast_partial_enabled = True
    worker.service = SimpleNamespace(
        whisper=SimpleNamespace(transcribe_partial=lambda pcm: "The patient reports"),
        vad=detector,
        wake=SimpleNamespace(reset=lambda: None),
        encounters=workflow,
        piper=None,
    )
    worker.segmenter.feed(Frame(np.full(512 * 18, 800, dtype=np.int16), "fixture"))
    worker._partial_next_at = 0.0
    worker._maybe_emit_partial(1.0)
    assert partials == ["The patient reports"]
    worker._clear_partial()
    assert partials == ["The patient reports", ""]
    worker.segmenter.reset()

    # Verify barge-in cancels TTS playback and feeds interrupted frames into segmenter
    capture = capture_without_device()
    capture.frames = Queue(maxsize=16)
    capture.clear = lambda: None
    monkeypatch.setattr(worker_mod, "is_headphone_output", lambda _dev: True)
    worker.capture = capture
    worker.pending_voice = "This is a long readback response."

    def fake_play(text, cancel, *, device=None, on_level=None, on_tick=None):
        for _ in range(4):
            capture._receive(np.full(CHUNK, 900, dtype=np.int16).tobytes(), CHUNK, None,
                             SimpleNamespace(input_overflow=False))
            if on_tick:
                on_tick()
            if cancel.is_set():
                return SimpleNamespace(output_tick=None, completed=False)
        return SimpleNamespace(output_tick=1.0, completed=True)

    worker.service.piper = SimpleNamespace(play_interruptible=fake_play)
    worker.play_when_idle()
    assert worker.playback_cancel.is_set()
    assert wakes
    assert worker.segmenter.started and worker.segmenter.current_audio() is not None


def test_voice_standby_command_pauses_session_without_recording(workflow):
    reply = workflow.handle("Go to standby.")
    assert reply.operation == "voice_standby"
    assert not workflow.active()["events"]


def test_execution_mode_preferences_and_settings_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.settings import load_saved_execution_mode, save_execution_mode
    from app.ui import Window

    assert load_saved_execution_mode(tmp_path) == "both"
    save_execution_mode(tmp_path, "cpu")
    assert load_saved_execution_mode(tmp_path) == "cpu"
    save_execution_mode(tmp_path, "gpu")
    assert load_saved_execution_mode(tmp_path) == "gpu"

    app = QApplication.instance() or QApplication([])
    assert app
    settings = Settings(tmp_path, tmp_path, execution_mode="both", asr_device="auto")
    window = Window(settings, listen=False, start_worker=False)
    try:
        modes = [window.compute_mode.itemData(i) for i in range(window.compute_mode.count())]
        assert modes == ["both", "gpu", "cpu"]
        window.ready({
            "execution_mode": "both",
            "whisper": "cuda / int8_float16",
            "clinical": "4 local models / CPU",
            "audio": "Piper, openWakeWord and Silero / CPU",
            "fallback": None,
            "note": "",
        })
        submitted = []
        window.worker.submit = lambda op, val=None: submitted.append((op, val))
        cpu_idx = window.compute_mode.findData("cpu")
        window.compute_mode.setCurrentIndex(cpu_idx)
        assert submitted[-1] == ("execution_mode", "cpu")
        assert load_saved_execution_mode(tmp_path) == "cpu"
        assert "CPU" in window.compute_status.text()
    finally:
        window.close()


def test_worker_execution_mode_switches_live(workflow, tmp_path):
    settings = Settings(tmp_path, tmp_path, execution_mode="both", asr_device="auto")
    worker = Worker(settings, listen=False)
    worker.current = workflow.active()
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.0)
    new_vad = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.0)
    worker.segmenter = Segmenter(detector, silence_seconds=0.7)
    worker.standby_segmenter = Segmenter(detector, silence_seconds=0.4)
    seen = {}

    def fake_set_mode(new_settings, _progress=None):
        seen["mode"] = new_settings.execution_mode
        seen["asr"] = new_settings.asr_device
        worker.service.whisper.device = "cpu" if new_settings.execution_mode == "cpu" else "cuda"
        worker.service.vad = new_vad
        return {
            "execution_mode": new_settings.execution_mode,
            "whisper": f"{worker.service.whisper.device} / int8",
            "clinical": "4 local models / CPU",
            "audio": "Piper, openWakeWord and Silero / CPU",
            "fallback": None,
            "note": "",
        }

    worker.service = SimpleNamespace(
        whisper=SimpleNamespace(device="cuda"),
        vad=detector,
        wake=SimpleNamespace(reset=lambda: None),
        encounters=workflow,
        set_execution_mode=fake_set_mode,
    )
    readies = []
    worker.ready.connect(readies.append)
    worker.submit("execution_mode", "cpu")
    worker.check_command()
    assert seen == {"mode": "cpu", "asr": "cpu"}
    assert worker.settings.execution_mode == "cpu"
    assert worker.segmenter.vad is new_vad
    assert not worker._fast_partial_enabled
    assert readies[-1]["execution_mode"] == "cpu"


def test_wake_phrase_stays_armed_and_standby_fallback_works(workflow, tmp_path, monkeypatch):
    from time import monotonic
    from app.storage import utc_now
    import app.worker as worker_mod

    monkeypatch.setattr(worker_mod, "play_chime", lambda *a, **kw: None)
    monkeypatch.setattr(worker_mod, "uses_native_wake_model", lambda _s: True)
    settings = Settings(tmp_path, tmp_path, bystander_filter=True, continuous_conversation=True)
    worker = Worker(settings, listen=True)
    worker.current = workflow.active()
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.9 if samples.any() else 0.0)
    worker.segmenter = Segmenter(detector, silence_seconds=0.32, onset_frames=2, min_voiced_frames=2)
    worker.standby_segmenter = Segmenter(detector, silence_seconds=0.32, onset_frames=2, min_voiced_frames=2)

    wakes = []
    states = []
    worker.wake_detected.connect(lambda: wakes.append(True))
    worker.state.connect(states.append)

    # 1. Native wake trigger must NOT feed its own trailing wake frame into command segmenter
    capture = capture_without_device()
    capture.frames = Queue(maxsize=16)
    capture.healthy = lambda: True
    capture._receive(np.full(CHUNK, 900, dtype=np.int16).tobytes(), CHUNK, None, SimpleNamespace(input_overflow=False))
    worker.capture = capture
    worker.service = SimpleNamespace(
        encounters=workflow,
        wake=SimpleNamespace(threshold=0.5, score=lambda _pcm: 0.95, reset=lambda: None),
        whisper=SimpleNamespace(transcribe=lambda _pcm: SimpleNamespace(text="", segments=())),
    )
    worker.read_microphone()
    assert wakes == [True]
    assert worker.listening_until > monotonic()
    assert not worker.segmenter.started and not worker.segmenter.parts

    # 2. Saying "Hey SecVerse" while ALREADY listening must re-arm listening, NEVER drop to standby
    worker.service.whisper = SimpleNamespace(transcribe=lambda _pcm: SimpleNamespace(text="Hey SecVerse", segments=()))
    worker.process(Utterance(np.full(16000, 900, dtype=np.int16), utc_now(), speech_end_tick=0.0))
    assert len(wakes) == 2
    assert worker.listening_until > monotonic()
    assert not states[-1].startswith("Wake-word listening")

    # 3. Bystander or empty noise during an active listening window must keep remaining listening active
    worker.responder_rms = 2500.0
    worker.service.whisper = SimpleNamespace(
        transcribe=lambda _pcm: SimpleNamespace(text="The doors.", segments=({"avg_logprob": -0.7},))
    )
    worker.service.route = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Should stay filtered"))
    worker.process(Utterance(np.full(16000, 120, dtype=np.int16), utc_now(), speech_end_tick=0.0))
    assert worker.listening_until > monotonic()

    # 4. Hybrid fallback: when native wake misses (<0.5), standby_segmenter still wakes via Whisper + runs trailing command
    worker.standby()
    assert worker.listening_until == 0
    monkeypatch.setattr(worker_mod, "uses_native_wake_model", lambda _s: True)
    capture.clear()
    for _ in range(3):
        capture._receive(np.full(CHUNK, 900, dtype=np.int16).tobytes(), CHUNK, None, SimpleNamespace(input_overflow=False))
    for _ in range(6):
        capture._receive(np.zeros(CHUNK, dtype=np.int16).tobytes(), CHUNK, None, SimpleNamespace(input_overflow=False))
    routed = []
    worker.service = SimpleNamespace(
        encounters=workflow,
        wake=SimpleNamespace(threshold=0.5, score=lambda _pcm: 0.20, reset=lambda: None),
        whisper=SimpleNamespace(transcribe=lambda _pcm: SimpleNamespace(text="Hey sec verse, Confirm close", segments=())),
        route=lambda utt, source="microphone", pre_transcribed=None: (
            routed.append(pre_transcribed[1]) or (workflow.handle(pre_transcribed[1]), {"text": pre_transcribed[1]})
        ),
    )
    for _ in range(4):
        worker.read_microphone()
    assert len(wakes) == 3
    assert worker.listening_until > monotonic()
    assert routed == ["Confirm close"]


def test_whisper_dedupe_and_incident_no_duplicate_events():
    from app.audio.models import Whisper
    from app.clinical.events import extract_events
    from app.clinical.models import Entity

    assert Whisper._dedupe_text("Broken legs. Broken legs.") == "Broken legs."
    assert Whisper._dedupe_text("Broken legs Broken legs") == "Broken legs"

    events_broken = extract_events("Broken legs. Broken legs.", [])
    assert len(events_broken) == 1
    assert events_broken[0]["text"] == "Broken legs"

    accident_ents = [Entity("finding", "CONDITION", "accident", 17, 25, "test", "test")]
    events_acc = extract_events("Patient met with accident.", accident_ents)
    assert len(events_acc) == 1
    assert events_acc[0]["kind"] == "observation" and events_acc[0]["fields"]["category"] == "incident"
