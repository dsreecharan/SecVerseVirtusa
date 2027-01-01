from __future__ import annotations

import gc
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from app.audio.capture import Utterance
from app.audio.models import Piper, Silero, WakeWord, Whisper, extract_wake_command
from app.clinical.models import ClinicalModels
from app.encounters import Encounters, Reply, parse_intent
from app.reporting import Export, generate, verify_export
from app.settings import Settings
from app.storage import Store, utc_now


class VoiceService:
    def __init__(self, settings: Settings, progress=lambda _: None, *, defer_clinical: bool = False):
        self.settings = settings
        self.progress = progress
        self.models: ClinicalModels | None = None
        self._clinical_ready = Event()
        self._clinical_error: str | None = None
        self._closing = Event()
        self.store = Store(settings.data)
        self.encounters = Encounters(self.store, self._extract)

        progress("Loading speech and audio models")
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-init") as pool:
            whisper_future = pool.submit(Whisper, settings)
            self.piper = Piper(settings)
            self.wake = WakeWord(settings)
            self.vad = Silero(settings)
            self.whisper = whisper_future.result()

        if defer_clinical:
            self._clinical_thread: Thread | None = Thread(
                target=self._load_clinical_background, daemon=True, name="clinical-ner-init"
            )
            self._clinical_thread.start()
        else:
            self._load_clinical_sync()

    def _load_clinical_sync(self) -> None:
        self.progress("Loading four local clinical models")
        self.models = ClinicalModels(self.settings)
        self._clinical_ready.set()

    def _load_clinical_background(self) -> None:
        try:
            if not self._closing.is_set():
                self.models = ClinicalModels(self.settings)
        except Exception as error:
            self._clinical_error = f"{type(error).__name__}: {error}"
        finally:
            self._clinical_ready.set()

    def wait_clinical(self, timeout: float | None = None) -> str:
        self._clinical_ready.wait(timeout=timeout)
        if self.models is None:
            return self._clinical_error or "Deterministic rules only (low-memory fallback)"
        loaded = len(self.models.pipelines) + (1 if self.models.findings is not None else 0)
        dev = getattr(self.models, "device", "cpu").upper()
        if self.models.load_warnings:
            return f"{loaded}/4 clinical NER models ({dev}) · rules fallback"
        return f"4 local models / {dev}"

    def hardware_summary(self) -> dict:
        clinical = (
            self.wait_clinical(0)
            if self._clinical_ready.is_set()
            else "Warming 4 local NER models in background"
        )
        vad_provider = getattr(self.vad, "provider", "CPU")
        audio = (
            f"Piper, openWakeWord / CPU · Silero / {vad_provider}"
            if vad_provider != "CPU"
            else "Piper, openWakeWord and Silero / CPU"
        )
        notes = []
        if self.whisper.fallback_reason:
            notes.append(f"Whisper: {self.whisper.fallback_reason}")
        if self.models is not None and getattr(self.models, "gpu_note", ""):
            notes.append(self.models.gpu_note)
        return {
            "execution_mode": self.settings.execution_mode,
            "whisper": f"{self.whisper.device} / {self.whisper.compute}",
            "clinical": clinical,
            "audio": audio,
            "fallback": self.whisper.fallback_reason,
            "note": " · ".join(notes),
        }

    def set_execution_mode(self, new_settings: Settings, progress=None) -> dict:
        """Reconfigure Whisper, VAD, and Clinical NER between 'both', 'gpu', and 'cpu' modes."""
        notify = progress or self.progress
        self.settings = new_settings
        asr_dev = new_settings.asr_device

        need_whisper_reload = (
            (asr_dev == "cpu" and self.whisper.device != "cpu")
            or (asr_dev != "cpu" and self.whisper.device != "cuda")
        )
        if need_whisper_reload:
            notify(f"Loading Whisper on {asr_dev.upper()}…")
            old_whisper = self.whisper
            self.whisper = None
            del old_whisper
            gc.collect()
            try:
                self.whisper = Whisper(new_settings)
            except (RuntimeError, ValueError, OSError) as error:
                self.whisper = Whisper(replace(new_settings, asr_device="cpu"))
                self.whisper.fallback_reason = str(error)

        import onnxruntime as ort
        import torch

        has_ort_cuda = "CUDAExecutionProvider" in ort.get_available_providers()
        target_vad_provider = "CUDA" if (new_settings.execution_mode == "gpu" and has_ort_cuda) else "CPU"
        if getattr(self.vad, "provider", "CPU") != target_vad_provider:
            self.vad = Silero(new_settings)

        self._clinical_ready.wait(timeout=30.0)
        if self.models is not None:
            want_clinical_cuda = new_settings.execution_mode == "gpu" and torch.cuda.is_available()
            target_clinical_dev = "cuda" if want_clinical_cuda else "cpu"
            if getattr(self.models, "device", "cpu") != target_clinical_dev:
                notify(f"Moving clinical NER models to {target_clinical_dev.upper()}…")
                old_models = self.models
                self.models = None
                del old_models
                gc.collect()
                self.models = ClinicalModels(new_settings)
            else:
                self.models.gpu_note = (
                    "Clinical NER running on CPU (PyTorch CPU runtime installed)"
                    if new_settings.execution_mode == "gpu" and not torch.cuda.is_available()
                    else ""
                )
        return self.hardware_summary()

    def _extract(self, text: str):
        if parse_intent(text):
            return []
        if not self._clinical_ready.is_set():
            self._clinical_ready.wait(timeout=15.0)
        if self.models is None:
            return []
        return self.models.extract(text)

    def route(self, audio: Utterance, source: str = "microphone",
              pre_transcribed: tuple | None = None) -> tuple[Reply, dict]:
        from app.clinical.language import normalize_ems_transcript

        if audio.truncated:
            raise ValueError("The utterance exceeded the capture limit before speech ended.")
        began = monotonic()
        if pre_transcribed is not None:
            output, extracted = pre_transcribed
        else:
            self.progress("Transcribing · microphone buffering")
            output = self.whisper.transcribe(audio.pcm)
            _, extracted = extract_wake_command(output.text, self.settings.wake_phrase)
        text = normalize_ems_transcript(extracted)
        transcribed = monotonic()
        asr_meta = {"model": "deepdml/faster-whisper-large-v3-turbo-ct2", **asdict(output)}
        if text != extracted:
            asr_meta["raw_text"] = extracted
            asr_meta["normalized_text"] = text
        evidence = {
            "source": source, "captured_at": audio.captured_at, "transcribed_at": utc_now(),
            "asr": asr_meta,
        }
        verification = self.encounters.handle(text, evidence) if text else Reply("Please state the command or details.")
        if verification.operation == "closed" and self.models is not None:
            self.models.clear_cached_transcript()
        finished = monotonic()
        metrics = {**evidence["asr"], "captured_at": evidence["captured_at"],
                   "capture_to_reply_ms": (
            round((finished - audio.speech_end_tick) * 1000) if audio.speech_end_tick is not None else None),
                   "route_ms": round((finished - began) * 1000),
                   "clinical_and_store_ms": round((finished - transcribed) * 1000)}
        return verification, metrics

    def close(self) -> None:
        self._closing.set()
        thread = getattr(self, "_clinical_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        if getattr(self, "whisper", None) is not None and hasattr(self.whisper, "model"):
            del self.whisper.model
        if self.models is not None:
            self.models.clear_cached_transcript()
        for attr in ("whisper", "models", "vad", "wake", "piper"):
            if hasattr(self, attr):
                setattr(self, attr, None)
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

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
