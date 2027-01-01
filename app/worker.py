from __future__ import annotations

from collections import deque
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from time import monotonic

import numpy as np
import sqlite3
import sounddevice as sd
from PySide6.QtCore import QThread, Signal

from app.audio.capture import CHUNK, Capture, Frame, Segmenter, Utterance, is_headphone_output
from app.audio.models import RATE, extract_wake_command, play_chime, uses_native_wake_model
from app.audio.processing import MicrophoneProcessing
from app.diagnostics import machine
from app.encounters import ReviewTarget
from app.settings import Settings, execution_mode_asr_device
from app.simulator import measurements
from app.storage import utc_now
from app.voice import VoiceService


_CLINICAL_OR_COMMAND_HINT = (
    "confirm", "skip", "cancel", "reject", "defer", "correct", "fix", "replace",
    "change", "edit", "modify", "update", "entry", "entries", "previous", "latest",
    "medication", "medicine", "reading", "measurement", "left", "right", "bilateral",
    "vitals", "vital", "monitor", "simulator", "check", "connect",
    "read", "close", "finish", "end", "open", "start", "new", "pause", "resume",
    "export", "report", "print", "summary", "standby", "blood", "pressure", "heart",
    "pulse", "spo2", "oxygen", "saturation", "respiratory", "temp", "temperature",
    "pain", "gcs", "glasgow", "glucose", "weight", "mg", "mcg", "ml", "mmhg",
    "bpm", "iv", "io", "oral", "orally", "intranasal", "intravenous", "intraosseous",
    "tourniquet", "splint", "airway", "intubation", "decompression", "bandage",
    "epinephrine", "adrenaline", "noradrenaline", "aspirin", "naloxone", "narcan",
    "midazolam", "fentanyl", "morphine", "ondansetron", "albuterol", "salbutamol",
    "nitroglycerin", "sorbitrate", "lidocaine", "lignocaine", "paracetamol", "dolo",
    "crocin", "calpol", "combiflam", "meftal", "emeset", "augmentin", "azithral",
    "monocef", "taxim", "pantoprazole", "pantop", "pantocid", "furosemide", "lasix",
    "avil", "asthalin", "deriphyllin", "ecosprin", "clopidogrel", "penicillin", "sulfa",
    "venflon", "grbs", "rbs", "cbg", "bp", "done", "put", "percentage", "collar",
    "nebulization", "nebulisation", "allergy", "allergies", "allergic", "anaphylaxis",
    "chest", "shoulder", "leg", "arm", "wrist", "ankle", "head", "neck", "patient",
    "incident", "accident", "fell", "fall", "age", "name", "bleeding", "breathing",
    "seizure", "fits", "snakebite", "poisoning", "vomiting", "diarrhea", "fever",
    "giddiness", "shock", "fracture", "asthma", "unconscious", "unresponsive", "hives", "rash",
)


def _is_clinical_or_command_text(text: str) -> bool:
    lowered = " ".join((text or "").casefold().split())
    if not lowered:
        return False
    if any(ch.isdigit() for ch in lowered):
        return True
    words = {w.strip(".,!?;:\"'()-") for w in lowered.split()}
    return any(hint in words for hint in _CLINICAL_OR_COMMAND_HINT)


class Worker(QThread):
    state = Signal(str)
    ready = Signal(dict)
    clinical_status = Signal(str)
    problem = Signal(str)
    level = Signal(int)
    output_level = Signal(int)
    partial_transcript = Signal(str)
    wake_detected = Signal()
    snapshot = Signal(object)
    simulator_preview = Signal(object)
    records = Signal(list)
    transcript = Signal(dict)
    response = Signal(str)
    report = Signal(object)
    export_failed = Signal(str)
    print_report = Signal(str)
    diagnostics = Signal(dict)
    history = Signal(dict, list, object)
    manual_preview = Signal(object)
    manual_saved = Signal(dict, str)
    entry_deleted = Signal(dict)
    manual_error = Signal(object, str)
    playback_timing = Signal(float)

    def __init__(self, settings: Settings, listen: bool, demonstration: bool = False):
        super().__init__()
        self.settings = settings
        self.listen = listen
        self.demonstration = demonstration
        self.commands = Queue()
        self.stop = Event()
        self.capture = None
        self.current = None
        self.segmenter = None
        self.standby_segmenter = None
        self.listening_until = 0.0
        self.mic_retry_at = 0.0
        self.measure_at = 0.0
        self.measure_step = 0
        self.measure_key = None
        self.preview_samples = None
        self.last_problem = ""
        self.print_in_progress = False
        self.pending_voice = ""
        self.pending_review = None
        self.coalesced_voice = False
        self.repeat_after_loss = False
        self.playback_cancel = Event()
        self.microphone_processing = None
        self.pending_speech_end = None
        self.continuous_conversation = settings.continuous_conversation
        self.barge_in_enabled = settings.barge_in
        self.bystander_filter = settings.bystander_filter
        self.responder_rms = 0.0
        self._active_voice_session = False
        self._voice_standby_pending = False
        self._fast_partial_enabled = False
        self._partial_next_at = 0.0
        self._last_partial = ""

    def interrupt_playback(self) -> None:
        self.playback_cancel.set()

    def submit(self, operation: str, value=None) -> None:
        self.commands.put((operation, value))

    def run(self) -> None:
        try:
            self.service = VoiceService(self.settings, self.state.emit, defer_clinical=True)
            self.segmenter = Segmenter(
                self.service.vad,
                self.settings.silence_seconds,
                onset_frames=1,
                start_threshold=0.52,
                sustain_threshold=0.36,
                min_voiced_frames=2,
                min_rms=50.0,
                adaptive_snr=1.22,
                max_seconds=30.0,
                long_silence_seconds=self.settings.long_silence_seconds,
                long_utterance_seconds=1.8,
                spectral_guard=True,
            )
            self._fast_partial_enabled = False
            self.standby_segmenter = Segmenter(
                self.service.vad,
                min(0.42, self.settings.silence_seconds),
                onset_frames=1,
                start_threshold=0.54,
                sustain_threshold=0.38,
                min_voiced_frames=3,
                min_rms=50.0,
                adaptive_snr=1.20,
                max_seconds=4.5,
                emit_on_limit=True,
                spectral_guard=True,
            )
            if self.settings.noise_suppression:
                self.microphone_processing = MicrophoneProcessing()
            self.ready.emit(self.service.hardware_summary())
            self.publish()
            self.diagnostics.emit(machine())
            self.state.emit("Wake-word listening" if self.listen else "Microphone off")
            notified_clinical = False
            while not self.stop.is_set():
                if not notified_clinical and self.service._clinical_ready.is_set():
                    notified_clinical = True
                    self.clinical_status.emit(self.service.wait_clinical(0))
                self.check_command()
                self.simulate()
                self.read_microphone()
                self.play_when_idle()
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.state.emit("Runtime unavailable")
        finally:
            self.close_capture()
            if hasattr(self, "service"):
                self.service.close()

    def close_capture(self) -> None:
        if self.capture is not None:
            try:
                self.capture.close()
            except sd.PortAudioError as error:
                self.problem.emit(f"Microphone shutdown: {error}")
            self.capture = None

    def publish(self) -> None:
        self.current = self.service.encounters.current()
        if self.service.encounters.active_id and self.preview_samples is not None:
            self.set_simulator_preview(False)
        self.snapshot.emit(self.current)
        self.records.emit(self.service.store.records())

    def check_command(self) -> None:
        while True:
            try:
                operation, value = self.commands.get_nowait()
            except Empty:
                return
            self._handle_command(operation, value)

    def _handle_command(self, operation: str, value) -> None:
        try:
            if operation == "microphone":
                self.settings = replace(self.settings, microphone=value)
                self.close_capture()
                self.mic_retry_at = 0
            elif operation == "speaker":
                self.settings = replace(self.settings, speaker=value)
            elif operation == "toggle_mic":
                self.listen = bool(value)
                if not self.listen:
                    self.close_capture()
                    self.pending_voice = ""
                    self.pending_review = None
                    self.service.encounters.mark_readback_delivered(None)
                    self.level.emit(0)
                    self.state.emit("Microphone off")
            elif operation == "listen":
                self._active_voice_session = True
                self.arm()
            elif operation == "standby":
                self._active_voice_session = False
                self._voice_standby_pending = False
                self.standby()
            elif operation == "continuous_mode":
                self.continuous_conversation = bool(value)
                if self.continuous_conversation and self.listening_until:
                    self.arm(reset=False)
            elif operation == "barge_in":
                self.barge_in_enabled = bool(value)
            elif operation == "bystander_filter":
                self.bystander_filter = bool(value)
            elif operation == "execution_mode":
                mode = str(value).lower()
                if mode not in {"both", "gpu", "cpu"} or mode == self.settings.execution_mode:
                    self.ready.emit(self.service.hardware_summary())
                    return
                was_listening = bool(self.listening_until)
                if self.capture:
                    self.capture.stop_buffering()
                self.segmenter.reset()
                if self.standby_segmenter:
                    self.standby_segmenter.reset()
                self._clear_partial()
                updated = replace(self.settings, execution_mode=mode, asr_device=execution_mode_asr_device(mode))
                self.settings = updated
                summary = self.service.set_execution_mode(updated, self.state.emit)
                self.segmenter.vad = self.service.vad
                if self.standby_segmenter:
                    self.standby_segmenter.vad = self.service.vad
                self._fast_partial_enabled = False
                if self.capture and self.listen:
                    self.capture.resume_buffering()
                self.ready.emit(summary)
                self.clinical_status.emit(summary["clinical"])
                self.diagnostics.emit(machine())
                if not self.listen:
                    self.state.emit("Microphone off")
                elif was_listening:
                    self.arm(reset=False)
                else:
                    self.standby()
            elif operation == "diagnostics":
                report = machine()
                report["database_integrity"] = self.service.store.integrity()
                report["whisper_provider"] = f"{self.service.whisper.device} / {self.service.whisper.compute}"
                if self.capture:
                    report["active_microphone"] = self.capture.description
                self.diagnostics.emit(report)
            elif operation == "history":
                self.history.emit(self.service.store.get(value), self.service.store.audit(value),
                                  self.service.report_path(value))
            elif operation == "preview_edit":
                self.manual_preview.emit(self.service.encounters.prepare_manual_edit(value))
                return
            elif operation == "save_edit":
                workflow = self.service.encounters
                edited, replacement_id = workflow.save_manual_edit(value)
                self.discard_stale_readback(edited["id"], {identifier for identifier, _ in value.lineage})
                self.publish()
                self.manual_saved.emit(edited, replacement_id)
                return
            elif operation == "delete_entry":
                encounter_id, entry_id = value
                updated = self.service.encounters.delete_entry(encounter_id, entry_id)
                self.discard_stale_readback(encounter_id, {entry_id})
                self.publish()
                self.entry_deleted.emit(updated)
                return
            elif operation == "export":
                self.report.emit(self.service.export(value))
            elif operation == "simulator":
                workflow = self.service.encounters
                encounter_id, enabled = value if isinstance(value, tuple) else (workflow.active_id, bool(value))
                if encounter_id and encounter_id == workflow.active_id:
                    if current := workflow.active():
                        workflow.change_state(current, "connect" if enabled else "disconnect")
                elif encounter_id is None:
                    self.set_simulator_preview(bool(enabled))
            elif operation == "print_result":
                self.print_in_progress = False
                if self.capture:
                    self.capture.resume_buffering()
                self.speak(value)
            elif operation == "sample" and self.demonstration:
                self.process(Utterance(self.service.piper.sample(value), utc_now()), "synthetic_audio")
            elif operation == "manual_text":
                self._run_manual_text(str(value or ""))
            elif operation == "manual_review":
                event_id, intent, speak_reply = value
                reply = self.service.encounters.manual_review(event_id, intent)
                self.speak(reply.text, play=bool(speak_reply), review_target=reply.review_target)
            elif operation == "manual_edit":
                event_id, new_text, new_time = value
                reply = self.service.encounters.manual_edit(event_id, new_text, new_time)
                self.speak(reply.text, play=False, review_target=reply.review_target)
            self.publish()
        except Exception as error:
            if operation in {"preview_edit", "save_edit"}:
                self.manual_error.emit(value if operation == "preview_edit" else value.edit, str(error))
                return
            self.problem.emit(f"{type(error).__name__}: {error}")
            if operation == "export":
                self.export_failed.emit(str(error))

    def discard_stale_readback(self, encounter_id: str, entry_ids: set[str]) -> None:
        if (encounter_id == self.service.encounters.active_id and self.pending_review
                and self.pending_review[0] in entry_ids | {encounter_id}):
            self.pending_voice = ""
            self.pending_review = None
            self.pending_speech_end = None
            self.coalesced_voice = False

    def set_simulator_preview(self, enabled: bool) -> None:
        self.preview_samples = [] if enabled else None
        self.measure_at = 0.0
        self.measure_step = 0
        self.measure_key = None
        self.simulator_preview.emit(self.preview_samples)

    def simulate(self) -> None:
        if self.preview_samples is not None:
            now = monotonic()
            if now >= self.measure_at:
                self.preview_samples = (self.preview_samples + measurements(
                    self.measure_step, self.settings.simulator_scenario))[-120:]
                self.measure_step += 1
                self.measure_at = now + self.settings.simulator_interval_seconds
                self.simulator_preview.emit(self.preview_samples)
            return
        if not self.current or not self.current["simulator_connected"] or self.current["status"] != "active":
            self.measure_at = 0.0
            self.measure_key = None
            return
        key = (self.current["id"], self.settings.simulator_scenario)
        if key != self.measure_key:
            self.measure_key = key
            self.measure_step = 1 + max((item["simulation"]["sequence"] for item in self.current["events"]
                                         if item.get("simulation", {}).get("scenario") == key[1]), default=-1)
        now = monotonic()
        if now < self.measure_at:
            return
        try:
            self.service.encounters.add_measurements(measurements(self.measure_step, key[1]))
            self.measure_step += 1
            self.publish()
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self.problem.emit(f"Synthetic monitor: {error}")
        self.measure_at = now + self.settings.simulator_interval_seconds

    def _emit_listening_state(self) -> None:
        active = self.current and self.current["status"] == "active"
        verifying = active and (self.current.get("focus") or self.current.get("close_requested"))
        if self.pending_voice:
            self.state.emit("Reply queued · microphone buffering")
        else:
            self.state.emit("Verification listening" if verifying else
                            "Encounter listening" if active else "Follow-up listening")

    def arm(self, *, reset: bool = True) -> None:
        if reset:
            if self.segmenter:
                self.segmenter.reset()
            self._clear_partial()
        active = self.current and self.current["status"] == "active"
        window = self.settings.encounter_listen_seconds if active else self.settings.follow_up_seconds
        if self.continuous_conversation and (active or self._active_voice_session):
            window = max(window, 120.0)
        self.listening_until = monotonic() + window
        self._emit_listening_state()

    def standby(self) -> None:
        self.listening_until = 0
        self._active_voice_session = False
        self._clear_partial()
        if self.standby_segmenter:
            self.standby_segmenter.reset()
        if hasattr(self.service, "wake") and self.service.wake is not None:
            self.service.wake.reset()
        paused = self.current and self.current["status"] == "paused"
        self.state.emit("Paused · say the wake phrase to resume" if paused else "Wake-word listening")

    def _clear_partial(self) -> None:
        self._partial_next_at = 0.0
        if self._last_partial:
            self._last_partial = ""
            self.partial_transcript.emit("")

    def _maybe_emit_partial(self, now: float) -> None:
        if not self._fast_partial_enabled or not self.segmenter.started or now < self._partial_next_at:
            return
        audio = self.segmenter.current_audio()
        if audio is None or audio.size < RATE // 2:
            self._partial_next_at = now + 0.35
            return
        text = self.service.whisper.transcribe_partial(audio)
        self._partial_next_at = monotonic() + 0.65
        if text and text != self._last_partial:
            self._last_partial = text
            self.partial_transcript.emit(text)

    def read_microphone(self) -> None:
        if not self.listen or self.print_in_progress:
            self.stop.wait(0.06)
            return
        now = monotonic()
        if self.capture is None:
            if now < self.mic_retry_at:
                self.stop.wait(0.1)
                return
            try:
                self.capture = Capture(self.settings.microphone)
                self.last_problem = ""
                self.state.emit("Wake-word listening")
            except (sd.PortAudioError, ValueError, OSError) as error:
                self.microphone_error(f"Microphone unavailable: {error}")
                return
        try:
            if not self.capture.healthy():
                self.microphone_error("Microphone interrupted. Reconnecting.")
                return
        except sd.PortAudioError as error:
            self.microphone_error(f"Microphone interrupted: {error}")
            return
        if self.capture.take_loss():
            self.input_loss("microphone buffer overflow")
            return
        for _ in range(4):
            if not self.commands.empty():
                return
            frame = self.capture.next(0.04)
            if frame is None:
                return
            if frame.gap:
                self.input_loss("discontinuous audio frames")
                return
            self.level.emit(min(100, int(np.sqrt(np.mean(frame.pcm.astype(np.float32) ** 2)) / 100)))
            if self.listening_until:
                if now > self.listening_until and not self.segmenter.started:
                    self.standby()
                else:
                    already_started = self.segmenter.started
                    if self.microphone_processing:
                        frame = self.microphone_processing.process(frame)
                    utterance = self.segmenter.feed(frame)
                    if utterance is not None:
                        self._clear_partial()
                        self.process(utterance)
                        return
                    if self.segmenter.started and not already_started:
                        self._partial_next_at = monotonic() + 0.55
                        self.state.emit("Speech detected")
                    elif not self.segmenter.started and already_started:
                        self._clear_partial()
                    elif self.capture.frames.empty():
                        self._maybe_emit_partial(monotonic())
                    if self.capture.frames.empty():
                        return
                    continue
            if self.microphone_processing:
                frame = self.microphone_processing.process(frame)
            native_hit = False
            if uses_native_wake_model(self.settings):
                native_hit = self.service.wake.score(frame.pcm) >= self.service.wake.threshold
            if native_hit:
                wake_rms = float(np.sqrt(np.mean(frame.pcm.astype(np.float32) ** 2)))
                if wake_rms > 0:
                    self.responder_rms = (
                        wake_rms if self.responder_rms <= 0 else (0.7 * self.responder_rms + 0.3 * wake_rms)
                    )
                self._active_voice_session = True
                if self.standby_segmenter:
                    self.standby_segmenter.reset()
                self.service.wake.reset()
                self.arm()
                play_chime("wake", device=self.settings.speaker)
                self.wake_detected.emit()
                return
            if self.standby_segmenter is not None:
                standby_utterance = self.standby_segmenter.feed(frame)
                if standby_utterance is not None:
                    transcript = self.service.whisper.transcribe(standby_utterance.pcm)
                    matched, remainder = extract_wake_command(transcript.text, self.settings.wake_phrase)
                    if matched:
                        wake_rms = self._active_speech_rms(standby_utterance.pcm)
                        if wake_rms > 0:
                            self.responder_rms = (
                                wake_rms if self.responder_rms <= 0 else (0.7 * self.responder_rms + 0.3 * wake_rms)
                            )
                        self._active_voice_session = True
                        self.service.wake.reset()
                        self.arm()
                        play_chime("wake", device=self.settings.speaker)
                        self.wake_detected.emit()
                        if remainder:
                            self.process(standby_utterance, pre_transcribed=(transcript, remainder))
                        return
            if self.capture.frames.empty():
                return

    def _run_manual_text(self, text: str) -> None:
        from app.storage import utc_now

        cleaned = text.strip()
        if not cleaned:
            return
        source = {"source": "manual", "captured_at": utc_now(), "transcribed_at": utc_now()}
        reply = self.service.encounters.handle(cleaned, source)
        self.transcript.emit({"device": "manual / text", "elapsed_ms": 0, "text": cleaned})
        if reply.operation in {"report", "print", "closed"}:
            export = self.service.export()
            self.report.emit(export)
            if reply.operation == "print":
                self.print_report.emit(str(export.folder / "handover.pdf"))
                return
            reply_text = f"{reply.text} Handover report generated. {export.status.replace('/', ', ')}."
        else:
            reply_text = reply.text
        self.speak(reply_text, play=False, review_target=reply.review_target)

    def microphone_error(self, message: str) -> None:
        if message != self.last_problem:
            self.problem.emit(message)
            if self.capture is not None:
                self.input_loss("microphone disconnected")
            self.last_problem = message
        self.state.emit("Waiting for microphone")
        self.close_capture()
        self.mic_retry_at = monotonic() + 3

    def input_loss(self, reason: str) -> None:
        self.segmenter.reset()
        if self.standby_segmenter:
            self.standby_segmenter.reset()
        if self.microphone_processing:
            self.microphone_processing.reset()
        self.service.wake.reset()
        try:
            self.service.encounters.log_audio_failure(reason)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self.problem.emit(f"Could not write audio interruption to the audit: {error}")
        message = "Audio interrupted. Please repeat the affected utterance."
        self.problem.emit(message)
        self.repeat_after_loss = True
        self.speak(message, play=self.listen)

    @staticmethod
    def _active_speech_rms(pcm: np.ndarray) -> float:
        """Compute RMS over the top 40% highest-energy 32ms blocks so pre-roll/trailing silence doesn't dilute volume."""
        arr = pcm.astype(np.float32)
        if arr.size < 512:
            return float(np.sqrt(np.mean(arr ** 2))) if arr.size else 0.0
        blocks = arr[: (arr.size // 512) * 512].reshape(-1, 512)
        block_rms = np.sqrt(np.mean(blocks ** 2, axis=1))
        top_count = max(1, (len(block_rms) * 2) // 5)
        return float(np.mean(np.sort(block_rms)[-top_count:]))

    def process(self, utterance: Utterance, source: str = "microphone",
                pre_transcribed: tuple | None = None) -> None:
        if utterance.truncated:
            self.input_loss("utterance reached its time limit before speech ended")
            return
        self.state.emit("Processing · microphone buffering" if self.capture else "Processing local audio")
        extend_listening = True
        try:
            if source == "microphone" and pre_transcribed is None and self.bystander_filter and hasattr(self.service, "whisper"):
                from app.clinical.language import normalize_ems_transcript

                self.progress_state("Transcribing · microphone buffering") if hasattr(self, "progress_state") else self.state.emit("Transcribing · microphone buffering")
                raw_output = self.service.whisper.transcribe(utterance.pcm)
                matched_wake, extracted = extract_wake_command(raw_output.text, self.settings.wake_phrase)
                norm_text = normalize_ems_transcript(extracted)
                if matched_wake and not norm_text.strip():
                    # Wake phrase alone while listening re-arms the listening window rather than dropping to standby.
                    self._active_voice_session = True
                    play_chime("wake", device=self.settings.speaker)
                    self.wake_detected.emit()
                    extend_listening = True
                    return
                if not norm_text.strip():
                    extend_listening = False
                    return
                norm_words = [w.strip(".,!?;:\"'()-") for w in norm_text.split() if w.strip(".,!?;:\"'()-")]
                if not matched_wake and not _is_clinical_or_command_text(norm_text) and len(norm_words) <= 2:
                    if not any(ch.isdigit() for ch in norm_text):
                        # Ignore clipped 1-2 word non-clinical noise blips (e.g., "met.", "and from.")
                        extend_listening = False
                        return
                utt_rms = self._active_speech_rms(utterance.pcm)
                segs = getattr(raw_output, "segments", ()) or ()
                avg_lp = (
                    sum(float(s.get("asr_average_log_probability", s.get("avg_logprob", -0.25))) for s in segs) / len(segs)
                ) if segs else -0.25
                if not matched_wake and not _is_clinical_or_command_text(norm_text) and (
                    (self.responder_rms >= 350.0 and utt_rms < self.responder_rms * 0.28)
                    or (utt_rms < 160.0 and len(norm_text.split()) <= 4 and avg_lp < -0.55)
                ):
                    # Quiet/low-confidence bystander side-chatter: ignore without mutating chart.
                    extend_listening = False
                    return
                if utt_rms > 0:
                    self.responder_rms = (
                        utt_rms if self.responder_rms <= 0 else (0.7 * self.responder_rms + 0.3 * utt_rms)
                    )
                pre_transcribed = (raw_output, extracted)
            reply, evidence = self.service.route(utterance, source, pre_transcribed=pre_transcribed)
            if source == "microphone" and not str(evidence.get("text", "")).strip():
                extend_listening = False
                return
            self.transcript.emit(evidence)
            self.publish()
            tts_text = None
            if reply.operation == "connect":
                self.measure_at = 0.0
                self.simulate()
                reply_text = reply.text
            elif reply.operation == "ask_confirm":
                reply_text = reply.text
                tts_text = ("Entry confirmed. Confirm next or say confirm all?"
                            if "Confirm next" in reply_text else "Confirm or not?")
            elif reply.operation == "voice_standby":
                self._active_voice_session = False
                self._voice_standby_pending = True
                extend_listening = False
                reply_text = reply.text
            elif reply.operation in {"report", "print", "closed"}:
                export = self.service.export()
                self.report.emit(export)
                if reply.operation == "print":
                    self.print_in_progress = True
                    if self.capture:
                        self.capture.stop_buffering()
                    self.state.emit("Printing · microphone paused")
                    self.print_report.emit(str(export.folder / "handover.pdf"))
                    return
                reply_text = f"{reply.text} Handover report generated. {export.status.replace('/', ', ')}."
            else:
                reply_text = reply.text
            self.speak(reply_text, play=source == "microphone", review_target=reply.review_target, tts_text=tts_text)
            if source == "microphone":
                self.pending_speech_end = utterance.speech_end_tick
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.speak("SecVerse could not finish that action. Check the encounter before trying again.",
                       play=source == "microphone")
        finally:
            self._clear_partial()
            if self.listen and not self.print_in_progress:
                if (self.current and self.current["status"] == "paused") or self._voice_standby_pending:
                    if not self.pending_voice:
                        self._voice_standby_pending = False
                        self.standby()
                elif extend_listening:
                    self.arm(reset=False)
                elif monotonic() < self.listening_until:
                    self._emit_listening_state()
                else:
                    self.standby()
            elif not self.listen:
                self.state.emit("Microphone off")

    def speak(self, text: str, play: bool = True, review_target: ReviewTarget | None = None,
              tts_text: str | None = None) -> None:
        self.response.emit(text)
        spoken = tts_text if tts_text is not None else text
        if spoken and play:
            self.coalesced_voice = self.coalesced_voice or bool(self.pending_voice)
            self.pending_voice = spoken
            self.pending_review = review_target

    def play_when_idle(self) -> None:
        if not self.pending_voice or self.print_in_progress or self.segmenter.started:
            return
        barge_in = bool(self.barge_in_enabled and self.capture is not None)
        if self.capture is not None:
            if barge_in:
                if self.capture.lost or not self.capture.frames.empty():
                    return
            elif not self.capture.suspend_for_playback():
                return
        text = self.pending_voice
        review_target = self.pending_review
        if self.repeat_after_loss and not text.startswith("Audio interrupted."):
            text = "Audio was interrupted. Please repeat the affected utterance. " + text
        if self.coalesced_voice:
            text = "Additional input was processed. " + text
        self.pending_voice = ""
        self.pending_review = None
        speech_end, self.pending_speech_end = self.pending_speech_end, None
        self.coalesced_voice = False
        self.repeat_after_loss = False
        self.playback_cancel.clear()
        if review_target:
            self.service.encounters.mark_readback_delivered(None)
        self.state.emit("Speaking · say anything to interrupt" if barge_in else "Speaking · microphone paused")

        barge_frames: list[Frame] = []
        barge_triggered = False
        headphone_mode = is_headphone_output(self.settings.speaker) if barge_in else False
        barge_tail: deque[Frame] = deque(maxlen=8)
        barge_hits = 0
        echo_floor = 0.0
        playback_began = monotonic()
        if barge_in:
            self.service.vad.reset()

        def monitor_barge_in(far_pcm=None) -> None:
            nonlocal barge_hits, echo_floor, barge_triggered
            if not self.commands.empty():
                self.playback_cancel.set()
                return
            if not barge_in or self.capture is None or barge_triggered:
                return
            vad = self.service.vad
            size = vad.frame_size
            elapsed = monotonic() - playback_began
            for _ in range(3):
                frame = self.capture.next(0)
                if frame is None:
                    break
                if frame.gap:
                    barge_hits = 0
                    continue
                if self.microphone_processing:
                    frame = self.microphone_processing.process(frame, far=far_pcm)
                barge_tail.append(frame)
                rms = float(np.sqrt(np.mean(frame.pcm.astype(np.float32) ** 2)))
                if not headphone_mode and elapsed < 0.16:
                    echo_floor = max(echo_floor, rms * 0.85)
                    continue
                vad_peak = max((vad.score(frame.pcm[i:i + size])
                                for i in range(0, len(frame.pcm) - size + 1, size)), default=0.0)
                req_vad = 0.58 if headphone_mode else 0.70
                req_rms = 85.0 if headphone_mode else max(280.0, echo_floor * 1.25)
                req_hits = 2 if headphone_mode else 3
                if vad_peak >= req_vad and rms >= req_rms:
                    barge_hits += 1
                    if barge_hits >= req_hits:
                        barge_triggered = True
                        barge_frames.extend(barge_tail)
                        self.playback_cancel.set()
                        return
                else:
                    barge_hits = max(0, barge_hits - 1)

        playback_started_at = utc_now()
        try:
            played = self.service.piper.play_interruptible(
                text, self.playback_cancel, device=self.settings.speaker,
                on_level=self.output_level.emit, on_tick=monitor_barge_in,
            )
            if played.output_tick is not None and speech_end is not None:
                self.playback_timing.emit((played.output_tick - speech_end) * 1000)
            if not barge_triggered and not self.commands.empty():
                pass
            elif not barge_triggered:
                self.stop.wait(0.08)
            if review_target:
                if played.completed:
                    self.service.encounters.mark_readback_delivered(
                        review_target, delivered_at=playback_started_at
                    )
                elif barge_triggered and played.output_tick is not None and barge_frames:
                    self.service.encounters.mark_readback_delivered(
                        review_target, delivered_at=barge_frames[0].received_at
                    )
        except (sd.PortAudioError, RuntimeError, ValueError, OSError) as error:
            self.problem.emit(f"Speaker playback: {error}")
            if review_target:
                self.service.encounters.mark_readback_delivered(
                    review_target, delivered_at=playback_started_at
                )
        finally:
            self.output_level.emit(0)
            if self.capture:
                if barge_in and not barge_triggered:
                    self.capture.clear()
                elif not barge_in:
                    self.capture.resume_buffering()
        if barge_triggered and self.listen:
            self._active_voice_session = True
            self.arm(reset=True)
            self.wake_detected.emit()
            pad_stamp = barge_frames[0].received_at if barge_frames else ""
            self.segmenter.feed(Frame(np.zeros(CHUNK * 2, dtype=np.int16), pad_stamp))
            for bf in barge_frames:
                self.segmenter.feed(bf)
            return
        if self.listen:
            if (self.current and self.current["status"] == "paused") or self._voice_standby_pending:
                self._voice_standby_pending = False
                self.standby()
            else:
                self.arm()
