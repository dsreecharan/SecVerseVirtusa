from __future__ import annotations

import json
import re
import string
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from app.clinical.language import DECIMAL, number

# Brand links verified through NLM RxNorm ingredient relationships. Regional generic
# spelling is preserved in the chart and normalized separately for reference.
BRANDS = {
    "narcan": "naloxone", "tylenol": "acetaminophen", "ventolin": "albuterol",
    "epipen": "epinephrine", "nitrostat": "nitroglycerin", "xylocaine": "lidocaine",
    "dolo": "acetaminophen", "crocin": "acetaminophen", "calpol": "acetaminophen",
    "combiflam": "ibuprofen", "meftal": "mefenamic acid", "brufen": "ibuprofen",
    "ecosprin": "aspirin", "clopitab": "clopidogrel", "emeset": "ondansetron",
    "lasix": "furosemide", "pantocid": "pantoprazole", "pantop": "pantoprazole",
    "omez": "omeprazole", "asthalin": "albuterol", "sorbitrate": "isosorbide dinitrate",
    "rantac": "ranitidine", "avil": "pheniramine", "cetriz": "cetirizine",
    "deriphyllin": "theophylline", "perinorm": "metoclopramide", "domstal": "domperidone",
    "decadron": "dexamethasone", "efcorlin": "hydrocortisone", "monocef": "ceftriaxone",
    "taxim": "cefotaxime", "augmentin": "amoxicillin", "amoxyclav": "amoxicillin",
    "amoxil": "amoxicillin", "azithral": "azithromycin", "zifi": "cefixime",
    "ciplox": "ciprofloxacin", "metrogyl": "metronidazole", "voveran": "diclofenac",
    "dynapar": "diclofenac", "tramazac": "tramadol", "levipil": "levetiracetam",
    "eptoin": "phenytoin", "cordarone": "amiodarone", "adenocor": "adenosine",
    "texakind": "tranexamic acid", "pause": "tranexamic acid", "glycomet": "metformin",
    "mixtard": "insulin", "stamlo": "amlodipine", "telma": "telmisartan",
    "stemetil": "prochlorperazine", "montair": "montelukast",
    "metamizole": "metamizole", "novalgin": "metamizole", "analgin": "metamizole",
}
GENERIC_ALIASES = {
    "paracetamol": "acetaminophen", "salbutamol": "albuterol",
    "adrenaline": "epinephrine", "adrenalin": "epinephrine",
    "noradrenaline": "norepinephrine", "lignocaine": "lidocaine",
    "frusemide": "furosemide", "atropin": "atropine", "cetrizine": "cetirizine",
    "glyceryl trinitrate": "nitroglycerin", "gtn": "nitroglycerin",
    "tranexamic": "tranexamic acid", "txa": "tranexamic acid",
    "pralidoxime": "pralidoxime", "pam": "pralidoxime",
    "pethidine": "meperidine", "glibenclamide": "glyburide", "dipyrone": "metamizole",
    "asv": "antivenom", "anti snake venom": "antivenom",
    "tetanus toxoid": "tetanus toxoid", "ors": "oral rehydration salts",
}
_ENGLISH_NON_DRUGS = frozenset({
    "alli", "baza", "ella", "gain", "muse", "need", "pain", "read", "rest", "rid",
    "safe", "save", "site", "test", "time", "today", "well", "your",
})
CONTEXTUAL_TERMS = {"water", "air", "oxygen", "glucose", "sodium", "potassium", "calcium", "magnesium",
                    "iron", "saline", "alcohol", "blood", "sugar", "buffer", "salt", "ice", "heparin lock"}
TOKEN = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
ROUTES = {
    "oral": r"orally|by (?:the )?mouth|oral|p\.?o\.?",
    "intravenous": r"intravenous(?:ly)?|i\.?v\.?\s+(?:push(?:ed)?|bolus|drip|infusion)|iv\s+bolus|pushed\s+i\.?v\.?|"
                   r"(?:via|through|in) (?:the )?(?:i\.?v\.?(?:\s+cannula|\s+line|\s+drip)?|venflon|saline|drip)|i\.?v\.?",
    "intraosseous": r"intraosseous(?:ly)?|i\.?o\.?\s+push(?:ed)?|pushed\s+i\.?o\.?|(?:via|through) (?:the )?i\.?o\.?(?: line)?|i\.?o\.?",
    "intramuscular": r"intramuscular(?:ly)?|i\.?m\.?(?:\s+injection)?",
    "subcutaneous": r"subcutaneous(?:ly)?|subcut|s\.?c\.?|sub[ -]?q",
    "intranasal": r"intranasal(?:ly)?|via (?:the )?nose|nasally",
    "sublingual": r"sublingual(?:ly)?|under (?:the )?tongue",
    "inhalation": r"by inhalation|by nebuli[sz](?:er|ation)|via (?:an? )?(?:inhaler|nebuli[sz]er)|inhaled|nebuli[sz]ation",
    "topical": r"topical(?:ly)?|on (?:the )?skin",
    "rectal": r"rectal(?:ly)?",
}
ROUTE = re.compile(r"(?<!\w)(?:" + "|".join(f"(?P<{key}>{rule})" for key, rule in ROUTES.items()) + r")\b",
                   re.I)
FRACTIONS = {"half": 2, "halves": 2, "third": 3, "thirds": 3, "quarter": 4, "quarters": 4,
             "fourth": 4, "fourths": 4, "fifth": 5, "fifths": 5}
FRACTION_WORD = rf"(?:a|one|two|three|four|five|six|seven|eight|nine)[ -]+(?:{'|'.join(FRACTIONS)})"
QUANTITY = rf"(?:\d{{1,4}}\s*/\s*\d{{1,4}}|{FRACTION_WORD}|half|{DECIMAL})"
UNIT = r"milligrams?|micrograms?|grams?|millilit(?:er|re)s?|international units?|units?|mcg|[µμ]g|mg|mL|IU|g"
UNITS = {**dict.fromkeys(("milligram", "milligrams", "mg"), "mg"),
         **dict.fromkeys(("microgram", "micrograms", "mcg", "µg", "μg"), "mcg"),
         **dict.fromkeys(("gram", "grams", "g"), "g"),
         **dict.fromkeys(("milliliter", "milliliters", "millilitre", "millilitres", "ml"), "mL"),
         **dict.fromkeys(("iu", "international unit", "international units"), "IU"),
         "unit": "unit", "units": "unit"}
DOSE = re.compile(rf"(?:(?<![\w.])|(?<=[a-z])(?=\.\d))(?P<value>{QUANTITY})\s*[-–]?\s*(?P<unit>{UNIT})\b", re.I)
CONCENTRATION = re.compile(
    rf"{DOSE.pattern}\s*(?:/|per\b|slash\b)\s*(?:(?P<denominator>{DECIMAL})\s*)?"
    r"(?P<volume>mL|millilit(?:er|re)s?)\b", re.I,
)
DOSE_ALTERNATIVE = re.compile(rf"(?<![\w.]){QUANTITY}\s*(?:or\b|to\b|[-–](?=\s*\d))\s*{QUANTITY}", re.I)


@lru_cache(maxsize=1)
def global_drug_catalog() -> tuple[frozenset[str], frozenset[str], dict[str, str], dict[str, tuple[str, ...]]]:
    """Load global generic drugs, brand names, international INN/BAN synonyms, and reference dosage profiles."""
    path = Path(__file__).resolve().parents[2] / "config" / "global-medications.json"
    if not path.is_file():
        return frozenset(), frozenset(), {}, {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    generics = frozenset(
        g for g in payload.get("generics", ())
        if isinstance(g, str) and len(g) >= 4 and g not in _ENGLISH_NON_DRUGS and g not in CONTEXTUAL_TERMS
    )
    brands = frozenset(
        b for b in payload.get("brands", ())
        if isinstance(b, str) and len(b) >= 4 and b not in _ENGLISH_NON_DRUGS and b not in CONTEXTUAL_TERMS
    )
    synonyms = {
        k: v for k, v in (payload.get("synonyms") or {}).items()
        if isinstance(k, str) and isinstance(v, str) and len(k) >= 4 and k not in _ENGLISH_NON_DRUGS
    }
    dosages = {
        k: tuple(v) for k, v in (payload.get("dosage_examples") or {}).items()
        if isinstance(k, str) and isinstance(v, list)
    }
    return generics, brands, synonyms, dosages


@lru_cache(maxsize=1)
def ingredient_names() -> frozenset[str]:
    path = Path(__file__).resolve().parents[2] / "config" / "rxnorm-ingredients.txt"
    names = path.read_text(encoding="utf-8").splitlines()
    base = {line for line in names if line and not line.startswith("#")}
    generics, brands, synonyms, _ = global_drug_catalog()
    return frozenset(
        base
        | generics
        | brands
        | synonyms.keys()
        | BRANDS.keys()
        | GENERIC_ALIASES.keys()
        | set(BRANDS.values())
        | set(GENERIC_ALIASES.values())
        | set(synonyms.values())
    )


def common_dosages(name: str) -> tuple[str, ...]:
    """Return reference real-world dosage/strength profiles from NLM RxNav/RxTerms."""
    key = name.casefold().strip()
    _, _, synonyms, dosages = global_drug_catalog()
    canonical = BRANDS.get(key, GENERIC_ALIASES.get(key, synonyms.get(key, key)))
    return dosages.get(canonical) or dosages.get(key) or ()


def identity(name: str) -> dict:
    key = name.casefold()
    _, brands, synonyms, _ = global_drug_catalog()
    concept = BRANDS.get(key, GENERIC_ALIASES.get(key, synonyms.get(key, key)))
    method = (
        "RxNorm brand relationship" if (key in BRANDS or (key in brands and key not in GENERIC_ALIASES))
        else "RxNorm generic spelling" if (key in GENERIC_ALIASES or key in synonyms)
        else "RxNorm ingredient" if key in ingredient_names()
        else "unresolved model span"
    )
    return {"original": name, "candidate": concept if method != "unresolved model span" else None,
            "method": method}


def spelling_suggestion(name: str) -> str | None:
    """Return a unique one-edit spelling for review, without accepting the match."""
    word = name.casefold()
    if not re.fullmatch(r"[a-z]{6,30}", word) or word in ingredient_names():
        return None
    splits = [(word[:index], word[index:]) for index in range(len(word) + 1)]
    edits = {left + right[1:] for left, right in splits if right}
    edits.update(left + right[1] + right[0] + right[2:] for left, right in splits if len(right) >= 2)
    edits.update(left + letter + right for left, right in splits for letter in string.ascii_lowercase)
    edits.update(left + letter + right[1:] for left, right in splits if right for letter in string.ascii_lowercase)
    matches = (edits & ingredient_names()) - CONTEXTUAL_TERMS
    return next(iter(matches)) if len(matches) == 1 else None


def terminology_spans(text: str):
    tokens = list(TOKEN.finditer(text))
    names = ingredient_names()
    start = 0
    while start < len(tokens):
        for end in range(min(start + 5, len(tokens)), start, -1):
            a, b = tokens[start].start(), tokens[end - 1].end()
            term = text[a:b].casefold()
            if term in names and term not in CONTEXTUAL_TERMS:
                if a and text[a - 1].isalnum():
                    continue
                if b < len(text) and text[b].isalnum():
                    continue
                yield a, b, term
                start = end
                break
        else:
            start += 1


def quantity(text: str) -> str | None:
    text = text.casefold().strip()
    fraction = None
    if re.fullmatch(r"\d{1,4}\s*/\s*\d{1,4}", text):
        numerator, denominator = (int(value) for value in text.split("/"))
        if denominator:
            fraction = Fraction(numerator, denominator)
    elif text == "half":
        fraction = Fraction(1, 2)
    elif re.fullmatch(FRACTION_WORD, text):
        head, tail = re.split(r"[ -]+", text)
        fraction = Fraction(1 if head == "a" else int(number(head)), FRACTIONS[tail])
    else:
        return number(text)
    if fraction is None:
        return None
    remaining = fraction.denominator
    for divisor in (2, 5):
        while remaining % divisor == 0:
            remaining //= divisor
    if remaining == 1:
        return format(Decimal(fraction.numerator) / Decimal(fraction.denominator), "f")
    return str(fraction)


def medication_fields(text: str) -> dict:
    concentrations = list(CONCENTRATION.finditer(text))
    doses = [match for match in DOSE.finditer(text)
             if not any(ratio.start() <= match.start() < ratio.end() for ratio in concentrations)
             and not re.match(r"\s*(?:/|per\b|slash\b)", text[match.end():], re.I)
             and not re.search(r"(?:\b(?:negative|minus)\s+|(?<!\w)[-−–]\s*)$", text[:match.start()], re.I)]
    fields = {}
    if len(concentrations) == 1 and not DOSE_ALTERNATIVE.search(text):
        match = concentrations[0]
        denominator = quantity(match["denominator"]) if match["denominator"] else "1"
        value = quantity(match["value"])
        if value is not None and denominator not in {None, "0", "0.0"}:
            fields.update(concentration=value, concentration_unit=f"{UNITS[match['unit'].casefold()]}/mL")
            if denominator != "1":
                fields["concentration_denominator"] = denominator
    weights = [match for match in doses if UNITS[match["unit"].casefold()] != "mL"]
    volumes = [match for match in doses if UNITS[match["unit"].casefold()] == "mL"]
    if not DOSE_ALTERNATIVE.search(text):
        if len(weights) == 1 and (value := quantity(weights[0]["value"])) is not None:
            fields.update(dose=value, dose_unit=UNITS[weights[0]["unit"].casefold()])
        if len(volumes) == 1 and (value := quantity(volumes[0]["value"])) is not None:
            fields.update(volume=value, volume_unit="mL")
    routes = list(ROUTE.finditer(text))
    if len(routes) == 1:
        fields["route"] = routes[0][0]
    return fields


def normalize_route(route: str) -> str | None:
    match = ROUTE.fullmatch(route)
    return match.lastgroup if match else None
