"""Continual schedule-driven capture to durable gzip artifacts."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, Mapping

from adcom_archive.api import ApiError, TransientApiError
from adcom_archive.capture import (
    AllAnchorsUnavailable,
    CaptureDeadlineReached,
    CaptureError,
    CaptureResult,
    ExistingArtifactError,
    capture_with_retries,
)
from adcom_archive.database import DatabaseError, connect_database
from adcom_archive.models import LteSchedule, ScheduleSyncResult
from adcom_archive.schedule import (
    ScheduleError,
    SchedulePair,
    load_schedule_records,
    refresh_schedule,
    select_schedule_pair,
)
from adcom_archive.timestamps import format_timestamp, utc_now


POLL_INTERVAL_SECONDS = 30.0
SCHEDULE_REFRESH_SECONDS = 60.0 * 60.0
SCHEDULE_RETRY_SECONDS = 5.0 * 60.0

SchedulerLog = Callable[[str, Mapping[str, object], bool], None]
RefreshOperation = Callable[..., ScheduleSyncResult]
CaptureOperation = Callable[..., CaptureResult]


class ScheduledCaptureError(RuntimeError):
    """The continual capture process cannot safely keep running."""


class ScheduledCaptureInterrupted(BaseException):
    """SIGTERM requested an intentional scheduler shutdown."""


def run_scheduled_capture(
    *,
    database_path: Path,
    output_directory: Path,
    api_base_url: str,
    api_token: str,
    timeout_seconds: float,
    player_ids: tuple[str, ...],
    capture_retry_delay_seconds: float,
    wall_clock: Callable[[], datetime] = utc_now,
    monotonic_clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    refresh_operation: RefreshOperation = refresh_schedule,
    capture_operation: CaptureOperation = capture_with_retries,
    logger: SchedulerLog | None = None,
    install_signal_handlers: bool = True,
) -> None:
    """Run until interrupted or a serious process-level failure occurs."""

    database_path = database_path.absolute()
    output_directory = output_directory.expanduser().absolute()
    _validate_output_directory(output_directory)
    active_logger = logger or emit_scheduled_log

    with scheduled_capture_process_lock(database_path):
        connection = connect_database(database_path)
        try:
            signal_context = (
                scheduled_capture_signal_handlers()
                if install_signal_handlers
                else _empty_context()
            )
            with signal_context:
                active_logger(
                    "scheduled_capture_started",
                    {
                        "databasePath": str(database_path),
                        "outputDirectory": str(output_directory),
                        "pollIntervalSeconds": POLL_INTERVAL_SECONDS,
                        "scheduleRefreshSeconds": SCHEDULE_REFRESH_SECONDS,
                        "scheduleRetrySeconds": SCHEDULE_RETRY_SECONDS,
                    },
                    False,
                )
                _run_loop(
                    connection=connection,
                    output_directory=output_directory,
                    api_base_url=api_base_url,
                    api_token=api_token,
                    timeout_seconds=timeout_seconds,
                    player_ids=player_ids,
                    capture_retry_delay_seconds=capture_retry_delay_seconds,
                    wall_clock=wall_clock,
                    monotonic_clock=monotonic_clock,
                    sleeper=sleeper,
                    refresh_operation=refresh_operation,
                    capture_operation=capture_operation,
                    logger=active_logger,
                )
        finally:
            connection.close()


def _run_loop(
    *,
    connection: sqlite3.Connection,
    output_directory: Path,
    api_base_url: str,
    api_token: str,
    timeout_seconds: float,
    player_ids: tuple[str, ...],
    capture_retry_delay_seconds: float,
    wall_clock: Callable[[], datetime],
    monotonic_clock: Callable[[], float],
    sleeper: Callable[[float], None],
    refresh_operation: RefreshOperation,
    capture_operation: CaptureOperation,
    logger: SchedulerLog,
) -> None:
    next_refresh_at = monotonic_clock()
    refresh_retry_pending = False
    completed: dict[str, datetime] = {}
    terminal: dict[str, datetime] = {}
    last_plan: tuple[str, datetime, datetime] | None = None

    while True:
        now = wall_clock()
        monotonic_now = monotonic_clock()
        _prune_capture_state(
            now=now,
            completed=completed,
            terminal=terminal,
            logger=logger,
        )
        excluded = frozenset(completed) | frozenset(terminal)

        records = _read_schedule(connection)
        pair: SchedulePair | None
        local_error: ScheduleError | None = None
        try:
            pair = select_schedule_pair(
                records,
                now=now,
                excluded_guids=excluded,
            )
        except ScheduleError as exc:
            pair = None
            local_error = exc
            if not refresh_retry_pending:
                next_refresh_at = min(next_refresh_at, monotonic_now)

        if pair is not None and pair.date_to <= now < pair.successor_date_from:
            _validate_output_directory(output_directory)
            # TODO(Stage 5 follow-up): mark this LTE ingest process in progress.
            try:
                result = capture_operation(
                    lte_guid=pair.lte_guid,
                    player_ids=player_ids,
                    retry_until=pair.successor_date_from,
                    retry_delay_seconds=capture_retry_delay_seconds,
                    log=lambda event, message: logger(
                        event,
                        {"lteGuid": pair.lte_guid, "message": message},
                        True,
                    ),
                    retry_clock=wall_clock,
                    sleeper=sleeper,
                    api_token=api_token,
                    output_directory=output_directory,
                    api_base_url=api_base_url,
                    timeout_seconds=timeout_seconds,
                    clock=wall_clock,
                )
            except (
                AllAnchorsUnavailable,
                CaptureDeadlineReached,
                ExistingArtifactError,
            ) as exc:
                # TODO(Stage 5 follow-up): persist this terminal LTE capture error.
                terminal[pair.lte_guid] = pair.successor_date_from
                logger(
                    "scheduled_capture_terminal",
                    {
                        "lteGuid": pair.lte_guid,
                        "successorDateFrom": format_timestamp(
                            pair.successor_date_from
                        ),
                        "failureCategory": type(exc).__name__,
                        "error": str(exc),
                    },
                    True,
                )
            except CaptureError as exc:
                # TODO(Stage 5 follow-up): persist this terminal LTE capture error.
                logger(
                    "scheduled_capture_global_failure",
                    {
                        "lteGuid": pair.lte_guid,
                        "failureCategory": type(exc).__name__,
                        "error": str(exc),
                    },
                    True,
                )
                raise
            else:
                completed[pair.lte_guid] = pair.successor_date_from
                # TODO(Stage 5 follow-up): ingest the validated capture and complete the LTE.
                _log_capture_result(
                    result=result,
                    pair=pair,
                    logger=logger,
                )
            continue

        refresh_is_due = monotonic_now >= next_refresh_at
        refresh_would_cross_capture = (
            pair is not None
            and now < pair.date_to
            and (pair.date_to - now).total_seconds() <= timeout_seconds
        )
        if refresh_is_due and not refresh_would_cross_capture:
            forced_refresh = local_error is not None
            try:
                result = refresh_operation(
                    connection,
                    api_base_url=api_base_url,
                    api_token=api_token,
                    timeout_seconds=timeout_seconds,
                    dry_run=False,
                    now=now,
                )
            except TransientApiError as exc:
                refresh_retry_pending = True
                next_refresh_at = monotonic_clock() + SCHEDULE_RETRY_SECONDS
                logger(
                    "schedule_refresh_transient_failure",
                    {
                        "error": str(exc),
                        "retrySeconds": SCHEDULE_RETRY_SECONDS,
                        "usingStoredSchedule": local_error is None,
                    },
                    True,
                )
            except (ApiError, DatabaseError, ScheduleError) as exc:
                logger(
                    "schedule_refresh_global_failure",
                    {
                        "failureCategory": type(exc).__name__,
                        "error": str(exc),
                    },
                    True,
                )
                raise
            else:
                refresh_retry_pending = False
                next_refresh_at = monotonic_clock() + SCHEDULE_REFRESH_SECONDS
                logger(
                    "schedule_refresh_complete",
                    {
                        "inserted": result.inserted,
                        "updated": result.updated,
                        "unchanged": result.unchanged,
                        "nextRefreshSeconds": SCHEDULE_REFRESH_SECONDS,
                    },
                    False,
                )
                if forced_refresh:
                    select_schedule_pair(
                        _read_schedule(connection),
                        now=wall_clock(),
                        excluded_guids=(frozenset(completed) | frozenset(terminal)),
                    )
            continue

        if pair is not None:
            plan = (pair.lte_guid, pair.date_to, pair.successor_date_from)
            if plan != last_plan:
                logger(
                    "scheduled_capture_planned",
                    {
                        "lteGuid": pair.lte_guid,
                        "lteDateTo": format_timestamp(pair.date_to),
                        "successorDateFrom": format_timestamp(
                            pair.successor_date_from
                        ),
                    },
                    False,
                )
                last_plan = plan
        elif local_error is not None and not refresh_retry_pending:
            raise local_error

        sleep_seconds = _next_sleep_seconds(
            now=now,
            monotonic_now=monotonic_now,
            next_refresh_at=next_refresh_at,
            pair=pair,
            terminal=terminal,
            include_refresh_deadline=not refresh_would_cross_capture,
        )
        sleeper(sleep_seconds)


def _read_schedule(
    connection: sqlite3.Connection,
) -> tuple[LteSchedule, ...]:
    try:
        return load_schedule_records(connection)
    except sqlite3.Error as exc:
        raise DatabaseError(f"could not read scheduled LTEs: {exc}") from exc


def _prune_capture_state(
    *,
    now: datetime,
    completed: dict[str, datetime],
    terminal: dict[str, datetime],
    logger: SchedulerLog,
) -> None:
    for lte_guid, deadline in tuple(completed.items()):
        if now >= deadline:
            del completed[lte_guid]
    for lte_guid, deadline in tuple(terminal.items()):
        if now < deadline:
            continue
        logger(
            "scheduled_capture_missed",
            {
                "lteGuid": lte_guid,
                "successorDateFrom": format_timestamp(deadline),
            },
            True,
        )
        del terminal[lte_guid]


def _next_sleep_seconds(
    *,
    now: datetime,
    monotonic_now: float,
    next_refresh_at: float,
    pair: SchedulePair | None,
    terminal: Mapping[str, datetime],
    include_refresh_deadline: bool,
) -> float:
    candidates = [POLL_INTERVAL_SECONDS]
    if include_refresh_deadline:
        candidates.append(max(0.0, next_refresh_at - monotonic_now))
    if pair is not None and now < pair.date_to:
        candidates.append(max(0.0, (pair.date_to - now).total_seconds()))
    for deadline in terminal.values():
        if now < deadline:
            candidates.append(max(0.0, (deadline - now).total_seconds()))
    return min(candidates)


def _log_capture_result(
    *,
    result: CaptureResult,
    pair: SchedulePair,
    logger: SchedulerLog,
) -> None:
    fields: dict[str, object] = {
        "lteGuid": pair.lte_guid,
        "artifactPath": str(result.artifact_path),
        "sha256": result.sha256,
        "playerCount": result.player_count,
        "successorDateFrom": format_timestamp(pair.successor_date_from),
        "alreadyExisted": result.already_existed,
    }
    if result.already_existed:
        fields["timing"] = "unknownExisting"
        logger("scheduled_capture_complete", fields, False)
        return

    on_time = result.response_completed_at < pair.successor_date_from
    fields.update(
        {
            "requestStartedAt": format_timestamp(result.request_started_at),
            "responseCompletedAt": format_timestamp(result.response_completed_at),
            "timing": "onTime" if on_time else "delayed",
        }
    )
    logger("scheduled_capture_complete", fields, not on_time)


def _validate_output_directory(path: Path) -> None:
    if not path.is_dir():
        raise ScheduledCaptureError(
            f"raw capture directory does not exist or is not a directory: {path}"
        )
    if not os.access(path, os.W_OK | os.X_OK):
        raise ScheduledCaptureError(
            f"raw capture directory is not writable by this service user: {path}"
        )


def scheduled_capture_lock_path(database_path: Path) -> Path:
    """The file that the capture service keeps locked while it runs."""

    return database_path.absolute().with_name(
        database_path.name + ".scheduled-capture.lock"
    )


@contextmanager
def scheduled_capture_process_lock(database_path: Path) -> Iterator[None]:
    lock_path = scheduled_capture_lock_path(database_path)
    try:
        lock_file = lock_path.open("a+b")
    except OSError as exc:
        raise ScheduledCaptureError(
            f"could not open scheduled-capture process lock {lock_path}: {exc}"
        ) from exc
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ScheduledCaptureError(
                f"another scheduled-capture process holds {lock_path}"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


@contextmanager
def scheduled_capture_signal_handlers() -> Iterator[None]:
    previous = signal.getsignal(signal.SIGTERM)

    def interrupt(signum: int, frame: object) -> None:
        raise ScheduledCaptureInterrupted()

    installed = False
    try:
        signal.signal(signal.SIGTERM, interrupt)
        installed = True
    except (ValueError, OSError):
        pass
    try:
        yield
    finally:
        if installed:
            signal.signal(signal.SIGTERM, previous)


@contextmanager
def _empty_context() -> Iterator[None]:
    yield


def emit_scheduled_log(
    event: str,
    fields: Mapping[str, object],
    error: bool,
) -> None:
    record = {
        "timestamp": format_timestamp(utc_now()),
        "event": event,
        **fields,
    }
    print(
        json.dumps(record, separators=(",", ":"), sort_keys=True),
        file=sys.stderr if error else sys.stdout,
        flush=True,
    )
