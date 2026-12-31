from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    models: Path
    data: Path
    microphone: int | None = None
    speaker: int | None = None
    asr_device: str = "auto"
    compute: str = "int8_float16"
    wake_model: str = "hey_secverse_v0.1.onnx"
    wake_phrase: str = "Hey SecVerse"
    wake_threshold: float = 0.5
    noise_suppression: bool = True
    continuous_conversation: bool = True
    barge_in: bool = True
    silence_seconds: float = 0.7
    long_silence_seconds: float = 1.15
    follow_up_seconds: float = 12
    encounter_listen_seconds: float = 45
    simulator_scenario: str = "transport-demo"
    simulator_interval_seconds: float = 12

    @classmethod
    def local(cls) -> Settings:
        root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
        default_data = Path(os.environ.get("LOCALAPPDATA", root / "data")) / "SecVerse"
        return cls(
            Path(os.environ.get("SECVERSE_MODELS", root / "models")).resolve(),
            Path(os.environ.get("SECVERSE_DATA", default_data)).resolve(),
        )

    def asset(self, relative: str) -> Path:
        root = self.models.resolve()
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Local model paths must stay inside the configured models directory")
        if not path.is_file() or not path.stat().st_size:
            raise FileNotFoundError(f"Missing model asset: {relative}")
        return path


def offline_environment() -> None:
    os.environ.update({
        "HF_HUB_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "TOKENIZERS_PARALLELISM": "false",
    })
