from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import threading
import wave
from collections import Counter
from dataclasses import replace
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

import numpy as np
import psutil

from app.audio.models import RATE
from app.audio.processing import MicrophoneProcessing
from app.diagnostics import block_python_network, levenshtein
from app.encounters import Encounters
from app.intelligence.controller import Controller
from app.reporting import generate
from app.settings import Settings
from app.storage import Store, utc_now
from app.voice import VoiceService
from scripts.demo import segment

MANIFEST = Path("demo/unified-independent.jsonl")


def distribution(values):
    return ({"n": len(values), "median": median(values),
             "p95": quantiles(values, n=20, method="inclusive")[-1] if len(values) > 1 else values[0],
             "maximum": max(values)} if values else None)


class Resources:
    def __enter__(self):
        self.gpu = []
        self.ram = []
        self.running = threading.Event()
        self.process = None
        try:
            self.process = subprocess.Popen(
                ["nvidia-smi", "--query-gpu=memory.used,utilization.gpu", "--format=csv,noheader,nounits", "--loop-ms=250"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            pass
        self.thread = threading.Thread(target=self.sample, daemon=True)
        self.thread.start()
        return self

    def sample(self):
        process = psutil.Process()
        while not self.running.is_set():
            self.ram.append(process.memory_info().rss // 2**20)
            if self.process:
                line = self.process.stdout.readline()
                try:
                    self.gpu.append(tuple(int(item.strip()) for item in line.strip().split(",")))
                except ValueError:
                    self.running.wait(.25)
            else:
                self.running.wait(.25)

    def __exit__(self, *_):
        self.running.set()
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.thread.join(timeout=5)
        if self.process:
            self.process.stdout.close()

    def summary(self):
        return {"peak_rss_mib": max(self.ram, default=None),
                "peak_workstation_gpu_mib": max((m for m, _ in self.gpu), default=None),
                "peak_workstation_gpu_utilization": max((u for _, u in self.gpu), default=None),
                "gpu_samples": len(self.gpu)}


def pcm_for(directory: Path, name: str, text: str, piper, human: bool):
    path = directory / f"{name}.wav"
    if not path.exists() and not human:
        with wave.open(str(path), "wb") as output:
            output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            output.writeframes(piper.sample(text).astype("<i2").tobytes())
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{path} must be mono 16 kHz PCM16")
        return np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")


def score(cases):
    turns = [turn for case in cases for turn in case["turns"]]
    proposed, expected, matched = Counter(), Counter(), Counter()
    correct, total = Counter(), Counter()
    unsupported = 0
    for turn in turns:
        candidates = list(turn["recorded"])
        proposed.update(item["kind"] for item in candidates)
        for target in turn["expected"]:
            kind = target["kind"]
            expected[kind] += 1
            position = next((i for i, e in enumerate(candidates)
                             if e["kind"] == kind and e["label"].casefold() == target["label"].casefold()), None)
            entry = candidates.pop(position) if position is not None else {}
            matched[kind] += bool(entry)
            attributes = {k: (entry.get(k), v) for k, v in target.items()
                          if k in {"assertion", "clinical_time", "unresolved"}}
            attributes.update({k: (entry.get("fields", {}).get(k), v) for k, v in target.get("fields", {}).items()})
            for name, (value, reference) in attributes.items():
                total[name] += 1
                correct[name] += set(reference) <= set(value or []) if name == "unresolved" else value == reference
            if entry and "assertion" in target and entry["assertion"] != target["assertion"]:
                unsupported += entry["assertion"] in {"reported", "completed", "observed", "present"}
        unsupported += sum(e["kind"] != "observation" and e["assertion"] in {"reported", "completed", "observed", "present"}
                           for e in candidates)
    return {
        "cases": len(cases), "turns": len(turns), "complete_cases": sum(c["passed"] for c in cases),
        "complete_turns": sum(t["passed"] for t in turns), "intent_correct": sum(t["intent_correct"] for t in turns),
        "valid_plans": sum(t["valid"] for t in turns), "unsupported_affirmative_candidates": unsupported,
        "attributes": {k: {"correct": correct[k], "total": v} for k, v in total.items()},
        "entities": {k: {"matched": matched[k], "proposed": proposed[k], "expected": expected[k],
                         "precision": matched[k] / proposed[k] if proposed[k] else None,
                         "recall": matched[k] / expected[k] if expected[k] else None,
                         "f1": 2 * matched[k] / (proposed[k] + expected[k])} for k in proposed.keys() | expected.keys()},
        "latency": {field: distribution([t[field] for t in turns if t[field] is not None])
                    for field in ("asr_ms", "planning_ms", "first_token_ms", "decode_tokens_per_second", "reply_audio_ms")},
        "word_errors": sum(t["word_errors"] for t in turns), "reference_words": sum(t["reference_words"] for t in turns),
    }


def evaluate(args, cases, directory):
    settings = replace(Settings.local(), data=directory, asr_device=args.device,
                       intelligence_backend=args.intelligence_backend)
    with Resources() as resources:
        started = perf_counter()
        service = VoiceService(settings)
        startup_ms = round((perf_counter() - started) * 1000)
        processing = MicrophoneProcessing() if args.noise_suppression else None
        rng = np.random.default_rng(245)
        results = []
        try:
            for case in cases:
                folder = directory / case["id"]
                service.store = Store(folder)
                service.encounters = Encounters(service.store, lambda _: [])
                service.controller = Controller(service.encounters, service.intelligence)
                if processing:
                    processing.reset()
                rows = []
                for i, target in enumerate(case["turns"], 1):
                    text = target["text"]
                    prior = service.encounters.active()
                    known = {event["id"] for event in prior["events"]} if prior else set()
                    began = perf_counter()
                    if args.mode == "text":
                        outcome = service.controller.route(text, {"source": "qualification_text"})
                        reply = outcome.reply
                        generation = outcome.generation
                        metrics = {"asr_ms": None, "text": text, "raw_text": text, "valid": outcome.valid, "operations": outcome.handled,
                                   "planning": generation.elapsed_ms if generation else None,
                                   "first": generation.first_token_ms if generation else None,
                                   "tps": generation.tokens_per_second if generation else None}
                    else:
                        pcm = pcm_for(args.audio_dir, f"{case['id']}__{i:02d}", text, service.piper, args.mode == "human")
                        if args.snr_db is not None:
                            rms = np.sqrt(np.mean(pcm.astype(float) ** 2))
                            noise = rng.normal(0, rms / 10 ** (args.snr_db / 20), pcm.size)
                            pcm = np.clip(pcm.astype(float) + noise, -32768, 32767).astype(np.int16)
                        utterance = segment(service, pcm, realtime=args.paced, processing=processing)
                        began = perf_counter()
                        reply, evidence = service.route(utterance, "synthetic_audio" if args.mode == "tts" else "recorded_human")
                        metrics = {"asr_ms": evidence["elapsed_ms"], "text": evidence["text"], "raw_text": evidence["raw_text"],
                                   "valid": evidence["action_plan_valid"], "operations": evidence["handled_actions"],
                                   "planning": evidence["intelligence_ms"], "first": evidence["first_token_ms"],
                                   "tps": evidence["tokens_per_second"]}
                        if args.paced and utterance.speech_end_tick is not None:
                            began = utterance.speech_end_tick
                    if reply.text:
                        service.piper.reply_wave_bytes(reply.text)
                    elapsed = round((perf_counter() - began) * 1000)
                    record = service.encounters.current() or {"events": [], "status": "idle"}
                    new = [e for e in record["events"] if e["id"] not in known
                           and service.encounters.active_id in {None, record.get("id")}]
                    if not prior and not service.encounters.active_id:
                        new = []
                    expected = target.get("events", [])
                    pairs = []
                    for entry in expected:
                        match = next((e for e in new if e["kind"] == entry["kind"] and
                                      e["label"].casefold() == entry["label"].casefold()), {})
                        pairs.append(bool(match) and all(match.get(k) == v for k, v in entry.items()
                                     if k in {"clinical_time", "assertion"}) and
                                     all(match["fields"].get(k) == v for k, v in entry.get("fields", {}).items()) and
                                     set(entry.get("unresolved", [])) <= set(match["unresolved"]))
                    intent = list(metrics["operations"]) == target["actions"]
                    verifications = [e["verification"] for e in record["events"]]
                    passed = (metrics["valid"] and intent and all(pairs) and len(new) == len(expected)
                              and ("status" not in target or record["status"] == target["status"])
                              and ("verification" not in target or target["verification"] in verifications)
                              and ("operation" not in target or reply.operation == target["operation"])
                              and target.get("reply_contains", "").casefold() in reply.text.casefold())
                    if reply.operation in {"report", "closed"} and record.get("id"):
                        generate(service.store, record["id"], folder / "exports")
                    words = re.findall(r"\b[\w.]+\b", text.casefold())
                    transcript = re.findall(r"\b[\w.]+\b", metrics["text"].casefold())
                    rows.append({"input": text, "asr": metrics["text"], "raw_asr": metrics["raw_text"],
                                 "proposed_and_handled": metrics["operations"], "expected_actions": target["actions"],
                                 "valid": metrics["valid"], "intent_correct": intent, "passed": passed,
                                 "recorded": new, "expected": expected, "reply": reply.text, "operation": reply.operation,
                                 "asr_ms": metrics["asr_ms"], "planning_ms": metrics["planning"],
                                 "first_token_ms": metrics["first"], "decode_tokens_per_second": metrics["tps"],
                                 "reply_audio_ms": elapsed, "word_errors": levenshtein(words, transcript),
                                 "reference_words": len(words)})
                results.append({"id": case["id"], "passed": all(t["passed"] for t in rows), "turns": rows})
                print(f"{case['id']}: {sum(t['passed'] for t in rows)}/{len(rows)}", flush=True)
        finally:
            service.close()
    return {"mode": args.mode, "snr_db": args.snr_db, "paced": args.paced,
            "noise_suppression": args.noise_suppression, "startup_ms": startup_ms,
            "asr_device": service.asr.device, "intelligence_backend": service.intelligence.backend,
            "resource_usage": resources.summary(), "summary": score(results), "cases": results}


def main():
    parser = argparse.ArgumentParser(description="Evaluate the offline unified SecVerse conversation pipeline")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--mode", choices=("text", "tts", "human"), default="text")
    parser.add_argument("--audio-dir", type=Path, default=Path("data/unified/audio"))
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default="cpu")
    parser.add_argument("--intelligence-backend", choices=("cpu", "gpu", "auto"), default="auto")
    parser.add_argument("--snr-db", type=float)
    parser.add_argument("--noise-suppression", action="store_true", help="Use the Windows microphone preprocessing path")
    parser.add_argument("--paced", action="store_true")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "human" and args.audio_dir == parser.get_default("audio_dir"):
        parser.error("Specify a separate directory containing consented recordings.")
    if args.mode == "text" and (args.paced or args.noise_suppression or args.snr_db is not None):
        parser.error("Audio conditions require an audio track.")
    manifest = args.manifest.read_bytes()
    cases = [json.loads(line) for line in manifest.splitlines() if line]
    cases = [case for case in cases if not args.case or case["id"] in args.case]
    if not cases:
        parser.error("No cases selected")
    block_python_network()
    args.audio_dir.mkdir(parents=True, exist_ok=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="secverse-unified-eval-") as temp:
        report = evaluate(args, cases, Path(temp))
    report["manifest_sha256"] = hashlib.sha256(manifest).hexdigest()
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
