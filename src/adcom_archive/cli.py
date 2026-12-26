"""Command-line interface for the leaderboard archiver."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Sequence

from adcom_archive.api import ApiError, build_results_url
from adcom_archive.asset_server import AssetServer, AssetServerError
from adcom_archive.balance_catalog import load_version_catalogs
from adcom_archive.capture import CaptureError, capture_with_retries, emit_log
from adcom_archive.config import Config, ConfigError, load_config
from adcom_archive.database import (
    DatabaseError,
    check_database,
    connect_database,
    initialize_database,
)
from adcom_archive.jobs.enrich_registration import (
    EnrichmentCommandError,
    EnrichmentPolicy,
    enrich_registration,
)
from adcom_archive.jobs.capture_scheduled import (
    ScheduledCaptureError,
    ScheduledCaptureInterrupted,
    run_scheduled_capture,
)
from adcom_archive.jobs.import_csv import IngestCsvCommandError, ingest_csv_files
from adcom_archive.jobs.import_json import (
    DEFAULT_MINIMUM_PLAYERS,
    IngestJsonCommandError,
    ingest_json_files,
)
from adcom_archive.jobs.missing_archive import (
    MissingArchiveCommandError,
    missing_archive_status,
    probe_missing_archive,
    sync_cohort,
)
from adcom_archive.jobs.trophy_maximums import (
    finished_events,
    load_balance_catalogs,
    set_game_version,
    sync_balance_files,
    update_maximums,
)
from adcom_archive.revrush_calendar import RevRushCalendarError, fetch_calendars
from adcom_archive.schedule import ScheduleError, refresh_schedule
from adcom_archive.shortboards import (
    events_without_shortboard_places,
    save_shortboard_places,
)
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now
from adcom_archive.trophy_simulation import TrophySimulationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adcom-archive")
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture_parser = subparsers.add_parser(
        "capture-file",
        help="capture one full leaderboard response to a gzip JSON artifact",
    )
    capture_parser.add_argument("--lte-guid", required=True)
    capture_parser.add_argument("--output-directory", type=Path)
    capture_parser.add_argument(
        "--retry-until",
        type=_parse_cli_timestamp,
        help="do not start another attempt at or after this UTC timestamp",
    )
    capture_parser.add_argument(
        "--print-url",
        action="store_true",
        help="print candidate request URLs and exit without making a request",
    )

    subparsers.add_parser(
        "capture-scheduled",
        help="continually synchronize the LTE schedule and capture each LTE",
    )

    subparsers.add_parser("db-init", help="initialize or migrate the archive database")

    check_parser = subparsers.add_parser(
        "db-check", help="check archive database structure and integrity"
    )
    check_parser.add_argument(
        "--verify-artifacts",
        action="store_true",
        help="also verify every completed LTE artifact against its SHA-256",
    )

    schedule_parser = subparsers.add_parser(
        "sync-schedule", help="insert and update LTE schedule records"
    )
    schedule_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report schedule changes without writing them",
    )

    ingest_json_parser = subparsers.add_parser(
        "ingest-json", help="ingest saved full-leaderboard JSON responses"
    )
    ingest_json_parser.add_argument("input", type=Path)
    ingest_json_parser.add_argument(
        "--capture-timing",
        choices=("on-time",),
        help="explicitly declare that the selected artifacts were captured on time",
    )
    ingest_json_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report without changing persistent database rows",
    )

    ingest_json_parser.add_argument(
        "--minimum-players",
        type=int,
        default=DEFAULT_MINIMUM_PLAYERS,
        metavar="COUNT",
        help=(
            "refuse a smaller leaderboard, which is probably the wrong one "
            "(default: %(default)s)"
        ),
    )

    ingest_csv_parser = subparsers.add_parser(
        "ingest-csv", help="ingest old- or new-schema leaderboard CSV exports"
    )
    ingest_csv_parser.add_argument("input", type=Path)
    ingest_csv_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report without changing persistent database rows",
    )

    enrichment_parser = subparsers.add_parser(
        "enrich-registration",
        help="enrich known LTE players from registration responses",
    )
    enrichment_scope = enrichment_parser.add_mutually_exclusive_group(required=True)
    enrichment_scope.add_argument("--lte-guid")
    enrichment_scope.add_argument(
        "--all",
        action="store_true",
        help="process the startup snapshot of every eligible LTE",
    )
    enrichment_parser.add_argument(
        "--limit",
        type=_parse_positive_int,
        metavar="TERMINAL_COMPLETIONS",
        help="stop cleanly after this many terminal player completions",
    )
    enrichment_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="make and validate real requests without changing the database",
    )

    missing_parser = subparsers.add_parser(
        "missing-archive",
        help="manage and probe the cumulative missing-archive cohort",
    )
    missing_subparsers = missing_parser.add_subparsers(
        dest="missing_archive_command", required=True
    )

    cohort_parser = missing_subparsers.add_parser(
        "sync-cohort",
        help="add top-centile or manual players to the cumulative cohort",
    )
    cohort_source = cohort_parser.add_mutually_exclusive_group()
    cohort_source.add_argument(
        "--top-centile",
        type=_parse_top_centile,
        metavar="FLOAT",
        help="select players with any qualifying position in this top fraction",
    )
    cohort_source.add_argument("--player-id")
    cohort_source.add_argument("--player-file", type=Path)
    cohort_parser.add_argument("--reason")
    cohort_parser.add_argument("--dry-run", action="store_true")

    probe_parser = missing_subparsers.add_parser(
        "probe",
        help="probe one LTE or all eligible ended missing-archive LTEs",
    )
    probe_scope = probe_parser.add_mutually_exclusive_group(required=True)
    probe_scope.add_argument("--lte-guid")
    probe_scope.add_argument(
        "--all",
        action="store_true",
        help="include all eligible ended and previously classified LTEs",
    )
    probe_parser.add_argument("--player-id")
    probe_parser.add_argument(
        "--limit",
        type=_parse_positive_int,
        metavar="TERMINAL_COMPLETIONS",
    )
    probe_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="make and validate real requests without changing the database",
    )

    status_parser = missing_subparsers.add_parser(
        "status", help="report cumulative missing-archive progress"
    )
    status_parser.add_argument("--lte-guid")

    places_parser = subparsers.add_parser(
        "shortboard-places",
        help="save each player's place within their shortboard",
    )
    places_parser.add_argument(
        "--lte-guid", help="count one event again (default: every event without places)"
    )

    load_parser = subparsers.add_parser(
        "balance-load", help="save the balance files of past game versions"
    )
    load_parser.add_argument(
        "data_files_dir", type=Path, help="folder with one folder per game version"
    )
    load_parser.add_argument(
        "--legacy-data-files-dir",
        type=Path,
        help="the same for old versions that use _DataConfig.json",
    )
    load_parser.add_argument(
        "--release-dates",
        type=Path,
        required=True,
        help="JSON file with the date each version counts from",
    )
    load_parser.add_argument(
        "--version", help="only this version (default: all in the file of dates)"
    )

    subparsers.add_parser(
        "balance-sync", help="save the asset server's current balance files"
    )

    version_parser = subparsers.add_parser(
        "game-version",
        help="correct the date a game version counts from, then update the maximums",
    )
    version_parser.add_argument("version")
    version_parser.add_argument("counts_from", type=_parse_date, metavar="YYYY-MM-DD")
    _add_maximum_options(version_parser)

    maximums_parser = subparsers.add_parser(
        "maximums",
        help=(
            "download the Rev Rush calendars and calculate the maximum trophies of "
            "finished events that are missing or have changed"
        ),
    )
    _add_maximum_options(maximums_parser)
    return parser


def _add_maximum_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workers", type=_parse_positive_int, default=1, help="processes to use"
    )
    parser.add_argument(
        "--calendar-file",
        type=Path,
        help="use saved calendars, as {version: [...]}, instead of downloading them",
    )


def main(arguments: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(arguments)
    handlers = {
        "capture-file": _capture_file,
        "capture-scheduled": _capture_scheduled,
        "db-init": _db_init,
        "db-check": _db_check,
        "sync-schedule": _sync_schedule,
        "ingest-json": _ingest_json,
        "ingest-csv": _ingest_csv,
        "enrich-registration": _enrich_registration,
        "missing-archive": _missing_archive,
        "shortboard-places": _shortboard_places,
        "balance-load": _balance_load,
        "balance-sync": _balance_sync,
        "game-version": _game_version,
        "maximums": _maximums,
    }
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        emit_log("configuration_failed", str(exc))
        return 2
    except IngestJsonCommandError as exc:
        emit_log("ingest_json_command_failed", str(exc))
        return 2
    except IngestCsvCommandError as exc:
        emit_log("ingest_csv_command_failed", str(exc))
        return 2
    except EnrichmentCommandError as exc:
        _print_json(
            {
                "event": "registration_enrichment_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return 1
    except MissingArchiveCommandError as exc:
        _print_json(
            {
                "event": "missing_archive_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError, ScheduledCaptureInterrupted):
        event = {
            "capture-scheduled": "scheduled_capture_interrupted",
            "enrich-registration": "registration_enrichment_interrupted",
            "missing-archive": "missing_archive_interrupted",
        }.get(args.command, f"{args.command.replace('-', '_')}_interrupted")
        _print_json({"event": event})
        return 130
    except (
        ApiError,
        AssetServerError,
        CaptureError,
        DatabaseError,
        RevRushCalendarError,
        ScheduleError,
        ScheduledCaptureError,
        TrophySimulationError,
        OSError,
        ValueError,
    ) as exc:
        emit_log(f"{args.command.replace('-', '_')}_failed", f"{type(exc).__name__}: {exc}")
        return 1


def _capture_file(args: argparse.Namespace) -> int:
    config = load_config()
    api_base_url = config.api_base_url()
    player_ids = config.anchor_player_ids()
    if args.print_url:
        for index, player_id in enumerate(player_ids, 1):
            print(
                f"anchor[{index}]="
                + build_results_url(api_base_url, args.lte_guid, player_id)
            )
        return 0

    output_directory = args.output_directory or config.raw_capture_directory()
    result = capture_with_retries(
        lte_guid=args.lte_guid,
        player_ids=player_ids,
        api_token=config.api_token(),
        output_directory=output_directory,
        api_base_url=api_base_url,
        timeout_seconds=config.api_timeout_seconds(),
        retry_until=args.retry_until,
        retry_delay_seconds=config.capture_retry_delay_seconds(),
        log=emit_log,
    )
    _print_json(
        {
            "event": (
                "capture_already_exists"
                if result.already_existed
                else "capture_complete"
            ),
            "artifactPath": str(result.artifact_path),
            "requestUrl": result.request_url,
            "requestStartedAt": format_timestamp(result.request_started_at),
            "responseCompletedAt": format_timestamp(result.response_completed_at),
            "playerCount": result.player_count,
            "sha256": result.sha256,
        }
    )
    return 0


def _capture_scheduled(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(
        database_path,
        verify_artifacts=False,
        verify_integrity=False,
    )
    run_scheduled_capture(
        database_path=database_path,
        output_directory=config.raw_capture_directory(),
        api_base_url=config.api_base_url(),
        api_token=config.api_token(),
        timeout_seconds=config.api_timeout_seconds(),
        player_ids=config.anchor_player_ids(),
        capture_retry_delay_seconds=config.capture_retry_delay_seconds(),
    )
    return 0


def _db_init(args: argparse.Namespace) -> int:
    config = load_config()
    result = initialize_database(config.database_path())
    _print_json(
        {
            "event": "db_init_complete",
            "databasePath": str(result.database_path),
            "created": result.created,
            "appliedMigrations": list(result.applied_versions),
        }
    )
    return 0


def _db_check(args: argparse.Namespace) -> int:
    config = load_config()
    result = check_database(
        config.database_path(), verify_artifacts=args.verify_artifacts
    )
    _print_json(
        {
            "event": "db_check_complete",
            "databasePath": str(result.database_path),
            "migrationVersion": result.migration_version,
            "artifactsChecked": result.artifacts_checked,
        }
    )
    return 0


def _sync_schedule(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(database_path, verify_artifacts=False)
    connection = connect_database(database_path)
    try:
        result = refresh_schedule(
            connection,
            api_base_url=config.api_base_url(),
            api_token=config.api_token(),
            timeout_seconds=config.api_timeout_seconds(),
            dry_run=args.dry_run,
        )
    finally:
        connection.close()
    _print_json(
        {
            "event": "schedule_sync_complete",
            "dryRun": result.dry_run,
            "inserted": result.inserted,
            "updated": result.updated,
            "unchanged": result.unchanged,
            "changes": [
                {
                    "action": change.action,
                    "lteGuid": change.lte_guid,
                    "changedFields": list(change.changed_fields),
                }
                for change in result.changes
            ],
        }
    )
    return 0


def _ingest_json(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(database_path, verify_artifacts=False)
    connection = connect_database(database_path)
    try:
        result = ingest_json_files(
            connection,
            args.input,
            capture_timing=args.capture_timing or "delayed",
            dry_run=args.dry_run,
            minimum_players=args.minimum_players,
        )
    finally:
        connection.close()

    for warning in result.warnings:
        emit_log("json_ingest_warning", warning)
    for file_result in result.results:
        if file_result.outcome == "failed":
            emit_log(
                "json_ingest_file_failed",
                (
                    f"lteGuid={file_result.lte_guid or 'unknown'} "
                    f"artifactPath={file_result.artifact_path} "
                    f"error={file_result.error}"
                ),
            )
    _print_json(
        {
            "event": "json_ingest_complete",
            "dryRun": result.dry_run,
            "captureTiming": result.capture_timing,
            "filesDiscovered": result.files_discovered,
            "filesSucceeded": result.files_succeeded,
            "filesNoOp": result.files_no_op,
            "filesFailed": result.files_failed,
            "playersValidated": result.players_validated,
            "playersInserted": result.players_inserted,
            "results": [
                {
                    "lteGuid": file_result.lte_guid,
                    "artifactPath": str(file_result.artifact_path),
                    "method": file_result.method,
                    "outcome": file_result.outcome,
                    "playerCount": file_result.player_count,
                    "resolvedPlayerCount": file_result.resolved_player_count,
                    "missingResolvedPlayerCount": (
                        file_result.missing_resolved_player_count
                    ),
                    "error": file_result.error,
                }
                for file_result in result.results
            ],
        }
    )
    return 1 if result.files_failed else 0


def _ingest_csv(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(database_path, verify_artifacts=False)
    connection = connect_database(database_path)
    try:
        result = ingest_csv_files(
            connection,
            args.input,
            dry_run=args.dry_run,
        )
    finally:
        connection.close()

    for warning in result.warnings:
        emit_log("csv_ingest_warning", warning)
    for file_result in result.results:
        if file_result.outcome == "failed":
            emit_log(
                "csv_ingest_file_failed",
                (
                    f"lteGuid={file_result.lte_guid or 'unknown'} "
                    f"artifactPath={file_result.artifact_path} "
                    f"error={file_result.error}"
                ),
            )
    _print_json(
        {
            "event": "csv_ingest_complete",
            "dryRun": result.dry_run,
            "filesDiscovered": result.files_discovered,
            "filesSucceeded": result.files_succeeded,
            "filesNoOp": result.files_no_op,
            "filesFailed": result.files_failed,
            "rowsValidated": result.rows_validated,
            "rowsInserted": result.rows_inserted,
            "results": [
                {
                    "lteGuid": file_result.lte_guid,
                    "artifactPath": str(file_result.artifact_path),
                    "method": file_result.method,
                    "outcome": file_result.outcome,
                    "rowCount": file_result.row_count,
                    "positionGapCount": file_result.position_gap_count,
                    "nullPlayermetaCount": file_result.null_playermeta_count,
                    "error": file_result.error,
                }
                for file_result in result.results
            ],
        }
    )
    return 1 if result.files_failed else 0


def _enrich_registration(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(
        database_path,
        verify_artifacts=False,
        verify_integrity=False,
    )
    policy = EnrichmentPolicy(
        concurrency=config.enrichment_concurrency(),
        requests_per_second=config.enrichment_requests_per_second(),
        timeout_seconds=config.api_timeout_seconds(),
        absence_retry_delay_seconds=(
            config.enrichment_absence_retry_delay_seconds()
        ),
        rate_limit_retry_delay_seconds=(
            config.enrichment_rate_limit_retry_delay_seconds()
        ),
        transient_retry_delay_seconds=(
            config.enrichment_transient_retry_delay_seconds()
        ),
    )
    connection = connect_database(database_path)
    try:
        result = asyncio.run(
            _run_enrichment_with_signals(
                connection=connection,
                database_path=database_path,
                api_base_url=config.api_base_url(),
                api_token=config.api_token(),
                policy=policy,
                lte_guid=args.lte_guid,
                all_ltes=args.all,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        )
    finally:
        connection.close()

    _print_json(
        {
            "event": "registration_enrichment_complete",
            "dryRun": result.dry_run,
            "requestedScope": result.requested_scope,
            "ltesSelected": result.ltes_selected,
            "intendedRows": result.intended_rows,
            "terminalBefore": result.terminal_before,
            "pendingAtStart": result.pending_at_start,
            "terminalCompletions": result.terminal_completions,
            "found": result.found,
            "absentOrIncomplete": result.absent_or_incomplete,
            "requestsAttempted": result.requests_attempted,
            "conflicts": result.conflicts,
            "ltesCompleted": result.ltes_completed,
            "limitReached": result.limit_reached,
        }
    )
    return 0


def _missing_archive(args: argparse.Namespace) -> int:
    config = load_config()
    database_path = config.database_path()
    check_database(
        database_path,
        verify_artifacts=False,
        verify_integrity=False,
    )
    connection = connect_database(database_path)
    try:
        if args.missing_archive_command == "sync-cohort":
            result = sync_cohort(
                connection,
                database_path=database_path,
                top_centile=args.top_centile,
                player_id=args.player_id,
                player_file=args.player_file,
                reason=args.reason,
                dry_run=args.dry_run,
            )
            _print_json(
                {
                    "event": "missing_archive_cohort_synced",
                    "dryRun": result.dry_run,
                    "selectionMethod": result.selection_method,
                    "topCentile": result.top_centile,
                    "reason": result.reason,
                    "requestedPlayers": result.requested_players,
                    "existingPlayers": result.existing_players,
                    "addedPlayers": result.added_players,
                    "cohortTotal": result.cohort_total,
                    "pairsAdded": result.pairs_added,
                    "targetsReopened": result.targets_reopened,
                }
            )
            return 0

        if args.missing_archive_command == "status":
            statuses = missing_archive_status(
                connection, lte_guid=args.lte_guid
            )
            _print_json(
                {
                    "event": "missing_archive_status",
                    "targets": [
                        {
                            "lteGuid": status.lte_guid,
                            "processStatus": status.process_status,
                            "enrichmentStatus": status.enrichment_status,
                            "total": status.total,
                            "pending": status.pending,
                            "inProgress": status.in_progress,
                            "notFound": status.not_found,
                            "found": status.found,
                            "foundExcluded": status.found_excluded,
                            "error": status.error,
                            "registrationsPending": status.registrations_pending,
                        }
                        for status in statuses
                    ],
                }
            )
            return 0

        policy = EnrichmentPolicy(
            concurrency=config.enrichment_concurrency(),
            requests_per_second=config.enrichment_requests_per_second(),
            timeout_seconds=config.api_timeout_seconds(),
            absence_retry_delay_seconds=(
                config.enrichment_absence_retry_delay_seconds()
            ),
            rate_limit_retry_delay_seconds=(
                config.enrichment_rate_limit_retry_delay_seconds()
            ),
            transient_retry_delay_seconds=(
                config.enrichment_transient_retry_delay_seconds()
            ),
        )
        result = asyncio.run(
            _run_missing_archive_with_signals(
                connection=connection,
                database_path=database_path,
                api_base_url=config.api_base_url(),
                api_token=config.api_token(),
                policy=policy,
                lte_guid=args.lte_guid,
                all_ltes=args.all,
                player_id=args.player_id,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        )
        _print_json(
            {
                "event": "missing_archive_probe_complete",
                "dryRun": result.dry_run,
                "requestedScope": result.requested_scope,
                "targetsSelected": result.targets_selected,
                "intendedPairs": result.intended_pairs,
                "terminalBefore": result.terminal_before,
                "incompleteAtStart": result.incomplete_at_start,
                "terminalCompletions": result.terminal_completions,
                "found": result.found,
                "foundExcluded": result.found_excluded,
                "notFound": result.not_found,
                "requestsAttempted": result.requests_attempted,
                "ltesCompleted": result.ltes_completed,
                "limitReached": result.limit_reached,
            }
        )
        return 0
    finally:
        connection.close()


def _shortboard_places(args: argparse.Namespace) -> int:
    with _open_archive(load_config()) as connection:
        if args.lte_guid:
            row = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid = ?", (args.lte_guid,)
            ).fetchone()
            if row is None:
                raise ValueError(f"event does not exist: {args.lte_guid}")
            lte_keys = [row["lteKey"]]
        else:
            lte_keys = events_without_shortboard_places(connection)
        changed = sum(save_shortboard_places(connection, key) for key in lte_keys)
    _print_json(
        {
            "event": "shortboard_places_complete",
            "events": len(lte_keys),
            "resultsChanged": changed,
        }
    )
    return 0


def _balance_load(args: argparse.Namespace) -> int:
    catalogs = load_version_catalogs(
        args.data_files_dir,
        args.release_dates,
        legacy_data_files_dir=args.legacy_data_files_dir,
        only_version=args.version,
    )
    with _open_archive(load_config()) as connection:
        added = load_balance_catalogs(connection, catalogs)
    _print_json(
        {
            "event": "balance_load_complete",
            "versions": len(catalogs),
            "filesAdded": added,
        }
    )
    return 0


def _balance_sync(args: argparse.Namespace) -> int:
    config = load_config()
    with _open_archive(config) as connection, AssetServer(config.assets_url()) as assets:
        added = sync_balance_files(connection, assets)
    _print_json({"event": "balance_sync_complete", "filesAdded": added})
    return 0


def _game_version(args: argparse.Namespace) -> int:
    with _open_archive(load_config()) as connection:
        set_game_version(connection, args.version, args.counts_from)
    return _maximums(args)


def _maximums(args: argparse.Namespace) -> int:
    config = load_config()
    with _open_archive(config) as connection:
        targets = finished_events(connection, now=utc_now())
        if args.calendar_file:
            calendars = json.loads(args.calendar_file.read_text(encoding="utf-8"))
        else:
            calendars = fetch_calendars(
                sorted({t.event.balance_version for t in targets if not t.problem}),
                base_url=config.revrush_base_url(),
                token=config.revrush_token(),
            )
        result = update_maximums(connection, targets, calendars, workers=args.workers)
    for lte_key, error in sorted(result.failed.items()):
        emit_log("maximum_failed", f"lteKey={lte_key} error={error}")
    _print_json(
        {
            "event": "maximums_complete",
            "calculated": len(result.calculated),
            "unchanged": result.unchanged,
            "failed": len(result.failed),
        }
    )
    return 1 if result.failed else 0


@contextmanager
def _open_archive(config: Config) -> Iterator[sqlite3.Connection]:
    path = config.database_path()
    check_database(path, verify_artifacts=False, verify_integrity=False)
    connection = connect_database(path)
    try:
        yield connection
    finally:
        connection.close()


async def _run_enrichment_with_signals(**kwargs):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    signal_installed = False
    if task is not None:
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        else:
            signal_installed = True
    try:
        return await enrich_registration(
            **kwargs,
            log=lambda event, message, error: emit_log(
                event, message, error=error
            ),
        )
    finally:
        if signal_installed:
            loop.remove_signal_handler(signal.SIGTERM)


async def _run_missing_archive_with_signals(**kwargs):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    signal_installed = False
    if task is not None:
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        else:
            signal_installed = True
    try:
        return await probe_missing_archive(
            **kwargs,
            log=lambda event, message, error: emit_log(
                event, message, error=error
            ),
        )
    finally:
        if signal_installed:
            loop.remove_signal_handler(signal.SIGTERM)


def _parse_cli_timestamp(value: str):
    try:
        return parse_timestamp(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a date as YYYY-MM-DD") from exc


def _parse_positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _parse_top_centile(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not 0.0 < parsed <= 1.0:
        raise argparse.ArgumentTypeError("must be greater than zero and at most one")
    return parsed


def _print_json(value: dict[str, Any]) -> None:
    print(json.dumps(value, separators=(",", ":"), sort_keys=True), flush=True)


if __name__ == "__main__":
    sys.exit(main())
