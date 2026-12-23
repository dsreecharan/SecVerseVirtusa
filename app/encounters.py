from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from app.clinical.context import link_context, relate, usable
from app.clinical.events import SIDE, SITE, extract_events, missing_fields
from app.clinical.language import stated_time
from app.clinical.medication import BRANDS, identity, medication_fields, normalize_route
from app.clinical.models import Entity
from app.storage import Store, utc_now

PENDING = {"pending", "deferred"}
ALIASES = {
    "start": {"start a new encounter", "start new encounter", "start encounter", "start patient documentation",
              "begin encounter", "begin patient documentation", "start a patient record", "begin documentation",
              "open a fresh patient chart", "open fresh patient chart", "open a new patient chart",
              "open new patient chart", "open a patient chart", "open patient chart", "open a fresh chart",
              "open fresh chart", "open new chart", "open chart", "new encounter", "new patient chart",
              "start a fresh patient chart", "create a new encounter", "create new encounter"},
    "pause": {"pause documentation", "pause encounter", "pause"},
    "resume": {"resume documentation", "resume encounter", "resume"},
    "read": {"read back pending entries", "read back pending entry", "readback pending entries",
             "readback pending entry", "read back", "readback", "repeat the last entry", "repeat last entry"},
    "read_medication": {"read back the medication", "readback the medication"},
    "confirm": {"confirm", "confirm that", "confirm it", "confirm that entry", "confirm the entry", "confirm entry",
                "confirmed", "that's correct", "thats correct", "that is correct", "that's right", "thats right",
                "that is right", "yes", "yeah", "approve", "approve that", "looks good"},
    "reject": {"reject", "reject that", "reject that entry", "reject the entry", "reject entry",
               "cancel entry", "discard", "discard that"},
    "defer": {"skip this clarification", "defer clarification", "skip entry", "skip", "skip that",
              "defer", "defer that", "leave that pending"},
    "correct": {"correct the last medication entry", "correct last medication entry", "correct that medication"},
    "correct_vital": {"correct the last vital sign", "correct that vital sign", "correct the measurement", "change the last reading"},
    "correct_procedure": {"correct the last procedure", "correct that procedure"},
    "correct_focus": {"no correct that", "correct that", "correct the last entry"},
    "summary": {"summarize the patient", "summarize patient", "summarise patient", "patient summary", "prepare handover",
                "give me the patient summary", "give me the patient's summary", "give me a patient summary",
                "give me the summary", "give me a summary", "summary", "summarize", "read summary",
                "prepare the handover", "what findings have we confirmed", "what have we confirmed", "confirmed findings"},
    "close": {"close encounter", "close the encounter", "end encounter", "end the encounter",
              "finish encounter", "finish the encounter", "close patient chart", "close the chart"},
    "close_confirm": {"confirm close", "confirm encounter closure", "confirm close encounter", "close confirm"},
    "cancel_close": {"cancel close", "cancel encounter closure", "keep open"},
    "report": {"generate clinical report", "generate the clinical report", "generate report", "export handover"},
    "print": {"print clinical report", "print the clinical report", "print report"},
    "connect": {"connect simulator", "connect the simulator", "connect simulated monitor", "start simulated monitor",
                "turn on the simulated monitor", "enable the simulator"},
    "disconnect": {"disconnect simulator", "disconnect the simulator", "disconnect simulated monitor", "stop simulated monitor",
                   "turn off the simulated monitor", "disable the simulator"},
}
SLOT_LABELS = (
    "record patient assessment", "record medication", "record a medication", "record a procedure", "record procedure",
    "record vital signs", "record vitals", "record an observation", "record observation",
    "update the patient's condition", "update patient condition", "note this down",
)
INTENT_BY_FORM = {form: intent for intent, forms in ALIASES.items() for form in forms}


@dataclass(frozen=True)
class Reply:
    text: str
    operation: str | None = None
    review_target: tuple[str, int] | None = None


FILLERS = ("hey jarvis ", "jarvis ", "please ", "okay ", "ok ", "yes ", "yeah ", "uh ", "um ")


def parse_intent(text: str) -> str | None:
    normalized = re.sub(r"[^\w\s']", " ", text.casefold().replace("’", "'"))
    normalized = " ".join(normalized.split()).removesuffix(" please").strip()
    candidates = [normalized]
    stripped = normalized
    for _ in range(3):
        changed = False
        for prefix in FILLERS:
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):].strip()
                candidates.append(stripped)
                changed = True
                break
        if not changed:
            break
    for candidate in candidates:
        if candidate in SLOT_LABELS:
            return "dictation_prompt"
        if re.fullmatch(r"(?:readback|readvac|read back) pending entr(?:y|ies)", candidate):
            return "read"
        if re.fullmatch(r"the previous (?:blood pressure|heart rate|oxygen saturation) reading was incorrect", candidate):
            return "correct_named_vital"
        if intent := INTENT_BY_FORM.get(candidate):
            return intent
    return None


def describe(event: dict) -> str:
    status = event["assertion"].replace("_", " ")
    if event["kind"] == "observation" or (event["kind"] == "finding" and event["assertion"] == "negated"):
        return event["text"].rstrip(".") + "."
    fields = event["fields"]
    if event["kind"] == "medication":
        attributes = " ".join(str(fields[key]) for key in ("dose", "dose_unit", "route") if key in fields)
        if "volume" in fields:
            attributes += f", volume {fields['volume']} {fields['volume_unit']}"
        if "concentration" in fields:
            denominator = fields.get("concentration_denominator", "1")
            per_unit = fields["concentration_unit"].replace("/", f" per {denominator} ", 1)
            attributes += f", concentration {fields['concentration']} {per_unit}"
        attributes = attributes.lstrip(", ")
    elif event["kind"] == "vital":
        attributes = " ".join(str(fields[key]) for key in ("value", "unit") if key in fields)
    else:
        attributes = ", ".join(str(fields[key]) for key in ("severity", "change", "site", "laterality", "completion")
                               if key in fields and str(fields[key]).casefold() not in event["label"].casefold())
    detail = f", {attributes}" if attributes else ""
    missing = f" Missing: {', '.join(event['unresolved']).replace('_', ' ')}." if event["unresolved"] else ""
    return f"{event['label']}{detail}. {status.capitalize()}.{missing}"


class Encounters:
    def __init__(self, store: Store, extract: Callable[[str], list[Entity]]):
        self.store = store
        self.extract = extract
        records = store.records()
        self.active_id = next((record["id"] for record in records if record["status"] != "closed"), None)
        self.last_id = self.active_id or (records[0]["id"] if records else None)
        self.spoken_review: tuple[tuple[str, int], str] | None = None

    def mark_readback_delivered(self, target: tuple[str, int] | None) -> None:
        self.spoken_review = (target, utc_now()) if target else None

    def heard_readback(self, target: tuple[str, int], source: dict | None) -> bool:
        if not source or source.get("source") != "microphone":
            return True
        return bool(self.spoken_review and target == self.spoken_review[0] and
                    (source.get("captured_at") or "") >= self.spoken_review[1])

    @staticmethod
    def target(event: dict) -> tuple[str, int]:
        return event["id"], event["version"]

    def active(self) -> dict | None:
        return self.store.get(self.active_id) if self.active_id else None

    def current(self) -> dict | None:
        return self.store.get(self.last_id) if self.last_id else None

    def start(self) -> Reply:
        if self.active_id:
            return Reply("An encounter is already open.")
        identifier = str(uuid4())
        self.store.save({
            "id": identifier, "patient": {"id": "SIM-" + identifier[:8].upper(), "synthetic": True},
            "started_at": utc_now(), "closed_at": None, "status": "active", "events": [], "utterances": [],
            "focus": None, "correction_target": None, "close_requested": False, "simulator_connected": False,
        }, "encounter_started", {})
        self.active_id = self.last_id = identifier
        return Reply("New synthetic patient encounter started.")

    def handle(self, text: str, source: dict | None = None) -> Reply:
        text = text.strip()
        if not text or len(text) > 16000:
            return Reply("Please repeat a shorter statement.")
        intent = parse_intent(text)
        if intent == "start":
            return self.start()
        if intent in {"report", "print"}:
            if self.last_id:
                return Reply("", intent)
            return Reply("There is no encounter available to report.")
        current = self.active()
        if not current:
            return Reply("Say start a new encounter to begin.")
        if intent in {"close", "close_confirm", "cancel_close", "pause", "resume", "connect", "disconnect", "summary"}:
            return self.change_state(current, intent, source)
        if intent in {"read", "read_medication", "confirm", "reject", "defer"}:
            if current["close_requested"] and intent == "confirm":
                return Reply("Say confirm close to end the encounter, or cancel close.")
            return self.review(current, intent, source)
        if intent in {"correct", "correct_vital", "correct_named_vital", "correct_procedure", "correct_focus"}:
            kind = {"correct": "medication", "correct_vital": "vital", "correct_named_vital": "vital",
                    "correct_procedure": "procedure", "correct_focus": None}[intent]
            name = None
            if intent == "correct_named_vital":
                name = "Spo2" if "oxygen saturation" in text.casefold() else next(
                    value for value in ("Blood Pressure", "Heart Rate") if value.casefold() in text.casefold())
            return self.request_correction(current, kind, name)
        if current["close_requested"]:
            return Reply("Say confirm close, or cancel close to continue documenting.")
        if current["status"] == "paused":
            return Reply("Documentation is paused. Say resume documentation to continue.")
        if intent == "dictation_prompt":
            return Reply("Go ahead with the details.")
        if re.match(r"^correction\b", text, re.I) or (
                current.get("correction_target") and self.correction_answer(current, text)):
            return self.correct(current, text, source)
        return self.record(current, text, source)

    def change_state(self, current: dict, intent: str, source: dict | None = None) -> Reply:
        if intent == "summary":
            events = [event for event in current["events"] if event["verification"] == "confirmed"]
            pending = sum(event["verification"] in PENDING for event in current["events"])
            summary = " ".join(describe(item) for item in events[-5:]) or "No confirmed entries yet."
            return Reply(f"{summary} {pending} entries await verification.")
        if intent == "close":
            current["close_requested"] = True
            current["close_request_version"] = current["revision"] + 1
            self.store.save(current, "close_requested", {})
            pending = sum(event["verification"] in PENDING for event in current["events"])
            return Reply(f"{pending} entries remain unverified. Say confirm close to finish, or cancel close to continue.",
                         review_target=(current["id"], current["close_request_version"]))
        if intent == "close_confirm":
            if not current["close_requested"]:
                return Reply("Say close encounter first.")
            if not self.heard_readback((current["id"], current.get("close_request_version", 0)), source):
                return Reply("Say close encounter again and wait for the closure prompt.")
            current.update(status="closed", closed_at=utc_now(), close_requested=False, simulator_connected=False)
            self.store.save(current, "encounter_closed", {})
            self.active_id = None
            return Reply("Encounter closed.", "closed")
        if intent == "cancel_close":
            current["close_requested"] = False
            self.store.save(current, "close_cancelled", {})
            return Reply("Encounter closure cancelled.")
        if intent in {"pause", "resume"}:
            current["status"] = "paused" if intent == "pause" else "active"
            self.store.save(current, f"documentation_{current['status']}", {})
            return Reply("Documentation paused." if intent == "pause" else "Documentation resumed.")
        current["simulator_connected"] = intent == "connect"
        self.store.save(current, f"simulator_{'connected' if intent == 'connect' else 'disconnected'}", {})
        return Reply("Synthetic monitor connected." if intent == "connect" else "Synthetic monitor disconnected.")

    @staticmethod
    def add_utterance(current: dict, text: str, source: dict | None) -> str:
        identifier = str(uuid4())
        current["utterances"].append({
            "id": identifier, "transcript": text, "captured_at": None, "transcribed_at": None,
            "source": "manual", **(source or {}),
        })
        return identifier

    def record(self, current: dict, text: str, source: dict | None) -> Reply:
        focus = next((event for event in current["events"]
                      if event["id"] == current["focus"] and event["verification"] in PENDING
                      and event["unresolved"] and event["kind"] == "medication"), None)
        if focus and re.match(r"^(?:(?:the )?(?:dose|route)\b|(?:the )?medication (?:was|is)\b)", text, re.I):
            current["correction_target"] = focus["id"]
            return self.correct(current, text, source)
        entries = extract_events(text, self.extract(text))
        if not entries:
            return Reply("No documentation was captured. Please repeat.")
        source_id = self.add_utterance(current, text, source)
        for entry in entries:
            entry.update(id=str(uuid4()), utterance_id=source_id, created_at=utc_now(), verification="pending",
                         version=1, confirmed_at=None)
        link_context(entries, current["events"])
        current["events"].extend(entries)
        current["focus"] = entries[0]["id"] if len(entries) == 1 else None
        self.store.save(current, "entries_recorded", {"utterance_id": source_id, "entries": entries})
        if len(entries) == 1:
            entry = entries[0]
            if entry["kind"] == "medication" and entry["unresolved"]:
                return Reply(self.medication_prompt(entry), review_target=self.target(entry))
            return Reply(describe(entry) + " Say confirm or correct the entry.", review_target=self.target(entry))
        return Reply(f"{len(entries)} draft entries captured. Say read back pending entries to review them.")

    def review(self, current: dict, intent: str, source: dict | None = None) -> Reply:
        pending = sorted((event for event in current["events"] if event["verification"] in PENDING),
                         key=lambda event: event["verification"] == "deferred")
        if intent == "read_medication":
            pending = [event for event in pending if event["kind"] == "medication"]
            if not pending:
                confirmed = [event for event in usable(current["events"])
                             if event["kind"] == "medication" and event["verification"] == "confirmed"]
                return Reply(describe(confirmed[-1]) if confirmed else "No medication entry is available.")
        if not pending:
            return Reply("No entries await verification.")
        selected = next((event for event in pending if event["id"] == current["focus"]), None)
        if intent in {"read", "read_medication"}:
            selected = selected or pending[0]
            current["focus"] = selected["id"]
            self.store.save(current, "entry_read_back", {"event_id": selected["id"]})
            return Reply(describe(selected) + " Say confirm, reject, or skip this clarification.",
                         review_target=self.target(selected))
        if not selected and len(pending) != 1:
            return Reply("Several entries await verification. Say read back pending entries first.")
        selected = selected or pending[0]
        if intent == "confirm" and selected["unresolved"]:
            if selected["kind"] == "medication":
                return Reply(self.medication_prompt(selected).replace("Please state", "Please provide", 1),
                             review_target=self.target(selected))
            return Reply(describe(selected) + " Please provide the missing details, or say skip this clarification.")
        if intent in {"confirm", "reject", "defer"} and not self.heard_readback(self.target(selected), source):
            return Reply("Wait for the entry to be read back. " + describe(selected), review_target=self.target(selected))
        if intent == "confirm" and selected.get("supersedes"):
            original = next(event for event in current["events"] if event["id"] == selected["supersedes"])
            if original["verification"] in {"rejected", "superseded"}:
                return Reply("The original entry has already changed. Reject this draft before trying again.")
            original["verification"] = "superseded"
            original["corrected_at"] = utc_now()
            relate(selected, "supersedes", original)
        selected["verification"] = {"confirm": "confirmed", "reject": "rejected", "defer": "deferred"}[intent]
        if intent == "confirm":
            selected["confirmed_at"] = utc_now()
            if selected["fields"].get("category") == "demographics":
                for key in ("name", "age", "provisional_identifier"):
                    if key in selected["fields"]:
                        current["patient"][key] = selected["fields"][key]
        remaining = [event for event in pending if event["id"] != selected["id"] and event["verification"] == "pending"]
        current["focus"] = remaining[0]["id"] if remaining else None
        if current["correction_target"] == selected["id"]:
            current["correction_target"] = None
        self.store.save(current, f"entry_{selected['verification']}", {"entry": selected})
        label = selected["verification"].capitalize()
        if remaining:
            return Reply(f"Entry {label.lower()}. {describe(remaining[0])}", review_target=self.target(remaining[0]))
        return Reply(f"Entry {label.lower()}.")

    @staticmethod
    def medication_prompt(entry: dict) -> str:
        if "medication identity" in entry["unresolved"]:
            return "Please name the medication, or say skip this clarification."
        if "dose" in entry["unresolved"] or "dose_unit" in entry["unresolved"]:
            return f"{entry['label']}. Please state the dose and unit, or say skip this clarification."
        if "route" in entry["unresolved"]:
            return f"{entry['label']}. Please state the route, or say skip this clarification."
        return describe(entry)

    def request_correction(self, current: dict, kind: str | None, name: str | None = None) -> Reply:
        candidates = usable(current["events"])
        entry = next((event for event in reversed(candidates) if (
            event["kind"] == kind and (name is None or event["label"] == name)
            if kind else event["id"] == current.get("focus"))), None)
        if not entry:
            return Reply(f"There is no {kind} entry to correct." if kind else "Please identify the entry to correct.")
        current["correction_target"] = entry["id"]
        self.store.save(current, "correction_requested", {"event_id": entry["id"]})
        if kind == "vital":
            return Reply(f"Correcting {entry['label']}. Repeat the measurement name, value, and unit.")
        if entry["kind"] == "medication":
            return Reply(f"Correcting {entry['label']}. State the corrected dose and route as applicable.")
        return Reply(f"Correcting {entry['label']}. State the corrected detail.")

    @staticmethod
    def correction_answer(current: dict, text: str) -> bool:
        entry = next((item for item in usable(current["events"]) if item["id"] == current["correction_target"]), None)
        if entry is None:
            return False
        if entry["kind"] == "medication":
            return bool(re.match(r"^(?:the )?(?:dose|route|it was|that medication)|^\d", text, re.I)
                        or (len(text.split()) <= 7 and medication_fields(text)
                            and not re.search(r"\b(?:gave|given|received|administered)\b", text, re.I)))
        if entry["kind"] == "vital":
            return any(item["label"] == entry["label"] for item in extract_events(text, []))
        return bool(re.match(rf"^(?:it was|the time|at|(?:the )?(?:{SIDE}) (?:{SITE}))\b", text, re.I))

    def correct(self, current: dict, text: str, source: dict | None) -> Reply:
        candidates = usable(current["events"])
        explicit = next((event for event in candidates if event["id"] == current.get("correction_target")), None)
        corrected_text = re.split(r",?\s+not\b", text, maxsplit=1, flags=re.I)[0]
        named_identity = re.fullmatch(r"(?:correction[, ]+)?(?:the )?medication (?:was|is) ([\w -]{1,80})[.!]?",
                                      corrected_text, re.I)
        clarification = (identity(named_identity[1].strip()) if named_identity and explicit and
                         "medication identity" in explicit["unresolved"] else None)
        if clarification and not clarification["candidate"]:
            return Reply("Please repeat the full medication name, or say skip this clarification.")
        clock = stated_time(corrected_text)
        laterality = re.search(rf"\b({SIDE}) ({SITE})\b", corrected_text, re.I)
        named = [event for event in candidates if re.search(r"\b" + re.escape(event["label"]) + r"\b", corrected_text, re.I)]
        if explicit:
            matching = [explicit] if clarification or not named or all(event["id"] == explicit["id"] for event in named) else []
        elif named:
            matching = named
        elif re.search(r"\bprocedure\b", corrected_text, re.I):
            matching = [event for event in candidates if event["kind"] == "procedure"]
        elif laterality:
            matching = [event for event in candidates if event["kind"] in {"finding", "procedure"}
                        and event["fields"].get("site") == laterality[2].lower()]
        else:
            matching = [event for event in candidates if event["kind"] == "medication"]
        original = matching[0] if len(matching) == 1 else None
        if not original:
            source_id = self.add_utterance(current, text, source)
            self.store.save(current, "correction_reference_unresolved", {"utterance_id": source_id})
            if clock["clinical_time"] or laterality:
                return Reply("Please name the entry to correct or specify the previous reading.")
            return Reply("Please name the medication to correct, or say correct the last medication entry.")
        kind = original["kind"]
        fields = {}
        if kind == "vital":
            matches = [event for event in extract_events(corrected_text, []) if
                       event["kind"] == "vital" and event["label"] == original["label"]
                       and event["assertion"] == "reported" and not event["unresolved"]]
            if len(matches) == 1:
                fields = matches[0]["fields"]
            elif not clock["clinical_time"] or re.search(r"\b(?:blood pressure|heart rate|oxygen saturation|"
                                                          r"temperature|respiratory rate|blood glucose|pain score|GCS)\b",
                                                          corrected_text, re.I):
                return Reply("Please repeat the same measurement name with one value and its unit.")
        elif kind == "medication":
            fields = medication_fields(corrected_text)
            if not fields and not clock["clinical_time"] and not clarification:
                return Reply("Please repeat the corrected numeric dose and unit, or state the route.")
        elif laterality and kind in {"finding", "procedure"}:
            fields = {"laterality": laterality[1].lower(), "site": laterality[2].lower()}
        if not fields and not clock["clinical_time"] and not clarification:
            return Reply("Please state the corrected site or time.")
        source_id = self.add_utterance(current, text, source)
        correction = deepcopy(original)
        # A correction to an unconfirmed replacement supersedes its underlying original after approval.
        supersedes = original["supersedes"] if original.get("supersedes") and original["verification"] in PENDING else original["id"]
        if supersedes != original["id"]:
            original["verification"] = "superseded"
        correction.update(
            id=str(uuid4()), utterance_id=source_id, created_at=utc_now(), verification="pending", confirmed_at=None,
            extraction_method="spoken correction", supersedes=supersedes, replaces_draft=original["id"],
            version=original["version"] + 1, text=text, span=[0, len(text)], clause_span=[0, len(text)],
            assertion_span=[0, len(text)], entities=[], corrected_at=None,
        )
        correction["fields"].update(fields)
        if "route" in fields:
            correction["normalized_route"] = normalize_route(fields["route"])
        if clarification:
            correction["medication_identity"] = clarification
            correction["label"] = BRANDS.get(clarification["original"].casefold(), clarification["original"])
        if fields.get("laterality") and kind == "finding" and original["label"].casefold().endswith("pain"):
            correction["label"] = f"{fields['laterality']} {fields['site']} pain"
        if clock["clinical_time"]:
            for key in ("time_expression", "clinical_day_offset", "relative_minutes", "related_event_id"):
                correction.pop(key, None)
            correction.update(clock)
        correction["relationships"] = []
        relate(correction, "corrects", original)
        correction["unresolved"] = missing_fields(kind, correction["assertion"], correction["fields"])
        correction["unresolved"].extend(field for field in original["unresolved"]
                                        if field in {"procedure identity", "medication identity", "referenced finding"}
                                        and not (clarification and field == "medication identity"))
        correction["documentation_quality"] = "ambiguous" if correction["unresolved"] else "structured"
        current["events"].append(correction)
        current.update(focus=correction["id"], correction_target=None)
        self.store.save(current, "correction_recorded", {"replacement": correction, "original_id": original["id"]})
        return Reply("Correction captured. " + describe(correction) + " Say confirm or reject the entry.",
                     review_target=self.target(correction))

    def add_measurements(self, rows: list[dict]) -> None:
        current = self.active()
        if not current or current["status"] != "active" or not current["simulator_connected"]:
            return
        associated = [{**row, "simulation": {**row["simulation"], "encounter_id": current["id"]}} for row in rows]
        current["events"].extend(associated)
        self.store.save(current, "simulated_measurements", {"entries": associated})

    def manual_review(self, event_id: str | None, intent: str) -> Reply:
        current = self.active()
        if not current:
            return Reply("Say start a new encounter to begin.")
        if event_id and any(item["id"] == event_id and item["verification"] in PENDING for item in current["events"]):
            current["focus"] = event_id
        return self.review(current, intent, {"source": "manual", "captured_at": utc_now()})

    def manual_edit(self, event_id: str, new_text: str, clinical_time_text: str = "") -> Reply:
        current = self.active()
        if not current:
            return Reply("No open encounter is active.")
        original = next((item for item in usable(current["events"]) if item["id"] == event_id), None)
        if not original:
            return Reply("Selected entry cannot be edited.")
        text = new_text.strip() or original["text"]
        replacement = deepcopy(original)
        supersedes = (original["supersedes"] if original.get("supersedes") and original["verification"] in PENDING
                      else original["id"])
        if supersedes != original["id"]:
            original["verification"] = "superseded"
        replacement.update(
            id=str(uuid4()), created_at=utc_now(), verification="pending", confirmed_at=None,
            extraction_method="manual edit", supersedes=supersedes, replaces_draft=original["id"],
            version=original["version"] + 1, text=text, corrected_at=None,
        )
        if original["kind"] == "observation" and original["extraction_method"] == "verbatim observation":
            replacement["label"] = text.rstrip(".")
        if clinical_time_text.strip():
            clock = stated_time("at " + clinical_time_text.strip())
            if not clock.get("clinical_time"):
                return Reply("Clinical time must be HH:MM (e.g., 14:10).")
            replacement.update(clock)
        replacement["relationships"] = []
        relate(replacement, "corrects", original)
        current["events"].append(replacement)
        current["focus"] = replacement["id"]
        self.store.save(current, "manual_edit_recorded", {"replacement": replacement, "original_id": original["id"]})
        return Reply("Manual edit saved as pending. " + describe(replacement), review_target=self.target(replacement))

    def log_audio_failure(self, reason: str) -> None:
        current = self.active()
        if current:
            self.store.save(current, "audio_capture_interrupted", {"reason": reason})
