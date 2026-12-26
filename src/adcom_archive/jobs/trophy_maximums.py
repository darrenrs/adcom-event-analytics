"""Saves the game's balance files and each event's maximum trophies in the archive."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from adcom_archive.asset_server import AssetServer
from adcom_archive.balance_catalog import VersionBalanceCatalog
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now
from adcom_archive.trophy_simulation import (
    CALCULATOR_VERSION,
    RevRushWindow,
    ScheduledLte,
    parse_revrush_calendars,
    resolve_revrush_windows,
    simulate_event,
)


@dataclass(frozen=True)
class MaximumTarget:
    """One finished event, with the balance file it was played with."""

    lte_key: int
    event: ScheduledLte
    balance_file_id: int | None

    @property
    def problem(self) -> str | None:
        if not self.event.balance_version:
            return "no game version counts from before the event's start"
        if self.balance_file_id is None:
            return (
                f"no {self.event.theme_id} balance file is saved for version "
                f"{self.event.balance_version}"
            )
        return None


@dataclass(frozen=True)
class MaximumsResult:
    calculated: tuple[int, ...]
    unchanged: int
    failed: dict[int, str]


# --- Game versions and balance files -------------------------------------------------


def set_game_version(
    connection: sqlite3.Connection, version: str, counts_from: str
) -> None:
    with connection:
        connection.execute(
            """
            INSERT INTO game_version (gameVersion, countsFrom) VALUES (?, ?)
            ON CONFLICT (gameVersion) DO UPDATE SET countsFrom = excluded.countsFrom
            """,
            (version, counts_from),
        )


def save_balance_files(
    connection: sqlite3.Connection,
    version: str,
    files: Mapping[str, bytes],
    *,
    now: datetime,
) -> int:
    """Save the files that are not saved yet. Returns how many were new."""

    added = 0
    with connection:
        for theme_id, original in files.items():
            content = _compact_json(original)
            cursor = connection.execute(
                """
                INSERT INTO balance_file (gameVersion, themeId, sha256, content, savedAt)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (gameVersion, themeId, sha256) DO NOTHING
                """,
                (
                    version,
                    theme_id,
                    hashlib.sha256(content).hexdigest(),
                    gzip.compress(content, mtime=0),
                    format_timestamp(now),
                ),
            )
            added += cursor.rowcount
    return added


def _compact_json(content: bytes) -> bytes:
    """The same data always as the same bytes. Sources format their files differently."""

    try:
        data = json.loads(content)
    except ValueError:
        return content  # Reported when a maximum is calculated from it
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()


def load_balance_catalogs(
    connection: sqlite3.Connection,
    catalogs: Iterable[VersionBalanceCatalog],
    *,
    now: datetime | None = None,
) -> int:
    """Save the balance files of game versions kept in local folders."""

    added = 0
    for catalog in catalogs:
        set_game_version(
            connection, catalog.version, catalog.release_at.date().isoformat()
        )
        added += save_balance_files(
            connection,
            catalog.version,
            {name: path.read_bytes() for name, (_, path) in catalog.paths_by_name.items()},
            now=now or utc_now(),
        )
    return added


def sync_balance_files(
    connection: sqlite3.Connection,
    assets: AssetServer,
    *,
    now: datetime | None = None,
) -> int:
    """Save what the asset server has now. It keeps only the newest game version."""

    status = assets.status()
    known = connection.execute(
        "SELECT 1 FROM game_version WHERE gameVersion = ?", (status.game_version,)
    ).fetchone()
    files = {
        name: assets.file(f"{folder}/balance.json")
        for name, folder in assets.event_themes().items()
    }
    if not known:
        # A new version counts from the day the asset server was updated to it
        set_game_version(
            connection,
            status.game_version,
            parse_timestamp(status.updated_at).date().isoformat(),
        )
    return save_balance_files(
        connection, status.game_version, files, now=now or utc_now()
    )


# --- Maximum trophies ----------------------------------------------------------------


def finished_events(
    connection: sqlite3.Connection,
    *,
    now: datetime,
    lte_keys: Collection[int] | None = None,
) -> list[MaximumTarget]:
    versions = [
        tuple(row)
        for row in connection.execute(
            "SELECT countsFrom, gameVersion FROM game_version ORDER BY countsFrom"
        )
    ]
    targets = []
    for row in connection.execute(
        """
        SELECT lteKey, lteGuid, lteName, lteDateFrom, lteDateTo
        FROM lte WHERE lteDateTo <= ? ORDER BY lteKey
        """,
        (format_timestamp(now),),
    ).fetchall():
        if lte_keys is not None and row["lteKey"] not in lte_keys:
            continue
        # An event keeps the version it started with
        started = [v for day, v in versions if day <= row["lteDateFrom"][:10]]
        version = started[-1] if started else ""
        targets.append(
            MaximumTarget(
                lte_key=row["lteKey"],
                event=ScheduledLte(
                    start=parse_timestamp(row["lteDateFrom"]),
                    end=parse_timestamp(row["lteDateTo"]),
                    balance_id=row["lteName"],
                    theme_id=row["lteName"],
                    source="database",
                    lte_guid=row["lteGuid"],
                    lte_name=row["lteName"],
                    balance_version=version,
                ),
                balance_file_id=_balance_file_for(
                    connection, version, row["lteName"], row["lteDateTo"]
                ),
            )
        )
    return targets


def _balance_file_for(
    connection: sqlite3.Connection, version: str, theme_id: str, event_end: str
) -> int | None:
    """The newest file saved before the event ended, or else the first one after."""

    row = connection.execute(
        """
        SELECT balanceFileId FROM balance_file
        WHERE gameVersion = ? AND themeId = ?
        ORDER BY savedAt > ?,
                 CASE WHEN savedAt <= ? THEN savedAt END DESC,
                 savedAt, balanceFileId
        LIMIT 1
        """,
        (version, theme_id, event_end, event_end),
    ).fetchone()
    return row[0] if row else None


def events_without_current_maximum(
    connection: sqlite3.Connection, *, now: datetime
) -> list[MaximumTarget]:
    """Imported events never calculated, or calculated with another file or version.

    A changed calendar only shows after downloading it again.
    """

    saved = {
        row["lteKey"]: (row["balanceFileId"], row["calculatorVersion"])
        for row in connection.execute(
            "SELECT lteKey, balanceFileId, calculatorVersion FROM lte_trophy_maximum"
        )
    }
    imported = {
        row[0]
        for row in connection.execute(
            "SELECT lteKey FROM lte WHERE ingestProcessStatus = 'complete'"
        )
    }
    return [
        target
        for target in finished_events(connection, now=now, lte_keys=imported)
        if saved.get(target.lte_key) != (target.balance_file_id, CALCULATOR_VERSION)
    ]


def update_maximums(
    connection: sqlite3.Connection,
    targets: Iterable[MaximumTarget],
    calendars: Mapping[str, Any],
    *,
    workers: int = 1,
    clock: Callable[[], datetime] = utc_now,
) -> MaximumsResult:
    """Calculate the maximum of every event whose saved one is missing or outdated.

    calendars holds the downloaded Rev Rush calendar of each game version needed.
    """

    windows_by_version = parse_revrush_calendars(calendars)
    failed: dict[int, str] = {}
    unchanged = 0
    jobs: list[tuple[MaximumTarget, tuple[RevRushWindow, ...], str]] = []
    for target in targets:
        problem = target.problem
        if problem is None and target.event.balance_version not in calendars:
            problem = f"no Rev Rush calendar for version {target.event.balance_version}"
        if problem is not None:
            failed[target.lte_key] = problem
            continue
        windows = resolve_revrush_windows(target.event, windows_by_version, calendars)
        rushes = _rushes_json(windows)
        saved = connection.execute(
            """
            SELECT balanceFileId, revRushes, calculatorVersion
            FROM lte_trophy_maximum WHERE lteKey = ?
            """,
            (target.lte_key,),
        ).fetchone()
        if saved is not None and tuple(saved) == (
            target.balance_file_id,
            rushes,
            CALCULATOR_VERSION,
        ):
            unchanged += 1
            continue
        jobs.append((target, windows, rushes))

    calculated: list[int] = []

    def save(target: MaximumTarget, rushes: str, totals: tuple[int, int, int]) -> None:
        with connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO lte_trophy_maximum (
                    lteKey, maximumMonth, maximumYear, maximumNonstop,
                    balanceFileId, revRushes, calculatorVersion, calculatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target.lte_key,
                    *totals,
                    target.balance_file_id,
                    rushes,
                    CALCULATOR_VERSION,
                    format_timestamp(clock()),
                ),
            )
        calculated.append(target.lte_key)

    def arguments(target: MaximumTarget, windows: tuple[RevRushWindow, ...]):
        content = connection.execute(
            "SELECT content FROM balance_file WHERE balanceFileId = ?",
            (target.balance_file_id,),
        ).fetchone()[0]
        return content, target.event, windows

    if workers <= 1:
        for target, windows, rushes in jobs:
            try:
                totals = _calculate(*arguments(target, windows))
            except Exception as exc:  # A new game version can break it in any way
                failed[target.lte_key] = _describe(exc)
            else:
                save(target, rushes, totals)
    elif jobs:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as executor:
            futures = {
                executor.submit(_calculate, *arguments(target, windows)): (target, rushes)
                for target, windows, rushes in jobs
            }
            for future in as_completed(futures):
                target, rushes = futures[future]
                try:
                    totals = future.result()
                except Exception as exc:
                    failed[target.lte_key] = _describe(exc)
                else:
                    save(target, rushes, totals)
    return MaximumsResult(tuple(sorted(calculated)), unchanged, failed)


def _calculate(
    content: bytes, event: ScheduledLte, windows: tuple[RevRushWindow, ...]
) -> tuple[int, int, int]:
    result = simulate_event(json.loads(gzip.decompress(content)), event, windows)
    return (
        result.month.total_trophies,
        result.year.total_trophies,
        result.continuous.total_trophies,
    )


def _rushes_json(windows: Iterable[RevRushWindow]) -> str:
    """The Rev Rushes in one fixed form, so that a changed calendar is noticed."""

    return json.dumps(
        [
            {
                "id": window.event_id,
                "name": window.display_name,
                "start": format_timestamp(window.start),
                "end": format_timestamp(window.end),
                "priority": window.priority,
                "modifications": [
                    {
                        "type": modification.modification_type,
                        "minimumRank": modification.minimum_rank,
                        "overrides": [list(pair) for pair in modification.overrides],
                    }
                    for modification in window.modifications
                ],
            }
            for window in windows
        ],
        separators=(",", ":"),
    )


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"
