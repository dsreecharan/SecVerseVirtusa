from __future__ import annotations

import json
import math
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.clinical.events import extract_events
from app.clinical.language import normalize_ems_transcript
from app.clinical.medication import spelling_suggestion
from app.clinical.models import ClinicalModels
from app.dispatch import DispatchCenter
from app.encounters import ALIASES, Encounters, ManualEdit, parse_intent
from app.exchange import ExchangeService, HandoverRelay
from app.reporting import fhir_document, generate, validate_fhir_document, verify_export
from app.settings import Settings
from app.storage import Store


@dataclass(frozen=True)
class ExtractionCase:
    id: str
    category: str
    text: str
    expected: tuple[dict[str, Any], ...]
    forbidden_kinds: tuple[str, ...] = ()
    forbidden_labels: tuple[str, ...] = ()
    normalize: bool = True


MEDICATION_CASES: tuple[ExtractionCase, ...] = (
    ExtractionCase(
        "MED-01", "medication",
        "Epinephrine 1 mg pushed intravenously.",
        ({"kind": "medication", "label": "epinephrine", "assertion": "completed",
          "fields": {"dose": "1", "dose_unit": "mg", "route": "intravenous"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-02", "medication",
        "Dollar 500 mg tablet given orally for fever.",
        ({"kind": "medication", "label": "acetaminophen", "assertion": "completed",
          "fields": {"dose": "500", "dose_unit": "mg", "route": "oral"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-03", "medication",
        "Gave Dolo six fifty tablet orally.",
        ({"kind": "medication", "label": "acetaminophen", "assertion": "completed",
          "fields": {"dose": "650", "dose_unit": "mg", "route": "oral"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-04", "medication",
        "Adrenaline 0.5 mg injected intramuscularly for anaphylaxis.",
        ({"kind": "medication", "label": "adrenaline", "assertion": "completed",
          "fields": {"dose": "0.5", "dose_unit": "mg", "route": "intramuscular"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-05", "medication",
        "Sorbitrate 5 mg placed under tongue.",
        ({"kind": "medication", "label": "isosorbide dinitrate", "assertion": "completed",
          "fields": {"dose": "5", "dose_unit": "mg", "route": "sublingual"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-06", "medication",
        "Asthalin 2.5 mg given via nebulizer for wheezing.",
        ({"kind": "medication", "label": "albuterol", "assertion": "completed",
          "fields": {"dose": "2.5", "dose_unit": "mg", "route": "inhalation"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-07", "medication",
        "Naloxone 0.4 mg administered intranasally.",
        ({"kind": "medication", "label": "naloxone", "assertion": "completed",
          "fields": {"dose": "0.4", "dose_unit": "mg", "route": "intranasal"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-08", "medication",
        "Fentanyl 50 mcg pushed via the I.O. line.",
        ({"kind": "medication", "label": "fentanyl", "assertion": "completed",
          "fields": {"dose": "50", "dose_unit": "mcg", "route": "intraosseous"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-09", "medication",
        "Monocef 1 g pushed through the Venflon.",
        ({"kind": "medication", "label": "ceftriaxone", "assertion": "completed",
          "fields": {"dose": "1", "dose_unit": "g", "route": "intravenous"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-10", "medication",
        "Administered half mg of atropine intravenously.",
        ({"kind": "medication", "label": "atropine", "assertion": "completed",
          "fields": {"dose": "0.5", "dose_unit": "mg", "route": "intravenous"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-11", "medication",
        "Insulin 10 IU given subcutaneously.",
        ({"kind": "medication", "label": "insulin", "assertion": "completed",
          "fields": {"dose": "10", "dose_unit": "IU", "route": "subcutaneous"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-12", "medication",
        "Morphine 4 mg IV given and Ondansetron 4 mg IV given.",
        (
            {"kind": "medication", "label": "morphine", "assertion": "completed",
             "fields": {"dose": "4", "dose_unit": "mg", "route": "intravenous"}, "unresolved": []},
            {"kind": "medication", "label": "ondansetron", "assertion": "completed",
             "fields": {"dose": "4", "dose_unit": "mg", "route": "intravenous"}, "unresolved": []},
        ),
    ),
    ExtractionCase(
        "MED-13", "medication",
        "Aspirin and Clopidogrel 300 mg given orally.",
        (
            {"kind": "medication", "label": "aspirin", "assertion": "completed", "has_unresolved": True},
            {"kind": "medication", "label": "clopidogrel", "assertion": "completed", "has_unresolved": True},
        ),
    ),
    ExtractionCase(
        "MED-14", "medication",
        "Give Morphine 5 or 10 mg IV.",
        ({"kind": "medication", "label": "morphine", "has_unresolved": True},),
    ),
    ExtractionCase(
        "MED-15", "medication",
        "Consider Morphine or Fentanyl 50 mcg IV.",
        (
            {"kind": "medication", "label": "morphine", "assertion": "uncertain", "has_unresolved": True},
            {"kind": "medication", "label": "fentanyl", "assertion": "uncertain", "has_unresolved": True},
        ),
    ),
    ExtractionCase(
        "MED-16", "medication",
        "Morphine was withheld.",
        ({"kind": "medication", "label": "morphine", "assertion": "withheld"},),
    ),
    ExtractionCase(
        "MED-17", "medication",
        "Naloxone was not given.",
        ({"kind": "medication", "label": "naloxone", "assertion": "negated"},),
    ),
    ExtractionCase(
        "MED-18", "medication",
        "Plan to give Ceftriaxone 1 g IV.",
        ({"kind": "medication", "label": "ceftriaxone", "assertion": "planned"},),
    ),
    ExtractionCase(
        "MED-19", "medication",
        "Gave 250 mg of Zynol orally.",
        ({"kind": "medication", "label": "zynol", "assertion": "completed",
          "fields": {"dose": "250", "dose_unit": "mg", "route": "oral"},
          "unresolved": ["medication identity"]},),
    ),
    ExtractionCase(
        "MED-20", "medication",
        "Injection Xylorid given IV.",
        ({"kind": "medication", "label": "xylorid", "assertion": "completed",
          "fields": {"route": "intravenous"}, "has_unresolved": True},),
    ),
    ExtractionCase(
        "MED-21", "medication",
        "The pain site is clean; give her rest and time today.",
        (),
        forbidden_kinds=("medication",),
    ),
    ExtractionCase(
        "MED-22", "medication",
        "TXA 1 g pushed intravenously and PAM 1 g infused intravenously.",
        (
            {"kind": "medication", "label": "txa", "assertion": "completed",
             "fields": {"dose": "1", "dose_unit": "g", "route": "intravenous"}},
            {"kind": "medication", "label": "pam", "assertion": "completed",
             "fields": {"dose": "1", "dose_unit": "g", "route": "intravenous"}},
        ),
    ),
    ExtractionCase(
        "MED-23", "medication",
        "Ecosprin 325 mg chewed orally.",
        ({"kind": "medication", "label": "aspirin", "assertion": "completed",
          "fields": {"dose": "325", "dose_unit": "mg", "route": "oral"}, "unresolved": []},),
    ),
    ExtractionCase(
        "MED-24", "medication",
        "Lidocaine 100 mg per 5 mL infused intravenously.",
        ({"kind": "medication", "label": "lidocaine", "assertion": "completed",
          "fields": {"concentration": "100", "concentration_unit": "mg/mL", "route": "intravenous"}},),
    ),
)

PROCEDURE_CASES: tuple[ExtractionCase, ...] = (
    ExtractionCase(
        "PROC-01", "procedure",
        "Trunk kit apply to left leg.",
        ({"kind": "procedure", "label": "tourniquet application", "assertion": "completed",
          "fields": {"site": "leg", "laterality": "left"}, "unresolved": []},),
    ),
    ExtractionCase(
        "PROC-02", "procedure",
        "Established access via the I.O. lane in right tibia.",
        ({"kind": "procedure", "label": "io cannulation", "assertion": "completed",
          "fields": {"site": "tibia", "laterality": "right"}, "unresolved": []},),
    ),
    ExtractionCase(
        "PROC-03", "procedure",
        "Venflon inserted in left forearm.",
        ({"kind": "procedure", "label": "iv cannulation", "assertion": "completed",
          "fields": {"site": "forearm", "laterality": "left"}, "unresolved": []},),
    ),
    ExtractionCase(
        "PROC-04", "procedure",
        "Ambu bag ventilation started for respiratory distress.",
        ({"kind": "procedure", "label": "airway intervention", "assertion": "completed"},),
    ),
    ExtractionCase(
        "PROC-05", "procedure",
        "See collar placed with spinal immobilization.",
        ({"kind": "procedure", "label": "cervical immobilization", "assertion": "completed"},),
    ),
    ExtractionCase(
        "PROC-06", "procedure",
        "Needle decompression performed on left chest with successful placement.",
        ({"kind": "procedure", "label": "needle decompression", "assertion": "completed",
          "fields": {"site": "chest", "laterality": "left", "reported_outcome": "successful placement"}},),
    ),
    ExtractionCase(
        "PROC-07", "procedure",
        "Splint applied to right wrist.",
        ({"kind": "procedure", "label": "splint application", "assertion": "completed",
          "fields": {"site": "wrist", "laterality": "right"}},),
    ),
    ExtractionCase(
        "PROC-08", "procedure",
        "Pelvic binder placed on pelvis.",
        ({"kind": "procedure", "label": "pelvic binder", "assertion": "completed"},),
    ),
    ExtractionCase(
        "PROC-09", "procedure",
        "Started CPR and delivered AED shock.",
        (
            {"kind": "procedure", "label": "cpr", "assertion": "completed"},
            {"kind": "procedure", "label": "defibrillation", "assertion": "completed"},
        ),
    ),
    ExtractionCase(
        "PROC-10", "procedure",
        "Performed 12-lead ECG and airway suctioning.",
        (
            {"kind": "procedure", "label": "ecg monitoring", "assertion": "completed"},
            {"kind": "procedure", "label": "airway suction", "assertion": "completed"},
        ),
    ),
    ExtractionCase(
        "PROC-11", "procedure",
        "Oxygen saturation is 98 percent.",
        ({"kind": "vital", "label": "spo2", "fields": {"value": "98", "unit": "percent"}},),
        forbidden_labels=("Oxygen administration",),
    ),
    ExtractionCase(
        "PROC-12", "procedure",
        "Attempted IV cannulation in left forearm, but it was not placed.",
        ({"kind": "procedure", "label": "iv cannulation", "assertion": "attempted",
          "fields": {"site": "forearm", "laterality": "left", "completion": "not_completed"}},),
    ),
    ExtractionCase(
        "PROC-13", "procedure",
        "Intubation was not performed.",
        ({"kind": "procedure", "label": "airway intervention", "assertion": "not_completed"},),
    ),
    ExtractionCase(
        "PROC-14", "procedure",
        "Will perform gastric lavage on arrival.",
        ({"kind": "procedure", "label": "gastric lavage", "assertion": "planned"},),
    ),
    ExtractionCase(
        "PROC-15", "procedure",
        "Tourniquet applied to left leg and splint applied to right wrist.",
        (
            {"kind": "procedure", "label": "tourniquet application", "assertion": "completed",
             "fields": {"site": "leg", "laterality": "left"}},
            {"kind": "procedure", "label": "splint application", "assertion": "completed",
             "fields": {"site": "wrist", "laterality": "right"}},
        ),
    ),
    ExtractionCase(
        "PROC-16", "procedure",
        "Tracheostomy performed for airway obstruction.",
        ({"kind": "procedure", "label": "tracheostomy", "assertion": "completed"},),
    ),
    ExtractionCase(
        "PROC-17", "procedure",
        "Oxygen therapy started via non-rebreather mask.",
        ({"kind": "procedure", "label": "oxygen administration", "assertion": "completed"},),
    ),
    ExtractionCase(
        "PROC-18", "procedure",
        "Sterile wound dressing and direct pressure applied.",
        (
            {"kind": "procedure", "label": "wound dressing", "assertion": "completed"},
            {"kind": "procedure", "label": "bleeding control", "assertion": "completed"},
        ),
    ),
)

VITAL_CASES: tuple[ExtractionCase, ...] = (
    ExtractionCase(
        "VIT-01", "vital",
        "Blood pressure is 120 over 80 mmHg.",
        ({"kind": "vital", "label": "blood pressure", "assertion": "reported",
          "fields": {"value": "120/80", "systolic": "120", "diastolic": "80", "unit": "mmHg"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-02", "vital",
        "BP was one twenty over eighty mmHg.",
        ({"kind": "vital", "label": "blood pressure", "assertion": "reported",
          "fields": {"value": "120/80", "unit": "mmHg"}},),
    ),
    ExtractionCase(
        "VIT-03", "vital",
        "Heart rate is 1 or 2 beats per minute.",
        ({"kind": "vital", "label": "heart rate", "assertion": "reported",
          "fields": {"value": "102", "unit": "beats per minute"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-04", "vital",
        "SpO2 is 88 percent.",
        ({"kind": "vital", "label": "spo2", "assertion": "reported",
          "fields": {"value": "88", "unit": "percent"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-05", "vital",
        "Respiratory rate is 26 breaths per minute.",
        ({"kind": "vital", "label": "respiratory rate", "assertion": "reported",
          "fields": {"value": "26", "unit": "breaths per minute"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-06", "vital",
        "Temperature is 38.6 centigrade.",
        ({"kind": "vital", "label": "temperature", "assertion": "reported",
          "fields": {"value": "38.6", "unit": "Celsius"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-07", "vital",
        "GRBS is 42 mg/dL.",
        ({"kind": "vital", "label": "blood glucose", "assertion": "reported",
          "fields": {"value": "42", "unit": "mg/dL"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-08", "vital",
        "Pain score is 8 out of 10.",
        ({"kind": "vital", "label": "pain score", "assertion": "reported",
          "fields": {"value": "8", "unit": "out of ten"}, "unresolved": []},),
        forbidden_kinds=("finding",),
    ),
    ExtractionCase(
        "VIT-09", "vital",
        "GCS is 9 out of 15.",
        ({"kind": "vital", "label": "gcs", "assertion": "reported",
          "fields": {"value": "9", "unit": "out of fifteen"}, "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-10", "vital",
        "Blood pressure is 90 by 60 mmHg, pulse 132 bpm, SpO2 88 percent, GRBS 54 mg/dL.",
        (
            {"kind": "vital", "label": "blood pressure", "fields": {"value": "90/60", "unit": "mmHg"}},
            {"kind": "vital", "label": "heart rate", "fields": {"value": "132", "unit": "bpm"}},
            {"kind": "vital", "label": "spo2", "fields": {"value": "88", "unit": "percent"}},
            {"kind": "vital", "label": "blood glucose", "fields": {"value": "54", "unit": "mg/dL"}},
        ),
    ),
    ExtractionCase(
        "VIT-11", "vital",
        "Blood pressure was unavailable.",
        ({"kind": "vital", "label": "blood pressure", "assertion": "unknown", "unresolved": []},),
    ),
    ExtractionCase(
        "VIT-12", "vital",
        "Heart rate 80 to 90 bpm.",
        ({"kind": "vital", "label": "heart rate", "has_unresolved": True},),
    ),
    ExtractionCase(
        "VIT-13", "vital",
        "Temperature is 39.",
        ({"kind": "vital", "label": "temperature", "fields": {"value": "39"}, "unresolved": ["unit"]},),
    ),
    ExtractionCase(
        "VIT-14", "vital",
        "At 14:10, heart rate was recorded.",
        ({"kind": "vital", "label": "heart rate", "clinical_time": "14:10", "has_unresolved": True},),
    ),
    ExtractionCase(
        "VIT-15", "vital",
        "Blood glucose 5.4 mmol/L.",
        ({"kind": "vital", "label": "blood glucose", "fields": {"value": "5.4", "unit": "mmol/L"}, "unresolved": []},),
    ),
)

FINDING_TIME_CASES: tuple[ExtractionCase, ...] = (
    ExtractionCase(
        "FND-01", "finding",
        "Patient reports severe left shoulder pain and shortness of breath.",
        (
            {"kind": "finding", "label": "left shoulder pain", "assertion": "reported",
             "fields": {"severity": "severe", "laterality": "left", "site": "shoulder"}},
            {"kind": "finding", "label": "shortness of breath", "assertion": "reported"},
        ),
    ),
    ExtractionCase(
        "FND-02", "finding",
        "There is no chest pain.",
        ({"kind": "finding", "label": "chest pain", "assertion": "negated", "fields": {"site": "chest"}},),
    ),
    ExtractionCase(
        "FND-03", "finding",
        "Patient denies dizziness and vomiting.",
        (
            {"kind": "finding", "label": "dizziness", "assertion": "negated"},
            {"kind": "finding", "label": "vomiting", "assertion": "negated"},
        ),
    ),
    ExtractionCase(
        "FND-04", "finding",
        "Patient is having fits and loose motions since morning.",
        (
            {"kind": "finding", "label": "seizure", "assertion": "reported"},
            {"kind": "finding", "label": "diarrhea", "assertion": "reported"},
        ),
    ),
    ExtractionCase(
        "FND-05", "finding",
        "Snake bit on right ankle with swelling and blood vomiting.",
        (
            {"kind": "finding", "label": "snakebite", "assertion": "reported"},
            {"kind": "finding", "label": "swelling", "assertion": "reported"},
            {"kind": "finding", "label": "hematemesis", "assertion": "reported"},
        ),
    ),
    ExtractionCase(
        "FND-06", "finding",
        "No any allergy.",
        ({"kind": "observation", "label": "allergies", "assertion": "negated",
          "fields": {"category": "allergies"}},),
    ),
    ExtractionCase(
        "FND-07", "finding",
        "Allergy is nil.",
        ({"kind": "observation", "label": "allergies", "assertion": "negated",
          "fields": {"category": "allergies"}},),
    ),
    ExtractionCase(
        "FND-08", "finding",
        "Patient allergic to penicillin causing hives.",
        ({"kind": "observation", "label": "allergies", "assertion": "reported",
          "fields": {"category": "allergies", "allergen": "penicillin", "reaction_type": "hives"}},),
    ),
    ExtractionCase(
        "FND-09", "finding",
        "Suspected stroke with facial droop and slurred speech.",
        (
            {"kind": "finding", "label": "stroke", "assertion": "uncertain"},
            {"kind": "finding", "label": "facial droop", "assertion": "uncertain"},
            {"kind": "finding", "label": "slurred speech", "assertion": "uncertain"},
        ),
    ),
    ExtractionCase(
        "FND-10", "finding",
        "History of asthma and hypertension.",
        (
            {"kind": "finding", "label": "asthma", "assertion": "historical"},
            {"kind": "finding", "label": "hypertension", "assertion": "historical"},
        ),
    ),
    ExtractionCase(
        "FND-11", "finding",
        "1210, A splint was applied to the right wrist.",
        ({"kind": "procedure", "label": "splint application", "assertion": "completed",
          "clinical_time": "12:10", "fields": {"site": "wrist", "laterality": "right"}},),
    ),
    ExtractionCase(
        "FND-12", "finding",
        "Patient age is 44 years.",
        ({"kind": "observation", "label": "patient details", "fields": {"category": "demographics", "age": "44"}},),
    ),
    ExtractionCase(
        "FND-13", "finding",
        "Incident. Two-wheeler skid with broken legs and head injury.",
        (
            {"kind": "observation", "label": "incident", "fields": {"category": "incident"}},
            {"kind": "finding", "label": "broken legs", "assertion": "reported"},
            {"kind": "finding", "label": "head injury", "assertion": "reported"},
        ),
    ),
    ExtractionCase(
        "FND-14", "finding",
        "At fourteen ten, epinephrine 1 mg IV given.",
        ({"kind": "medication", "label": "epinephrine", "clinical_time": "14:10", "assertion": "completed"},),
    ),
    ExtractionCase(
        "FND-15", "finding",
        "Patient has sugar fell down and current shock injury.",
        (
            {"kind": "finding", "label": "hypoglycemia", "assertion": "reported"},
            {"kind": "finding", "label": "electric shock", "assertion": "reported"},
        ),
    ),
)


COMMAND_CASES: tuple[tuple[str, str], ...] = (
    ("start a new encounter", "start"),
    ("Open a fresh patient chart.", "start"),
    ("Hey SecVerse, start encounter please", "start"),
    ("Pause documentation", "pause"),
    ("Resume encounter", "resume"),
    ("Go to standby", "voice_standby"),
    ("Read back pending entries", "read"),
    ("Readback pendering entries", "read"),
    ("Read back the medication", "read_medication"),
    ("Confirm", "confirm"),
    ("Yes, that's correct.", "confirm"),
    ("Confirm previous entry", "confirm_last"),
    ("Confirm all entries", "confirm_all"),
    ("Skip this clarification", "defer"),
    ("Skip", "defer"),
    ("Reject that entry", "reject"),
    ("Correct that", "correct_focus"),
    ("Correct the last medication entry", "correct"),
    ("Correct the last vital sign", "correct_vital"),
    ("The previous blood pressure reading was incorrect", "correct_named_vital"),
    ("Correct the last procedure", "correct_procedure"),
    ("Please give me a patient summary", "summary"),
    ("Close and counter", "close"),
    ("Confirm close", "close_confirm"),
    ("Cancel close", "cancel_close"),
    ("Generate clinical report", "report"),
    ("Print clinical report", "print"),
    ("Connect the simulator", "connect"),
    ("Disconnect simulated monitor", "disconnect"),
)


def _match_event(actual: dict, exp: dict) -> tuple[bool, list[str]]:
    misses: list[str] = []
    if actual.get("kind") != exp["kind"]:
        return False, [f"kind={actual.get('kind')}!={exp['kind']}"]
    act_label = str(actual.get("label", "")).casefold().strip()
    if "label" in exp and act_label != exp["label"].casefold().strip():
        return False, [f"label={act_label!r}!={exp['label']!r}"]
    if "assertion" in exp and actual.get("assertion") != exp["assertion"]:
        misses.append(f"assertion={actual.get('assertion')}!={exp['assertion']}")
    if "clinical_time" in exp and actual.get("clinical_time") != exp["clinical_time"]:
        misses.append(f"time={actual.get('clinical_time')}!={exp['clinical_time']}")
    if "unresolved" in exp and sorted(actual.get("unresolved") or []) != sorted(exp["unresolved"]):
        misses.append(f"unresolved={actual.get('unresolved')}!={exp['unresolved']}")
    if exp.get("has_unresolved") and not actual.get("unresolved"):
        misses.append("expected unresolved fields")
    act_fields = actual.get("fields") or {}
    for fk, fv in (exp.get("fields") or {}).items():
        if fk == "route":
            got_route = actual.get("normalized_route") or act_fields.get("route")
            if str(got_route).casefold() != str(fv).casefold():
                misses.append(f"route={got_route!r}!={fv!r}")
        else:
            if str(act_fields.get(fk, "")).casefold() != str(fv).casefold():
                misses.append(f"field[{fk}]={act_fields.get(fk)!r}!={fv!r}")
    return len(misses) == 0, misses


def evaluate_extraction_cases(
    cases: tuple[ExtractionCase, ...],
    models: ClinicalModels | None = None,
) -> dict[str, Any]:
    """Run all clinical extraction cases and measure precision, recall, F1, exact case accuracy, and latency."""
    tp = fp = fn = 0
    exact_cases = 0
    latencies_ms: list[float] = []
    failures: list[dict[str, Any]] = []
    by_category: dict[str, dict[str, int]] = {}

    for case in cases:
        t0 = perf_counter()
        raw_text = normalize_ems_transcript(case.text) if case.normalize else case.text
        entities = models.extract(raw_text) if models is not None else []
        events = extract_events(raw_text, entities)
        latencies_ms.append((perf_counter() - t0) * 1000.0)

        cat = by_category.setdefault(case.category, {"cases": 0, "exact": 0, "tp": 0, "fp": 0, "fn": 0})
        cat["cases"] += 1

        used: set[int] = set()
        case_reasons: list[str] = []
        case_tp = 0
        for exp in case.expected:
            best_idx = None
            best_reasons = ["missing event"]
            for idx, act in enumerate(events):
                if idx in used:
                    continue
                ok, reasons = _match_event(act, exp)
                if ok:
                    best_idx = idx
                    best_reasons = []
                    break
                label_ok = "label" not in exp or str(act.get("label", "")).casefold() == exp["label"].casefold()
                if act.get("kind") == exp["kind"] and label_ok:
                    best_idx = idx
                    best_reasons = reasons
            if best_idx is not None and not best_reasons:
                used.add(best_idx)
                tp += 1
                cat["tp"] += 1
                case_tp += 1
            else:
                if best_idx is not None:
                    used.add(best_idx)
                fn += 1
                cat["fn"] += 1
                case_reasons.append(f"{exp['kind']}:{exp.get('label', '*')} -> {', '.join(best_reasons)}")

        for act in events:
            if act.get("kind") in case.forbidden_kinds:
                fp += 1
                cat["fp"] += 1
                case_reasons.append(f"forbidden kind spawned: {act.get('kind')}:{act.get('label')}")
            elif any(str(act.get("label", "")).casefold() == lbl.casefold() for lbl in case.forbidden_labels):
                fp += 1
                cat["fp"] += 1
                case_reasons.append(f"forbidden label spawned: {act.get('label')}")

        if not case_reasons and case_tp == len(case.expected):
            exact_cases += 1
            cat["exact"] += 1
        else:
            failures.append({
                "id": case.id,
                "category": case.category,
                "text": case.text,
                "reasons": case_reasons,
                "got": [(e["kind"], e["label"], e["assertion"], e["fields"], e["unresolved"]) for e in events],
            })

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    sorted_lat = sorted(latencies_ms)
    p95 = sorted_lat[max(0, min(len(sorted_lat) - 1, math.ceil(0.95 * len(sorted_lat)) - 1))]
    return {
        "total_cases": len(cases),
        "exact_cases": exact_cases,
        "exact_rate": round(exact_cases / len(cases), 4) if cases else 1.0,
        "tp": tp, "fp": fp, "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "latency_mean_ms": round(mean(latencies_ms), 2) if latencies_ms else 0.0,
        "latency_p95_ms": round(p95, 2),
        "by_category": by_category,
        "failures": failures,
    }


def evaluate_commands_and_workflows(models: ClinicalModels | None = None) -> dict[str, Any]:
    """Verify voice command intent parsing, readback gates, corrections, manual edits, deletion, and storage tamper checks."""
    cmd_ok = 0
    cmd_misses: list[tuple[str, str | None, str]] = []
    for phrase, expected_intent in COMMAND_CASES:
        got = parse_intent(normalize_ems_transcript(phrase))
        if got == expected_intent:
            cmd_ok += 1
        else:
            cmd_misses.append((phrase, got, expected_intent))

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="secverse-wf-") as tmp:
        root = Path(tmp)
        store = Store(root / "data")
        enc = Encounters(store, (lambda t: models.extract(t)) if models else (lambda t: []))
        mic = lambda ts: {"source": "microphone", "captured_at": ts}

        enc.start(mic("2027-01-01T09:00:00+00:00"))
        # 1) Readback gate must block premature mic confirm before delivery
        r1 = enc.handle("Patient reports severe left shoulder pain.", mic("2027-01-01T09:00:05+00:00"))
        premature = enc.handle("Confirm", mic("2027-01-01T09:00:06+00:00"))
        checks["readback_gate_blocks_unheard"] = "wait for the entry" in premature.text.casefold()

        enc.mark_readback_delivered(r1.review_target, delivered_at="2027-01-01T09:00:07+00:00")
        confirmed = enc.handle("Confirm", mic("2027-01-01T09:00:08+00:00"))
        checks["readback_gate_allows_after_delivery"] = "confirmed" in confirmed.text.casefold()

        # 2) Inline correction + superseding chain
        corr = enc.handle("Correction, pain was in the right shoulder.", mic("2027-01-01T09:00:12+00:00"))
        enc.mark_readback_delivered(corr.review_target, delivered_at="2027-01-01T09:00:13+00:00")
        enc.handle("Confirm", mic("2027-01-01T09:00:14+00:00"))
        active = enc.active()
        live_findings = [e for e in active["events"] if e["verification"] == "confirmed" and e["kind"] == "finding"]
        superseded = [e for e in active["events"] if e["verification"] == "superseded"]
        checks["inline_correction_supersedes_original"] = (
            len(live_findings) == 1 and live_findings[0]["fields"].get("laterality") == "right" and len(superseded) == 1
        )

        # 3) Compound utterance splitting + confirm_all
        enc.handle("Blood pressure is 118 over 76 mmHg.", mic("2027-01-01T09:00:20+00:00"))
        r_comp = enc.handle("Heart rate is 96 bpm. Confirm all entries.", mic("2027-01-01T09:00:25+00:00"))
        checks["compound_confirm_all"] = "confirmed 2 entries" in r_comp.text.casefold()

        # 4) Skip/defer + barge-in style review
        r_def = enc.handle("Patient reports dizziness.", mic("2027-01-01T09:00:30+00:00"))
        enc.mark_readback_delivered(r_def.review_target, delivered_at="2027-01-01T09:00:31+00:00")
        r_skip = enc.handle("Skip", mic("2027-01-01T09:00:32+00:00"))
        checks["skip_defers_entry"] = "deferred" in r_skip.text.casefold()

        # 5) Manual edit + delete
        target_id = enc.active()["events"][-1]["id"]
        preview = enc.prepare_manual_edit(ManualEdit(enc.active()["id"], target_id, "Patient reports mild dizziness."))
        _, edited_id = enc.save_manual_edit(preview)
        after_del = enc.delete_entry(enc.active()["id"], edited_id)
        checks["manual_edit_and_delete"] = any(e["id"] == edited_id and e["verification"] == "deleted" for e in after_del["events"])

        # 6) Close gate + reopen recovery
        r_close = enc.handle("Close encounter", mic("2027-01-01T09:01:00+00:00"))
        premature_close = enc.handle("Confirm close", mic("2027-01-01T09:01:01+00:00"))
        enc.mark_readback_delivered(r_close.review_target, delivered_at="2027-01-01T09:01:02+00:00")
        ok_close = enc.handle("Confirm close", mic("2027-01-01T09:01:03+00:00"))
        checks["close_gate_enforced"] = (
            "wait" in premature_close.text.casefold() and ok_close.operation == "closed"
        )

        # 7) Midnight relative-time rollover
        enc2 = Encounters(store, (lambda t: models.extract(t)) if models else (lambda t: []))
        enc2.start(mic("2027-01-01T23:54:00+00:00"))
        enc2.handle("At 23:55, tourniquet applied to left leg.", mic("2027-01-01T23:55:10+00:00"))
        enc2.handle("10 minutes later, epinephrine 1 mg IV given.", mic("2027-01-01T23:56:00+00:00"))
        med_evs = [e for e in enc2.active()["events"] if e["kind"] == "medication"]
        checks["midnight_rollover"] = bool(
            med_evs and med_evs[-1].get("clinical_time") == "00:05" and med_evs[-1].get("clinical_day_offset") == 1
        )
        checks["spelling_suggestion_check"] = spelling_suggestion("epinphrine") == "epinephrine"

    return {
        "command_passed": cmd_ok,
        "command_total": len(COMMAND_CASES),
        "command_accuracy": round(cmd_ok / len(COMMAND_CASES), 4),
        "command_misses": cmd_misses,
        "workflow_checks": checks,
        "workflow_passed": sum(1 for v in checks.values() if v),
        "workflow_total": len(checks),
    }


def evaluate_charting_and_exchange(models: ClinicalModels | None = None) -> dict[str, Any]:
    """Audit what gets charted across encounter.json, handover.pdf, supplement.pdf, fhir-lite.json, fhir_document, and Relay/Dispatch."""
    import pypdfium2
    from contextlib import closing

    with tempfile.TemporaryDirectory(prefix="secverse-chart-") as tmp:
        root = Path(tmp)
        store = Store(root / "data")
        enc = Encounters(store, (lambda t: models.extract(t)) if models else (lambda t: []))
        ts = lambda s: {"source": "microphone", "captured_at": f"2027-01-01T06:4{s}+00:00"}

        enc.start({"source": "microphone", "captured_at": "2027-01-01T06:39:00+00:00"})
        utterances = [
            ("Incident. Road traffic accident, two-wheeler skid.", "0:10"),
            ("Patient age is 38 years.", "0:25"),
            ("Allergic to penicillin causing hives.", "0:40"),
            ("Patient reports severe left shoulder pain and shortness of breath.", "1:00"),
            ("There is no chest pain.", "1:20"),
            ("Blood pressure is 90 over 60 mmHg.", "1:40"),
            ("SpO2 is 88 percent.", "2:00"),
            ("Tourniquet applied to left leg.", "2:20"),
            ("Epinephrine 1 mg pushed intravenously.", "2:40"),
            ("Dolo 650 mg given orally.", "3:00"),
        ]
        for text, sec in utterances:
            norm = normalize_ems_transcript(text)
            reply = enc.handle(norm, ts(sec))
            if reply.review_target:
                enc.mark_readback_delivered(reply.review_target, delivered_at=f"2027-01-01T06:4{sec}+00:00")
        enc.handle("Confirm all entries", {"source": "microphone", "captured_at": "2027-01-01T06:44:00+00:00"})

        # Add simulated monitor readings (stable -> worsening vitals for major vital alerts)
        enc.handle("Connect simulator", {"source": "microphone", "captured_at": "2027-01-01T06:44:10+00:00"})
        enc.add_measurements([
            {"kind": "device", "label": "Heart rate", "text": "Heart rate 95 bpm", "verification": "simulated",
             "assertion": "measured", "documentation_quality": "structured",
             "fields": {"value": 95, "unit": "bpm"}, "unresolved": [],
             "created_at": "2027-01-01T06:44:20+00:00", "clinical_time": "2027-01-01T06:44:20+00:00",
             "time_source": "device", "simulation": {"signal": "hr"}},
            {"kind": "device", "label": "Heart rate", "text": "Heart rate 128 bpm", "verification": "simulated",
             "assertion": "measured", "documentation_quality": "structured",
             "fields": {"value": 128, "unit": "bpm"}, "unresolved": [],
             "created_at": "2027-01-01T06:45:20+00:00", "clinical_time": "2027-01-01T06:45:20+00:00",
             "time_source": "device", "simulation": {"signal": "hr"}},
        ])

        r_close = enc.handle("Close encounter", {"source": "microphone", "captured_at": "2027-01-01T06:46:00+00:00"})
        enc.mark_readback_delivered(r_close.review_target, delivered_at="2027-01-01T06:46:01+00:00")
        enc.handle("Confirm close", {"source": "microphone", "captured_at": "2027-01-01T06:46:02+00:00"})

        eid = enc.last_id
        t_gen = perf_counter()
        export = generate(store, eid, root / "exports")
        pdf_ms = (perf_counter() - t_gen) * 1000.0

        manifest = json.loads((export.folder / "manifest.json").read_text(encoding="utf-8"))
        integrity_ok = verify_export(export.folder, manifest["sha256"])

        def extract_pdf(p: Path) -> str:
            with closing(pypdfium2.PdfDocument(str(p))) as doc:
                parts = []
                for idx in range(len(doc)):
                    page = doc[idx]
                    tp = page.get_textpage()
                    parts.append(tp.get_text_bounded())
                    tp.close()
                    page.close()
                return "\n".join(parts)

        handover_text = extract_pdf(export.folder / "handover.pdf")
        supplement_text = extract_pdf(export.folder / "supplement.pdf")
        enc_json = json.loads((export.folder / "encounter.json").read_text(encoding="utf-8"))
        fhir_lite = json.loads((export.folder / "fhir-lite.json").read_text(encoding="utf-8"))
        fhir_doc = fhir_document(store.get(eid), export.report_id, enc_json["generated_at"])
        validate_fhir_document(fhir_doc)

        # Relay + encrypted outbox + hospital import + dispatch round-trip
        relay = HandoverRelay()
        exchange = ExchangeService(store, root / "outbox", relay=relay)
        queued = exchange.queue_handover(eid, "HOSP-EHOSP")
        exchange.request_hospital_pull(queued["package_id"])
        exchange.approve_simulated_consent(queued["package_id"])
        retrieved = relay.retrieve(queued["package_id"], "HOSP-EHOSP")["package"]
        acked_entry, imported_chart = exchange.hospital_retrieve_and_ack(queued["package_id"])
        dispatch = DispatchCenter.demo()
        nearest_res = dispatch.dispatch_nearest(dispatch.calls[0].call_id)

        fhir_res = [e["resource"] for e in fhir_doc["entry"]]
        fhir_types = [r["resourceType"] for r in fhir_res]
        meds_fhir = [r["medicationCodeableConcept"]["text"].casefold()
                     for r in fhir_res if r["resourceType"] == "MedicationAdministration"]
        procs_fhir = [r["code"]["text"].casefold() for r in fhir_res if r["resourceType"] == "Procedure"]
        obs_fhir = [r["valueString"].casefold() for r in fhir_res if r["resourceType"] == "Observation"]

        pdf_tokens = {
            "header_and_age": "AMBULANCE HANDOVER" in handover_text and "Age 38y" in handover_text,
            "incident_and_allergy": "penicillin" in handover_text.casefold() and "two-wheeler skid" in handover_text.casefold(),
            "findings_and_negation": "left shoulder pain" in handover_text.casefold() and "no chest pain" in handover_text.casefold(),
            "vitals_and_major_alert": (
                "90/60" in handover_text
                and ("88 percent" in handover_text or "88 %" in handover_text)
                and "MAJOR" in handover_text
            ),
            "treatments_confirmed": "epinephrine" in handover_text.casefold() and "acetaminophen" in handover_text.casefold() and "Tourniquet" in handover_text,
            "ist_event_timeline": "EVENT TIMELINE (IST)" in handover_text,
            "no_chatter_leak": "Confirm all entries" not in handover_text,
            "supplement_full_detail": "Full encounter timeline" in supplement_text and "Tourniquet application" in supplement_text,
        }
        fhir_tokens = {
            "composition_first": fhir_types[0] == "Composition",
            "medications_mapped": any("epinephrine" in m for m in meds_fhir) and any("acetaminophen" in m for m in meds_fhir),
            "procedures_mapped": any("tourniquet" in p for p in procs_fhir),
            "vitals_and_findings_mapped": any("90/60" in o for o in obs_fhir) and any("shoulder pain" in o for o in obs_fhir),
            "negation_in_fhir": any("chest pain" in o for o in obs_fhir),
            "allergy_in_fhir": any("penicillin" in o for o in obs_fhir),
            "no_raw_audio_in_relay": "utterances" not in json.dumps(retrieved),
        }
        return {
            "export_status": export.status,
            "export_ms": round(pdf_ms, 2),
            "integrity_ok": integrity_ok,
            "pdf_checks": pdf_tokens,
            "fhir_checks": fhir_tokens,
            "relay_and_dispatch_ok": bool(
                acked_entry.get("delivery_state") == "acknowledged" and imported_chart.get("chart_ref") and nearest_res
            ),
            "confirmed_events": sum(1 for e in enc_json["encounter"]["events"] if e["verification"] == "confirmed"),
            "fhir_resource_count": len(fhir_res),
        }


def _mix_siren_noise(speech_i16: np.ndarray, snr_db: float, sr: int = 16000) -> np.ndarray:
    t = np.arange(len(speech_i16), dtype=np.float32) / sr
    siren = 0.55 * np.sin(2.0 * np.pi * (820.0 + 260.0 * np.sin(2.0 * np.pi * 1.4 * t)) * t)
    rumble = 0.35 * np.sin(2.0 * np.pi * 88.0 * t) + 0.15 * np.random.default_rng(42).normal(0, 1, len(t)).astype(np.float32)
    noise = (siren + rumble).astype(np.float32)
    speech_f = speech_i16.astype(np.float32)
    s_rms = float(np.sqrt(np.mean(speech_f ** 2))) + 1e-6
    n_rms = float(np.sqrt(np.mean(noise ** 2))) + 1e-6
    target_n_rms = s_rms / (10.0 ** (snr_db / 20.0))
    mixed = speech_f + noise * (target_n_rms / n_rms)
    return np.clip(mixed, -32767, 32767).astype(np.int16)


def _canonicalize_asr(text: str) -> str:
    s = re.sub(r"(\d)(mg|mcg|ml|g|iu)\b", r"\1 \2", text.casefold())
    replacements = (
        (r"\bmillimeters of mercury\b|\bmmhg\b", "mmhg"),
        (r"\bbeats per minute\b|\bbpm\b", "bpm"),
        (r"\bmilligrams?\b", "mg"),
        (r"\bmicrograms?\b", "mcg"),
        (r"\bpercent(?:age)?\b|%", " percent "),
        (r"\bzero\b", "0"), (r"\bone\b", "1"), (r"\btwo\b", "2"), (r"\bthree\b", "3"),
        (r"\bfour\b", "4"), (r"\bfive\b", "5"), (r"\bsix\b", "6"), (r"\bseven\b", "7"),
        (r"\beight\b", "8"), (r"\bnine\b", "9"), (r"\bten\b", "10"),
    )
    for pat, sub in replacements:
        s = re.sub(pat, sub, s)
    return s


def _wer(ref: str, hyp: str, *, canonical: bool = False) -> float:
    if canonical:
        ref = _canonicalize_asr(ref)
        hyp = _canonicalize_asr(hyp)
    r = re.findall(r"[a-z0-9]+", ref.casefold())
    h = re.findall(r"[a-z0-9]+", hyp.casefold())
    if not r:
        return 0.0
    dp = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        nxt = [i]
        for j, hw in enumerate(h, 1):
            nxt.append(min(nxt[-1] + 1, dp[j] + 1, dp[j - 1] + (rw != hw)))
        dp = nxt
    return dp[-1] / len(r)


def evaluate_audio_pipeline(settings: Settings | None = None) -> dict[str, Any]:
    """Measure real Piper -> Silero VAD -> openWakeWord -> faster-whisper large-v3-turbo-ct2 performance & accuracy."""
    from app.audio.models import RATE, Piper, Silero, WakeWord, Whisper, extract_wake_command

    cfg = settings or Settings.local()
    piper = Piper(cfg)
    vad = Silero(cfg)
    wake = WakeWord(cfg)
    whisper = Whisper(cfg)

    def synth_16k(phrase: str, speed: float = 1.0) -> np.ndarray:
        arr = piper.sample(phrase)
        if abs(speed - 1.0) > 1e-3:
            target_len = max(1, int(round(len(arr) / speed)))
            x_old = np.linspace(0, 1, len(arr), endpoint=False)
            x_new = np.linspace(0, 1, target_len, endpoint=False)
            arr = np.interp(x_new, x_old, arr.astype(np.float32)).astype(np.int16)
        pad = np.zeros(int(0.35 * RATE), dtype=np.int16)
        return np.concatenate([pad, arr, pad])

    # 1) Wake word TPR / FPR (clean + speed variants vs confusable negatives + siren)
    wake_positives = [
        ("Hey SecVerse", 1.0),
        ("Hey SecVerse", 0.88),
        ("Hey SecVerse", 1.15),
        ("Hey SecVerse, start encounter", 1.0),
    ]
    wake_negatives = [
        "Hey server check the screen",
        "Patient reports left shoulder pain",
        "Epinephrine one milligram IV",
        "Confirm all pending entries",
    ]
    wake_tp = 0
    for phrase, speed in wake_positives:
        pcm = synth_16k(phrase, speed)
        peak = max(wake.score(pcm[i:i + 1280]) for i in range(0, len(pcm) - 1279, 1280))
        if peak >= wake.threshold:
            wake_tp += 1
        wake.reset()
    wake_fp = 0
    for phrase in wake_negatives:
        pcm = synth_16k(phrase)
        peak = max(wake.score(pcm[i:i + 1280]) for i in range(0, len(pcm) - 1279, 1280))
        if peak >= wake.threshold:
            wake_fp += 1
        wake.reset()

    # Pure siren/noise negative check
    pure_siren = _mix_siren_noise(np.zeros(RATE * 3, dtype=np.int16), snr_db=-20.0)
    vad.reset()
    vad_siren_probs = [vad.score(pure_siren[i:i + 512]) for i in range(0, len(pure_siren) - 511, 512)]
    vad_noise_fp = sum(1 for p in vad_siren_probs if p >= 0.5)

    # 2) Clean + 8dB noisy EMS ASR benchmark
    asr_prompts = [
        "Epinephrine one milligram pushed intravenously.",
        "Dolo 650 tablet given orally.",
        "Tourniquet applied to left leg.",
        "Blood pressure is 120 over 80 millimeters of mercury.",
        "SpO2 is 94 percent.",
        "Heart rate is 102 beats per minute.",
        "Patient reports severe left shoulder pain.",
        "There is no chest pain.",
        "Confirm all pending entries.",
        "Skip this clarification.",
    ]
    raw_wers: list[float] = []
    norm_wers: list[float] = []
    canon_norm_wers: list[float] = []
    noisy_norm_wers: list[float] = []
    noisy_canon_wers: list[float] = []
    rtfs: list[float] = []
    asr_lat_ms: list[float] = []
    transcripts_sample: list[dict[str, str]] = []

    for ref in asr_prompts:
        pcm = synth_16k(ref)
        dur_s = len(pcm) / RATE
        t0 = perf_counter()
        out = whisper.transcribe(pcm)
        dt = perf_counter() - t0
        asr_lat_ms.append(dt * 1000.0)
        rtfs.append(dt / dur_s)
        norm = normalize_ems_transcript(out.text)
        raw_wers.append(_wer(ref, out.text))
        norm_wers.append(_wer(ref, norm))
        canon_norm_wers.append(_wer(ref, norm, canonical=True))

        noisy = _mix_siren_noise(pcm, snr_db=8.0)
        out_n = whisper.transcribe(noisy)
        norm_n = normalize_ems_transcript(out_n.text)
        noisy_norm_wers.append(_wer(ref, norm_n))
        noisy_canon_wers.append(_wer(ref, norm_n, canonical=True))
        transcripts_sample.append({"ref": ref, "clean": norm, "noisy_8db": norm_n})

    return {
        "whisper_device": f"{whisper.device}/{whisper.compute}",
        "wake_tpr": round(wake_tp / len(wake_positives), 4),
        "wake_fpr": round(wake_fp / len(wake_negatives), 4),
        "vad_pure_siren_fp_frames": f"{vad_noise_fp}/{len(vad_siren_probs)}",
        "clean_raw_wer": round(mean(raw_wers), 4),
        "clean_normalized_wer": round(mean(norm_wers), 4),
        "clean_canonical_wer": round(mean(canon_norm_wers), 4),
        "noisy_8db_normalized_wer": round(mean(noisy_norm_wers), 4),
        "noisy_8db_canonical_wer": round(mean(noisy_canon_wers), 4),
        "mean_rtf": round(mean(rtfs), 4),
        "mean_asr_ms": round(mean(asr_lat_ms), 1),
        "samples": transcripts_sample[:5],
    }


def run_full_benchmark(*, with_models: bool = True, with_audio: bool = True) -> dict[str, Any]:
    settings = Settings.local()
    t_init = perf_counter()
    models = ClinicalModels(settings) if with_models else None
    ner_init_s = round(perf_counter() - t_init, 2) if with_models else 0.0

    all_cases = MEDICATION_CASES + PROCEDURE_CASES + VITAL_CASES + FINDING_TIME_CASES
    ext_report = evaluate_extraction_cases(all_cases, models=models)
    wf_report = evaluate_commands_and_workflows(models=models)
    chart_report = evaluate_charting_and_exchange(models=models)
    audio_report = evaluate_audio_pipeline(settings) if with_audio else None

    return {
        "ner_init_seconds": ner_init_s,
        "ner_warnings": models.load_warnings if models else [],
        "extraction": ext_report,
        "workflows": wf_report,
        "charting": chart_report,
        "audio": audio_report,
    }


def main() -> int:
    report = run_full_benchmark(with_models=True, with_audio=True)
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
