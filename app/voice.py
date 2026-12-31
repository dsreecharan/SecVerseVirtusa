from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from app.audio.capture import Utterance
from app.audio.models import Piper, Silero, WakeWord, Whisper
from app.clinical.models import ClinicalModels
from app.encounters import Encounters, Reply
from app.reporting import Export, generate, verify_export
from app.settings import Settings
from app.storage import Store, utc_now


class VoiceService:
    def __init__(self, settings: Settings, progress=lambda _: None):
        self.settings = settings
        self.progress = progress
        progress("Loading local audio models")
        self.piper = Piper(settings)
        self.wake = WakeWord(settings)
        self.vad = Silero(settings)
        self.whisper = Whisper(settings)
        self.whisper.transcribe(self.piper.sample("SecVerse is ready."))
        progress("Loading four local clinical models")
        self.models = ClinicalModels(settings)
        self.models.extract("Clinical inference startup check.")
        self.models.clear_cached_transcript()
        self.store = Store(settings.data)
        self.encounters = Encounters(self.store, self.models.extract)

    def route(self, audio: Utterance, source: str = "microphone") -> tuple[Reply, dict]:
        if audio.truncated:
            raise ValueError("The utterance exceeded the capture limit before speech ended.")
        began = monotonic()
        self.progress("Transcribing · microphone buffering")
        output = self.whisper.transcribe(audio.pcm)
        transcribed = monotonic()
        prefix = r"[,\s]+".join(map(re.escape, self.settings.wake_phrase.split()))
        text = re.sub(r"^\s*" + prefix + r"\b[\s,.!?]+", "", output.text, flags=re.I).strip()
        evidence = {
            "source": source, "captured_at": audio.captured_at, "transcribed_at": utc_now(),
            "asr": {"model": "deepdml/faster-whisper-large-v3-turbo-ct2", **asdict(output)},
        }
        verification = self.encounters.handle(text, evidence) if text else Reply("Please state the command or details.")
        if verification.operation == "closed":
            self.models.clear_cached_transcript()
        finished = monotonic()
        metrics = {**evidence["asr"], "captured_at": evidence["captured_at"],
                   "capture_to_reply_ms": (
            round((finished - audio.speech_end_tick) * 1000) if audio.speech_end_tick is not None else None),
                   "route_ms": round((finished - began) * 1000),
                   "clinical_and_store_ms": round((finished - transcribed) * 1000)}
        return verification, metrics

    def close(self) -> None:
        self.models.clear_cached_transcript()

    def export(self, encounter_id: str | None = None) -> Export:
        target = encounter_id or self.encounters.last_id
        if not target:
            raise ValueError("There is no encounter available to report.")
        return generate(self.store, target, self.settings.data / "exports")

    def report_path(self, encounter_id: str) -> Path | None:
        audit = self.store.audit(encounter_id)
        last = next((item for item in reversed(audit)
                     if item["action"] in {"report_exported", "entry_manually_edited", "entry_manually_deleted"}), None)
        if last and last["action"] == "report_exported":
            path = self.settings.data / "exports" / last["details"]["report_id"] / "handover.pdf"
            if not path.parent.is_dir():
                return None
            hashes = last["details"].get("sha256")
            if hashes and not verify_export(path.parent, hashes):
                raise ValueError("The saved handover files failed the export integrity check.")
            return path if path.is_file() else None
        return None
