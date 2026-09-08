"""Cumulative cohort management and resumable missing-archive probing."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from adcom_archive.api import build_results_url, validate_identifier
from adcom_archive.jobs.enrich_registration import (
    EnrichmentCommandError,
    EnrichmentPolicy,
    GlobalRequestGate,
    enrichment_process_lock,
)
from adcom_archive.parsers.individual_results import (
    IndividualResult,
    IndividualResultError,
    is_not_found_response,
    parse_individual_result,
)
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now


QUALIFYING_METHODS = (
    "csvOldSchema",
    "csvNewSchema",
    "apiJsonIngest",
    "apiJsonIngestDelayed",
    "apiLive",
    "apiLiveDelayed",
)
MAX_DATABASE_ERROR_LENGTH = 1_000
PROGRESS_BATCH_SIZE = 100


class MissingArchiveCommandError(RuntimeError):
    """The selected missing-archive operation cannot continue safely."""


class MissingArchiveFatalError(RuntimeError):
    """One result request exhausted retries or failed terminally."""

    def __init__(
        self,
        work: "ProbeWork",
        attempts: int,
        detail: str,
        *,
        http_status: int | None = None,
        observed_at: str | None = None,
    ) -> None:
        super().__init__(_failure_message(work, attempts, detail))
        self.work = work
        self.attempts = attempts
        self.http_status = http_status
        self.observed_at = observed_at


@dataclass(frozen=True)
class CohortSyncSummary:
    dry_run: bool
    selection_method: str
    top_centile: float | None
    reason: str | None
    requested_players: int
    existing_players: int
    added_players: int
    cohort_total: int
    pairs_added: int
    targets_reopened: int


@dataclass(frozen=True)
class ProbeTarget:
    lte_key: int
    lte_guid: str
    lte_name: str
    lte_date_to: str
    ingest_method: str | None


@dataclass(frozen=True)
class ProbeWork:
    lte_key: int
    lte_guid: str
    lte_name: str
    player_id: str


@dataclass(frozen=True)
class TerminalProbe:
    work: ProbeWork
    status: str
    observed_at: str
    http_status: int
    attempts: int
    result: IndividualResult | None


@dataclass(frozen=True)
class ProbeSummary:
    dry_run: bool
    requested_scope: str
    targets_selected: int
    intended_pairs: int
    terminal_before: int
    incomplete_at_start: int
    terminal_completions: int
    found: int
    found_excluded: int
    not_found: int
    requests_attempted: int
    ltes_completed: int
    limit_reached: bool


@dataclass(frozen=True)
class MissingArchiveStatus:
    lte_guid: str
    process_status: str | None
    enrichment_status: str | None
    pending: int
    in_progress: int
    not_found: int
    found: int
    found_excluded: int
    error: int
    registrations_pending: int

    @property
    def total(self) -> int:
        return (
            self.pending
            + self.in_progress
            + self.not_found
            + self.found
            + self.found_excluded
            + self.error
        )


Clock = Callable[[], datetime]
AsyncSleep = Callable[[float], Awaitable[object]]
LogCallback = Callable[[str, str, bool], None]


def sync_cohort(
    connection: sqlite3.Connection,
    *,
    database_path: Path,
    top_centile: float | None,
    player_id: str | None,
    player_file: Path | None,
    reason: str | None,
    dry_run: bool,
    clock: Clock = utc_now,
) -> CohortSyncSummary:
    """Add percentile-selected or manual players and cross them with targets."""

    manual = player_id is not None or player_file is not None
    if sum(value is not None for value in (top_centile, player_id, player_file)) > 1:
        raise ValueError("select only one cohort source")
    if not manual and top_centile is None:
        top_centile = 0.01
    if top_centile is not None and not 0.0 < top_centile <= 1.0:
        raise ValueError("topCentile must be greater than zero and at most one")
    if reason is not None:
        if not manual:
            raise ValueError("reason is valid only for manual players")
        if not reason or reason != reason.strip():
            raise ValueError("reason must be nonempty and have no outer whitespace")

    if player_id is not None:
        validate_identifier("player ID", player_id)
        candidates = (player_id,)
    elif player_file is not None:
        candidates = _read_player_file(player_file)
    else:
        candidates = _top_centile_players(connection, top_centile)

    existing_ids = {
        row[0]
        for row in connection.execute(
            "SELECT playerId FROM missing_archived_player"
        )
    }
    new_ids = tuple(value for value in candidates if value not in existing_ids)
    existing_count = len(candidates) - len(new_ids)
    target_count = connection.execute(
        "SELECT COUNT(*) FROM lte WHERE ingestMethod='missingArchived'"
    ).fetchone()[0]
    complete_target_count = connection.execute(
        """
        SELECT COUNT(*) FROM lte
        WHERE ingestMethod='missingArchived'
          AND ingestProcessStatus='complete'
        """
    ).fetchone()[0]
    if dry_run:
        return CohortSyncSummary(
            True,
            "manual" if manual else "topCentile",
            None if manual else top_centile,
            reason,
            len(candidates),
            existing_count,
            len(new_ids),
            len(existing_ids) + len(new_ids),
            len(new_ids) * target_count,
            complete_target_count if new_ids else 0,
        )

    added_at = format_timestamp(clock())
    pairs_added = targets_reopened = 0
    with missing_archive_process_lock(database_path):
        existing_ids = {
            row[0]
            for row in connection.execute(
                "SELECT playerId FROM missing_archived_player"
            )
        }
        new_ids = tuple(value for value in candidates if value not in existing_ids)
        existing_count = len(candidates) - len(new_ids)
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("DROP TABLE IF EXISTS temp.new_missing_archived_player")
            connection.execute(
                "CREATE TEMP TABLE new_missing_archived_player (playerId TEXT PRIMARY KEY) STRICT"
            )
            connection.executemany(
                "INSERT INTO temp.new_missing_archived_player (playerId) VALUES (?)",
                ((value,) for value in new_ids),
            )
            connection.executemany(
                """
                INSERT INTO missing_archived_player (
                    playerId, selectionMethod, topCentile, reason, addedAt
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (
                        value,
                        "manual" if manual else "topCentile",
                        None if manual else top_centile,
                        reason if manual else None,
                        added_at,
                    )
                    for value in new_ids
                ),
            )
            before_pairs = connection.total_changes
            connection.execute(
                """
                INSERT INTO missing_archived_probe (lteKey, playerId, status)
                SELECT lte.lteKey, player.playerId, 'pending'
                FROM lte
                CROSS JOIN temp.new_missing_archived_player AS player
                WHERE lte.ingestMethod = 'missingArchived'
                """
            )
            pairs_added = connection.total_changes - before_pairs
            _reconcile_existing_players(connection, added_at, only_temp_players=True)

            reopened = connection.execute(
                """
                SELECT DISTINCT lte.lteKey
                FROM lte
                JOIN missing_archived_probe AS probe
                  ON probe.lteKey = lte.lteKey
                JOIN temp.new_missing_archived_player AS player
                  ON player.playerId = probe.playerId
                WHERE lte.ingestProcessStatus = 'complete'
                """
            ).fetchall()
            for row in reopened:
                _reopen_completed_process(connection, row["lteKey"])
            targets_reopened = len(reopened)
            connection.execute("DROP TABLE temp.new_missing_archived_player")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    cohort_total = connection.execute(
        "SELECT COUNT(*) FROM missing_archived_player"
    ).fetchone()[0]
    return CohortSyncSummary(
        False,
        "manual" if manual else "topCentile",
        None if manual else top_centile,
        reason,
        len(candidates),
        existing_count,
        len(new_ids),
        cohort_total,
        pairs_added,
        targets_reopened,
    )


async def probe_missing_archive(
    connection: sqlite3.Connection,
    *,
    database_path: Path,
    api_base_url: str,
    api_token: str,
    policy: EnrichmentPolicy,
    lte_guid: str | None,
    all_ltes: bool,
    player_id: str | None,
    limit: int | None,
    dry_run: bool,
    client: httpx.AsyncClient | None = None,
    clock: Clock = utc_now,
    monotonic: Callable[[], float] | None = None,
    sleeper: AsyncSleep = asyncio.sleep,
    log: LogCallback | None = None,
) -> ProbeSummary:
    """Prepare and process one target or every eligible ended target."""

    policy.validate()
    if bool(lte_guid) == all_ltes:
        raise ValueError("select exactly one of lte_guid or all_ltes")
    if limit is not None and limit <= 0:
        raise ValueError("limit must be positive")
    if not api_token.strip():
        raise ValueError("API token must not be empty")
    if player_id is not None:
        validate_identifier("player ID", player_id)
        if connection.execute(
            "SELECT 1 FROM missing_archived_player WHERE playerId=?", (player_id,)
        ).fetchone() is None:
            raise MissingArchiveCommandError(
                f"player is not in the missing-archive cohort: {player_id}"
            )
    if connection.execute(
        "SELECT COUNT(*) FROM missing_archived_player"
    ).fetchone()[0] == 0:
        raise MissingArchiveCommandError("missing-archive cohort is empty")

    targets = _select_probe_targets(
        connection,
        lte_guid=lte_guid,
        all_ltes=all_ltes,
        now=clock(),
    )
    scope = lte_guid if lte_guid is not None else "all"
    intended, terminal_before, incomplete = _scope_counts(
        connection, targets, player_id=player_id
    )

    logger = log or (lambda event, message, error: None)
    lock = missing_archive_process_lock(database_path)
    with lock:
        if not dry_run:
            prepared_at = format_timestamp(clock())
            for target in targets:
                _prepare_target(connection, target, prepared_at)
            intended, terminal_before, incomplete = _scope_counts(
                connection, targets, player_id=player_id
            )

        gate = GlobalRequestGate(
            policy.requests_per_second,
            monotonic=monotonic or time.monotonic,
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
        completed = found = found_excluded = not_found = requests = 0
        ltes_completed = 0
        limit_reached = False
        try:
            for target in targets:
                if limit is not None and completed >= limit:
                    limit_reached = True
                    break
                target_limit = None if limit is None else limit - completed
                target_result = await _process_target(
                    connection,
                    target=target,
                    client=active_client,
                    api_base_url=api_base_url,
                    policy=policy,
                    gate=gate,
                    player_id=player_id,
                    limit=target_limit,
                    dry_run=dry_run,
                    clock=clock,
                    logger=logger,
                )
                completed += target_result.terminal_completions
                found += target_result.found
                found_excluded += target_result.found_excluded
                not_found += target_result.not_found
                requests += target_result.requests_attempted
                ltes_completed += target_result.ltes_completed
                if target_result.limit_reached:
                    limit_reached = True
                    break
        finally:
            if owned_client:
                await active_client.aclose()

    return ProbeSummary(
        dry_run,
        scope,
        len(targets),
        intended,
        terminal_before,
        incomplete,
        completed,
        found,
        found_excluded,
        not_found,
        requests,
        ltes_completed,
        limit_reached,
    )


def missing_archive_status(
    connection: sqlite3.Connection,
    *,
    lte_guid: str | None,
) -> tuple[MissingArchiveStatus, ...]:
    parameters: tuple[object, ...] = ()
    guid_clause = ""
    if lte_guid is not None:
        selected = connection.execute(
            "SELECT ingestMethod FROM lte WHERE lteGuid=?", (lte_guid,)
        ).fetchone()
        if selected is None:
            raise MissingArchiveCommandError(f"LTE GUID is not scheduled: {lte_guid}")
        if selected["ingestMethod"] != "missingArchived":
            raise MissingArchiveCommandError(
                f"LTE is not classified missingArchived: {lte_guid}"
            )
        guid_clause = "AND lte.lteGuid = ?"
        parameters = (lte_guid,)
    rows = connection.execute(
        f"""
        SELECT
            lte.lteGuid,
            lte.ingestProcessStatus,
            lte.ingestEnrichmentStatus,
            SUM(CASE WHEN probe.status='pending' THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN probe.status='inProgress' THEN 1 ELSE 0 END) AS inProgress,
            SUM(CASE WHEN probe.status='notFound' THEN 1 ELSE 0 END) AS notFound,
            SUM(CASE WHEN probe.status='found' THEN 1 ELSE 0 END) AS found,
            SUM(CASE WHEN probe.status='foundExcluded' THEN 1 ELSE 0 END)
                AS foundExcluded,
            SUM(CASE WHEN probe.status='error' THEN 1 ELSE 0 END) AS error,
            COALESCE((
                SELECT COUNT(*) FROM lte_player
                WHERE lte_player.lteKey=lte.lteKey
                  AND lteRegistrationStatus=0
            ), 0) AS registrationsPending
        FROM lte
        LEFT JOIN missing_archived_probe AS probe ON probe.lteKey=lte.lteKey
        WHERE lte.ingestMethod='missingArchived'
          {guid_clause}
        GROUP BY lte.lteKey
        ORDER BY lte.lteDateFrom, lte.lteKey
        """,
        parameters,
    ).fetchall()
    return tuple(
        MissingArchiveStatus(
            row["lteGuid"], row["ingestProcessStatus"],
            row["ingestEnrichmentStatus"], row["pending"] or 0,
            row["inProgress"] or 0, row["notFound"] or 0, row["found"] or 0,
            row["foundExcluded"] or 0, row["error"] or 0,
            row["registrationsPending"],
        )
        for row in rows
    )


async def _process_target(
    connection: sqlite3.Connection,
    *,
    target: ProbeTarget,
    client: httpx.AsyncClient,
    api_base_url: str,
    policy: EnrichmentPolicy,
    gate: GlobalRequestGate,
    player_id: str | None,
    limit: int | None,
    dry_run: bool,
    clock: Clock,
    logger: LogCallback,
) -> ProbeSummary:
    completed = found = found_excluded = not_found = requests = 0
    after_player_id: str | None = None
    limit_reached = False
    next_progress = PROGRESS_BATCH_SIZE
    if not dry_run:
        process_status = connection.execute(
            "SELECT ingestProcessStatus FROM lte WHERE lteKey=?",
            (target.lte_key,),
        ).fetchone()[0]
        if process_status == "complete":
            return ProbeSummary(
                False, target.lte_guid, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, False,
            )
        _enter_process_in_progress(connection, target.lte_key, clock())
    while limit is None or completed < limit:
        wave_size = min(policy.concurrency, next_progress - completed)
        if limit is not None:
            wave_size = min(wave_size, limit - completed)
        work = _next_probe_wave(
            connection,
            target=target,
            player_id=player_id,
            after_player_id=after_player_id,
            limit=wave_size,
            dry_run=dry_run,
        )
        if not work:
            break
        after_player_id = work[-1].player_id
        tasks = [
            asyncio.create_task(
                _request_terminal_probe(
                    connection,
                    item,
                    client=client,
                    api_base_url=api_base_url,
                    policy=policy,
                    gate=gate,
                    dry_run=dry_run,
                    clock=clock,
                    logger=logger,
                )
            )
            for item in work
        ]
        try:
            wave_results = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            if not dry_run:
                for task in tasks:
                    if task.done() and not task.cancelled() and task.exception() is None:
                        _commit_terminal_probe(connection, task.result(), format_timestamp(clock()))
            raise

        failures: list[MissingArchiveFatalError] = []
        for item, result in zip(work, wave_results, strict=True):
            if isinstance(result, MissingArchiveFatalError):
                failures.append(result)
                requests += result.attempts
                continue
            if isinstance(result, BaseException):
                failure = MissingArchiveFatalError(
                    item, 0, f"{type(result).__name__}: {result}"
                )
                failures.append(failure)
                continue
            completed += 1
            requests += result.attempts
            found += result.status == "found"
            found_excluded += result.status == "foundExcluded"
            not_found += result.status == "notFound"
            if not dry_run:
                try:
                    _commit_terminal_probe(
                        connection, result, format_timestamp(clock())
                    )
                except (sqlite3.Error, MissingArchiveCommandError) as exc:
                    failure = MissingArchiveFatalError(
                        result.work,
                        result.attempts,
                        f"canonical commit failed: {type(exc).__name__}: {exc}",
                        http_status=result.http_status,
                        observed_at=result.observed_at,
                    )
                    message = f"{type(failure).__name__}: {failure}"
                    _record_probe_failures(
                        connection,
                        target.lte_key,
                        (failure,),
                        message,
                        format_timestamp(clock()),
                    )
                    raise MissingArchiveCommandError(message) from exc

        if failures:
            message = f"{type(failures[0]).__name__}: {failures[0]}"
            if not dry_run:
                _record_probe_failures(
                    connection, target.lte_key, failures, message, format_timestamp(clock())
                )
            raise MissingArchiveCommandError(message) from failures[0]

        if completed == next_progress:
            logger(
                "missing_archive_progress",
                (
                    f"lteGuid={target.lte_guid} "
                    f"terminalCompletions={completed} requests={requests}"
                ),
                False,
            )
            next_progress += PROGRESS_BATCH_SIZE

    lte_completed = 0
    if not dry_run:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _complete_process_if_ready(
                connection, target.lte_key, format_timestamp(clock())
            ):
                lte_completed = 1
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    else:
        lte_completed = 0
    if limit is not None and completed >= limit and not lte_completed:
        limit_reached = True
    return ProbeSummary(
        dry_run, target.lte_guid, 1, 0, 0, 0, completed, found,
        found_excluded, not_found, requests, lte_completed, limit_reached,
    )


async def _request_terminal_probe(
    connection: sqlite3.Connection,
    work: ProbeWork,
    *,
    client: httpx.AsyncClient,
    api_base_url: str,
    policy: EnrichmentPolicy,
    gate: GlobalRequestGate,
    dry_run: bool,
    clock: Clock,
    logger: LogCallback,
) -> TerminalProbe:
    url = build_results_url(api_base_url, work.lte_guid, work.player_id)
    for attempt in (1, 2):
        await gate.wait()
        if not dry_run:
            _claim_probe_attempt(connection, work, format_timestamp(clock()))
        try:
            response = await client.get(url)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt == 2:
                raise MissingArchiveFatalError(
                    work, attempt, type(exc).__name__
                ) from exc
            logger(
                "missing_archive_transient_retry",
                _failure_message(work, attempt, type(exc).__name__),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue

        observed_at = format_timestamp(clock())
        status = response.status_code
        if status == 404:
            try:
                payload = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise MissingArchiveFatalError(
                    work, attempt, "unexpected HTTP 404 body",
                    http_status=404, observed_at=observed_at,
                ) from exc
            if not is_not_found_response(payload):
                raise MissingArchiveFatalError(
                    work, attempt, "unexpected HTTP 404 response",
                    http_status=404, observed_at=observed_at,
                )
            return TerminalProbe(work, "notFound", observed_at, 404, attempt, None)

        if status == 429:
            if attempt == 2:
                raise MissingArchiveFatalError(
                    work, attempt, "HTTP 429", http_status=429,
                    observed_at=observed_at,
                )
            logger(
                "missing_archive_rate_limit_retry",
                _failure_message(work, attempt, "HTTP 429"),
                True,
            )
            await gate.pause(policy.rate_limit_retry_delay_seconds)
            continue
        if status >= 500:
            if attempt == 2:
                raise MissingArchiveFatalError(
                    work, attempt, f"HTTP {status}", http_status=status,
                    observed_at=observed_at,
                )
            logger(
                "missing_archive_transient_retry",
                _failure_message(work, attempt, f"HTTP {status}"),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue
        if status != 200:
            raise MissingArchiveFatalError(
                work, attempt, f"terminal HTTP {status}", http_status=status,
                observed_at=observed_at,
            )

        try:
            payload = response.json()
            parsed = parse_individual_result(
                payload,
                lte_guid=work.lte_guid,
                lte_name=work.lte_name,
                player_id=work.player_id,
                observed_at=observed_at,
            )
        except (ValueError, TypeError, KeyError, IndividualResultError) as exc:
            if attempt == 2:
                raise MissingArchiveFatalError(
                    work, attempt, f"malformed response: {exc}",
                    http_status=200, observed_at=observed_at,
                ) from exc
            logger(
                "missing_archive_malformed_retry",
                _failure_message(work, attempt, f"malformed response: {exc}"),
                True,
            )
            await gate.pause(policy.transient_retry_delay_seconds)
            continue
        status = "found" if parsed.root == "global" else "foundExcluded"
        return TerminalProbe(work, status, observed_at, 200, attempt, parsed)
    raise AssertionError("two-attempt loop did not return or raise")


def _claim_probe_attempt(
    connection: sqlite3.Connection,
    work: ProbeWork,
    started_at: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(
            """
            UPDATE missing_archived_probe
            SET status='inProgress',
                attemptCount=attemptCount+1,
                lastHttpStatus=NULL,
                lastAttemptStartedAt=?,
                resultsObservedAt=NULL,
                processedAt=NULL
            WHERE lteKey=? AND playerId=?
              AND status IN ('pending', 'inProgress', 'error')
            """,
            (started_at, work.lte_key, work.player_id),
        )
        if cursor.rowcount != 1:
            raise MissingArchiveCommandError(
                "probe changed before request claim: "
                f"lteGuid={work.lte_guid} playerId={work.player_id}"
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _commit_terminal_probe(
    connection: sqlite3.Connection,
    terminal: TerminalProbe,
    processed_at: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        if terminal.status == "found":
            if terminal.result is None:
                raise MissingArchiveCommandError("found probe has no parsed result")
            _insert_or_verify_player(connection, terminal.work, terminal.result)
        cursor = connection.execute(
            """
            UPDATE missing_archived_probe
            SET status=?, lastHttpStatus=?, resultsObservedAt=?,
                processedAt=?
            WHERE lteKey=? AND playerId=?
              AND status IN ('pending', 'inProgress', 'error')
            """,
            (
                terminal.status, terminal.http_status, terminal.observed_at,
                processed_at, terminal.work.lte_key, terminal.work.player_id,
            ),
        )
        if cursor.rowcount != 1:
            raise MissingArchiveCommandError(
                "probe changed before terminal commit: "
                f"lteGuid={terminal.work.lte_guid} playerId={terminal.work.player_id}"
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _insert_or_verify_player(
    connection: sqlite3.Connection,
    work: ProbeWork,
    result: IndividualResult,
) -> None:
    existing = connection.execute(
        "SELECT * FROM lte_player WHERE lteKey=? AND playerId=?",
        (work.lte_key, work.player_id),
    ).fetchone()
    if existing is not None:
        expected = (
            result.position, result.player_count, result.score,
            result.ranked_score, result.segment.segment_id,
            result.segment_position_reported,
        )
        observed = (
            existing["position"], existing["playerCount"], existing["score"],
            existing["rankedScore"], existing["segmentId"],
            existing["segmentPositionReported"],
        )
        if observed != expected:
            raise MissingArchiveCommandError(
                "existing canonical result conflicts with probe: "
                f"lteGuid={work.lte_guid} playerId={work.player_id}"
            )
        return
    connection.execute(
        """
        INSERT INTO lte_player (
            lteKey, playerId, position, playerCount, score, rankedScore,
            playermetaSequence, playermetaAuditCreated,
            playermetaAuditUpdated, playerObservedAt,
            playermetaCustomDataAvatarId, playermetaCustomDataLteRank,
            customDataAccepted, lteRegistrationCreated,
            lteRegistrationUpdated, segmentId, segmentCategory,
            segmentNumber, segmentPositionReported,
            lteRegistrationStatus, lteRegistrationObservedAt
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, NULL, NULL,
            ?, ?, ?, ?, 0, NULL
        )
        """,
        (
            work.lte_key, work.player_id, result.position, result.player_count,
            result.score, result.ranked_score, result.playermeta_sequence,
            result.playermeta_audit_created, result.playermeta_audit_updated,
            result.player_observed_at, result.segment.segment_id,
            result.segment.category, result.segment.number,
            result.segment_position_reported,
        ),
    )


def _record_probe_failures(
    connection: sqlite3.Connection,
    lte_key: int,
    failures: Sequence[MissingArchiveFatalError],
    process_error: str,
    failed_at: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        for failure in failures:
            error = _bounded_error(failure)
            connection.execute(
                """
                UPDATE missing_archived_probe
                SET status='error', lastHttpStatus=?, resultsObservedAt=?,
                    processedAt=?, lastError=?
                WHERE lteKey=? AND playerId=?
                  AND status='inProgress'
                """,
                (
                    failure.http_status, failure.observed_at, failed_at, error,
                    failure.work.lte_key, failure.work.player_id,
                ),
            )
        connection.execute(
            """
            UPDATE lte
            SET ingestProcessStatus='error', ingestProcessDateFinish=?,
                ingestProcessLastError=?
            WHERE lteKey=? AND ingestProcessStatus='inProgress'
            """,
            (failed_at, _bounded_text(process_error), lte_key),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _prepare_target(
    connection: sqlite3.Connection,
    target: ProbeTarget,
    prepared_at: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        current = connection.execute(
            "SELECT * FROM lte WHERE lteKey=?", (target.lte_key,)
        ).fetchone()
        if current is None:
            raise MissingArchiveCommandError(
                f"LTE disappeared before preparation: {target.lte_guid}"
            )
        if (
            current["ingestFilePath"] is not None
            or current["ingestFileSha256"] is not None
        ):
            raise MissingArchiveCommandError(
                f"LTE {target.lte_guid} gained a full-board artifact"
            )
        if current["ingestMethod"] is None:
            connection.execute(
                """
                UPDATE lte
                SET ingestMethod='missingArchived',
                    ingestProcessStatus='queued',
                    ingestProcessDateStart=NULL, ingestProcessDateFinish=NULL,
                    ingestProcessLastError=NULL,
                    ingestEnrichmentStatus=NULL,
                    ingestEnrichmentDateStart=NULL,
                    ingestEnrichmentDateFinish=NULL,
                    ingestEnrichmentLastError=NULL
                WHERE lteKey=? AND ingestMethod IS NULL
                """,
                (target.lte_key,),
            )
        elif current["ingestMethod"] != "missingArchived":
            raise MissingArchiveCommandError(
                f"LTE {target.lte_guid} has incompatible ingest method"
            )

        before_pairs = connection.total_changes
        connection.execute(
            """
            INSERT OR IGNORE INTO missing_archived_probe (lteKey, playerId, status)
            SELECT ?, playerId, 'pending' FROM missing_archived_player
            """,
            (target.lte_key,),
        )
        pairs_added = connection.total_changes - before_pairs
        _reconcile_existing_players(
            connection, prepared_at, lte_key=target.lte_key
        )

        state = connection.execute(
            "SELECT ingestProcessStatus FROM lte WHERE lteKey=?",
            (target.lte_key,),
        ).fetchone()[0]
        if state is None:
            _queue_process(connection, target.lte_key)
        elif state == "complete" and pairs_added:
            _reopen_completed_process(connection, target.lte_key)
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _reconcile_existing_players(
    connection: sqlite3.Connection,
    processed_at: str,
    *,
    lte_key: int | None = None,
    only_temp_players: bool = False,
) -> None:
    predicates = ["probe.status IN ('pending', 'inProgress', 'error')"]
    parameters: list[object] = [processed_at]
    if lte_key is not None:
        predicates.append("probe.lteKey = ?")
        parameters.append(lte_key)
    if only_temp_players:
        predicates.append(
            "EXISTS (SELECT 1 FROM temp.new_missing_archived_player AS new "
            "WHERE new.playerId=probe.playerId)"
        )
    connection.execute(
        f"""
        UPDATE missing_archived_probe AS probe
        SET status='found', lastHttpStatus=NULL,
            resultsObservedAt=(
                SELECT playerObservedAt FROM lte_player
                WHERE lte_player.lteKey=probe.lteKey
                  AND lte_player.playerId=probe.playerId
            ),
            processedAt=?
        WHERE {' AND '.join(predicates)}
          AND EXISTS (
              SELECT 1 FROM lte_player
              WHERE lte_player.lteKey=probe.lteKey
                AND lte_player.playerId=probe.playerId
          )
        """,
        parameters,
    )


def _queue_process(
    connection: sqlite3.Connection,
    lte_key: int,
) -> None:
    connection.execute(
        """
        UPDATE lte
        SET ingestProcessStatus='queued',
            ingestProcessDateStart=NULL,
            ingestProcessDateFinish=NULL
        WHERE lteKey=? AND ingestMethod='missingArchived'
        """,
        (lte_key,),
    )


def _reopen_completed_process(
    connection: sqlite3.Connection,
    lte_key: int,
) -> None:
    cursor = connection.execute(
        """
        UPDATE lte
        SET ingestProcessStatus='inProgress',
            ingestProcessDateFinish=NULL
        WHERE lteKey=? AND ingestMethod='missingArchived'
          AND ingestProcessStatus='complete'
        """,
        (lte_key,),
    )
    if cursor.rowcount != 1:
        raise MissingArchiveCommandError(
            "could not reopen completed LTE missing-archive process state"
        )


def _enter_process_in_progress(
    connection: sqlite3.Connection,
    lte_key: int,
    started_at: datetime,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(
            """
            UPDATE lte
            SET ingestProcessStatus='inProgress',
                ingestProcessDateStart=coalesce(ingestProcessDateStart, ?),
                ingestProcessDateFinish=NULL
            WHERE lteKey=? AND ingestMethod='missingArchived'
              AND ingestProcessStatus IN ('queued', 'inProgress', 'error')
            """,
            (format_timestamp(started_at), lte_key),
        )
        if cursor.rowcount != 1:
            raise MissingArchiveCommandError(
                "could not enter LTE missing-archive process in-progress state"
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _complete_process_if_ready(
    connection: sqlite3.Connection,
    lte_key: int,
    completed_at: str,
) -> bool:
    incomplete = connection.execute(
        """
        SELECT COUNT(*) FROM missing_archived_probe
        WHERE lteKey=? AND status NOT IN ('found', 'foundExcluded', 'notFound')
        """,
        (lte_key,),
    ).fetchone()[0]
    if incomplete:
        return False
    state = connection.execute(
        "SELECT ingestProcessStatus, ingestEnrichmentStatus FROM lte WHERE lteKey=?",
        (lte_key,),
    ).fetchone()
    if state["ingestProcessStatus"] == "complete":
        return False
    cursor = connection.execute(
        """
        UPDATE lte
        SET ingestProcessStatus='complete', ingestProcessDateFinish=?
        WHERE lteKey=? AND ingestMethod='missingArchived'
          AND ingestProcessStatus='inProgress'
        """,
        (completed_at, lte_key),
    )
    if cursor.rowcount != 1:
        raise MissingArchiveCommandError(
            "could not complete LTE missing-archive process state"
        )
    pending_registration = connection.execute(
        """
        SELECT COUNT(*) FROM lte_player
        WHERE lteKey=? AND lteRegistrationStatus=0
        """,
        (lte_key,),
    ).fetchone()[0]
    enrichment_status = state["ingestEnrichmentStatus"]
    if pending_registration and enrichment_status in (None, "complete"):
        connection.execute(
            """
            UPDATE lte
            SET ingestEnrichmentStatus='queued',
                ingestEnrichmentDateStart=NULL,
                ingestEnrichmentDateFinish=NULL,
                ingestEnrichmentLastError=NULL
            WHERE lteKey=?
            """,
            (lte_key,),
        )
    elif not pending_registration and enrichment_status is None:
        connection.execute(
            """
            UPDATE lte
            SET ingestEnrichmentStatus='complete',
                ingestEnrichmentDateStart=?, ingestEnrichmentDateFinish=?,
                ingestEnrichmentLastError=NULL
            WHERE lteKey=?
            """,
            (completed_at, completed_at, lte_key),
        )
    return True


def _select_probe_targets(
    connection: sqlite3.Connection,
    *,
    lte_guid: str | None,
    all_ltes: bool,
    now: datetime,
) -> tuple[ProbeTarget, ...]:
    aware_now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    if lte_guid is not None:
        rows = connection.execute(
            "SELECT * FROM lte WHERE lteGuid=?", (lte_guid,)
        ).fetchall()
        if not rows:
            raise MissingArchiveCommandError(f"LTE GUID is not scheduled: {lte_guid}")
    elif all_ltes:
        rows = connection.execute(
            """
            SELECT * FROM lte
            WHERE ingestMethod='missingArchived'
               OR (
                    ingestMethod IS NULL
                    AND ingestFilePath IS NULL
                    AND ingestFileSha256 IS NULL
                    AND ingestProcessStatus IS NULL
                    AND ingestProcessDateStart IS NULL
                    AND ingestProcessDateFinish IS NULL
                    AND ingestProcessLastError IS NULL
                    AND ingestEnrichmentStatus IS NULL
                    AND ingestEnrichmentDateStart IS NULL
                    AND ingestEnrichmentDateFinish IS NULL
                    AND ingestEnrichmentLastError IS NULL
               )
            ORDER BY lteDateFrom, lteKey
            """
        ).fetchall()
    else:
        raise ValueError("one target scope is required")
    result: list[ProbeTarget] = []
    for row in rows:
        if row["ingestMethod"] not in (None, "missingArchived"):
            raise MissingArchiveCommandError(
                f"LTE {row['lteGuid']} has incompatible ingest method: {row['ingestMethod']}"
            )
        if row["ingestFilePath"] is not None or row["ingestFileSha256"] is not None:
            raise MissingArchiveCommandError(
                f"LTE {row['lteGuid']} has a full-board artifact"
            )
        if row["ingestMethod"] is None and any(
            row[field] is not None
            for field in (
                "ingestProcessStatus",
                "ingestProcessDateStart",
                "ingestProcessDateFinish",
                "ingestProcessLastError",
                "ingestEnrichmentStatus",
                "ingestEnrichmentDateStart",
                "ingestEnrichmentDateFinish",
                "ingestEnrichmentLastError",
            )
        ):
            raise MissingArchiveCommandError(
                f"LTE {row['lteGuid']} has lifecycle state without an ingest method"
            )
        if parse_timestamp(row["lteDateTo"]) > aware_now.astimezone(timezone.utc):
            if all_ltes:
                continue
            raise MissingArchiveCommandError(f"LTE has not ended: {row['lteGuid']}")
        result.append(
            ProbeTarget(
                row["lteKey"], row["lteGuid"], row["lteName"],
                row["lteDateTo"], row["ingestMethod"],
            )
        )
    return tuple(result)


def _next_probe_wave(
    connection: sqlite3.Connection,
    *,
    target: ProbeTarget,
    player_id: str | None,
    after_player_id: str | None,
    limit: int,
    dry_run: bool,
) -> tuple[ProbeWork, ...]:
    if dry_run:
        rows = connection.execute(
            """
            SELECT cohort.playerId
            FROM missing_archived_player AS cohort
            LEFT JOIN missing_archived_probe AS probe
              ON probe.lteKey=? AND probe.playerId=cohort.playerId
            LEFT JOIN lte_player AS canonical
              ON canonical.lteKey=? AND canonical.playerId=cohort.playerId
            WHERE canonical.playerId IS NULL
              AND (
                  probe.status IS NULL
                  OR probe.status NOT IN ('found', 'foundExcluded', 'notFound')
              )
              AND (? IS NULL OR cohort.playerId=?)
              AND (? IS NULL OR cohort.playerId>?)
            ORDER BY cohort.playerId
            LIMIT ?
            """,
            (
                target.lte_key, target.lte_key, player_id, player_id,
                after_player_id, after_player_id, limit,
            ),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT playerId FROM missing_archived_probe
            WHERE lteKey=?
              AND status NOT IN ('found', 'foundExcluded', 'notFound')
              AND (? IS NULL OR playerId=?)
              AND (? IS NULL OR playerId>?)
            ORDER BY playerId
            LIMIT ?
            """,
            (
                target.lte_key, player_id, player_id,
                after_player_id, after_player_id, limit,
            ),
        ).fetchall()
    return tuple(
        ProbeWork(target.lte_key, target.lte_guid, target.lte_name, row["playerId"])
        for row in rows
    )


def _scope_counts(
    connection: sqlite3.Connection,
    targets: Sequence[ProbeTarget],
    *,
    player_id: str | None,
) -> tuple[int, int, int]:
    intended = terminal = incomplete = 0
    cohort_count = (
        1 if player_id is not None else connection.execute(
            "SELECT COUNT(*) FROM missing_archived_player"
        ).fetchone()[0]
    )
    for target in targets:
        intended += cohort_count
        terminal += connection.execute(
            """
            SELECT COUNT(*)
            FROM missing_archived_player AS cohort
            LEFT JOIN missing_archived_probe AS probe
              ON probe.lteKey=? AND probe.playerId=cohort.playerId
            LEFT JOIN lte_player AS canonical
              ON canonical.lteKey=? AND canonical.playerId=cohort.playerId
            WHERE (
                canonical.playerId IS NOT NULL
                OR probe.status IN ('found', 'foundExcluded', 'notFound')
            )
              AND (? IS NULL OR cohort.playerId=?)
            """,
            (target.lte_key, target.lte_key, player_id, player_id),
        ).fetchone()[0]
        incomplete += _derived_incomplete_count(
            connection, target, player_id=player_id
        )
    return intended, terminal, incomplete


def _derived_incomplete_count(
    connection: sqlite3.Connection,
    target: ProbeTarget,
    *,
    player_id: str | None,
) -> int:
    return connection.execute(
        """
        SELECT COUNT(*)
        FROM missing_archived_player AS cohort
        LEFT JOIN missing_archived_probe AS probe
          ON probe.lteKey=? AND probe.playerId=cohort.playerId
        LEFT JOIN lte_player AS canonical
          ON canonical.lteKey=? AND canonical.playerId=cohort.playerId
        WHERE canonical.playerId IS NULL
          AND (
              probe.status IS NULL
              OR probe.status NOT IN ('found', 'foundExcluded', 'notFound')
          )
          AND (? IS NULL OR cohort.playerId=?)
        """,
        (target.lte_key, target.lte_key, player_id, player_id),
    ).fetchone()[0]


def _top_centile_players(
    connection: sqlite3.Connection,
    top_centile: float | None,
) -> tuple[str, ...]:
    if top_centile is None:
        raise ValueError("topCentile is required for automatic selection")
    placeholders = ",".join("?" for _ in QUALIFYING_METHODS)
    rows = connection.execute(
        f"""
        SELECT DISTINCT player.playerId
        FROM lte_player AS player
        JOIN lte ON lte.lteKey=player.lteKey
        WHERE lte.ingestMethod IN ({placeholders})
          AND lte.ingestProcessStatus='complete'
          AND player.position < player.playerCount * ?
        ORDER BY player.playerId
        """,
        (*QUALIFYING_METHODS, top_centile),
    ).fetchall()
    return tuple(row["playerId"] for row in rows)


def _read_player_file(path: Path) -> tuple[str, ...]:
    selected = path.expanduser().absolute()
    try:
        text = selected.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise MissingArchiveCommandError(
            f"could not read player file {selected}: {exc}"
        ) from exc
    lines = text.splitlines()
    if not lines:
        raise MissingArchiveCommandError("player file is empty")
    values: list[str] = []
    seen: set[str] = set()
    for line_number, value in enumerate(lines, 1):
        if not value or value != value.strip():
            raise MissingArchiveCommandError(
                f"{selected}:{line_number}: player ID must be nonempty with no outer whitespace"
            )
        try:
            validate_identifier("player ID", value)
        except ValueError as exc:
            raise MissingArchiveCommandError(
                f"{selected}:{line_number}: {exc}"
            ) from exc
        if value in seen:
            raise MissingArchiveCommandError(
                f"{selected}:{line_number}: duplicate player ID: {value}"
            )
        seen.add(value)
        values.append(value)
    return tuple(values)


def _failure_message(work: ProbeWork, attempt: int, detail: str) -> str:
    return (
        f"lteGuid={work.lte_guid} playerId={work.player_id} "
        f"attempt={attempt} error={detail}"
    )


def _bounded_error(exc: BaseException) -> str:
    return _bounded_text(f"{type(exc).__name__}: {exc}")


def _bounded_text(value: str) -> str:
    return (" ".join(value.split()) or "unknown error")[:MAX_DATABASE_ERROR_LENGTH]


@contextmanager
def missing_archive_process_lock(database_path: Path) -> Iterator[None]:
    """Share registration's lock while preserving Stage 6 error identity."""

    try:
        with enrichment_process_lock(database_path):
            yield
    except EnrichmentCommandError as exc:
        raise MissingArchiveCommandError(str(exc)) from exc
