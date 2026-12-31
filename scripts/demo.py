from __future__ import annotations

import argparse
import hashlib
import json
import wave
from dataclasses import replace
from pathlib import Path
from time import monotonic, perf_counter, sleep

import numpy as np

from app.audio.capture import Frame, Segmenter, Utterance
from app.audio.models import RATE, extract_wake_command, uses_native_wake_model
from app.diagnostics import block_python_network
from app.settings import Settings
from app.simulator import measurements
from app.storage import utc_now
from app.voice import VoiceService

STEPS = (
    "Start a new encounter.",
    "The patient reports left shoulder pain.",
    "Read back pending entries.",
    "Confirm that entry.",
    "Connect simulator.",
    "Aspirin was administered by mouth.",
    "Read back pending entries.",
    "Correction, the dose was 50 milligrams.",
    "Confirm that entry.",
    "At 14:10, a splint was applied.",
    "Read back pending entries.",
    "Confirm that entry.",
    "Five minutes later, the patient says breathing is easier.",
    "Confirm that entry.",
    "No chest pain.",
    "Read back pending entries.",
    "Confirm that entry.",
    "Disconnect simulator.",
    "Close encounter.",
    "Confirm close.",
)


def local_sample(service: VoiceService, folder: Path, index: int, text: str) -> np.ndarray:
    fingerprint = hashlib.sha256(text.encode()).hexdigest()[:8]
    path = folder / f"step-{index:02}-{fingerprint}.wav"
    if not path.exists():
        pcm = service.piper.sample(text)
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            wav.writeframes(pcm.astype("<i2").tobytes())
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
            raise ValueError(f"Expected mono 16-kHz PCM audio in {path}")
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")


def segment(service: VoiceService, sample: np.ndarray, *, realtime: bool = False) -> Utterance:
    detector = Segmenter(service.vad, service.settings.silence_seconds)
    samples = np.concatenate((np.zeros(3200, dtype=np.int16), sample, np.zeros(24000, dtype=np.int16)))
    began = monotonic()
    for start in range(0, samples.size, 1280):
        if realtime:
            delay = began + min(start + 1280, samples.size) / RATE - monotonic()
            if delay > 0:
                sleep(delay)
        utterance = detector.feed(Frame(samples[start:start + 1280], utc_now(),
                                        received_tick=monotonic() if realtime else None))
        if utterance:
            return utterance
    raise RuntimeError("Silero did not segment the synthetic utterance")


def run(directory: Path) -> Path:
    settings = replace(Settings.local(), data=directory / "data")
    clip_directory = directory / "recordings"
    clip_directory.mkdir(parents=True, exist_ok=True)
    service = VoiceService(settings, lambda stage: print(stage, flush=True))
    if service.encounters.active_id:
        raise RuntimeError("The demo directory contains an open encounter. Choose a fresh output directory.")
    started = perf_counter()
    wake = np.concatenate((np.zeros(RATE, dtype=np.int16), service.piper.sample(settings.wake_phrase),
                           np.zeros(RATE, dtype=np.int16)))
    if uses_native_wake_model(settings):
        score = max(service.wake.score(wake[i:i + 1280]) for i in range(0, wake.size - 1279, 1280))
        if score < settings.wake_threshold:
            raise RuntimeError("openWakeWord did not detect the synthetic activation phrase")
        print(f"Detected the synthetic wake phrase (score {score:.3f})", flush=True)
    else:
        transcript = service.whisper.transcribe(wake).text
        matched, _ = extract_wake_command(transcript, settings.wake_phrase)
        if not matched:
            raise RuntimeError(f"Did not detect wake phrase {settings.wake_phrase!r}: {transcript!r}")
        print(f"Detected the synthetic wake phrase ({transcript!r})", flush=True)
    for index, text in enumerate(STEPS, 1):
        spoken = segment(service, local_sample(service, clip_directory, index, text))
        reply, evidence = service.route(spoken, "synthetic_audio")
        print(f"{index:02}  {evidence['text']}  |  {evidence['device']}  |  {evidence['elapsed_ms']} ms", flush=True)
        print(f"    {reply.text}", flush=True)
        if index == 5:
            service.encounters.add_measurements(measurements(0))
        if index == 11:
            service.encounters.add_measurements(measurements(1))
    record = service.encounters.current()
    if not record or record["status"] != "closed":
        raise RuntimeError("The synthetic encounter did not close through ASR")
    events = record["events"]
    checks = {
        "reported_findings": any(item["kind"] in {"finding", "observation"} for item in events),
        "negation": any(item["assertion"] == "negated" for item in events),
        "verified_corrected_medication": any(item["kind"] == "medication" and item.get("supersedes")
                                             and item["verification"] == "confirmed" for item in events),
        "simulator": any(item.get("simulation", {}).get("valid") for item in events),
        "reported_intervention": any(item["kind"] == "procedure" for item in events),
        "stated_and_relative_times": any(item.get("clinical_time") == "14:10" for item in events)
                                     and any(item.get("clinical_time") == "14:15" and item.get("related_event_id")
                                             for item in events),
        "commands_kept_out_of_clinical_notes": all("pending entries" not in item["text"].casefold() for item in events),
        "audit_and_recovery": bool(service.store.audit(record["id"])) and service.store.integrity() == "ok",
    }
    report = service.export()
    print(json.dumps({"checks": checks, "duration_seconds": round(perf_counter() - started, 2),
                      "status": report.status, "output": str(report.folder)}, indent=2), flush=True)
    if not all(checks.values()):
        raise RuntimeError("The synthetic encounter reached handover but missed one or more expected assertions")
    return report.folder


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a repeatable SecVerse demo through real local models")
    parser.add_argument("--output", type=Path, default=Path("data") / "demo")
    parser.add_argument("--block-network", action="store_true")
    args = parser.parse_args()
    if args.block_network:
        block_python_network()
    run(args.output.resolve())


if __name__ == "__main__":
    main()
