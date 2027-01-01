"""Indian EMS vocabulary, Indian-English phrasing, accent diversity, and worst-case acoustic stress tests."""
from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pytest

from app.audio.capture import CHUNK, Frame, Segmenter
from app.audio.models import RATE, uses_native_wake_model
from app.audio.processing import MicrophoneProcessing
from app.clinical.events import extract_events
from app.clinical.language import normalize_ems_transcript
from app.encounters import Encounters, parse_intent
from app.reporting import validate_fhir_lite, verify_export
from app.settings import Settings
from app.storage import Store, utc_now
from app.voice import VoiceService
from scripts.ambulance_noise import (
    diesel_cabin_noise,
    indian_accent_transform,
    indian_traffic_horn_noise,
    mix_at_snr,
    monsoon_rain_wind_noise,
    siren_wail,
)


@pytest.fixture
def ems(tmp_path):
    enc = Encounters(Store(tmp_path), lambda _: [])
    enc.start()
    return enc


def _stream(pcm: np.ndarray, proc: MicrophoneProcessing, seg: Segmenter) -> list:
    out = []
    for i in range(0, len(pcm) - CHUNK + 1, CHUNK):
        frame = proc.process(Frame(pcm[i:i + CHUNK], utc_now()))
        utt = seg.feed(frame)
        if utt is not None:
            out.append(utt)
    return out


def test_indian_ems_medications_vitals_procedures_and_slips(ems):
    # 1. Indian generic & brand medication aliases + "via Venflon" / "nebulisation" routes
    med_cases = [
        ("Adrenaline 1 mg pushed IV.", "epinephrine", "intravenous", "1"),
        ("Noradrenaline 4 mg infused via Venflon.", "norepinephrine", "intravenous", "4"),
        ("Lignocaine 20 mg pushed intravenously.", "lidocaine", "intravenous", "20"),
        ("Paracetamol 500 mg given orally.", "acetaminophen", "oral", "500"),
        (normalize_ems_transcript("Dolo 650 given orally."), "acetaminophen", "oral", "650"),
        (normalize_ems_transcript("Paracetamol, 500 mg given only."), "acetaminophen", "oral", "500"),
        ("Emeset 4 mg pushed IV.", "ondansetron", "intravenous", "4"),
        ("Asthalin 2.5 mg given by nebulisation.", "albuterol", "inhalation", "2.5"),
        ("Sorbitrate 5 mg given sublingually.", "isosorbide dinitrate", "sublingual", "5"),
        ("Lasix 40 mg pushed IV.", "furosemide", "intravenous", "40"),
    ]
    for phrase, expected_concept, expected_route, expected_dose in med_cases:
        events = extract_events(phrase, [])
        assert len(events) == 1, f"Unexpected event count for {phrase!r}: {events}"
        ev = events[0]
        assert ev["kind"] == "medication"
        assert ev["medication_identity"]["candidate"] == expected_concept
        assert ev["normalized_route"] == expected_route
        assert ev["fields"]["dose"] == expected_dose
        assert ev["unresolved"] == [], f"Unexpected unresolved fields for {phrase!r}: {ev}"

    # 2. Indian English vitals ("120 by 80", "94 percentage", "GRBS", "one not two", "centigrade")
    bp_by, = extract_events("BP is 120 by 80 mmHg.", [])
    assert bp_by["kind"] == "vital" and bp_by["fields"] == {
        "value": "120/80", "systolic": "120", "diastolic": "80", "unit": "mmHg"
    }

    bp_words, = extract_events("Blood pressure is one twenty by eighty mmHg.", [])
    assert bp_words["fields"]["value"] == "120/80"

    spo2_pct, = extract_events(normalize_ems_transcript("S P O 2 is 94 percentage."), [])
    assert spo2_pct["fields"] == {"value": "94", "unit": "percent"}

    grbs, = extract_events(normalize_ems_transcript("G R B S is 186 mg per dL."), [])
    assert grbs["label"] == "Blood Glucose"
    assert grbs["fields"] == {"value": "186", "unit": "mg/dL"}

    hr_slip = normalize_ems_transcript("Heart rate is one not two beats per minute.")
    assert hr_slip == "Heart rate is 102 beats per minute."
    hr_ev, = extract_events(hr_slip, [])
    assert hr_ev["fields"] == {"value": "102", "unit": "beats per minute"}

    # Ensure negation "Heart rate is not recorded" is NEVER broken by "102" rule
    assert normalize_ems_transcript("Heart rate is not recorded") == "Heart rate is not recorded"

    temp_c, = extract_events("Temperature is 38.5 degrees centigrade.", [])
    assert temp_c["fields"] == {"value": "38.5", "unit": "Celsius"}

    # 3. Indian English procedure phrasing ("put", "done", "Venflon", "c-collar") + negation safety
    venflon, = extract_events("Venflon put in left forearm.", [])
    assert venflon["label"] == "IV cannulation" and venflon["assertion"] == "completed"
    assert venflon["fields"].get("laterality") == "left" and venflon["fields"].get("site") == "forearm"

    ecg, = extract_events("12-lead ECG done.", [])
    assert ecg["label"] == "ECG monitoring" and ecg["assertion"] == "completed"

    not_done, = extract_events("12-lead ECG was not done.", [])
    assert not_done["label"] == "ECG monitoring" and not_done["assertion"] == "not_completed"

    # 4. Indian English polite command forms
    assert parse_intent("Confirm all please") == "confirm_all"
    assert parse_intent("Do confirm please") == "confirm"
    assert parse_intent("Skip it please") == "defer"
    assert parse_intent("Close the patient chart please") == "close"


def test_dolo_unknown_medications_emergency_allergies_and_rural_butler_english():
    from app.encounters import describe

    # 1. "Dolo" misheard as "dollar" + display preserves brand + ingredient
    fixed_dollar = normalize_ems_transcript("dollar 500 mg given orally.")
    assert fixed_dollar == "Dolo 500 mg given orally."
    ev_dollar, = extract_events(fixed_dollar, [])
    assert ev_dollar["medication_identity"]["original"].casefold() == "dolo"
    assert ev_dollar["medication_identity"]["candidate"] == "acetaminophen"
    assert "Dolo (acetaminophen), 500 mg" in describe(ev_dollar)

    dolo_words = normalize_ems_transcript("Dolo six fifty tablet given.")
    ev_words, = extract_events(dolo_words, [])
    assert ev_words["fields"]["dose"] == "650"

    for phrase, concept in (
        ("Crocin 500 mg given orally.", "acetaminophen"),
        ("Combiflam 400 mg given by mouth.", "ibuprofen"),
        ("Augmentin 625 mg given orally.", "amoxicillin"),
        ("Monocef 1 g pushed IV.", "ceftriaxone"),
        ("Azithral 500 mg given by mouth.", "azithromycin"),
    ):
        ev, = extract_events(phrase, [])
        assert ev["kind"] == "medication"
        assert ev["medication_identity"]["candidate"] == concept

    # 2. Unknown medications in all word orders stay cleanly structured with "medication identity" flagged
    for unknown_phrase, expected_name in (
        ("Gave 500 mg of Zynol orally.", "Zynol"),
        ("Gave Zynol 500 mg orally.", "Zynol"),
        ("Xylorid 20 mg IV given.", "Xylorid"),
        ("Injection Panex given IV.", "Panex"),
    ):
        u_ev, = extract_events(unknown_phrase, [])
        assert u_ev["kind"] == "medication", f"Failed unknown med for {unknown_phrase!r}: {u_ev}"
        assert u_ev["label"] == expected_name
        assert u_ev["medication_identity"]["candidate"] is None
        assert "medication identity" in u_ev["unresolved"]

    # 3. Emergency allergies & Butler English negations
    allergy_pen, = extract_events("Patient is allergic to penicillin causing anaphylaxis.", [])
    assert allergy_pen["fields"]["category"] == "allergies"
    assert allergy_pen["fields"]["allergen"].lower() == "penicillin"
    assert allergy_pen["fields"]["reaction_type"] == "anaphylaxis"

    allergy_sulfa, = extract_events("Allergy for sulfa with rash and swelling.", [])
    assert allergy_sulfa["fields"]["category"] == "allergies"
    assert allergy_sulfa["fields"]["allergen"].lower() == "sulfa"
    assert allergy_sulfa["fields"]["reaction_type"] == "rash"

    no_any, = extract_events(normalize_ems_transcript("Patient has no any allergies."), [])
    assert no_any["fields"]["category"] == "allergies" and no_any["assertion"] == "negated"

    nkda, = extract_events(normalize_ems_transcript("NKDA."), [])
    assert nkda["fields"]["category"] == "allergies" and nkda["assertion"] == "negated"

    # 4. Rural / Butler English conditions & accident incidents
    acc, = extract_events("accident", [])
    assert acc["label"] == "Incident" and acc["fields"]["category"] == "incident"

    fits, = extract_events(normalize_ems_transcript("Patient is getting fits."), [])
    assert fits["kind"] == "finding" and fits["label"] == "seizure"

    multi = extract_events(normalize_ems_transcript("Patient has giddiness and loose motions."), [])
    assert {e["label"] for e in multi} >= {"giddiness", "diarrhea"}

    bite_events = extract_events(normalize_ems_transcript("Patient has snake bite and blood vomiting."), [])
    assert {e["label"] for e in bite_events} >= {"snakebite", "hematemesis"}

    op, = extract_events("OP poisoning suspected.", [])
    assert op["kind"] == "finding" and op["assertion"] == "uncertain"

    shock, = extract_events(normalize_ems_transcript("Current shock occurred."), [])
    assert shock["kind"] == "finding" and shock["label"] == "electric shock"


def test_indian_worst_case_acoustic_and_accent_pipeline(tmp_path):
    settings = replace(Settings.local(), data=tmp_path, execution_mode="both", asr_device="auto")
    if not (settings.models / "asr" / "whisper-large-v3-turbo" / "model.bin").is_file():
        pytest.skip("Local SecVerse model weights not present")

    rng = np.random.default_rng(1947)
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

        # 1. Pure Indian street/ambulance worst-case noise MUST NOT false-trigger WakeWord or leak words into chart
        disturbances = {
            "indian_traffic_horns": np.clip(indian_traffic_horn_noise(RATE * 3, rng) * 2800.0, -32768, 32767).astype(np.int16),
            "monsoon_rain_wind": np.clip(monsoon_rain_wind_noise(RATE * 3, rng) * 2600.0, -32768, 32767).astype(np.int16),
        }
        for name, noise_pcm in disturbances.items():
            proc.reset()
            seg = fresh_seg()
            wake.reset()
            captured = _stream(noise_pcm, proc, seg)
            for utt in captured:
                _, ev = service.route(utt, "synthetic_audio")
                assert not str(ev.get("text", "")).strip(), f"Non-empty ASR hallucination on {name}: {ev}"
            proc.reset()
            wake_peak = max(
                wake.score(proc.process(Frame(noise_pcm[i:i + CHUNK], "")).pcm)
                for i in range(0, len(noise_pcm) - CHUNK + 1, CHUNK)
            )
            assert wake_peak < 0.25, f"False wake ({wake_peak:.3f}) on {name}"

        # 2. WakeWord across diverse speaker pitches, faster cadence, and BT-HFP clipping over Indian horns
        pad = np.zeros(RATE, dtype=np.int16)
        hey_base = piper.sample("Hey SecVerse")
        accent_variants = [
            ("fast_indian_cadence", dict(pitch_semitones=1.0, tempo=1.18, telephonic_clip=False)),
            ("baritone_male_clipped", dict(pitch_semitones=-3.0, tempo=1.08, telephonic_clip=True)),
            ("soprano_female_horns", dict(pitch_semitones=3.2, tempo=1.12, telephonic_clip=False)),
        ]
        for label, params in accent_variants:
            warped = indian_accent_transform(hey_base, **params)
            noisy = mix_at_snr(np.concatenate((pad, warped, pad)), indian_traffic_horn_noise(RATE * 4, rng), snr_db=8.5)
            proc.reset()
            wake.reset()
            score = max(
                wake.score(proc.process(Frame(noisy[i:i + CHUNK], "")).pcm)
                for i in range(0, len(noisy) - CHUNK + 1, CHUNK)
            )
            assert score >= 0.45, f"Missed wakeword for {label}: peak={score:.3f}"

        # 3. End-to-end Indian EMS encounter under worst-case noise + pitch/tempo variation + narrowband BT clipping
        scenario = [
            ("horns_fast", "Start a new encounter."),
            ("monsoon_male", "Patient has severe chest pain and shortness of breath."),
            ("quiet", "Confirm that entry."),
            ("siren_fast", "Blood pressure is one twenty by eighty millimeters of mercury."),
            ("quiet", "Confirm that entry."),
            ("horns_bt", "Heart rate is one zero two beats per minute."),
            ("quiet", "Confirm that entry."),
            ("diesel_female", "Oxygen saturation is ninety four percent."),
            ("quiet", "Confirm that entry."),
            ("horns_fast", "Adrenaline one milligram pushed intravenously."),
            ("quiet", "Confirm that entry."),
            ("monsoon_male", "Paracetamol five hundred milligrams given orally."),
            ("quiet", "Confirm that entry."),
            ("siren_fast", "Tourniquet applied to left leg."),
            ("quiet", "Confirm all please."),
            ("quiet", "Close encounter."),
            ("quiet", "Confirm close."),
        ]

        trace = []
        for profile, phrase in scenario:
            spoken = piper.sample(phrase)
            if profile == "horns_fast":
                spoken = indian_accent_transform(spoken, pitch_semitones=1.0, tempo=1.15)
            elif profile == "monsoon_male":
                spoken = indian_accent_transform(spoken, pitch_semitones=-2.5, tempo=1.08)
            elif profile == "siren_fast":
                spoken = indian_accent_transform(spoken, pitch_semitones=1.5, tempo=1.14)
            elif profile == "horns_bt":
                spoken = indian_accent_transform(spoken, pitch_semitones=-1.5, tempo=1.10, telephonic_clip=True)
            elif profile == "diesel_female":
                spoken = indian_accent_transform(spoken, pitch_semitones=3.0, tempo=1.12)

            clip = np.concatenate((np.zeros(RATE // 3, dtype=np.int16), spoken, np.zeros(RATE, dtype=np.int16)))
            if profile.startswith("horns"):
                clip = mix_at_snr(clip, indian_traffic_horn_noise(len(clip), rng), snr_db=9.0)
            elif profile.startswith("monsoon"):
                clip = mix_at_snr(clip, monsoon_rain_wind_noise(len(clip), rng), snr_db=9.0)
            elif profile.startswith("siren"):
                clip = mix_at_snr(clip, siren_wail(len(clip), rng), snr_db=9.0)
            elif profile.startswith("diesel"):
                clip = mix_at_snr(clip, diesel_cabin_noise(len(clip), rng), snr_db=9.0)

            proc.reset()
            seg = fresh_seg()
            utts = _stream(clip, proc, seg)
            assert len(utts) == 1, f"Failed VAD capture on ({profile}): {phrase}"
            reply, evidence = service.route(utts[0], "synthetic_audio")
            trace.append((profile, phrase, evidence.get("text"), reply.text))
            service.encounters.mark_readback_delivered(reply.review_target)

        closed = service.encounters.current()
        assert closed is not None and closed["status"] == "closed", f"Encounter failed to close: {trace}"
        confirmed = [e for e in closed["events"] if e["verification"] == "confirmed"]
        concepts = {
            (e.get("medication_identity", {}).get("candidate") or e["label"]).casefold()
            for e in confirmed
        }
        assert "epinephrine" in concepts, f"Missing adrenaline->epinephrine in {trace}"
        assert "acetaminophen" in concepts, f"Missing paracetamol->acetaminophen in {trace}"
        assert any("blood pressure" in c for c in concepts), f"Missing BP in {trace}"
        assert any("heart rate" in c for c in concepts), f"Missing HR in {trace}"
        assert any("tourniquet" in c for c in concepts), f"Missing tourniquet in {trace}"
        bp_ev = next(e for e in confirmed if e["label"] == "Blood Pressure")
        assert bp_ev["fields"].get("systolic") == "120" and bp_ev["fields"].get("diastolic") == "80"

        export = service.export(closed["id"])
        audit = service.store.audit(closed["id"])
        assert verify_export(export.folder, audit[-1]["details"]["sha256"])
        validate_fhir_lite(json.loads((export.folder / "fhir-lite.json").read_bytes()))
        assert (export.folder / "handover.pdf").is_file()
    finally:
        service.close()
        import gc

        del proc, service
        gc.collect()
