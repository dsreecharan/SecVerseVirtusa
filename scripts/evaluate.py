from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

import numpy as np
from scipy.signal import lfilter

from app.audio.models import RATE, Piper, Whisper
from app.clinical.events import extract_events
from app.clinical.models import ClinicalModels
from app.diagnostics import block_python_network, levenshtein
from app.settings import Settings


def words(text: str) -> list[str]:
    return re.findall(r"[\w]+", text.casefold())


def name(text: str) -> str:
    return " ".join(words(text)).removeprefix("the ").removeprefix("a ")


def noisy(pcm: np.ndarray, rng: np.random.Generator, snr_db: float) -> np.ndarray:
    samples = pcm.astype(np.float64)
    time = np.arange(len(samples)) / RATE
    background = lfilter([0.05], [1, -0.95], rng.standard_normal(len(samples)))
    background += 0.14 * np.sin(2 * np.pi * 82 * time) + 0.07 * np.sin(2 * np.pi * 132 * time)
    energy = np.sqrt(np.mean(samples ** 2)) / np.sqrt(np.mean(background ** 2))
    return np.clip(samples + background * energy * 10 ** (-snr_db / 20), -32768, 32767).astype(np.int16)


def pair(expected: list, produced: list) -> tuple[list, list]:
    matched = []
    unmatched = list(produced)
    for target in expected:
        event = next((item for item in unmatched if item["kind"] == target["kind"]
                      and name(item["label"]) == name(target["label"])), None)
        if event:
            unmatched.remove(event)
        matched.append((target, event))
    return matched, unmatched


def ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def report(rows: list[dict]) -> dict:
    matches = [item for row in rows for item in row["matches"]]
    truth = Counter(item[0]["kind"] for item in matches)
    found = Counter(item["kind"] for row in rows for item in row["events"])
    hits = Counter(item[0]["kind"] for item in matches if item[1])
    by_kind = {kind: {"precision": ratio(hits[kind], found[kind]), "recall": ratio(hits[kind], truth[kind]),
                      "f1": ratio(2 * hits[kind], found[kind] + truth[kind])}
               for kind in sorted(truth.keys() | found.keys())}
    fields = {}
    for key in ("dose", "dose_unit", "route", "value", "unit", "time", "relative", "assertion"):
        tested = [(target, event) for target, event in matches if key in target]
        correct = 0
        for target, event in tested:
            if event:
                value = {"time": event.get("clinical_time"), "relative": bool(event.get("related_event_id")),
                         "assertion": event["assertion"]}.get(key, event["fields"].get(key))
                correct += str(value).casefold() == str(target[key]).casefold()
        fields[key] = {"correct": correct, "tested": len(tested), "accuracy": ratio(correct, len(tested))}
    return {
        "word_error_rate": ratio(sum(row["word_edits"] for row in rows), sum(row["words"] for row in rows)),
        "missing_term_rate": ratio(sum(row["missing_terms"] for row in rows), sum(row["terms"] for row in rows)),
        "entity_scores": by_kind,
        "field_scores": fields,
        "unsupported_assertions": sum(row["unsupported_assertions"] for row in rows),
        "drafts_requiring_human_review": sum(bool(row["correction_needed"]) for row in rows),
        "samples": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Score synthetic SecVerse dictation with local models")
    parser.add_argument("--manifest", type=Path, default=Path("demo/evaluation.json"))
    parser.add_argument("--output", type=Path, default=Path("data/evaluation.json"))
    args = parser.parse_args()
    block_python_network()
    cases = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not cases:
        raise ValueError("Evaluation manifest has no cases")
    settings = Settings.local()
    piper, whisper, clinical = Piper(settings), Whisper(settings), ClinicalModels(settings)
    conditions = {"clean": [], "synthetic_noise_10db": []}
    rng = np.random.default_rng(724)
    for index, case in enumerate(cases, 1):
        pcm = piper.sample(case["transcript"])
        reference = {"id": "previous-fixture-entry", "clinical_time": case["reference_clock"],
                     "time_source": "stated_clock"} if "reference_clock" in case else None
        for condition, samples in zip(conditions, (pcm, noisy(pcm, rng, 10))):
            observation = whisper.transcribe(samples)
            events = extract_events(observation.text, clinical.extract(observation.text), reference)
            matches, extra = pair(case["expected"], events)
            full_text = " " + name(observation.text) + " "
            missing = sum(f" {name(term)} " not in full_text for term in case["terms"])
            asserted = {"reported", "completed"}
            unsupported = sum(event["assertion"] in asserted and event["kind"] != "observation" for event in extra)
            unsupported += sum(bool(event and event["assertion"] in asserted and event["assertion"] != target["assertion"])
                               for target, event in matches)
            conditions[condition].append({
                "id": index, "target": case["transcript"], "transcript": observation.text,
                "latency_ms": observation.elapsed_ms, "words": len(words(case["transcript"])),
                "word_edits": levenshtein(words(case["transcript"]), words(observation.text)),
                "missing_terms": missing, "terms": len(case["terms"]), "unsupported_assertions": unsupported,
                "correction_needed": bool(extra or any(not event or event["unresolved"]
                                                       or event["assertion"] != target["assertion"]
                                                       for target, event in matches)),
                "matches": matches, "events": events,
            })
    result = {"provider": f"{whisper.device} / {whisper.compute}", "voice": "Piper Lessac en_US",
              "conditions": {key: report(rows) for key, rows in conditions.items()}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(json.dumps({key: {metric: value for metric, value in scores.items() if metric != "samples"}
                      for key, scores in result["conditions"].items()}, indent=2))


if __name__ == "__main__":
    main()
