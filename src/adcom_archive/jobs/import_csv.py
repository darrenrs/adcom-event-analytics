"""Safe, deterministic ingestion of historical leaderboard CSV artifacts."""

from __future__ import annotations

import csv
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from adcom_archive.artifacts import sha256_file
from adcom_archive.jobs.file_ingest import (
    ArtifactStat,
    assert_artifact_unchanged,
    canonical_player_count,
    complete_process,
    enter_in_progress,
    fetch_lte,
    format_file_mtime,
    process_state_matches,
    read_artifact_stat,
    record_terminal_error,
    validate_existing_state,
)
from adcom_archive.parsers.csv_common import (
    CSV_METHOD_NEW,
    CSV_METHOD_OLD,
    NEW_HEADER,
    OLD_HEADER,
    CanonicalCsvPlayer,
    CsvIngestError,
    detect_csv_method,
)
from adcom_archive.parsers.csv_new import parse_new_row
from adcom_archive.parsers.csv_old import parse_old_row
from adcom_archive.timestamps import utc_now


CSV_METHODS = {CSV_METHOD_OLD, CSV_METHOD_NEW}
STAGING_BATCH_SIZE = 1_000
MAX_DATABASE_ERROR_LENGTH = 1_000


class IngestCsvCommandError(ValueError):
    """The selected input cannot define a CSV ingestion run."""


class IngestCsvFileError(ValueError):
    """One selected CSV artifact cannot be ingested."""


@dataclass(frozen=True)
class CsvArtifactCandidate:
    path: Path
    lte_guid: str | None


@dataclass(frozen=True)
class CsvIngestFileResult:
    lte_guid: str | None
    artifact_path: Path
    method: str | None
    outcome: str
    row_count: int | None
    position_gap_count: int | None
    null_playermeta_count: int | None
    error: str | None


@dataclass(frozen=True)
class CsvIngestRunResult:
    dry_run: bool
    files_discovered: int
    files_succeeded: int
    files_no_op: int
    files_failed: int
    rows_validated: int
    rows_inserted: int
    results: tuple[CsvIngestFileResult, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _StagedCsvSummary:
    row_count: int
    position_gap_count: int
    null_playermeta_count: int


def discover_csv_inputs(
    input_path: Path,
) -> tuple[tuple[CsvArtifactCandidate, ...], tuple[str, ...]]:
    """Discover deterministic nonrecursive lowercase-CSV candidates."""

    selected = input_path.expanduser().absolute()
    try:
        selected_mode = selected.lstat().st_mode
    except FileNotFoundError as exc:
        raise IngestCsvCommandError(f"input does not exist: {selected}") from exc
    except OSError as exc:
        raise IngestCsvCommandError(f"could not inspect input {selected}: {exc}") from exc

    if stat.S_ISLNK(selected_mode):
        raise IngestCsvCommandError(f"input must not be a symlink: {selected}")
    try:
        selected = selected.resolve(strict=True)
    except OSError as exc:
        raise IngestCsvCommandError(f"could not resolve input {selected}: {exc}") from exc
    if stat.S_ISREG(selected_mode):
        if not selected.name.endswith(".csv"):
            raise IngestCsvCommandError(
                f"input filename must end in lowercase .csv: {selected}"
            )
        return (
            (CsvArtifactCandidate(selected, selected.name[: -len(".csv")] or None),),
            (),
        )
    if not stat.S_ISDIR(selected_mode):
        raise IngestCsvCommandError(
            f"input is not a regular file or directory: {selected}"
        )

    candidates: list[CsvArtifactCandidate] = []
    warnings: list[str] = []
    try:
        children = sorted(selected.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise IngestCsvCommandError(
            f"could not scan input directory {selected}: {exc}"
        ) from exc
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            mode = child.lstat().st_mode
        except OSError as exc:
            warnings.append(
                f"could not inspect directory entry; skipped: {child}: {exc}"
            )
            continue
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            warnings.append(f"symlink skipped: {child}")
            continue
        if not stat.S_ISREG(mode):
            warnings.append(f"non-regular directory entry skipped: {child}")
            continue
        if not child.name.endswith(".csv"):
            warnings.append(f"unsupported visible file skipped: {child}")
            continue
        try:
            resolved_child = child.resolve(strict=True)
        except OSError as exc:
            warnings.append(
                f"could not resolve directory entry; skipped: {child}: {exc}"
            )
            continue
        candidates.append(
            CsvArtifactCandidate(
                resolved_child, child.name[: -len(".csv")] or None
            )
        )

    if not candidates:
        raise IngestCsvCommandError(
            f"input directory contains no lowercase .csv files: {selected}"
        )
    return tuple(candidates), tuple(warnings)


def ingest_csv_files(
    connection: sqlite3.Connection,
    input_path: Path,
    *,
    dry_run: bool,
    clock: Callable[[], datetime] = utc_now,
) -> CsvIngestRunResult:
    """Validate or ingest every selected CSV artifact independently by LTE."""

    candidates, discovery_warnings = discover_csv_inputs(input_path)
    results = tuple(
        _process_artifact(connection, candidate, dry_run=dry_run, clock=clock)
        for candidate in candidates
    )
    succeeded_outcome = "validated" if dry_run else "imported"
    files_succeeded = sum(item.outcome == succeeded_outcome for item in results)
    files_no_op = sum(item.outcome == "noOp" for item in results)
    files_failed = sum(item.outcome == "failed" for item in results)
    rows_validated = sum(
        item.row_count or 0
        for item in results
        if item.outcome in {succeeded_outcome, "noOp"}
        and (item.outcome != "noOp" or dry_run)
    )
    rows_inserted = sum(
        item.row_count or 0 for item in results if item.outcome == "imported"
    )
    return CsvIngestRunResult(
        dry_run=dry_run,
        files_discovered=len(candidates),
        files_succeeded=files_succeeded,
        files_no_op=files_no_op,
        files_failed=files_failed,
        rows_validated=rows_validated,
        rows_inserted=rows_inserted,
        results=results,
        warnings=discovery_warnings,
    )


def _process_artifact(
    connection: sqlite3.Connection,
    candidate: CsvArtifactCandidate,
    *,
    dry_run: bool,
    clock: Callable[[], datetime],
) -> CsvIngestFileResult:
    lte_guid = candidate.lte_guid
    if not lte_guid:
        return _failed_result(candidate, None, "filename LTE GUID is empty")
    lte_row = fetch_lte(connection, lte_guid)
    if lte_row is None:
        return _failed_result(
            candidate, None, f"LTE is not present in schedule: {lte_guid}"
        )

    lte_key = lte_row["lteKey"]
    method: str | None = None
    artifact_hash: str | None = None
    started = False
    try:
        initial_stat = read_artifact_stat(candidate.path)
        artifact_hash = sha256_file(candidate.path)
        method = detect_csv_method(candidate.path)
        assert_artifact_unchanged(candidate.path, initial_stat)
        complete_no_op = validate_existing_state(
            connection,
            lte_row,
            method=method,
            compatible_methods={method},
            source_name="CSV",
            artifact_path=candidate.path,
            artifact_hash=artifact_hash,
        )
        if complete_no_op and not dry_run:
            row_count = canonical_player_count(connection, lte_key)
            return CsvIngestFileResult(
                lte_guid,
                candidate.path,
                method,
                "noOp",
                row_count,
                None,
                None,
                None,
            )

        if not dry_run:
            enter_in_progress(
                connection,
                lte_key=lte_key,
                method=method,
                compatible_methods={method},
                source_name="CSV",
                artifact_path=candidate.path,
                artifact_hash=artifact_hash,
                clock=clock,
            )
            started = True

        summary = _stage_csv(
            connection,
            candidate.path,
            lte_key=lte_key,
            lte_name=lte_row["lteName"],
            method=method,
            observed_at=format_file_mtime(initial_stat.mtime_ns),
        )
        assert_artifact_unchanged(candidate.path, initial_stat)
        if dry_run:
            outcome = "noOp" if complete_no_op else "validated"
        else:
            _merge_staged_players(
                connection,
                lte_key=lte_key,
                method=method,
                artifact_path=candidate.path,
                artifact_hash=artifact_hash,
                initial_stat=initial_stat,
                clock=clock,
            )
            outcome = "imported"
        return CsvIngestFileResult(
            lte_guid,
            candidate.path,
            method,
            outcome,
            summary.row_count,
            summary.position_gap_count,
            summary.null_playermeta_count,
            None,
        )
    except (
        CsvIngestError,
        IngestCsvFileError,
        OSError,
        OverflowError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        connection.rollback()
        error = _bounded_error(exc)
        if started and method is not None and artifact_hash is not None:
            try:
                record_terminal_error(
                    connection,
                    lte_key=lte_key,
                    method=method,
                    artifact_path=candidate.path,
                    artifact_hash=artifact_hash,
                    error=error,
                    clock=clock,
                )
            except sqlite3.Error as status_exc:
                connection.rollback()
                error = _bounded_error(
                    IngestCsvFileError(
                        f"{error}; could not record terminal status: {status_exc}"
                    )
                )
        return _failed_result(candidate, method, error)


def _stage_csv(
    connection: sqlite3.Connection,
    artifact_path: Path,
    *,
    lte_key: int,
    lte_name: str,
    method: str,
    observed_at: str,
) -> _StagedCsvSummary:
    _create_staging_table(connection)
    expected_header = OLD_HEADER if method == CSV_METHOD_OLD else NEW_HEADER
    parse_row = parse_old_row if method == CSV_METHOD_OLD else parse_new_row
    insert_sql = """
        INSERT INTO temp.csv_ingest_player (
            lteKey, playerId, position, playerCount, score, rankedScore,
            rankedScoreExact, playermetaSequence, playermetaAuditCreated,
            playermetaAuditUpdated, playerObservedAt,
            lteRegistrationCreated, lteRegistrationUpdated, segmentId,
            segmentCategory, segmentNumber, segmentPositionReported,
            lteRegistrationProcessed, lteRegistrationObservedAt
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    row_count = 0
    batch: list[tuple[object, ...]] = []
    try:
        with artifact_path.open("r", encoding="utf-8-sig", newline="") as source:
            reader = csv.reader(source, strict=True)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise CsvIngestError("CSV file is empty") from exc
            if tuple(header) != expected_header:
                raise CsvIngestError("CSV header changed after schema detection")
            for row in reader:
                record_number = row_count + 2
                if not row:
                    raise CsvIngestError(
                        f"CSV record {record_number} is a blank data record"
                    )
                if len(row) != len(expected_header):
                    raise CsvIngestError(
                        f"CSV record {record_number} has {len(row)} fields; "
                        f"expected {len(expected_header)}"
                    )
                if any("\x00" in field for field in row):
                    raise CsvIngestError(
                        f"CSV record {record_number} contains NUL data"
                    )
                player = parse_row(
                    row,
                    line_number=record_number,
                    lte_name=lte_name,
                    observed_at=observed_at,
                )
                batch.append(_staging_values(lte_key, player))
                row_count += 1
                if len(batch) >= STAGING_BATCH_SIZE:
                    connection.executemany(insert_sql, batch)
                    connection.commit()
                    batch.clear()
            if not row_count:
                raise CsvIngestError("CSV file has a header but no data rows")
            if batch:
                connection.executemany(insert_sql, batch)
                connection.commit()
    except UnicodeDecodeError as exc:
        raise CsvIngestError(f"CSV is not valid UTF-8: {exc}") from exc
    except csv.Error as exc:
        raise CsvIngestError(f"malformed CSV data: {exc}") from exc

    return _validate_staging(connection, lte_key=lte_key, method=method)


def _create_staging_table(connection: sqlite3.Connection) -> None:
    connection.execute("DROP TABLE IF EXISTS temp.csv_ingest_player")
    connection.execute(
        """
        CREATE TEMP TABLE csv_ingest_player (
            lteKey INTEGER NOT NULL,
            playerId TEXT NOT NULL,
            position INTEGER NOT NULL CHECK (position >= 0),
            playerCount INTEGER CHECK (playerCount IS NULL OR playerCount > position),
            score REAL NOT NULL,
            rankedScore REAL NOT NULL,
            rankedScoreExact TEXT NOT NULL,
            playermetaSequence INTEGER
                CHECK (playermetaSequence IS NULL OR playermetaSequence > 0),
            playermetaAuditCreated TEXT,
            playermetaAuditUpdated TEXT,
            playerObservedAt TEXT NOT NULL,
            lteRegistrationCreated TEXT,
            lteRegistrationUpdated TEXT,
            segmentId TEXT,
            segmentCategory TEXT,
            segmentNumber INTEGER CHECK (segmentNumber IS NULL OR segmentNumber >= 0),
            segmentPositionReported INTEGER
                CHECK (segmentPositionReported IS NULL OR segmentPositionReported >= 0),
            lteRegistrationProcessed INTEGER NOT NULL
                CHECK (lteRegistrationProcessed IN (0, 1)),
            lteRegistrationObservedAt TEXT,
            PRIMARY KEY (lteKey, playerId),
            UNIQUE (lteKey, position),
            CHECK (
                (lteRegistrationProcessed = 0 AND lteRegistrationObservedAt IS NULL)
                OR
                (lteRegistrationProcessed = 1 AND lteRegistrationObservedAt IS NOT NULL)
            )
        ) STRICT
        """
    )
    connection.commit()


def _staging_values(
    lte_key: int, player: CanonicalCsvPlayer
) -> tuple[object, ...]:
    return (
        lte_key,
        player.player_id,
        player.position,
        player.player_count,
        player.score,
        player.ranked_score,
        player.ranked_score_exact,
        player.playermeta_sequence,
        player.playermeta_audit_created,
        player.playermeta_audit_updated,
        player.player_observed_at,
        player.lte_registration_created,
        player.lte_registration_updated,
        player.segment_id,
        player.segment_category,
        player.segment_number,
        player.segment_position_reported,
        player.lte_registration_processed,
        player.lte_registration_observed_at,
    )


def _validate_staging(
    connection: sqlite3.Connection, *, lte_key: int, method: str
) -> _StagedCsvSummary:
    staged = connection.execute(
        """
        SELECT COUNT(*) AS rowCount,
               COUNT(DISTINCT position) AS positionCount,
               MIN(position) AS minimumPosition,
               MAX(position) AS maximumPosition,
               COUNT(DISTINCT playerCount) AS reportedCountCount,
               MIN(playerCount) AS reportedPlayerCount,
               SUM(playermetaSequence IS NULL) AS nullPlayermetaCount
        FROM temp.csv_ingest_player
        WHERE lteKey = ?
        """,
        (lte_key,),
    ).fetchone()
    row_count = staged["rowCount"]
    if row_count <= 0 or staged["positionCount"] != row_count:
        raise IngestCsvFileError("temporary staging failed position uniqueness")

    if method == CSV_METHOD_NEW:
        if not (
            staged["reportedCountCount"] == 1
            and staged["reportedPlayerCount"] == row_count
            and staged["minimumPosition"] == 0
            and staged["maximumPosition"] == row_count - 1
        ):
            raise IngestCsvFileError(
                "new CSV does not contain one complete coherent global population"
            )
        position_gap_count = 0
    else:
        if staged["reportedCountCount"] != 0:
            raise IngestCsvFileError("old CSV staging unexpectedly supplied playerCount")
        position_gap_count = staged["maximumPosition"] + 1 - row_count
        # Old CSV does not have a dedicated population column, but its maximum
        # one-based global rank is the best available population observation.
        # Canonical positions are zero-based, so MAX(position) + 1 is the
        # inferred count. Apply it uniformly only after the entire LTE has been
        # staged and its positions have been validated.
        connection.execute(
            """
            UPDATE temp.csv_ingest_player
            SET playerCount = ?
            WHERE lteKey = ?
            """,
            (staged["maximumPosition"] + 1, lte_key),
        )
        connection.commit()

    previous_score: Decimal | None = None
    previous_position: int | None = None
    for row in connection.execute(
        """
        SELECT position, rankedScoreExact
        FROM temp.csv_ingest_player
        WHERE lteKey = ?
        ORDER BY position
        """,
        (lte_key,),
    ):
        score = Decimal(row["rankedScoreExact"])
        if previous_score is not None and score > previous_score:
            raise IngestCsvFileError(
                "rankedScore ordering disagrees between global positions "
                f"{previous_position} and {row['position']}"
            )
        previous_score = score
        previous_position = row["position"]

    return _StagedCsvSummary(
        row_count=row_count,
        position_gap_count=position_gap_count,
        null_playermeta_count=staged["nullPlayermetaCount"],
    )


def _merge_staged_players(
    connection: sqlite3.Connection,
    *,
    lte_key: int,
    method: str,
    artifact_path: Path,
    artifact_hash: str,
    initial_stat: ArtifactStat,
    clock: Callable[[], datetime],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        assert_artifact_unchanged(artifact_path, initial_stat)
        if not process_state_matches(
            connection,
            lte_key=lte_key,
            method=method,
            artifact_path=artifact_path,
            artifact_hash=artifact_hash,
        ):
            raise IngestCsvFileError(
                "LTE process state changed before the canonical merge"
            )
        if canonical_player_count(connection, lte_key):
            raise IngestCsvFileError(
                "canonical player rows appeared before the canonical merge"
            )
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
                lteRegistrationProcessed, lteRegistrationObservedAt
            )
            SELECT
                lteKey, playerId, position, playerCount, score, rankedScore,
                playermetaSequence, playermetaAuditCreated,
                playermetaAuditUpdated, playerObservedAt,
                NULL, NULL, 0, lteRegistrationCreated,
                lteRegistrationUpdated, segmentId, segmentCategory,
                segmentNumber, segmentPositionReported,
                lteRegistrationProcessed, lteRegistrationObservedAt
            FROM temp.csv_ingest_player
            WHERE lteKey = ?
            ORDER BY position
            """,
            (lte_key,),
        )
        complete_process(
            connection,
            lte_key=lte_key,
            method=method,
            artifact_path=artifact_path,
            artifact_hash=artifact_hash,
            clock=clock,
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _bounded_error(exc: BaseException) -> str:
    message = " ".join(str(exc).split()) or type(exc).__name__
    return message[:MAX_DATABASE_ERROR_LENGTH]


def _failed_result(
    candidate: CsvArtifactCandidate, method: str | None, error: str
) -> CsvIngestFileResult:
    return CsvIngestFileResult(
        lte_guid=candidate.lte_guid,
        artifact_path=candidate.path,
        method=method,
        outcome="failed",
        row_count=None,
        position_gap_count=None,
        null_playermeta_count=None,
        error=error,
    )
