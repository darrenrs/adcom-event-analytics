"""One row of totals for each player, and the statistics calculated from them.

The totals can always be rebuilt from the archive. Events are added one at a time, both
for a new event and for a full rebuild, so both give the same result.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adcom_analytics.archive import Event
from adcom_analytics.rules import (
    ATTENDANCE_STARTS,
    FIRST_REAL_PLAYER_NUMBER,
    NOT_FOR_ATTENDANCE,
    QUARTERS_WITHOUT_RETENTION,
    bracket_score,
    bracket_type,
    quarter_name,
    quarter_of,
)
from adcom_archive.timestamps import format_timestamp


# Raise this when a change here or in rules.py can alter a total
FORMAT = 1
_BUILDING_NAME = "players-building.sqlite"

_SCHEMA = """
CREATE TABLE player (
    playerId TEXT PRIMARY KEY,
    -- The game's own number for the account. Unknown for a few players
    number INTEGER,
    events INTEGER NOT NULL,
    trophies INTEGER NOT NULL,
    -- Best Bracket Score of each type, NULL if never played
    bestSupreme REAL,
    bestWeekend REAL,
    bestFusion REAL,
    bestMini REAL,
    -- Results above the event's maximum trophies
    overMaximum INTEGER NOT NULL,
    -- Events that count towards perfect attendance
    attendance INTEGER NOT NULL,
    -- One bit for each quarter with at least one event played
    quarters INTEGER NOT NULL
) STRICT, WITHOUT ROWID;

CREATE INDEX player_number ON player (number, quarters);

CREATE TABLE included_event (
    lteKey INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    players INTEGER NOT NULL,
    results INTEGER NOT NULL,
    countsForAttendance INTEGER NOT NULL
) STRICT;

-- The lowest number among the accounts created in each quarter
CREATE TABLE quarter_first_number (
    quarter INTEGER PRIMARY KEY,
    number INTEGER NOT NULL
) STRICT;
"""

_BEST = ("bestSupreme", "bestWeekend", "bestFusion", "bestMini")


def open_totals(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=10
    )
    connection.row_factory = sqlite3.Row
    return connection


def update_totals(
    archive: sqlite3.Connection,
    directory: Path,
    current: Path | None,
    events: Iterable[Event],
    *,
    rebuild: bool = False,
    progress: Callable[[str], None] = lambda message: None,
) -> Path:
    """Include every imported event. Returns the file with the totals.

    A new event is added to the current file. If an included event has changed, all of
    them are added to a new file, and the caller switches to it.
    """

    wanted = {event.key: event for event in events if event.is_imported}
    if current is not None and current.is_file() and not rebuild:
        with _writable(current) as totals:
            if _add_events(archive, totals, wanted, progress):
                return current

    building = directory / _BUILDING_NAME
    if building.exists():
        with _writable(building) as totals:
            # Left by a rebuild that was stopped. Continue it if it is still right
            finished = not rebuild and _add_events(archive, totals, wanted, progress)
        if not finished:
            _delete(building)
    if not building.exists():
        progress("rebuilding the totals from every event")
        with _writable(building, journal="WAL") as totals:
            totals.executescript(_SCHEMA)
            _add_events(archive, totals, wanted, progress)
    with _writable(building) as totals:
        totals.execute("PRAGMA optimize")
    number = int(current.stem.rpartition("-")[2]) + 1 if current is not None else 1
    finished_path = directory / f"players-{number}.sqlite"
    _delete(finished_path)
    return building.rename(finished_path)


class _writable:
    """A connection for writing. Readers can open the file read-only at any time."""

    def __init__(self, path: Path, *, journal: str = "DELETE") -> None:
        self._connection = sqlite3.connect(path, timeout=30)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(f"PRAGMA journal_mode = {journal}")
        self._connection.execute("PRAGMA synchronous = NORMAL")
        self._connection.execute("PRAGMA cache_size = -65536")

    def __enter__(self) -> sqlite3.Connection:
        return self._connection

    def __exit__(self, *_: object) -> None:
        self._connection.close()


def _delete(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _fingerprint(event: Event) -> str:
    """Changes when the event would add something else to the totals."""

    return hashlib.sha256(
        json.dumps(
            [
                FORMAT,
                event.guid,
                format_timestamp(event.start),
                format_timestamp(event.end),
                event.method,
                event.imported_at,
                event.maximum,
                event.notice is not None,
            ]
        ).encode()
    ).hexdigest()


def _add_events(
    archive: sqlite3.Connection,
    totals: sqlite3.Connection,
    wanted: dict[int, Event],
    progress: Callable[[str], None],
) -> bool:
    """Add what is missing. False if something already included is no longer right."""

    try:
        included = dict(
            totals.execute("SELECT lteKey, fingerprint FROM included_event").fetchall()
        )
    except sqlite3.DatabaseError:
        return False
    if any(
        key not in wanted or fingerprint != _fingerprint(wanted[key])
        for key, fingerprint in included.items()
    ):
        return False
    missing = [event for key, event in sorted(wanted.items()) if key not in included]
    for index, event in enumerate(missing, 1):
        _add_event(archive, totals, event)
        if index % 25 == 0:
            progress(f"{index} of {len(missing)} events added to the totals")
    return True


def _add_event(
    archive: sqlite3.Connection, totals: sqlite3.Connection, event: Event
) -> None:
    best = _BEST[bracket_type(event.hours)]
    flagged = event.notice is not None
    attendance = int(
        event.start.date().isoformat() >= ATTENDANCE_STARTS
        and event.key not in NOT_FOR_ATTENDANCE
    )
    quarter = 1 << quarter_of(event.start) if event.has_every_player else 0
    players = results = 0

    def rows() -> Iterable[tuple]:
        nonlocal players, results
        for player_id, number, score, position, count in archive.execute(
            """
            SELECT playerId, playermetaSequence, score, position, playerCount
            FROM lte_player WHERE lteKey = ?
            """,
            (event.key,),
        ):
            players = count
            results += 1
            yield (
                player_id,
                number,
                round(score),
                None if flagged else bracket_score(position + 1, count),
                int(
                    not flagged
                    and event.maximum is not None
                    and score > event.maximum
                ),
            )

    with totals:
        totals.executemany(
            f"""
            INSERT INTO player (
                playerId, number, events, trophies, {best}, overMaximum,
                attendance, quarters
            ) VALUES (?1, ?2, 1, ?3, ?4, ?5, {attendance}, {quarter})
            ON CONFLICT (playerId) DO UPDATE SET
                number = max(
                    coalesce(number, excluded.number),
                    coalesce(excluded.number, number)
                ),
                events = events + 1,
                trophies = trophies + excluded.trophies,
                {best} = max(
                    coalesce({best}, excluded.{best}),
                    coalesce(excluded.{best}, {best})
                ),
                overMaximum = overMaximum + excluded.overMaximum,
                attendance = attendance + excluded.attendance,
                quarters = quarters | excluded.quarters
            """,
            rows(),
        )
        for year, month, number in archive.execute(
            """
            SELECT CAST(substr(playermetaAuditCreated, 1, 4) AS INTEGER) AS year,
                   (CAST(substr(playermetaAuditCreated, 6, 2) AS INTEGER) - 1) / 3 * 3
                       + 1 AS month,
                   min(playermetaSequence)
            FROM lte_player
            WHERE lteKey = ? AND playermetaSequence >= ?
              AND playermetaAuditCreated IS NOT NULL
            GROUP BY year, month
            """,
            (event.key, FIRST_REAL_PLAYER_NUMBER),
        ):
            totals.execute(
                """
                INSERT INTO quarter_first_number VALUES (?, ?)
                ON CONFLICT (quarter) DO UPDATE
                SET number = min(number, excluded.number)
                """,
                (quarter_of(datetime(year, month, 1)), number),
            )
        totals.execute(
            "INSERT INTO included_event VALUES (?, ?, ?, ?, ?)",
            (event.key, _fingerprint(event), players, results, attendance),
        )


# --- Statistics ----------------------------------------------------------------------


def shared_numbers(totals: sqlite3.Connection) -> set[int]:
    """Numbers that more than one player has, so that they cannot be used as a link."""

    return {
        row[0]
        for row in totals.execute(
            """
            SELECT number FROM player WHERE number IS NOT NULL
            GROUP BY number HAVING count(*) > 1
            """
        )
    }


def event_counts(totals: sqlite3.Connection) -> dict[int, tuple[int, int]]:
    """{event: (players who took part, results saved)}"""

    return {
        row["lteKey"]: (row["players"], row["results"])
        for row in totals.execute("SELECT lteKey, players, results FROM included_event")
    }


def aggregate_statistics(totals: sqlite3.Connection) -> dict[str, Any]:
    shared = shared_numbers(totals)

    def player(row: sqlite3.Row) -> dict[str, Any]:
        number = row["number"]
        return {
            "number": number,
            "link": number is not None and number not in shared,
            "events": row["events"],
        }

    best_sum = " + ".join(_BEST)
    return {
        "uniquePlayers": totals.execute("SELECT count(*) FROM player").fetchone()[0],
        # Every account has a number, also the many that never played an event
        "accounts": _highest_number(totals),
        "topTrophies": [
            {**player(row), "trophies": row["trophies"]}
            for row in totals.execute(
                """
                SELECT number, events, trophies FROM player WHERE overMaximum = 0
                ORDER BY trophies DESC, events DESC, playerId LIMIT 10
                """
            )
        ],
        "topBracketScores": [
            {**player(row), "sum": row["total"]}
            for row in totals.execute(
                f"""
                SELECT number, events, {best_sum} AS total FROM player
                WHERE overMaximum = 0 AND total IS NOT NULL
                ORDER BY round(total, 4) DESC, events DESC, playerId LIMIT 10
                """
            )
        ],
        "neverMissed": totals.execute(
            """
            SELECT count(*) FROM player
            WHERE attendance = (SELECT sum(countsForAttendance) FROM included_event)
            """
        ).fetchone()[0],
        "retention": _retention(totals),
    }


def events_played_in_last_year(
    archive: sqlite3.Connection, events: Iterable[Event]
) -> dict[str, Any]:
    """How many players played each number of events, in the year up to the newest one.

    Events with missing players are left out for everyone.
    """

    complete = [event for event in events if event.has_every_player]
    if not complete:
        return {"events": 0, "since": None, "isFullYear": False, "players": []}
    year_ago = max(event.start for event in complete) - timedelta(days=365)
    counted = [event for event in complete if event.start > year_ago]
    players = dict(
        archive.execute(
            f"""
            SELECT events, count(*) FROM (
                SELECT count(*) AS events FROM lte_player
                WHERE lteKey IN ({", ".join(str(event.key) for event in counted)})
                GROUP BY playerId
            ) GROUP BY events
            """
        ).fetchall()
    )
    first = min(event.start for event in counted)
    return {
        "events": len(counted),
        "since": format_timestamp(first),
        # Not while the year still begins with events that have missing players
        "isFullYear": not any(
            event.is_imported and year_ago < event.start < first for event in events
        ),
        # Starts with the players of one event
        "players": [players.get(count, 0) for count in range(1, len(counted) + 1)],
    }


def _highest_number(totals: sqlite3.Connection) -> int:
    return totals.execute("SELECT max(number) FROM player").fetchone()[0] or 0


def _retention(totals: sqlite3.Connection) -> dict[str, Any]:
    """Accounts created in each quarter, and how many of them played in later ones.

    Player numbers follow the order in which accounts were created.
    """

    any_played = 0
    for (quarters,) in totals.execute("SELECT DISTINCT quarters FROM player"):
        any_played |= quarters
    if not any_played:
        return {"quarters": [], "rows": []}
    first = (any_played & -any_played).bit_length() - 1
    last = any_played.bit_length() - 1
    columns = [
        quarter
        for quarter in range(first, last + 1)
        if any_played >> quarter & 1 and quarter not in QUARTERS_WITHOUT_RETENTION
    ]

    # An account created in a later quarter has a higher number, so the lowest number
    # from a quarter on is where the quarter starts
    lowest = dict(totals.execute("SELECT quarter, number FROM quarter_first_number"))
    top = _highest_number(totals)
    starts = {last + 1: top + 1}
    for quarter in range(last, first, -1):
        starts[quarter] = min(starts[quarter + 1], lowest.get(quarter, top + 1))
    starts[first] = 1  # Everyone who was already playing

    rows = []
    for quarter in range(first, last + 1):
        created = starts[quarter + 1] - starts[quarter]
        active = totals.execute(
            "SELECT "
            + ", ".join(f"total(quarters >> {column} & 1)" for column in columns)
            + " FROM player WHERE number >= ? AND number < ?",
            (starts[quarter], starts[quarter + 1]),
        ).fetchone()
        rows.append(
            {
                "quarter": quarter_name(quarter),
                "accounts": created,
                "shares": [
                    round(100 * count / created, 4)
                    if created and column >= quarter
                    else None
                    for column, count in zip(columns, active)
                ],
            }
        )
    return {"quarters": [quarter_name(column) for column in columns], "rows": rows}
