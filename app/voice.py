from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from app.audio.capture import Utterance
from app.audio.medasr import MODEL_ID, MedASR
from app.audio.models import Piper, Silero, WakeWord
from app.encounters import Encounters, Reply
from app.intelligence.controller import Controller
from app.intelligence.provider import MedGemma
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
        progress("Loading local MedASR")
        self.asr = MedASR(settings)
        progress("Loading local MedGemma")
        self.intelligence = MedGemma(settings)
        self.store = Store(settings.data)
        self.encounters = Encounters(self.store, lambda _: [])
        self.controller = Controller(self.encounters, self.intelligence)

    def route(self, audio: Utterance, source: str = "microphone") -> tuple[Reply, dict]:
        if audio.truncated:
            raise ValueError("The utterance exceeded the capture limit before speech ended.")
        began = monotonic()
        self.progress("Transcribing · microphone buffering")
        output = self.asr.transcribe(audio.pcm)
        transcribed = monotonic()
        prefix = r"[,\s]+".join(map(re.escape, self.settings.wake_phrase.split()))
        text = re.sub(r"^\s*" + prefix + r"\b[\s,.!?]+", "", output.text, flags=re.I).strip()
        evidence = {
            "source": source, "captured_at": audio.captured_at, "transcribed_at": utc_now(),
            "asr": {"model": MODEL_ID, **asdict(output)},
        }
        outcome = self.controller.route(text, evidence, progress=self.progress) if text else None
        verification = outcome.reply if outcome else Reply(
            "No speech was transcribed. Check the microphone in Settings, then say one short phrase."
        )
        finished = monotonic()
        generation = outcome.generation if outcome else None
        metrics = {**evidence["asr"], "intelligence_backend": self.intelligence.backend,
                   "captured_at": evidence["captured_at"],
                   "action_plan_valid": outcome.valid if outcome else False,
                   "proposed_actions": outcome.proposed if outcome else (),
                   "handled_actions": outcome.handled if outcome else (),
                   "intelligence_ms": generation.elapsed_ms if generation else None,
                   "first_token_ms": generation.first_token_ms if generation else None,
                   "tokens_per_second": generation.tokens_per_second if generation else None,
                   "capture_to_reply_ms": (
            round((finished - audio.speech_end_tick) * 1000) if audio.speech_end_tick is not None else None),
                   "route_ms": round((finished - began) * 1000),
                   "clinical_and_store_ms": round((finished - transcribed) * 1000)}
        return verification, metrics

    def close(self) -> None:
        self.intelligence.close()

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
