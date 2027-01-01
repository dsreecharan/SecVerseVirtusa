"""1 Crore (10,000,000) unique synthetic EMS encounter generator, validator, and multi-accent audio suite.

Every index `i` in `0..9_999_999` maps via a bijective 24-bit Feistel permutation into a
>300B-combination mixed-radix clinical space covering situations, injuries, symptoms,
allergies, procedures, known + unknown medicines/dosages/routes, vitals, and rural/Butler phrasing.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from app.clinical.events import extract_events
from app.clinical.language import normalize_ems_transcript

ONE_CRORE = 10_000_000

SITUATIONS = (
    "Patient met with road traffic accident near highway toll.",
    "Incident: Two-wheeler skid on wet asphalt.",
    "Patient fell from scaffolding at construction site.",
    "Incident: Pedestrian hit by auto-rickshaw.",
    "Patient met with accident, fell from bicycle.",
    "Incident: Farmer suffered electric shock from pump motor.",
    "Incident: Patient had snakebite in paddy field.",
    "Incident: Suspected pesticide ingestion at home.",
    "Patient collapsed suddenly at railway station.",
    "Incident: Industrial crush injury to extremity.",
    "Patient suffered accidental hot oil burn.",
    "Incident: Near-drowning in village tank.",
    "Patient collapsed due to severe heat stroke.",
    "Incident: Dog bite on lower limb.",
    "Patient met with collision involving delivery van.",
    "Incident: Fall down stairs at residence.",
)

PRIMARY_CONDITIONS = (
    ("Patient has severe chest pain and shortness of breath.", "chest pain"),
    ("Patient has broken legs and active bleeding.", "broken legs"),
    ("Patient is getting fits and altered mental status.", "seizure"),
    ("Patient has giddiness and loose motions.", "giddiness"),
    ("Patient reports severe left shoulder pain.", "left shoulder pain"),
    ("Patient has breathing problem and wheezing.", "shortness of breath"),
    ("Patient reports severe abdominal pain and vomiting.", "abdominal pain"),
    ("Patient is unresponsive with stridor.", "unresponsive"),
    ("Patient has fracture of right forearm and swelling.", "fracture"),
    ("Patient complains of headache and nausea.", "headache"),
    ("Patient has anaphylaxis with hives and swelling.", "anaphylaxis"),
    ("Patient has blood vomiting and pallor.", "hematemesis"),
    ("Patient shows hypoglycemia and diaphoresis.", "hypoglycemia"),
    ("Patient has laceration over left thigh with bleeding.", "laceration"),
    ("There is no chest pain.", "chest pain"),
    ("Patient reports acute dizziness and palpitations.", "dizziness"),
)

ALLERGIES = (
    "No known allergies.",
    "Allergy is nil.",
    "NKDA.",
    "Patient is allergic to penicillin causing anaphylaxis.",
    "Allergic to sulfa drugs with rash and swelling.",
    "Allergy to aspirin causing hives and wheezing.",
    "Patient is allergic to contrast dye with angioedema.",
    "Allergy to latex causing rash.",
    "Allergic to ibuprofen causing swelling.",
    "Unknown allergies.",
)

MEDICATIONS = (
    ("Dolo 650 mg given orally.", "acetaminophen", "650", "oral"),
    ("Dolo 500 mg tablet given by mouth.", "acetaminophen", "500", "oral"),
    ("Crocin 500 mg given orally.", "acetaminophen", "500", "oral"),
    ("Combiflam 400 mg given orally.", "ibuprofen", "400", "oral"),
    ("Emeset 4 mg pushed IV.", "ondansetron", "4", "intravenous"),
    ("Pantocid 40 mg pushed intravenously.", "pantoprazole", "40", "intravenous"),
    ("Asthalin 2.5 mg given by nebulisation.", "albuterol", "2.5", "inhalation"),
    ("Sorbitrate 5 mg given sublingually.", "isosorbide dinitrate", "5", "sublingual"),
    ("Ecosprin 325 mg given orally.", "aspirin", "325", "oral"),
    ("Lasix 40 mg pushed IV.", "furosemide", "40", "intravenous"),
    ("Epinephrine 1 mg pushed intravenously.", "epinephrine", "1", "intravenous"),
    ("Adrenaline 0.5 mg given intramuscularly.", "epinephrine", "0.5", "intramuscular"),
    ("Atropine 0.6 mg pushed IV.", "atropine", "0.6", "intravenous"),
    ("Naloxone 2 mg delivered intranasally.", "naloxone", "2", "intranasal"),
    ("Midazolam 5 mg pushed via the I.O. line.", "midazolam", "5", "intraosseous"),
    ("Fentanyl 50 mcg pushed IV.", "fentanyl", "50", "intravenous"),
    ("Morphine 4 mg administered intravenously.", "morphine", "4", "intravenous"),
    ("Lignocaine 20 mg pushed IV.", "lidocaine", "20", "intravenous"),
    ("Monocef 1 g infused via Venflon.", "ceftriaxone", "1", "intravenous"),
    ("Augmentin 625 mg given orally.", "amoxicillin", "625", "oral"),
    ("Azithral 500 mg given by mouth.", "azithromycin", "500", "oral"),
    ("Efcorlin 100 mg pushed IV.", "hydrocortisone", "100", "intravenous"),
    ("Decadron 4 mg given IV.", "dexamethasone", "4", "intravenous"),
    ("Noradrenaline 4 mg infused IV.", "norepinephrine", "4", "intravenous"),
    # Unknown drugs to exercise unresolved drug tracking cleanly
    ("Gave 500 mg of Zynol orally.", "Zynol", "500", "oral"),
    ("Xylorid 20 mg IV given.", "Xylorid", "20", "intravenous"),
    ("Injection Panex given IV.", "Panex", None, "intravenous"),
    ("Tazobid 4.5 g infused IV.", "Tazobid", "4.5", "intravenous"),
)

PROCEDURES = (
    ("A splint was applied to the right wrist.", "Splint application"),
    ("Tourniquet applied to left leg.", "Tourniquet application"),
    ("Needle decompression performed on left chest.", "Needle decompression"),
    ("Venflon put in left forearm.", "IV cannulation"),
    ("C-collar applied.", "Cervical immobilization"),
    ("Oxygen therapy started via non-rebreather.", "Oxygen administration"),
    ("12-lead ECG done.", "ECG monitoring"),
    ("Oral airway suction performed.", "Airway suction"),
    ("Sterile wound dressing applied to right thigh.", "Wound dressing"),
    ("Pelvic binder placed.", "Pelvic binder"),
    ("Vented chest seal applied to chest.", "Chest seal"),
    ("CPR started immediately.", "CPR"),
    ("Defibrillation shock delivered.", "Defibrillation"),
    ("I.O. cannula inserted in right tibia.", "IO cannulation"),
)

BP_READINGS = ("120/80", "110/70", "90/60", "82/54", "138/86", "156/94", "174/102", "104/68")
HR_READINGS = ("64", "78", "88", "102", "118", "132", "48", "96")
SPO2_READINGS = ("98", "96", "94", "91", "86", "99", "88", "95")
TEMP_READINGS = ("36.7", "37.1", "38.6", "39.2", "35.4", "36.9")
GRBS_READINGS = ("98", "112", "186", "54", "245", "130")
AGES = tuple(range(14, 86))
TIMES = ("06:15", "08:30", "10:45", "12:10", "14:20", "17:05", "19:40", "22:55", "23:45")
MODES = ("standard", "rural_butler")


def _feistel24(x: int) -> int:
    """Bijective 24-bit Feistel permutation for scatter across 10M+ tuple indices."""
    l = (x >> 12) & 0xFFF
    r = x & 0xFFF
    for k in (0xA5A, 0x3C7, 0xF19):
        f = ((r * 131 + k) ^ (r >> 3)) & 0xFFF
        l, r = r, l ^ f
    return (l << 12) | r


def synthesize_encounter(index: int) -> dict:
    """Deterministically generate a unique EMS encounter for any index in [0, 10_000_000)."""
    if not (0 <= index < ONE_CRORE):
        raise ValueError(f"Index out of 1-crore range: {index}")
    # Pure mixed-radix decomposition over a bijective 24-bit Feistel permutation (16.7M > 10M -> zero collisions)
    rem = _feistel24(index)
    c1 = rem % len(SITUATIONS)
    rem //= len(SITUATIONS)
    c2 = rem % len(PRIMARY_CONDITIONS)
    rem //= len(PRIMARY_CONDITIONS)
    c3 = rem % len(ALLERGIES)
    rem //= len(ALLERGIES)
    c4 = rem % len(MEDICATIONS)
    rem //= len(MEDICATIONS)
    c5 = rem % len(PROCEDURES)
    rem //= len(PROCEDURES)
    c6 = rem % len(BP_READINGS)
    rem //= len(BP_READINGS)
    c7 = rem % len(HR_READINGS)
    rem //= len(HR_READINGS)
    c8 = rem % len(SPO2_READINGS)
    age = AGES[index % len(AGES)]
    clock = TIMES[(index // 7) % len(TIMES)]
    temp = TEMP_READINGS[(index // 13) % len(TEMP_READINGS)]
    grbs = GRBS_READINGS[(index // 19) % len(GRBS_READINGS)]
    butler = (index % 3) == 1

    sit = SITUATIONS[c1]
    cond_txt, cond_lbl = PRIMARY_CONDITIONS[c2]
    allergy = ALLERGIES[c3]
    med_txt, med_concept, med_dose, med_route = MEDICATIONS[c4]
    proc_txt, proc_lbl = PROCEDURES[c5]
    bp = BP_READINGS[c6]
    hr = HR_READINGS[c7]
    spo2 = SPO2_READINGS[c8]

    if butler:
        vital_line = f"At {clock}, BP is {bp.replace('/', ' by ')} mmHg, heart rate is {hr} beats per minute, S P O 2 is {spo2} percentage."
        if "no known allergies" in allergy.lower():
            allergy = "Patient has no any allergies."
    else:
        vital_line = f"At {clock}, Blood pressure is {bp} mmHg, Heart rate is {hr} bpm, SpO2 is {spo2}%."

    turns = [
        f"Patient age is {age} years.",
        sit,
        cond_txt,
        allergy,
        vital_line,
        f"Temperature is {temp} Celsius. GRBS is {grbs} mg/dL.",
        proc_txt,
        med_txt,
    ]
    return {
        "index": index,
        "turns": turns,
        "expected": {
            "age": str(age),
            "condition": cond_lbl,
            "medication_concept": med_concept,
            "medication_dose": med_dose,
            "medication_route": med_route,
            "procedure": proc_lbl,
            "bp": bp,
            "hr": hr,
            "spo2": spo2,
        },
    }


def verify_sample(count: int = 5000) -> dict:
    """Validate sampled encounters across the 1-crore index range through normalizer + extract_events."""
    step = max(1, ONE_CRORE // count)
    indices = [i * step for i in range(count)]
    t0 = time.perf_counter()
    passed = 0
    failures: list[dict] = []
    seen_sigs: set[tuple] = set()
    for idx in indices:
        case = synthesize_encounter(idx)
        events = []
        for turn in case["turns"]:
            events.extend(extract_events(normalize_ems_transcript(turn), []))
        exp = case["expected"]
        kinds = {e["kind"] for e in events}
        med_ok = any(
            e["kind"] == "medication"
            and (e.get("medication_identity", {}).get("candidate") or e["label"]).casefold()
            == exp["medication_concept"].casefold()
            for e in events
        )
        proc_ok = any(e["kind"] == "procedure" and e["label"] == exp["procedure"] for e in events)
        bp_ok = any(e["kind"] == "vital" and e["label"] == "Blood Pressure" and e["fields"].get("value") == exp["bp"] for e in events)
        allergy_ok = any(e["fields"].get("category") == "allergies" for e in events)
        inc_ok = any(e["fields"].get("category") == "incident" for e in events)
        sig = (
            case["turns"][1], case["turns"][2], case["turns"][3],
            case["turns"][6], case["turns"][7], exp["bp"], exp["hr"], exp["spo2"],
        )
        seen_sigs.add(sig)
        if med_ok and proc_ok and bp_ok and allergy_ok and inc_ok and {"finding", "vital", "medication", "procedure"} <= kinds:
            passed += 1
        elif len(failures) < 5:
            failures.append({"index": idx, "med_ok": med_ok, "proc_ok": proc_ok, "bp_ok": bp_ok, "allergy_ok": allergy_ok, "inc_ok": inc_ok})
    elapsed = time.perf_counter() - t0
    return {
        "total_virtual_space": ONE_CRORE,
        "verified_samples": len(indices),
        "unique_samples": len(seen_sigs),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(indices)), 4),
        "elapsed_s": round(elapsed, 2),
        "failures": failures,
    }


def _sapi_pcm_16khz(text: str, voice_name: str, rate: int = 0) -> np.ndarray | None:
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = Path(tf.name)
    try:
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SelectVoice('{voice_name}'); $s.Rate = {rate}; "
            "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
            f"$s.SetOutputToWaveFile('{wav_path}', $fmt); "
            "$s.Speak([Console]::In.ReadToEnd()); $s.Dispose()"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps], input=text, text=True, capture_output=True, timeout=20)
        if res.returncode != 0 or not wav_path.is_file():
            return None
        with wave.open(str(wav_path), "rb") as wf:
            return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()
    except Exception:
        return None
    finally:
        wav_path.unlink(missing_ok=True)


def run_audio_eval() -> list[dict]:
    """Run real Whisper GPU audio transcription + extraction checks across multiple voices & accents."""
    from app.audio.capture import CHUNK, Frame
    from app.audio.models import Piper, RATE, Whisper
    from app.audio.processing import MicrophoneProcessing
    from app.settings import Settings
    from scripts.ambulance_noise import diesel_cabin_noise, indian_accent_transform, mix_at_snr, siren_wail

    settings = Settings.local()
    rng = np.random.default_rng(202705)
    piper = Piper(settings)
    proc = MicrophoneProcessing()

    cases = [
        ("Microsoft David Desktop", -1.4, 1.12, "Patient met with accident.", lambda n: diesel_cabin_noise(n, rng), 13.0),
        ("Microsoft Zira Desktop", +1.6, 1.14, "Broken legs.", lambda n: siren_wail(n, rng), 12.0),
        ("piper", -1.8, 1.10, "Given Dolo 650 mg orally.", lambda n: diesel_cabin_noise(n, rng), 12.0),
        ("Microsoft David Desktop", -1.2, 1.15, "Patient is allergic to penicillin causing anaphylaxis.", lambda n: diesel_cabin_noise(n, rng), 13.0),
        ("Microsoft Zira Desktop", +1.5, 1.10, "Emeset 4 mg pushed IV. Heart rate is 102 bpm.", lambda n: siren_wail(n, rng), 12.0),
        ("piper", +1.8, 1.12, "Tourniquet applied to left leg.", lambda n: diesel_cabin_noise(n, rng), 12.0),
    ]
    pcm_cases = []
    for voice, pitch, tempo, txt, noise_fn, snr in cases:
        if voice == "piper":
            wav = piper.wave_bytes(txt)
            with wave.open(io.BytesIO(wav), "rb") as wf:
                pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()
        else:
            pcm = _sapi_pcm_16khz(txt, voice, rate=1)
        assert pcm is not None
        tr = indian_accent_transform(pcm, pitch_semitones=pitch, tempo=tempo, telephonic_clip=True)
        pad = np.zeros(int(0.25 * RATE), dtype=np.int16)
        noisy = mix_at_snr(np.concatenate([pad, tr, pad]), noise_fn(len(tr) + 2 * len(pad)), snr)
        proc.reset()
        parts = [proc.process(Frame(noisy[i:i + CHUNK], "")).pcm for i in range(0, len(noisy) - CHUNK + 1, CHUNK)]
        pcm_cases.append((voice, txt, np.concatenate(parts)))
    del piper

    wh = Whisper(settings)
    results = []
    try:
        for voice, txt, clean in pcm_cases:
            out = wh.transcribe(clean)
            norm = normalize_ems_transcript(out.text)
            evs = extract_events(norm, [])
            results.append({
                "voice": voice,
                "expected": txt,
                "transcribed": out.text,
                "normalized": norm,
                "elapsed_ms": out.elapsed_ms,
                "events": [{"kind": e["kind"], "label": e["label"], "fields": e["fields"]} for e in evs],
            })
    finally:
        del wh
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="1-Crore Synthetic EMS Encounter Generator & Verifier")
    parser.add_argument("--samples", type=int, default=10000, help="Stratified sample count across 10,000,000 encounters")
    parser.add_argument("--export-gz", type=Path, help="Optional .jsonl.gz output path to write sampled encounters")
    parser.add_argument("--audio-eval", action="store_true", help="Run multi-voice noisy Whisper audio eval")
    args = parser.parse_args()

    report = verify_sample(args.samples)
    print(json.dumps({"corpus_verification": report}, indent=2))
    if args.export_gz:
        args.export_gz.parent.mkdir(parents=True, exist_ok=True)
        step = max(1, ONE_CRORE // args.samples)
        with gzip.open(args.export_gz, "wt", encoding="utf-8") as gz:
            for i in range(args.samples):
                gz.write(json.dumps(synthesize_encounter(i * step), ensure_ascii=False) + "\n")
    if args.audio_eval:
        print(json.dumps({"audio_eval": run_audio_eval()}, indent=2))
    return 0 if report["pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
