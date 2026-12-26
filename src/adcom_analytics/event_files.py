"""The files behind one event's page.

The player table has one row per saved result, stored column by column to compress
well. The browser calculates most statistics from it. The details file has what needs
more than the table holds: when players joined, and the shortboard groups.
"""

from __future__ import annotations

import array
import hashlib
import json
import re
import sqlite3
import statistics
import struct
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from adcom_analytics.archive import Event
from adcom_analytics.rules import SHORTBOARD_GROUPS


# Raise this when the content of a file changes, so that all of them are built again
FORMAT = 1

NO_TIME = 0xFFFFFFFF
# Set on a player's number when it cannot be used as a link
_NO_LINK = 0x80000000
_GROUP_NUMBER = {name: i for i, name in enumerate(SHORTBOARD_GROUPS, 1)}
_AVATAR_ID = re.compile(r"(LTE)?AV(\d{4})")
_HEAT_HOURS = 4


def fingerprint(event: Event) -> str:
    """Changes when the event's files have to be built again."""

    return hashlib.sha256(
        json.dumps(
            [
                FORMAT,
                event.guid,
                event.imported_at,
                event.details_at,
                event.has_places,
                event.hides_shortboards,
            ]
        ).encode()
    ).hexdigest()


def avatar_number(avatar_id: str | None) -> int:
    """AV0142 is 142 and LTEAV0007 is 10007. 0 means none."""

    match = _AVATAR_ID.fullmatch(avatar_id or "")
    if match is None:
        return 0
    return int(match[2]) + (10_000 if match[1] else 0)


def group_number(category: str | None) -> int:
    return _GROUP_NUMBER.get(category or "", 0)


def seconds_between(created: str | None, updated: str | None) -> int | None:
    if not created or not updated:
        return None
    return max(0, round(_timestamp(updated) - _timestamp(created)))


def build_event_files(
    archive: sqlite3.Connection, totals_path: Path, event: Event, shared: set[int]
) -> tuple[bytes, bytes]:
    """Returns the details file (JSON) and the player table (binary)."""

    archive.execute("ATTACH ? AS totals", (f"{totals_path.absolute().as_uri()}?mode=ro",))
    try:
        rows = archive.execute(
            """
            SELECT result.score, result.position, player.number,
                   result.playermetaCustomDataLteRank AS rank,
                   result.playermetaCustomDataAvatarId AS avatar,
                   result.segmentId, result.segmentCategory, result.segmentNumber,
                   result.segmentPosition, result.segmentPlayerCount,
                   result.lteRegistrationCreated AS created,
                   result.lteRegistrationUpdated AS updated
            FROM lte_player AS result
            LEFT JOIN totals.player AS player USING (playerId)
            WHERE result.lteKey = ?
            ORDER BY result.position
            """,
            (event.key,),
        ).fetchall()
    finally:
        archive.execute("DETACH totals")

    details: dict[str, Any] = {}
    # Some of an archived event's results say little about all of its players
    if event.has_every_detail:
        details = {
            "joined": _join_times(rows, event),
            "heat": _join_times_and_trophies(rows, event),
            "shortboards": None if event.hides_shortboards else _groups(rows, event),
        }
    return (
        json.dumps(details, separators=(",", ":")).encode(),
        _player_table(rows, event, shared),
    )


def _player_table(
    rows: Sequence[sqlite3.Row], event: Event, shared: set[int]
) -> bytes:
    columns: dict[str, list[int]] = {
        name: [] for name in ("drop", "step", "number", "time")
    }
    shorts: dict[str, list[int]] = {"avatar": [], "shortboard": []}
    small: dict[str, list[int]] = {
        name: [] for name in ("rank", "group", "place", "size")
    }
    # Scores and places are stored as the difference from the row above
    last_score = round(rows[0]["score"]) if rows else 0
    top_score, last_place = last_score, 0
    for row in rows:
        score, place = round(row["score"]), row["position"] + 1
        columns["drop"].append(last_score - score)
        columns["step"].append(place - last_place)
        last_score, last_place = score, place
        number = row["number"] or 0
        columns["number"].append(number | _NO_LINK if number in shared else number)
        seconds = seconds_between(row["created"], row["updated"])
        columns["time"].append(NO_TIME if seconds is None else seconds)
        shorts["avatar"].append(avatar_number(row["avatar"]))
        group = 0 if event.hides_shortboards else group_number(row["segmentCategory"])
        shorts["shortboard"].append((row["segmentNumber"] or 0) if group else 0)
        small["rank"].append(row["rank"] or 0)
        small["group"].append(group)
        has_place = group and row["segmentPosition"] is not None
        small["place"].append(row["segmentPosition"] + 1 if has_place else 0)
        small["size"].append(row["segmentPlayerCount"] if has_place else 0)
    return b"".join(
        [
            struct.pack("<II", len(rows), top_score),
            *(_packed("I", values) for values in columns.values()),
            *(_packed("H", values) for values in shorts.values()),
            *(bytes(values) for values in small.values()),
        ]
    )


def _packed(kind: str, values: list[int]) -> bytes:
    packed = array.array(kind, values)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tobytes()


def _join_times(rows: Sequence[sqlite3.Row], event: Event) -> dict[str, Any] | None:
    """How many players joined in each part of the event."""

    hours = round(event.hours)
    step = max(1, round(hours / 48))
    counts = [0] * -(-hours // step)
    for row in rows:
        if row["created"]:
            counts[_column(row["created"], event, step, len(counts))] += 1
    return {"step": step, "counts": counts} if any(counts) else None


def _join_times_and_trophies(
    rows: Sequence[sqlite3.Row], event: Event
) -> dict[str, Any] | None:
    """The trophies of the players who joined in each 4 hours, as a grid."""

    edges: list[int] = []
    exponent = 5
    while not edges or edges[-1] <= rows[0]["score"]:
        # Trophies come in tens, so every band starts on a multiple of 10
        edge = round(10 ** (exponent / 5) / 10) * 10
        exponent += 1
        if edge not in edges:
            edges.append(edge)
    if len(edges) < 2:
        return None
    columns = -(-round(event.hours) // _HEAT_HOURS)
    counts = [[0] * (len(edges) - 1) for _ in range(columns)]
    scores: list[list[float]] = [[] for _ in range(columns)]
    band = len(edges) - 2
    for row in rows:  # Highest score first
        while band > 0 and row["score"] < edges[band]:
            band -= 1
        if row["created"]:
            column = _column(row["created"], event, _HEAT_HOURS, columns)
            scores[column].append(row["score"])
            counts[column][band] += 1
    if not any(scores):
        return None
    return {
        "step": _HEAT_HOURS,
        "edges": edges,
        "counts": counts,
        "medians": [round(statistics.median(x)) if x else None for x in scores],
    }


def _column(created: str, event: Event, step: int, columns: int) -> int:
    hour = (_timestamp(created) - event.start.timestamp()) / 3600
    return min(columns - 1, max(0, int(hour // step)))


def _groups(rows: Sequence[sqlite3.Row], event: Event) -> list[dict[str, Any]]:
    """The shortboards of each kind, and the median trophies at each place in them."""

    boards: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row["segmentId"] is not None:
            boards[row["segmentCategory"]][row["segmentId"]].append(round(row["score"]))
    groups = []
    for category in SHORTBOARD_GROUPS:
        if category not in boards:
            continue
        lists = list(boards[category].values())
        scores = [score for board in lists for score in board]
        places = []
        if event.has_places:
            for place in range(max(map(len, lists))):
                at_place = sorted(b[place] for b in lists if len(b) > place)
                places.append(at_place[round((len(at_place) - 1) * 0.5)])
        groups.append(
            {
                "group": _GROUP_NUMBER[category],
                "shortboards": len(lists),
                "players": len(scores),
                "median": statistics.median(scores),
                "places": places,
            }
        )
    return groups


def _timestamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()
