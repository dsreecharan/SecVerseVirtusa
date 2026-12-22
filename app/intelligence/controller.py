from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field

from app.clinical.context import usable
from app.clinical.events import extract_events, points
from app.clinical.models import Entity
from app.encounters import ALIASES, AUDIO_SOURCES, MEDICATION_NAME_COMMAND, Encounters, Reply, describe
from app.intelligence.provider import Generation, IntelligenceProvider, MODEL_ID
from app.intelligence.schema import Action, Plan, QueryAction, RecordAction, ReferenceAction, SimpleAction, parse_plan

REVIEW = {"confirm", "confirm_all", "reject", "defer", "close_confirm"}
BATCH_APPROVALS = {"confirm all entries", "confirm all pending entries", "confirm all"}
AFFIRM = re.compile(
    r"(?:yes(?:,? (?:please )?(?:that(?:'?s| is) correct|confirm(?: (?:it|that entry|the entry))?))?"
    r"|confirm(?: (?:it|that|that entry|this entry|the entry|entry))?|(?:that(?:'?s| is) )?correct|that'?s right)", re.I,
)
CLOSE_REQUEST = re.compile(r"(?:please )?(?:finish|inish|close|end) (?:(?:the|this) )?(?:current )?encounter"
                           r"(?:,? (?:now|please))?")
CLOSE_APPROVAL = re.compile(
    r"(?:(?:yes|okay) )?(?:please )?confirm (?:close(?: (?:the |this )?encounter)?|encounter closure)|"
    r"(?:(?:yes|okay) (?:please |go ahead and )?|go ahead and )close (?:(?:the|this) )?encounter"
)
NEGATIVE_COMMAND = re.compile(r"\b(?:don't|didn't|do not|did not|never|should we|might|maybe|if|was told|was asked|"
                              r"(?:caller|patient|responder) (?:said|asked)|(?:say|says|said) to)\b", re.I)
START_INTENT = re.compile(r"\b(?:open|start|begin|create|fresh|new (?:patient|case|chart|record|encounter)|"
                          r"picked up|just arrived|we are with|documenting a new)\b", re.I)
HANDOVER_INTENT = re.compile(r"\b(?:handover|report|get (?:everything|it|the (?:handver|handover|report)) ready|"
                             r"prepare (?:the )?(?:notes|record))\b", re.I)
CORRECT_INTENT = re.compile(r"\b(?:actually|correct\w*|instead|meant|it was|the (?:dose|route|time)|"
                            r"right one|left one)\b", re.I)
ADMIN_ONLY = re.compile(
    r"\b(?:verify that|confirm that|confirm all|leave .*pending|read back|"
    r"(?:start|open|begin|create|want)\b.*\b(?:record|documentation|encounter|chart|case)|"
    r"new (?:patient chart|case|encounter|record)|close the encounter|the (?:right|left) one|"
    r"get the (?:handver|handover|report) ready|i(?:'m| am) busy)\b", re.I,
)
ENTITY_LABELS = {"finding": "CLINICAL_FINDING", "procedure": "PROCEDURE_NAME", "medication": "DRUG_NAME"}
MEASUREMENTS = {"blood_pressure": "Blood Pressure", "heart_rate": "Heart Rate", "oxygen_saturation": "Spo2",
                "respiration": "Respiratory Rate", "temperature": "Temperature", "glucose": "Blood Glucose",
                "pain_score": "Pain Score"}
KINDS = {"findings": "finding", "medication": "medication", "procedures": "procedure", "vitals": "vital"}
VOICE_COMMANDS = {
    form: op
    for intent, op in (
        ("start", "start"), ("pause", "pause"), ("resume", "resume"),
        ("read", "read"), ("reject", "reject"), ("defer", "defer"),
        ("connect", "sim_on"), ("disconnect", "sim_off"), ("report", "handover"),
    )
    for form in ALIASES[intent]
}
VOICE_COMMANDS.update({
    "open a fresh patient chart": "start",
    "open a fresh patient record": "start",
    "start the patient record": "start",
    "give me a patient summary": "summary",
    "summarize the patient": "summary",
    "prepare the handover": "handover",
    "prepare the handver": "handover",
})
DICTATION = re.compile(r"^(?:please\s+)?(?:document|record)\s+that\s+(.{1,190})$", re.I)


def normalized_command(text: str) -> str:
    spoken = " ".join(text.casefold().replace("’", "'").strip(" []\t\r\n").rstrip(".!").split())
    return re.sub(r"^(yes|okay)[,.]+\s*", r"\1 ", spoken)


def closure_command(text: str) -> str | None:
    spoken = normalized_command(text)
    if CLOSE_REQUEST.fullmatch(spoken):
        return "close"
    if CLOSE_APPROVAL.fullmatch(spoken):
        return "close_confirm"
    if spoken in {"cancel close", "cancel encounter closure"}:
        return "cancel_close"
    return None


def explicit_audio_action(text: str) -> Action | None:
    spoken = normalized_command(text).removeprefix("please ").removesuffix(" please")
    if spoken.rstrip("?") == "what findings have we confirmed":
        return QueryAction(op="query", topic="findings")
    # MedASR has emitted this duplicated syllable in actual confirmation replays.
    recognized = re.sub(r"^cononfirm\b", "confirm", spoken)
    if recognized in BATCH_APPROVALS:
        return SimpleAction(op="confirm_all")
    command = closure_command(recognized) or VOICE_COMMANDS.get(recognized)
    if command:
        return SimpleAction(op=command)
    if AFFIRM.fullmatch(spoken) or spoken in {"confirmed", "cononfirm", "cononfirm that entry", "cononfirm the entry"}:
        return SimpleAction(op="confirm")
    if (medication := MEDICATION_NAME_COMMAND.fullmatch(text)) and (
        medication["correction"] or medication["name_field"]
    ):
        return ReferenceAction(op="correct")
    if not spoken.endswith("?") and (dictation := DICTATION.fullmatch(text)):
        return RecordAction(op="record", quote=dictation[1])
    return None


@dataclass(frozen=True)
class Outcome:
    reply: Reply
    proposed: tuple[str, ...] = ()
    handled: tuple[str, ...] = ()
    generation: Generation | None = field(default=None, repr=False)
    valid: bool = True


class Controller:
    def __init__(self, workflow: Encounters, provider: IntelligenceProvider):
        self.workflow = workflow
        self.provider = provider
        self.recent = deque(maxlen=2)
        self.last_scope: str | None = None

    def context(self, text: str) -> tuple[str, list[dict]]:
        encounter = self.workflow.active()
        identifier = encounter["id"] if encounter else None
        if identifier != self.last_scope:
            self.recent.clear()
            self.last_scope = identifier
        entries = []
        record_views = []
        if encounter:
            words = set(re.findall(r"[a-z]{4,}", text.casefold()))
            focus = {encounter.get("focus"), encounter.get("correction_target")}
            candidates = list(reversed(usable(encounter["events"])))
            entries = sorted(candidates, key=lambda e: (
                e["id"] not in focus, not (words & set(re.findall(r"[a-z]{4,}", e["label"].casefold())))
            ))[:8]
            record_views = [{"ref": index, "kind": e["kind"], "label": e["label"][:70],
                             "state": e["verification"], "focused": e["id"] in focus}
                            for index, e in enumerate(entries, 1)]
        prompt = {"active": bool(encounter), "state": encounter["status"] if encounter else "idle",
                  "closure_pending": bool(encounter and encounter["close_requested"]), "entries": record_views,
                  "recent": list(self.recent), "utterance": text}
        return json.dumps(prompt, ensure_ascii=False, separators=(",", ":")), entries

    def route(self, text: str, source: dict | None = None, *, progress=lambda _: None) -> Outcome:
        text = text.strip()
        if not text or len(text) > 620:
            return Outcome(Reply("Please repeat a shorter statement."), valid=False)
        command = closure_command(text)
        is_audio = (source or {}).get("source") in AUDIO_SOURCES
        action = SimpleAction(op=command) if command else explicit_audio_action(text) if is_audio else None
        if action:
            entries = []
            generated = None
            plan = Plan(v=1, a=[action])
            interpretation = {"method": "explicit closure command" if command else "explicit voice command", "schema": 1}
        else:
            prompt, entries = self.context(text)
            progress("Understanding · microphone buffering")
            try:
                generated = self.provider.propose(prompt)
            except (RuntimeError, OSError):
                return Outcome(Reply("Local interpretation is unavailable. Check diagnostics before continuing."), valid=False)
            try:
                plan = parse_plan(generated.text)
                self.validate(plan, text, entries)
            except ValueError:
                return Outcome(self.clarification(self.workflow.active()), generation=generated, valid=False)
            interpretation = {"model": MODEL_ID, "backend": generated.backend, "schema": 1}
        progress("Executing validated actions")
        evidence = {**(source or {}), "interpretation": interpretation}
        outcomes = self.execute(plan, text, entries, evidence)
        active_id = self.workflow.active_id
        if active_id != self.last_scope:
            self.recent.clear()
            self.last_scope = active_id
        if active_id:
            self.recent.append({"turn": text[:145], "actions": list(outcomes.handled),
                                "reply": outcomes.reply.text[:125]})
        return Outcome(outcomes.reply, outcomes.proposed, outcomes.handled, generated, outcomes.valid)

    @staticmethod
    def clarification(current: dict | None) -> Reply:
        if not current:
            return Reply("Say Start a new encounter to begin.")
        if current["close_requested"]:
            return Reply("Say Confirm close or Cancel close.")
        if current["status"] == "paused":
            return Reply("Say Resume documentation to continue.")
        if current.get("focus"):
            return Reply("Say Read back pending entries to hear the draft again.")
        return Reply("I couldn’t identify the action. Say Document that, followed by one observation.")

    @staticmethod
    def validate(plan: Plan, text: str, entries: list[dict]) -> None:
        ops = [a.op for a in plan.a]
        if ((set(ops) & REVIEW or "close" in ops or "cancel_close" in ops or "pause" in ops) and len(ops) != 1
                or len(set(ops) - {"record"}) != len([op for op in ops if op != "record"])):
            raise ValueError("Conflicting or repeated operations.")
        if "sim_on" in ops and "sim_off" in ops or "start" in ops and ops[0] != "start":
            raise ValueError("Conflicting operation order.")
        if "handover" in ops and ops[-1] != "handover":
            raise ValueError("Complete capture before requesting a handover.")
        spoken = text.casefold().replace("’", "'").strip(" .!?")
        for action in plan.a:
            target = getattr(action, "target", None)
            if target is not None and target > len(entries):
                raise ValueError("Record reference is unavailable.")
            if isinstance(action, RecordAction) and action.quote.casefold() not in text.casefold():
                raise ValueError("A clinical evidence quote is absent from the utterance.")
            if action.op in REVIEW | {"close", "start", "sim_on", "sim_off", "pause", "resume", "correct", "handover"} and NEGATIVE_COMMAND.search(spoken):
                raise ValueError("The utterance does not authorize this action.")
            if action.op == "start" and not START_INTENT.search(spoken):
                raise ValueError("The utterance does not express a new encounter.")
            if action.op == "handover" and not HANDOVER_INTENT.search(spoken):
                raise ValueError("The utterance does not express a handover request.")
            if action.op == "correct" and not CORRECT_INTENT.search(spoken):
                raise ValueError("The utterance does not express a correction.")
            if action.op == "confirm" and (text.endswith("?") or not AFFIRM.fullmatch(spoken)):
                raise ValueError("Entry confirmation requires direct approval.")
            if action.op == "confirm_all" and normalized_command(text) not in BATCH_APPROVALS:
                raise ValueError("Batch confirmation requires a direct request to confirm all entries.")
            if action.op == "close_confirm" and not CLOSE_APPROVAL.fullmatch(normalized_command(text)):
                raise ValueError("Closure requires a separate spoken approval.")
            if action.op == "reject" and not re.search(r"\b(?:reject|discard|wrong|incorrect|remove)\b", spoken):
                raise ValueError("Rejection requires an explicit request.")
            if action.op == "defer" and not re.search(r"\b(?:later|skip|defer|pending|wait|once|come back)\b", spoken):
                raise ValueError("Deferral requires an explicit request.")
            if action.op == "close" and (text.endswith("?") or not re.search(
                    r"\b(?:done|finish(?:ed)?|close|end|complete)\b", spoken)):
                raise ValueError("Speak an explicit closure request.")
            if action.op in {"sim_on", "sim_off"} and not re.search(r"\b(?:simulator|simulated|synthetic|simulation)\b", spoken):
                raise ValueError("Explicitly identify the synthetic monitor.")

    @staticmethod
    def grounded_entries(text: str, actions: list[RecordAction]) -> list[dict]:
        spans = []
        entities = []
        for action in actions:
            found = list(re.finditer(re.escape(action.quote), text, re.I))
            if len(found) != 1:
                raise ValueError("The evidence quote is ambiguous.")
            marker = found[0]
            spans.append(marker.span())
            if action.kind in ENTITY_LABELS and len(marker[0]) <= 66:
                entities.append(Entity(action.kind, ENTITY_LABELS[action.kind], marker[0], marker.start(), marker.end(),
                                       MODEL_ID, "action schema 1"))
        drafts = []
        for entry in extract_events(text, entities):
            left, right = entry["clause_span"]
            if text[right:right + 1] == "?":
                continue
            if entry["documentation_quality"] == "verbatim" and ADMIN_ONLY.search(text[left:right]):
                continue
            if any(a < right and b > left for a, b in spans):
                drafts.append(entry)
        return drafts

    def execute(self, plan: Plan, text: str, entries: list[dict], source: dict) -> Outcome:
        operations = tuple(action.op for action in plan.a)
        if "start" in operations and self.workflow.active_id:
            return Outcome(Reply("A patient record is already open. Finish it before starting another."),
                           operations, valid=False)
        actions = plan.a
        if "correct" in operations and len(actions) > 1:
            if set(operations) != {"correct", "record"} or len(points(text)) != 1:
                return Outcome(Reply("Please state the correction separately."), operations, valid=False)
            # A correction and its repeated quote refer to the same source clause.
            # Recording the quote again would replace the verification focus.
            actions = [action for action in actions if action.op == "correct"]
        record_actions = [action for action in actions if isinstance(action, RecordAction)]
        try:
            drafts = self.grounded_entries(text, record_actions) if record_actions else []
        except ValueError:
            return Outcome(Reply("Please state the observation again."), operations, valid=False)
        if record_actions and not drafts and set(operations) == {"record"}:
            return Outcome(Reply("Please state the observation again."), operations, valid=False)
        replies = []
        handled = []
        for action in actions:
            if action.op == "record" and ("record" in handled or not drafts):
                continue
            current = self.workflow.active()
            reference = getattr(action, "target", None)
            target = entries[reference - 1]["id"] if reference is not None else None
            reply = self.apply(action, text, current, source, target, drafts)
            replies.append(reply)
            handled.append(action.op)
        latest = replies[-1]
        result = Reply(" ".join(item.text for item in replies if item.text), latest.operation, latest.review_target)
        return Outcome(result, operations, tuple(handled))

    def apply(self, action: Action, text: str, current: dict | None, source: dict,
              target: str | None, drafts: list[dict]) -> Reply:
        op = action.op
        if op == "ask":
            return self.clarification(current)
        if op == "greet":
            return Reply("I’m listening. How can I help with the patient record?")
        if op == "start":
            return self.workflow.start(source)
        if not current:
            return Reply("There’s no open patient record. Ask me to start one when you’re ready.")
        if current["close_requested"] and op not in {"close_confirm", "cancel_close", "close", "summary", "query"}:
            return Reply("The encounter is awaiting closure. Confirm closure or ask to keep it open.")
        if current["status"] == "paused" and op in {"record", "correct", "confirm", "confirm_all", "reject", "defer"}:
            return Reply("Documentation is paused. Ask me to resume when you’re ready.")
        if op in {"read", "confirm", "confirm_all", "reject", "defer"}:
            if target:
                item = next((event for event in usable(current["events"]) if event["id"] == target), None)
                if not item or item["verification"] not in {"pending", "deferred"}:
                    return Reply("That entry is unavailable for review.")
                current["focus"] = target
            return self.workflow.review(current, op, source)
        if op == "record":
            return self.workflow.record_entries(current, text, source, drafts)
        if op == "correct":
            focused = current.get("correction_target") or current.get("focus")
            if target and target != focused:
                selected = next((e for e in usable(current["events"]) if e["id"] == target), None)
                if not selected or selected["label"].casefold() not in text.casefold():
                    return Reply("Which entry should I correct? Please name it or ask for its readback.")
            return self.workflow.correct(current, text, source, target_id=target or focused)
        if op == "query":
            topic = action.topic
            confirmed = [e for e in usable(current["events"]) if e["verification"] == "confirmed"]
            if target:
                confirmed = [e for e in confirmed if e["id"] == target]
            if topic in MEASUREMENTS:
                confirmed = [e for e in confirmed if e["label"] == MEASUREMENTS[topic]]
            elif topic in KINDS:
                confirmed = [e for e in confirmed if e["kind"] == KINDS[topic]]
            elif topic == "patient":
                patient = current["patient"]
                details = [f"Patient {patient['id']}."]
                if patient.get("name"):
                    details.append(f"Documented name {patient['name']}.")
                if patient.get("age"):
                    details.append(f"Documented age {patient['age']} years.")
                history = [e for e in confirmed if e["fields"].get("category") in {"history", "allergies", "incident"}]
                details.extend(describe(e) for e in history[-2:])
                return Reply(" ".join(details))
            if not confirmed:
                return Reply("No confirmed entries match that question.")
            selected = confirmed[0] if re.search(r"\b(?:first|initial|earliest)\b", text, re.I) else confirmed[-1]
            return Reply(describe(selected))
        if op == "handover":
            return Reply("I’ll prepare the handover.", "report")
        if op in {"sim_on", "sim_off"}:
            return self.workflow.change_state(current, "connect" if op == "sim_on" else "disconnect", source)
        return self.workflow.change_state(current, op, source)
