from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

from app.diagnostics import block_python_network
from app.settings import Settings
from app.voice import VoiceService
from scripts.demo import segment

COMMANDS = ("Start a patient record.", "Read back pending entries.", "Give me the patient summary.")
DICTATION = (
    "Patient reports severe pain in the left shoulder and mild pain in the right wrist.",
    "At fourteen ten a splint was applied to the right wrist.",
    "Heart rate is one hundred and eight beats per minute and oxygen saturation is ninety-six percent.",
)


def main():
    parser = argparse.ArgumentParser(description="Measure the offline reply path with real-time synthetic PCM")
    parser.add_argument("--output", type=Path, default=Path("data/phase2/paced-latency.json"))
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("--rounds must be between 1 and 20")
    block_python_network()
    rows = []
    with tempfile.TemporaryDirectory(prefix="secverse-paced-") as directory:
        service = VoiceService(replace(Settings.local(), data=Path(directory)))
        for command, dictation in zip(COMMANDS * args.rounds, DICTATION * args.rounds):
            for kind, text in (("command", command), ("dictation", dictation)):
                audio = segment(service, service.piper.sample(text), realtime=True)
                reply, result = service.route(audio, "synthetic_audio")
                started = perf_counter()
                service.piper.reply_wave_bytes(reply.text)
                tts = round((perf_counter() - started) * 1000)
                rows.append({"kind": kind, "reference": text, "text": result["text"], "reply": reply.text,
                             "device": result["device"], "asr_ms": result["elapsed_ms"],
                             "speech_end_to_reply_ms": result["capture_to_reply_ms"],
                             "speech_end_to_audio_ready_ms": result["capture_to_reply_ms"] + tts})
    summary = {}
    for kind in ("command", "dictation"):
        values = [row["speech_end_to_audio_ready_ms"] for row in rows if row["kind"] == kind]
        summary[kind] = {"samples": len(values), "median_ms": median(values),
                         "p95_ms": round(quantiles(values, n=20, method="inclusive")[-1]), "max_ms": max(values)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"summary": summary, "samples": rows}, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
