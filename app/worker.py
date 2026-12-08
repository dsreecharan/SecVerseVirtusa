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
        self.last_problem = ""
        self.print_in_progress = False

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
            elif operation == "toggle_mic":
                self.listen = bool(value)
                if not self.listen:
                    self.close_capture()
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
                self.speak(value)
            elif operation == "sample" and self.demonstration:
                from app.storage import utc_now

                self.process(Utterance(self.service.piper.sample(value), utc_now()), "synthetic_audio")
            self.publish()
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")

    def simulate(self) -> None:
        if not self.current or not self.current["simulator_connected"] or self.current["status"] != "active":
            self.measure_at = 0.0
            if not self.current or not self.current["simulator_connected"]:
                self.measure_step = 0
            return
        now = monotonic()
        if now < self.measure_at:
            return
        try:
            self.service.encounters.add_measurements(measurements(self.measure_step))
            self.measure_step += 1
            self.publish()
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self.problem.emit(f"Synthetic monitor: {error}")
        self.measure_at = now + 12

    def arm(self) -> None:
        self.segmenter.reset()
        self.listening_until = monotonic() + 8
        self.state.emit("Listening for command or dictation")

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
        frame = self.capture.next(0.08)
        if frame is None:
            return
        if frame.gap:
            self.segmenter.reset()
            self.service.wake.reset()
            self.state.emit("Audio interrupted; waiting for a continuous signal")
            return
        self.level.emit(min(100, int(np.sqrt(np.mean(frame.pcm.astype(np.float32) ** 2)) / 100)))
        if self.listening_until:
            if now > self.listening_until and not self.segmenter.started:
                self.listening_until = 0
                self.service.wake.reset()
                self.state.emit("Wake-word listening")
            else:
                utterance = self.segmenter.feed(frame)
                if utterance is not None:
                    self.process(utterance)
                return
        if self.service.wake.score(frame.pcm) >= self.service.wake.threshold:
            self.arm()
            self.segmenter.feed(frame)

    def microphone_error(self, message: str) -> None:
        if message != self.last_problem:
            self.problem.emit(message)
            self.last_problem = message
        self.state.emit("Waiting for microphone")
        self.close_capture()
        self.mic_retry_at = monotonic() + 3

    def process(self, utterance: Utterance, source: str = "microphone") -> None:
        self.state.emit("Processing local audio")
        if self.capture:
            self.capture.enabled.clear()
        try:
            reply, evidence = self.service.route(utterance, source)
            self.transcript.emit(evidence)
            self.publish()
            if reply.operation in {"report", "print", "closed"}:
                export = self.service.export()
                self.report.emit(export)
                if reply.operation == "print":
                    self.print_in_progress = True
                    self.print_report.emit(str(export.folder / "handover.pdf"))
                    return
                reply_text = f"{reply.text} Handover report generated. {export.status.replace('/', ', ')}."
            else:
                reply_text = reply.text
            self.speak(reply_text, play=source == "microphone")
        except Exception as error:
            self.problem.emit(f"{type(error).__name__}: {error}")
            self.speak("SecVerse could not finish that action. Check the encounter before trying again.",
                       play=source == "microphone")
        finally:
            if self.capture:
                self.capture.clear()
                self.capture.enabled.set()
            if self.listen and not self.print_in_progress:
                self.arm()
            elif not self.listen:
                self.state.emit("Microphone off")

    def speak(self, text: str, play: bool = True) -> None:
        self.response.emit(text)
        if not text or not play:
            return
        self.state.emit("Speaking")
        if self.capture:
            self.capture.enabled.clear()
        try:
            self.service.piper.speak(text)
            self.stop.wait(0.25)
        except RuntimeError as error:
            self.problem.emit(f"Speaker playback: {error}")
        finally:
            if self.capture:
                self.capture.clear()
                self.capture.enabled.set()
        if self.listen:
            self.arm()
