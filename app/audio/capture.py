from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event
from time import monotonic

import numpy as np
import sounddevice as sd

from app.audio.models import RATE, Silero
from app.storage import utc_now

CHUNK = 1280


@dataclass(frozen=True)
class Frame:
    pcm: np.ndarray
    received_at: str
    gap: bool = False


class Capture:
    def __init__(self, microphone: int | None):
        self.frames: Queue[Frame] = Queue(maxsize=32)
        self.enabled = Event()
        self.enabled.set()
        self.overflow = False
        self.last_callback = monotonic()
        if microphone is None:
            microphone = next((entry["default_input_device"] for entry in sd.query_hostapis()
                               if "WASAPI" in entry["name"] and entry["default_input_device"] >= 0), None)
        device = sd.query_devices(microphone, "input")
        host = sd.query_hostapis(device["hostapi"])["name"]
        if "WASAPI" in host:
            extras = {"extra_settings": sd.WasapiSettings(auto_convert=True)}
        else:
            extras = {}
        self.description = f"{device['name']} ({host})"
        self.stream = sd.RawInputStream(samplerate=RATE, device=microphone, channels=1, dtype="int16",
                                        blocksize=CHUNK, callback=self._receive, **extras)
        try:
            self.stream.start()
        except BaseException:
            self.stream.close()
            raise

    def _receive(self, buffer, frames, time_info, status) -> None:
        self.last_callback = monotonic()
        if not self.enabled.is_set():
            return
        frame = Frame(np.frombuffer(bytes(buffer), dtype=np.int16), utc_now(),
                      bool(status.input_overflow) or self.overflow)
        try:
            self.frames.put_nowait(frame)
            self.overflow = False
        except Full:
            self.overflow = True

    def next(self, timeout: float) -> Frame | None:
        try:
            return self.frames.get(timeout=timeout)
        except Empty:
            return None

    def clear(self) -> None:
        while self.next(0) is not None:
            pass

    def healthy(self) -> bool:
        return self.stream.active and monotonic() - self.last_callback < 3

    def close(self) -> None:
        self.enabled.clear()
        self.stream.close()


@dataclass(frozen=True)
class Utterance:
    pcm: np.ndarray
    captured_at: str


class Segmenter:
    """Assemble a contiguous pre-rolled utterance from Silero's 32 ms windows."""

    def __init__(self, vad: Silero, silence_seconds: float):
        self.vad = vad
        self.silence_frames = max(1, round(silence_seconds * RATE / vad.frame_size))
        self.reset()

    def reset(self) -> None:
        self.vad.reset()
        self.pre_roll = deque(maxlen=10)
        self.started = False
        self.voiced = 0
        self.silent = 0
        self.parts = []
        self.remainder = np.empty(0, dtype=np.int16)
        self.captured_at = ""

    def feed(self, frame: Frame) -> Utterance | None:
        if frame.gap:
            self.reset()
            return None
        samples = np.concatenate((self.remainder, frame.pcm))
        size = self.vad.frame_size
        complete = len(samples) // size * size
        self.remainder = samples[complete:]
        for offset in range(0, complete, size):
            part = samples[offset:offset + size]
            score = self.vad.score(part)
            if not self.started:
                self.pre_roll.append(part)
                if score >= 0.55:
                    self.started = True
                    self.captured_at = frame.received_at
                    self.parts = list(self.pre_roll)
                    self.voiced = 1
            else:
                self.parts.append(part)
                if score >= 0.38:
                    self.voiced += 1
                    self.silent = 0
                else:
                    self.silent += 1
                if self.silent >= self.silence_frames or len(self.parts) >= RATE * 20 // size:
                    utterance = Utterance(np.concatenate(self.parts), self.captured_at) if self.voiced >= 3 else None
                    self.reset()
                    return utterance
        return None
