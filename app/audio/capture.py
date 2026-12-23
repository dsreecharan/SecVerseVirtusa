from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event, Lock
from time import monotonic

import numpy as np
import sounddevice as sd

from app.audio.models import RATE, Silero
from app.storage import utc_now

CHUNK = 1280
EXCLUDED_AUDIO_NAMES = ("stereo mix", "microsoft sound mapper", "primary sound", "pc speaker")


def windows_audio_devices() -> tuple[list[dict], list[dict]]:
    """Return active Windows WASAPI microphone inputs and speaker outputs without virtual duplicates."""
    apis = {index: info for index, info in enumerate(sd.query_hostapis())}
    wasapi = next(((idx, info) for idx, info in apis.items() if "WASAPI" in info["name"]), None)
    target_idx, target_api = wasapi if wasapi else (0, apis[0])
    default_in = target_api.get("default_input_device", -1)
    default_out = target_api.get("default_output_device", -1)
    inputs, outputs = [], []
    for index, device in enumerate(sd.query_devices()):
        if device["hostapi"] != target_idx:
            continue
        name = str(device["name"]).strip()
        if any(token in name.casefold() for token in EXCLUDED_AUDIO_NAMES):
            continue
        entry = {"index": index, "name": name, "api": target_api["name"]}
        if device["max_input_channels"] > 0:
            inputs.append({**entry, "default": index == default_in})
        if device["max_output_channels"] > 0:
            outputs.append({**entry, "default": index == default_out})
    return inputs, outputs


@dataclass(frozen=True)
class Frame:
    pcm: np.ndarray
    received_at: str
    gap: bool = False
    received_tick: float | None = None


class Capture:
    def __init__(self, microphone: int | None):
        self.frames: Queue[Frame] = Queue(maxsize=128)
        self.enabled = Event()
        self.enabled.set()
        self.gate = Lock()
        self.lost = False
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
        tick = monotonic()
        self.last_callback = tick
        with self.gate:
            if not self.enabled.is_set():
                return
            if status.input_overflow:
                self.lost = True
            frame = Frame(np.frombuffer(bytes(buffer), dtype=np.int16), utc_now(), received_tick=tick)
            try:
                self.frames.put_nowait(frame)
            except Full:
                self.lost = True

    def take_loss(self) -> bool:
        with self.gate:
            lost, self.lost = self.lost, False
            if lost:
                self.clear()
            return lost

    def suspend_for_playback(self) -> bool:
        with self.gate:
            if self.lost or not self.frames.empty():
                return False
            self.enabled.clear()
            return True

    def stop_buffering(self) -> None:
        with self.gate:
            self.enabled.clear()

    def resume_buffering(self) -> None:
        with self.gate:
            self.enabled.set()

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
    speech_end_tick: float | None = None
    truncated: bool = False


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
        self.speech_end_tick = None

    def feed(self, frame: Frame) -> Utterance | None:
        if frame.gap:
            self.reset()
            return None
        samples = np.concatenate((self.remainder, frame.pcm))
        size = self.vad.frame_size
        complete = len(samples) // size * size
        result = None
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
                    self.speech_end_tick = frame.received_tick
            else:
                self.parts.append(part)
                if score >= 0.38:
                    self.voiced += 1
                    self.silent = 0
                    self.speech_end_tick = frame.received_tick
                else:
                    self.silent += 1
                limit = len(self.parts) >= RATE * 20 // size
                if self.silent >= self.silence_frames or limit:
                    if self.voiced >= 3:
                        result = Utterance(np.concatenate(self.parts), self.captured_at, self.speech_end_tick,
                                           truncated=limit and self.silent < self.silence_frames)
                    self.reset()
        self.remainder = samples[complete:]
        return result
