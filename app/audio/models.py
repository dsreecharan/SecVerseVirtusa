from __future__ import annotations

import gc
import io
import os
import re
import site
import sys
import time
import wave
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from threading import Event
from time import monotonic

import numpy as np

from app.settings import Settings, offline_environment

RATE = 16000
VOICE = "tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx"
CLINICAL_HOTWORDS = (
    "SecVerse, Hey SecVerse, start a new encounter, start a patient record, "
    "check vitals, connect vitals, confirm all, finish encounter, close encounter, confirm close, "
    "correct the entry, correct that entry, correct previous entry, skip this clarification, "
    "tourniquet, splint, intubation, Dolo 500, Dolo 650, Crocin, Emeset, Sorbitrate, Asthalin, "
    "Lasix, Monocef, Augmentin, Venflon, SpO2, GRBS, Adrenaline, Lignocaine, Epinephrine, Penicillin"
)
CLINICAL_PROMPT = (
    "Prehospital EMS clinical glossary: SpO2, mmHg, GRBS, Venflon, IV, IO, IM, "
    "Dolo, Crocin, Emeset, Sorbitrate, Asthalin, Lasix, Monocef, Augmentin, epinephrine, atropine, penicillin."
)
_HALLUCINATION_RE = re.compile(
    r"^(?:thanks?(?:\s+you)?(?:\s+very\s+much|\s+for\s+watching|\s+so\s+much)?[.!]*|"
    r"subscribe[.!]*|bye(?:\s+bye)?[.!]*|"
    r"(?:subtitles?|sous[\s-]*titr\w+|subt[íi]tulos?)\b.*|.*amara\.org.*|[.\s,!?\-]+)$",
    re.I,
)
SECVERSE_WAKE_PREFIX = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|yo|uh|a)[,\s]+)?(?:sec[\s-]*verse|secverse|sec[\s-]*first|sick[\s-]*verse|"
    r"second[\s-]*verse|six[\s-]*verse|check[\s-]*verse|safe[\s-]*verse|tech[\s-]*verse|sack[\s-]*verse|"
    r"set[\s-]*verse|sex[\s-]*verse|sec[\s-]*wars|sec[\s-]*works|sec[\s-]*words|sec[\s-]*worst)\b[\s,.!?]*(.*)$",
    re.I | re.S,
)
_WAKE_FUZZY_BLACKLIST = frozenset({
    "service", "services", "severe", "several", "serious", "reverse", "adverse",
    "diverse", "worse", "versus", "observe", "observed", "preserve",
})
_WAKE_GREETINGS = frozenset({"hey", "hi", "ok", "okay", "yo", "a", "the", "uh"})


_NATIVE_WAKE_MODELS = {
    "hey_secverse_v0.1.onnx": "hey secverse",
}


def uses_native_wake_model(settings: Settings) -> bool:
    """Return True when the configured ONNX wakeword model natively matches wake_phrase."""
    phrase = " ".join((settings.wake_phrase or "").casefold().split())
    return _NATIVE_WAKE_MODELS.get(Path(settings.wake_model).name) == phrase


def extract_wake_command(text: str, wake_phrase: str) -> tuple[bool, str]:
    """Check whether transcript starts with (or clearly speaks) the configured wake phrase."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False, ""
    if "secverse" in wake_phrase.casefold().replace(" ", ""):
        match = SECVERSE_WAKE_PREFIX.match(cleaned)
        if match:
            return True, match.group(1).strip()
        words = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[A-Za-z0-9]+", cleaned)]
        for i, (word, _start, end) in enumerate(words):
            cand1 = word.lower()
            prev = words[i - 1][0].lower() if i > 0 else ""
            has_greeting = prev in _WAKE_GREETINGS
            if len(cand1) >= 6 and cand1 not in _WAKE_FUZZY_BLACKLIST:
                if SequenceMatcher(None, "secverse", cand1).ratio() >= 0.75 and (
                        has_greeting or len(words) <= 3 or i <= 1):
                    return True, cleaned[end:].lstrip(" ,.!?").strip()
            if i + 1 < len(words):
                cand2 = cand1 + words[i + 1][0].lower()
                if len(cand2) >= 6 and cand2 not in _WAKE_FUZZY_BLACKLIST:
                    target = "heysecverse" if cand1 in _WAKE_GREETINGS else "secverse"
                    threshold = 0.76 if target == "heysecverse" else 0.72
                    if SequenceMatcher(None, target, cand2).ratio() >= threshold and (
                            has_greeting or len(words) <= 4 or i <= 1):
                        return True, cleaned[words[i + 1][2]:].lstrip(" ,.!?").strip()
    prefix = r"[,\s]+".join(map(re.escape, wake_phrase.split()))
    match = re.match(r"^\s*" + prefix + r"\b[\s,.!?]*(.*)$", cleaned, flags=re.I | re.S)
    if match:
        return True, match.group(1).strip()
    return False, cleaned
_dll_directories = []


def configure_cuda_dlls() -> None:
    if sys.platform != "win32" or _dll_directories:
        return
    locations = [Path(sys.prefix) / "Lib" / "site-packages", *(Path(p) for p in site.getsitepackages())]
    if getattr(sys, "frozen", False):
        locations.insert(0, Path(sys._MEIPASS))
    directories = {
        dll.parent for location in locations
        for dll in (location / "nvidia").glob("*/*/*.dll")
    }
    for directory in sorted(directories):
        _dll_directories.append(os.add_dll_directory(str(directory)))
    if directories:
        # CTranslate2 loads several CUDA DLLs by name at inference time.
        os.environ["PATH"] = os.pathsep.join([*(str(p) for p in sorted(directories)), os.environ.get("PATH", "")])


@dataclass(frozen=True)
class Playback:
    output_tick: float | None
    completed: bool


@dataclass(frozen=True)
class Transcript:
    text: str
    segments: tuple[dict, ...]
    elapsed_ms: int
    device: str
    decoding_context: str = "clinical vocabulary v1"


class Whisper:
    def __init__(self, settings: Settings):
        self.settings = settings
        offline_environment()
        configure_cuda_dlls()
        weight = settings.asset("asr/whisper-large-v3-turbo/model.bin")
        settings.asset("asr/whisper-large-v3-turbo/tokenizer.json")
        self.path = weight.parent
        self.fallback_reason = None
        if settings.asr_device == "cpu":
            self._load("cpu", "int8")
            return
        try:
            self._load("cuda", settings.compute)
        except (RuntimeError, ValueError, OSError) as error:
            if settings.asr_device == "cuda":
                raise
            self.fallback_reason = str(error)
            gc.collect()
            self._load("cpu", "int8")

    def _load(self, device: str, compute: str) -> None:
        from faster_whisper import WhisperModel

        self.model = WhisperModel(str(self.path), device=device, compute_type=compute,
                                  cpu_threads=4, num_workers=1, local_files_only=True)
        self.device, self.compute = device, compute
        if device == "cuda":
            # Pre-warm CUDA cuBLAS/cuDNN kernels so the very first spoken turn has no 2s cold stall.
            list(self.model.transcribe(np.zeros(RATE // 4, dtype=np.float32), language="en",
                                       beam_size=1, best_of=1, temperature=0.0, without_timestamps=True)[0])

    def transcribe(self, pcm: np.ndarray) -> Transcript:
        started = time.perf_counter()
        samples = pcm.astype(np.float32) / 32768.0 if pcm.dtype == np.int16 else pcm.astype(np.float32)
        try:
            segments = self._decode(samples)
        except (RuntimeError, ValueError, OSError) as error:
            if self.device != "cuda" or self.settings.asr_device != "auto":
                raise
            self.fallback_reason = str(error)
            if hasattr(self, "model"):
                del self.model
            gc.collect()
            self._load("cpu", "int8")
            segments = self._decode(samples)
        deduped = self._dedupe_text(" ".join(segment["text"] for segment in segments))
        if _HALLUCINATION_RE.match(deduped):
            deduped = ""
        return Transcript(deduped, segments,
                          round((time.perf_counter() - started) * 1000), f"{self.device} / {self.compute}")

    @staticmethod
    def _dedupe_text(text: str) -> str:
        """Collapse immediate Whisper loop repetitions such as 'Broken legs. Broken legs.'."""
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned:
            return ""
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", cleaned) if p.strip()]
        out: list[str] = []
        for p in parts:
            key = re.sub(r"[^\w\s]", "", p).strip().casefold()
            prev_key = re.sub(r"[^\w\s]", "", out[-1]).strip().casefold() if out else None
            if key and key == prev_key:
                continue
            out.append(p)
        joined = " ".join(out)
        # Also catch comma/space-separated repeated short phrases ("Broken legs Broken legs")
        return re.sub(r"\b(\w+(?:\s+\w+){0,3})[.!?,\s]+\1(?=$|[.!?,\s])", r"\1", joined, flags=re.I)

    def transcribe_partial(self, pcm: np.ndarray) -> str:
        """Fast greedy transcription pass over trailing active speech for live ChatGPT-style captions."""
        if pcm.size < RATE // 3:
            return ""
        clipped = pcm[-10 * RATE:] if pcm.size > 10 * RATE else pcm
        samples = clipped.astype(np.float32) / 32768.0 if clipped.dtype == np.int16 else clipped.astype(np.float32)
        try:
            segments = self._decode(samples, fast=True)
        except (RuntimeError, ValueError, OSError):
            return ""
        return " ".join(segment["text"] for segment in segments).strip()

    def _decode(self, samples: np.ndarray, *, fast: bool = False) -> tuple[dict, ...]:
        kwargs = {
            "language": "en",
            "condition_on_previous_text": False,
            "hotwords": CLINICAL_HOTWORDS,
            "initial_prompt": CLINICAL_PROMPT,
            "compression_ratio_threshold": 2.0,
            "log_prob_threshold": -1.25,
            "no_speech_threshold": 0.65,
            "max_new_tokens": 96,
            "no_repeat_ngram_size": 3,
            "repetition_penalty": 1.08,
            "without_timestamps": True,
        }
        if fast or self.device == "cpu":
            kwargs.update({"beam_size": 1, "best_of": 1, "temperature": 0.0})
        else:
            kwargs.update({"beam_size": 2, "best_of": 1, "temperature": 0.0})
        segments, _ = self.model.transcribe(samples, **kwargs)
        kept = []
        prompt_cf = CLINICAL_PROMPT.casefold()
        for segment in segments:
            text = " ".join(segment.text.split()).strip()
            text_cf = text.casefold()
            if not text or text_cf == prompt_cf or _HALLUCINATION_RE.match(text):
                continue
            if len(text_cf) >= 8 and text_cf.rstrip(".!?,") in prompt_cf:
                continue
            comp_ratio = float(getattr(segment, "compression_ratio", 1.0) or 1.0)
            if comp_ratio > 2.05:
                continue
            no_speech = float(getattr(segment, "no_speech_prob", 0.0) or 0.0)
            avg_logprob = float(segment.avg_logprob)
            if avg_logprob < -1.05 or (no_speech > 0.60 and avg_logprob < -0.90):
                continue
            kept.append({
                "start_seconds": float(segment.start),
                "end_seconds": float(segment.end),
                "text": text,
                "asr_average_log_probability": float(segment.avg_logprob),
            })
        return tuple(kept)


class Piper:
    def __init__(self, settings: Settings):
        from piper_tts import PiperVoice

        self.voice = PiperVoice.load(str(settings.asset(VOICE)), config_path=str(settings.asset(VOICE + ".json")))

    def wave_bytes(self, text: str) -> bytes:
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            self.voice.synthesize_wav(text, wav)
        return output.getvalue()

    def speak(self, text: str, device: int | None = None) -> None:
        wav_bytes = self.reply_wave_bytes(text)
        if device is not None:
            import sounddevice as sd

            try:
                with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
                    rate = wav.getframerate()
                    pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
                host = sd.query_hostapis(sd.query_devices(device, "output")["hostapi"])["name"]
                extras = {"extra_settings": sd.WasapiSettings(auto_convert=True)} if "WASAPI" in host else {}
                sd.play(pcm, samplerate=rate, device=device, blocking=True, **extras)
                return
            except (sd.PortAudioError, ValueError, OSError):
                pass
        import winsound

        winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)

    def play_interruptible(self, text: str, cancel: Event, *, device: int | None = None,
                           on_level=None, on_tick=None) -> Playback:
        import inspect
        import time
        import numpy as np
        import sounddevice as sd

        with wave.open(io.BytesIO(self.reply_wave_bytes(text)), "rb") as wav:
            rate, pcm = wav.getframerate(), wav.readframes(wav.getnframes())
        far_16k = np.frombuffer(pcm, dtype=np.int16)
        if rate != 16000 and len(far_16k) > 1:
            target_len = max(1, int(round(len(far_16k) * 16000 / rate)))
            far_16k = np.interp(
                np.linspace(0.0, len(far_16k) - 1, target_len),
                np.arange(len(far_16k)),
                far_16k.astype(np.float32),
            ).astype(np.int16)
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
        accepts_far = False
        if on_tick is not None:
            try:
                sig = inspect.signature(on_tick)
                accepts_far = any(
                    p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.VAR_POSITIONAL,
                    )
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_far = False
        started_at = time.monotonic()
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", blocksize=round(rate * .02),
                                device=device, extra_settings=extra, callback=render,
                                finished_callback=finished.set) as stream:
            while not finished.wait(.04):
                if on_tick is not None:
                    if accepts_far and len(far_16k) > 0:
                        end_idx = min(len(far_16k), max(1280, int((time.monotonic() - started_at) * 16000)))
                        start_idx = max(0, end_idx - 1280)
                        on_tick(far_16k[start_idx:end_idx])
                    elif accepts_far:
                        on_tick(None)
                    else:
                        on_tick()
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
        try:
            model_path = settings.asset(f"wakeword/{settings.wake_model}")
        except FileNotFoundError:
            if Path(settings.wake_model).name != "hey_secverse_v0.1.onnx":
                raise
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
            bundled = (base / "assets" / "wakeword" / "hey_secverse_v0.1.onnx").resolve()
            if not bundled.is_file():
                raise
            model_path = bundled
        self.model = Model(
            wakeword_models=[str(model_path)],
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
        available = set(ort.get_available_providers())
        providers = (
            ["CUDAExecutionProvider", "CPUExecutionProvider"]
            if settings.execution_mode == "gpu" and "CUDAExecutionProvider" in available
            else ["CPUExecutionProvider"]
        )
        self.model = ort.InferenceSession(str(settings.asset("vad/silero_vad.onnx")),
                                          sess_options=options, providers=providers)
        self.provider = "CUDA" if "CUDAExecutionProvider" in self.model.get_providers() else "CPU"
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


def play_chime(kind: str = "wake", *, device: int | None = None) -> None:
    """Play a non-blocking audio cue for wake activation, confirmation, or 112 dispatch sirens."""
    from threading import Thread

    def _run() -> None:
        try:
            import numpy as np
            import sounddevice as sd

            rate = 16000
            if kind == "dispatch":
                # Urgent 3-pulse hi-lo emergency dispatch tone for incoming 112 assignments.
                pulses = []
                for f_hi, f_lo in ((880.0, 660.0), (880.0, 660.0), (987.77, 740.0)):
                    dur = int(rate * 0.14)
                    t = np.linspace(0.0, dur / rate, dur, endpoint=False)
                    env = np.sin(np.pi * np.arange(dur) / max(1, dur - 1)) ** 0.4
                    pulses.append(0.16 * env * np.sin(2.0 * np.pi * f_hi * t))
                    pulses.append(0.14 * env * np.sin(2.0 * np.pi * f_lo * t))
                    pulses.append(np.zeros(int(rate * 0.04), dtype=np.float64))
                tone = np.concatenate(pulses)
            else:
                freq_a, freq_b = (523.25, 783.99) if kind == "wake" else (659.25, 880.0)
                dur_a = int(rate * 0.065)
                dur_b = int(rate * 0.090)
                t_a = np.linspace(0.0, dur_a / rate, dur_a, endpoint=False)
                t_b = np.linspace(0.0, dur_b / rate, dur_b, endpoint=False)
                env_a = np.sin(np.pi * np.arange(dur_a) / max(1, dur_a - 1))
                env_b = np.sin(np.pi * np.arange(dur_b) / max(1, dur_b - 1))
                tone = np.concatenate([
                    0.08 * env_a * np.sin(2.0 * np.pi * freq_a * t_a),
                    0.09 * env_b * np.sin(2.0 * np.pi * freq_b * t_b),
                ])
            pcm = np.clip(tone * 32767.0, -32767, 32767).astype(np.int16)
            sd.play(pcm, samplerate=rate, device=device, blocking=False)
        except Exception:
            pass

    Thread(target=_run, daemon=True).start()
