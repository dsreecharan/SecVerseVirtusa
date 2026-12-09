from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import wave
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

import numpy as np
import psutil

from app.audio.models import RATE, Piper, Whisper
from app.clinical.language import NUMBER, number
from app.clinical.models import ClinicalModels
from app.diagnostics import block_python_network, levenshtein
from app.encounters import Encounters
from app.settings import Settings
from app.storage import Store
from scripts.evaluate import noisy, words

MANIFEST = Path("demo/phase2-heldout.jsonl")
NOTES = {"medication", "procedure", "finding", "vital"}
AFFIRMATIVE = {"completed", "reported", "present", "observed"}
ACTION_INTENT = {"entry_confirmed": "confirm", "entry_read_back": "read", "entry_deferred": "defer",
                 "correction_recorded": "correction", "correction_requested": "correct",
                 "close_requested": "close", "encounter_closed": "close_confirm"}
PROCEDURE_ALIASES = {"splint": "splint application", "a splint": "splint application",
                     "dressing": "wound dressing", "a dressing": "wound dressing",
                     "oxygen": "oxygen administration", "oxygen therapy": "oxygen administration",
                     "cervical collar": "cervical immobilization", "a cervical collar": "cervical immobilization",
                     "iv insertion": "iv cannulation", "iv cannula": "iv cannulation",
                     "recovery position": "patient positioning", "suction": "airway suction"}


def normalized_words(text: str) -> list[str]:
    text = re.sub(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", lambda match: f"{int(match[1]):02}{match[2]}", text)
    text = re.sub(r"\bmilligrams?\b", "mg", text, flags=re.I)
    text = re.sub(r"\breadback\b", "read back", text, flags=re.I)
    return words(text)


def spoken_numbers(text: str) -> list[str]:
    text = re.sub(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", lambda match: f"{int(match[1]):02}{match[2]}", text)
    text = re.sub(r"(?<=\d)(?=(?:mg|mcg|ml|bpm|mmhg|iu|g)\b)", " ", text, flags=re.I)
    return [value for match in re.finditer(rf"(?<![\w.]){NUMBER}", text, re.I) if (value := number(match[0])) is not None]


def key(event: dict, semantic: bool) -> tuple[str, str]:
    label = " ".join(event["label"].casefold().split())
    kind = event["kind"]
    if semantic and kind == "procedure":
        label = PROCEDURE_ALIASES.get(label, label)
    return kind, label


def matches(expected: list, recorded: list, *, semantic: bool) -> tuple[list, list]:
    remaining = list(recorded)
    pairs = []
    for target in expected:
        match = next((index for index, event in enumerate(remaining) if key(event, semantic) == key(target, semantic)),
                     None)
        pairs.append((target, remaining.pop(match) if match is not None else None))
    return pairs, remaining


def relationship(event: dict, type_name: str) -> bool:
    if any(item["type"] == type_name for item in event.get("relationships", [])):
        return True
    if type_name == "temporally_follows":
        return bool(event.get("related_event_id") and (event.get("relative_minutes") or 0) > 0)
    return type_name == "corrects" and bool(event.get("supersedes"))


def comparable(value):
    if isinstance(value, str):
        return " ".join(value.casefold().split())
    if isinstance(value, list):
        return sorted(value)
    return value


def field_results(target: dict, event: dict | None) -> dict:
    found = event or {}
    checks = {k: event is not None and comparable(found.get("fields", {}).get(k)) == comparable(v)
              for k, v in target.get("fields", {}).items()}
    checks["assertion"] = found.get("assertion") == target["assertion"]
    if "clinical_time" in target:
        checks["clinical_time"] = found.get("clinical_time") == target["clinical_time"] if event else False
    if "unresolved" in target:
        checks["unresolved"] = event is not None and set(target["unresolved"]) <= set(found.get("unresolved", []))
    if {"dose", "dose_unit"} <= target.get("fields", {}).keys():
        checks["dose_with_unit"] = checks["dose"] and checks["dose_unit"]
    if "relationship" in target:
        checks["relationship"] = event is not None and relationship(found, target["relationship"])
    return checks


def fraction(count, total):
    return round(count / total, 4) if total else None


def distribution(timings):
    if not timings:
        return None
    return {"count": len(timings), "median_ms": round(median(timings), 1),
            "p95_ms": round(quantiles(timings, n=20, method="inclusive")[18], 1) if len(timings) > 1 else timings[0],
            "maximum_ms": max(timings)}


def summarize(rows, mode, memory):
    turns = [turn for case in rows for turn in case["turns"]]
    expected = Counter(item["kind"] for turn in turns for item in turn["expected"])
    actual = Counter(item["kind"] for turn in turns for item in turn["recorded"])
    metrics = {}
    for semantic in (False, True):
        hits = Counter()
        fields_pass = Counter()
        fields_total = Counter()
        unsupported = 0
        for turn in turns:
            pairs, extras = matches(turn["expected"], turn["recorded"], semantic=semantic)
            unsupported += sum(item["kind"] in NOTES and item["assertion"] in AFFIRMATIVE for item in extras)
            for target, event in pairs:
                if event:
                    hits[target["kind"]] += 1
                    if event["assertion"] in AFFIRMATIVE and event["assertion"] != target["assertion"]:
                        unsupported += 1
                    if event["kind"] == "medication" and any(
                        item in event["fields"] and (item in target.get("unresolved", []) or (
                            item in target["fields"] and comparable(event["fields"][item]) != comparable(target["fields"][item])))
                        for item in ("dose", "dose_unit", "route")
                    ):
                        unsupported += 1
                for field, correct in field_results(target, event).items():
                    fields_total[field] += 1
                    fields_pass[field] += bool(correct)
        metrics["semantic" if semantic else "lexical"] = {
            "entities": {kind: {"precision": fraction(hits[kind], actual[kind]),
                                "recall": fraction(hits[kind], expected[kind]),
                                "f1": fraction(2 * hits[kind], actual[kind] + expected[kind]),
                                "matched": hits[kind], "proposed": actual[kind], "expected": expected[kind]}
                         for kind in sorted(expected.keys() | actual.keys())},
            "fields": {k: {"correct": fields_pass[k], "total": total, "accuracy": fraction(fields_pass[k], total)}
                       for k, total in fields_total.items()},
            "unsupported_assertions": unsupported,
            "unsupported_assertions_per_proposed_event": fraction(unsupported, sum(actual.values())),
        }
    commands = [turn for turn in turns if turn.get("intent")]
    corrections = [turn for turn in turns if turn["intent"] == "correction" or
                   any(event.get("relationship") == "corrects" for event in turn["expected"])]
    term_total = sum(turn["terms"] for turn in turns)
    counts = {tag: {"correct": sum(turn["intent_ok"] for turn in commands if turn["intent"] == tag),
                    "total": sum(turn["intent"] == tag for turn in commands)}
              for tag in sorted({turn["intent"] for turn in commands})}
    return {
        "mode": mode, "scenarios": len(rows), "turns": len(turns), **metrics,
        "wer": {name: fraction(sum(turn[name][0] for turn in turns), sum(turn[name][1] for turn in turns))
                for name in ("raw_wer", "normalized_wer")} if mode != "text" else None,
        "term_error_rate": fraction(sum(turn["missing_terms"] for turn in turns), term_total) if mode != "text" else None,
        "speech_counts": {metric: {"errors": sum(turn[metric][0] for turn in turns),
                                   "reference_count": sum(turn[metric][1] for turn in turns)}
                          for metric in ("raw_wer", "normalized_wer", "numerical_errors", "medication_name_errors")}
                         if mode != "text" else None,
        "clinical_terms": {"missing": sum(turn["missing_terms"] for turn in turns), "total": term_total}
                          if mode != "text" else None,
        "intent_accuracy": fraction(sum(turn["intent_ok"] for turn in commands), len(commands)),
        "intent_results": counts,
        "correction_success": fraction(sum(turn.get("verified_correction", False) for turn in corrections), len(corrections)),
        "correction_count": len(corrections),
        "task_completion": fraction(sum(case["completed"] for case in rows), len(rows)),
        "turn_completion": {"passed": sum(turn["completed"] for turn in turns), "total": len(turns)},
        "latency": {"asr": distribution([turn["asr_ms"] for turn in turns if turn["asr_ms"] is not None]),
                    "command_processing": distribution([turn["processing_ms"] for turn in commands]),
                    "clinical_processing": distribution([turn["processing_ms"] for turn in turns if not turn.get("intent")])},
        **memory,
    }


def audio_input(case_id: str, index: int, text: str, piper, audio_dir: Path, human: bool) -> np.ndarray:
    file = audio_dir / f"{case_id}__{index:02d}.wav"
    if not file.exists() and not human:
        pcm = piper.sample(text)
        with wave.open(str(file), "wb") as output:
            output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            output.writeframes(pcm.astype("<i2").tobytes())
    return read_pcm(file)


def read_pcm(file: Path) -> np.ndarray:
    with wave.open(str(file), "rb") as recording:
        if (recording.getnchannels(), recording.getsampwidth(), recording.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{file} must be mono 16 kHz PCM16")
        pcm = np.frombuffer(recording.readframes(recording.getnframes()), dtype="<i2")
    if not pcm.size:
        raise ValueError(f"Empty recording: {file}")
    return pcm


def mix_recorded_noise(speech: np.ndarray, noise: np.ndarray, snr_db: float, rng) -> np.ndarray:
    if len(noise) < len(speech):
        raise ValueError("Supply a representative noise recording longer than every speech clip.")
    offset = rng.integers(0, len(noise) - len(speech) + 1)
    portion = noise[offset:offset + len(speech)].astype(np.float64)
    portion -= portion.mean()
    rms = np.sqrt(np.mean(portion ** 2))
    if not rms:
        raise ValueError("The selected noise segment contains no measurable sound.")
    level = np.sqrt(np.mean(speech.astype(np.float64) ** 2)) * 10 ** (-snr_db / 20)
    mixed = speech.astype(np.float64) + portion * (level / rms)
    peak = np.max(np.abs(mixed))
    # Attenuate together to preserve the measured speech-to-noise ratio.
    return (mixed * min(1, 32767 / peak) if peak else mixed).astype("<i2")


class Memory:
    def __enter__(self):
        self.samples = []
        self.monitor = None
        try:
            self.monitor = subprocess.Popen(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits", "--loop-ms=300"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            def collect():
                for line in self.monitor.stdout:
                    if line.strip().isdigit():
                        self.samples.append(int(line.strip()))
            self.thread = threading.Thread(target=collect, daemon=True)
            self.thread.start()
        except OSError:
            pass
        return self

    def __exit__(self, *_):
        if self.monitor:
            self.monitor.terminate()
            self.monitor.wait(timeout=4)
            self.thread.join(timeout=2)
            self.monitor.stdout.close()

    def summary(self):
        ram = psutil.Process().memory_info()
        return {"peak_ram_mib": round(getattr(ram, "peak_wset", ram.rss) / 2**20, 1),
                "peak_total_gpu_mib": max(self.samples, default=None), "gpu_samples": len(self.samples)}


def run(cases, args, settings):
    with Memory() as memory, tempfile.TemporaryDirectory(prefix="secverse-evaluation-") as temporary:
        model = ClinicalModels(settings)
        spans = []
        def extract(text):
            entities = model.extract(text)
            spans.extend(asdict(entity) for entity in entities)
            return entities

        workflow = Encounters(Store(Path(temporary)), extract)
        piper = Piper(settings) if args.mode == "tts" else None
        whisper = Whisper(settings) if args.mode != "text" else None
        rng = np.random.default_rng(724)
        noise_file = args.noise_wav
        noise = read_pcm(noise_file) if noise_file else None
        rows = []
        for case in cases:
            workflow.start()
            case_rows = []
            for index, turn in enumerate(case["turns"], 1):
                expected_text = turn["text"]
                began = perf_counter()
                if whisper:
                    samples = audio_input(case["id"], index, expected_text, piper, args.audio_dir, args.mode == "human")
                    if args.snr_db is not None:
                        samples = (mix_recorded_noise(samples, noise, args.snr_db, rng) if noise is not None
                                   else noisy(samples, rng, args.snr_db))
                    began = perf_counter()
                    decoded = whisper.transcribe(samples)
                    actual_text, asr_ms = decoded.text, decoded.elapsed_ms
                else:
                    actual_text, asr_ms = expected_text, None
                previous = workflow.current()
                old_ids = {event["id"] for event in previous["events"]}
                spans.clear()
                reply = workflow.handle(actual_text, {"source": f"evaluation_{args.mode}"})
                elapsed = round((perf_counter() - began) * 1000)
                current = workflow.current()
                recorded = [event for event in current["events"] if event["id"] not in old_ids]
                audit_event = workflow.store.audit(current["id"])[-1] if current["revision"] != previous["revision"] else {}
                action = audit_event.get("action")
                intent = turn.get("intent")
                intent_ok = not intent or ACTION_INTENT.get(action) == intent or (
                    intent == "summary" and reply.text.endswith("entries await verification.")) or (
                    not recorded and reply.text.startswith("Several entries") and intent in {"confirm", "defer"})
                post = turn.get("post", {})
                for key, value in post.items():
                    actual = (audit_event.get("details", {}).get("entry", {}).get("verification")
                              if key == "verification" else current.get(key))
                    intent_ok = intent_ok and actual == value
                pairs, extras = matches(turn["expected"], recorded, semantic=True)
                checks = [{"label": target["label"], "fields": field_results(target, event)} for target, event in pairs]
                completed = intent_ok and not extras and all(all(item["fields"].values()) for item in checks)
                terms = turn.get("terms", [item["label"] for item in turn["expected"] if item["kind"] in NOTES])
                transcript = " " + " ".join(normalized_words(actual_text)) + " "
                missing_terms = sum(" " + " ".join(normalized_words(term)) + " " not in transcript for term in terms)
                medication_terms = [item["label"] for item in turn["expected"] if item["kind"] == "medication"]
                if len(medication_terms) == 1 and len(turn.get("terms", ())) == 1:
                    medication_terms = terms
                missing_names = sum(" " + " ".join(normalized_words(term)) + " " not in transcript for term in medication_terms)
                numeric_reference, numeric_asr = spoken_numbers(expected_text), spoken_numbers(actual_text)
                case_rows.append({
                    "input": expected_text, "asr_text": actual_text, "model_spans": list(spans), "recorded": recorded,
                    "expected": turn["expected"], "intent": intent, "intent_ok": intent_ok, "reply": reply.text,
                    "raw_wer": (levenshtein(words(expected_text), words(actual_text)), len(words(expected_text))),
                    "normalized_wer": (levenshtein(normalized_words(expected_text), normalized_words(actual_text)), len(normalized_words(expected_text))),
                    "terms": len(terms), "missing_terms": missing_terms, "completed": completed,
                    "numerical_errors": (levenshtein(numeric_reference, numeric_asr), len(numeric_reference)),
                    "medication_name_errors": (missing_names, len(medication_terms)),
                    "outcomes": checks, "extra_entries": [entry["label"] for entry in extras],
                    "audit_action": action, "expected_post": post,
                    "asr_ms": asr_ms, "processing_ms": elapsed,
                })
            current = workflow.current()
            confirmed = {event["id"] for event in current["events"] if event["verification"] == "confirmed"}
            for row in case_rows:
                row["verified_correction"] = row["completed"] and any(
                    event["id"] in confirmed and relationship(event, "corrects") for event in row["recorded"])
            rows.append({"id": case["id"], "turns": case_rows,
                         "completed": all(turn["completed"] for turn in case_rows)})
            if workflow.active_id:
                workflow.handle("Close encounter.")
                workflow.handle("Confirm close.")
            if len(rows) % 18 == 0:
                print(f"{args.mode}: {len(rows)}/{len(cases)} scenarios", flush=True)
        return {"summary": summarize(rows, args.mode, memory.summary()), "cases": rows}


def main():
    parser = argparse.ArgumentParser(description="Evaluate the same frozen conversations against each SecVerse revision")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--mode", choices=("text", "tts", "human"), default="text")
    parser.add_argument("--audio-dir", type=Path, default=Path("data/phase2/frozen-audio"))
    parser.add_argument("--snr-db", type=float)
    parser.add_argument("--noise-wav", type=Path, help="Licensed, speech-free mono 16 kHz PCM16 WAV")
    parser.add_argument("--noise-source", help="Source and license for the supplied noise recording")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "human" and args.audio_dir == parser.get_default("audio_dir"):
        parser.error("Specify a separate directory containing actual human recordings for --mode human.")
    if args.mode == "text" and args.snr_db is not None:
        parser.error("Noise applies to audio modes.")
    if args.noise_wav and (args.snr_db is None or not args.noise_source):
        parser.error("Provide --snr-db and --noise-source for a recorded noise input.")
    if args.noise_source and not args.noise_wav:
        parser.error("--noise-source describes a supplied --noise-wav.")
    block_python_network()
    manifest = args.manifest.read_bytes()
    cases = [json.loads(line) for line in manifest.splitlines() if line.strip()]
    if not cases or len({case["id"] for case in cases}) != len(cases):
        parser.error("The manifest must contain cases with unique identifiers.")
    if args.mode == "tts":
        args.audio_dir.mkdir(parents=True, exist_ok=True)
    result = run(cases, args, Settings.local())
    result["manifest_sha256"] = hashlib.sha256(manifest).hexdigest()
    result["snr_db"] = args.snr_db
    if args.noise_wav:
        result["recorded_noise"] = {"source_and_license": args.noise_source,
                                    "sha256": hashlib.sha256(args.noise_wav.read_bytes()).hexdigest()}
    result["revision"] = os.environ.get("SECVERSE_EVAL_REVISION")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
