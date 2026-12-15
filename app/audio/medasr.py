from __future__ import annotations

import re
from dataclasses import dataclass
from time import perf_counter

import numpy as np

from app.audio.models import RATE
from app.settings import Settings, offline_environment

WEIGHTS = "asr/medasr/model.safetensors"
MODEL_ID = "google/medasr"
FORMATTING = {"period": ".", "comma": ",", "colon": ":", "semicolon": ";", "question mark": "?",
              "new line": "\n", "newline": "\n", "new paragraph": "\n\n"}
MARKUP = re.compile(r"\{([^{}]+)\}|</s>|<s>|<pad>", re.I)


def normalize_transcript(raw: str) -> str:
    """Interpret explicit ASR control tokens without rewriting clinical words."""
    def replace(match: re.Match) -> str:
        token = match[1]
        if token is None:
            return ""
        return FORMATTING.get(" ".join(token.casefold().split()), match[0])

    text = MARKUP.sub(replace, raw)
    text = re.sub(r"[^\S\r\n]+([.,:;?])", r"\1", text)
    text = re.sub(r"[^\S\r\n]*\n[^\S\r\n]*", "\n", text)
    return text.strip()


@dataclass(frozen=True)
class Transcript:
    raw_text: str
    text: str
    elapsed_ms: int
    device: str
    decoding_context: str = "CTC greedy"


class MedASR:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.fallback_reason = None
        offline_environment()
        import torch
        from transformers import AutoModelForCTC, AutoProcessor

        self.torch = torch
        started = perf_counter()
        directory = settings.asset(WEIGHTS).parent
        torch.set_num_threads(min(torch.get_num_threads(), 4))
        self.processor = AutoProcessor.from_pretrained(directory, local_files_only=True, trust_remote_code=False)
        self.model = AutoModelForCTC.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False, use_safetensors=True).eval()
        self.device = "cpu"
        if settings.asr_device != "cpu":
            if not torch.cuda.is_available():
                if settings.asr_device == "cuda":
                    raise RuntimeError("CUDA was requested for MedASR and is unavailable.")
                self.fallback_reason = "CUDA is unavailable."
            else:
                try:
                    self.model.to("cuda")
                    self.device = "cuda"
                except RuntimeError as error:
                    if settings.asr_device == "cuda":
                        raise
                    self._fallback(error)
        self.load_ms = round((perf_counter() - started) * 1000)

    def _fallback(self, error: RuntimeError) -> None:
        self.fallback_reason = str(error)
        self.model.to("cpu")
        self.device = "cpu"
        self.torch.cuda.empty_cache()

    def transcribe(self, pcm: np.ndarray) -> Transcript:
        started = perf_counter()
        samples = pcm.astype(np.float32) / 32768.0 if pcm.dtype == np.int16 else pcm.astype(np.float32)
        if not samples.size or not np.any(samples):
            return Transcript("", "", 0, self.device)
        features = self.processor(samples, sampling_rate=RATE, return_tensors="pt", padding=True)
        try:
            raw = self._decode(features)
        except RuntimeError as error:
            if self.device != "cuda" or self.settings.asr_device != "auto":
                raise
            self._fallback(error)
            raw = self._decode(features)
        return Transcript(raw, normalize_transcript(raw), round((perf_counter() - started) * 1000), self.device)

    def _decode(self, features) -> str:
        inputs = {name: value.to(self.device) for name, value in features.items()}
        with self.torch.inference_mode():
            ids = self.model.generate(**inputs)
        return self.processor.batch_decode(ids, skip_special_tokens=False)[0]
