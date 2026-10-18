"""Locate a complete quote without confusing normalized and original offsets."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QuoteLocation:
    start: int
    end: int
    match: str
    unique: bool


def locate_quotes(content: str, span: str) -> list[QuoteLocation]:
    """All whitespace-equivalent occurrences, each with original positions."""
    wanted = "".join((span or "").split())
    if not wanted:
        return []
    content = content or ""
    positions = [i for i, char in enumerate(content) if not char.isspace()]
    normalized = "".join(content[i] for i in positions)
    ranges = []
    at = normalized.find(wanted)
    while at >= 0:
        ranges.append((positions[at], positions[at + len(wanted) - 1] + 1))
        at = normalized.find(wanted, at + 1)
    return [QuoteLocation(start, end, "exact" if content[start:end] == span
                          else "whitespace_normalized", len(ranges) == 1)
            for start, end in ranges]


def locate_quote(content: str, span: str) -> QuoteLocation | None:
    """Whitespace is ignored for matching, never for returned source positions.

    Uniqueness includes differently wrapped copies of the same quote. Callers
    displaying a location may show the first; callers inferring context must
    reject an ambiguous location.
    """
    locations = locate_quotes(content, span)
    if not locations:
        return None
    exact = (content or "").find(span)
    if exact >= 0:
        return QuoteLocation(exact, exact + len(span), "exact", locations[0].unique)
    return locations[0]
