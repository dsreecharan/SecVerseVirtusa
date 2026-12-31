from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from time import perf_counter

from app.settings import Settings

EXAMPLE = (
    "Patient reports left shoulder pain. Oxygen was started. Blood pressure was one twenty over eighty. "
    "The paramedic reports aspirin was given."
)


def block_python_network() -> None:
    def audit(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}:
            raise RuntimeError(f"Network call blocked by the offline integration test: {event}")

    sys.addaudithook(audit)


def machine() -> dict:
    import psutil

    from app.audio.capture import windows_audio_devices

    gpu = ""
    try:
        process = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,compute_cap,memory.total,memory.used,temperature.gpu",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=4, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        gpu = process.stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        gpu = f"Unavailable ({type(error).__name__})"
    audio_inputs, audio_outputs = windows_audio_devices()
    return {
        "windows": platform.platform(),
        "python": sys.version.split()[0],
        "cpu_usage_pct": psutil.cpu_percent(),
        "ram_total_mib": psutil.virtual_memory().total // 2**20,
        "ram_used_mib": psutil.virtual_memory().used // 2**20,
        "gpu_driver_compute_vram_total_vram_used_temp": gpu,
        "audio_inputs": audio_inputs,
        "audio_outputs": audio_outputs,
    }


def levenshtein(first, second) -> int:
    row = list(range(len(second) + 1))
    for i, word in enumerate(first, 1):
        next_row = [i]
        for j, other in enumerate(second, 1):
            next_row.append(min(next_row[-1] + 1, row[j] + 1, row[j - 1] + (word != other)))
        row = next_row
    return row[-1]


def asset_integrity(settings: Settings) -> dict:
    manifest = Path(__file__).resolve().parents[1] / "config" / "models.json"
    models = json.loads(manifest.read_text(encoding="utf-8"))
    checked = 0
    for model in models:
        for name, expected in model["files"].items():
            with settings.asset(name).open("rb") as asset:
                actual = hashlib.file_digest(asset, "sha256").hexdigest()
            if actual != expected:
                raise ValueError(f"Checksum mismatch for {name}")
            checked += 1
    return {"verified_weights_and_graphs": checked}


def validate(settings: Settings, benchmark: bool) -> dict:
    import re

    import numpy as np
    import psutil

    from app.audio.models import RATE, Piper, Silero, WakeWord, Whisper, extract_wake_command, uses_native_wake_model
    from app.clinical.models import ClinicalModels

    output = {"machine": machine(), "checks": {}}
    checks = output["checks"]
    process = psutil.Process()

    def run(name, operation):
        started = perf_counter()
        print(f"Checking {name}", file=sys.stderr, flush=True)
        try:
            payload = operation()
            checks[name] = {"ok": True, "ms": round((perf_counter() - started) * 1000), **payload}
        except Exception as error:
            checks[name] = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        checks[name]["process_rss_mib"] = process.memory_info().rss // 2**20

    samples = np.empty(0, dtype=np.int16)
    wake_sample = np.empty(0, dtype=np.int16)

    def voice():
        nonlocal samples, wake_sample
        piper = Piper(settings)
        samples = piper.sample(EXAMPLE)
        probe_phrase = settings.wake_phrase if uses_native_wake_model(settings) else "Hey Jarvis"
        wake_sample = np.concatenate((np.zeros(RATE, dtype=np.int16),
                                      piper.sample(probe_phrase), np.zeros(RATE, dtype=np.int16)))
        if not samples.size or not samples.any():
            raise RuntimeError("Piper returned silent audio")
        return {"provider": "CPU / ONNX", "audio_seconds": round(samples.size / RATE, 2)}

    def detection():
        model = WakeWord(settings)
        scores = [model.score(wake_sample[i:i + 1280]) for i in range(0, len(wake_sample) - 1279, 1280)]
        secverse_matched, _ = extract_wake_command(settings.wake_phrase, settings.wake_phrase)
        return {
            "provider": "CPU / ONNX" if uses_native_wake_model(settings) else "CPU / ONNX + VAD-gated ASR",
            "wake_model": settings.wake_model,
            "wake_phrase": settings.wake_phrase,
            "peak_score": max(scores),
            "above_threshold": max(scores) >= model.threshold and secverse_matched,
        }

    def speech():
        model = Silero(settings)
        quiet = [model.score(np.zeros(512, dtype=np.int16)) for _ in range(20)]
        scores = [model.score(samples[i:i + 512]) for i in range(0, len(samples) - 511, 512)]
        if not scores or max(scores) <= 0.5 or max(quiet) >= 0.5:
            raise RuntimeError("Silero failed to distinguish the synthetic dictation from silence")
        return {"provider": "CPU / ONNX", "speech_peak": max(scores), "silence_peak": max(quiet)}

    def transcription(config, iterations):
        model = Whisper(config)
        before = machine()["gpu_driver_compute_vram_total_vram_used_temp"]
        results = [model.transcribe(samples) for _ in range(iterations)]
        result = results[-1]
        if not result.text:
            raise RuntimeError("Whisper returned an empty transcript")
        expected = re.findall(r"\w+", EXAMPLE.casefold())
        actual = re.findall(r"\w+", result.text.casefold())
        return {
            **asdict(result),
            "wer": round(levenshtein(expected, actual) / len(expected), 4),
            "run_ms": [attempt.elapsed_ms for attempt in results],
            "fallback": model.fallback_reason,
            "gpu_sample_after_load": before,
        }

    run("local_asset_hashes", lambda: asset_integrity(settings))
    run("piper", voice)
    run("wakeword", detection)
    run("silero", speech)
    if benchmark:
        for compute in ("float16", "int8_float16"):
            run(compute, lambda: transcription(replace(settings, asr_device="cuda", compute=compute), 3))
        run("cpu_int8", lambda: transcription(replace(settings, asr_device="cpu"), 2))
    else:
        run("whisper", lambda: transcription(settings, 1))

    def clinical():
        engine = ClinicalModels(settings)
        start = perf_counter()
        entities = [asdict(entity) for entity in engine.extract(EXAMPLE)]
        first_ms = round((perf_counter() - start) * 1000)
        counts = {kind: sum(item["kind"] == kind for item in entities)
                  for kind in ("medication", "procedure", "finding", "vital")}
        if not all(counts.values()):
            raise RuntimeError(f"Clinical smoke test missing model entities: {counts}")
        start = perf_counter()
        repeated = [asdict(entity) for entity in engine.extract(EXAMPLE)]
        repeat_ms = round((perf_counter() - start) * 1000, 3)
        if repeated != entities:
            raise RuntimeError("Exact-repeat inference cache changed the extracted entities")
        starts = []
        for sample in ("The patient reports dizziness.", "A splint was applied on the right wrist.",
                       "The patient denies nausea and reports left ankle pain."):
            start = perf_counter()
            engine.extract(sample)
            starts.append(round((perf_counter() - start) * 1000))
        return {"provider": "CPU / PyTorch", "inference_ms": first_ms, "warm_distinct_ms": starts,
                "exact_repeat_ms": repeat_ms, "counts": counts, "entities": entities}

    run("clinical", clinical)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the local SecVerse model and hardware diagnostics")
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--block-network", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.block_network:
        block_python_network()
    report = validate(Settings.local(), args.benchmark)
    content = json.dumps(report, ensure_ascii=True, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content + "\n", encoding="utf-8")
    print(content)
    return 0 if all(item["ok"] for item in report["checks"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
