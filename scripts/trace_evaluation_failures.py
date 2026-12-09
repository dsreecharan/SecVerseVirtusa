from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from app.clinical.models import ClinicalModels
from app.diagnostics import block_python_network
from app.settings import Settings
from scripts.phase2_eval import field_results, matches, normalized_words


def main():
    parser = argparse.ArgumentParser(description="Trace every failed turn in a synthetic evaluation report")
    parser.add_argument("evaluation", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    block_python_network()
    model = ClinicalModels(Settings.local())

    @lru_cache(maxsize=128)
    def trace(text):
        predictions = {kind: [{**item, "score": float(item["score"])}
                              for item in runner(text, aggregation_strategy="none")]
                       for kind, (runner, _) in model.pipelines.items()}
        predictions["finding"] = [{"label": span.label_, "text": span.text,
                                   "start": span.start_char, "end": span.end_char}
                                  for span in model.findings(text).ents]
        return {"raw": predictions, "aggregated": [asdict(item) for item in model.extract(text)]}

    data = json.loads(args.evaluation.read_bytes())
    failed = []
    for case in data["cases"]:
        for index, turn in enumerate(case["turns"], start=1):
            if turn["completed"]:
                continue
            pairs, extras = matches(turn["expected"], turn["recorded"], semantic=True)
            actual_asr = " " + " ".join(normalized_words(turn["asr_text"])) + " "
            reference = " " + " ".join(normalized_words(turn["input"])) + " "
            findings = []
            if not turn["intent_ok"]:
                findings.append({"reason": "unexpected command or recorded outcome", "intent": turn["intent"]})
            for target, event in pairs:
                label = " " + " ".join(normalized_words(target["label"])) + " "
                failed_fields = [field for field, ok in field_results(target, event).items() if not ok]
                if event is None or failed_fields:
                    findings.append({"label": target["label"], "reason": (
                        "reference term absent from ASR" if label in reference and label not in actual_asr else
                        "missing or misidentified structured entity" if event is None else "clinical attributes differ"),
                        "failed_fields": failed_fields})
            for event in extras:
                findings.append({"reason": "unexpected structured entity or verbatim observation", "label": event["label"]})
            failed.append({"case": case["id"], "turn": index, "analysis": findings, "reference": turn["input"],
                           "asr": turn["asr_text"], "reference_models": trace(turn["input"]),
                           "asr_models": trace(turn["asr_text"]), "recorded": turn["recorded"], "expected": turn["expected"]})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"turns": data["summary"]["turns"], "failed_turns": len(failed), "traces": failed},
                                      indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Traced {len(failed)} failed turns")


if __name__ == "__main__":
    main()
