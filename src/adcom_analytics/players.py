"""Finds one player's results in the archive."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from adcom_analytics.archive import load_notices, open_archive
from adcom_analytics.event_files import avatar_number, group_number, seconds_between
from adcom_analytics.totals import open_totals


_PLAYFAB_ID = re.compile(r"[0-9A-F]{1,16}")


def clean_playfab_id(text: str) -> str | None:
    """The ID as the archive stores it, or None if it cannot be one."""

    # The game leaves out leading zeros, and so does the archive
    value = text.strip().upper()
    return value.lstrip("0") or None if _PLAYFAB_ID.fullmatch(value) else None


class Players:
    def __init__(self, archive_path: Path) -> None:
        self._archive_path = archive_path
        self._without_shortboards = {
            key for key, notice in load_notices().items() if notice.get("hideShortboards")
        }

    def by_playfab_id(self, totals_path: Path, playfab_id: str) -> dict[str, Any] | None:
        totals = open_totals(totals_path)
        try:
            return self._player(totals, playfab_id)
        finally:
            totals.close()

    def by_number(self, totals_path: Path, number: int) -> dict[str, Any] | None:
        totals = open_totals(totals_path)
        try:
            rows = totals.execute(
                "SELECT playerId FROM player WHERE number = ? LIMIT 2", (number,)
            ).fetchall()
            # A few numbers belong to more than one player
            return self._player(totals, rows[0][0]) if len(rows) == 1 else None
        finally:
            totals.close()

    def _player(self, totals: sqlite3.Connection, playfab_id: str) -> dict[str, Any] | None:
        row = totals.execute(
            """
            SELECT number, (
                SELECT count(*) FROM player AS other WHERE other.number = player.number
            ) AS owners
            FROM player WHERE playerId = ?
            """,
            (playfab_id,),
        ).fetchone()
        if row is None:
            return None
        archive = open_archive(self._archive_path)
        try:
            results = archive.execute(
                """
                SELECT lteKey, position, playerCount, score,
                       playermetaCustomDataLteRank AS rank,
                       playermetaCustomDataAvatarId AS avatar,
                       segmentCategory, segmentNumber,
                       segmentPosition, segmentPlayerCount,
                       lteRegistrationCreated AS created,
                       lteRegistrationUpdated AS updated
                FROM lte_player JOIN lte USING (lteKey)
                WHERE playerId = ? AND ingestProcessStatus = 'complete'
                ORDER BY lteKey
                """,
                (playfab_id,),
            ).fetchall()
            looked_up = archive.execute(
                "SELECT 1 FROM missing_archived_player WHERE playerId = ?", (playfab_id,)
            ).fetchone()
        finally:
            archive.close()
        return {
            "number": row["number"],
            "link": row["owners"] == 1,
            # Whether archived events were searched for this player
            "archivedEventsKnown": looked_up is not None,
            "results": [self._result(result) for result in results],
        }

    def _result(self, row: sqlite3.Row) -> list[int | None]:
        """In the order that the website's data.js reads them."""

        group = group_number(row["segmentCategory"])
        if row["lteKey"] in self._without_shortboards:
            group = 0
        has_place = group and row["segmentPosition"] is not None
        return [
            row["lteKey"],
            row["position"] + 1,
            row["playerCount"],
            round(row["score"]),
            row["rank"] or 0,
            avatar_number(row["avatar"]),
            group,
            (row["segmentNumber"] or 0) if group else 0,
            row["segmentPosition"] + 1 if has_place else 0,
            row["segmentPlayerCount"] if has_place else 0,
            seconds_between(row["created"], row["updated"]),
        ]
