from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path
from time import perf_counter

import numpy as np

from app.audio.capture import CHUNK, Frame, Segmenter
from app.audio.models import RATE, extract_wake_command, uses_native_wake_model
from app.reporting import verify_export
from app.settings import Settings
from app.storage import Store, utc_now
from app.voice import VoiceService


def encounter_self_test(settings: Settings) -> dict:
    began = perf_counter()
    with tempfile.TemporaryDirectory(prefix="secverse-qualification-") as directory:
        service = VoiceService(replace(settings, data=Path(directory)))
        startup = perf_counter() - began
        wake_sample = np.concatenate((np.zeros(RATE, dtype=np.int16), service.piper.sample(settings.wake_phrase),
                                      np.zeros(RATE, dtype=np.int16)))
        if uses_native_wake_model(settings):
            wake = max(service.wake.score(wake_sample[index:index + CHUNK])
                       for index in range(0, len(wake_sample) - CHUNK + 1, CHUNK))
        else:
            wake_transcript = service.whisper.transcribe(wake_sample).text
            matched, _ = extract_wake_command(wake_transcript, settings.wake_phrase)
            wake = 1.0 if matched else 0.0
        segmenter = Segmenter(service.vad, settings.silence_seconds)
        transcripts = []
        for text in ("Start a patient record.", "At fourteen ten a splint was applied.", "Confirm that entry.",
                     "Aspirin was administered by mouth.", "Correction, the dose was fifty milligrams.",
                     "Confirm that entry.", "Finish the encounter.", "Confirm close."):
            segmenter.reset()
            pcm = np.concatenate((np.zeros(RATE // 5, dtype=np.int16), service.piper.sample(text),
                                  np.zeros(RATE * 2, dtype=np.int16)))
            utterance = next((result for index in range(0, len(pcm), CHUNK)
                              if (result := segmenter.feed(Frame(pcm[index:index + CHUNK], utc_now())))), None)
            if utterance is None:
                raise RuntimeError(f"VAD failed to segment self-test turn {len(transcripts) + 1}")
            reply, evidence = service.route(utterance, "synthetic_audio")
            transcripts.append({"reference": text, "asr": evidence["text"], "reply": reply.text,
                                "ms": evidence["route_ms"]})
            if reply.text:
                service.piper.reply_wave_bytes(reply.text)
        record = service.encounters.current()
        if record is None:
            raise RuntimeError("The synthetic self-test did not open an encounter")
        began_export = perf_counter()
        report = service.export()
        export_ms = round((perf_counter() - began_export) * 1000)
        reopened = Store(Path(directory))
        audit = reopened.audit(record["id"])
        contents = json.loads((report.folder / "encounter.json").read_text(encoding="utf-8"))
        checks = {
            "wake_score": wake >= settings.wake_threshold,
            "closed": record["status"] == "closed",
            "procedure_verified": any(item["kind"] == "procedure" and item["verification"] == "confirmed"
                                      for item in record["events"]),
            "medication_correction_verified": any(item["kind"] == "medication" and item.get("supersedes") and
                                                  item["verification"] == "confirmed" and
                                                  item["fields"].get("dose") == "50" for item in record["events"]),
            "export_integrity": verify_export(report.folder, audit[-1]["details"]["sha256"]),
            "round_trip": contents["encounter"]["events"] == record["events"],
            "database_recovery": reopened.integrity() == "ok" and reopened.get(record["id"])["status"] == "closed",
        }
        return {"ok": all(checks.values()), "checks": checks, "transcripts": transcripts,
                "startup_seconds": round(startup, 2), "export_ms": export_ms,
                "provider": f"{service.whisper.device} / {service.whisper.compute}"}
