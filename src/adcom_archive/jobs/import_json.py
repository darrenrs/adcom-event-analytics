"""Safe, deterministic ingestion of saved full-leaderboard JSON artifacts."""

from __future__ import annotations

import re
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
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
from adcom_archive.parsers.full_json import FullJsonError, ParsedFullJson, parse_full_json
from adcom_archive.timestamps import utc_now


JSON_METHOD_DELAYED = "apiJsonIngestDelayed"
JSON_METHOD_ON_TIME = "apiJsonIngest"
JSON_METHODS = {JSON_METHOD_DELAYED, JSON_METHOD_ON_TIME}
STAGING_BATCH_SIZE = 1_000
MAX_DATABASE_ERROR_LENGTH = 1_000
# The smallest real leaderboard so far has several thousand players. The separate
# leaderboard for cheaters is far smaller, and must never be imported by mistake.
DEFAULT_MINIMUM_PLAYERS = 1_000
# Captures are saved as {lteGuid}_{time of the response}.json.gz
_CAPTURE_TIME_SUFFIX = re.compile(r"_\d{8}T\d{6}Z$")


class IngestJsonCommandError(ValueError):
    """The selected input cannot define an ingestion run."""


class IngestJsonFileError(ValueError):
    """One selected artifact cannot be ingested."""


@dataclass(frozen=True)
class JsonArtifactCandidate:
    path: Path
    lte_guid: str | None


@dataclass(frozen=True)
class JsonIngestFileResult:
    lte_guid: str | None
    artifact_path: Path
    method: str
    outcome: str
    player_count: int | None
    resolved_player_count: int | None
    missing_resolved_player_count: int | None
    error: str | None


@dataclass(frozen=True)
class JsonIngestRunResult:
    dry_run: bool
    capture_timing: str
    files_discovered: int
    files_succeeded: int
    files_no_op: int
    files_failed: int
    players_validated: int
    players_inserted: int
    results: tuple[JsonIngestFileResult, ...]
    warnings: tuple[str, ...]


def discover_json_inputs(
    input_path: Path,
) -> tuple[tuple[JsonArtifactCandidate, ...], tuple[str, ...]]:
    """Discover deterministic nonrecursive JSON candidates and bounded warnings."""

    selected = input_path.expanduser().absolute()
    try:
        selected_mode = selected.lstat().st_mode
    except FileNotFoundError as exc:
        raise IngestJsonCommandError(f"input does not exist: {selected}") from exc
    except OSError as exc:
        raise IngestJsonCommandError(f"could not inspect input {selected}: {exc}") from exc

    if stat.S_ISLNK(selected_mode):
        raise IngestJsonCommandError(f"input must not be a symlink: {selected}")
    try:
        selected = selected.resolve(strict=True)
    except OSError as exc:
        raise IngestJsonCommandError(f"could not resolve input {selected}: {exc}") from exc
    if stat.S_ISREG(selected_mode):
        lte_guid = _guid_from_filename(selected.name)
        if lte_guid is _UNSUPPORTED:
            raise IngestJsonCommandError(
                f"input filename must end in .json or .json.gz: {selected}"
            )
        return (JsonArtifactCandidate(selected, lte_guid),), ()
    if not stat.S_ISDIR(selected_mode):
        raise IngestJsonCommandError(f"input is not a regular file or directory: {selected}")

    candidates: list[JsonArtifactCandidate] = []
    warnings: list[str] = []
    try:
        children = sorted(selected.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise IngestJsonCommandError(f"could not scan input directory {selected}: {exc}") from exc
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            mode = child.lstat().st_mode
        except OSError as exc:
            warnings.append(f"could not inspect directory entry; skipped: {child}: {exc}")
            continue
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            warnings.append(f"symlink skipped: {child}")
            continue
        if not stat.S_ISREG(mode):
            warnings.append(f"non-regular directory entry skipped: {child}")
            continue
        lte_guid = _guid_from_filename(child.name)
        if lte_guid is _UNSUPPORTED:
            warnings.append(f"unsupported visible file skipped: {child}")
            continue
        try:
            resolved_child = child.resolve(strict=True)
        except OSError as exc:
            warnings.append(f"could not resolve directory entry; skipped: {child}: {exc}")
            continue
        candidates.append(JsonArtifactCandidate(resolved_child, lte_guid))

    if not candidates:
        raise IngestJsonCommandError(
            f"input directory contains no .json or .json.gz files: {selected}"
        )
    return tuple(candidates), tuple(warnings)


def ingest_json_files(
    connection: sqlite3.Connection,
    input_path: Path,
    *,
    capture_timing: str,
    dry_run: bool,
    minimum_players: int = 0,
    clock: Callable[[], datetime] = utc_now,
) -> JsonIngestRunResult:
    """Validate or ingest every selected artifact, independently by LTE.

    A leaderboard with fewer than minimum_players is recorded as an error instead.
    """

    if capture_timing not in {"delayed", "on-time"}:
        raise IngestJsonCommandError(f"unsupported capture timing: {capture_timing}")
    method = JSON_METHOD_ON_TIME if capture_timing == "on-time" else JSON_METHOD_DELAYED
    candidates, discovery_warnings = discover_json_inputs(input_path)
    duplicate_guids = {
        guid
        for guid, count in Counter(
            candidate.lte_guid for candidate in candidates if candidate.lte_guid
        ).items()
        if count > 1
    }
    duplicate_paths: dict[str, list[str]] = {
        guid: [str(candidate.path) for candidate in candidates if candidate.lte_guid == guid]
        for guid in duplicate_guids
    }
    warnings = list(discovery_warnings)
    for guid in sorted(duplicate_paths):
        warnings.append(
            f"duplicate LTE artifacts rejected for {guid}: "
            + ", ".join(duplicate_paths[guid])
        )

    results: list[JsonIngestFileResult] = []
    for candidate in candidates:
        if candidate.lte_guid in duplicate_guids:
            results.append(
                _failed_result(
                    candidate,
                    method,
                    f"duplicate LTE artifact in selected input: {candidate.lte_guid}",
                )
            )
            continue
        results.append(
            _process_artifact(
                connection,
                candidate,
                method=method,
                dry_run=dry_run,
                minimum_players=minimum_players,
                clock=clock,
            )
        )

    succeeded_outcome = "validated" if dry_run else "imported"
    files_succeeded = sum(result.outcome == succeeded_outcome for result in results)
    files_no_op = sum(result.outcome == "noOp" for result in results)
    files_failed = sum(result.outcome == "failed" for result in results)
    players_validated = sum(
        result.player_count or 0
        for result in results
        if result.outcome in {succeeded_outcome, "noOp"}
        and (result.outcome != "noOp" or dry_run)
    )
    players_inserted = sum(
        result.player_count or 0 for result in results if result.outcome == "imported"
    )
    return JsonIngestRunResult(
        dry_run,
        capture_timing,
        len(candidates),
        files_succeeded,
        files_no_op,
        files_failed,
        players_validated,
        players_inserted,
        tuple(results),
        tuple(warnings),
    )


def _process_artifact(
    connection: sqlite3.Connection,
    candidate: JsonArtifactCandidate,
    *,
    method: str,
    dry_run: bool,
    minimum_players: int,
    clock: Callable[[], datetime],
) -> JsonIngestFileResult:
    lte_guid = candidate.lte_guid
    if not lte_guid:
        return _failed_result(candidate, method, "filename LTE GUID is empty")

    lte_row = fetch_lte(connection, lte_guid)
    if lte_row is None:
        return _failed_result(candidate, method, f"LTE is not present in schedule: {lte_guid}")
    lte_key = lte_row["lteKey"]
    started = False
    artifact_hash: str | None = None
    try:
        initial_stat = read_artifact_stat(candidate.path)
        artifact_hash = sha256_file(candidate.path)
        complete_no_op = validate_existing_state(
            connection,
            lte_row,
            method=method,
            compatible_methods=JSON_METHODS,
            source_name="JSON",
            artifact_path=candidate.path,
            artifact_hash=artifact_hash,
        )
        if complete_no_op and not dry_run:
            player_count = canonical_player_count(connection, lte_key)
            if player_count <= 0:
                raise IngestJsonFileError("completed LTE has no canonical player rows")
            return JsonIngestFileResult(
                lte_guid,
                candidate.path,
                method,
                "noOp",
                player_count,
                None,
                None,
                None,
            )

        if not dry_run:
            enter_in_progress(
                connection,
                lte_key=lte_key,
                method=method,
                compatible_methods=JSON_METHODS,
                source_name="JSON",
                artifact_path=candidate.path,
                artifact_hash=artifact_hash,
                clock=clock,
            )
            started = True

        observed_at = format_file_mtime(initial_stat.mtime_ns)
        parsed = parse_full_json(
            candidate.path,
            lte_guid=lte_guid,
            player_observed_at=observed_at,
            accept_custom_data=method == JSON_METHOD_ON_TIME,
        )
        if parsed.player_count < minimum_players:
            raise IngestJsonFileError(
                f"leaderboard has only {parsed.player_count} players; "
                f"at least {minimum_players} are expected"
            )
        _stage_players(connection, lte_key, parsed)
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
        return JsonIngestFileResult(
            lte_guid,
            candidate.path,
            method,
            outcome,
            parsed.player_count,
            parsed.resolved_player_count,
            parsed.missing_resolved_player_count,
            None,
        )
    except (FullJsonError, IngestJsonFileError, OSError, sqlite3.Error, ValueError) as exc:
        connection.rollback()
        error = _bounded_error(exc)
        if started and artifact_hash is not None:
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
                    IngestJsonFileError(
                        f"{error}; could not record terminal status: {status_exc}"
                    )
                )
        return _failed_result(candidate, method, error)


def _stage_players(
    connection: sqlite3.Connection, lte_key: int, parsed: ParsedFullJson
) -> None:
    connection.execute("DROP TABLE IF EXISTS temp.json_ingest_player")
    connection.execute(
        """
        CREATE TEMP TABLE json_ingest_player (
            lteKey INTEGER NOT NULL,
            playerId TEXT NOT NULL,
            position INTEGER NOT NULL CHECK (position >= 0),
            playerCount INTEGER NOT NULL CHECK (playerCount > position),
            score REAL NOT NULL,
            rankedScore REAL NOT NULL,
            playermetaSequence INTEGER
                CHECK (playermetaSequence IS NULL OR playermetaSequence > 0),
            playermetaAuditCreated TEXT,
            playermetaAuditUpdated TEXT,
            playerObservedAt TEXT NOT NULL,
            playermetaCustomDataAvatarId TEXT,
            playermetaCustomDataLteRank INTEGER,
            customDataAccepted INTEGER NOT NULL
                CHECK (customDataAccepted IN (0, 1)),
            PRIMARY KEY (lteKey, playerId),
            UNIQUE (lteKey, position),
            CHECK (
                customDataAccepted = 1
                OR (
                    playermetaCustomDataAvatarId IS NULL
                    AND playermetaCustomDataLteRank IS NULL
                )
            )
        ) STRICT
        """
    )
    insert_sql = """
        INSERT INTO temp.json_ingest_player (
            lteKey, playerId, position, playerCount, score, rankedScore,
            playermetaSequence, playermetaAuditCreated,
            playermetaAuditUpdated, playerObservedAt,
            playermetaCustomDataAvatarId, playermetaCustomDataLteRank,
            customDataAccepted
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    for batch in _batches(parsed.players, STAGING_BATCH_SIZE):
        connection.executemany(
            insert_sql,
            (
                (
                    lte_key,
                    player.player_id,
                    player.position,
                    player.player_count,
                    player.score,
                    player.ranked_score,
                    player.playermeta_sequence,
                    player.playermeta_audit_created,
                    player.playermeta_audit_updated,
                    player.player_observed_at,
                    player.custom_avatar_id,
                    player.custom_lte_rank,
                    player.custom_data_accepted,
                )
                for player in batch
            ),
        )
    staged = connection.execute(
        """
        SELECT COUNT(*) AS rowCount,
               COUNT(DISTINCT position) AS positionCount,
               COUNT(DISTINCT playerCount) AS reportedCountCount,
               MIN(position) AS minimumPosition,
               MAX(position) AS maximumPosition,
               MIN(playerCount) AS reportedPlayerCount
        FROM temp.json_ingest_player
        WHERE lteKey = ?
        """,
        (lte_key,),
    ).fetchone()
    expected = parsed.player_count
    if not (
        staged["rowCount"] == expected
        and staged["positionCount"] == expected
        and staged["reportedCountCount"] == 1
        and staged["minimumPosition"] == 0
        and staged["maximumPosition"] == expected - 1
        and staged["reportedPlayerCount"] == expected
    ):
        raise IngestJsonFileError("temporary staging failed complete-LTE validation")
    connection.commit()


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
            raise IngestJsonFileError(
                "LTE process state changed before the canonical merge"
            )
        if canonical_player_count(connection, lte_key):
            raise IngestJsonFileError(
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
                lteRegistrationStatus, lteRegistrationObservedAt
            )
            SELECT
                lteKey, playerId, position, playerCount, score, rankedScore,
                playermetaSequence, playermetaAuditCreated,
                playermetaAuditUpdated, playerObservedAt,
                playermetaCustomDataAvatarId, playermetaCustomDataLteRank,
                customDataAccepted, NULL, NULL, NULL, NULL, NULL, NULL, 0, NULL
            FROM temp.json_ingest_player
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


def _batches(values: tuple[object, ...], size: int) -> Iterable[tuple[object, ...]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _bounded_error(exc: BaseException) -> str:
    message = " ".join(str(exc).split()) or type(exc).__name__
    return message[:MAX_DATABASE_ERROR_LENGTH]


def _failed_result(
    candidate: JsonArtifactCandidate, method: str, error: str
) -> JsonIngestFileResult:
    return JsonIngestFileResult(
        candidate.lte_guid,
        candidate.path,
        method,
        "failed",
        None,
        None,
        None,
        error,
    )


_UNSUPPORTED = object()


def _guid_from_filename(name: str) -> str | None | object:
    for suffix in (".json.gz", ".json"):
        if name.endswith(suffix):
            return _CAPTURE_TIME_SUFFIX.sub("", name[: -len(suffix)]) or None
    return _UNSUPPORTED
