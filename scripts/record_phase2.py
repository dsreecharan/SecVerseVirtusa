from __future__ import annotations

import argparse
import json
import wave
from pathlib import Path
from time import monotonic

import numpy as np
import sounddevice as sd

from app.audio.capture import Capture
from app.audio.models import RATE


def record(seconds: float, microphone: int | None) -> np.ndarray:
    device = Capture(microphone)
    try:
        end = monotonic() + seconds
        frames = []
        while (remaining := end - monotonic()) > 0:
            frame = device.next(min(0.1, remaining))
            if device.take_loss() or not device.healthy():
                raise RuntimeError("Capture was interrupted. Repeat this recording.")
            if frame is not None:
                frames.append(frame.pcm)
        if not frames:
            raise RuntimeError("No microphone frames were available.")
        return np.concatenate(frames)
    finally:
        device.close()


def main():
    parser = argparse.ArgumentParser(description="Record consented human readings of the synthetic SecVerse script")
    parser.add_argument("--manifest", type=Path, default=Path("demo/unified-independent.jsonl"))
    parser.add_argument("--case", action="append", help="Case ID, repeat to select several cases")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--seconds", type=float, default=9)
    parser.add_argument("--microphone", type=int)
    parser.add_argument("--list-microphones", action="store_true")
    args = parser.parse_args()
    if args.list_microphones:
        for index, device in enumerate(sd.query_devices()):
            if device["max_input_channels"]:
                print(f"{index:3}  {device['name']} ({sd.query_hostapis(device['hostapi'])['name']})")
        return
    if not args.output or not args.case or not 2 <= args.seconds <= 20:
        parser.error("Provide --output and at least one --case, with 2–20 seconds per utterance.")
    available = {item["id"]: item for item in
                 (json.loads(line) for line in args.manifest.read_text(encoding="utf-8").splitlines() if line.strip())}
    if missing := set(args.case) - available.keys():
        parser.error("Unknown case IDs: " + ", ".join(sorted(missing)))
    cases = [available[identifier] for identifier in dict.fromkeys(args.case)]
    if any(not item["id"].replace("-", "").isalnum() for item in cases):
        parser.error("Case IDs must contain only letters, digits, and hyphens.")
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = args.output / "cases.jsonl"
    if manifest.exists():
        saved = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
        if saved != cases:
            parser.error("This output folder already has a different case manifest.")
    else:
        manifest.write_text("".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases), encoding="utf-8")
    print("Record only the displayed synthetic text. Use a private speaker code for the folder.")
    for case in cases:
        for index, turn in enumerate(case["turns"], 1):
            path = args.output / f"{case['id']}__{index:02d}.wav"
            if path.exists():
                print(f"Already recorded {path.name}")
                continue
            input(f"\n{case['id']} · {turn['text']}\nPress Enter when the speaker is ready. ")
            print("Speak now.", flush=True)
            pcm = record(args.seconds, args.microphone)
            with path.open("xb") as stream, wave.open(stream, "wb") as wav:
                wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                wav.writeframes(pcm.astype("<i2").tobytes())
            print(f"Saved {path.name}")


if __name__ == "__main__":
    main()
