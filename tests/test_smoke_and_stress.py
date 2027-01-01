from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from time import perf_counter

import numpy as np
import psutil
import pytest

from app.audio.capture import Frame, Segmenter, Utterance
from app.audio.models import RATE, uses_native_wake_model
from app.clinical.models import ClinicalModels
from app.diagnostics import asset_integrity
from app.dispatch import DispatchCenter
from app.exchange import ExchangeService, HandoverRelay
from app.reporting import fhir_document, generate, validate_fhir_document, verify_export
from app.settings import Settings
from app.storage import Store
from app.voice import VoiceService
from scripts.benchmark_suite import _mix_siren_noise


def _stream_audio(pcm: np.ndarray, seg: Segmenter, chunk: int = 1280) -> list[Utterance]:
    out: list[Utterance] = []
    padded = np.concatenate([pcm, np.zeros(RATE * 2, dtype=np.int16)])
    for i in range(0, len(padded) - chunk + 1, chunk):
        utt = seg.feed(Frame(padded[i:i + chunk], f"2027-01-01T10:00:{(i // RATE) % 60:02d}+00:00",
                             received_tick=float(i) / RATE))
        if utt is not None:
            out.append(utt)
    return out


def test_smoke_full_boot_audio_to_export_and_shutdown(tmp_path):
    """Smoke test: asset integrity, full VoiceService boot, real audio turn, report generation, and clean close."""
    settings = replace(Settings.local(), data=tmp_path, execution_mode="both", asr_device="auto")
    integrity = asset_integrity(settings)
    assert integrity["verified_weights_and_graphs"] == 10

    t0 = perf_counter()
    service = VoiceService(settings, defer_clinical=False)
    boot_s = perf_counter() - t0
    try:
        assert boot_s < 25.0
        assert service.wait_clinical(0).startswith("4 local models")
        service.encounters.start({"source": "microphone", "captured_at": "2027-01-01T10:00:00+00:00"})

        pcm = service.piper.sample("Epinephrine one milligram pushed intravenously.")
        utt = Utterance(np.concatenate([np.zeros(RATE // 4, dtype=np.int16), pcm, np.zeros(RATE // 4, dtype=np.int16)]),
                        captured_at="2027-01-01T10:00:05+00:00", speech_end_tick=perf_counter() - 0.1)
        reply, metrics = service.route(utt, source="microphone")
        assert "epinephrine" in reply.text.casefold()
        assert metrics["route_ms"] < 5000

        service.encounters.mark_readback_delivered(reply.review_target, delivered_at="2027-01-01T10:00:06+00:00")
        service.encounters.handle("Confirm", {"source": "microphone", "captured_at": "2027-01-01T10:00:07+00:00"})
        exp = service.export()
        assert verify_export(exp.folder, __import__("json").loads((exp.folder / "manifest.json").read_text())["sha256"])
        assert (exp.folder / "handover.pdf").is_file()
        assert (exp.folder / "supplement.pdf").is_file()
    finally:
        service.close()


def test_stress_100_utterance_encounter_soak_and_mega_export(tmp_path):
    """Stress/soak test: 100 clinical utterances into 1 encrypted encounter + large PDF/FHIR export + bounded RSS."""
    settings = replace(Settings.local(), data=tmp_path)
    models = ClinicalModels(settings)
    store = Store(tmp_path / "data")
    proc = psutil.Process()
    rss_start_mb = proc.memory_info().rss / (1024 ** 2)

    from app.encounters import Encounters
    enc = Encounters(store, models.extract)
    enc.start({"source": "microphone", "captured_at": "2027-01-01T10:00:00+00:00"})

    phrases = [
        "Patient reports severe left shoulder pain.",
        "Epinephrine 1 mg pushed intravenously.",
        "Dolo 650 tablet given orally.",
        "Blood pressure is 110 over 70 mmHg.",
        "SpO2 is 92 percent.",
        "Tourniquet applied to left leg.",
        "Heart rate is 118 beats per minute.",
        "Atropine 0.6 mg pushed intravenously.",
        "There is no chest pain.",
        "Allergic to penicillin causing hives.",
    ]
    lat_ms: list[float] = []
    for i in range(100):
        phrase = phrases[i % len(phrases)]
        ts = f"2027-01-01T10:{1 + i // 60:02d}:{i % 60:02d}+00:00"
        t0 = perf_counter()
        enc.handle(phrase, {"source": "microphone", "captured_at": ts})
        lat_ms.append((perf_counter() - t0) * 1000.0)

    enc.handle("Confirm all pending entries", {"source": "microphone", "captured_at": "2027-01-01T10:05:00+00:00"})
    t_close = perf_counter()
    close_reply = enc.handle("Close encounter", {"source": "microphone", "captured_at": "2027-01-01T10:05:10+00:00"})
    enc.mark_readback_delivered(close_reply.review_target, delivered_at="2027-01-01T10:05:11+00:00")
    enc.handle("Confirm close", {"source": "microphone", "captured_at": "2027-01-01T10:05:12+00:00"})

    exp = generate(store, enc.last_id, tmp_path / "exports")
    export_ms = (perf_counter() - t_close) * 1000.0
    record = store.get(enc.last_id)
    bundle = fhir_document(record, exp.report_id, record["closed_at"])
    validate_fhir_document(bundle)
    rss_end_mb = proc.memory_info().rss / (1024 ** 2)

    lat_sorted = sorted(lat_ms)
    p95_ms = lat_sorted[94]
    assert len(record["events"]) >= 100
    assert sum(lat_ms) / len(lat_ms) < 250.0
    assert p95_ms < 400.0
    assert export_ms < 3000.0
    assert (rss_end_mb - rss_start_mb) < 550.0


def test_stress_dispatch_and_multi_hospital_relay_burst(tmp_path):
    """Concurrency/stress test: 25 CAD calls + multi-hospital encrypted relay versioning & acknowledgements."""
    center = DispatchCenter.demo()
    for _ in range(21):
        center.add_incoming_call()
    assert len(center.calls) >= 25
    assigned = 0
    for call in center.calls[:5]:
        if center.dispatch_nearest(call.call_id):
            assigned += 1
    assert assigned >= 3
    for _ in range(15):
        center.step()
    assert center.tick_count == 15

    store = Store(tmp_path / "data")
    from app.encounters import Encounters
    enc = Encounters(store, lambda _t: [])
    enc.start()
    enc.handle("Epinephrine 1 mg pushed intravenously.")
    enc.handle("Confirm all entries")
    enc.handle("Close encounter")
    enc.handle("Confirm close")
    eid = enc.last_id

    relay = HandoverRelay()
    svc = ExchangeService(store, tmp_path / "outbox", relay=relay)
    receipts = []
    for hosp_id in ("HOSP-EHOSP", "HOSP-ESUSH", "HOSP-PDF"):
        q = svc.queue_handover(eid, hosp_id)
        svc.request_hospital_pull(q["package_id"])
        svc.approve_simulated_consent(q["package_id"])
        ack, _ = svc.hospital_retrieve_and_ack(q["package_id"])
        receipts.append(ack["hospital_chart_ref"])
    assert len(set(receipts)) == 3


def test_synthetic_audio_edge_cases_end_to_end(tmp_path):
    """Edge-case audio pipeline test: speed, quiet/clipped mic, 6dB siren, disturbances, wake command, and truncation."""
    settings = replace(Settings.local(), data=tmp_path, execution_mode="both", asr_device="auto")
    service = VoiceService(settings, defer_clinical=False)
    try:
        assert uses_native_wake_model(settings)
        seg = Segmenter(
            service.vad, settings.silence_seconds,
            onset_frames=2, start_threshold=0.55, sustain_threshold=0.40,
            min_voiced_frames=4, min_rms=45.0, adaptive_snr=1.25,
            max_seconds=25.0, spectral_guard=True,
        )

        # 1) End-to-end wake-prefixed encounter creation via real audio
        wake_pcm = service.piper.sample("Hey SecVerse, open a fresh patient chart.")
        reply_start, _ = service.route(Utterance(wake_pcm, "2027-01-01T11:00:00+00:00"), "synthetic_audio")
        assert service.encounters.active() is not None, reply_start.text

        # 2) Extreme speaking speeds (fast 1.28x paramedic vs slow 0.82x rural cadence)
        def stretch(arr: np.ndarray, speed: float) -> np.ndarray:
            n = max(1, int(round(len(arr) / speed)))
            xo = np.linspace(0, 1, len(arr), endpoint=False)
            xn = np.linspace(0, 1, n, endpoint=False)
            return np.interp(xn, xo, arr.astype(np.float32)).astype(np.int16)

        fast_pcm = stretch(service.piper.sample("Tourniquet applied to left leg."), 1.28)
        slow_pcm = stretch(service.piper.sample("Blood pressure is 90 over 60 millimeters of mercury."), 0.82)
        for pcm in (fast_pcm, slow_pcm):
            padded = np.concatenate([np.zeros(RATE // 3, dtype=np.int16), pcm, np.zeros(RATE // 3, dtype=np.int16)])
            service.route(Utterance(padded, "2027-01-01T11:00:10+00:00"), "synthetic_audio")

        # 3) Hot clipped & low-gain whisper speech
        base_dolo = service.piper.sample("Dolo 650 tablet given orally.")
        clipped = np.clip(base_dolo.astype(np.float32) * 3.0, -32767, 32767).astype(np.int16)
        quiet = (base_dolo.astype(np.float32) * 0.12).astype(np.int16)
        service.route(Utterance(clipped, "2027-01-01T11:00:20+00:00"), "synthetic_audio")
        service.route(Utterance(quiet, "2027-01-01T11:00:25+00:00"), "synthetic_audio")

        # 4) Harsh 6dB ambulance siren + diesel rumble through full Segmenter -> Whisper -> ClinicalModels
        siren_speech = _mix_siren_noise(
            np.concatenate([np.zeros(RATE // 2, dtype=np.int16),
                            service.piper.sample("Atropine 0.6 mg pushed intravenously."),
                            np.zeros(RATE // 2, dtype=np.int16)]),
            snr_db=6.0,
        )
        seg.reset()
        cap = _stream_audio(siren_speech, seg)
        assert cap, "Segmenter failed to capture speech over 6dB siren noise"
        for utt in cap:
            service.route(utt, "synthetic_audio")

        # 5) Pure silence & tonal siren sweep MUST emit 0 clinical entries
        before_count = len(service.encounters.active()["events"])
        t_axis = np.arange(RATE * 2, dtype=np.float32) / RATE
        pure_siren = (np.sin(2.0 * np.pi * (820.0 + 260.0 * np.sin(2.0 * np.pi * 1.4 * t_axis)) * t_axis) * 9000).astype(np.int16)
        for noise_pcm in (np.zeros(RATE * 2, dtype=np.int16), pure_siren):
            seg.reset()
            for utt in _stream_audio(noise_pcm, seg):
                service.route(utt, "synthetic_audio")
        assert len(service.encounters.active()["events"]) == before_count

        # 6) Truncation limit fails closed cleanly
        with pytest.raises(ValueError, match="exceeded the capture limit"):
            service.route(Utterance(np.zeros(RATE, dtype=np.int16), "2027-01-01T11:01:00+00:00", truncated=True))

        # Check all clinical items charted cleanly into the encounter
        events = service.encounters.active()["events"]
        labels = {e["label"].casefold() for e in events}
        assert "tourniquet application" in labels
        assert "blood pressure" in labels
        assert any(lbl in labels for lbl in ("acetaminophen", "dolo"))
        assert "atropine" in labels
    finally:
        service.close()
