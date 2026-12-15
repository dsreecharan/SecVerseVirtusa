from __future__ import annotations

import argparse
import gc
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from app.audio.medasr import MedASR
from app.audio.models import Piper
from app.diagnostics import block_python_network
from app.intelligence.provider import MedGemma
from app.intelligence.schema import parse_plan
from app.settings import Settings
from scripts.unified_eval import Resources, distribution

STATEMENT = "The patient denies nausea and reports pain in the left shoulder."
PROMPT = json.dumps({"active": True, "state": "active", "closure_pending": False, "entries": [],
                     "recent": [], "utterance": STATEMENT}, separators=(",", ":"))


def benchmark(settings: Settings, count: int):
    piper = Piper(settings)
    speech = piper.sample(STATEMENT)
    results = {}
    with Resources() as resources:
        language = MedGemma(settings)
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="medasr") as pool:
                for device in ("cpu", "cuda"):
                    try:
                        asr = MedASR(replace(settings, asr_device=device))
                        first = asr.transcribe(speech)
                        solo, parallel = [], []
                        for simultaneous, group in ((False, solo), (True, parallel)):
                            for _ in range(count):
                                started = perf_counter()
                                if simultaneous:
                                    pending = pool.submit(asr.transcribe, speech)
                                    generation = language.propose(PROMPT)
                                    transcript = pending.result()
                                else:
                                    transcript = asr.transcribe(speech)
                                    generation = language.propose(PROMPT)
                                parse_plan(generation.text)
                                if transcript.text != first.text:
                                    raise ValueError("Concurrent inference changed the transcription")
                                group.append({"wall_ms": round((perf_counter() - started) * 1000),
                                              "asr_ms": transcript.elapsed_ms, "generation_ms": generation.elapsed_ms,
                                              "first_token_ms": generation.first_token_ms,
                                              "decode_tokens_per_second": generation.tokens_per_second})
                        results[device] = {"asr_initialization_ms": asr.load_ms, "asr_first_ms": first.elapsed_ms,
                                           "transcript": first.text, "serial": solo, "overlap": parallel,
                                           "serial_wall_ms": distribution([item["wall_ms"] for item in solo]),
                                           "overlap_wall_ms": distribution([item["wall_ms"] for item in parallel])}
                    except (RuntimeError, OSError, ValueError) as error:
                        results[device] = {"error": f"{type(error).__name__}: {error}"}
                    finally:
                        asr = None
                        gc.collect()
        finally:
            language.close()
    return {"intelligence": language.backend, "intelligence_load_ms": language.load_ms,
            "results": results, "resources": resources.summary()}


def main():
    parser = argparse.ArgumentParser(description="Compare serial and overlapping local ASR and MedGemma inference")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.count <= 10:
        parser.error("Choose between one and ten repetitions.")
    block_python_network()
    report = benchmark(Settings.local(), args.count)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(report, indent=2, ensure_ascii=True)
    args.output.write_text(content + "\n", encoding="utf-8")
    print(content)
    return int(any("error" in item for item in report["results"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
