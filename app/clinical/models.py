"""Typed transcript spans consumed by the deterministic clinical parser."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Entity:
    kind: str
    label: str
    text: str
    start: int
    end: int
    model: str
    version: str
    score: float | None = None
