from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

EXECUTION_MODES = ("both", "gpu", "cpu")


def execution_mode_asr_device(mode: str) -> str:
    """Map user compute mode ('both', 'gpu', 'cpu') to Whisper's asr_device setting."""
    return {"cpu": "cpu", "gpu": "cuda", "both": "auto"}.get(mode, "auto")


def load_preferences(data_dir: Path) -> dict:
    root = data_dir.resolve()
    path = (root / "preferences.json").resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_preferences(data_dir: Path, **updates) -> dict:
    root = data_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = (root / "preferences.json").resolve()
    if not path.is_relative_to(root):
        raise ValueError("Preferences path escaped data directory")
    payload = load_preferences(root)
    payload.update({k: v for k, v in updates.items() if v is not None})
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def load_saved_execution_mode(data_dir: Path) -> str:
    payload = load_preferences(data_dir)
    mode = str(payload.get("execution_mode", "both")).lower()
    return mode if mode in EXECUTION_MODES else "both"


def save_execution_mode(data_dir: Path, mode: str) -> None:
    if mode not in EXECUTION_MODES:
        raise ValueError(f"Unsupported execution mode: {mode}")
    save_preferences(data_dir, execution_mode=mode)


@dataclass(frozen=True)
class Settings:
    models: Path
    data: Path
    microphone: int | None = None
    speaker: int | None = None
    execution_mode: str = "both"
    asr_device: str = "auto"
    compute: str = "int8_float16"
    wake_model: str = "hey_secverse_v0.1.onnx"
    wake_phrase: str = "Hey SecVerse"
    wake_threshold: float = 0.5
    noise_suppression: bool = True
    continuous_conversation: bool = True
    barge_in: bool = True
    bystander_filter: bool = True
    silence_seconds: float = 0.55
    long_silence_seconds: float = 0.90
    follow_up_seconds: float = 12
    encounter_listen_seconds: float = 45
    simulator_scenario: str = "transport-demo"
    simulator_interval_seconds: float = 12

    @classmethod
    def local(cls) -> Settings:
        root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
        default_data = Path(os.environ.get("LOCALAPPDATA", root / "data")) / "SecVerse"
        resolved_data = Path(os.environ.get("SECVERSE_DATA", default_data)).resolve()
        saved_mode = load_saved_execution_mode(resolved_data)
        prefs = load_preferences(resolved_data)
        return cls(
            Path(os.environ.get("SECVERSE_MODELS", root / "models")).resolve(),
            resolved_data,
            execution_mode=saved_mode,
            asr_device=execution_mode_asr_device(saved_mode),
            continuous_conversation=bool(prefs.get("continuous_conversation", True)),
            barge_in=bool(prefs.get("barge_in", True)),
            bystander_filter=bool(prefs.get("bystander_filter", True)),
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
