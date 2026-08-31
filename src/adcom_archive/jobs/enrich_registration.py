"""Resumable, rate-limited registration enrichment for known LTE players."""

from __future__ import annotations

import asyncio
import fcntl
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

from adcom_archive.api import build_registration_url
from adcom_archive.segments import SegmentParts, parse_segment
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now


ELIGIBLE_METHODS = (
    "csvOldSchema",
    "missingArchived",
    "apiJsonIngest",
    "apiJsonIngestDelayed",
    "apiLive",
    "apiLiveDelayed",
)
CSV_OLD_METHOD = "csvOldSchema"
MISSING_ARCHIVED_METHOD = "missingArchived"
COMMIT_BATCH_SIZE = 100


class EnrichmentCommandError(RuntimeError):
    """The selected enrichment command cannot continue safely."""


class EnrichmentFatalError(RuntimeError):
    """One player request exhausted or encountered a terminal failure."""


@dataclass(frozen=True)
class EnrichmentPolicy:
    concurrency: int = 4
    requests_per_second: float = 8
    timeout_seconds: float = 30
    absence_retry_delay_seconds: float = 5
    rate_limit_retry_delay_seconds: float = 5
    transient_retry_delay_seconds: float = 60

    def validate(self) -> None:
        if self.concurrency <= 0:
            raise ValueError("enrichment concurrency must be positive")
        for label, value in (
            ("requests per second", self.requests_per_second),
            ("timeout seconds", self.timeout_seconds),
        ):
            if not 0 < value < float("inf"):
                raise ValueError(f"enrichment {label} must be positive and finite")
        for label, value in (
            ("absence retry delay", self.absence_retry_delay_seconds),
            ("rate-limit retry delay", self.rate_limit_retry_delay_seconds),
            ("transient retry delay", self.transient_retry_delay_seconds),
        ):
            if not 0 <= value < float("inf"):
                raise ValueError(f"enrichment {label} must be nonnegative and finite")


@dataclass(frozen=True)
class TargetLte:
    lte_key: int
    lte_guid: str
    lte_name: str
    lte_date_from: str
    method: str
    intended_rows: int
    pending_rows: int


@dataclass(frozen=True)
class PlayerWork:
    lte_key: int
    lte_guid: str
    lte_name: str
    method: str
    player_id: str
    score: float
    segment_id: str | None


@dataclass(frozen=True)
class RegistrationConflict:
    conflict_type: str
    expected_value: str | None
    observed_value: str | None
    observed_at: str
    http_status: int


@dataclass(frozen=True)
class RegistrationFields:
    created: str | None
    updated: str | None
    segment: SegmentParts
    score: int


@dataclass(frozen=True)
class TerminalRegistration:
    work: PlayerWork
    status: int
    observed_at: str
    http_status: int
    attempts: int
    fields: RegistrationFields | None
    conflicts: tuple[RegistrationConflict, ...]


@dataclass(frozen=True)
class EnrichmentSummary:
    dry_run: bool
    requested_scope: str
    ltes_selected: int
    intended_rows: int
    terminal_before: int
    pending_at_start: int
    terminal_completions: int
    found: int
    absent_or_incomplete: int
    requests_attempted: int
    conflicts: int
    ltes_completed: int
    limit_reached: bool


LogCallback = Callable[[str, str, bool], None]
Clock = Callable[[], datetime]
AsyncSleep = Callable[[float], Awaitable[object]]


class GlobalRequestGate:
    """Space request starts globally and honor coordinated pauses."""

    def __init__(
        self,
        requests_per_second: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleeper: AsyncSleep = asyncio.sleep,
    ) -> None:
        self._interval = 1.0 / requests_per_second
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._lock = asyncio.Lock()
        self._next_start = 0.0
        self._paused_until = 0.0

    async def wait(self) -> None:
        while True:
            async with self._lock:
                now = self._monotonic()
                earliest = max(self._next_start, self._paused_until)
                if now >= earliest:
                    self._next_start = now + self._interval
                    return
                delay = earliest - now
            await self._sleeper(delay)

    async def pause(self, seconds: float) -> None:
        async with self._lock:
            self._paused_until = max(
                self._paused_until,
                self._monotonic() + seconds,
            )


async def enrich_registration(
    connection: sqlite3.Connection,
    *,
    database_path: Path,
    api_base_url: str,
    api_token: str,
    policy: EnrichmentPolicy,
    lte_guid: str | None,
    all_ltes: bool,
    limit: int | None,
    dry_run: bool,
    client: httpx.AsyncClient | None = None,
    clock: Clock = utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleeper: AsyncSleep = asyncio.sleep,
    log: LogCallback | None = None,
) -> EnrichmentSummary:
    """Enrich one explicit LTE or the explicit all-LTE snapshot."""

    policy.validate()
    if bool(lte_guid) == all_ltes:
        raise ValueError("select exactly one of lte_guid or all_ltes")
    if limit is not None and limit <= 0:
        raise ValueError("limit must be a positive terminal-completion count")
    if not api_token.strip():
        raise ValueError("API token must not be empty")
    logger = log or (lambda event, message, error: None)

    targets = _select_targets(connection, lte_guid=lte_guid)
    intended_rows = sum(target.intended_rows for target in targets)
    pending_at_start = sum(target.pending_rows for target in targets)
    terminal_before = intended_rows - pending_at_start
    scope = lte_guid if lte_guid is not None else "all"

    if not targets:
        return EnrichmentSummary(
            dry_run=dry_run,
            requested_scope=scope,
            ltes_selected=0,
            intended_rows=0,
            terminal_before=0,
            pending_at_start=0,
            terminal_completions=0,
            found=0,
            absent_or_incomplete=0,
            requests_attempted=0,
            conflicts=0,
            ltes_completed=0,
            limit_reached=False,
        )

    with enrichment_process_lock(database_path):
        if not dry_run:
            _queue_never_started_targets(connection, targets)

        gate = GlobalRequestGate(
            policy.requests_per_second,
            monotonic=monotonic,
            sleeper=sleeper,
        )
        owned_client = client is None
        active_client = client or httpx.AsyncClient(
            headers={
                "_token": api_token,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "User-Agent": "adcom-leaderboard-archiver/0.0.1",
            },
            timeout=httpx.Timeout(policy.timeout_seconds),
            limits=httpx.Limits(
                max_connections=policy.concurrency,
                max_keepalive_connections=policy.concurrency,
            ),
        )

        completed = found = absent = request_count = conflict_count = 0
        ltes_completed = 0
        limit_reached = False
        try:
            for target in targets:
                if limit is not None and completed >= limit:
                    limit_reached = True
                    break
                remaining_limit = None if limit is None else limit - completed
                result = await _process_lte(
                    connection,
                    target=target,
                    client=active_client,
                    api_base_url=api_base_url,
                    policy=policy,
                    gate=gate,
                    limit=remaining_limit,
                    dry_run=dry_run,
                    clock=clock,
                    sleeper=sleeper,
                    logger=logger,
                )
                completed += result.terminal_completions
                found += result.found
                absent += result.absent_or_incomplete
                request_count += result.requests_attempted
                conflict_count += result.conflicts
                ltes_completed += result.ltes_completed
                if result.limit_reached:
                    limit_reached = True
                    break
        finally:
            if owned_client:
                await active_client.aclose()

    return EnrichmentSummary(
        dry_run=dry_run,
        requested_scope=scope,
        ltes_selected=len(targets),
        intended_rows=intended_rows,
        terminal_before=terminal_before,
        pending_at_start=pending_at_start,
        terminal_completions=completed,
        found=found,
        absent_or_incomplete=absent,
        requests_attempted=request_count,
        conflicts=conflict_count,
        ltes_completed=ltes_completed,
        limit_reached=limit_reached,
    )


async def _process_lte(
    connection: sqlite3.Connection,
    *,
    target: TargetLte,
    client: httpx.AsyncClient,
    api_base_url: str,
    policy: EnrichmentPolicy,
    gate: GlobalRequestGate,
    limit: int | None,
    dry_run: bool,
    clock: Clock,
    sleeper: AsyncSleep,
    logger: LogCallback,
) -> EnrichmentSummary:
    if not dry_run:
        _enter_lte_in_progress(connection, target.lte_key, clock())

    buffer: list[TerminalRegistration] = []
    completed = found = absent = requests = conflicts = 0
    last_player_id: str | None = None
    limit_reached = False

    try:
        while limit is None or completed < limit:
            wave_size = policy.concurrency
            if limit is not None:
                wave_size = min(wave_size, limit - completed)
            work = _next_player_wave(
                connection,
                target=target,
                after_player_id=last_player_id,
                limit=wave_size,
            )
            if not work:
                break
            last_player_id = work[-1].player_id
            tasks = [
                asyncio.create_task(
                    _request_terminal_registration(
                        item,
                        client=client,
                        api_base_url=api_base_url,
                        policy=policy,
                        gate=gate,
                        clock=clock,
                        sleeper=sleeper,
                        logger=logger,
                    )
                )
                for item in work
            ]
            try:
                wave_results = await asyncio.gather(
                    *tasks,
                    return_exceptions=True,
                )
            except asyncio.CancelledError:
                for task in tasks:
                    if task.done() and not task.cancelled() and task.exception() is None:
                        buffer.append(task.result())
                raise

            fatal: BaseException | None = None
            for result in wave_results:
                if isinstance(result, BaseException):
                    fatal = fatal or result
                    continue
                buffer.append(result)
                completed += 1
                requests += result.attempts
                conflicts += len(result.conflicts)
                if result.status == 1:
                    found += 1
                else:
                    absent += 1
                _log_terminal_issues(result, logger)

            if fatal is not None:
                if not dry_run and buffer:
                    _commit_results(connection, target, buffer)
                    buffer.clear()
                message = f"{type(fatal).__name__}: {fatal}"
                if not dry_run:
                    _record_lte_error(connection, target.lte_key, message, clock())
                raise EnrichmentCommandError(message) from fatal

            while len(buffer) >= COMMIT_BATCH_SIZE:
                if not dry_run:
                    _commit_results(
                        connection,
                        target,
                        buffer[:COMMIT_BATCH_SIZE],
                    )
                del buffer[:COMMIT_BATCH_SIZE]
                logger(
                    "registration_enrichment_progress",
                    (
                        f"lteGuid={target.lte_guid} terminalCompletions={completed} "
                        f"pendingAtStart={target.pending_rows} requests={requests}"
                    ),
                    False,
                )

        if buffer and not dry_run:
            _commit_results(connection, target, buffer)
            buffer.clear()

    except asyncio.CancelledError:
        if buffer and not dry_run:
            _commit_results(connection, target, buffer)
        raise

    pending_after = (
        max(target.pending_rows - completed, 0)
        if dry_run
        else _pending_count(connection, target.lte_key)
    )
    lte_completed = 0
    if pending_after == 0:
        lte_completed = 1
        if not dry_run:
            _complete_lte(connection, target.lte_key, clock())
    elif limit is not None and completed >= limit:
        limit_reached = True

    return EnrichmentSummary(
        dry_run=dry_run,
        requested_scope=target.lte_guid,
        ltes_selected=1,
        intended_rows=target.intended_rows,
        terminal_before=target.intended_rows - target.pending_rows,
        pending_at_start=target.pending_rows,
        terminal_completions=completed,
        found=found,
        absent_or_incomplete=absent,
        requests_attempted=requests,
        conflicts=conflicts,
        ltes_completed=lte_completed,
        limit_reached=limit_reached,
    )


async def _request_terminal_registration(
    work: PlayerWork,
    *,
    client: httpx.AsyncClient,
    api_base_url: str,
    policy: EnrichmentPolicy,
    gate: GlobalRequestGate,
    clock: Clock,
    sleeper: AsyncSleep,
    logger: LogCallback,
) -> TerminalRegistration:
    url = build_registration_url(api_base_url, work.lte_guid, work.player_id)
    for attempt in (1, 2):
        await gate.wait()
        try:
            response = await client.get(url)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt == 2:
                raise EnrichmentFatalError(
                    _failure_message(work, attempt, type(exc).__name__)
                ) from exc
            logger(
                "registration_transient_retry",
                _failure_message(work, attempt, type(exc).__name__),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue

        observed_at = format_timestamp(clock())
        status = response.status_code
        if status == 404:
            if attempt == 1:
                logger(
                    "registration_absence_retry",
                    _failure_message(work, attempt, "HTTP 404"),
                    True,
                )
                await sleeper(policy.absence_retry_delay_seconds)
                continue
            conflict = RegistrationConflict(
                "registration404", None, None, observed_at, 404
            )
            return TerminalRegistration(
                work, 2, observed_at, 404, attempt, None, (conflict,)
            )

        if status == 429:
            if attempt == 2:
                raise EnrichmentFatalError(
                    _failure_message(work, attempt, "HTTP 429")
                )
            logger(
                "registration_rate_limit_retry",
                _failure_message(work, attempt, "HTTP 429"),
                True,
            )
            await gate.pause(policy.rate_limit_retry_delay_seconds)
            continue

        if status >= 500:
            if attempt == 2:
                raise EnrichmentFatalError(
                    _failure_message(work, attempt, f"HTTP {status}")
                )
            logger(
                "registration_transient_retry",
                _failure_message(work, attempt, f"HTTP {status}"),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue

        if status != 200:
            raise EnrichmentFatalError(
                _failure_message(work, attempt, f"terminal HTTP {status}")
            )

        try:
            payload = response.json()
            data = _registration_data(payload, work)
        except (ValueError, TypeError, KeyError) as exc:
            if attempt == 2:
                raise EnrichmentFatalError(
                    _failure_message(work, attempt, f"malformed response: {exc}")
                ) from exc
            logger(
                "registration_malformed_retry",
                _failure_message(work, attempt, f"malformed response: {exc}"),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue

        if data is None:
            if attempt == 1:
                logger(
                    "registration_absence_retry",
                    _failure_message(work, attempt, "data is null"),
                    True,
                )
                await sleeper(policy.absence_retry_delay_seconds)
                continue
            conflict = RegistrationConflict(
                "registrationNull", None, None, observed_at, 200
            )
            return TerminalRegistration(
                work, 2, observed_at, 200, attempt, None, (conflict,)
            )

        fields, timestamp_missing = data
        conflicts = list(_field_conflicts(work, fields, observed_at))
        if timestamp_missing:
            if attempt == 1:
                logger(
                    "registration_absence_retry",
                    _failure_message(work, attempt, "registration timestamp missing"),
                    True,
                )
                await sleeper(policy.absence_retry_delay_seconds)
                continue
            conflicts.append(
                RegistrationConflict(
                    "registrationTimestampMissing",
                    None,
                    None,
                    observed_at,
                    200,
                )
            )
            return TerminalRegistration(
                work,
                2,
                observed_at,
                200,
                attempt,
                fields,
                tuple(conflicts),
            )

        return TerminalRegistration(
            work,
            1,
            observed_at,
            200,
            attempt,
            fields,
            tuple(conflicts),
        )

    raise AssertionError("two-attempt loop did not return or raise")


def _registration_data(
    payload: object,
    work: PlayerWork,
) -> tuple[RegistrationFields, bool] | None:
    if not isinstance(payload, dict) or "data" not in payload:
        raise ValueError("top-level object must contain data")
    data = payload["data"]
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("data must be an object or null")
    if "score" not in data or "segmentId" not in data:
        raise ValueError("registration data is missing score or segmentId")

    score = _integral_score(data["score"], "registration score")
    segment_value = data["segmentId"]
    if segment_value is not None and not isinstance(segment_value, str):
        raise ValueError("registration segmentId must be a string or null")
    segment = parse_segment(segment_value, work.lte_name)

    created = _optional_registration_timestamp(data.get("created"), "created")
    updated = _optional_registration_timestamp(data.get("updated"), "updated")
    return (
        RegistrationFields(created, updated, segment, score),
        created is None or updated is None,
    )


def _optional_registration_timestamp(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"registration {field} must be a timestamp or null")
    return format_timestamp(parse_timestamp(value))


def _integral_score(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be an integer")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"{label} must be an integer")
    return int(value)


def _field_conflicts(
    work: PlayerWork,
    fields: RegistrationFields,
    observed_at: str,
) -> Iterator[RegistrationConflict]:
    expected_score = _integral_score(work.score, "canonical score")
    if expected_score != fields.score:
        yield RegistrationConflict(
            "scoreMismatch",
            str(expected_score),
            str(fields.score),
            observed_at,
            200,
        )
    if work.method in {CSV_OLD_METHOD, MISSING_ARCHIVED_METHOD} and (
        work.segment_id != fields.segment.segment_id
    ):
        yield RegistrationConflict(
            "segmentMismatch",
            work.segment_id,
            fields.segment.segment_id,
            observed_at,
            200,
        )


def _select_targets(
    connection: sqlite3.Connection,
    *,
    lte_guid: str | None,
) -> list[TargetLte]:
    method_placeholders = ",".join("?" for _ in ELIGIBLE_METHODS)
    parameters: list[object] = list(ELIGIBLE_METHODS)
    guid_clause = ""
    if lte_guid is not None:
        row = connection.execute(
            "SELECT ingestMethod, ingestProcessStatus FROM lte WHERE lteGuid = ?",
            (lte_guid,),
        ).fetchone()
        if row is None:
            raise EnrichmentCommandError(f"LTE GUID is not scheduled: {lte_guid}")
        if row["ingestMethod"] not in ELIGIBLE_METHODS:
            raise EnrichmentCommandError(
                f"LTE {lte_guid} does not use a registration-enrichment method"
            )
        if row["ingestProcessStatus"] != "complete":
            raise EnrichmentCommandError(
                f"LTE {lte_guid} ingest process is not complete"
            )
        guid_clause = "AND lte.lteGuid = ?"
        parameters.append(lte_guid)

    rows = connection.execute(
        f"""
        SELECT
            lte.lteKey,
            lte.lteGuid,
            lte.lteName,
            lte.lteDateFrom,
            lte.ingestMethod,
            COUNT(player.playerId) AS intendedRows,
            SUM(CASE WHEN player.lteRegistrationStatus = 0 THEN 1 ELSE 0 END)
                AS pendingRows
        FROM lte
        JOIN lte_player AS player ON player.lteKey = lte.lteKey
        WHERE lte.ingestMethod IN ({method_placeholders})
          AND lte.ingestProcessStatus = 'complete'
          {guid_clause}
        GROUP BY lte.lteKey
        HAVING pendingRows > 0
        ORDER BY lte.lteDateFrom, lte.lteKey
        """,
        parameters,
    ).fetchall()
    return [
        TargetLte(
            row["lteKey"],
            row["lteGuid"],
            row["lteName"],
            row["lteDateFrom"],
            row["ingestMethod"],
            row["intendedRows"],
            row["pendingRows"],
        )
        for row in rows
    ]


def _queue_never_started_targets(
    connection: sqlite3.Connection,
    targets: Sequence[TargetLte],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.executemany(
            """
            UPDATE lte
            SET ingestEnrichmentStatus = 'queued'
            WHERE lteKey = ?
              AND ingestEnrichmentStatus IS NULL
            """,
            ((target.lte_key,) for target in targets),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _enter_lte_in_progress(
    connection: sqlite3.Connection,
    lte_key: int,
    started_at: datetime,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(
            """
            UPDATE lte
            SET ingestEnrichmentStatus = 'inProgress',
                ingestEnrichmentDateStart = coalesce(
                    ingestEnrichmentDateStart, ?
                ),
                ingestEnrichmentDateFinish = NULL
            WHERE lteKey = ?
              AND ingestEnrichmentStatus IN (
                  'queued', 'inProgress', 'error'
              )
            """,
            (format_timestamp(started_at), lte_key),
        )
        if cursor.rowcount != 1:
            raise EnrichmentCommandError(
                "could not enter LTE enrichment in-progress state"
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _next_player_wave(
    connection: sqlite3.Connection,
    *,
    target: TargetLte,
    after_player_id: str | None,
    limit: int,
) -> list[PlayerWork]:
    rows = connection.execute(
        """
        SELECT playerId, score, segmentId
        FROM lte_player
        WHERE lteKey = ?
          AND lteRegistrationStatus = 0
          AND (? IS NULL OR playerId > ?)
        ORDER BY playerId
        LIMIT ?
        """,
        (target.lte_key, after_player_id, after_player_id, limit),
    ).fetchall()
    return [
        PlayerWork(
            target.lte_key,
            target.lte_guid,
            target.lte_name,
            target.method,
            row["playerId"],
            row["score"],
            row["segmentId"],
        )
        for row in rows
    ]


def _commit_results(
    connection: sqlite3.Connection,
    target: TargetLte,
    results: Sequence[TerminalRegistration],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        for result in results:
            fields = result.fields
            if target.method == CSV_OLD_METHOD:
                cursor = connection.execute(
                    """
                    UPDATE lte_player
                    SET lteRegistrationCreated = ?,
                        lteRegistrationUpdated = ?,
                        lteRegistrationStatus = ?,
                        lteRegistrationObservedAt = ?
                    WHERE lteKey = ?
                      AND playerId = ?
                      AND lteRegistrationStatus = 0
                    """,
                    (
                        fields.created if fields else None,
                        fields.updated if fields else None,
                        result.status,
                        result.observed_at,
                        result.work.lte_key,
                        result.work.player_id,
                    ),
                )
            elif target.method == MISSING_ARCHIVED_METHOD:
                segment_mismatch = any(
                    conflict.conflict_type == "segmentMismatch"
                    for conflict in result.conflicts
                )
                if fields is None:
                    cursor = connection.execute(
                        """
                        UPDATE lte_player
                        SET lteRegistrationCreated = NULL,
                            lteRegistrationUpdated = NULL,
                            lteRegistrationStatus = ?,
                            lteRegistrationObservedAt = ?
                        WHERE lteKey = ?
                          AND playerId = ?
                          AND lteRegistrationStatus = 0
                        """,
                        (
                            result.status,
                            result.observed_at,
                            result.work.lte_key,
                            result.work.player_id,
                        ),
                    )
                else:
                    cursor = connection.execute(
                        """
                        UPDATE lte_player
                        SET lteRegistrationCreated = ?,
                            lteRegistrationUpdated = ?,
                            segmentId = ?,
                            segmentCategory = ?,
                            segmentNumber = ?,
                            segmentPositionReported = CASE
                                WHEN ? THEN NULL
                                ELSE segmentPositionReported
                            END,
                            lteRegistrationStatus = ?,
                            lteRegistrationObservedAt = ?
                        WHERE lteKey = ?
                          AND playerId = ?
                          AND lteRegistrationStatus = 0
                        """,
                        (
                            fields.created,
                            fields.updated,
                            fields.segment.segment_id,
                            fields.segment.category,
                            fields.segment.number,
                            segment_mismatch,
                            result.status,
                            result.observed_at,
                            result.work.lte_key,
                            result.work.player_id,
                        ),
                    )
            else:
                cursor = connection.execute(
                    """
                    UPDATE lte_player
                    SET lteRegistrationCreated = ?,
                        lteRegistrationUpdated = ?,
                        segmentId = ?,
                        segmentCategory = ?,
                        segmentNumber = ?,
                        lteRegistrationStatus = ?,
                        lteRegistrationObservedAt = ?
                    WHERE lteKey = ?
                      AND playerId = ?
                      AND lteRegistrationStatus = 0
                    """,
                    (
                        fields.created if fields else None,
                        fields.updated if fields else None,
                        fields.segment.segment_id if fields else None,
                        fields.segment.category if fields else None,
                        fields.segment.number if fields else None,
                        result.status,
                        result.observed_at,
                        result.work.lte_key,
                        result.work.player_id,
                    ),
                )
            if cursor.rowcount != 1:
                raise EnrichmentCommandError(
                    "registration row changed concurrently before commit: "
                    f"lteGuid={result.work.lte_guid} "
                    f"playerId={result.work.player_id}"
                )
            connection.executemany(
                """
                INSERT INTO lte_registration_conflict (
                    lteKey, playerId, conflictType, expectedValue,
                    observedValue, observedAt, httpStatus
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        result.work.lte_key,
                        result.work.player_id,
                        conflict.conflict_type,
                        conflict.expected_value,
                        conflict.observed_value,
                        conflict.observed_at,
                        conflict.http_status,
                    )
                    for conflict in result.conflicts
                ),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _pending_count(connection: sqlite3.Connection, lte_key: int) -> int:
    return connection.execute(
        """
        SELECT COUNT(*) FROM lte_player
        WHERE lteKey = ? AND lteRegistrationStatus = 0
        """,
        (lte_key,),
    ).fetchone()[0]


def _complete_lte(
    connection: sqlite3.Connection,
    lte_key: int,
    completed_at: datetime,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(
            """
            UPDATE lte
            SET ingestEnrichmentStatus = 'complete',
                ingestEnrichmentDateFinish = ?
            WHERE lteKey = ?
              AND ingestEnrichmentStatus = 'inProgress'
              AND NOT EXISTS (
                  SELECT 1 FROM lte_player
                  WHERE lte_player.lteKey = lte.lteKey
                    AND lteRegistrationStatus = 0
              )
            """,
            (format_timestamp(completed_at), lte_key),
        )
        if cursor.rowcount != 1:
            raise EnrichmentCommandError("could not complete LTE enrichment state")
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _record_lte_error(
    connection: sqlite3.Connection,
    lte_key: int,
    message: str,
    failed_at: datetime,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            """
            UPDATE lte
            SET ingestEnrichmentStatus = 'error',
                ingestEnrichmentDateFinish = ?,
                ingestEnrichmentLastError = ?
            WHERE lteKey = ?
              AND ingestEnrichmentStatus = 'inProgress'
            """,
            (format_timestamp(failed_at), message, lte_key),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _log_terminal_issues(
    result: TerminalRegistration,
    logger: LogCallback,
) -> None:
    for conflict in result.conflicts:
        logger(
            "registration_conflict",
            (
                f"lteGuid={result.work.lte_guid} playerId={result.work.player_id} "
                f"conflictType={conflict.conflict_type} "
                f"expected={conflict.expected_value!r} "
                f"observed={conflict.observed_value!r} "
                f"httpStatus={conflict.http_status}"
            ),
            True,
        )


def _failure_message(work: PlayerWork, attempt: int, detail: str) -> str:
    return (
        f"lteGuid={work.lte_guid} playerId={work.player_id} "
        f"attempt={attempt} error={detail}"
    )


@contextmanager
def enrichment_process_lock(database_path: Path) -> Iterator[None]:
    lock_path = database_path.absolute().with_name(
        database_path.name + ".enrichment.lock"
    )
    try:
        lock_file = lock_path.open("a+b")
    except OSError as exc:
        raise EnrichmentCommandError(
            f"could not open enrichment process lock {lock_path}: {exc}"
        ) from exc
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise EnrichmentCommandError(
                f"another enrichment process holds {lock_path}"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()
