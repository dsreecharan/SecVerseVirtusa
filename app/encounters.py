from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from app.clinical.context import link_context, relate, usable
from app.clinical.events import MEDICATION_CUES, SIDE, SITE, classify, extract_events, missing_fields
from app.clinical.language import stated_time
from app.clinical.medication import identity, medication_fields, normalize_route
from app.clinical.models import Entity
from app.storage import Store, utc_now

PENDING = {"pending", "deferred"}
AUDIO_SOURCES = {"microphone", "synthetic_audio", "recorded_human"}
MEDICATION_NAME = r"[\w][\w -]{0,79}"
MEDICATION_NAME_COMMAND = re.compile(
    rf"[\[\]\s]*(?:(?P<correction>correction)[, ]+)?(?:the )?(?:medication|medicine)(?P<name_field> name)? "
    rf"(?:was|is) (?P<name>{MEDICATION_NAME})[.!]?[\[\]\s]*", re.I,
)
CLINICAL_CLOCK_FIELDS = ("clinical_time", "time_source", "time_expression", "clinical_day_offset",
                         "relative_minutes", "related_event_id")
ALIASES = {
    "start": {"start a new encounter", "start new encounter", "start encounter", "start patient documentation",
              "begin encounter", "begin patient documentation", "start a patient record", "start patient record",
              "start the patient record", "start a patient's record", "start new patient record",
              "start a fresh patient record", "open a patient record", "open patient record",
              "open a patient's record", "new patient record", "begin documentation",
              "open a fresh patient chart", "open fresh patient chart", "open a new patient chart",
              "open new patient chart", "open a patient chart", "open patient chart", "open a fresh chart",
              "open fresh chart", "open new chart", "open chart", "open the chart", "new encounter", "new patient chart",
              "start a fresh patient chart", "create a new encounter", "create new encounter"},
    "pause": {"pause documentation", "pause encounter", "pause"},
    "resume": {"resume documentation", "resume encounter", "resume"},
    "voice_standby": {"go to standby", "stop listening", "pause listening", "end voice session", "standby mode"},
    "read": {"read back pending entries", "read back pending entry", "readback pending entries",
             "readback pending entry", "read back", "readback", "repeat the last entry", "repeat last entry"},
    "read_medication": {"read back the medication", "readback the medication"},
    "confirm": {"confirm", "confirm that", "confirm it", "confirm that entry", "confirm the entry", "confirm entry",
                "confirm one", "confirm one entry", "confirm this", "confirm this entry",
                "confirmed", "that's correct", "thats correct", "that is correct", "that's right", "thats right",
                "that is right", "yes", "yeah", "approve", "approve that", "looks good", "do confirm"},
    "confirm_last": {"confirm previous", "confirm previous entry", "confirm the previous entry",
                     "confirm last", "confirm last entry", "confirm the last entry",
                     "confirm latest", "confirm latest entry", "confirm the latest entry"},
    "confirm_all": {"confirm all entries", "confirm all", "confirm every entry", "confirm all pending",
                    "confirm all pending entries", "confirm the pending entries", "confirm pending entries",
                    "confirm everything", "approve all", "approve all entries"},
    "reject": {"reject", "reject that", "reject that entry", "reject the entry", "reject entry",
               "cancel entry", "discard", "discard that"},
    "defer": {"skip this clarification", "defer clarification", "skip entry", "skip", "skip that",
              "skip it", "skip this", "skip this entry", "skip the entry", "skip the last entry",
              "skip previous", "skip previous entry", "defer", "defer that", "defer this",
              "defer the entry", "defer the last entry", "leave that pending"},
    "correct": {"correct the last medication entry", "correct last medication entry", "correct that medication",
                "correct the medication", "correct medication", "correct previous medication"},
    "correct_vital": {"correct the last vital sign", "correct that vital sign", "correct the measurement",
                      "change the last reading", "correct the vital", "correct vital"},
    "correct_procedure": {"correct the last procedure", "correct that procedure", "correct the procedure",
                          "correct procedure"},
    "correct_focus": {
        "no correct that", "correct that", "correct the last entry", "correct the entry",
        "correct this entry", "correct that entry", "correct entry", "correct last entry",
        "correct previous entry", "correct the previous entry", "correct latest entry",
        "correct the latest entry", "correct one entry", "correct pending entry",
        "correct the pending entry", "correct my entry",
        "no correct the entry", "no correct this entry", "no correct that entry",
        "actually correct the entry", "wait correct the entry", "please correct the entry",
        "edit the entry", "edit that entry", "edit this entry", "edit the last entry",
        "edit previous entry", "edit the previous entry",
        "fix the entry", "fix that entry", "fix this entry", "fix the last entry",
        "fix previous entry", "fix the previous entry",
        "change the entry", "change that entry", "change this entry", "change the last entry",
        "change last entry", "change previous entry", "change the previous entry", "change that",
        "modify the entry", "modify that entry", "modify the last entry",
        "update the entry", "update that entry", "update the last entry",
    },
    "summary": {"summarize the patient", "summarize patient", "summarise patient", "patient summary", "prepare handover",
                "give me the patient summary", "give me the patient's summary", "give me a patient summary",
                "give me the summary", "give me a summary", "summary", "summarize", "read summary",
                "prepare the handover", "what findings have we confirmed", "what have we confirmed", "confirmed findings"},
    "close": {"close encounter", "close the encounter", "close this encounter", "closed encounter",
              "close and counter", "close counter", "close an encounter",
              "end encounter", "end the encounter", "end this encounter",
              "finish encounter", "finish the encounter", "finish this encounter", "finished encounter",
              "close patient chart", "close the chart", "close the patient chart"},
    "close_confirm": {"confirm close", "confirm closed", "confirmed close",
                      "confirm encounter closure", "confirm close encounter", "close confirm"},
    "cancel_close": {"cancel close", "cancel encounter closure", "keep open"},
    "report": {"generate clinical report", "generate the clinical report", "generate report", "generate the report",
               "generate handover", "generate the handover", "export handover", "export report"},
    "print": {"print clinical report", "print the clinical report", "print report", "print the report",
              "print handover", "print the handover", "print handover report", "print clinical handover",
              "print summary"},
    "connect": {"connect simulator", "connect the simulator", "connect simulated monitor", "start simulated monitor",
                "turn on the simulated monitor", "enable the simulator",
                "check vitals", "check the vitals", "check vital signs", "connect vitals", "connect the vitals",
                "connect vital signs", "connect monitor", "connect the monitor", "start vitals",
                "monitor vitals", "start monitor", "enable monitor", "enable vitals"},
    "disconnect": {"disconnect simulator", "disconnect the simulator", "disconnect simulated monitor", "stop simulated monitor",
                   "turn off the simulated monitor", "disable the simulator",
                   "disconnect vitals", "disconnect the vitals", "disconnect monitor", "disconnect the monitor",
                   "stop vitals", "stop monitor", "disable monitor", "turn off monitor"},
}
SLOT_LABELS = (
    "record patient assessment", "record medication", "record a medication", "record a procedure", "record procedure",
    "record vital signs", "record vitals", "record an observation", "record observation",
    "update the patient's condition", "update patient condition", "note this down",
)
INTENT_BY_FORM = {form: intent for intent, forms in ALIASES.items() for form in forms}
EntryTarget = tuple[str, int]
ReviewTarget = EntryTarget | tuple[str, tuple[EntryTarget, ...]]


@dataclass(frozen=True)
class Reply:
    text: str
    operation: str | None = None
    review_target: ReviewTarget | None = None


@dataclass(frozen=True)
class ManualEdit:
    encounter_id: str
    entry_id: str
    text: str
    clock: str = ""
    medication_name: str = ""


@dataclass(frozen=True)
class ManualPreview:
    edit: ManualEdit
    entry: dict
    lineage: tuple[tuple[str, str], ...]


FILLERS = ("hey secverse ", "hey sec verse ", "secverse ", "sec verse ", "hey jarvis ", "jarvis ",
           "please ", "okay ", "ok ", "yes ", "yeah ", "uh ", "um ")
INLINE_ENTRY_CORRECTION = re.compile(
    r"^(?:(?:actually|no|wait|sorry|please|okay|ok)[,\s]+)*"
    r"(?:correct|fix|change|edit|modify|update)\s+"
    r"(?:(?:the|this|that|last|previous|latest|pending)\s+)*entry"
    r"[,:\s]+(?:to\s+)?(.+)$",
    re.I | re.S,
)

_FRAGMENT_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "did", "do", "for", "from", "fun",
    "got", "had", "has", "have", "he", "her", "here", "his", "i", "if", "in", "inform", "into",
    "is", "it", "its", "just", "me", "met", "my", "no", "not", "now", "of", "oh", "ok", "okay",
    "on", "or", "our", "out", "she", "so", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "to", "uh", "um", "up", "us", "was", "we", "went",
    "were", "what", "when", "where", "which", "who", "will", "with", "would", "you", "your",
})


_LEADING_FILLER_RE = re.compile(
    r"^(?:hey\s+sec\s*verse|sec\s*verse|hey\s+jarvis|jarvis|actually|no|wait|sorry|please|okay|ok|yes|yeah|uh|um)[,\s:;-]+",
    re.I,
)


def _strip_wake_and_fillers(text: str) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    for _ in range(4):
        m = _LEADING_FILLER_RE.match(cleaned)
        if not m:
            break
        cleaned = cleaned[m.end():].strip()
    return cleaned


def _is_clipped_noise_fragment(event: dict) -> bool:
    """Return True for 1-2 word non-clinical microphone noise blips like 'met.' or 'and from.'."""
    if event.get("kind") != "observation" or event.get("extraction_method") != "verbatim observation":
        return False
    if event.get("fields"):
        return False
    raw = str(event.get("text") or "").strip()
    if not raw or any(ch.isdigit() for ch in raw):
        return False
    words = [w.strip(".,!?;:\"'()-").casefold() for w in raw.split() if w.strip(".,!?;:\"'()-")]
    if not words or len(words) > 2:
        return False
    if len(words) == 1 and words[0] in _FRAGMENT_STOPWORDS:
        return True
    return all(w in _FRAGMENT_STOPWORDS for w in words)


def parse_intent(text: str) -> str | None:
    normalized = re.sub(r"[^\w\s']", " ", text.casefold().replace("’", "'"))
    normalized = " ".join(normalized.split())
    if normalized.endswith(" please"):
        normalized = normalized[:-7].strip()
    elif normalized.endswith(" pleas"):
        normalized = normalized[:-6].strip()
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
        if re.fullmatch(r"(?:readback|readvac|read back)\s+(?:the\s+)?(?:pending|pendering)\s+entr(?:y|ies)", candidate):
            return "read"
        if re.fullmatch(r"the previous (?:blood pressure|heart rate|oxygen saturation) reading was incorrect", candidate):
            return "correct_named_vital"
        if re.fullmatch(
            r"(?:(?:no|actually|wait|sorry|please)\s+)*(?:correct|fix|edit|change|modify|update)\s+"
            r"(?:(?:the|that|this|last|previous|latest|pending)\s+)*(?:entry|one)",
            candidate,
        ):
            return "correct_focus"
        if re.fullmatch(
            r"(?:(?:no|actually|wait|sorry|please)\s+)*(?:correct|fix|edit|change)\s+"
            r"(?:(?:the|that|this|last|previous|latest)\s+)*(?:medication|medicine|drug)",
            candidate,
        ):
            return "correct"
        if intent := INTENT_BY_FORM.get(candidate):
            return intent
    return None


def describe(event: dict) -> str:
    status = event["assertion"].replace("_", " ")
    if event["kind"] == "observation" or (event["kind"] == "finding" and event["assertion"] == "negated"):
        return event["text"].rstrip(".") + "."
    fields = event["fields"]
    head = event["label"]
    if event["kind"] == "medication":
        attributes = ", ".join(medication_details(event))
        ident = event.get("medication_identity") or {}
        orig = (ident.get("original") or "").strip()
        if orig and orig.casefold() != head.casefold() and ident.get("method") == "RxNorm brand relationship":
            head = f"{orig} ({head})"
    elif event["kind"] == "vital":
        attributes = " ".join(str(fields[key]) for key in ("value", "unit") if key in fields)
    else:
        attributes = ", ".join(str(fields[key]) for key in ("severity", "change", "site", "laterality", "completion")
                               if key in fields and str(fields[key]).casefold() not in head.casefold())
    detail = f", {attributes}" if attributes else ""
    missing = f" Missing: {', '.join(event['unresolved']).replace('_', ' ')}." if event["unresolved"] else ""
    return f"{head}{detail}. {status.capitalize()}.{missing}"


def medication_details(event: dict, *, compact: bool = False) -> list[str]:
    fields = event["fields"]
    dose = " ".join(str(fields[key]) for key in ("dose", "dose_unit") if key in fields)
    route = fields.get("route", "")
    if compact:
        route = {"intravenous": "IV", "intramuscular": "IM"}.get(
            event.get("normalized_route"), route
        )
        details = [value for value in (dose, route) if value]
    else:
        attributes = " ".join(value for value in (dose, route) if value)
        details = [attributes] if attributes else []
    if "volume" in fields:
        details.append(f"volume {fields['volume']} {fields['volume_unit']}")
    if "concentration" in fields:
        denominator = fields.get("concentration_denominator", "1")
        per_unit = fields["concentration_unit"].replace("/", f" per {denominator} ", 1)
        details.append(f"concentration {fields['concentration']} {per_unit}")
    return details


def completed_interventions(events: list[dict]) -> dict[str, list[dict]]:
    groups = {"medication": [], "procedure": []}
    for event in events:
        if (event["kind"] in groups and event["verification"] == "confirmed"
                and event["assertion"] == "completed" and not event["unresolved"]):
            groups[event["kind"]].append(event)
    return groups


def audio_capture_time(source: dict | None) -> str | None:
    if not source or source.get("source") not in AUDIO_SOURCES:
        return None
    value = source.get("captured_at")
    if not isinstance(value, str):
        return None
    try:
        return value if datetime.fromisoformat(value).utcoffset() is not None else None
    except ValueError:
        return None


def utterance_capture_times(record: dict) -> dict[str, str]:
    return {utterance["id"]: captured_at for utterance in record.get("utterances", ())
            if (captured_at := audio_capture_time(utterance))}


def narration_clinical_time(event: dict, captured_at: str | None = None) -> str | None:
    if event.get("time_source") == "narration":
        return event.get("clinical_time")
    if (event.get("clinical_time") or event.get("time_expression") or event.get("time_source", "unknown") != "unknown"
            or event["assertion"] in {"historical", "planned"}):
        return None
    return captured_at


class Encounters:
    def __init__(self, store: Store, extract: Callable[[str], list[Entity]]):
        self.store = store
        self.extract = extract
        records = store.records()
        self.active_id = next((record["id"] for record in records if record["status"] != "closed"), None)
        self.last_id = self.active_id or (records[0]["id"] if records else None)
        self.spoken_review: tuple[ReviewTarget, str] | None = None
        self.heard_entries: dict[EntryTarget, str] = {}

    def mark_readback_delivered(self, target: ReviewTarget | None, *, delivered_at: str | None = None) -> None:
        self.spoken_review = (target, delivered_at or utc_now()) if target else None
        if self.spoken_review and target[0] != self.active_id and isinstance(target[1], int):
            self.heard_entries[(target[0], target[1])] = self.spoken_review[1]

    def heard_readback(self, target: ReviewTarget, source: dict | None) -> bool:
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

    def start(self, source: dict | None = None) -> Reply:
        if self.active_id:
            if (active := self.active()) and active.get("close_requested"):
                return Reply("An encounter is awaiting closure. Say confirm close to finish it first, or cancel close to keep documenting.")
            return Reply("An encounter is already open. Finish it first by saying finish encounter, then confirm close.")
        identifier = str(uuid4())
        captured_at = audio_capture_time(source)
        self.store.save({
            "id": identifier, "patient": {"id": "EMS-" + identifier[:8].upper(), "synthetic": True},
            "started_at": captured_at or utc_now(), "closed_at": None, "status": "active", "events": [], "utterances": [],
            "focus": None, "correction_target": None, "close_requested": False, "simulator_connected": False,
        }, "encounter_started", {"captured_at": captured_at} if captured_at else {})
        self.active_id = self.last_id = identifier
        self.heard_entries.clear()
        return Reply("New synthetic patient encounter started.")

    def handle(self, text: str, source: dict | None = None) -> Reply:
        text = text.strip()
        if not text or len(text) > 16000:
            return Reply("Please repeat a shorter statement.")
        intent = parse_intent(text)
        if intent is None:
            sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
            if len(sentences) >= 2 and any(
                parse_intent(part) in {"confirm", "confirm_last", "confirm_all", "defer", "reject",
                                       "correct", "correct_focus", "correct_vital", "correct_procedure",
                                       "close", "close_confirm", "cancel_close", "summary", "voice_standby"}
                for part in sentences
            ):
                last_reply = Reply("No documentation was captured.")
                for part in sentences:
                    last_reply = self.handle(part, source)
                return last_reply
        if intent == "start":
            return self.start(source)
        if intent == "voice_standby":
            return Reply("Returning to standby. Say Hey SecVerse when ready.", "voice_standby")
        if intent in {"report", "print"}:
            if self.last_id:
                return Reply("", intent)
            return Reply("There is no encounter available to report.")
        current = self.active()
        if not current:
            return Reply("Say start a new encounter to begin.")
        if intent in {"close", "close_confirm", "cancel_close", "pause", "resume", "connect", "disconnect", "summary"}:
            return self.change_state(current, intent, source)
        if intent in {"read", "read_medication", "confirm", "confirm_last", "confirm_all", "reject", "defer"}:
            if current["close_requested"] and intent in {"confirm", "confirm_last", "confirm_all"}:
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
        if MEDICATION_NAME_COMMAND.fullmatch(text) or re.match(r"^correction\b", text, re.I) or (
                current.get("correction_target") and self.correction_answer(current, text)):
            return self.correct(current, text, source)
        stripped_inline = _strip_wake_and_fillers(text)
        if inline := (INLINE_ENTRY_CORRECTION.match(text) or INLINE_ENTRY_CORRECTION.match(stripped_inline)):
            remainder = inline.group(1).strip()
            target_id = current.get("correction_target") or current.get("focus")
            if not target_id:
                candidates = [e for e in usable(current["events"]) if e.get("kind") != "device"]
                target_id = candidates[-1]["id"] if candidates else None
            return self.correct(current, remainder, source, target_id=target_id)
        return self.record(current, text, source)

    def change_state(self, current: dict, intent: str, source: dict | None = None) -> Reply:
        if intent == "summary":
            events = [event for event in current["events"] if event["verification"] == "confirmed"]
            pending = sum(event["verification"] in PENDING for event in current["events"])
            interventions = completed_interventions(events)
            listed = {item["id"] for group in interventions.values() for item in group}
            recent = [event for event in events if event["id"] not in listed][-3:]
            summary = [describe(item) for item in recent]
            for kind, label in (("medication", "Medications administered"), ("procedure", "Procedures performed")):
                if interventions[kind]:
                    summary.append(label + ". " + " ".join(describe(item) for item in interventions[kind]))
            return Reply(" ".join(summary or ["No confirmed entries yet."]) + f" {pending} entries await verification.")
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
            captured_at = audio_capture_time(source)
            if captured_at and datetime.fromisoformat(captured_at) < datetime.fromisoformat(current["started_at"]):
                captured_at = None
            current.update(status="closed", closed_at=captured_at or utc_now(), close_requested=False,
                           simulator_connected=False)
            self.store.save(current, "encounter_closed", {"captured_at": captured_at} if captured_at else {})
            self.active_id = None
            self.heard_entries.clear()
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
        if intent == "connect":
            return Reply("Vitals monitor connected. Streaming live vitals.", "connect")
        return Reply("Vitals monitor disconnected.", "disconnect")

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
        return self.record_entries(current, text, source, entries)

    def record_entries(self, current: dict, text: str, source: dict | None, entries: list[dict]) -> Reply:
        if source and source.get("source") in AUDIO_SOURCES:
            entries = [entry for entry in entries if not _is_clipped_noise_fragment(entry)]
        if not entries:
            return Reply("No clear clinical detail captured. Please repeat.")
        source_id = self.add_utterance(current, text, source)
        for entry in entries:
            entry.update(id=str(uuid4()), utterance_id=source_id, created_at=utc_now(), verification="pending",
                         version=1, confirmed_at=None)
        link_context(entries, current["events"])
        captured_at = audio_capture_time(source)
        for entry in entries:
            if clinical_time := narration_clinical_time(entry, captured_at):
                entry.update(clinical_time=clinical_time, time_source="narration")
        current["events"].extend(entries)
        all_resolved = all(not item["unresolved"] for item in entries)
        current["focus"] = entries[0]["id"] if len(entries) == 1 else (entries[-1]["id"] if all_resolved else None)
        self.store.save(current, "entries_recorded", {"utterance_id": source_id, "entries": entries})
        if len(entries) == 1:
            entry = entries[0]
            if entry["kind"] == "medication" and entry["unresolved"]:
                return Reply(self.medication_prompt(entry), review_target=self.target(entry))
            return Reply(describe(entry) + " Confirm or not?", "ask_confirm", review_target=self.target(entry))
        if all_resolved:
            return Reply(f"{len(entries)} entries noted. Confirm or say confirm all?",
                         "ask_confirm", review_target=self.target(entries[-1]))
        return Reply(f"{len(entries)} draft entries captured. Say read back pending entries or confirm all.")

    @staticmethod
    def manual_lineage(current: dict, entry_id: str) -> tuple[dict, list[dict]]:
        entries = {}
        roots = {}
        for entry in current["events"]:
            if entry["kind"] == "device":
                continue
            identifier = entry["id"]
            parent = entry.get("replaces_draft") or entry.get("supersedes")
            entries[identifier] = entry
            roots[identifier] = roots.get(parent, identifier)
        selected = entries.get(entry_id)
        if selected is None:
            raise ValueError("Select a clinical entry to edit.")
        family = [entry for identifier, entry in entries.items() if roots[identifier] == roots[entry_id]]
        return selected, family

    def prepare_manual_edit(self, edit: ManualEdit) -> ManualPreview:
        return self._prepare_manual_edit(self.store.get(edit.encounter_id), edit)

    @staticmethod
    def can_correct_medication(entry: dict, *, typed: bool = False) -> bool:
        return entry["kind"] == "medication" or (
            entry["kind"] == "observation" and not entry["fields"].get("category")
            and (typed or bool(MEDICATION_CUES.search(entry["text"]) and medication_fields(entry["text"])))
        )

    @staticmethod
    def apply_medication_name(entry: dict, name: str, source_text: str, *, typed: bool = False) -> None:
        if entry["kind"] != "medication":
            entry.update(kind="medication", assertion=classify(source_text, "medication"),
                         fields=medication_fields(source_text))
        named = identity(name)
        if typed and named["candidate"] is None:
            named["method"] = "manual name correction (no terminology match)"
        entry.update(label=name, medication_identity=named,
                     unresolved=missing_fields("medication", entry["assertion"], entry["fields"]))
        if named["candidate"] is None and not typed:
            entry["unresolved"].append("medication identity")
        if route := entry["fields"].get("route"):
            entry["normalized_route"] = normalize_route(route)
        entry["documentation_quality"] = "ambiguous" if entry["unresolved"] else "structured"

    @staticmethod
    def _prepare_manual_edit(current: dict, edit: ManualEdit) -> ManualPreview:
        selected, family = Encounters.manual_lineage(current, edit.entry_id)
        if selected["verification"] == "deleted":
            raise ValueError("This entry was deleted.")
        text = edit.text.strip()
        clock = edit.clock.strip()
        medication_name = edit.medication_name.strip()
        if not text or len(text) > 1000:
            raise ValueError("Enter a corrected statement of 1 to 1,000 characters.")
        if clock and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
            raise ValueError("Enter the clinical time as HH:MM, such as 14:30.")
        live = usable(family)
        latest = live[-1] if live else family[-1]
        if not medication_name and text == latest["text"].strip() and (not clock or (
                clock == latest.get("clinical_time") and latest.get("time_source") == "stated_clock")):
            raise ValueError("Change the statement or clinical time before reviewing.")
        if text == selected["text"].strip():
            entry = deepcopy(latest if medication_name else selected)
            for key in ("span", "clause_span", "assertion_span"):
                entry[key] = [0, len(text)]
            entry["relationships"] = [link for link in selected.get("relationships", ())
                                      if link["type"] not in {"corrects", "supersedes"}
                                      and (not clock or link["type"] not in {"temporally_follows", "temporally_precedes"})]
        else:
            entries = extract_events(text, [])
            if len(entries) != 1:
                raise ValueError("Enter the complete wording for one clinical entry.")
            entry = entries[0]
        if medication_name:
            if not re.fullmatch(MEDICATION_NAME, medication_name):
                raise ValueError("Enter one medication name using letters, numbers, spaces or hyphens.")
            if not Encounters.can_correct_medication(entry, typed=True):
                raise ValueError("Select an entry that documents a medication before changing its name.")
            Encounters.apply_medication_name(entry, medication_name, entry["text"], typed=True)
            if text == selected["text"].strip():
                entry["text"] = f"Medication name corrected to {medication_name}."
                for key in ("span", "clause_span", "assertion_span"):
                    entry[key] = [0, len(entry["text"])]

        # Keep the documented event time for wording-only edits.
        if clock:
            for key in CLINICAL_CLOCK_FIELDS:
                entry.pop(key, None)
            entry.update(clinical_time=clock, time_source="stated_clock")
        elif text == selected["text"].strip() or entry["time_source"] == "unknown":
            for key in CLINICAL_CLOCK_FIELDS:
                entry.pop(key, None)
                if key in latest:
                    entry[key] = latest[key]
            capture_time = utterance_capture_times(current).get(latest.get("utterance_id"))
            if clinical_time := narration_clinical_time(latest, capture_time):
                entry.update(clinical_time=clinical_time, time_source="narration")
        verified = any(item["verification"] == "confirmed" for item in live)
        entry["verification"] = "confirmed" if verified and not entry["unresolved"] else "pending"
        return ManualPreview(edit, entry, tuple((item["id"], item["verification"]) for item in family))

    def save_manual_edit(self, preview: ManualPreview) -> tuple[dict, str]:
        edit = preview.edit
        current = self.store.get(edit.encounter_id)
        fresh = self._prepare_manual_edit(current, edit)
        if fresh.lineage != preview.lineage:
            raise ValueError("This entry changed. Close the editor and select the latest version.")
        selected, family = self.manual_lineage(current, edit.entry_id)
        live = usable(family)
        latest = live[-1] if live else family[-1]
        confirmed = next((item for item in reversed(live) if item["verification"] == "confirmed"), None)
        replacement = fresh.entry
        timestamp = utc_now()
        verified = replacement["verification"] == "confirmed"
        name_corrected = bool(edit.medication_name.strip())
        superseded = [item for item in live if verified or name_corrected or item["verification"] != "confirmed"]
        for item in superseded:
            item.update(verification="superseded", corrected_at=timestamp)
        source = {"source": "manual_edit"}
        if edit.clock.strip():
            source["clinical_time_override"] = edit.clock.strip()
        if name_corrected:
            source["corrected_medication_name"] = edit.medication_name.strip()
        source_id = self.add_utterance(current, replacement["text"] if name_corrected else edit.text.strip(), source)
        for key in ("supersedes", "replaces_draft"):
            replacement.pop(key, None)
        replacement.update(id=str(uuid4()), version=max(item["version"] for item in family) + 1,
                           created_at=timestamp, confirmed_at=timestamp if verified else None,
                           corrected_at=None, utterance_id=source_id, replaces_draft=latest["id"],
                           extraction_method="manual correction", entities=[])
        relate(replacement, "corrects", selected)
        if confirmed:
            if verified or not name_corrected:
                replacement["supersedes"] = confirmed["id"]
            if verified or name_corrected:
                relate(replacement, "supersedes", confirmed)
        current["events"].append(replacement)
        affected = {item["id"] for item in family}
        if current["status"] != "closed":
            if not verified:
                current["focus"] = replacement["id"]
            elif current.get("focus") in affected:
                current["focus"] = next((item["id"] for item in current["events"]
                                         if item["verification"] == "pending"), None)
            if current.get("correction_target") in affected:
                current["correction_target"] = None
            current.update(close_requested=False)
        if any(item["fields"].get("category") == "demographics" for item in [*family, replacement]):
            self.refresh_demographics(current)
        updated = self.store.save(current, "entry_manually_edited", {
            "original_id": selected["id"], "replacement": replacement,
            "superseded_entry_ids": [item["id"] for item in superseded],
        })
        if updated["id"] == self.active_id:
            self.mark_readback_delivered(None)
        return updated, replacement["id"]

    @staticmethod
    def refresh_demographics(current: dict) -> None:
        current["patient"].pop("name", None)
        for key in ("age", "provisional_identifier"):
            current["patient"].pop(key, None)
            for item in current["events"]:
                if item["verification"] == "confirmed" and item["fields"].get("category") == "demographics":
                    if key in item["fields"]:
                        current["patient"][key] = item["fields"][key]

    def delete_entry(self, encounter_id: str, entry_id: str) -> dict:
        current = self.store.get(encounter_id)
        entry = next((item for item in current["events"] if item["id"] == entry_id and item["kind"] != "device"), None)
        if entry is None:
            raise ValueError("Select a clinical entry to delete.")
        if entry["verification"] == "deleted":
            return current
        previous = entry["verification"]
        entry.update(verification="deleted", deleted_at=utc_now())
        if current["focus"] == entry_id:
            current["focus"] = next((item["id"] for item in current["events"] if item["verification"] == "pending"), None)
        if current["correction_target"] == entry_id:
            current["correction_target"] = None
        if current["status"] != "closed":
            current["close_requested"] = False
        if entry["fields"].get("category") == "demographics":
            self.refresh_demographics(current)
        updated = self.store.save(current, "entry_manually_deleted", {
            "entry_id": entry_id, "version": entry["version"], "previous_verification": previous,
        })
        if encounter_id == self.active_id:
            self.mark_readback_delivered(None)
            self.heard_entries.pop(self.target(entry), None)
        return updated

    def review(self, current: dict, intent: str, source: dict | None = None) -> Reply:
        pending = sorted((event for event in current["events"] if event["verification"] in PENDING),
                         key=lambda event: event["verification"] == "deferred")
        if intent == "confirm_all":
            return self.confirm_all(current, pending, source)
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
        if intent == "confirm_last" or (intent in {"defer", "reject"} and not selected):
            selected = pending[-1]
        if not selected and len(pending) != 1:
            return Reply("Several entries await verification. Say read back pending entries first.")
        selected = selected or pending[0]
        if intent in {"confirm", "confirm_last"} and selected["unresolved"]:
            if selected["kind"] == "medication":
                return Reply(self.medication_prompt(selected).replace("Please state", "Please provide", 1),
                             review_target=self.target(selected))
            return Reply(describe(selected) + " Please provide the missing details, or say skip this clarification.")
        if intent in {"confirm", "reject", "defer"} and not self.heard_readback(self.target(selected), source):
            return Reply("Wait for the entry to be read back. " + describe(selected), review_target=self.target(selected))
        if intent in {"confirm", "confirm_last"}:
            original = next((event for event in current["events"] if event["id"] == selected.get("supersedes")), None)
            if selected.get("supersedes") and (not original or original["verification"] in {"rejected", "superseded"}):
                return Reply("The original entry has already changed. Reject this draft before trying again.")
            self.confirm_entry(current, selected, original, utc_now())
        else:
            selected["verification"] = {"reject": "rejected", "defer": "deferred"}[intent]
        remaining = [event for event in pending if event["id"] != selected["id"] and event["verification"] == "pending"]
        current["focus"] = remaining[0]["id"] if remaining else None
        if current["correction_target"] == selected["id"]:
            current["correction_target"] = None
        self.store.save(current, f"entry_{selected['verification']}", {"entry": selected})
        label = selected["verification"].capitalize()
        if remaining:
            return Reply(f"Entry {label.lower()}. Confirm next entry or say confirm all.",
                         "ask_confirm", review_target=self.target(remaining[0]))
        return Reply(f"Entry {label.lower()}.")

    @staticmethod
    def confirm_entry(current: dict, selected: dict, original: dict | None, timestamp: str) -> None:
        if original and original["verification"] != "deleted":
            original.update(verification="superseded", corrected_at=timestamp)
            relate(selected, "supersedes", original)
        selected.update(verification="confirmed", confirmed_at=timestamp)
        if selected["fields"].get("category") == "demographics":
            for key in ("name", "age", "provisional_identifier"):
                if key in selected["fields"]:
                    current["patient"][key] = selected["fields"][key]

    def confirm_all(self, current: dict, pending: list[dict], source: dict | None) -> Reply:
        if not pending:
            return Reply("No entries await verification.")
        if current["close_requested"] or current["status"] != "active":
            return Reply("Keep the encounter open and resume documentation before confirming entries.")
        active_entries = {event["id"]: event for event in usable(current["events"])}
        prior_entries = {**active_entries, **{event["id"]: event for event in current["events"]
                                            if event["verification"] == "deleted"}}
        replacements = Counter(event["supersedes"] for event in pending if event.get("supersedes"))
        eligible = [
            event for event in pending
            if event["id"] in active_entries and not event["unresolved"] and event["id"] not in replacements
            and (not event.get("supersedes")
                 or event["supersedes"] in prior_entries and replacements[event["supersedes"]] == 1)
        ]
        if not eligible:
            return Reply("No entries are ready to confirm. Review the missing details or corrections in the timeline.")
        timestamp = utc_now()
        for event in eligible:
            self.confirm_entry(current, event, prior_entries.get(event.get("supersedes")), timestamp)
        remaining = [event for event in pending if event["verification"] in PENDING]
        if current["correction_target"] not in {event["id"] for event in remaining}:
            current["correction_target"] = None
        current["focus"] = remaining[0]["id"] if remaining else None
        self.store.save(current, "entries_confirmed", {"entries": eligible})
        self.mark_readback_delivered(None)
        reply = f"Confirmed {len(eligible)} {'entry' if len(eligible) == 1 else 'entries'}."
        if remaining:
            reply += " 1 entry still needs review." if len(remaining) == 1 else f" {len(remaining)} entries still need review."
        return Reply(reply)

    @staticmethod
    def medication_prompt(entry: dict) -> str:
        if "medication identity" in entry["unresolved"]:
            if suggestion := entry.get("medication_identity", {}).get("suggestion"):
                return (f"I heard {entry['label']}. A possible spelling is {suggestion}. "
                        "Say the medication name is, followed by the correct name, or use Edit entry.")
            return f"I heard {entry['label']}. Say the medication name is, followed by the correct name, or use Edit entry."
        if "dose" in entry["unresolved"] or "dose_unit" in entry["unresolved"]:
            return f"{entry['label']}. Please state the dose and unit, or say skip this clarification."
        if "route" in entry["unresolved"]:
            return f"{entry['label']}. Please state the route, or say skip this clarification."
        if "intervention status" in entry["unresolved"]:
            return describe(entry) + " State what happened to the medication, including whether it was given."
        return describe(entry)

    def request_correction(self, current: dict, kind: str | None, name: str | None = None) -> Reply:
        candidates = [event for event in usable(current["events"]) if event.get("kind") != "device"]
        if kind:
            entry = next((event for event in reversed(candidates)
                          if event["kind"] == kind and (name is None or event["label"] == name)), None)
        else:
            focus_id = current.get("focus")
            entry = next((event for event in reversed(candidates) if event["id"] == focus_id), None)
            if entry is None and candidates:
                entry = candidates[-1]
        if not entry:
            return Reply(f"There is no {kind} entry to correct." if kind else "Please identify the entry to correct.")
        current["correction_target"] = entry["id"]
        self.store.save(current, "correction_requested", {"event_id": entry["id"]})
        if entry["kind"] == "vital":
            return Reply(f"Correcting {entry['label']}. Repeat the measurement name, value, and unit.")
        if entry["kind"] == "medication":
            return Reply(f"Correcting {entry['label']}. State the corrected name, dose, or route.")
        return Reply(f"Correcting {entry['label']}. State the corrected detail.")

    @staticmethod
    def correction_answer(current: dict, text: str) -> bool:
        entry = next((item for item in usable(current["events"]) if item["id"] == current["correction_target"]), None)
        if entry is None:
            return False
        if entry["kind"] == "medication":
            if re.match(r"^(?:the )?(?:dose|route|it was|that medication)|^\d", text, re.I) or (
                len(text.split()) <= 7 and medication_fields(text)
                and not re.search(r"\b(?:gave|given|received|administered|pushed)\b", text, re.I)
            ):
                return True
            parsed = extract_events(text, [])
            return len(parsed) == 1 and parsed[0]["kind"] == "medication"
        if entry["kind"] == "vital":
            return any(item["label"] == entry["label"] for item in extract_events(text, []))
        if re.match(rf"^(?:actually|it was|it is|the time|at|(?:the )?(?:{SIDE}) (?:{SITE}))\b", text, re.I):
            return True
        parsed = extract_events(text, [])
        if len(parsed) == 1 and parsed[0]["kind"] == entry["kind"]:
            return True
        return entry["kind"] == "observation" and len(text.split()) <= 20

    def correct(self, current: dict, text: str, source: dict | None, *, target_id: str | None = None) -> Reply:
        candidates = usable(current["events"])
        selected_id = target_id or current.get("correction_target")
        explicit = next((event for event in candidates if event["id"] == selected_id), None)
        corrected_text = re.split(r",?\s+not\b", text, maxsplit=1, flags=re.I)[0]
        named_identity = MEDICATION_NAME_COMMAND.fullmatch(corrected_text.strip())
        correction_name = named_identity["name"].strip() if named_identity else ""
        if correction_name and not identity(correction_name)["candidate"]:
            return Reply("I couldn’t match that medication name. Repeat it or enter it in Edit entry.")
        clock = stated_time(corrected_text)
        laterality = re.search(rf"\b({SIDE}) ({SITE})\b", corrected_text, re.I)
        named = [event for event in candidates if re.search(r"\b" + re.escape(event["label"]) + r"\b", corrected_text, re.I)]
        if correction_name:
            matching = ([explicit] if explicit and self.can_correct_medication(explicit) else
                        [event for event in candidates if self.can_correct_medication(event)])
        elif explicit:
            matching = [explicit] if not named or all(event["id"] == explicit["id"] for event in named) else []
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
            if correction_name:
                return Reply("I can’t tell which medication entry to change. Select it in Clinical timeline and choose Edit entry.")
            source_id = self.add_utterance(current, text, source)
            self.store.save(current, "correction_reference_unresolved", {"utterance_id": source_id})
            if clock["clinical_time"] or laterality:
                return Reply("Please name the entry to correct or specify the previous reading.")
            return Reply("Please name the medication to correct, or say correct the last medication entry.")
        kind = original["kind"]
        fields = {}
        rebuilt_med_entry = None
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
        elif kind == "medication" and not correction_name:
            rebuilt_med = [item for item in extract_events(corrected_text, []) if item["kind"] == "medication"]
            if len(rebuilt_med) == 1 and rebuilt_med[0]["label"].casefold() != original["label"].casefold():
                new_med = rebuilt_med[0]
                fields = dict(new_med["fields"])
                correction_name = new_med["label"]
                rebuilt_med_entry = new_med
            else:
                fields = medication_fields(corrected_text)
                if not fields and not clock["clinical_time"]:
                    return Reply("Say the medication name was, followed by the corrected name, or state the dose and route.")
        elif laterality and kind in {"finding", "procedure"}:
            fields = {"laterality": laterality[1].lower(), "site": laterality[2].lower()}
        elif explicit and kind in {"finding", "procedure"} and original["fields"].get("site"):
            side = re.fullmatch(rf"\s*(?:actually[ ,]+|correction[ ,]+)?(?:it (?:was|is) )?(?:the )?"
                                rf"({SIDE})(?: (?:one|side))?[.!]?\s*", corrected_text, re.I)
            if side:
                fields = {"laterality": side[1].lower(), "site": original["fields"]["site"]}
        if not fields and not clock["clinical_time"] and not correction_name:
            if explicit:
                cleaned_body = re.sub(r"^(?:actually|no|it was|it is)[,:\s]+", "", corrected_text, flags=re.I).strip()
                if cleaned_body:
                    rebuilt = extract_events(cleaned_body, self.extract(cleaned_body))
                    if len(rebuilt) == 1:
                        new_entry = rebuilt[0]
                        fields = None
                        source_id = self.add_utterance(current, text, source)
                        correction = deepcopy(original)
                        original_capture = utterance_capture_times(current).get(original.get("utterance_id"))
                        if original_time := narration_clinical_time(original, original_capture):
                            correction.update(clinical_time=original_time, time_source="narration")
                        supersedes = (original["supersedes"] if original.get("supersedes")
                                      and original["verification"] in PENDING else original["id"])
                        if supersedes != original["id"]:
                            original["verification"] = "superseded"
                        for opt_key in ("medication_identity", "normalized_route", "assertion_detail"):
                            if opt_key in new_entry:
                                correction[opt_key] = new_entry[opt_key]
                            else:
                                correction.pop(opt_key, None)
                        correction.update(
                            id=str(uuid4()), utterance_id=source_id, created_at=utc_now(),
                            verification="pending", confirmed_at=None,
                            extraction_method="spoken correction", supersedes=supersedes,
                            replaces_draft=original["id"], version=original["version"] + 1,
                            kind=new_entry["kind"], label=new_entry["label"], assertion=new_entry["assertion"],
                            fields=new_entry["fields"], text=text, span=[0, len(text)],
                            clause_span=[0, len(text)], assertion_span=[0, len(text)],
                            entities=new_entry["entities"], unresolved=new_entry["unresolved"],
                            documentation_quality=new_entry["documentation_quality"], corrected_at=None,
                        )
                        if new_entry.get("clinical_time"):
                            correction["clinical_time"] = new_entry["clinical_time"]
                            correction["time_source"] = new_entry["time_source"]
                        correction["relationships"] = []
                        relate(correction, "corrects", original)
                        current["events"].append(correction)
                        current.update(focus=correction["id"], correction_target=None)
                        self.store.save(current, "correction_recorded",
                                        {"replacement": correction, "original_id": original["id"]})
                        return Reply("Correction captured. " + describe(correction) + " Say confirm or reject the entry.",
                                     review_target=self.target(correction))
            return Reply("Please state the corrected site or time.")
        source_id = self.add_utterance(current, text, source)
        correction = deepcopy(original)
        original_capture = utterance_capture_times(current).get(original.get("utterance_id"))
        if original_time := narration_clinical_time(original, original_capture):
            correction.update(clinical_time=original_time, time_source="narration")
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
        if rebuilt_med_entry is not None:
            correction["fields"] = dict(rebuilt_med_entry["fields"])
        else:
            correction["fields"].update(fields)
        if "route" in fields:
            correction["normalized_route"] = normalize_route(fields["route"])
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
                                        and not (correction_name and field == "medication identity"))
        if rebuilt_med_entry is not None:
            correction["label"] = rebuilt_med_entry["label"]
            correction["medication_identity"] = dict(rebuilt_med_entry["medication_identity"])
        elif correction_name:
            # Reclassification of a verbatim note uses the original statement for dose and route.
            self.apply_medication_name(correction, correction_name, original["text"])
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
        pending = sorted((event for event in current["events"] if event["verification"] in PENDING),
                         key=lambda event: event["verification"] == "deferred")
        if event_id and any(item["id"] == event_id and item["verification"] in PENDING for item in current["events"]):
            current["focus"] = event_id
        elif pending and not any(item["id"] == current.get("focus") for item in pending):
            if intent in {"confirm", "confirm_last", "defer", "reject"}:
                current["focus"] = pending[-1]["id"]
            elif intent in {"read", "read_medication"}:
                current["focus"] = pending[0]["id"]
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
