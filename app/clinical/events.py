from __future__ import annotations

import re
from dataclasses import asdict
from datetime import datetime, timedelta

from app.clinical.models import Entity

CLAUSES = re.compile(r"[^.!?;\n]+(?:\.(?=\d)[^.!?;\n]+)*")
COORDINATORS = re.compile(r"(?:,\s*)?\b(?:but|then)\b\s*|,\s*(?=and\b)", re.I)
PROCEDURE_RULE = re.compile(
    r"\b(?:oxygen(?: therapy)?|(?:a )?(?:splint|dressing|cervical collar))"
    r"(?=\s+(?:was\s+)?(?:started|applied|placed|given)\b)", re.I)
REPORTING_CUES = {"denies", "reports", "states", "notes", "reported", "complains", "shows"}
DOSE = re.compile(r"\b(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>milligrams?|micrograms?|grams?|millilit(?:er|re)s?|units?|mcg|mg|ml|g)\b", re.I)
ROUTE = re.compile(r"\b(?:intravenous(?:ly)?|intramuscular(?:ly)?|subcutaneous(?:ly)?|intranasal(?:ly)?|orally|by mouth|oral|IV|IM|PO|SC)\b", re.I)
TIME = re.compile(
    r"\bat\s+(?:(?P<hour>[01]?\d|2[0-3])[:.](?P<minute>[0-5]\d)|"
    r"(?P<compact>[01]\d|2[0-3])(?P<tail>[0-5]\d))(?:\s*(?P<meridiem>[ap]\.?m)\b)?(?!\d|\.\d)\b",
    re.I,
)
RELATIVE = re.compile(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten) minutes? later\b", re.I)
NUMBER_WORDS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
PRIMARY = {
    "medication": {"DRUG_NAME"},
    "procedure": {"PROCEDURE_NAME", "SURGERY_TYPE"},
    "finding": {"CLINICAL_FINDING", "CONDITION", "DISEASE"},
    "vital": {"BLOOD_PRESSURE", "HEART_RATE", "RESPIRATORY_RATE", "TEMPERATURE", "SPO2",
              "WEIGHT", "HEIGHT", "BMI", "PAIN_SCORE", "GCS", "BLOOD_GLUCOSE"},
}
UNITS = {**dict.fromkeys(("milligram", "milligrams", "mg"), "mg"),
         **dict.fromkeys(("microgram", "micrograms", "mcg"), "mcg"),
         **dict.fromkeys(("gram", "grams", "g"), "g"),
         **dict.fromkeys(("milliliter", "milliliters", "millilitre", "millilitres", "ml"), "mL"),
         "unit": "unit", "units": "unit"}
NUMERIC_VITALS = {
    "BLOOD_PRESSURE": re.compile(r"\b(?:blood pressure|BP)\s*(?:was |is |of |at )?(\d{2,3}\s*(?:/|over)\s*\d{2,3})(?:\s*(mm\s*Hg))?\b", re.I),
    "HEART_RATE": re.compile(r"\b(?:heart rate|pulse)\s*(?:was |is |of |at )?(\d{2,3})(?:\s*(bpm|beats per minute))?\b", re.I),
    "RESPIRATORY_RATE": re.compile(r"\b(?:respiratory rate|respirations)\s*(?:was |is |of |at )?(\d{1,2})(?:\s*(breaths per minute))?\b", re.I),
    "SPO2": re.compile(r"\b(?:spo2|oxygen saturation)\s*(?:was |is |of |at )?(\d{2,3})(?:\s*(%|percent)\b|\s*%)?", re.I),
    "TEMPERATURE": re.compile(r"\b(?:temperature|temp)\s*(?:was |is |of |at )?(\d{2,3}(?:\.\d+)?)(?:\s*(?:degrees?\s+)?(Celsius|Fahrenheit|[CF])\b)?", re.I),
    "BLOOD_GLUCOSE": re.compile(r"\b(?:blood glucose|blood sugar)\s*(?:was |is |of |at )?(\d+(?:\.\d+)?)(?:\s*(mg/dL|mmol/L))?", re.I),
}
VITAL_NAMES = {**{label: pattern.pattern.split(r"\s*", maxsplit=1)[0] for label, pattern in NUMERIC_VITALS.items()},
               "WEIGHT": r"\bweight\b", "HEIGHT": r"\bheight\b", "BMI": r"\bBMI\b",
               "PAIN_SCORE": r"\bpain score\b", "GCS": r"\b(?:GCS|Glasgow coma scale)\b"}
INTERVENTION_CUES = {
    "medication": re.compile(
        r"\b(?:administer\w*|medications?|dose|dosage|give|gave|given|receiv\w+|takes?|taking|taken|"
        r"withheld|tablets?|injected|prescribed|provid\w+)\b", re.I),
    "procedure": re.compile(
        r"\b(?:procedures?|interventions?|perform\w*|complet\w*|appl\w+|placed|insert\w*|"
        r"started|attempt\w*|underwent|planned|intubated|splinted)\b", re.I),
}


def classify(text: str, kind: str) -> str:
    if re.search(r"\b(?:no|denies|without|did not|(?:has|was|were) not|not given|not administered|not performed|withheld)\b",
                 text, re.I):
        return "negated"
    if re.search(r"\b(?:previously|yesterday|last night|history of|prior to arrival|usually takes)\b", text, re.I):
        return "historical"
    if re.search(r"\b(?:might|may|possible|possibly|suspect(?:ed)?|unclear|if)\b", text, re.I):
        return "uncertain"
    if re.search(r"\b(?:plan(?:ned|ning)?|will|intend(?:s)?|consider(?:ing)?|prepare to)\b", text, re.I):
        return "planned"
    if kind in {"medication", "procedure"}:
        if re.search(r"\b(?:given|gave|administered|applied|started|performed|placed|completed|inserted)\b", text, re.I):
            return "completed"
        return "unspecified"
    return "reported"


def stated_time(text: str, reference: dict | None) -> dict:
    match = TIME.search(text)
    if match:
        hour = int(match["hour"] or match["compact"])
        minute = int(match["minute"] or match["tail"])
        meridiem = match["meridiem"]
        if not meridiem or 1 <= hour <= 12:
            if meridiem:
                hour = hour % 12 + (12 if meridiem[0].casefold() == "p" else 0)
            return {"clinical_time": f"{hour:02}:{minute:02}", "time_source": "stated_clock"}
    relative = RELATIVE.search(text)
    if relative and reference and reference.get("clinical_time") and reference.get("time_source") == "stated_clock":
        word = relative[1].casefold()
        minutes = int(word) if word.isdigit() else NUMBER_WORDS[word]
        clock = datetime.strptime(reference["clinical_time"], "%H:%M") + timedelta(minutes=minutes)
        return {"clinical_time": clock.strftime("%H:%M"), "time_source": "relative_to_stated_clock",
                "related_event_id": reference["id"], "relative_minutes": minutes}
    return {"clinical_time": None, "time_source": "unknown"}


def medication_fields(text: str) -> dict:
    doses, routes = list(DOSE.finditer(text)), list(ROUTE.finditer(text))
    fields = {}
    if len(doses) == 1:
        fields.update(dose=doses[0]["value"], dose_unit=UNITS[doses[0]["unit"].casefold()])
    if len(routes) == 1:
        fields["route"] = routes[0][0]
    return fields


def missing_fields(kind: str, status: str, fields: dict) -> list[str]:
    if kind == "medication" and status == "completed":
        return [key for key in ("dose", "dose_unit", "route") if not fields.get(key)]
    if kind in {"medication", "procedure"} and status == "unspecified":
        return ["intervention status"]
    if kind == "vital":
        return [key for key in ("value", "unit") if not fields.get(key)]
    return []


def points(text: str) -> list[tuple[int, int]]:
    ranges = []
    for clause in CLAUSES.finditer(text):
        start = clause.start()
        for separator in COORDINATORS.finditer(clause[0]):
            end = clause.start() + separator.start()
            if text[start:end].strip(" ,"):
                ranges.append((start, end))
            start = clause.start() + separator.end()
        if text[start:clause.end()].strip(" ,"):
            ranges.append((start, clause.end()))
    return ranges


def supported_candidate(entity: Entity, clause: str, transcript: str) -> bool:
    if entity.label not in PRIMARY[entity.kind]:
        return False
    if entity.start and transcript[entity.start - 1].isalnum() and entity.text[0].isalnum():
        return False
    if entity.end < len(transcript) and transcript[entity.end].isalnum() and entity.text[-1].isalnum():
        return False
    if entity.kind in INTERVENTION_CUES:
        return bool(INTERVENTION_CUES[entity.kind].search(clause))
    if entity.kind == "vital":
        return bool(re.search(VITAL_NAMES[entity.label], clause, re.I))
    return entity.text.casefold().strip() not in REPORTING_CUES


def extract_events(text: str, entities: list[Entity], reference: dict | None = None) -> list[dict]:
    events = []
    for start, end in points(text):
        clause = text[start:end]
        evidence = [entity for entity in entities if start <= entity.start < entity.end <= end]
        primary = [entity for entity in evidence if supported_candidate(entity, clause, text)]
        count_drugs = sum(item.kind == "medication" for item in primary)
        count_procedures = sum(item.kind == "procedure" for item in primary)
        parsed_vitals = {label: pattern.search(clause) for label, pattern in NUMERIC_VITALS.items()}
        for entity in primary:
            if entity.kind == "vital":
                continue
            if entity.kind == "finding" and (count_drugs or count_procedures):
                # Overlapping findings can be drug/procedure names or body-site attributes.
                if any(other.kind in {"medication", "procedure"} and
                       entity.start < other.end and other.start < entity.end for other in primary):
                    continue
            kind = entity.kind
            # Bind medication attributes only within an unambiguous single-drug clause.
            fields = medication_fields(clause) if kind == "medication" and count_drugs == 1 else {}
            if kind == "procedure" and count_procedures == 1:
                for label, key in (("PROCEDURE_SITE", "site"), ("DEVICE_USED", "device")):
                    matches = [item.text for item in evidence if item.kind == "procedure" and item.label == label]
                    if len(matches) == 1:
                        fields[key] = matches[0]
            span_start = entity.start
            if kind == "finding":
                laterality = re.search(r"\b(?:left|right|bilateral)\s+$", text[start:entity.start], re.I)
                if laterality:
                    span_start = start + laterality.start()
            events.append(make_event(kind, text[span_start:entity.end], clause, fields, evidence, (span_start, entity.end),
                                     (start, end), reference, "model + evidence rules"))
        if not count_procedures:
            match = PROCEDURE_RULE.search(clause)
            if match and not any(entity.kind == "medication" and entity.text.casefold() == match[0].casefold()
                                 for entity in primary):
                events.append(make_event("procedure", match[0], clause, {}, evidence,
                                         (start + match.start(), start + match.end()), (start, end),
                                         reference, "stated intervention rule"))
        for label, match in parsed_vitals.items():
            if match:
                value = re.sub(r"\s*(?:over|/)\s*", "/", match[1], flags=re.I)
                fields = {"value": value, "unit": match[2]} if match[2] else {"value": value}
                events.append(make_event("vital", label.replace("_", " ").title(), clause, fields, evidence,
                                         (start + match.start(), start + match.end()), (start, end),
                                         reference, "stated measurement rule"))
        for entity in primary:
            if entity.kind == "vital" and not parsed_vitals.get(entity.label):
                events.append(make_event("vital", entity.label.replace("_", " ").title(), clause, {}, evidence,
                                         (entity.start, entity.end), (start, end), reference, "model span"))
        if not any(event["clause_span"] == [start, end] for event in events):
            events.append(make_event("observation", clause.strip(), clause, {}, evidence,
                                     (start, end), (start, end), reference, "verbatim observation"))
    return events


def make_event(kind, label, clause, fields, evidence, span, clause_span, reference, method) -> dict:
    status = classify(clause, kind)
    return {
        "kind": kind, "label": label, "text": clause.strip(" ,"), "assertion": status, "fields": fields,
        "span": list(span), "clause_span": list(clause_span),
        "entities": [asdict(entity) for entity in evidence], "extraction_method": method,
        "unresolved": missing_fields(kind, status, fields),
        **stated_time(clause, reference),
    }
