"""Builds the data files that the website shows, and publishes them.

Everything here can be rebuilt from the archive, so none of it is backed up. A file's
name changes with its content, and site.json, which names the current files, is
replaced last. Visitors therefore always get files that belong together.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from adcom_analytics import event_files
from adcom_analytics.archive import Event, load_events, open_archive
from adcom_analytics.icons import build_favicon, build_icons
from adcom_analytics.totals import (
    aggregate_statistics,
    events_played_in_last_year,
    event_counts,
    open_totals,
    shared_numbers,
    update_totals,
)
from adcom_archive.asset_server import AssetServer
from adcom_archive.timestamps import format_timestamp


INDEX_NAME = "site.json"
FAVICON_NAME = "favicon.png"
# Raise this when icons.py changes
_ICON_FORMAT = 2
# Someone may still have the page open with the names of replaced files
_KEEP_REPLACED_SECONDS = 24 * 3600

Progress = Callable[[str], None]


class SiteData:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.files = directory / "files"

    def index(self) -> dict[str, Any]:
        """The names of the current files. Empty before the first build."""

        return _read_json(self.directory / INDEX_NAME)

    def totals_path(self) -> Path | None:
        name = self.index().get("totals")
        return self.directory / name if name else None

    # --- Building --------------------------------------------------------------------

    def update_icons(self, assets: AssetServer) -> bool:
        """Make the icons again if the asset server has a new version of its files."""

        status = assets.status()
        wanted = [_ICON_FORMAT, status.game_version, status.updated_at]
        current = _read_json(self.directory / "icons.json")
        if current.get("madeFrom") == wanted:
            return False
        names, event_icons, player_icons = build_icons(assets)
        names["eventIcons"] = self._save("event-icons", "webp", event_icons)
        names["playerIcons"] = self._save("player-icons", "webp", player_icons)
        favicon = build_favicon(assets)
        if favicon is not None:
            _write(self.directory / FAVICON_NAME, favicon)
        _write(
            self.directory / "icons.json",
            _json({"madeFrom": wanted, "names": names}),
        )
        return True

    def update(
        self,
        archive_path: Path,
        *,
        rebuild: bool = False,
        workers: int = 1,
        progress: Progress = lambda message: None,
    ) -> bool:
        """Bring everything up to date with the archive. True if anything changed."""

        self.files.mkdir(parents=True, exist_ok=True)
        before = self.index()
        archive = open_archive(archive_path)
        try:
            events = load_events(archive)
            totals_path = update_totals(
                archive,
                self.directory,
                self.totals_path(),
                events,
                rebuild=rebuild,
                progress=progress,
            )
            events_played = events_played_in_last_year(archive, events)
        finally:
            archive.close()

        totals = open_totals(totals_path)
        try:
            built = self._update_event_files(
                archive_path,
                totals_path,
                events,
                shared_numbers(totals),
                rebuild=rebuild,
                workers=workers,
                progress=progress,
            )
            # The totals only change together with the list of included events
            statistics = aggregate_statistics(totals)
            counts = event_counts(totals)
        finally:
            totals.close()

        index = {
            "events": self._save(
                "events", "json", _json(self._events(events, counts, built, statistics))
            ),
            "aggregate": self._save(
                "aggregate",
                "json",
                _json(
                    {
                        key: statistics[key]
                        for key in (
                            "topTrophies",
                            "topBracketScores",
                            "neverMissed",
                            "accounts",
                            "retention",
                        )
                    }
                    | {"eventsPlayed": events_played}
                ),
            ),
            "totals": totals_path.name,
        }
        if index != before:
            _write(self.directory / INDEX_NAME, _json(index))
        self._delete_replaced(index, built)
        return index != before

    def _events(
        self,
        events: list[Event],
        counts: dict[int, tuple[int, int]],
        built: dict[int, dict[str, str]],
        statistics: dict[str, Any],
    ) -> dict[str, Any]:
        rows = []
        for event in events:
            players, saved = counts.get(event.key, (None, None))
            files = built.get(event.key, {})
            row = {
                "number": event.key,
                "theme": event.theme_id,
                "guid": event.guid,
                "start": _seconds(format_timestamp(event.start)),
                "end": _seconds(format_timestamp(event.end)),
                "state": event.state,
                "players": players,
                "saved": saved,
                "importedAt": _seconds(event.imported_at),
                "detailsState": event.details_status,
                "detailsAt": _seconds(event.details_at),
                "maximum": event.maximum,
                "notice": event.notice,
                "details": files.get("details"),
                "table": files.get("table"),
            }
            rows.append({key: value for key, value in row.items() if value is not None})
        names = _read_json(self.directory / "icons.json").get("names")
        updates = [
            _seconds(moment)
            for event in events
            for moment in (event.imported_at, event.details_at)
            if moment
        ]
        return {
            "events": rows,
            "icons": names,
            "uniquePlayers": statistics["uniquePlayers"],
            "updatedAt": max(updates, default=None),
        }

    def _update_event_files(
        self,
        archive_path: Path,
        totals_path: Path,
        events: list[Event],
        shared: set[int],
        *,
        rebuild: bool,
        workers: int,
        progress: Progress,
    ) -> dict[int, dict[str, str]]:
        """Build the files of events that are new or have changed."""

        list_path = self.directory / "event-files.json"
        known = {} if rebuild else _read_json(list_path)
        imported = [event for event in events if event.is_imported]
        current = {
            event.key: known[str(event.key)]
            for event in imported
            if known.get(str(event.key), {}).get("madeFrom")
            == event_files.fingerprint(event)
        }
        missing = [event for event in imported if event.key not in current]

        def add(event: Event, details: bytes, table: bytes) -> None:
            current[event.key] = {
                "madeFrom": event_files.fingerprint(event),
                "details": self._save(f"event-{event.key}", "json", details),
                "table": self._save(f"event-{event.key}", "bin", table),
            }
            if len(current) % 25 == 0:
                # So that a build that is stopped does not start over
                _write(list_path, _json(current))
                progress(f"files of {len(current)} of {len(imported)} events are ready")

        if workers > 1 and len(missing) > 1:
            with ProcessPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(
                        _build_event_files, archive_path, totals_path, event, shared
                    ): event
                    for event in missing
                }
                for future in as_completed(futures):
                    add(futures[future], *future.result())
        else:
            for event in missing:
                add(event, *_build_event_files(archive_path, totals_path, event, shared))
        if missing or len(current) != len(known):
            _write(list_path, _json(current))
        return current

    def _save(self, prefix: str, extension: str, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()[:12]
        name = f"{prefix}-{digest}.{extension}"
        # Pictures are already compressed
        compress = extension != "webp"
        path = self.files / (f"{name}.gz" if compress else name)
        if not path.exists():
            _write(path, gzip.compress(content, mtime=0) if compress else content)
        return name

    def _delete_replaced(
        self, index: dict[str, str], built: dict[int, dict[str, str]]
    ) -> None:
        names = _read_json(self.directory / "icons.json").get("names", {})
        used = {index["events"], index["aggregate"]}
        used |= {names.get("eventIcons"), names.get("playerIcons")}
        used |= {files[kind] for files in built.values() for kind in ("details", "table")}
        oldest = time.time() - _KEEP_REPLACED_SECONDS
        for path in self.files.iterdir():
            if path.name.removesuffix(".gz") in used:
                os.utime(path)
            elif path.stat().st_mtime < oldest:
                path.unlink(missing_ok=True)
        for path in self.directory.glob("players-*.sqlite"):
            if path.name != index["totals"] and path.stat().st_mtime < oldest:
                path.unlink(missing_ok=True)


def _build_event_files(
    archive_path: Path, totals_path: Path, event: Event, shared: set[int]
) -> tuple[bytes, bytes]:
    archive: sqlite3.Connection = open_archive(archive_path)
    try:
        return event_files.build_event_files(archive, totals_path, event, shared)
    finally:
        archive.close()


def _seconds(moment: str | None) -> str | None:
    return moment and moment[:19] + "Z"


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _write(path: Path, content: bytes) -> None:
    """Replace a file in one step, so that nobody reads half of it."""

    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
