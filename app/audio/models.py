from __future__ import annotations

import io
import wave
from dataclasses import dataclass
from threading import Event
from time import monotonic

import numpy as np

from app.settings import Settings

RATE = 16000
VOICE = "tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx"


@dataclass(frozen=True)
class Playback:
    output_tick: float | None
    completed: bool


class Piper:
    def __init__(self, settings: Settings):
        from piper_tts import PiperVoice

        self.voice = PiperVoice.load(str(settings.asset(VOICE)), config_path=str(settings.asset(VOICE + ".json")))

    def wave_bytes(self, text: str) -> bytes:
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            self.voice.synthesize_wav(text, wav)
        return output.getvalue()

    def speak(self, text: str) -> None:
        import winsound

        winsound.PlaySound(self.reply_wave_bytes(text), winsound.SND_MEMORY)

    def play_interruptible(self, text: str, cancel: Event, *, device: int | None = None,
                           on_level=None) -> Playback:
        import sounddevice as sd

        with wave.open(io.BytesIO(self.reply_wave_bytes(text)), "rb") as wav:
            rate, pcm = wav.getframerate(), wav.readframes(wav.getnframes())
        first_tick = None
        last_level = 0.0
        position = 0
        finished = Event()

        def render(output, frames, timing, status):
            nonlocal position, first_tick, last_level
            count = frames * 2
            piece = b"" if cancel.is_set() else pcm[position:position + count]
            output[:] = piece.ljust(count, b"\0")
            position += len(piece)
            if piece and first_tick is None:
                first_tick = monotonic() + max(0.0, timing.outputBufferDacTime - timing.currentTime)
            if piece and on_level and timing.currentTime - last_level >= .035:
                samples = np.frombuffer(piece, dtype="<i2").astype(np.float32)
                on_level(min(100, round(np.sqrt(np.mean(samples * samples)) / 100)))
                last_level = timing.currentTime
            if cancel.is_set():
                raise sd.CallbackAbort
            if position == len(pcm):
                raise sd.CallbackStop

        extra = None
        if device is not None:
            host = sd.query_devices(device, "output")["hostapi"]
            if "WASAPI" in sd.query_hostapis(host)["name"]:
                extra = sd.WasapiSettings(auto_convert=True)
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", blocksize=round(rate * .02),
                                device=device, extra_settings=extra, callback=render,
                                finished_callback=finished.set) as stream:
            while not finished.wait(.05):
                if cancel.is_set():
                    stream.abort()
                    break
                if not stream.active:
                    break
        return Playback(first_tick, position == len(pcm) and not cancel.is_set())

    def reply_wave_bytes(self, text: str) -> bytes:
        from app.audio.readback import speech_form

        return self.wave_bytes(speech_form(text))

    def sample(self, text: str) -> np.ndarray:
        from scipy.signal import resample_poly
        from math import gcd

        with wave.open(io.BytesIO(self.wave_bytes(text)), "rb") as wav:
            rate = wav.getframerate()
            pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
        divisor = gcd(rate, RATE)
        return np.clip(resample_poly(pcm.astype(np.float32), RATE // divisor, rate // divisor),
                       -32768, 32767).astype(np.int16)


class WakeWord:
    def __init__(self, settings: Settings):
        from openwakeword.model import Model

        self.threshold = settings.wake_threshold
        self.model = Model(
            wakeword_models=[str(settings.asset(f"wakeword/{settings.wake_model}"))],
            inference_framework="onnx", ncpu=1,
            melspec_model_path=str(settings.asset("wakeword/melspectrogram.onnx")),
            embedding_model_path=str(settings.asset("wakeword/embedding_model.onnx")),
        )

    def reset(self) -> None:
        self.model.reset()

    def score(self, pcm: np.ndarray) -> float:
        return float(max(self.model.predict(pcm).values(), default=0.0))


class Silero:
    frame_size = 512

    def __init__(self, settings: Settings):
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.inter_op_num_threads = options.intra_op_num_threads = 1
        self.model = ort.InferenceSession(str(settings.asset("vad/silero_vad.onnx")),
                                          sess_options=options, providers=["CPUExecutionProvider"])
        if {item.name for item in self.model.get_inputs()} != {"input", "h", "c", "sr"}:
            raise ValueError("Unsupported input signature for the local Silero model")
        if [item.name for item in self.model.get_outputs()] != ["output", "hn", "cn"]:
            raise ValueError("Unsupported output signature for the local Silero model")
        self.reset()

    def reset(self) -> None:
        self.hidden = np.zeros((2, 1, 64), dtype=np.float32)
        self.cell = np.zeros((2, 1, 64), dtype=np.float32)

    def score(self, pcm: np.ndarray) -> float:
        samples = pcm.reshape(1, -1).astype(np.float32) / 32768.0
        probability, self.hidden, self.cell = self.model.run(
            None, {"input": samples, "h": self.hidden, "c": self.cell, "sr": np.array(RATE, dtype=np.int64)})
        return float(probability.item())
