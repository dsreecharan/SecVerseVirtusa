from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["observation", "finding", "medication", "procedure", "vital"]
Topic = Literal[
    "patient", "findings", "medication", "procedures", "vitals", "blood_pressure",
    "heart_rate", "oxygen_saturation", "respiration", "temperature", "glucose", "pain_score",
]


class ActionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SimpleAction(ActionModel):
    op: Literal["start", "resume", "confirm", "confirm_all", "defer", "reject", "summary", "handover", "sim_on",
                "sim_off", "close", "close_confirm", "cancel_close", "pause", "ask", "greet"]


class RecordAction(ActionModel):
    op: Literal["record"]
    quote: str = Field(min_length=1, max_length=190)
    kind: Kind | None = None


class ReferenceAction(ActionModel):
    op: Literal["correct", "read"]
    target: int | None = Field(default=None, ge=1, le=8)


class QueryAction(ActionModel):
    op: Literal["query"]
    target: int | None = Field(default=None, ge=1, le=8)
    topic: Topic | None = None


Action = Annotated[SimpleAction | RecordAction | ReferenceAction | QueryAction, Field(discriminator="op")]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1]
    a: list[Action] = Field(min_length=1, max_length=4)


def parse_plan(raw: str) -> Plan:
    if len(raw) > 8192:
        raise ValueError("The local action proposal exceeded its size limit.")
    text = raw.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.I | re.S)
    text = fence[1] if fence else text

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("An action proposal contains duplicate fields.")
            result[key] = value
        return result

    value = json.loads(text, object_pairs_hook=unique_keys)
    return Plan.model_validate(value)
