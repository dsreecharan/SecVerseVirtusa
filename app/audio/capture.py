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


_HEADPHONE_TOKENS = ("headphone", "headset", "earbud", "buds", "airpod", "earphone")


def is_headphone_output(device: int | None) -> bool:
    """Return True when the active Windows audio output appears to be headphones/earbuds."""
    try:
        if device is None:
            wasapi = next((info for info in sd.query_hostapis() if "WASAPI" in info["name"]), None)
            device = wasapi.get("default_output_device", -1) if wasapi else -1
            if device is None or device < 0:
                return False
        name = str(sd.query_devices(device, "output").get("name", "")).casefold()
        return any(token in name for token in _HEADPHONE_TOKENS)
    except (sd.PortAudioError, OSError, ValueError, KeyError, IndexError):
        return False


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

    def __init__(
        self,
        vad: Silero,
        silence_seconds: float,
        *,
        onset_frames: int = 1,
        start_threshold: float = 0.55,
        sustain_threshold: float = 0.38,
        min_voiced_frames: int = 3,
        min_rms: float = 0.0,
        adaptive_snr: float = 1.0,
        max_seconds: float = 20.0,
        emit_on_limit: bool = False,
        long_silence_seconds: float | None = None,
        long_utterance_seconds: float = 1.8,
        spectral_guard: bool = False,
    ):
        self.vad = vad
        self.silence_frames = max(1, round(silence_seconds * RATE / vad.frame_size))
        self.long_silence_frames = (
            max(self.silence_frames, round(long_silence_seconds * RATE / vad.frame_size))
            if long_silence_seconds is not None
            else self.silence_frames
        )
        self.long_utterance_voiced = max(1, round(long_utterance_seconds * RATE / vad.frame_size))
        self.onset_frames = max(1, onset_frames)
        self.start_threshold = start_threshold
        self.sustain_threshold = sustain_threshold
        self.min_voiced_frames = max(1, min_voiced_frames)
        self.min_rms = float(min_rms)
        self.adaptive_snr = float(adaptive_snr)
        self.max_frames = max(1, round(max_seconds * RATE / vad.frame_size))
        self.emit_on_limit = emit_on_limit
        self.spectral_guard = spectral_guard
        self.noise_rms = max(20.0, self.min_rms * 0.45) if self.min_rms > 0 else 0.0
        self.reset()

    def reset(self) -> None:
        self.vad.reset()
        self.pre_roll = deque(maxlen=max(10, self.onset_frames + 10))
        self.started = False
        self.onset_count = 0
        self.voiced = 0
        self.silent = 0
        self.parts = []
        self.remainder = np.empty(0, dtype=np.int16)
        self.captured_at = ""
        self.speech_end_tick = None

    def _frame_rms(self, samples: np.ndarray) -> float:
        return float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))

    def _update_noise_floor(self, rms: float) -> None:
        if self.min_rms <= 0:
            return
        if rms > self.noise_rms:
            ceiling = self.noise_rms * 3.0 + 80.0
            self.noise_rms = 0.90 * self.noise_rms + 0.10 * min(rms, ceiling)
        else:
            self.noise_rms = 0.94 * self.noise_rms + 0.06 * rms

    @staticmethod
    def _is_speech_spectrum(samples: np.ndarray) -> bool:
        """Reject pure sub-bass wind blasts and razor-thin tonal sirens without human formants."""
        power = np.abs(np.fft.rfft(samples.astype(np.float32))) ** 2
        total = float(power.sum())
        if total <= 1e-6:
            return False
        # At 16 kHz / 512 samples (31.25 Hz/bin), bins 6..135 span ~188 Hz to 4.2 kHz vocal energy.
        vocal = power[6:136]
        vocal_sum = float(vocal.sum())
        if vocal_sum / total < 0.30:
            return False
        # Pure tonal sirens put nearly all vocal-band energy in 1-2 FFT bins.
        return float(vocal.max()) / max(vocal_sum, 1e-6) <= 0.65

    def current_audio(self) -> np.ndarray | None:
        """Return contiguous captured audio for in-progress streaming transcription."""
        if not self.started or not self.parts or self.voiced < 2:
            return None
        return np.concatenate(self.parts)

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
            rms = self._frame_rms(part) if (self.min_rms > 0 or self.adaptive_snr > 1.0) else 0.0
            speech_spectrum = self._is_speech_spectrum(part) if self.spectral_guard else True
            start_floor = max(self.min_rms, self.noise_rms * self.adaptive_snr)
            sustain_floor = max(self.min_rms * 0.70, self.noise_rms * max(1.0, self.adaptive_snr * 0.75))
            if not self.started:
                self.pre_roll.append(part)
                if speech_spectrum and score >= self.start_threshold and rms >= start_floor:
                    self.onset_count += 1
                    if self.onset_count >= self.onset_frames:
                        self.started = True
                        self.captured_at = frame.received_at
                        self.parts = list(self.pre_roll)
                        self.voiced = self.onset_count
                        self.speech_end_tick = frame.received_tick
                else:
                    self.onset_count = 0
                    self._update_noise_floor(rms)
            else:
                self.parts.append(part)
                if speech_spectrum and score >= self.sustain_threshold and rms >= sustain_floor:
                    self.voiced += 1
                    self.silent = 0
                    self.speech_end_tick = frame.received_tick
                else:
                    self.silent += 1
                    if not speech_spectrum or score < self.sustain_threshold:
                        self._update_noise_floor(rms)
                limit = len(self.parts) >= self.max_frames
                required_silence = (
                    self.long_silence_frames if self.voiced >= self.long_utterance_voiced else self.silence_frames
                )
                if self.silent >= required_silence or limit:
                    if self.voiced >= self.min_voiced_frames:
                        is_truncated = False if self.emit_on_limit else (limit and self.silent < required_silence)
                        result = Utterance(np.concatenate(self.parts), self.captured_at, self.speech_end_tick,
                                           truncated=is_truncated)
                    self.reset()
        self.remainder = samples[complete:]
        return result
