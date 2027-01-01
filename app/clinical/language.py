from __future__ import annotations

import re
from datetime import datetime, timedelta

SMALL = dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
                 "fifteen sixteen seventeen eighteen nineteen".split(), range(20)))
TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
NUMBER_WORD = "(?:" + "|".join((*SMALL, *TENS, "hundred", "thousand", "oh")) + ")"
CARDINAL = rf"{NUMBER_WORD}(?:[ -]+(?:and[ -]+)?{NUMBER_WORD})*"
DECIMAL = rf"(?:\d+(?:\.\d+)?|\.\d+|{CARDINAL}(?:[ -]+point(?:[ -]+(?:{NUMBER_WORD}|\d))+)?|point(?:[ -]+(?:{NUMBER_WORD}|\d))+)"
NUMBER = rf"{DECIMAL}(?![\w]|\.\d)"
TIME = re.compile(
    r"\bat\s+(?:(?P<hour>[01]?\d|2[0-3])[:.](?P<minute>[0-5]\d)|"
    r"(?P<hour_sp>[01]?\d|2[0-3])\s+(?P<minute_sp>[0-5]\d)(?!\s*(?:mg|mcg|ml|g|bpm|%))|"
    r"(?P<compact>[01]\d|2[0-3])(?P<tail>[0-5]\d))(?:\s*(?P<meridiem>[ap]\.?m)\b)?(?!\d|\.\d)\b",
    re.I,
)
WORD_CLOCK = re.compile(rf"\bat\s+({NUMBER_WORD}(?:[ -]+{NUMBER_WORD}){{1,4}})\b", re.I)
RELATIVE = re.compile(rf"\b(?P<minutes>{NUMBER})\s+minutes?\s+(?P<direction>later|earlier|after|before)"
                      r"(?:\s+(?P<anchor>the (?:previous|last) (?:intervention|reading|event)|pickup|arrival))?\b", re.I)
JOURNEY = re.compile(r"\b(?:before|after|at|during) (?:pickup|arrival|transport|handover)\b", re.I)


def number(text: str, *, compact: bool = False) -> str | None:
    value = text.strip().casefold()
    if re.fullmatch(r"\d{1,6}(?:\.\d{1,8})?|\.\d{1,8}", value):
        return "0" + value if value.startswith(".") else value
    if value.startswith("point "):
        value = "zero " + value
    whole, _, decimal = value.partition(" point ")
    tokens = re.findall(r"[a-z]+|\d+", whole.replace("oh", "zero"))
    fraction = re.findall(r"[a-z]+|\d+", decimal)
    if fraction and any(token not in SMALL or SMALL[token] > 9 for token in fraction if not token.isdigit()):
        return None

    def under_hundred(words):
        if len(words) == 1:
            return (SMALL | TENS).get(words[0])
        if len(words) == 2 and words[0] in TENS and 1 <= SMALL.get(words[1], 0) <= 9:
            return TENS[words[0]] + SMALL[words[1]]
        return None

    def integer(words):
        if words.count("thousand") == 1:
            index = words.index("thousand")
            leading = under_hundred(words[:index])
            trailing = words[index + 1:]
            if trailing[:1] == ["and"]:
                trailing = trailing[1:]
            remainder = integer(trailing) if trailing and "thousand" not in trailing else 0
            return leading * 1000 + remainder if leading and remainder is not None else None
        if len(words) >= 2 and words[1] == "hundred" and 1 <= SMALL.get(words[0], 0) <= 9:
            tail = words[2:]
            if tail[:1] == ["and"]:
                tail = tail[1:]
            rest = under_hundred(tail) if tail else 0
            return SMALL[words[0]] * 100 + rest if rest is not None else None
        parsed = under_hundred(words)
        if parsed is None and compact and len(words) >= 2 and SMALL.get(words[0], 20) < 10:
            rest = under_hundred(words[1:])
            if rest is not None:
                return SMALL[words[0]] * 100 + rest
        return parsed

    parsed = integer(tokens)
    if parsed is None or (decimal and not fraction):
        return None
    if fraction:
        return f"{parsed}." + "".join(token if token.isdigit() else str(SMALL[token]) for token in fraction)
    return str(parsed)


def stated_time(text: str, reference: dict | None = None) -> dict:
    match = TIME.search(text)
    if match:
        hour = int(match["hour"] or match["hour_sp"] or match["compact"])
        minute = int(match["minute"] or match["minute_sp"] or match["tail"])
        meridiem = match["meridiem"]
        if not meridiem or 1 <= hour <= 12:
            if meridiem:
                hour = hour % 12 + (12 if meridiem[0].casefold() == "p" else 0)
            return {"clinical_time": f"{hour:02}:{minute:02}", "time_source": "stated_clock"}
    spoken = WORD_CLOCK.search(text)
    if spoken:
        words = re.split(r"[ -]+", spoken[1])
        times = set()
        for cut in range(1, len(words)):
            left, right = words[:cut], words[cut:]
            hours = number(" ".join(left[1:]) if left[0].casefold() == "oh" and len(left) > 1 else " ".join(left))
            minutes = number(" ".join(right[1:]) if right[0].casefold() == "oh" and len(right) > 1 else " ".join(right))
            if hours is not None and minutes is not None and 0 <= int(hours) < 24 and 0 <= int(minutes) < 60:
                times.add(f"{int(hours):02}:{int(minutes):02}")
        if len(times) == 1:
            return {"clinical_time": times.pop(), "time_source": "stated_clock"}
    relative = RELATIVE.search(text)
    if relative:
        minutes = number(relative["minutes"])
        if (minutes and minutes.isdigit() and int(minutes) <= 1440 and reference
                and relative["anchor"] not in {"pickup", "arrival"}
                and reference.get("time_source") in {"stated_clock", "relative_to_stated_clock"}
                and reference.get("clinical_time") and reference.get("id")):
            delta = int(minutes) * (-1 if relative["direction"].lower() in {"before", "earlier"} else 1)
            anchor = datetime.strptime(reference["clinical_time"], "%H:%M")
            clock = anchor + timedelta(minutes=delta)
            day_offset = reference.get("clinical_day_offset", 0) + (clock.date() - anchor.date()).days
            result = {"clinical_time": clock.strftime("%H:%M"), "time_source": "relative_to_stated_clock",
                      "related_event_id": reference["id"], "relative_minutes": delta}
            if day_offset:
                result["clinical_day_offset"] = day_offset
            return result
        return {"clinical_time": None, "time_source": "relative_unresolved", "time_expression": relative[0]}
    journey = JOURNEY.search(text)
    if journey:
        return {"clinical_time": None, "time_source": "journey_relative", "time_expression": journey[0]}
    return {"clinical_time": None, "time_source": "unknown"}



def normalize_ems_transcript(text: str) -> str:
    """Normalize high-frequency EMS ASR phonetic slips before clinical/command parsing."""
    import re

    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned

    rules: tuple[tuple[re.Pattern[str], str], ...] = (
        # Observed EMS + Indian-accent equipment / catheter / command ASR slips
        (re.compile(r"\btrunk\s+kits\b|\btourney\s+kits\b|\btorney\s+kits\b|\btony\s+kits\b", re.IGNORECASE), "tourniquets"),
        (re.compile(r"\btrunk\s+kit\b|\bturn\s+kit\b|\btorn\s+kit\b|\btourney\s+kit\b|\btorney\s+kit\b|\btony\s+kit\b", re.IGNORECASE), "tourniquet"),
        (re.compile(r"\bturn\s+kits\b", re.IGNORECASE), "tourniquets"),
        (re.compile(r"\bI\.?\s*O\.?\s+lanes?\b|\beye\s*oh\s+l(?:ane|ine)\b", re.IGNORECASE), "I.O. line"),
        (re.compile(r"\bI\.?\s*V\.?\s+lanes?\b|\beye\s*v\s+l(?:ane|ine)\b|\bi\s+we\s+l(?:ane|ine)\b", re.IGNORECASE), "I.V. line"),
        (re.compile(r"\b(?:espio\s*2|aspio\s*2|s\.?\s*p\.?\s*o\.?\s*(?:2|two)|sp\s+oh?\s*2)\b", re.IGNORECASE), "SpO2"),
        (re.compile(r"\b(?:G\.?\s*R\.?\s*B\.?\s*S\.?|jee\s*r\.?\s*b\.?\s*s)\b", re.IGNORECASE), "GRBS"),
        (re.compile(r"\b(?:van\s*flon|wen\s*flon|ven\s*flon|vent\s*flon)\b", re.IGNORECASE), "Venflon"),
        (re.compile(r"\b(?:see\s+collar|sea\s+collar)\b", re.IGNORECASE), "c-collar"),
        (re.compile(r"\bpendering\b", re.IGNORECASE), "pending"),
        (re.compile(r"\bperacet[ae]mol\b|\bparacet[ae]mal\b", re.IGNORECASE), "paracetamol"),
        (re.compile(r"\b(given|administered|taken|took)\s+only\b(?=[,.;!?\s]*$|\s+(?:and|then|but)\b)", re.IGNORECASE), r"\1 orally"),
        (re.compile(r"\bnalox\s*zone\b|\bna\s+lock\s+zone\b", re.IGNORECASE), "naloxone"),
        (re.compile(r"\bam\s+bu\s+bag\b|\bambou\s+bag\b", re.IGNORECASE), "ambu bag"),
        (re.compile(r"\bDolo\s+650\b(?!\s*mg)", re.IGNORECASE), "Dolo 650 mg"),
        (re.compile(r"\bPan\s+40\b(?!\s*mg)", re.IGNORECASE), "pantoprazole 40 mg"),
        # Whisper splits "102"/"104" in Indian vitals ("1 or 2", "one not two", "one naught two", "one o two")
        (
            re.compile(
                r"\b((?:heart\s+rate|pulse(?:\s+rate)?|hr|spo2|oxygen\s+saturation|temp(?:erature)?|bp|blood\s+pressure|grbs|rbs|blood\s+sugar)"
                r"(?:\s+(?:is|was|at|of|to))?\s+)(?:one|1)\s+(?:or|not|naught|nought|zero|oh|o)\s+"
                r"(?P<digit>[0-9]|zero|oh|o|one|two|three|four|five|six|seven|eight|nine)\b",
                re.IGNORECASE,
            ),
            lambda m: m.group(1)
            + "10"
            + {
                "zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3",
                "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
            }.get(m.group("digit").casefold(), m.group("digit")),
        ),
        # Bare leading 24-hour military clock "1210, A splint..." -> "At 12:10, A splint..."
        (
            re.compile(r"^([01]\d|2[0-3])([0-5]\d)\s*[,;:\-]\s+"),
            r"At \1:\2, ",
        ),
    )

    updated = cleaned
    for pattern, replacement in rules:
        updated = pattern.sub(replacement, updated)
    return re.sub(r"\s{2,}", " ", updated).strip()
