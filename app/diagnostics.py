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
    import sounddevice as sd

    gpu = ""
    try:
        process = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,compute_cap,memory.total,memory.used,temperature.gpu",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=4, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        gpu = process.stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        gpu = f"Unavailable ({type(error).__name__})"
    host_apis = sd.query_hostapis()
    devices = [{"index": i, "name": device["name"], "api": host_apis[device["hostapi"]]["name"],
                "input": device["max_input_channels"], "output": device["max_output_channels"]}
               for i, device in enumerate(sd.query_devices())]
    return {
        "windows": platform.platform(),
        "python": sys.version.split()[0],
        "cpu_usage_pct": psutil.cpu_percent(),
        "ram_total_mib": psutil.virtual_memory().total // 2**20,
        "ram_used_mib": psutil.virtual_memory().used // 2**20,
        "gpu_driver_compute_vram_total_vram_used_temp": gpu,
        "audio_inputs": [{key: device[key] for key in ("index", "name", "api")}
                         for device in devices if device["input"]],
        "audio_outputs": [{key: device[key] for key in ("index", "name", "api")}
                          for device in devices if device["output"]],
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
    import tempfile

    import numpy as np
    import psutil

    from app.audio.medasr import MedASR
    from app.audio.models import RATE, Piper, Silero, WakeWord
    from app.encounters import Encounters
    from app.intelligence.controller import Controller
    from app.intelligence.provider import MedGemma
    from app.storage import Store

    checks = {}
    process = psutil.Process()

    def run(name, operation):
        started = perf_counter()
        try:
            detail = operation()
            ok = detail.pop("ok", True)
        except Exception as error:
            ok, detail = False, {"error": f"{type(error).__name__}: {error}"}
        checks[name] = {"ok": ok, "elapsed_ms": round((perf_counter() - started) * 1000),
                        "rss_mib": round(process.memory_info().rss / 2**20), **detail}

    run("assets", lambda: asset_integrity(settings))
    if not checks["assets"]["ok"]:
        return {"machine": machine(), "checks": checks}
    piper = asr = intelligence = None

    def synthesis():
        nonlocal piper
        piper = Piper(settings)
        return {"sample_frames": int(piper.sample(EXAMPLE).size)}

    run("piper", synthesis)

    def wake():
        sample = np.r_[np.zeros(RATE, "int16"), piper.sample(settings.wake_phrase), np.zeros(RATE, "int16")]
        model = WakeWord(settings)
        score = max(model.score(sample[i:i + 1280]) for i in range(0, sample.size - 1279, 1280))
        return {"score": score, "ok": score >= settings.wake_threshold}

    def vad():
        model = Silero(settings)
        sample = piper.sample(EXAMPLE)
        score = max(model.score(sample[i:i + 512]) for i in range(0, sample.size - 511, 512))
        return {"score": score, "ok": score >= .55}

    def language():
        nonlocal intelligence
        intelligence = MedGemma(settings)
        with tempfile.TemporaryDirectory(prefix="secverse-diagnostic-") as folder:
            controller = Controller(Encounters(Store(Path(folder)), lambda _: []), intelligence)
            result = controller.route("I'd like to open a fresh patient record.")
            return {"backend": intelligence.backend, "load_ms": intelligence.load_ms,
                    "fallback": intelligence.fallback_reason, "ok": result.valid and result.handled == ("start",),
                    "generation": asdict(result.generation) if result.generation else None}

    def transcription(config, count):
        nonlocal asr
        asr = MedASR(config)
        pcm = piper.sample(EXAMPLE)
        rows = [asr.transcribe(pcm) for _ in range(count)]
        return {"device": asr.device, "load_ms": asr.load_ms, "fallback": asr.fallback_reason,
                "runs_ms": [row.elapsed_ms for row in rows], "transcript": asdict(rows[-1]),
                "gpu_snapshot": machine()["gpu_driver_compute_vram_total_vram_used_temp"],
                "ok": bool(rows[-1].text)}

    try:
        if piper:
            run("wake_word", wake)
            run("vad", vad)
            run("medgemma", language)
            if benchmark:
                for device in ("cpu", "cuda"):
                    run(f"medasr_{device}_with_medgemma_resident",
                        lambda device=device: transcription(replace(settings, asr_device=device), 3))
                    asr = None
            else:
                run("medasr", lambda: transcription(settings, 1))
    finally:
        if intelligence:
            intelligence.close()
    return {"machine": machine(), "checks": checks}


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify SecVerse’s provisioned offline models")
    parser.add_argument("--block-network", action="store_true")
    parser.add_argument("--benchmark", action="store_true", help="Compare CPU and CUDA ASR with MedGemma resident")
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default=Settings.local().asr_device)
    parser.add_argument("--intelligence-backend", choices=("cpu", "gpu", "auto"), default="auto")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.block_network:
        block_python_network()
    settings = replace(Settings.local(), asr_device=args.device, intelligence_backend=args.intelligence_backend)
    result = validate(settings, args.benchmark)
    content = json.dumps(result, ensure_ascii=True, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content, encoding="utf-8")
    print(content, end="")
    return int(not all(item["ok"] for item in result["checks"].values()))


if __name__ == "__main__":
    sys.exit(main())
