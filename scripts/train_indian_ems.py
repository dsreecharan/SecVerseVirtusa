"""Fine-tune clinical NER for Indian EMS drugs, unknown drugs, allergies, and rural/Butler English,
then evaluate across multi-accent Indian voices + Whisper + clinical extraction.
"""
from __future__ import annotations

import argparse
import gc
import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

from app.audio.capture import Utterance
from app.clinical.events import extract_events
from app.clinical.language import normalize_ems_transcript
from app.settings import Settings, offline_environment
from app.storage import utc_now
from app.voice import VoiceService
from scripts.ambulance_noise import (
    diesel_cabin_noise,
    indian_accent_transform,
    indian_traffic_horn_noise,
    mix_at_snr,
    monsoon_rain_wind_noise,
    siren_wail,
)

# BIO span training pairs: (sentence, [(substring, entity_type), ...])
INDIAN_MED_TRAIN_SAMPLES: list[tuple[str, list[tuple[str, str]]]] = [
    ("Gave Dolo 650 mg orally for high fever.", [("Dolo", "DRUG_NAME"), ("650 mg", "STRENGTH"), ("orally", "ROUTE"), ("high fever", "REASON")]),
    ("Patient took Dolo 500 mg tablet by mouth.", [("Dolo", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("tablet", "FORM"), ("by mouth", "ROUTE")]),
    ("Administered Crocin 500 mg orally.", [("Crocin", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("orally", "ROUTE")]),
    ("Given Calpol 250 mg syrup by mouth.", [("Calpol", "DRUG_NAME"), ("250 mg", "STRENGTH"), ("syrup", "FORM"), ("by mouth", "ROUTE")]),
    ("Combiflam 400 mg tablet given orally for pain.", [("Combiflam", "DRUG_NAME"), ("400 mg", "STRENGTH"), ("tablet", "FORM"), ("orally", "ROUTE"), ("pain", "REASON")]),
    ("Meftal 500 mg given by mouth for abdominal pain.", [("Meftal", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("by mouth", "ROUTE"), ("abdominal pain", "REASON")]),
    ("Emeset 4 mg pushed IV for vomiting.", [("Emeset", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("IV", "ROUTE"), ("vomiting", "REASON")]),
    ("Pantocid 40 mg pushed intravenously.", [("Pantocid", "DRUG_NAME"), ("40 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Given Augmentin 625 mg tablet orally.", [("Augmentin", "DRUG_NAME"), ("625 mg", "STRENGTH"), ("tablet", "FORM"), ("orally", "ROUTE")]),
    ("Started Azithral 500 mg by mouth.", [("Azithral", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("by mouth", "ROUTE")]),
    ("Monocef 1 g pushed IV via Venflon.", [("Monocef", "DRUG_NAME"), ("1 g", "STRENGTH"), ("IV via Venflon", "ROUTE")]),
    ("Taxim 1 g administered intravenously.", [("Taxim", "DRUG_NAME"), ("1 g", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Asthalin 2.5 mg given by nebulisation for asthma.", [("Asthalin", "DRUG_NAME"), ("2.5 mg", "STRENGTH"), ("by nebulisation", "ROUTE"), ("asthma", "REASON")]),
    ("Sorbitrate 5 mg placed sublingually for chest pain.", [("Sorbitrate", "DRUG_NAME"), ("5 mg", "STRENGTH"), ("sublingually", "ROUTE"), ("chest pain", "REASON")]),
    ("Ecosprin 325 mg chewed by mouth.", [("Ecosprin", "DRUG_NAME"), ("325 mg", "STRENGTH"), ("by mouth", "ROUTE")]),
    ("Lasix 40 mg pushed IV.", [("Lasix", "DRUG_NAME"), ("40 mg", "STRENGTH"), ("IV", "ROUTE")]),
    ("Injection Avil 25 mg given IM for hives and rash.", [("Avil", "DRUG_NAME"), ("25 mg", "STRENGTH"), ("IM", "ROUTE"), ("hives and rash", "REASON")]),
    ("Efcorlin 100 mg pushed intravenously for anaphylaxis.", [("Efcorlin", "DRUG_NAME"), ("100 mg", "STRENGTH"), ("intravenously", "ROUTE"), ("anaphylaxis", "REASON")]),
    ("Decadron 4 mg given IV.", [("Decadron", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("IV", "ROUTE")]),
    ("Adrenaline 1 mg pushed via Venflon.", [("Adrenaline", "DRUG_NAME"), ("1 mg", "STRENGTH"), ("via Venflon", "ROUTE")]),
    ("Noradrenaline 4 mg infused intravenously.", [("Noradrenaline", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Lignocaine 20 mg given IV.", [("Lignocaine", "DRUG_NAME"), ("20 mg", "STRENGTH"), ("IV", "ROUTE")]),
    ("Atropine 0.6 mg pushed IV for organophosphate poisoning.", [("Atropine", "DRUG_NAME"), ("0.6 mg", "STRENGTH"), ("IV", "ROUTE"), ("organophosphate poisoning", "REASON")]),
    # Unknown medications in Butler / varied English word orders
    ("Gave 500 mg of Zynol orally.", [("500 mg", "DOSAGE"), ("Zynol", "DRUG_NAME"), ("orally", "ROUTE")]),
    ("Administered Xylorid 20 mg IV.", [("Xylorid", "DRUG_NAME"), ("20 mg", "STRENGTH"), ("IV", "ROUTE")]),
    ("Patient took Kefzol 1 g tablet.", [("Kefzol", "DRUG_NAME"), ("1 g", "STRENGTH"), ("tablet", "FORM")]),
    ("Injection Panex 40 mg given intravenously.", [("Panex", "DRUG_NAME"), ("40 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Vaxol 250 mg given orally.", [("Vaxol", "DRUG_NAME"), ("250 mg", "STRENGTH"), ("orally", "ROUTE")]),
    ("Tazobid 4.5 g infused IV.", [("Tazobid", "DRUG_NAME"), ("4.5 g", "STRENGTH"), ("IV", "ROUTE")]),
    # Emergency allergies & adverse reactions
    ("Patient is allergic to penicillin causing anaphylaxis.", [("penicillin", "DRUG_NAME"), ("anaphylaxis", "ADVERSE_REACTION")]),
    ("Allergic to sulfa drugs with rash and swelling.", [("sulfa", "DRUG_NAME"), ("rash and swelling", "ADVERSE_REACTION")]),
    ("Allergy to aspirin with hives and wheezing.", [("aspirin", "DRUG_NAME"), ("hives and wheezing", "ADVERSE_REACTION")]),
    ("No known drug allergies.", []),
    # Standard EMS replay anchors (prevent catastrophic forgetting)
    ("Epinephrine 1 mg pushed intravenously.", [("Epinephrine", "DRUG_NAME"), ("1 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Ondansetron 4 mg pushed intravenously.", [("Ondansetron", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
    ("Midazolam 5 mg pushed via the I.O. line.", [("Midazolam", "DRUG_NAME"), ("5 mg", "STRENGTH"), ("via the I.O. line", "ROUTE")]),
    ("Narcan 2 mg delivered intranasally.", [("Narcan", "DRUG_NAME"), ("2 mg", "STRENGTH"), ("intranasally", "ROUTE")]),
    ("Aspirin 325 mg chewed orally.", [("Aspirin", "DRUG_NAME"), ("325 mg", "STRENGTH"), ("orally", "ROUTE")]),
    ("Blood pressure is 120 over 80 mmHg.", []),
    ("Heart rate is 102 beats per minute.", []),
    ("A splint was applied to the right wrist.", []),
    ("There is no chest pain.", []),
    ("Confirm all pending entries.", []),
]

HELD_OUT_MED_EVAL: list[tuple[str, str]] = [
    ("Dolo 500 mg given orally.", "Dolo"),
    ("Dolo 650 tablet given.", "Dolo"),
    ("Gave Crocin 650 mg tablet.", "Crocin"),
    ("Tablet Meftal 500 mg taken.", "Meftal"),
    ("Pushed Emeset 4 mg intravenously.", "Emeset"),
    ("Pushed Tazobid 4.5 g IV.", "Tazobid"),
    ("Injection Xylorid 20 mg given IV.", "Xylorid"),
    ("Allergic to penicillin causing hives.", "penicillin"),
    ("Sorbitrate 5 mg placed under tongue.", "Sorbitrate"),
    ("Asthalin 2.5 mg by inhalation.", "Asthalin"),
]


def _align_bio_labels(tokenizer, text: str, spans: list[tuple[str, str]], label2id: dict[str, int]):
    enc = tokenizer(text, return_offsets_mapping=True, truncation=True, max_length=128)
    offsets = enc.pop("offset_mapping")
    char_tags = ["O"] * len(text)
    for sub, ent_type in spans:
        idx = text.find(sub)
        if idx < 0:
            continue
        char_tags[idx] = f"B-{ent_type}"
        for k in range(idx + 1, idx + len(sub)):
            char_tags[k] = f"I-{ent_type}"
    labels = []
    for a, b in offsets:
        if a == 0 and b == 0:
            labels.append(-100)
            continue
        tag = char_tags[a]
        if tag.startswith("I-") and (not labels or labels[-1] in {-100, 0}):
            tag = "B-" + tag[2:]
        labels.append(label2id.get(tag, 0))
    return enc, labels


def _eval_drug_recall(model, tokenizer, device: str) -> float:
    from transformers import pipeline

    pipe = pipeline("token-classification", model=model.eval(), tokenizer=tokenizer,
                    aggregation_strategy="first", device=-1 if device == "cpu" else 0)
    hits = 0
    for sentence, target in HELD_OUT_MED_EVAL:
        preds = [p for p in pipe(sentence) if p["entity_group"] == "DRUG_NAME"]
        if any(target.casefold() in sentence[p["start"]:p["end"]].casefold() for p in preds):
            hits += 1
    return hits / len(HELD_OUT_MED_EVAL)


def fine_tune_medication_ner(settings: Settings, *, epochs: int = 8, dry_run: bool = False) -> dict:
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer

    offline_environment()
    model_dir = settings.asset("clinical/medication-ner/model.safetensors").parent
    tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True, trust_remote_code=False)
    model = AutoModelForTokenClassification.from_pretrained(
        model_dir, local_files_only=True, trust_remote_code=False, use_safetensors=True
    )
    label2id = model.config.label2id

    before = _eval_drug_recall(model, tokenizer, "cpu")
    encoded = [_align_bio_labels(tokenizer, text, spans, label2id) for text, spans in INDIAN_MED_TRAIN_SAMPLES]

    # Freeze lower BERT layers (0..10) + embeddings so existing clinical capabilities remain stable;
    # adapt encoder layer 11 + token classifier head quickly on CPU.
    for name, param in model.named_parameters():
        trainable = name.startswith("classifier.") or name.startswith("bert.encoder.layer.11.")
        param.requires_grad = trainable

    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=5e-5, weight_decay=0.01)
    model.train()
    last_loss = 0.0
    for _ in range(epochs):
        total = 0.0
        for enc, labels in encoded:
            optimizer.zero_grad()
            batch = {k: torch.tensor([v], dtype=torch.long) for k, v in enc.items()}
            batch["labels"] = torch.tensor([labels], dtype=torch.long)
            out = model(**batch)
            out.loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            total += float(out.loss.detach().cpu())
        last_loss = total / max(1, len(encoded))

    after = _eval_drug_recall(model, tokenizer, "cpu")
    if not dry_run:
        model.save_pretrained(model_dir, safe_serialization=True)
    del model, optimizer, tokenizer, encoded
    gc.collect()
    return {"before_recall": before, "after_recall": after, "final_loss": round(last_loss, 4), "saved": not dry_run}


def _sapi_pcm_16khz(text: str, voice_name: str, rate: int = 0) -> np.ndarray | None:
    """Synthesize Windows SAPI speech as 16kHz mono int16 PCM without external downloads."""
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


def evaluate_indian_accents(settings: Settings) -> list[dict]:
    """Run rural & Butler-English multi-speaker synthetic Indian voices through Whisper + Clinical pipeline."""
    import io
    from dataclasses import replace
    from app.audio.models import Piper, Whisper
    from app.clinical.models import ClinicalModels

    rng = np.random.default_rng(202701)
    scenarios = [
        {
            "name": "Rural AP/Telangana Male (Butler English, Diesel Cabin)",
            "voice": "Microsoft David Desktop", "sapi_rate": 1,
            "pitch": -1.6, "tempo": 1.12, "clip": True,
            "noise": lambda n: diesel_cabin_noise(n, rng), "snr": 12.0,
            "text": "Dolo 500 mg given orally. Patient is having fits.",
            "expect": ("medication", "finding"),
        },
        {
            "name": "Rural South Female (Penicillin Allergy + Unknown Drug, Siren)",
            "voice": "Microsoft Zira Desktop", "sapi_rate": 1,
            "pitch": +1.8, "tempo": 1.14, "clip": True,
            "noise": lambda n: siren_wail(n, rng, yelp=False), "snr": 10.0,
            "text": "Patient is allergic to penicillin. Gave Xylorid 20 mg intravenously.",
            "expect": ("observation", "medication"),
        },
        {
            "name": "Highway Traffic Accident + Emeset (Horn Disturbance)",
            "voice": "Microsoft David Desktop", "sapi_rate": 0,
            "pitch": -2.2, "tempo": 1.06, "clip": True,
            "noise": lambda n: indian_traffic_horn_noise(n, rng), "snr": 11.0,
            "text": "Accident happened, patient has bleeding. Emeset 4 mg pushed intravenously.",
            "expect": ("observation", "finding", "medication"),
        },
        {
            "name": "Monsoon Field Response (Dolo 650 + Snakebite + No Allergies)",
            "voice": "piper", "sapi_rate": 0,
            "pitch": +2.2, "tempo": 1.10, "clip": True,
            "noise": lambda n: monsoon_rain_wind_noise(n, rng), "snr": 11.0,
            "text": "No known allergies. Patient has snakebite. Dolo 650 mg given orally.",
            "expect": ("observation", "finding", "medication"),
        },
    ]

    piper = Piper(settings)
    raw_audios = []
    for sc in scenarios:
        if sc["voice"] == "piper":
            wav = piper.wave_bytes(sc["text"])
            with wave.open(io.BytesIO(wav), "rb") as wf:
                pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()
        else:
            pcm = _sapi_pcm_16khz(sc["text"], sc["voice"], sc["sapi_rate"])
            if pcm is None:
                wav = piper.wave_bytes(sc["text"])
                with wave.open(io.BytesIO(wav), "rb") as wf:
                    pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()
        accented = indian_accent_transform(
            pcm, pitch_semitones=sc["pitch"], tempo=sc["tempo"], telephonic_clip=sc["clip"]
        )
        pad = np.zeros(int(0.3 * 16000), dtype=np.int16)
        noisy = mix_at_snr(np.concatenate([pad, accented, pad]), sc["noise"](len(accented) + len(pad) * 2), sc["snr"])
        raw_audios.append((sc, noisy))
    del piper
    gc.collect()

    try:
        whisper = Whisper(settings)
    except RuntimeError:
        whisper = Whisper(replace(settings, asr_device="cpu"))
    transcripts = []
    for sc, noisy in raw_audios:
        out = whisper.transcribe(noisy)
        transcripts.append((sc, out.text, normalize_ems_transcript(out.text)))
    del whisper
    gc.collect()

    clinical = ClinicalModels(settings)
    results = []
    try:
        for sc, raw_asr, norm in transcripts:
            ents = clinical.extract(norm)
            evs = extract_events(norm, ents)
            kinds = {e["kind"] for e in evs}
            results.append({
                "scenario": sc["name"],
                "raw_asr": raw_asr,
                "normalized": norm,
                "detected_kinds": sorted(kinds),
                "matched_all": all(req in kinds for req in sc["expect"]),
            })
    finally:
        del clinical
        gc.collect()
    return results


def evaluate_clinical_ner(settings: Settings) -> list[dict]:
    """Verify fine-tuned medication NER + Indian normalizer + extract_events across Indian/Butler/unknown drugs & allergies."""
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer, pipeline
    from app.clinical.models import Entity

    cases = [
        ("dollar 500 mg given orally. Patient is getting fits.", ("medication", "finding")),
        ("Dolo 650 tablet given. No any allergies.", ("medication", "observation")),
        ("Patient is allergic to penicillin causing anaphylaxis. Injection Xylorid 20 mg IV given.", ("observation", "medication")),
        ("Accident happened, patient has bleeding and giddiness. Emeset 4 mg pushed IV.", ("observation", "finding", "medication")),
        ("Gave Zynol 500 mg orally for snakebite and loose motions.", ("medication", "finding")),
        ("Allergy for sulfa with rash and swelling. Current shock occurred.", ("observation", "finding")),
    ]
    offline_environment()
    med_dir = settings.asset("clinical/medication-ner/model.safetensors").parent
    tokenizer = AutoTokenizer.from_pretrained(med_dir, local_files_only=True, trust_remote_code=False)
    model = AutoModelForTokenClassification.from_pretrained(
        med_dir, local_files_only=True, trust_remote_code=False, use_safetensors=True
    ).eval()
    runner = pipeline("token-classification", model=model, tokenizer=tokenizer, aggregation_strategy="first", device=-1)
    try:
        out = []
        with torch.inference_mode():
            for raw, expect in cases:
                norm = normalize_ems_transcript(raw)
                ents = [
                    Entity("medication", str(m["entity_group"]), norm[int(m["start"]):int(m["end"])],
                           int(m["start"]), int(m["end"]), "medication-ner", "indian-ems", float(m["score"]))
                    for m in runner(norm, stride=32)
                ]
                evs = extract_events(norm, ents)
                kinds = {e["kind"] for e in evs}
                out.append({
                    "raw": raw,
                    "normalized": norm,
                    "events": [{"kind": e["kind"], "label": e["label"], "fields": e["fields"]} for e in evs],
                    "matched_all": all(req in kinds for req in expect),
                })
        return out
    finally:
        del runner, model, tokenizer
        gc.collect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Fine-tune clinical NER & evaluate Indian rural/Butler accents")
    parser.add_argument("--dry-run", action="store_true", help="Run training without overwriting model.safetensors")
    parser.add_argument("--skip-audio", action="store_true", help="Skip multi-speaker Whisper audio benchmark")
    parser.add_argument("--eval-only", action="store_true", help="Skip fine-tuning and run multi-accent evaluation")
    parser.add_argument("--eval-ner", action="store_true", help="Evaluate fine-tuned ClinicalModels + normalizer on Indian EMS phrases")
    parser.add_argument("--epochs", type=int, default=8)
    args = parser.parse_args()

    settings = Settings.local()
    if not args.eval_only and not args.eval_ner:
        train_report = fine_tune_medication_ner(settings, epochs=args.epochs, dry_run=args.dry_run)
        print(json.dumps({"ner_training": train_report}, indent=2))
    if args.eval_ner:
        print(json.dumps({"clinical_ner_eval": evaluate_clinical_ner(settings)}, indent=2))
    if not args.skip_audio and not args.eval_ner:
        audio_report = evaluate_indian_accents(settings)
        print(json.dumps({"indian_accent_eval": audio_report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
