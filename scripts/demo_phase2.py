from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from time import perf_counter

import numpy as np

from app.audio.models import RATE, extract_wake_command, uses_native_wake_model
from app.diagnostics import block_python_network
from app.settings import Settings
from app.simulator import measurements
from app.voice import VoiceService
from scripts.demo import local_sample, segment

SCENARIO = (
    "Start a patient record.",
    "Patient age is 44 years.",
    "Confirm that entry.",
    "Incident: patient fell from a bicycle.",
    "Confirm that entry.",
    "No known allergies.",
    "Confirm that entry.",
    "Connect simulator.",
    "Patient reports severe pain in the left shoulder and mild pain in the right wrist.",
    "Read back pending entries.",
    "Confirm that entry.",
    "Confirm that entry.",
    "At 14:10, a splint was applied to the right wrist.",
    "Confirm that entry.",
    "At 14:12, aspirin was administered by mouth.",
    "Correction, the dose was 50 milligrams.",
    "Confirm that entry.",
    "The left shoulder pain is getting worse.",
    "Confirm that entry.",
    "Five minutes after the previous intervention, the patient reported dizziness.",
    "Confirm that entry.",
    "The responder reported a suspected adverse reaction with dizziness after aspirin.",
    "Leave that pending.",
    "Heart rate is 102 beats per minute.",
    "Confirm that entry.",
    "Read back pending entries.",
    "Disconnect simulator.",
    "Finish the encounter.",
    "Confirm close.",
)
V1_SCENARIO = (
    *SCENARIO[:3],
    "Patient name is Jordan Vale.",
    "Confirm that entry.",
    *SCENARIO[3:7],
    "Enable the simulator.",
    *SCENARIO[8:26],
    "Give me the patient summary.",
    "Disable the simulator.",
    *SCENARIO[27:],
)


def run(directory: Path, *, release: bool = False, audio_directory: Path | None = None):
    settings = replace(Settings.local(), data=directory / "data", simulator_scenario="changing-readings")
    service = VoiceService(settings, lambda stage: print(stage, flush=True))
    if service.encounters.active_id:
        raise ValueError("This demonstration directory already contains an open encounter.")
    folder = audio_directory or directory / "recordings"
    folder.mkdir(parents=True, exist_ok=True)
    voice = np.concatenate((np.zeros(RATE, dtype=np.int16), service.piper.sample(settings.wake_phrase),
                            np.zeros(RATE, dtype=np.int16)))
    if uses_native_wake_model(settings):
        wake_score = max(service.wake.score(voice[pos:pos + 1280]) for pos in range(0, len(voice) - 1279, 1280))
        if wake_score < settings.wake_threshold:
            raise RuntimeError("The local wake-word model did not detect the demonstration phrase.")
    else:
        transcript = service.whisper.transcribe(voice).text
        matched, _ = extract_wake_command(transcript, settings.wake_phrase)
        if not matched:
            raise RuntimeError(f"Did not detect wake phrase {settings.wake_phrase!r}: {transcript!r}")
    timing = []
    scenario = V1_SCENARIO if release else SCENARIO
    measurement_turns = {index + (2 if release else 0): step for index, step in {8: 0, 18: 2, 20: 3, 25: 4}.items()}
    for index, text in enumerate(scenario, 1):
        audio = segment(service, local_sample(service, folder, index, text))
        reply, evidence = service.route(audio, "synthetic_audio")
        if index in measurement_turns:
            service.encounters.add_measurements(measurements(measurement_turns[index], settings.simulator_scenario))
        began = perf_counter()
        if reply.text:
            service.piper.reply_wave_bytes(reply.text)
        tts = round((perf_counter() - began) * 1000)
        timing.append({"turn": index, "input": text, "transcript": evidence["text"], "reply": reply.text,
                       "asr_ms": evidence["elapsed_ms"], "clinical_and_store_ms": evidence["clinical_and_store_ms"],
                       "route_ms": evidence["route_ms"], "tts_generation_ms": tts})
        print(f"{index:02d} {evidence['text']}  ->  {reply.text}", flush=True)

    record = service.encounters.current()
    if not record or record["status"] != "closed":
        raise RuntimeError("The recorded synthetic utterances did not close an encounter.")
    events = record["events"]
    checks = {
        "wake_detection": wake_score >= settings.wake_threshold,
        "patient_details": record["patient"].get("age") == "44",
        "incident_and_allergy": {"incident", "allergies"}.issubset(
            event["fields"].get("category") for event in events if event["verification"] == "confirmed"),
        "paired_anatomical_findings": {"left shoulder pain", "right wrist pain"}.issubset(
            event["label"].casefold() for event in events if event["verification"] == "confirmed"),
        "simulated_signal_loss": any(event.get("simulation", {}).get("signal_quality") == "weak" for event in events),
        "recorded_procedure": any(event["kind"] == "procedure" and event["verification"] == "confirmed" for event in events),
        "confirmed_corrected_dose": any(event["kind"] == "medication" and event.get("supersedes")
                                        and event["verification"] == "confirmed" for event in events),
        "clinical_reassessment": any(item["type"] == "reassesses" for event in events for item in event.get("relationships", ())),
        "supported_relative_time": any(event.get("clinical_time") == "14:17" for event in events if event.get("related_event_id")),
        "suspected_reaction_deferred": any(event["fields"].get("category") == "reaction" and
                                           event["assertion"] == "uncertain" and event["verification"] == "deferred"
                                           for event in events),
        "simulator_independent": not record["simulator_connected"],
        "audit_verified": bool(service.store.audit(record["id"])),
    }
    export = service.export()
    checks["draft_handover_and_exports"] = export.status == "DRAFT / UNRESOLVED" and all(
        (export.folder / filename).is_file() for filename in ("handover.pdf", "encounter.json", "fhir-lite.json"))
    if release:
        checks["spoken_name"] = record["patient"].get("name", "").casefold() == "jordan vale"
        checks["spoken_summary"] = any(turn["reply"].endswith("entries await verification.") for turn in timing)
    result = {"checks": checks, "provider": f"{service.whisper.device} / {service.whisper.compute}",
              "wake_score": wake_score, "output": str(export.folder), "turns": timing}
    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "turns"}, indent=2), flush=True)
    if not all(checks.values()):
        raise RuntimeError("The Phase II demonstration did not meet all outcome checks")
    return export


def main():
    parser = argparse.ArgumentParser(description="Run the synthetic Phase II transport demonstration offline")
    parser.add_argument("--output", type=Path, default=Path("data/phase2/competition-demo"))
    parser.add_argument("--audio-dir", type=Path, help="Reuse WAVs from a previous synthetic run")
    parser.add_argument("--v1", action="store_true", help="Run the Windows V1.0 judging scenario")
    args = parser.parse_args()
    block_python_network()
    run(args.output.resolve(), release=args.v1, audio_directory=args.audio_dir)


if __name__ == "__main__":
    main()
