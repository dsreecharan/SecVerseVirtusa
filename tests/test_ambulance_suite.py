"""Comprehensive production ambulance & field clinical test suite (quiet + siren + wind/air + cabin noise)."""
from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pytest

from app.audio.capture import CHUNK, Frame, Segmenter
from app.audio.models import RATE, Piper, Silero, WakeWord, Whisper, uses_native_wake_model
from app.audio.processing import MicrophoneProcessing
from app.clinical.events import extract_events
from app.encounters import Encounters
from app.reporting import generate, validate_fhir_lite, verify_export
from app.settings import Settings
from app.storage import Store, utc_now
from app.voice import VoiceService
from scripts.ambulance_noise import diesel_cabin_noise, mix_at_snr, siren_wail, wind_air_blast


@pytest.fixture
def ems(tmp_path):
    enc = Encounters(Store(tmp_path), lambda _: [])
    enc.start()
    return enc


def _stream_through_segmenter(pcm: np.ndarray, proc: MicrophoneProcessing, seg: Segmenter) -> list:
    out = []
    for i in range(0, len(pcm) - CHUNK + 1, CHUNK):
        frame = proc.process(Frame(pcm[i:i + CHUNK], utc_now()))
        utt = seg.feed(frame)
        if utt is not None:
            out.append(utt)
    return out


def test_ambulance_correction_flows_all_styles(ems):
    # 1. Pending medication -> "Correct the entry." -> follow-up dose correction
    ems.handle("Epinephrine 1 milligram pushed intravenously.")
    prompt = ems.handle("Correct the entry.")
    assert "correcting epinephrine" in prompt.text.casefold()
    fixed = ems.handle("The dose was 2 milligrams.")
    assert "Correction captured." in fixed.text
    assert ems.active()["events"][-1]["fields"]["dose"] == "2"
    ems.handle("Confirm that entry.")
    assert ems.active()["events"][-1]["verification"] == "confirmed"

    # 2. Already-confirmed entry (focus is None) -> "Correct the entry." still selects latest usable entry
    ems.handle("Tourniquet applied to left leg.")
    ems.handle("Confirm that entry.")
    assert ems.active()["focus"] is None
    req = ems.handle("Correct the entry.")
    assert "Correcting Tourniquet application" in req.text
    lat = ems.handle("Correction, it was the right leg.")
    assert lat.review_target is not None
    assert ems.active()["events"][-1]["fields"]["laterality"] == "right"
    ems.handle("Confirm that entry.")

    # 3. Single-turn inline "Correct the entry, <replacement>"
    ems.handle("Patient reports mild headache.")
    ems.handle("Confirm that entry.")
    inline = ems.handle("Correct the entry, aspirin 160 milligrams by mouth.")
    assert "Correction captured." in inline.text
    latest = ems.active()["events"][-1]
    assert latest["kind"] == "medication"
    assert latest["fields"]["dose"] == "160"
    assert latest["normalized_route"] == "oral"

    # 4. Inline vital fix
    ems.handle("Heart rate is 118 beats per minute.")
    vfix = ems.handle("Fix the last entry, heart rate 96 beats per minute.")
    assert "Correction captured." in vfix.text
    assert ems.active()["events"][-1]["fields"]["value"] == "96"


def test_ambulance_medications_pushed_routes_and_procedures():
    epi, = extract_events("Epinephrine 1 milligram pushed intravenously.", [])
    assert (epi["kind"], epi["label"].casefold(), epi["assertion"], epi["normalized_route"]) == (
        "medication", "epinephrine", "completed", "intravenous"
    )
    assert epi["fields"]["dose"] == "1" and epi["fields"]["dose_unit"] == "mg"
    assert epi["unresolved"] == []

    # "pushed" without specifying route preserves missing-route guardrail
    epi_no_route, = extract_events("Epinephrine 1 milligram pushed.", [])
    assert epi_no_route["assertion"] == "completed"
    assert epi_no_route["unresolved"] == ["route"]

    narcan, = extract_events("Narcan 2 mg pushed intranasally.", [])
    assert (narcan["label"], narcan["assertion"], narcan["normalized_route"]) == (
        "naloxone", "completed", "intranasal"
    )

    midaz, = extract_events("Midazolam 5 mg pushed via the IO line.", [])
    assert (midaz["label"].casefold(), midaz["assertion"], midaz["normalized_route"]) == (
        "midazolam", "completed", "intraosseous"
    )

    txa, = extract_events("Tranexamic acid 1 gram infused intravenously.", [])
    assert (txa["kind"], txa["assertion"], txa["normalized_route"]) == ("medication", "completed", "intravenous")

    for statement, expected_label in (
        ("Needle decompression was performed on the left chest.", "Needle decompression"),
        ("Vented chest seal applied to chest.", "Chest seal"),
        ("IO access established.", "IO cannulation"),
        ("Tourniquet applied to left leg.", "Tourniquet application"),
        ("Cervical collar placed.", "Cervical immobilization"),
        ("Pelvic binder applied.", "Pelvic binder"),
        ("12-lead ECG performed.", "ECG monitoring"),
        ("Defibrillation shock delivered.", "Defibrillation"),
        ("Hemostatic gauze applied for bleeding control.", "Bleeding control"),
    ):
        ev, = extract_events(statement, [])
        assert ev["kind"] == "procedure" and ev["label"] == expected_label
        assert ev["assertion"] == "completed"


def test_ambulance_disturbance_rejection_and_speech_over_noise(tmp_path):
    settings = replace(Settings.local(), data=tmp_path, execution_mode="both", asr_device="auto")
    if not (settings.models / "asr" / "whisper-large-v3-turbo" / "model.bin").is_file():
        pytest.skip("Local SecVerse model weights not present")

    rng = np.random.default_rng(2026)
    proc = MicrophoneProcessing()
    service = VoiceService(settings, defer_clinical=False)
    try:
        silero = service.vad
        wake = service.wake
        piper = service.piper
        assert uses_native_wake_model(settings)

        def fresh_seg() -> Segmenter:
            return Segmenter(
                silero,
                settings.silence_seconds,
                onset_frames=3,
                start_threshold=0.58,
                sustain_threshold=0.45,
                min_voiced_frames=5,
                min_rms=60.0,
                adaptive_snr=1.35,
                max_seconds=30.0,
                long_silence_seconds=settings.long_silence_seconds,
                spectral_guard=True,
            )

        # 1. Pure disturbances (ambulance sirens, wind/air blasts, diesel cabin) MUST NOT trigger wake or capture
        disturbances = {
            "siren_wail": np.clip(siren_wail(RATE * 3, rng, yelp=False) * 2600.0, -32768, 32767).astype(np.int16),
            "siren_yelp": np.clip(siren_wail(RATE * 3, rng, yelp=True) * 2400.0, -32768, 32767).astype(np.int16),
            "wind_air": np.clip(wind_air_blast(RATE * 3, rng) * 2800.0, -32768, 32767).astype(np.int16),
            "diesel_cabin": np.clip(diesel_cabin_noise(RATE * 3, rng) * 2200.0, -32768, 32767).astype(np.int16),
        }
        for name, noise_pcm in disturbances.items():
            proc.reset()
            seg = fresh_seg()
            wake.reset()
            captured = _stream_through_segmenter(noise_pcm, proc, seg)
            assert not captured, f"False utterance triggered on pure {name}"
            assert not seg.started, f"Segmenter stuck open on pure {name}"
            proc.reset()
            wake_peak = max(
                wake.score(proc.process(Frame(noise_pcm[i:i + CHUNK], "")).pcm)
                for i in range(0, len(noise_pcm) - CHUNK + 1, CHUNK)
            )
            assert wake_peak < 0.25, f"False wake ({wake_peak:.3f}) on pure {name}"

        # 2. Full end-to-end ambulance synthetic audio encounter across quiet + siren + wind + diesel cabin noise
        pad = np.zeros(RATE, dtype=np.int16)

        # Verify "Hey SecVerse" wakes reliably even over wind/air and siren noise
        hey_clean = piper.sample("Hey SecVerse")
        hey_wind = mix_at_snr(np.concatenate((pad, hey_clean, pad)), wind_air_blast(RATE * 4, rng), snr_db=9.0)
        proc.reset()
        wake.reset()
        assert max(
            wake.score(proc.process(Frame(hey_wind[i:i + CHUNK], "")).pcm)
            for i in range(0, len(hey_wind) - CHUNK + 1, CHUNK)
        ) >= 0.50

        hey_siren = mix_at_snr(np.concatenate((pad, hey_clean, pad)), siren_wail(RATE * 4, rng), snr_db=9.0)
        proc.reset()
        wake.reset()
        assert max(
            wake.score(proc.process(Frame(hey_siren[i:i + CHUNK], "")).pcm)
            for i in range(0, len(hey_siren) - CHUNK + 1, CHUNK)
        ) >= 0.50

        # End-to-end synthetic ambulance scenario with mixed acoustic conditions
        turns = [
            ("quiet", "Start a new encounter."),
            ("wind_air", "Patient has severe chest pain and shortness of breath."),
            ("quiet", "Confirm that entry."),
            ("diesel_cabin", "Epinephrine one milligram pushed intravenously."),
            ("quiet", "Correct the entry."),
            ("quiet", "The dose was two milligrams."),
            ("quiet", "Confirm that entry."),
            ("siren_wail", "Tourniquet applied to left leg."),
            ("quiet", "Confirm that entry."),
            ("diesel_cabin", "Blood pressure is ninety over sixty millimeters of mercury."),
            ("quiet", "Confirm that entry."),
            ("quiet", "Close encounter."),
            ("quiet", "Confirm close."),
        ]
        trace = []
        for env_kind, phrase in turns:
            clip = np.concatenate((np.zeros(RATE // 3, dtype=np.int16), piper.sample(phrase), np.zeros(RATE, dtype=np.int16)))
            if env_kind == "wind_air":
                clip = mix_at_snr(clip, wind_air_blast(len(clip), rng), snr_db=10.0)
            elif env_kind == "diesel_cabin":
                clip = mix_at_snr(clip, diesel_cabin_noise(len(clip), rng), snr_db=10.0)
            elif env_kind == "siren_wail":
                clip = mix_at_snr(clip, siren_wail(len(clip), rng), snr_db=10.0)

            proc.reset()
            seg = fresh_seg()
            utterances = _stream_through_segmenter(clip, proc, seg)
            assert len(utterances) == 1, f"Failed VAD segmentation for ({env_kind}): {phrase}"
            reply, evidence = service.route(utterances[0], "synthetic_audio")
            trace.append((env_kind, phrase, evidence.get("text"), reply.text))
            service.encounters.mark_readback_delivered(reply.review_target)

        closed = service.encounters.current()
        assert closed is not None and closed["status"] == "closed", f"Encounter not closed: {trace}"
        confirmed = [e for e in closed["events"] if e["verification"] == "confirmed"]
        labels = {e["label"].casefold() for e in confirmed}
        assert any("epinephrine" in lbl for lbl in labels)
        assert any("tourniquet" in lbl for lbl in labels)
        assert any("blood pressure" in lbl for lbl in labels)
        epi_confirmed = next(e for e in confirmed if e["label"].casefold() == "epinephrine")
        assert epi_confirmed["fields"]["dose"] == "2" and epi_confirmed["normalized_route"] == "intravenous"

        export = service.export(closed["id"])
        audit = service.store.audit(closed["id"])
        assert verify_export(export.folder, audit[-1]["details"]["sha256"])
        bundle = json.loads((export.folder / "fhir-lite.json").read_bytes())
        validate_fhir_lite(bundle)
        assert (export.folder / "handover.pdf").is_file()
    finally:
        service.close()
        import gc
        del proc, service
        gc.collect()


def test_confirm_previous_and_confirm_all_single_turn(ems):
    mic = {"source": "microphone", "captured_at": "2099-01-01T00:00:00+00:00"}
    ems.handle("Patient has severe chest pain and shortness of breath.")
    ems.handle("At 14:10, a splint was applied to the right wrist.")

    # "Confirm previous entry" confirms ONLY the latest pending entry (Splint application)
    single = ems.handle("Confirm the previous entry.", mic)
    assert "Entry confirmed." in single.text
    statuses = {e["label"]: e["verification"] for e in ems.active()["events"]}
    assert statuses["Splint application"] == "confirmed"
    assert statuses["chest pain"] == "pending"
    assert statuses["shortness of breath"] == "pending"

    # Unresolved medication stays held back while all resolved pending entries confirm together in one shot
    ems.handle("Aspirin was given orally.")
    ems.handle("Blood pressure is 110 over 70 mmHg.")
    batch = ems.handle("Confirm all.", mic)
    assert "Confirmed 3 entries." in batch.text
    assert "1 entry still needs review." in batch.text
    final_statuses = {e["label"]: e["verification"] for e in ems.active()["events"]}
    assert final_statuses["chest pain"] == "confirmed"
    assert final_statuses["shortness of breath"] == "confirmed"
    assert final_statuses["Blood Pressure"] == "confirmed"
    assert final_statuses["Aspirin"] == "pending"


def test_skip_compound_utterances_bargein_confirm_and_ui_buttons(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from queue import Queue
    from threading import Event, Lock
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    import app.worker as worker_mod
    from app.audio.capture import Capture
    from app.ui import Window
    from app.worker import Worker

    enc = Encounters(Store(tmp_path), lambda _: [])
    enc.start()

    # 1. Compound utterances ("No known allergies. Confirm all.", "Confirm the entry. Patient age is 44 years.")
    enc.handle("Patient id EMS-104.")
    rep = enc.handle("Confirm the entry. Patient age is 44 years.")
    assert "name" not in enc.active()["patient"]
    assert enc.active()["events"][-1]["fields"]["age"] == "44"
    assert "confirm" not in [e["label"].casefold() for e in enc.active()["events"]]
    rep2 = enc.handle("No known allergies. Confirm all.")
    assert "Confirmed" in rep2.text
    assert enc.active()["patient"]["age"] == "44"
    assert enc.active()["patient"]["provisional_identifier"] == "EMS-104"

    # 2. "Skip" works cleanly even when multiple pending entries exist with focus=None
    enc.handle("Patient has severe chest pain and shortness of breath.")
    enc.handle("Patient has dizziness.")
    skip_reply = enc.handle("Skip.")
    assert "Entry deferred." in skip_reply.text
    dizz = next(e for e in enc.active()["events"] if e["label"] == "dizziness")
    assert dizz["verification"] == "deferred"

    # 3. Barge-in interrupting readback of "dizziness" with "Confirm" marks readback delivered & confirms it
    read_reply = enc.handle("Read back pending entries.")
    worker = Worker(Settings(tmp_path, tmp_path, barge_in=True), listen=True)
    worker.current = enc.active()
    detector = SimpleNamespace(frame_size=512, reset=lambda: None, score=lambda samples: 0.9 if samples.any() else 0.0)
    worker.segmenter = Segmenter(detector, silence_seconds=0.32, onset_frames=2, min_voiced_frames=2)

    capture = Capture.__new__(Capture)
    capture.frames = Queue(maxsize=16)
    capture.enabled = Event()
    capture.enabled.set()
    capture.gate = Lock()
    capture.lost = False
    capture.clear = lambda: None
    monkeypatch.setattr(worker_mod, "is_headphone_output", lambda _d: True)
    worker.capture = capture
    worker.pending_voice = read_reply.text
    worker.pending_review = read_reply.review_target

    def fake_play_interrupted(text, cancel, *, device=None, on_level=None, on_tick=None):
        for _ in range(3):
            capture._receive(np.full(CHUNK, 900, dtype=np.int16).tobytes(), CHUNK, None,
                             SimpleNamespace(input_overflow=False))
            if on_tick:
                on_tick()
            if cancel.is_set():
                return SimpleNamespace(output_tick=1.0, completed=False)
        return SimpleNamespace(output_tick=1.0, completed=True)

    worker.service = SimpleNamespace(
        encounters=enc, vad=detector, wake=SimpleNamespace(reset=lambda: None),
        piper=SimpleNamespace(play_interruptible=fake_play_interrupted),
    )
    worker.play_when_idle()
    assert worker.playback_cancel.is_set()
    confirm_reply = enc.handle("Confirm.", {"source": "microphone", "captured_at": "2099-01-01T00:00:00+00:00"})
    assert "Entry confirmed." in confirm_reply.text

    # 4. All Overview & Clinical Timeline UI buttons respond cleanly even without manual row selection
    app = QApplication.instance() or QApplication([])
    assert app
    win = Window(Settings(tmp_path, tmp_path), listen=True, start_worker=False)
    try:
        win.worker = Worker(Settings(tmp_path, tmp_path), listen=True)
        win.worker.service = SimpleNamespace(
            encounters=enc, store=enc.store, vad=detector,
            wake=SimpleNamespace(reset=lambda: None),
            export=lambda *_a: SimpleNamespace(folder=tmp_path, status="REVIEWED", report_id="r1", encounter_id=enc.active_id),
            report_path=lambda *_a: None,
        )
        win.worker.segmenter = Segmenter(detector, silence_seconds=0.32)
        win.worker.standby_segmenter = Segmenter(detector, silence_seconds=0.32)
        win.worker.response.connect(win._handle_worker_response)
        win.worker.snapshot.connect(win.update_snapshot)
        win.ready({"execution_mode": "both", "whisper": "cuda / int8_float16",
                   "clinical": "4 local models / CPU", "audio": "CPU", "fallback": None, "note": ""})
        win.worker.publish()
        app.processEvents()

        # Overview Confirm all button confirms remaining chest pain + shortness of breath
        assert win.overview_confirm_all_btn.isEnabled()
        win.overview_confirm_all_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert all(e["verification"] == "confirmed" for e in enc.active()["events"])

        # Add a pending item and click Timeline Skip WITHOUT selecting any row in the list
        enc.handle("Patient reports nausea.")
        win.worker.publish()
        app.processEvents()
        win.timeline.setCurrentRow(-1)
        assert win.timeline_defer_btn.isEnabled()
        win.timeline_defer_btn.click()
        win.worker.check_command()
        app.processEvents()
        nausea = next(e for e in enc.active()["events"] if e["label"] == "nausea")
        assert nausea["verification"] == "deferred"

        # Pause -> Resume -> Close encounter -> Confirm close -> Start new encounter via UI buttons
        win.pause_encounter_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert enc.active()["status"] == "paused"
        win.pause_encounter_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert enc.active()["status"] == "active"
        win.close_encounter_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert enc.active()["close_requested"]
        win.close_encounter_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert enc.current()["status"] == "closed"
        assert win.start_encounter_btn.isEnabled()
        win.start_encounter_btn.click()
        win.worker.check_command()
        app.processEvents()
        assert enc.active() is not None and enc.active()["status"] == "active"
    finally:
        win.close()



def test_ems_phonetic_asr_normalizer_and_non_range_safety(ems):
    from app.audio.capture import Utterance
    from app.clinical.language import normalize_ems_transcript

    # Real session ASR slips
    assert normalize_ems_transcript("Trunk kit apply to left leg") == "tourniquet apply to left leg"
    assert normalize_ems_transcript("Midazolam 5 mg pushed via the I.O. Lane.") == "Midazolam 5 mg pushed via the I.O. line."
    assert normalize_ems_transcript("Heart rate is 1 or 2 beats per minute") == "Heart rate is 102 beats per minute"
    assert normalize_ems_transcript("Read Back Pendering Entries") == "Read Back pending Entries"
    assert normalize_ems_transcript("1210, A splint was applied to the right wrist") == "At 12:10, A splint was applied to the right wrist"

    # Must NOT alter genuine ambiguous ranges
    assert normalize_ems_transcript("Glucose is 5 or 15 mmol/L.") == "Glucose is 5 or 15 mmol/L."

    # Verify normalized utterances extract clean structured EMS events
    tq = ems.handle(normalize_ems_transcript("Trunk kit apply to left leg."))
    assert tq.review_target is not None
    assert ems.active()["events"][-1]["kind"] == "procedure"
    assert ems.active()["events"][-1]["fields"]["laterality"] == "left"

    hr = ems.handle(normalize_ems_transcript("Heart rate is 1 or 2 beats per minute."))
    assert ems.active()["events"][-1]["fields"]["value"] == "102"
    assert ems.active()["events"][-1]["unresolved"] == []


def test_hands_free_bystander_filter_and_preferences(tmp_path):
    from types import SimpleNamespace

    from app.audio.capture import Utterance
    from app.settings import load_preferences, save_preferences
    from app.worker import Worker

    save_preferences(
        tmp_path,
        execution_mode="cpu",
        continuous_conversation=False,
        barge_in=False,
        bystander_filter=True,
        microphone_name="Headset (Test)",
        speaker_name="Speaker (Test)",
        theme="Light",
        reduced_motion=True,
    )
    loaded = load_preferences(tmp_path)
    assert loaded["execution_mode"] == "cpu"
    assert loaded["bystander_filter"] is True
    assert loaded["microphone_name"] == "Headset (Test)"
    assert loaded["theme"] == "Light"

    enc = Encounters(Store(tmp_path), lambda _: [])
    enc.start()
    settings = Settings(tmp_path, tmp_path, bystander_filter=True)
    worker = Worker(settings, listen=True)
    worker.segmenter = SimpleNamespace(reset=lambda: None, started=False)
    worker.standby_segmenter = SimpleNamespace(reset=lambda: None)
    worker.responder_rms = 1800.0
    quiet_pcm = np.full(RATE, 120, dtype=np.int16)  # ~120 RMS (< 28% of responder 1800 RMS)

    # Bystander fragment ("The Doors.") should be suppressed cleanly without mutating the encounter
    worker.service = SimpleNamespace(
        encounters=enc,
        wake=SimpleNamespace(reset=lambda: None),
        whisper=SimpleNamespace(
            transcribe=lambda _pcm: SimpleNamespace(
                text="The Doors.",
                segments=({"text": "The Doors.", "avg_logprob": -0.75},),
                elapsed_ms=20,
                device="cpu / int8",
            )
        ),
        route=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Bystander speech should not reach route()")),
    )
    worker.process(Utterance(quiet_pcm, utc_now(), speech_end_tick=0.0))
    assert enc.active()["events"] == []

    # Even if spoken quietly, a clinical command ("Confirm.") must NOT be suppressed
    routed = []
    worker.service = SimpleNamespace(
        encounters=enc,
        wake=SimpleNamespace(reset=lambda: None),
        whisper=SimpleNamespace(
            transcribe=lambda _pcm: SimpleNamespace(
                text="Confirm.",
                segments=({"text": "Confirm.", "avg_logprob": -0.2},),
                elapsed_ms=15,
                device="cpu / int8",
            )
        ),
        route=lambda utt, source="microphone", pre_transcribed=None: (
            routed.append(pre_transcribed[1]) or (enc.handle("Confirm."), {"text": "Confirm."})
        ),
    )
    worker.process(Utterance(quiet_pcm, utc_now(), speech_end_tick=0.0))
    assert routed == ["Confirm."]


def test_webrtc_reference_aec_accepts_far_end():
    proc = MicrophoneProcessing()
    t = np.linspace(0.0, 0.08, CHUNK, endpoint=False)
    far = (np.sin(2.0 * np.pi * 440.0 * t) * 5000.0).astype(np.int16)
    near = (far * 0.6 + np.sin(2.0 * np.pi * 220.0 * t) * 2000.0).astype(np.int16)
    out = proc.process(Frame(near, utc_now()), far=far)
    assert out.pcm.shape == (CHUNK,)
    assert out.pcm.dtype == np.int16


def test_relay_security_headers_tls_pairing_and_rate_limit(tmp_path):
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from app.transfer_relay import RelayServer, RelayStore

    store = RelayStore(tmp_path / "relay.sqlite3", bytes.fromhex("11" * 32))
    sender = "s" * 32
    hospitals = {"demo-fhir": "f" * 32, "demo-pdf": "p" * 32}

    with pytest.raises(ValueError, match="tls_cert"):
        RelayServer(0, store, sender, hospitals, tls_cert=tmp_path / "cert.pem")

    with RelayServer(0, store, sender, hospitals) as server:
        from threading import Thread

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with urlopen(url + "/") as resp:
                assert resp.headers.get("X-Frame-Options") == "DENY"
                assert "frame-ancestors 'none'" in (resp.headers.get("Content-Security-Policy") or "")

            for expected in ([401] * 10 + [429]):
                req = Request(url + "/api/session", headers={"Authorization": "Bearer wrong-token"})
                with pytest.raises(HTTPError) as exc:
                    urlopen(req)
                assert exc.value.code == expected
        finally:
            server.shutdown()
            thread.join(timeout=2.0)


def test_correct_entry_intents_med_swap_and_noise_fragment_rejection(tmp_path):
    from types import SimpleNamespace
    from app.audio.capture import Utterance
    from app.clinical.language import normalize_ems_transcript
    from app.encounters import parse_intent
    from app.worker import Worker

    mic = {"source": "microphone", "captured_at": "2099-01-01T00:00:00+00:00"}

    # 1. ASR phonetic normalizer fixes common "correct the entry" slips
    for raw in ("collect the entry", "connect that entry", "corrupt the entry", "correct the N3", "correct the empty"):
        assert parse_intent(normalize_ems_transcript(raw)) == "correct_focus"

    # 2. Natural spoken variants map to correction intents instead of charting verbatim text
    for phrase in (
        "Correct that entry.",
        "Correct the previous entry.",
        "No, correct the entry.",
        "Actually, correct that entry.",
        "Change the last entry.",
        "Fix previous entry.",
    ):
        assert parse_intent(phrase) == "correct_focus"

    enc = Encounters(Store(tmp_path), lambda _: [])
    enc.start()

    # 3. Clipped 1-2 word noise blips like "met." MUST NOT create bogus "met. Reported." entries
    for blip in ("met.", "and from.", "inform.", "fun.", "the."):
        rep = enc.handle(blip, mic)
        assert "No clear clinical detail captured" in rep.text
    assert enc.active()["events"] == []

    # 4. Compound utterance + natural drug name replacement ("Epinephrine" -> "Atropine")
    enc.handle("Epinephrine 1 mg pushed intravenously. Correct the entry.", mic)
    assert enc.active()["correction_target"] is not None
    swapped = enc.handle("Atropine 1 mg pushed intravenously.", mic)
    assert "Correction captured." in swapped.text
    assert enc.active()["events"][-1]["label"].casefold() == "atropine"
    assert enc.active()["events"][-1]["fields"]["dose"] == "1"

    # 5. Inline correction prefixed with wake word
    enc.handle("Hey SecVerse, correct the entry, Dolo 650 mg orally.", mic)
    latest = enc.active()["events"][-1]
    assert latest["kind"] == "medication"
    assert "dolo" in latest["text"].casefold()
    assert latest["fields"]["dose"] == "650"

    # 6. Worker live microphone bystander filter suppresses bare "met." noise blip
    w = Worker(Settings(tmp_path, tmp_path, bystander_filter=True), listen=True)
    routed = []
    w.service = SimpleNamespace(
        whisper=SimpleNamespace(
            transcribe=lambda _pcm: SimpleNamespace(text="met.", segments=({"avg_logprob": -0.2},))
        ),
        route=lambda *a, **k: routed.append((a, k)) or (None, {"text": "met."}),
        encounters=enc,
    )
    utt = Utterance(np.full(RATE // 2, 500, dtype=np.int16), "2099-01-01T00:00:01+00:00", 1.0, False)
    w.process(utt, "microphone")
    assert routed == []


def test_user_specified_voice_workflow_prompts_vitals_and_handover(tmp_path):
    from app.clinical.language import normalize_ems_transcript

    store = Store(tmp_path)
    enc = Encounters(store, lambda _: [])

    # 1. Start a patient record; repeating while open reads back prompt to finish first
    assert "New synthetic" in enc.handle("Start a patient record.").text
    again = enc.handle("Start a new encounter.")
    assert "already open" in again.text.casefold()
    assert "finish encounter" in again.text.casefold()

    # 2. Recording a resolved entry uses crisp "ask_confirm" prompt and confirms with single "Confirm"
    proc_reply = enc.handle("Tourniquet applied to left leg.")
    assert proc_reply.operation == "ask_confirm"
    assert proc_reply.text.endswith("Confirm or not?")
    assert "Entry confirmed." in enc.handle("Confirm").text

    # 3. Saying "chek vitas" or "connect vitals" automatically connects the vitals simulator
    assert enc.active()["simulator_connected"] is False
    v_reply = enc.handle(normalize_ems_transcript("chek vitas"))
    assert v_reply.operation == "connect"
    assert enc.active()["simulator_connected"] is True

    # 4. Multiple pending entries (medications/dosage/procedures) confirmed at once via "Confirm all"
    enc.handle("Epinephrine 1 mg pushed intravenously.")
    enc.handle("Patient reports severe chest pain.")
    batch = enc.handle("Confirm all")
    assert "Confirmed 2 entries." in batch.text

    # 5. Finish encounter -> readback question -> Confirm close -> generated handover reflects confirmed entries
    close_prompt = enc.handle("Finish encounter.")
    assert "confirm close" in close_prompt.text.casefold()
    closed_reply = enc.handle("Confirm close.")
    assert closed_reply.operation == "closed"

    export = generate(store, enc.last_id, tmp_path / "exports")
    assert (export.folder / "handover.pdf").is_file()
    fhir = json.loads((export.folder / "fhir-lite.json").read_text(encoding="utf-8"))
    med_texts = json.dumps(fhir).casefold()
    assert "epinephrine" in med_texts
    assert "tourniquet" in med_texts
