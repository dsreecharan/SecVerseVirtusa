from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import psutil
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from app.diagnostics import block_python_network
from app.encounters import Encounters
from app.settings import Settings
from app.simulator import measurements
from app.storage import Store
from app.ui import Window
from app.voice import VoiceService
from scripts.demo import local_sample, segment
from scripts.phase2_eval import Memory, distribution

INTRO = ("Start a patient record.", "Incident, the patient fell from a bicycle.", "Confirm that entry.",
         "Enable the simulator.", "At fourteen ten a splint was applied to the right wrist.", "Confirm that entry.",
         "At fourteen twelve aspirin was administered by mouth.", "Correction, the dose was fifty milligrams.",
         "Confirm that entry.", "Patient reports severe pain in the left shoulder.", "Confirm that entry.")
SERIES = ("Heart rate is 102 beats per minute.", "Confirm that entry.", "The left shoulder pain is getting worse.",
          "Confirm that entry.", "Temperature is 102.", "Leave that pending.",
          "Disable the simulator.", "Enable the simulator.")
EXIT = ("Read back pending entries.", "Give me the patient summary.", "Finish the encounter.", "Confirm close.")


class Signals(QObject):
    snapshot = Signal(object)
    finished = Signal(object)


def exercise(directory: Path, duration: float, signals: Signals) -> dict:
    settings = replace(Settings.local(), data=directory / "data", simulator_scenario="changing-readings")
    clips = directory / "recordings"
    clips.mkdir(exist_ok=True)
    process = psutil.Process()
    with Memory() as memory:
        began = monotonic()
        service = VoiceService(settings)
        startup = monotonic() - began
        transcripts, errors, usage = [], [], []
        step, recovered, injected_gap, lost = 0, False, False, 0
        if service.encounters.active_id:
            raise ValueError("Use a fresh directory for the stability run")

        def route(text):
            nonlocal lost
            sample = local_sample(service, clips, (INTRO + SERIES + EXIT).index(text), text)
            try:
                reply, details = service.route(segment(service, sample, realtime=True), "synthetic_audio")
            except RuntimeError as error:
                errors.append(str(error))
                lost += 1
                return
            began_reply = monotonic()
            if reply.text:
                service.piper.reply_wave_bytes(reply.text)
            latency = details["capture_to_reply_ms"] + (monotonic() - began_reply) * 1000
            transcripts.append({"reference": text, "text": details["text"], "ms": round(latency),
                                "response": reply.text, "operation": reply.operation})
            signals.snapshot.emit(service.encounters.current())

        for phrase in INTRO:
            route(phrase)
        started = monotonic()
        next_sample = next_turn = started
        turn_interval = 12 if duration >= 120 else 4
        turn = 0
        while (elapsed := monotonic() - started) < duration:
            if not recovered and elapsed >= duration / 2:
                identifier = service.encounters.active_id
                revision = service.encounters.current()["revision"]
                service.store = Store(settings.data)
                service.encounters = Encounters(service.store, service.models.extract)
                recovered = service.encounters.active_id == identifier and service.encounters.current()["revision"] == revision
                service.encounters.log_audio_failure("injected discontinuity for synthetic qualification")
                injected_gap = True
            if monotonic() >= next_sample:
                active = service.encounters.active()
                if active and active["simulator_connected"]:
                    service.encounters.add_measurements(measurements(step, settings.simulator_scenario))
                    step += 1
                next_sample += turn_interval
                usage.append({"elapsed_s": round(elapsed), "rss_mib": round(process.memory_info().rss / 2**20, 1),
                              "db_bytes": service.store.path.stat().st_size})
                signals.snapshot.emit(service.encounters.current())
            if monotonic() >= next_turn:
                route(SERIES[turn % len(SERIES)])
                turn += 1
                next_turn += turn_interval
            sleep(0.04)
        transport = monotonic() - started
        for phrase in EXIT:
            route(phrase)
        record = service.encounters.current()
        began_pdf = monotonic()
        report = service.export()
        export_ms = round((monotonic() - began_pdf) * 1000)
        entries = record["events"]
        reopened = Store(settings.data)
        audit = reopened.audit(record["id"])
        row = {
            "transport_seconds": round(transport, 1), "startup_seconds": round(startup, 2),
            "device_batches": step, "entries": len(entries), "audio_turns": len(transcripts),
            "latency": distribution([item["ms"] for item in transcripts]),
            "resource_samples": usage, "audio": transcripts, "lost_segments": lost, "audio_errors": errors,
            "audit_entries": len(audit), "export_ms": export_ms, "export": str(report.folder),
            "checks": {"closed": record["status"] == "closed",
                       "offline_model_turns": bool(transcripts),
                       "restart_recovered_encounter": recovered,
                       "interruption_audited": injected_gap and any(item["action"] == "audio_capture_interrupted" for item in audit),
                       "simulator_reconnected": sum(item["action"] == "simulator_connected" for item in audit) > 1,
                       "drafts_retained": any(item["verification"] == "deferred" for item in entries),
                       "corrected_dose_verified": any(item.get("supersedes") and item["verification"] == "confirmed"
                                                      for item in entries),
                       "pdf_exists": (report.folder / "handover.pdf").is_file(),
                       "sqlite_integrity": reopened.integrity() == "ok",
                       "no_lost_audio_segments": lost == 0},
            **memory.summary(),
        }
    return row


def main():
    parser = argparse.ArgumentParser(description="Run a real-time synthetic transport and sample Windows UI responsiveness")
    parser.add_argument("--duration-seconds", type=float, default=1800)
    parser.add_argument("--output", type=Path, default=Path("data/phase3/stability"))
    args = parser.parse_args()
    if args.duration_seconds < 15:
        parser.error("Use at least 15 seconds")
    block_python_network()
    args.output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    with tempfile.TemporaryDirectory(prefix="secverse-stability-ui-") as scratch:
        view = Window(replace(Settings.local(), data=Path(scratch)), listen=False, start_worker=False)
        view.resize(980, 690)
        view.show()
        signals = Signals()
        signals.snapshot.connect(view.update_snapshot)
        intervals = []
        tick = monotonic()

        def heartbeat():
            nonlocal tick
            now = monotonic()
            intervals.append(round((now - tick) * 1000))
            tick = now

        timer = QTimer()
        timer.timeout.connect(heartbeat)
        timer.start(100)
        result = {}

        def done(row):
            result.update(row)
            app.quit()

        signals.finished.connect(done)

        def run():
            try:
                signals.finished.emit(exercise(args.output.resolve(), args.duration_seconds, signals))
            except Exception as error:
                signals.finished.emit({"error": f"{type(error).__name__}: {error}"})

        thread = Thread(target=run)
        thread.start()
        app.exec()
        thread.join()
        if intervals:
            result["ui_timer"] = {**distribution(intervals), "maximum_ms": max(intervals),
                                  "target_interval_ms": 100}
        (args.output / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
        print(json.dumps({key: value for key, value in result.items() if key not in {"audio", "resource_samples"}}, indent=2))
        if not result.get("checks") or not all(result["checks"].values()):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
