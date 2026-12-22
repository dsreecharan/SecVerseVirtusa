from __future__ import annotations

import re

from app.clinical.language import RELATIVE, stated_time

PAIN_CHANGE = re.compile(r"\b(?:the |that )?pain (?:is |has |was )?(?:getting |got |become )?"
                         r"(worse|better|worsened|improved)\b", re.I)
ASSOCIATION = re.compile(r"\b(?:reports?|reported|suspects?|suspected)\b.*"
                         r"\b(?:related to|associated with|a reaction to)\b", re.I)
CHANGE = re.compile(r"\b(?:now|reassessment|on reassessment|worse|better|worsened|improved|easier)\b", re.I)


def usable(events: list[dict]) -> list[dict]:
    return [event for event in events if event["kind"] != "device"
            and event["verification"] not in {"rejected", "superseded", "deleted"}]


def relate(event: dict, kind: str, target: dict) -> None:
    event.setdefault("relationships", []).append({"type": kind, "event_id": target["id"]})


def previous_group(prior: list[dict]) -> list[dict]:
    if not prior:
        return []
    last = prior[-1]
    return [item for item in prior if item.get("utterance_id") == last.get("utterance_id")
            and item.get("clause_span") == last.get("clause_span")]


def link_context(entries: list[dict], history: list[dict]) -> None:
    prior = usable(history)
    finished_groups = []
    group = []
    for entry in entries:
        if group and entry["clause_span"] != group[-1]["clause_span"]:
            finished_groups.extend(group)
            group = []
        candidates = prior + finished_groups
        expression = RELATIVE.search(entry["text"])
        if expression:
            anchor_text = (expression["anchor"] or "").casefold()
            if "intervention" in anchor_text or "reading" in anchor_text:
                kinds = {"medication", "procedure"} if "intervention" in anchor_text else {"vital"}
                eligible = [item for item in candidates if item["kind"] in kinds
                            and item["assertion"] in {"completed", "reported"}]
            else:
                eligible = candidates
            group_anchors = previous_group(eligible)
            anchor = group_anchors[0] if len(group_anchors) == 1 else None
            entry.update(stated_time(entry["text"], anchor))
            if anchor and entry.get("related_event_id") == anchor["id"]:
                relate(entry, "temporally_follows" if entry["relative_minutes"] >= 0 else "temporally_precedes", anchor)
        pain = PAIN_CHANGE.search(entry["text"])
        generic_pain = entry["kind"] == "finding" and entry["label"].casefold() == "pain" and not entry["fields"].get("site")
        if pain and (entry["kind"] == "observation" or generic_pain) and entry["assertion"] == "reported":
            possible = {item["label"].casefold(): item for item in candidates if item["kind"] == "finding"
                        and item["label"].casefold().endswith("pain") and item["assertion"] == "reported"}
            if len(possible) == 1:
                anchor = next(iter(possible.values()))
                entry.update(kind="finding", label=anchor["label"], documentation_quality="structured",
                             extraction_method="explicit symptom reassessment")
                entry["fields"] = {key: anchor["fields"][key] for key in ("site", "laterality")
                                   if key in anchor["fields"]}
                entry["fields"]["change"] = pain[1].lower()
                relate(entry, "reassesses", anchor)
            else:
                entry.update(kind="observation", label=entry["text"], fields={})
                entry["unresolved"].append("referenced finding")
                entry["documentation_quality"] = "ambiguous"
        elif entry["kind"] == "finding" and CHANGE.search(entry["text"]):
            same = next((item for item in reversed(candidates)
                         if item["kind"] == "finding" and item["label"].casefold() == entry["label"].casefold()), None)
            if same:
                if pain:
                    entry["fields"]["change"] = pain[1].lower()
                relate(entry, "reassesses", same)
        if entry["kind"] == "vital" and entry["assertion"] == "reported" and entry["fields"].get("value"):
            previous = next((item for item in reversed(candidates) if item["kind"] == "vital"
                             and item["label"] == entry["label"] and item["assertion"] == "reported"
                             and item["fields"].get("value")), None)
            if previous:
                relate(entry, "updates", previous)
        if ASSOCIATION.search(entry["text"]):
            matched = [item for item in candidates if item["kind"] in {"medication", "procedure"}
                       and re.search(r"\b" + re.escape(item["label"]) + r"\b", entry["text"], re.I)]
            if len(matched) == 1:
                relate(entry, "reportedly_associated_with", matched[0])
        group.append(entry)
