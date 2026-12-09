import re

SPOKEN_UNITS = {
    "mg": "milligrams", "mcg": "micrograms", "g": "grams", "ml": "millilitres", "iu": "international units",
    "mmhg": "millimeters of mercury", "bpm": "beats per minute", "mg/dl": "milligrams per decilitre",
    "mmol/l": "millimoles per litre", "%": "percent",
}
DIGITS = "zero one two three four five six seven eight nine".split()
QUANTITY = re.compile(r"(?<![\w:.])(?P<value>\d+(?:\.\d+|/\d+)?)\s*(?P<unit>"
                      + "|".join(re.escape(unit) for unit in sorted(SPOKEN_UNITS, key=len, reverse=True))
                      + r")(?![\w/])", re.I)


def speech_form(text: str) -> str:
    def expand(match):
        value = match["value"]
        if "." in value:
            whole, decimals = value.split(".")
            value = whole + " point " + " ".join(DIGITS[int(digit)] for digit in decimals)
        elif "/" in value:
            value = value.replace("/", " over ")
        return f"{value} {SPOKEN_UNITS[match['unit'].casefold()]}"

    return QUANTITY.sub(expand, text)
