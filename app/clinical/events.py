from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from app.clinical.language import NUMBER, number, stated_time
from app.clinical.medication import (CONTEXTUAL_TERMS, DOSE, identity, medication_fields, normalize_route,
                                     spelling_suggestion, terminology_spans)
from app.clinical.models import Entity

SENTENCE_END = re.compile(r"[!?;\n]+|(?<!\bI\.O)(?<!\bI\.V)(?<!\bi\.o)(?<!\bi\.v)(?<!\bi\.m)(?<!\bp\.o)(?<!\bB\.P)\.(?=\s|$)")
LINK = re.compile(r"\b(?:but|then|and)\b|,(?=\s*at\s)", re.I)
SIDE = r"left|right|bilateral"
SITE = (r"shoulder|wrist|forearm|upper arm|elbow|hand|ankle|foot|toe|knee|thigh|leg|tibia|humeral head|humerus|hip|pelvis|"
        r"neck|back|chest|sternum|abdomen|head|face|scalp|finger")
SEVERITY = r"mild|moderate|severe"
ACTION = re.compile(r"\b(?:gave|give|given|administer\w*|receiv\w+|pushed|bolused|infused|hung|"
                    r"performed|placed|appl(?:y|ied)|inserted|started|completed|delivered|established|withheld|"
                    r"done|put|cannulated|"
                    r"consider\w*|attempt\w*|plan\w*|decompressed|packed|ventilated|shocked|paced|immobilized|extricated|secured)\b", re.I)
REPORT = re.compile(r"\b(?:denies|reports|states|notes|complains|reported|shows|observed)\b", re.I)
FINDING_MODIFIERS = {"worse", "worsened", "better", "easier", "improved", "mild", "moderate", "severe"}
CONTRACTED_NOT = r"(?:is|are|was|were|do|does|did|has|have|had|could|should|would|ca)n['’]t"
NEGATION = re.compile(rf"\b(?:no|denies|without|(?:did|has|was|were|could|can|should|would) not|"
                      rf"{CONTRACTED_NOT}|not given|not administered|not performed|never)\b", re.I)
HISTORY = re.compile(r"\b(?:previously|yesterday|last night|history of|medical history|usually takes|last week)\b", re.I)
UNCERTAIN = re.compile(r"\b(?:might|may|possible|possibly|suspect(?:ed)?|unclear|if|cannot rule out)\b", re.I)
PLANNED = re.compile(r"\b(?:plan(?:ned|ning|s)?|will|should|intend(?:s)?|consider(?:ing|ed|s)?|prepare to|"
                     r"to be (?:given|administered|performed))\b", re.I)
INCOMPLETE = re.compile(rf"\b(?:not|{CONTRACTED_NOT}) (?:done|complete[dt]?|perform(?:ed)?|place[dt]?|"
                        rf"insert(?:ed)?|start(?:ed)?)\b", re.I)
ATTEMPTED = re.compile(r"\battempt(?:ed|ing)\b", re.I)
UNKNOWN_VITAL = re.compile(r"\b(?:unavailable|unknown|unable to (?:get|measure|obtain)|not (?:available|recorded|measured))\b",
                           re.I)
COMPLETED = {
    "medication": re.compile(r"\b(?:given|gave|administered|received|took|taken|injected|delivered|"
                             r"pushed|bolused|infused|hung|nebuli[sz]ed|flushed|"
                             r"placed|chewed|swallowed|applied|inhaled|instilled|sprayed|sucked)\b", re.I),
    "procedure": re.compile(r"\b(?:appl(?:y|ied)|started|performed|placed|completed|inserted|intubated|established|"
                            r"splinted|suctioned|defibrillated|positioned|given|administered|delivered|done|put|cannulated|"
                            r"decompressed|packed|ventilated|shocked|paced|immobilized|extricated|secured)\b", re.I),
}
MEDICATION_CUES = re.compile(r"\b(?:administer\w*|medications?|dose|dosage|give|gave|given|receiv\w+|"
                             r"takes?|taking|taken|took|withheld|tablets?|injected|prescribed|provid\w+|"
                             r"deliver\w*|pushed|push(?:es)?|bolus(?:ed)?|infus\w*|hung|nebuli[sz]\w*|"
                             r"flushed|placed|chew(?:ed|ing)?|swallow(?:ed|ing)?|inhal\w*|instill\w*|spray\w*|"
                             r"consider\w*|attempt\w*|planned)\b", re.I)
DOSE_NAME = re.compile(r"^\s+(?:of\s+)?(?P<name>[A-Za-z][A-Za-z-]{2,79})\b", re.I)
PROCEDURE_CUES = re.compile(r"\b(?:procedures?|interventions?|perform\w*|complet\w*|appl\w+|placed|established|"
                            r"insert\w*|started|attempt\w*|underwent|planned|intubated|splinted|delivered|done|put|cannulated|"
                            r"defibrillated|positioned|suctioned|decompressed|packed|ventilated|shocked|"
                            r"paced|immobilized|extricated|secured|oxygen (?:was )?administered|administered oxygen)\b", re.I)
PROCEDURES = {
    "Oxygen administration": r"oxygen(?: therapy| administration| support)?|non[- ]?rebreather|nasal cannula|high[- ]flow oxygen",
    "IO cannulation": r"i\.?o\.?\s+(?:cannulation|cannula|access|line|insertion|drill)|intraosseous (?:cannulation|access|line|insertion)",
    "IV cannulation": r"iv (?:cannulation|cannula|access|line|insertion)|i\.?v\.?\s+cannula(?:tion)?|venflon(?: cannula)?|peripheral (?:i\.?v\.? )?cannula(?:tion)?|(?:insert|start|place|establish)\w* (?:an? )?iv(?: access| line)?",
    "Airway intervention": r"airway (?:intervention|adjunct|management)|intubation|intubated|bag valve mask|bvm|ambu\s*bag(?:\s+ventilation)?|supraglottic airway|king airway|i[- ]?gel",
    "Airway suction": r"(?:airway |oral )?suction(?:ed|ing)?",
    "Wound dressing": r"(?:wound |sterile |pressure )?dressing|wound packing",
    "Bleeding control": r"(?:bleeding|haemorrhage|hemorrhage) control|direct pressure|hemostatic gauze",
    "Tourniquet application": r"tourniquet(?: application)?",
    "Needle decompression": r"needle decompression|chest decompression|needle thoracostomy",
    "Chest seal": r"(?:vented |occlusive )?chest seal",
    "Splint application": r"splint(?: application|ing|ed)?",
    "Cervical immobilization": r"cervical (?:collar|immobili[sz]ation)|c[ -]collar|spinal immobilization",
    "Pelvic binder": r"pelvic (?:binder|sling|wrap)",
    "CPR": r"cpr|cardiopulmonary resuscitation|chest compressions",
    "Defibrillation": r"defibrillat(?:ion|ed)|aed shock",
    "ECG monitoring": r"12[- ]?lead (?:ecg|ekg)|cardiac monitor(?:ing)?",
    "Patient positioning": r"recovery position|patient positioning|placed (?:supine|prone|upright)",
}
PROCEDURE_RULES = {label: re.compile(rf"\b(?:{pattern})\b", re.I) for label, pattern in PROCEDURES.items()}
_PROC_WORD = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


@lru_cache(maxsize=1)
def global_procedure_terms() -> frozenset[str]:
    """Load global clinical, surgical, diagnostic, and emergency procedures from config/global-procedures.txt."""
    path = Path(__file__).resolve().parents[2] / "config" / "global-procedures.txt"
    if not path.is_file():
        return frozenset()
    lines = path.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip().casefold() for line in lines if len(line.strip()) >= 4)


def global_procedure_spans(clause: str):
    """Yield (start, end, formatted_label) spans matching curated global procedures in O(tokens)."""
    terms = global_procedure_terms()
    if not terms:
        return
    tokens = list(_PROC_WORD.finditer(clause))
    i = 0
    while i < len(tokens):
        for j in range(min(i + 5, len(tokens)), i, -1):
            a, b = tokens[i].start(), tokens[j - 1].end()
            cand = clause[a:b].casefold()
            if cand in terms:
                if (a == 0 or not clause[a - 1].isalnum()) and (b == len(clause) or not clause[b].isalnum()):
                    yield a, b, cand[:1].upper() + cand[1:]
                    i = j
                    break
        else:
            i += 1
SITE_RULE = re.compile(rf"\b(?:(?P<side>{SIDE}) )?(?P<site>{SITE})\b", re.I)
PAIN = re.compile(rf"\b(?:(?P<severity>{SEVERITY}) )?"
                  rf"(?:(?:(?P<side>{SIDE}) )?(?P<site>{SITE}|abdominal) pain|"
                  rf"pain (?:in|at|of|around) (?:(?:the|his|her|their) )?(?:(?P<side_after>{SIDE}) )?(?P<site_after>{SITE}))\b",
                  re.I)
FINDINGS = re.compile(r"\b(?:dizziness|giddiness|vertigo|nausea|vomiting|hematemesis|diarrhea|dehydration|"
                      r"headache|confusion|agitation|bleeding(?!\s+control\b)|wheezing|swelling|rash|hives|urticaria|"
                      r"anaphylaxis|angioedema|shortness of breath|breathing (?:is |was )?(?:easier|difficult|worse)|"
                      r"choking|suffocation|asthma|fracture|broken\s+(?:bone|bones|leg|legs|arm|arms|wrist|ankle|ribs?|jaw|hip)|dislocation|sprain|head injury|polytrauma|crush injury|"
                      r"burns?|electric shock|electrocution|drowning|heat stroke|hypothermia|"
                      r"poisoning|pesticide ingestion|op poisoning|overdose|snakebite|dog bite|scorpion sting|bee sting|insect bite|"
                      r"cardiac arrest|heart attack|myocardial infarction|stroke|paralysis|facial droop|slurred speech|"
                      r"palpitations|hypoglycemia|hyperglycemia|sepsis|septic shock|eclampsia|postpartum hemorrhage|labor pains|"
                      r"fever|high fever|chills|epistaxis|hemoptysis|melena|hematuria|abdominal pain|stomach pain|"
                      r"unresponsive|responsive|unconscious|conscious|fainting|laceration|abrasion|"
                      r"cyanosis|diaphoresis|pallor|hemorrhage(?!\s+control\b)|haemorrhage(?!\s+control\b)|"
                      r"hypoxia|tachycardia|bradycardia|hypotension|hypertension|seizure|convulsions|fits|"
                      r"syncope|altered mental status|stridor|respiratory distress)\b", re.I)
VITAL_RULES = {
    "Blood Pressure": (r"blood pressure|B\.?P\.?", r"mm\s*Hg|millimet(?:er|re)s? of mercury"),
    "Heart Rate": (r"heart rate|pulse", r"bpm|beats per minute"),
    "Respiratory Rate": (r"respiratory rate|respirations", r"breaths per minute|breaths/min"),
    "Spo2": (r"SpO[2₂]|oxygen saturation|O2 saturation|pulse ox(?:imetry)?", r"%|percent(?:age)?"),
    "Temperature": (r"temperature|temp", r"degrees?\s+(?:Celsius|Fahrenheit|centigrade|[CF])|Celsius|Fahrenheit|centigrade|[CF]"),
    "Blood Glucose": (r"blood glucose|blood sugar|random blood sugar|GRBS|RBS|CBG",
                      r"(?:mg|milligrams?)\s*(?:/|slash|per)\s*(?:d\s*l|decilit(?:er|re)s?)"
                      r"|(?:mmol|millimoles?)\s*(?:/|slash|per)\s*(?:l|lit(?:er|re)s?)"),
    "Pain Score": (r"pain score", r"(?:out of|by|/)\s*(?:ten|10)"),
    "Gcs": (r"GCS|Glasgow coma scale", r"(?:out of|by|/)\s*(?:fifteen|15)"),
}
VITAL_MARKER = re.compile(r"\b(?:" + "|".join(cue for cue, _ in VITAL_RULES.values()) + r")\b", re.I)
OTHER_VITALS = {"WEIGHT": r"\bweight\b", "HEIGHT": r"\bheight\b", "BMI": r"\bBMI\b"}
VITAL_VALUES = {
    label: re.compile(rf"\b(?:{cue})\b[\s,:]*(?:(?:was|is|of|at|measured|reads?|reading)\s+)*(?P<first>{NUMBER})"
                      + (rf"\s*(?:/|over|by|upon|bar)\s*(?P<second>{NUMBER})" if label == "Blood Pressure" else "")
                      + rf"(?:\s*(?P<unit>{unit})(?!\w))?", re.I)
    for label, (cue, unit) in VITAL_RULES.items()
}
PRIMARY = {"medication": {"DRUG_NAME"}, "procedure": {"PROCEDURE_NAME", "SURGERY_TYPE"},
           "finding": {"CLINICAL_FINDING", "CONDITION", "DISEASE"}}
REPORTED_BY = re.compile(r"\b(?:the )?(patient|responder|paramedic|crew) (?:reports?|says?|states?|"
                         r"denies|observes?|noted|reported|said)\b", re.I)


@dataclass
class Candidate:
    kind: str
    label: str
    start: int
    end: int
    fields: dict = field(default_factory=dict)
    method: str = "stated clinical terminology"


def classify(text: str, kind: str) -> str:
    if re.search(r"\b(?:allergy status (?:is )?unknown|unknown allerg(?:y|ies))\b", text, re.I):
        return "unknown"
    if kind == "vital" and UNKNOWN_VITAL.search(text):
        return "unknown"
    if kind in COMPLETED and re.search(rf"\b(?:not|never|{CONTRACTED_NOT}) attempted\b", text, re.I):
        return "negated"
    if PLANNED.search(text) and INCOMPLETE.search(text):
        return "planned"
    if kind == "procedure" and ATTEMPTED.search(text) and not (HISTORY.search(text) or UNCERTAIN.search(text)):
        return "attempted"
    if kind == "procedure" and INCOMPLETE.search(text):
        return "not_completed"
    negation = NEGATION.search(text)
    completion = COMPLETED[kind].search(text) if kind in COMPLETED else None
    if negation and (not completion or negation.start() < completion.start()):
        return "negated"
    if HISTORY.search(text):
        return "historical"
    if UNCERTAIN.search(text):
        return "uncertain"
    if PLANNED.search(text):
        return "planned"
    if kind == "medication" and re.search(r"\bwithheld\b", text, re.I):
        return "withheld"
    if kind in COMPLETED and ATTEMPTED.search(text):
        return "attempted"
    if kind in COMPLETED:
        return "completed" if completion else "unspecified"
    if kind == "finding" and re.search(r"\b(?:responder|paramedic|crew) (?:observed|noted)\b", text, re.I):
        return "observed"
    if kind == "finding" and re.search(r"\b(?:is|was) present\b", text, re.I):
        return "present"
    return "reported"


def missing_fields(kind: str, status: str, fields: dict) -> list[str]:
    if kind == "medication" and status == "completed":
        return [key for key in ("dose", "dose_unit", "route") if not fields.get(key)]
    if kind in {"medication", "procedure"} and status == "unspecified":
        return ["intervention status"]
    if kind == "vital" and status not in {"negated", "unknown"}:
        return [key for key in ("value", "unit") if not fields.get(key)]
    return []


def points(text: str, entities: list[Entity] = ()) -> list[tuple[int, int]]:
    ranges = []
    start = 0
    for boundary in (*SENTENCE_END.finditer(text), None):
        stop = boundary.start() if boundary else len(text)
        if boundary and text[boundary.end():].strip() and re.fullmatch(
                r"\s*(?:incident|medical history|patient details|allergies)\s*", text[start:stop], re.I):
            continue
        for separator in LINK.finditer(text, start, stop):
            left = text[start:separator.start()].rstrip(" ,")
            right = text[separator.end():stop].lstrip()
            right_offset = stop - len(right)
            if not left or not right:
                continue
            pivot = separator[0].casefold()
            continuation = re.match(rf"(?:it )?(?:(?:has |was |were |did )?not|{CONTRACTED_NOT}) "
                                    rf"(?:complete[dt]?|place[dt]?|perform(?:ed)?|insert(?:ed)?|start(?:ed)?)\b", right, re.I)
            explicit_head = re.match(rf"(?:the patient |patient )?(?:reports?|denies|observed|at\b|"
                                     rf"(?:{SEVERITY}) (?:pain|\w+ pain))\b", right, re.I)
            medicine = any(item.kind == "medication" and item.label == "DRUG_NAME"
                           and 0 <= item.start - right_offset <= 5 for item in entities) or any(
                index == 0 for index, _, _ in terminology_spans(right))
            independent_action = ACTION.search(right) and (ACTION.search(left) or PAIN.search(left)
                                                            or FINDINGS.search(left)) and (
                medicine or any(rule.search(right) for rule in PROCEDURE_RULES.values()))
            if (pivot in {"then", ","} or (pivot == "but" and not continuation) or explicit_head
                    or VITAL_MARKER.match(right) or independent_action):
                ranges.append((start, start + len(left)))
                start = right_offset
        if text[start:stop].strip(" ,"):
            ranges.append((start, stop))
        if boundary:
            start = boundary.end()
    return ranges


def intersects(first: Candidate, other: Candidate) -> bool:
    return first.start < other.end and other.start < first.end


def vital_unit(label: str, text: str) -> str:
    if label == "Blood Pressure":
        return "mmHg"
    if label == "Blood Glucose":
        return "mmol/L" if text.casefold().startswith("mmol") or text.casefold().startswith("millimole") else "mg/dL"
    if label == "Pain Score":
        return "out of ten"
    if label == "Gcs":
        return "out of fifteen"
    lowered = text.casefold()
    if lowered == "%" or lowered.startswith("percent"):
        return "percent"
    stripped = re.sub(r"^degrees?\s+", "", text, flags=re.I)
    return "Celsius" if stripped.casefold() == "centigrade" else stripped


def source_candidates(text: str, clause: str, start: int, evidence: list[Entity]) -> list[Candidate]:
    candidates = []
    if PROCEDURE_CUES.search(clause) or PLANNED.search(clause) or INCOMPLETE.search(clause):
        sites = list(SITE_RULE.finditer(clause))
        for label, rule in PROCEDURE_RULES.items():
            if match := rule.search(clause):
                after = clause[match.end():]
                # A saturation mention is evidence for a vital sign, rather than an oxygen intervention.
                if label == "Oxygen administration" and re.match(r"\s+saturation\b", after, re.I):
                    continue
                if not (ACTION.search(clause) or PLANNED.search(clause) or ATTEMPTED.search(clause)):
                    continue
                attributes = {}
                if len(sites) == 1:
                    attributes["site"] = sites[0]["site"].lower()
                    if sites[0]["side"]:
                        attributes["laterality"] = sites[0]["side"].lower()
                if ATTEMPTED.search(clause) and INCOMPLETE.search(clause):
                    attributes["completion"] = "not_completed"
                outcome = re.search(r"\b(?:outcome was|outcome is|with) (successful placement|no improvement|improvement)\b",
                                    clause, re.I)
                if outcome:
                    attributes["reported_outcome"] = outcome[1]
                candidates.append(Candidate("procedure", label, start + match.start(), start + match.end(), attributes))
        if ACTION.search(clause) or PLANNED.search(clause) or ATTEMPTED.search(clause):
            for p_start, p_end, p_label in global_procedure_spans(clause):
                attributes = {}
                if len(sites) == 1:
                    attributes["site"] = sites[0]["site"].lower()
                    if sites[0]["side"]:
                        attributes["laterality"] = sites[0]["side"].lower()
                if ATTEMPTED.search(clause) and INCOMPLETE.search(clause):
                    attributes["completion"] = "not_completed"
                cand = Candidate("procedure", p_label, start + p_start, start + p_end, attributes,
                                 "standardized global procedure")
                if not any(intersects(cand, existing) for existing in candidates):
                    candidates.append(cand)
        if sum(item.kind == "procedure" for item in candidates) > 1:
            for item in candidates:
                for key in ("site", "laterality", "reported_outcome"):
                    item.fields.pop(key, None)

    for label, pattern in VITAL_VALUES.items():
        for match in pattern.finditer(clause):
            if UNKNOWN_VITAL.search(clause) or re.match(rf"\s*(?:or|to)\s+{NUMBER}", clause[match.end():], re.I):
                continue
            if not match["unit"] and re.match(r"[:.]\d", clause[match.end():]):
                continue
            paired = label == "Blood Pressure"
            value = number(match["first"], compact=paired)
            second = number(match["second"], compact=True) if paired else None
            if value and (not paired or second):
                fields = {"value": f"{value}/{second}" if paired else value}
                if paired:
                    fields.update(systolic=value, diastolic=second)
                if match["unit"]:
                    fields["unit"] = vital_unit(label, match["unit"])
                candidates.append(Candidate("vital", label, start + match.start(), start + match.end(), fields,
                                            "stated measurement"))
    for label, (cue, _) in VITAL_RULES.items():
        if not any(item.label == label for item in candidates):
            marker = re.search(rf"\b(?:{cue})\b", clause, re.I)
            if marker:
                candidates.append(Candidate("vital", label, start + marker.start(), start + marker.end()))

    for match in PAIN.finditer(clause):
        preceding = clause[:match.start()]
        if re.search(r"\bpain score\s*$", preceding, re.I):
            continue
        site = (match["site"] or match["site_after"]).lower()
        side = match["side"] or match["side_after"]
        fields = {"site": site}
        if side:
            fields["laterality"] = side.lower()
        if match["severity"]:
            fields["severity"] = match["severity"].lower()
        label = " ".join(part for part in (fields.get("laterality"), site, "pain") if part)
        candidates.append(Candidate("finding", label, start + match.start(), start + match.end(), fields))
    for match in FINDINGS.finditer(clause):
        fields = {}
        if match[0].casefold() == "fracture":
            site = re.match(rf"\s+(?:of|in|at) (?:the )?(?:({SIDE}) )?({SITE})\b", clause[match.end():], re.I)
            if site:
                fields["site"] = site[2].lower()
                if site[1]:
                    fields["laterality"] = site[1].lower()
        candidate = Candidate("finding", match[0].lower(), start + match.start(), start + match.end(), fields)
        if not any(intersects(candidate, other) for other in candidates):
            candidates.append(candidate)

    medication_context = bool(MEDICATION_CUES.search(clause))
    has_dose = bool(DOSE.search(clause))
    for lower, upper, term in terminology_spans(clause):
        if medication_context or has_dose or clause.strip(" ,").casefold() == term:
            found = identity(clause[lower:upper])
            label = found["candidate"] if found["method"] == "RxNorm brand relationship" else clause[lower:upper]
            candidate = Candidate("medication", label, start + lower, start + upper, method=found["method"])
            if not any(intersects(candidate, other) for other in candidates):
                candidates.append(candidate)

    if not any(candidate.kind == "medication" for candidate in candidates):
        if unknown_medication := unrecognized_medication(clause, start):
            if not any(intersects(unknown_medication, other) for other in candidates):
                candidates.append(unknown_medication)

    for item in evidence:
        if item.label not in PRIMARY.get(item.kind, ()) and item.label not in OTHER_VITALS:
            continue
        if ((item.start and text[item.start - 1].isalnum() and item.text[0].isalnum())
                or (item.end < len(text) and text[item.end].isalnum() and item.text[-1].isalnum())):
            continue
        if REPORT.fullmatch(item.text):
            continue
        if item.kind == "finding" and (item.text.casefold().strip() in FINDING_MODIFIERS or normalize_route(item.text)):
            continue
        if item.kind == "medication" and not medication_context:
            continue
        if item.kind == "procedure" and not PROCEDURE_CUES.search(clause):
            continue
        if item.kind == "vital" and not re.search(OTHER_VITALS.get(item.label, r"(?!)"), clause, re.I):
            continue
        label = item.label.title() if item.kind == "vital" else item.text
        item_start = item.start
        item_end = item.end
        fields = {}
        if item.kind == "medication":
            joined = re.search(r"\s+(?:and|or|but|then)\s*$", label, re.I)
            if joined:
                item_end = item.start + joined.start()
                label = text[item.start:item_end]
            if not any(char.isalpha() for char in label):
                continue
        if item.kind == "finding":
            side = re.search(rf"\b({SIDE})\s+$", text[start:item.start], re.I)
            if side:
                item_start = start + side.start()
                label = text[item_start:item.end]
                fields["laterality"] = side[1].lower()
            site = SITE_RULE.search(label)
            if site:
                fields["site"] = site["site"].lower()
                if site["side"]:
                    fields["laterality"] = site["side"].lower()
        candidate = Candidate(item.kind, label, item_start, item_end, fields, "model span")
        if any(intersects(candidate, existing) for existing in candidates):
            continue
        candidates.append(candidate)
    if MEDICATION_CUES.search(clause):
        for match in re.finditer(r"\bmedication [A-Z]\b", clause, re.I):
            candidate = Candidate("medication", match[0], start + match.start(), start + match.end())
            if not any(intersects(candidate, item) for item in candidates):
                candidates.append(candidate)
    return sorted(candidates, key=lambda candidate: (candidate.start, candidate.end))


_UNKNOWN_DRUG_STOPWORDS = CONTEXTUAL_TERMS | {
    "by", "medication", "medicine", "drug", "drugs", "fluid", "fluids", "tablet", "tablets",
    "tab", "capsule", "capsules", "injection", "injections", "inj", "syrup", "drops",
    "patient", "no", "not", "or", "and", "the", "a", "an", "to", "for", "with", "via",
    "given", "gave", "administered", "received", "pushed", "infused", "bolused", "delivered",
    "taken", "took", "started", "orally", "intravenously", "intramuscularly", "blood",
    "pressure", "heart", "rate", "pain", "oxygen", "splint", "collar", "dressing",
}


def _valid_unknown_drug_token(token_text: str, clause: str) -> bool:
    low = token_text.casefold()
    if len(low) < 3 or low in _UNKNOWN_DRUG_STOPWORDS:
        return False
    if normalize_route(token_text) or VITAL_MARKER.fullmatch(token_text) or FINDINGS.fullmatch(token_text):
        return False
    if any(rule.fullmatch(token_text) for rule in PROCEDURE_RULES.values()):
        return False
    return True


def unrecognized_medication(clause: str, start: int) -> Candidate | None:
    doses = list(DOSE.finditer(clause))
    if len(doses) == 1:
        dose = doses[0]
        # 1) Verb + Dose + [of] + UnknownName (e.g. "Gave 500 mg of Zynol orally")
        if re.search(r"\b(?:gave|given|administered|received|pushed|infused|bolused|delivered)\s+$", clause[:dose.start()], re.I):
            name = DOSE_NAME.match(clause[dose.end():])
            if name and _valid_unknown_drug_token(name["name"], clause):
                tail = clause[dose.end() + name.end():].strip(" ,.")
                if not tail or normalize_route(tail):
                    lower, upper = name.span("name")
                    return Candidate("medication", name["name"], start + dose.end() + lower, start + dose.end() + upper,
                                     method="unrecognized name in administration")
        # 2) UnknownName + Dose (e.g. "Gave Augmentin 625 mg orally", "Zynol 20 mg IV given", "Tablet Xyzac 250 mg")
        prefix = clause[:dose.start()]
        before = re.search(
            r"(?:^|\b(?:gave|give|given|administered|received|pushed|infused|bolused|delivered|took|taken|started|"
            r"tablet|tablets|tab|capsule|cap|injection|inj|syrup|drug)\s+(?:of\s+)?)"
            r"(?P<name>[A-Za-z][A-Za-z-]{2,79})\s*$",
            prefix,
            re.I,
        )
        if before and _valid_unknown_drug_token(before["name"], clause):
            has_cue = bool(MEDICATION_CUES.search(clause) or re.search(
                r"\b(?:tablet|tablets|tab|capsule|cap|injection|inj|syrup)\b", clause, re.I
            ) or re.search(r"\b(?:iv|im|io|orally|by mouth|sublingual|intranasal)\b", clause[dose.end():], re.I))
            if has_cue:
                lower, upper = before.span("name")
                return Candidate("medication", before["name"], start + lower, start + upper,
                                 method="unrecognized name in administration")
    elif not doses and (MEDICATION_CUES.search(clause) or re.search(
            r"\b(?:tablet|tablets|tab|capsule|cap|injection|inj|syrup)\b", clause, re.I)):
        # 3) Explicit medication form + UnknownName without dose (e.g. "Injection Xylorid given IV")
        form_match = re.search(
            r"\b(?:tablet|tablets|tab|capsule|cap|injection|inj|syrup)\s+(?:of\s+)?(?P<name>[A-Za-z][A-Za-z-]{2,79})\b",
            clause,
            re.I,
        )
        if form_match and _valid_unknown_drug_token(form_match["name"], clause):
            lower, upper = form_match.span("name")
            return Candidate("medication", form_match["name"], start + lower, start + upper,
                             method="unrecognized name in administration")
    return None


ALLERGEN_PATTERN = re.compile(
    r"\b(?:allergic\s+to|allerg(?:y|ies)\s+(?:to|for|of)|anaphylaxis\s+(?:to|from|after)|"
    r"reaction\s+(?:to|from|after))\s+(?P<allergen>[A-Za-z0-9][A-Za-z0-9\s-]{1,40}?)"
    r"(?=$|[,.!;]|\s+(?:causing|with|resulting|and\b|or\b|hives|rash|swelling|anaphylaxis))",
    re.I,
)
ALLERGY_REACTION = re.compile(r"\b(anaphylaxis|hives|urticaria|angioedema|swelling|rash|wheezing|stridor)\b", re.I)


def observation_fields(clause: str) -> tuple[str | None, dict]:
    if re.search(r"\b(?:allerg(?:y|ies|ic)|anaphylaxis\s+(?:to|from|after)|n\.?k\.?d\.?a\.?|n\.?k\.?a\.?)\b", clause, re.I):
        fields: dict[str, str] = {"category": "allergies"}
        if not NEGATION.search(clause):
            if match := ALLERGEN_PATTERN.search(clause):
                fields["allergen"] = match["allergen"].strip(" ,.")
            if react := ALLERGY_REACTION.search(clause):
                fields["reaction_type"] = react[1].lower()
        return "Allergies", fields
    if re.search(r"\b(?:suspected (?:reaction|complication)|possible (?:reaction|complication)|adverse reaction)\b", clause, re.I):
        return "Reported reaction", {"category": "reaction"}
    if re.search(
        r"\b(?:incident|accident|road traffic accident|rta|collision|crash|hit by|fell from|fell off|fell on|"
        r"bike fell|bike slip|tripped|slipped|fell while|fall at|two-?wheeler skid|collapsed|suffered|"
        r"near-?drowning|pesticide ingestion|heat stroke|hot oil burn|crush injury)\b",
        clause,
        re.I,
    ):
        return "Incident", {"category": "incident"}
    age = re.search(rf"\b(?:patient (?:age (?:is )?|is )|age (?:is )?)(?P<age>{NUMBER})[ -]+years?\b", clause, re.I)
    identifier = re.search(r"\b(?:patient (?:identifier|id)|call sign) (?:is )?([a-z]+-\d+|[a-z]+ \d+)\b", clause, re.I)
    if age or identifier:
        fields = {"category": "demographics"}
        if age and (value := number(age["age"])):
            fields["age"] = value
        if identifier:
            fields["provisional_identifier"] = identifier[1]
        return "Patient details", fields
    if re.match(r"\s*(?:patient (?:was )?picked up at|pickup(?: location)?(?: was| is|[,:]))\s+", clause, re.I):
        return "Pickup", {"category": "pickup"}
    if re.search(r"\b(?:medical history|history of)\b", clause, re.I):
        return "History", {"category": "history"}
    return None, {}


_INCIDENT_ONLY_NOUNS = frozenset({"accident", "incident", "collision", "crash", "rta", "road traffic accident"})


def extract_events(text: str, entities: list[Entity], reference: dict | None = None) -> list[dict]:
    events = []
    seen_utterance_items: set[tuple[str, str, str]] = set()
    for start, end in points(text, entities):
        clause = text[start:end]
        evidence = [entity for entity in entities if start <= entity.start < entity.end <= end]
        label, metadata = observation_fields(clause)
        candidates = source_candidates(text, clause, start, evidence)
        if metadata.get("category") in {"demographics", "allergies", "reaction", "pickup"}:
            candidates = []
        elif metadata.get("category") == "incident":
            candidates = [
                item for item in candidates
                if item.kind != "observation"
                and not (item.kind == "finding" and item.label.casefold().strip() in _INCIDENT_ONLY_NOUNS)
            ]
            candidates.insert(0, Candidate("observation", label, start, end, metadata, "evidence-linked observation"))
        medicines = [item for item in candidates if item.kind == "medication"]
        if len(medicines) == 1:
            medicines[0].fields.update(medication_fields(clause))
            indication = re.search(r"\b(?:given|administered|received)\b[^,;]*?\bfor\s+(.+)$", clause, re.I)
            if indication and (PAIN.match(indication[1]) or FINDINGS.match(indication[1])):
                medicines[0].fields["reported_indication"] = indication[1]
        elif medicines:
            portions = [text[item.end:next_item.start] for item, next_item in zip(medicines, medicines[1:])]
            portions.append(text[medicines[-1].end:end])
            details = [medication_fields(part) for part in portions]
            # A single shared dose or route in a list is not assigned to any medicine.
            if all("dose" in detail or "volume" in detail for detail in details):
                for item, detail in zip(medicines, details):
                    item.fields.update(detail)
        if not candidates:
            candidates = [Candidate("observation", label or clause.strip(" ,"), start, end, metadata,
                                    "evidence-linked observation" if label else "verbatim observation")]
        alternative_medicines = any(re.fullmatch(r"\s*(?:,\s*)?or\s*", text[left.end:right.start], re.I)
                                    for left, right in zip(medicines, medicines[1:]))
        for candidate in candidates:
            event = make_event(candidate, clause, evidence, (start, end), reference)
            if candidate.kind == "medication" and alternative_medicines:
                event["assertion"] = "uncertain"
                event["fields"] = {}
                event["unresolved"] = ["medication identity"]
                event["documentation_quality"] = "ambiguous"
            dedupe_key = (
                event["kind"],
                event["label"].casefold(),
                event["text"].rstrip(" .!?").casefold(),
            )
            if dedupe_key in seen_utterance_items:
                continue
            seen_utterance_items.add(dedupe_key)
            events.append(event)
    return events


def make_event(candidate: Candidate, clause: str, evidence: list[Entity], scope: tuple[int, int],
               reference: dict | None) -> dict:
    status = classify(clause, candidate.kind)
    unresolved = missing_fields(candidate.kind, status, candidate.fields)
    if candidate.kind == "procedure" and candidate.method == "model span" and status == "completed":
        unresolved.append("procedure identity")
    attributes = {}
    if candidate.kind == "medication":
        original = clause[candidate.start - scope[0]:candidate.end - scope[0]]
        attributes["medication_identity"] = identity(original)
        if (candidate.method in {"model span", "unrecognized name in administration"}
                and attributes["medication_identity"]["candidate"] is None):
            unresolved.append("medication identity")
            if suggestion := spelling_suggestion(original):
                attributes["medication_identity"]["suggestion"] = suggestion
        if "route" in candidate.fields:
            attributes["normalized_route"] = normalize_route(candidate.fields["route"])
    if status == "uncertain" and re.search(r"\bsuspect(?:ed)?\b", clause, re.I):
        attributes["assertion_detail"] = "suspected"
    source = REPORTED_BY.search(clause)
    return {
        "kind": candidate.kind, "label": candidate.label, "text": clause.strip(" ,"), "assertion": status,
        "fields": candidate.fields, "span": [candidate.start, candidate.end], "clause_span": list(scope),
        "assertion_span": list(scope), "reported_by": source[1].lower() if source else None,
        "entities": [asdict(entity) for entity in evidence], "extraction_method": candidate.method,
        "documentation_quality": ("ambiguous" if unresolved else
                                  "verbatim" if candidate.kind == "observation" and not candidate.fields else
                                  "partial" if candidate.method == "model span" else "structured"),
        "unresolved": unresolved, **attributes, **stated_time(clause, reference),
    }
