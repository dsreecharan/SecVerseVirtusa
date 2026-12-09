from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from app.clinical.events import extract_events
from app.clinical.models import ClinicalModels
from app.diagnostics import block_python_network
from app.settings import Settings


def main():
    parser = argparse.ArgumentParser(description="Inspect raw and postprocessed local NER for a synthetic statement")
    parser.add_argument("text", nargs="+", help="One or more quoted synthetic transcripts")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    block_python_network()
    model = ClinicalModels(Settings.local())
    traces = []
    for text in args.text:
        raw = {}
        for kind, (runner, _) in model.pipelines.items():
            raw[kind] = [{**span, "score": float(span["score"])}
                         for span in runner(text, aggregation_strategy="none")]
        raw["finding"] = [{"text": span.text, "label": span.label_, "start": span.start_char,
                           "end": span.end_char} for span in model.findings(text).ents]
        aggregated = model.extract(text)
        traces.append({"transcript": text, "raw_predictions": raw,
                       "aggregated_entities": [asdict(entity) for entity in aggregated],
                       "clinical_events": extract_events(text, aggregated)})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(traces, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {len(traces)} synthetic traces to {args.output}")


if __name__ == "__main__":
    main()
