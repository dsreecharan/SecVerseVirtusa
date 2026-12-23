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
from app.diagnostics import machine
from app.settings import Settings
from app.simulator import measurements
from app.voice import VoiceService


class Worker(QThread):
    state = Signal(str)
    ready = Signal(dict)
    problem = Signal(str)
    level = Signal(int)
    snapshot = Signal(object)
    records = Signal(list)
    transcript = Signal(dict)
    response = Signal(str)
    report = Signal(object)
    print_report = Signal(str)
    diagnostics = Signal(dict)
    history = Signal(dict, list, object)

    def __init__(self, settings: Settings, listen: bool, demonstration: bool = False):
        super().__init__()
        self.settings = settings
        self.listen = listen
        self.demonstration = demonstration
        self.commands = Queue()
        self.stop = Event()
        self.capture = None
        self.listening_until = 0.0
        self.mic_retry_at = 0.0
        self.measure_at = 0.0
        self.measure_step = 0
        self.measure_key = None
        self.last_problem = ""
        self.print_in_progress = False
        self.pending_voice = ""
        self.pending_review = None
        self.coalesced_voice = False
        self.repeat_after_loss = False

    def submit(self, operation: str, value=None) -> None:
        self.commands.put((operation, value))

    def run(self) -> None:
        try:
            self.service = VoiceService(self.settings, self.state.emit)
            self.segmenter = Segmenter(self.service.vad, self.settings.silence_seconds)
            self.ready.emit({"whisper": f"{self.service.whisper.device} / {self.service.whisper.compute}",
                             "fallback": self.service.whisper.fallback_reason,
                             "clinical": "4 local models / CPU", "audio": "Piper, openWakeWord and Silero / CPU"})
            self.publish()
            self.diagnostics.emit(machine())
            self.state.emit("Wake-word listening" if self.listen else "Microphone off")
            while not self.stop.is_set():
                self.check_command()
                self.simulate()
                self.read_microphone()
                self.play_when_idle()
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.state.emit("Runtime unavailable")
        finally:
            self.close_capture()

    def close_capture(self) -> None:
        if self.capture is not None:
            try:
                self.capture.close()
            except sd.PortAudioError as error:
                self.problem.emit(f"Microphone shutdown: {error}")
            self.capture = None

    def publish(self) -> None:
        self.current = self.service.encounters.current()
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
            elif operation == "export":
                self.report.emit(self.service.export(value))
            elif operation == "simulator" and self.service.encounters.active_id:
                self.service.encounters.handle("connect simulator" if value else "disconnect simulator")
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
            self.problem.emit(f"{type(error).__name__}: {error}")

    def simulate(self) -> None:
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
        self.state.emit("Verification listening" if verifying else
                        "Encounter listening" if active else "Follow-up listening")

    def standby(self) -> None:
        self.listening_until = 0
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
                    utterance = self.segmenter.feed(frame)
                    if utterance is not None:
                        self.process(utterance)
                        return
                    if self.capture.frames.empty():
                        return
                    continue
            if self.service.wake.score(frame.pcm) >= self.service.wake.threshold:
                self.arm()
                self.segmenter.feed(frame)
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
        self.service.wake.reset()
        try:
            self.service.encounters.log_audio_failure(reason)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self.problem.emit(f"Could not write audio interruption to the audit: {error}")
        message = "Audio interrupted. Please repeat the affected utterance."
        self.problem.emit(message)
        self.repeat_after_loss = True
        self.speak(message, play=self.listen)

    def process(self, utterance: Utterance, source: str = "microphone") -> None:
        if utterance.truncated:
            self.input_loss("utterance reached its time limit before speech ended")
            return
        self.state.emit("Processing · microphone buffering" if self.capture else "Processing local audio")
        try:
            reply, evidence = self.service.route(utterance, source)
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
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.speak("SecVerse could not finish that action. Check the encounter before trying again.",
                       play=source == "microphone")
        finally:
            if self.listen and not self.print_in_progress:
                if self.current and self.current["status"] == "paused":
                    self.standby()
                else:
                    self.arm(reset=False)
            elif not self.listen:
                self.state.emit("Microphone off")

    def speak(self, text: str, play: bool = True, review_target: tuple[str, int] | None = None) -> None:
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
        self.coalesced_voice = False
        self.repeat_after_loss = False
        self.state.emit("Speaking · microphone paused")
        try:
            self.service.piper.speak(text, device=self.settings.speaker)
            self.stop.wait(0.25)
            if review_target:
                self.service.encounters.mark_readback_delivered(review_target)
        except RuntimeError as error:
            self.problem.emit(f"Speaker playback: {error}")
        finally:
            if self.capture:
                self.capture.resume_buffering()
        if self.listen:
            if self.current and self.current["status"] == "paused":
                self.standby()
            else:
                self.arm()
