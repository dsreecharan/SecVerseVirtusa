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
    parser.add_argument("--device", choices=("both", "auto", "gpu", "cuda", "cpu"), default=None)
    parser.add_argument("--compute", choices=("float16", "int8_float16"), default=Settings.local().compute)
    parser.add_argument("--microphone", type=int)
    parser.add_argument("--speaker", type=int)
    parser.add_argument("--raw-mic", action="store_true", help="Bypass WebRTC noise suppression")
    parser.add_argument("--wake-model", default="hey_secverse_v0.1.onnx")
    parser.add_argument("--wake-phrase", default="Hey SecVerse")
    parser.add_argument("--follow-up-seconds", type=float, default=12, help="Idle time for standby follow-up")
    parser.add_argument("--encounter-listen-seconds", type=float, default=45, help="Idle time within an encounter")
    parser.add_argument("--simulator-scenario", choices=tuple(SCENARIOS), default="transport-demo")
    parser.add_argument("--simulator-interval", type=float, default=12, help="Seconds between simulator samples")
    parser.add_argument("--self-test", type=Path, metavar="JSON", help="Run an offline local model check and exit")
    parser.add_argument("--self-test-encounter", action="store_true", help="Include an isolated synthetic encounter in the self-test")
    parser.add_argument("--prune-exports-after-days", type=int, metavar="DAYS", help="Preview older closed-encounter exports")
    parser.add_argument("--apply-export-retention", action="store_true", help="Remove the expired plaintext export copies")
    args = parser.parse_args()
    if args.self_test_encounter and not args.self_test:
        parser.error("--self-test-encounter requires --self-test")
    if args.apply_export_retention and args.prune_exports_after_days is None:
        parser.error("--apply-export-retention requires --prune-exports-after-days")
    if args.prune_exports_after_days is not None and args.prune_exports_after_days < 1:
        parser.error("Export retention must be at least one day")
    if not all(1 <= value <= 1800 for value in (
            args.follow_up_seconds, args.encounter_listen_seconds, args.simulator_interval)):
        parser.error("Listening durations and the simulator interval must be between 1 and 1800 seconds.")
    base = Settings.local()
    mode = base.execution_mode
    asr_dev = base.asr_device
    if args.device is not None:
        mode = {"cpu": "cpu", "gpu": "gpu", "cuda": "gpu"}.get(args.device, "both")
        asr_dev = {"cpu": "cpu", "gpu": "cuda", "cuda": "cuda"}.get(args.device, "auto")
    settings = replace(base, execution_mode=mode, asr_device=asr_dev, compute=args.compute, microphone=args.microphone,
                       speaker=args.speaker, noise_suppression=not args.raw_mic, wake_model=args.wake_model,
                       wake_phrase=args.wake_phrase, follow_up_seconds=args.follow_up_seconds,
                       encounter_listen_seconds=args.encounter_listen_seconds,
                       simulator_scenario=args.simulator_scenario, simulator_interval_seconds=args.simulator_interval)
    if args.prune_exports_after_days is not None:
        from app.retention import expired_exports
        from app.storage import Store

        result = expired_exports(Store(settings.data), settings.data / "exports", args.prune_exports_after_days,
                                 apply=args.apply_export_retention)
        print(json.dumps(result, indent=2))
        return 0
    if args.self_test:
        try:
            from app.diagnostics import block_python_network, validate

            block_python_network()
            result = validate(settings, benchmark=False)
            if args.self_test_encounter and all(check["ok"] for check in result["checks"].values()):
                from app.qualification import encounter_self_test

                result["checks"]["encounter"] = encounter_self_test(settings)
        except Exception:
            result = {"checks": {"startup": {"ok": False, "error": traceback.format_exc()}}}
        args.self_test.parent.mkdir(parents=True, exist_ok=True)
        args.self_test.write_text(json.dumps(result, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        return 0 if all(check["ok"] for check in result["checks"].values()) else 1
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication

    from app.ui import Window

    app = QApplication([sys.argv[0]])
    if app.font().pointSizeF() <= 0:
        app.setFont(QFont("Segoe UI", 10))
    app.setApplicationName("SecVerse Edge")
    window = Window(settings, listen=not args.no_mic, demonstration=args.synthetic_audio)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
