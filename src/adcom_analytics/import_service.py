"""Turns every captured event into finished statistics, without anyone's help.

What to do next always follows from the archive and the site data themselves. The
service can therefore stop at any moment and continue where it left off.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import re
import signal
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adcom_analytics.archive import load_events
from adcom_analytics.daemons import IMPORT_LOCK_NAME
from adcom_analytics.rules import player_name
from adcom_analytics.site_data import SiteData
from adcom_archive.asset_server import AssetServer, AssetServerError, AssetStatus
from adcom_archive.capture import emit_log
from adcom_archive.config import Config
from adcom_archive.database import check_database, connect_database
from adcom_archive.jobs.enrich_registration import EnrichmentPolicy, enrich_registration
from adcom_archive.jobs.import_json import (
    DEFAULT_MINIMUM_PLAYERS,
    JSON_METHODS,
    ingest_json_files,
)
from adcom_archive.jobs.trophy_maximums import (
    events_without_current_maximum,
    sync_balance_files,
    update_maximums,
)
from adcom_archive.revrush_calendar import RevRushCalendarError, fetch_calendars
from adcom_archive.schedule import refresh_schedule
from adcom_archive.shortboards import (
    events_without_shortboard_places,
    save_shortboard_places,
)
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now


# Error messages of the archiver name the player they are about. GUIDs are lowercase
_PLAYFAB_ID = re.compile(r"(?<=playerId=)\w+|(?<![\w-])[0-9A-F]{12,16}(?![\w-])")
_CAPTURE_NAME = re.compile(r"(?P<guid>[^_]+)_(?P<time>\d{8}T\d{6}Z)\.json\.gz")

LOOK_EVERY_SECONDS = 60
SCHEDULE_EVERY = timedelta(hours=6)
RETRY_AFTER = timedelta(hours=1)
# A refused file stays refused, so this mostly repeats the message in the log
RETRY_IMPORT_AFTER = timedelta(hours=6)


@dataclass(frozen=True)
class Capture:
    path: Path
    lte_guid: str
    captured_at: datetime


@dataclass
class ImportService:
    """The steps, each of which does nothing when there is nothing to do."""

    connection: sqlite3.Connection
    archive_path: Path
    capture_directory: Path
    site: SiteData
    # Everything below that reaches the network is replaced in tests
    assets: AssetServer
    refresh_schedule: Callable[[], None]
    fetch_calendars: Callable[[list[str]], dict[str, Any]]
    fetch_details: Callable[[str], None]
    capture_player_ids: tuple[str, ...] = ()
    minimum_players: int = DEFAULT_MINIMUM_PLAYERS
    clock: Callable[[], datetime] = utc_now
    _next_try: dict[str, datetime] = field(default_factory=dict)
    _synced_assets: AssetStatus | None = None
    _synced_assets_at: str = ""
    _built_from: list | None = None

    def run_once(self) -> bool:
        """Do whatever is waiting, for one event. True if there may be more."""

        self._attempt("schedule", SCHEDULE_EVERY, self.refresh_schedule)
        self._sync_assets()
        imported = self._import_next()
        self._update_maximums()
        # The event is already on the site while its players' details are fetched
        self._update_site()
        details = self._fetch_next_details()
        if details:
            self._save_places()
            self._update_site()
        return imported or details

    # --- Steps -----------------------------------------------------------------------

    def _sync_assets(self) -> None:
        """Save the balance files when they may have changed, and update the icons."""

        try:
            status = self.assets.status()
            # A file can change without a new version, so look again at every start
            started = self.connection.execute(
                "SELECT max(lteDateFrom) FROM lte WHERE lteDateFrom <= ?",
                (format_timestamp(self.clock()),),
            ).fetchone()[0]
            if status == self._synced_assets and (started or "") <= self._synced_assets_at:
                return
            added = sync_balance_files(self.connection, self.assets, now=self.clock())
            if added:
                self._log("balance_files_saved", f"{added} from version {status.game_version}")
            if self.site.update_icons(self.assets):
                self._built_from = None
                self._log("icons_updated", f"from version {status.game_version}")
            self._synced_assets = status
            self._synced_assets_at = format_timestamp(self.clock())
        except AssetServerError as exc:
            if self._is_due("asset server message", RETRY_AFTER):
                self._log("asset_server_unavailable", str(exc), error=True)

    def _import_next(self) -> bool:
        for capture in self._captures():
            row = self.connection.execute(
                """
                SELECT lteKey, lteDateFrom, ingestProcessStatus, ingestProcessDateFinish
                FROM lte WHERE lteGuid = ?
                """,
                (capture.lte_guid,),
            ).fetchone()
            if row is None:
                # A new event. The schedule names it
                self._attempt("schedule for a new event", RETRY_AFTER, self.refresh_schedule)
                continue
            if row["ingestProcessStatus"] == "complete":
                continue
            if row["ingestProcessStatus"] == "error" and (
                parse_timestamp(row["ingestProcessDateFinish"]) + RETRY_IMPORT_AFTER
                > self.clock()
            ):
                continue
            next_start = self.connection.execute(
                "SELECT min(lteDateFrom) FROM lte WHERE lteDateFrom > ?",
                (row["lteDateFrom"],),
            ).fetchone()[0]
            on_time = next_start is None or capture.captured_at < parse_timestamp(next_start)
            result = ingest_json_files(
                self.connection,
                capture.path,
                capture_timing="on-time" if on_time else "delayed",
                dry_run=False,
                minimum_players=self.minimum_players,
                clock=self.clock,
            ).results[0]
            if result.outcome == "failed":
                self._log(
                    "import_failed", f"event {row['lteKey']}: {result.error}", error=True
                )
            else:
                self._log(
                    "event_imported",
                    f"event {row['lteKey']}: {result.player_count} players",
                )
                self._check_capture_players(row["lteKey"])
            return True
        return False

    def _captures(self) -> list[Capture]:
        """The first capture of every event, oldest first."""

        first: dict[str, Capture] = {}
        for path in sorted(self.capture_directory.glob("*.json.gz")):
            match = _CAPTURE_NAME.fullmatch(path.name)
            if match is None:
                continue
            captured_at = datetime.strptime(match["time"] + "+0000", "%Y%m%dT%H%M%SZ%z")
            capture = Capture(path, match["guid"], captured_at)
            known = first.get(capture.lte_guid)
            if known is None or capture.captured_at < known.captured_at:
                first[capture.lte_guid] = capture
        return sorted(first.values(), key=lambda capture: capture.captured_at)

    def _check_capture_players(self, lte_key: int) -> None:
        """Results can only be captured as a player who took part, so watch the list."""

        for place, player_id in enumerate(self.capture_player_ids, 1):
            took_part, number = self.connection.execute(
                """
                SELECT max(lteKey = ?), max(playermetaSequence)
                FROM lte_player WHERE playerId = ?
                """,
                (lte_key, player_id.upper().lstrip("0")),
            ).fetchone()
            if not took_part:
                name = player_name(number) if number else "no known name"
                self._log(
                    "capture_player_absent",
                    f"player {place} of {len(self.capture_player_ids)} on the capture "
                    f"list ({name}) did not take part in event {lte_key}",
                )

    def _update_maximums(self) -> None:
        targets = events_without_current_maximum(self.connection, now=self.clock())
        # New events right away, failed ones once in a while
        due = [t for t in targets if self._is_due(f"maximum {t.lte_key}", RETRY_AFTER)]
        if not due:
            return
        failed = {t.lte_key: t.problem for t in due if t.problem}
        ready = [t for t in due if not t.problem]
        if ready:
            try:
                calendars = self.fetch_calendars(
                    sorted({t.event.balance_version for t in ready})
                )
            except RevRushCalendarError as exc:
                failed |= {t.lte_key: f"Rev Rush calendar: {exc}" for t in ready}
            else:
                result = update_maximums(
                    self.connection, ready, calendars, clock=self.clock
                )
                failed |= result.failed
                for lte_key in result.calculated:
                    self._log("maximum_calculated", f"event {lte_key}")
        for lte_key, problem in sorted(failed.items()):
            self._log("maximum_failed", f"event {lte_key}: {problem}", error=True)

    def _fetch_next_details(self) -> bool:
        rows = self.connection.execute(
            f"""
            SELECT lteKey, lteGuid FROM lte
            WHERE ingestProcessStatus = 'complete'
              AND ingestMethod IN ({", ".join("?" * len(JSON_METHODS))})
              AND ingestEnrichmentStatus IS NOT 'complete'
            ORDER BY lteKey
            """,
            sorted(JSON_METHODS),
        ).fetchall()
        for row in rows:
            if not self._is_due(f"details {row['lteKey']}", RETRY_AFTER):
                continue
            self._log("details_started", f"event {row['lteKey']}")
            try:
                self.fetch_details(row["lteGuid"])
            except Exception as exc:
                self._log(
                    "details_failed", f"event {row['lteKey']}: {exc}", error=True
                )
            else:
                self._log("details_complete", f"event {row['lteKey']}")
            return True
        return False

    def _save_places(self) -> None:
        for lte_key in events_without_shortboard_places(self.connection):
            save_shortboard_places(self.connection, lte_key)

    def _update_site(self) -> None:
        if self._built_from is None:
            # First time since the start. A stopped service may have left these undone
            self._save_places()
        events = load_events(self.connection)
        if events == self._built_from:
            return
        changed = self.site.update(
            self.archive_path,
            progress=lambda message: self._log("site_data", message),
        )
        self._built_from = events
        if changed:
            self._log("site_updated", f"{sum(e.is_imported for e in events)} events")

    # --- Helpers ---------------------------------------------------------------------

    def _is_due(self, name: str, interval: timedelta) -> bool:
        now = self.clock()
        if self._next_try.get(name, now) > now:
            return False
        self._next_try[name] = now + interval
        return True

    def _attempt(self, name: str, interval: timedelta, action: Callable[[], None]) -> None:
        """Do something that may fail, such as a request, at most once per interval."""

        if self._is_due(name, interval):
            try:
                action()
            except Exception as exc:
                self._log(
                    "step_failed", f"{name}: {type(exc).__name__}: {exc}", error=True
                )
                self._next_try[name] = min(
                    self._next_try[name], self.clock() + RETRY_AFTER
                )

    def _log(self, event: str, message: str, *, error: bool = False) -> None:
        log(event, message, error)


def log(event: str, message: str, error: bool = False) -> None:
    """Write to the service's log, without any PlayFab ID."""

    emit_log(event, _PLAYFAB_ID.sub("(hidden)", message), error=error)


def run_import_service(config: Config) -> None:
    archive_path = config.database_path()
    site = SiteData(config.site_data_directory())
    site.files.mkdir(parents=True, exist_ok=True)
    check_database(archive_path, verify_artifacts=False, verify_integrity=False)
    capture_directory = config.raw_capture_directory()
    api_base_url, api_token = config.api_base_url(), config.api_token()
    calendar_url, calendar_token = config.revrush_base_url(), config.revrush_token()
    policy = EnrichmentPolicy(
        concurrency=config.enrichment_concurrency(),
        requests_per_second=config.enrichment_requests_per_second(),
        timeout_seconds=config.api_timeout_seconds(),
        absence_retry_delay_seconds=config.enrichment_absence_retry_delay_seconds(),
        rate_limit_retry_delay_seconds=(
            config.enrichment_rate_limit_retry_delay_seconds()
        ),
        transient_retry_delay_seconds=config.enrichment_transient_retry_delay_seconds(),
    )

    # Docker's stop signal works like Ctrl+C, which saves the details fetched so far
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    os.nice(10)  # Visitors come first

    # This connection stays open, so that the website can always read the archive
    # while the service is running
    connection = connect_database(archive_path)

    def refresh() -> None:
        refresh_schedule(
            connection,
            api_base_url=api_base_url,
            api_token=api_token,
            timeout_seconds=config.api_timeout_seconds(),
            dry_run=False,
        )

    def fetch_details(lte_guid: str) -> None:
        asyncio.run(
            enrich_registration(
                connection,
                database_path=archive_path,
                api_base_url=api_base_url,
                api_token=api_token,
                policy=policy,
                lte_guid=lte_guid,
                all_ltes=False,
                limit=None,
                dry_run=False,
                log=log,
            )
        )

    try:
        with (
            _only_one(site.directory / IMPORT_LOCK_NAME),
            AssetServer(config.assets_url()) as assets,
        ):
            service = ImportService(
                connection=connection,
                archive_path=archive_path,
                capture_directory=capture_directory,
                site=site,
                assets=assets,
                refresh_schedule=refresh,
                fetch_calendars=lambda versions: fetch_calendars(
                    versions, base_url=calendar_url, token=calendar_token
                ),
                fetch_details=fetch_details,
                capture_player_ids=config.anchor_player_ids(),
            )
            log("import_service_started", f"watching {capture_directory}")
            while True:
                try:
                    more = service.run_once()
                except Exception as exc:
                    # Leave the event as it is and try again
                    if connection.in_transaction:
                        connection.rollback()
                    log("import_service_error", f"{type(exc).__name__}: {exc}", error=True)
                    more = False
                if not more:
                    time.sleep(LOOK_EVERY_SECONDS)
    except KeyboardInterrupt:
        log("import_service_stopped", "will continue where it left off")
    finally:
        connection.close()


@contextmanager
def _only_one(lock_path: Path) -> Iterator[None]:
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another import service is already running") from None
        yield
