from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from time import monotonic

import numpy as np
import sqlite3
import sounddevice as sd
from PySide6.QtCore import QThread, Signal

from app.audio.capture import Capture, Segmenter, Utterance
from app.audio.models import RATE, extract_wake_command, uses_native_wake_model
from app.audio.processing import MicrophoneProcessing
from app.diagnostics import machine
from app.encounters import ReviewTarget
from app.settings import Settings
from app.simulator import measurements
from app.voice import VoiceService


class Worker(QThread):
    state = Signal(str)
    ready = Signal(dict)
    clinical_status = Signal(str)
    problem = Signal(str)
    level = Signal(int)
    output_level = Signal(int)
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
                onset_frames=3,
                start_threshold=0.60,
                sustain_threshold=0.45,
                min_voiced_frames=6,
                min_rms=60.0,
                adaptive_snr=1.35,
            )
            self.standby_segmenter = Segmenter(
                self.service.vad,
                min(0.40, self.settings.silence_seconds),
                onset_frames=2,
                start_threshold=0.58,
                sustain_threshold=0.42,
                min_voiced_frames=5,
                min_rms=55.0,
                adaptive_snr=1.18,
                max_seconds=3.5,
                emit_on_limit=True,
            )
            if self.settings.noise_suppression:
                self.microphone_processing = MicrophoneProcessing()
            self.ready.emit({"whisper": f"{self.service.whisper.device} / {self.service.whisper.compute}",
                             "fallback": self.service.whisper.fallback_reason,
                             "clinical": "Warming 4 local NER models in background",
                             "audio": "Piper, openWakeWord and Silero / CPU"})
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
        try:
            operation, value = self.commands.get_nowait()
        except Empty:
            return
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
                self.arm()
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
                from app.storage import utc_now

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

    def arm(self, *, reset: bool = True) -> None:
        if reset:
            self.segmenter.reset()
        active = self.current and self.current["status"] == "active"
        verifying = active and (self.current.get("focus") or self.current.get("close_requested"))
        window = self.settings.encounter_listen_seconds if active else self.settings.follow_up_seconds
        self.listening_until = monotonic() + window
        if self.pending_voice:
            self.state.emit("Reply queued · microphone buffering")
        else:
            self.state.emit("Verification listening" if verifying else
                            "Encounter listening" if active else "Follow-up listening")

    def standby(self) -> None:
        self.listening_until = 0
        if self.standby_segmenter:
            self.standby_segmenter.reset()
        self.service.wake.reset()
        paused = self.current and self.current["status"] == "paused"
        self.state.emit("Paused · say the wake phrase to resume" if paused else "Wake-word listening")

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
                        self.process(utterance)
                        return
                    if self.segmenter.started and not already_started:
                        self.state.emit("Speech detected")
                    if self.capture.frames.empty():
                        return
                    continue
            if uses_native_wake_model(self.settings):
                if self.microphone_processing:
                    frame = self.microphone_processing.process(frame)
                if self.service.wake.score(frame.pcm) >= self.service.wake.threshold:
                    self.arm()
                    self.wake_detected.emit()
                    self.segmenter.feed(frame)
            else:
                if self.microphone_processing:
                    frame = self.microphone_processing.process(frame)
                standby_utterance = self.standby_segmenter.feed(frame)
                if standby_utterance is not None:
                    transcript = self.service.whisper.transcribe(standby_utterance.pcm)
                    matched, remainder = extract_wake_command(transcript.text, self.settings.wake_phrase)
                    if matched:
                        self.arm()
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

    def process(self, utterance: Utterance, source: str = "microphone",
                pre_transcribed: tuple | None = None) -> None:
        if utterance.truncated:
            self.input_loss("utterance reached its time limit before speech ended")
            return
        self.state.emit("Processing · microphone buffering" if self.capture else "Processing local audio")
        extend_listening = True
        try:
            reply, evidence = self.service.route(utterance, source, pre_transcribed=pre_transcribed)
            if source == "microphone" and not str(evidence.get("text", "")).strip():
                # Non-speech disturbance produced no valid words: stay quiet and do not extend listening.
                extend_listening = False
                return
            self.transcript.emit(evidence)
            self.publish()
            if reply.operation in {"report", "print", "closed"}:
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
            self.speak(reply_text, play=source == "microphone", review_target=reply.review_target)
            if source == "microphone":
                self.pending_speech_end = utterance.speech_end_tick
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.speak("SecVerse could not finish that action. Check the encounter before trying again.",
                       play=source == "microphone")
        finally:
            if self.listen and not self.print_in_progress:
                if self.current and self.current["status"] == "paused":
                    self.standby()
                elif extend_listening:
                    self.arm(reset=False)
                else:
                    self.standby()
            elif not self.listen:
                self.state.emit("Microphone off")

    def speak(self, text: str, play: bool = True, review_target: ReviewTarget | None = None) -> None:
        self.response.emit(text)
        if text and play:
            self.coalesced_voice = self.coalesced_voice or bool(self.pending_voice)
            self.pending_voice = text
            self.pending_review = review_target

    def play_when_idle(self) -> None:
        if not self.pending_voice or self.print_in_progress or self.segmenter.started:
            return
        if self.capture and not self.capture.suspend_for_playback():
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
        self.state.emit("Speaking · microphone paused")
        try:
            played = self.service.piper.play_interruptible(text, self.playback_cancel, device=self.settings.speaker,
                                                          on_level=self.output_level.emit)
            if played.output_tick is not None and speech_end is not None:
                self.playback_timing.emit((played.output_tick - speech_end) * 1000)
            self.stop.wait(0.25)
            if review_target and played.completed:
                self.service.encounters.mark_readback_delivered(review_target)
        except (sd.PortAudioError, RuntimeError, ValueError, OSError) as error:
            self.problem.emit(f"Speaker playback: {error}")
        finally:
            self.output_level.emit(0)
            if self.capture:
                self.capture.resume_buffering()
        if self.listen:
            if self.current and self.current["status"] == "paused":
                self.standby()
            else:
                self.arm()
