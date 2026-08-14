"""Permissive parsing for raw leaderboard segment identifiers."""

from __future__ import annotations

from dataclasses import dataclass


_SENTINELS = {"NO DIVISION", "NONE"}


@dataclass(frozen=True)
class SegmentParts:
    segment_id: str | None
    category: str | None
    number: int | None


def parse_segment(segment_id: str | None, lte_name: str) -> SegmentParts:
    if segment_id is None or not segment_id.strip():
        return SegmentParts(None, None, None)
    if segment_id.strip().upper() in _SENTINELS:
        return SegmentParts(None, None, None)

    raw = segment_id
    prefix, separator, suffix = raw.rpartition(":")
    number: int | None = None
    if separator:
        try:
            candidate = int(suffix)
        except ValueError:
            pass
        else:
            if candidate >= 0:
                number = candidate

    category: str | None = None
    if separator and prefix.startswith(lte_name):
        parsed_category = prefix[len(lte_name) :]
        category = parsed_category or None
    return SegmentParts(raw, category, number)
