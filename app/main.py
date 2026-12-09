from __future__ import annotations

import argparse
import json
import sys
import traceback
from dataclasses import replace
from pathlib import Path

from app.settings import Settings
from app.simulator import SCENARIOS


def main() -> int:
    parser = argparse.ArgumentParser(description="SecVerse Edge clinical command center")
    parser.add_argument("--no-mic", action="store_true", help="Start without opening a microphone")
    parser.add_argument("--synthetic-audio", action="store_true", help="Enable a Piper-generated audio input field")
    parser.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--compute", choices=("float16", "int8_float16"), default=Settings.local().compute)
    parser.add_argument("--microphone", type=int)
    parser.add_argument("--wake-model", default="hey_jarvis_v0.1.onnx")
    parser.add_argument("--wake-phrase", default="Hey Jarvis")
    parser.add_argument("--follow-up-seconds", type=float, default=12, help="Idle time for standby follow-up")
    parser.add_argument("--encounter-listen-seconds", type=float, default=45, help="Idle time within an encounter")
    parser.add_argument("--simulator-scenario", choices=tuple(SCENARIOS), default="transport-demo")
    parser.add_argument("--simulator-interval", type=float, default=12, help="Seconds between simulator samples")
    parser.add_argument("--self-test", type=Path, metavar="JSON", help="Run an offline local model check and exit")
    args = parser.parse_args()
    if not all(1 <= value <= 1800 for value in (
            args.follow_up_seconds, args.encounter_listen_seconds, args.simulator_interval)):
        parser.error("Listening durations and the simulator interval must be between 1 and 1800 seconds.")
    settings = replace(Settings.local(), asr_device=args.device, compute=args.compute, microphone=args.microphone,
                       wake_model=args.wake_model, wake_phrase=args.wake_phrase,
                       follow_up_seconds=args.follow_up_seconds, encounter_listen_seconds=args.encounter_listen_seconds,
                       simulator_scenario=args.simulator_scenario, simulator_interval_seconds=args.simulator_interval)
    if args.self_test:
        try:
            from app.diagnostics import block_python_network, validate

            block_python_network()
            result = validate(settings, benchmark=False)
        except Exception:
            result = {"checks": {"startup": {"ok": False, "error": traceback.format_exc()}}}
        args.self_test.parent.mkdir(parents=True, exist_ok=True)
        args.self_test.write_text(json.dumps(result, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        return 0 if all(check["ok"] for check in result["checks"].values()) else 1
    from PySide6.QtWidgets import QApplication

    from app.ui import Window

    app = QApplication([sys.argv[0]])
    app.setApplicationName("SecVerse Edge")
    window = Window(settings, listen=not args.no_mic, demonstration=args.synthetic_audio)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
