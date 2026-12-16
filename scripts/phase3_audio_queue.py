from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from queue import Queue
from threading import Event, Lock, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np

from app.audio.capture import CHUNK, Capture, Segmenter
from app.audio.models import RATE, Playback
from app.diagnostics import block_python_network
from app.settings import Settings
from app.voice import VoiceService
from app.worker import Worker
from scripts.demo import segment


class ReplayCapture(Capture):
    """Use the production callback, queue, and playback gate with a scripted input device."""

    def __init__(self):
        self.frames = Queue(maxsize=128)
        self.enabled = Event()
        self.enabled.set()
        self.gate = Lock()
        self.lost = False
        self.last_callback = monotonic()
        self.stream = SimpleNamespace(active=True, close=lambda: None)
        self.maximum_queued_frames = 0

    def push(self, pcm: np.ndarray) -> None:
        self._receive(pcm, len(pcm), None, SimpleNamespace(input_overflow=False))
        self.maximum_queued_frames = max(self.maximum_queued_frames, self.frames.qsize())


def run() -> dict:
    with tempfile.TemporaryDirectory(prefix="secverse-replay-") as scratch:
        settings = replace(Settings.local(), data=Path(scratch))
        worker = Worker(settings, listen=True)
        worker.service = VoiceService(settings)
        worker.segmenter = Segmenter(worker.service.vad, settings.silence_seconds)
        worker.current = worker.service.encounters.current()
        piper = worker.service.piper
        reply, _ = worker.service.route(segment(worker.service, piper.sample("Start a patient record.")), "synthetic_audio")
        assert "started" in reply.text
        worker.publish()
        capture = ReplayCapture()
        worker.capture = capture
        states = []
        outputs = []
        worker.state.connect(states.append)
        worker.response.connect(outputs.append)
        echo = np.concatenate((piper.sample("Close encounter."), np.zeros(RATE, dtype=np.int16)))
        echo_frames = 0
        frames_during_inference = 0

        def playback(text, cancel, **_):
            # Produce real reply audio and inject a separate simulated loudspeaker echo.
            # The device callback must suppress those frames before they reach Silero.
            piper.reply_wave_bytes(text)
            nonlocal echo_frames
            assert not capture.enabled.is_set()
            for offset in range(0, len(echo), CHUNK):
                capture.push(echo[offset:offset + CHUNK])
                echo_frames += 1
            return Playback(monotonic(), not cancel.is_set())

        piper.play_interruptible = playback
        worker.arm()

        def replay(phrases: tuple[str, ...]) -> None:
            clips = [piper.sample(phrase) for phrase in phrases]
            silence = np.zeros(round(RATE * 0.97), dtype=np.int16)
            pcm = np.concatenate([np.zeros(RATE // 4, dtype=np.int16),
                                  *(value for clip in clips for value in (clip, silence)), silence])

            def feed():
                nonlocal frames_during_inference
                began = monotonic()
                for offset in range(0, len(pcm), CHUNK):
                    sleep(max(0, began + offset / RATE - monotonic()))
                    capture.push(pcm[offset:offset + CHUNK])
                    if states and states[-1].startswith("Processing"):
                        frames_during_inference += 1

            producer = Thread(target=feed)
            producer.start()
            try:
                while producer.is_alive() or not capture.frames.empty() or worker.pending_voice:
                    worker.read_microphone()
                    worker.play_when_idle()
            finally:
                producer.join()

        replay(("Patient reports severe left shoulder pain.", "Heart rate is 102 beats per minute."))
        labels = {event["label"].casefold() for event in worker.current["events"]}
        replay(("Read back pending entries.",))
        replay(("Confirm that entry.",))
        confirmed = [event["label"] for event in worker.current["events"] if event["verification"] == "confirmed"]
        before = worker.current["revision"]
        maximum_queued = capture.maximum_queued_frames
        for _ in range(130):
            capture.push(np.zeros(CHUNK, dtype=np.int16))
        worker.read_microphone()
        worker.play_when_idle()
        capture.stream.active = False
        worker.read_microphone()
        audit = worker.service.store.audit(worker.service.encounters.active_id)
        reasons = [item["details"]["reason"] for item in audit if item["action"] == "audio_capture_interrupted"]
        result = {"queued_frames_before_overflow_check": maximum_queued,
                  "frames_received_during_inference": frames_during_inference,
                  "echo_frames_sent": echo_frames, "confirmation": confirmed, "replies": outputs,
                  "interruption_audit_after_revision": before, "interruption_reasons": reasons,
                  "checks": {
                      "both_real_model_utterances": {"left shoulder pain", "heart rate"} <= labels,
                      "frames_arrived_while_processing": frames_during_inference > 0,
                      "live_source_readback_confirmed_once": len(confirmed) == 1,
                      "echo_did_not_request_close": not worker.current["close_requested"],
                      "playback_gate_applied": echo_frames > 0 and any("microphone paused" in state for state in states),
                      "overflow_audited": "microphone buffer overflow" in reasons,
                      "disconnection_audited": "microphone disconnected" in reasons}}
        return result


def main():
    parser = argparse.ArgumentParser(description="Qualify paced synthetic speech through the Windows worker and input queue")
    parser.add_argument("--output", type=Path, default=Path("data/phase3/audio-queue.json"))
    args = parser.parse_args()
    block_python_network()
    result = run()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result["checks"]))
    if not all(result["checks"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
