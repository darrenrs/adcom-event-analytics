"""Reads the archive database for the site. Nothing here writes to it."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from pathlib import Path

from adcom_archive.timestamps import parse_timestamp


@dataclass(frozen=True)
class Event:
    key: int
    guid: str
    theme_id: str
    start: datetime
    end: datetime
    method: str | None
    import_status: str | None
    imported_at: str | None
    details_status: str | None
    details_at: str | None
    has_places: bool
    maximum: int | None
    notice: str | None
    hides_shortboards: bool

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600

    @property
    def is_imported(self) -> bool:
        return self.import_status == "complete"

    @property
    def has_every_player(self) -> bool:
        return self.is_imported and self.method != "missingArchived"

    @property
    def has_every_detail(self) -> bool:
        """Whether join times and shortboards are known, for every player with any."""

        return self.has_every_player and self.details_status in (None, "complete")

    @property
    def state(self) -> str | None:
        """None when it only depends on today's date, which the browser knows."""

        if self.method == "unused":
            return "none"
        if "error" in (self.import_status, self.details_status):
            return "error"
        if self.import_status is None:
            return None
        if self.method == "missingArchived":
            finished = self.is_imported and self.details_status == "complete"
            return "archived" if finished else "processing"
        needs_places = self.method != "csvOldSchema"
        if (
            not self.is_imported
            or self.details_status in ("queued", "inProgress")
            or (needs_places and not self.has_places)
        ):
            return "processing"
        return "complete"


def open_archive(path: Path) -> sqlite3.Connection:
    """Open read-only, whether or not another program has the archive open."""

    # In WAL mode, SQLite needs the -wal and -shm files, which exist only while some
    # program has the database open. Without them nothing is writing to it, so it can
    # be read as an unchanging file.
    unchanging = "" if Path(f"{path}-wal").exists() else "&immutable=1"
    connection = sqlite3.connect(
        f"{path.absolute().as_uri()}?mode=ro{unchanging}", uri=True, timeout=10
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def load_notices() -> dict[int, dict]:
    text = files("adcom_analytics").joinpath("issue_notices.json").read_text("utf-8")
    return {int(key): notice for key, notice in json.loads(text).items()}


def load_events(
    connection: sqlite3.Connection, notices: dict[int, dict] | None = None
) -> list[Event]:
    if notices is None:
        notices = load_notices()
    rows = connection.execute(
        """
        SELECT lteKey, lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
               ingestProcessStatus, ingestProcessDateFinish,
               ingestEnrichmentStatus, ingestEnrichmentDateFinish, maximumYear,
               -- With AND, older versions of SQLite would look for a place among all
               -- results of these events, which have none
               CASE WHEN ingestProcessStatus = 'complete'
                   AND ingestMethod NOT IN ('csvOldSchema', 'missingArchived')
               THEN EXISTS (
                   SELECT 1 FROM lte_player
                   WHERE lte_player.lteKey = lte.lteKey AND segmentPosition IS NOT NULL
               ) END AS hasPlaces
        FROM lte LEFT JOIN lte_trophy_maximum USING (lteKey)
        ORDER BY lteKey
        """
    )
    return [
        Event(
            key=row["lteKey"],
            guid=row["lteGuid"],
            theme_id=row["lteName"],
            start=parse_timestamp(row["lteDateFrom"]),
            end=parse_timestamp(row["lteDateTo"]),
            method=row["ingestMethod"],
            import_status=row["ingestProcessStatus"],
            imported_at=row["ingestProcessDateFinish"],
            details_status=row["ingestEnrichmentStatus"],
            details_at=row["ingestEnrichmentDateFinish"],
            has_places=bool(row["hasPlaces"]),
            maximum=row["maximumYear"],
            notice=notices.get(row["lteKey"], {}).get("text"),
            hides_shortboards=notices.get(row["lteKey"], {}).get(
                "hideShortboards", False
            ),
        )
        for row in rows
    ]
