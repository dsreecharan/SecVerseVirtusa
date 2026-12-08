from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from app.clinical.events import extract_events, medication_fields, missing_fields
from app.clinical.models import Entity
from app.storage import Store, utc_now

PENDING = {"pending", "deferred"}
ALIASES = {
    "start": {"start a new encounter", "start new encounter", "start encounter", "start patient documentation",
              "begin encounter", "begin patient documentation"},
    "pause": {"pause documentation", "pause encounter"},
    "resume": {"resume documentation", "resume encounter"},
    "read": {"read back pending entries", "read back pending entry", "readback pending entries",
             "readback pending entry", "repeat the last entry", "repeat last entry"},
    "confirm": {"confirm", "confirm that entry", "confirm the entry", "confirm entry"},
    "reject": {"reject", "reject that entry", "reject the entry", "reject entry"},
    "defer": {"skip this clarification", "defer clarification", "skip entry"},
    "correct": {"correct the last medication entry", "correct last medication entry", "correct that medication"},
    "correct_vital": {"correct the last vital sign", "correct that vital sign", "correct the measurement"},
    "summary": {"summarize the patient", "summarize patient", "summarise patient", "patient summary", "prepare handover"},
    "close": {"close encounter", "close the encounter", "end encounter", "finish encounter"},
    "close_confirm": {"confirm close", "confirm encounter closure", "confirm close encounter"},
    "cancel_close": {"cancel close", "cancel encounter closure"},
    "report": {"generate clinical report", "generate the clinical report", "generate report", "export handover"},
    "print": {"print clinical report", "print the clinical report", "print report"},
    "connect": {"connect simulator", "connect the simulator", "connect simulated monitor", "start simulated monitor"},
    "disconnect": {"disconnect simulator", "disconnect the simulator", "disconnect simulated monitor", "stop simulated monitor"},
}
SLOT_LABELS = (
    "record patient assessment", "record medication", "record a medication", "record a procedure", "record procedure",
    "record vital signs", "record vitals", "record an observation", "record observation",
    "update the patient's condition", "update patient condition",
)


@dataclass(frozen=True)
class Reply:
    text: str
    operation: str | None = None


def describe(event: dict) -> str:
    status = event["assertion"].replace("_", " ")
    if event["kind"] == "observation":
        return event["text"].rstrip(".") + "."
    fields = event["fields"]
    if event["kind"] == "medication":
        attributes = " ".join(str(fields[key]) for key in ("dose", "dose_unit", "route") if key in fields)
    elif event["kind"] == "vital":
        attributes = " ".join(str(fields[key]) for key in ("value", "unit") if key in fields)
    else:
        attributes = ", ".join(str(value) for value in fields.values())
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
        command = re.sub(r"[^\w\s']", "", text.casefold()).strip()
        command = " ".join(command.removeprefix("please ").removesuffix(" please").split())
        intent = next((name for name, forms in ALIASES.items() if command in forms), None)
        if not intent and re.fullmatch(r"read\w{1,6} pending entr(?:y|ies)", command):
            intent = "read"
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
            return self.change_state(current, intent)
        if intent in {"read", "confirm", "reject", "defer"}:
            return self.review(current, intent)
        if intent in {"correct", "correct_vital"}:
            return self.request_correction(current, "vital" if intent == "correct_vital" else "medication")
        if current["close_requested"]:
            return Reply("Say confirm close, or cancel close to continue documenting.")
        if current["status"] == "paused":
            return Reply("Documentation is paused. Say resume documentation to continue.")
        if command in SLOT_LABELS:
            return Reply("Go ahead with the details.")
        if re.match(r"^correction\b", command) or current["correction_target"]:
            return self.correct(current, text, source)
        return self.record(current, text, source)

    def change_state(self, current: dict, intent: str) -> Reply:
        if intent == "summary":
            events = [event for event in current["events"] if event["verification"] == "confirmed"]
            pending = sum(event["verification"] in PENDING for event in current["events"])
            summary = " ".join(describe(item) for item in events[-3:]) or "No confirmed entries yet."
            return Reply(f"{summary} {pending} entries await verification.")
        if intent == "close":
            current["close_requested"] = True
            self.store.save(current, "close_requested", {})
            pending = sum(event["verification"] in PENDING for event in current["events"])
            return Reply(f"{pending} entries remain unverified. Say confirm close to finish, or cancel close to continue.")
        if intent == "close_confirm":
            if not current["close_requested"]:
                return Reply("Say close encounter first.")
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
        if focus and re.match(r"^(?:the )?(?:dose|route)\b", text, re.I):
            current["correction_target"] = focus["id"]
            return self.correct(current, text, source)
        previous = next((event for event in reversed(current["events"])
                         if event["kind"] != "device" and event["verification"] not in {"rejected", "superseded"}), None)
        entries = extract_events(text, self.extract(text), previous)
        if not entries:
            return Reply("No documentation was captured. Please repeat.")
        source_id = self.add_utterance(current, text, source)
        for entry in entries:
            entry.update(id=str(uuid4()), utterance_id=source_id, created_at=utc_now(), verification="pending",
                         version=1, confirmed_at=None)
        current["events"].extend(entries)
        current["focus"] = entries[0]["id"] if len(entries) == 1 else None
        self.store.save(current, "entries_recorded", {"utterance_id": source_id, "entries": entries})
        if len(entries) == 1:
            return Reply(describe(entries[0]) + " Say confirm or correct the entry.")
        return Reply(f"{len(entries)} draft entries captured. Say read back pending entries to review them.")

    def review(self, current: dict, intent: str) -> Reply:
        pending = [event for event in current["events"] if event["verification"] in PENDING]
        if not pending:
            return Reply("No entries await verification.")
        selected = next((event for event in pending if event["id"] == current["focus"]), None)
        if intent == "read":
            selected = selected or pending[0]
            current["focus"] = selected["id"]
            self.store.save(current, "entry_read_back", {"event_id": selected["id"]})
            return Reply(describe(selected) + " Say confirm, reject, or skip this clarification.")
        if not selected and len(pending) != 1:
            return Reply("Several entries await verification. Say read back pending entries first.")
        selected = selected or pending[0]
        if intent == "confirm" and selected["unresolved"]:
            return Reply(describe(selected) + " Please provide the missing details, or say skip this clarification.")
        if intent == "confirm" and selected.get("supersedes"):
            original = next(event for event in current["events"] if event["id"] == selected["supersedes"])
            if original["verification"] in {"rejected", "superseded"}:
                return Reply("The original entry has already changed. Reject this draft before trying again.")
            original["verification"] = "superseded"
            original["corrected_at"] = utc_now()
        selected["verification"] = {"confirm": "confirmed", "reject": "rejected", "defer": "deferred"}[intent]
        if intent == "confirm":
            selected["confirmed_at"] = utc_now()
        remaining = [event for event in pending if event["verification"] in PENDING]
        current["focus"] = remaining[0]["id"] if remaining else None
        if current["correction_target"] == selected["id"]:
            current["correction_target"] = None
        self.store.save(current, f"entry_{selected['verification']}", {"entry": selected})
        label = selected["verification"].capitalize()
        return Reply(f"Entry {label.lower()}. {describe(remaining[0])}" if remaining else f"Entry {label.lower()}.")

    def request_correction(self, current: dict, kind: str) -> Reply:
        entry = next((event for event in reversed(current["events"]) if event["kind"] == kind and
                      event["verification"] not in {"rejected", "superseded"}), None)
        if not entry:
            return Reply(f"There is no {kind} entry to correct.")
        current["correction_target"] = entry["id"]
        self.store.save(current, "correction_requested", {"event_id": entry["id"]})
        if kind == "vital":
            return Reply(f"Correcting {entry['label']}. Repeat the measurement name, value, and unit.")
        return Reply(f"Correcting {entry['label']}. State the corrected dose and route as applicable.")

    def correct(self, current: dict, text: str, source: dict | None) -> Reply:
        medications = [event for event in current["events"] if event["kind"] == "medication" and
                       event["verification"] not in {"rejected", "superseded"}]
        explicit = next((event for event in current["events"] if event["id"] == current["correction_target"]
                         and event["verification"] not in {"rejected", "superseded"}), None)
        named = [event for event in medications if re.search(r"\b" + re.escape(event["label"]) + r"\b", text, re.I)]
        original = explicit or (named[0] if len(named) == 1 else medications[0] if len(medications) == 1 else None)
        if not original:
            return Reply("Please name the medication to correct, or say correct the last medication entry.")
        corrected_text = re.split(r",?\s+not\b", text, maxsplit=1, flags=re.I)[0]
        kind = original["kind"]
        if kind == "vital":
            matches = [event for event in extract_events(corrected_text, []) if
                       event["kind"] == "vital" and event["label"] == original["label"]
                       and event["assertion"] == "reported" and not event["unresolved"]]
            if len(matches) != 1:
                return Reply("Please repeat the same measurement name with one value and its unit.")
            fields = matches[0]["fields"]
        else:
            fields = medication_fields(corrected_text)
            if not fields:
                return Reply("Please repeat the corrected numeric dose and unit, or state the route.")
        source_id = self.add_utterance(current, text, source)
        correction = deepcopy(original)
        # A correction to an unconfirmed replacement supersedes its underlying original after approval.
        supersedes = original["supersedes"] if original.get("supersedes") and original["verification"] in PENDING else original["id"]
        if supersedes != original["id"]:
            original["verification"] = "superseded"
        correction.update(
            id=str(uuid4()), utterance_id=source_id, created_at=utc_now(), verification="pending", confirmed_at=None,
            extraction_method="spoken correction", supersedes=supersedes, replaces_draft=original["id"],
            version=original["version"] + 1, text=text, span=[0, len(text)], clause_span=[0, len(text)], entities=[],
        )
        correction["fields"].update(fields)
        correction["unresolved"] = missing_fields(kind, correction["assertion"], correction["fields"])
        current["events"].append(correction)
        current.update(focus=correction["id"], correction_target=None)
        self.store.save(current, "correction_recorded", {"replacement": correction, "original_id": original["id"]})
        return Reply("Correction captured. " + describe(correction) + " Say confirm or reject the entry.")

    def add_measurements(self, rows: list[dict]) -> None:
        current = self.active()
        if not current or current["status"] != "active" or not current["simulator_connected"]:
            return
        current["events"].extend(rows)
        self.store.save(current, "simulated_measurements", {"entries": rows})
