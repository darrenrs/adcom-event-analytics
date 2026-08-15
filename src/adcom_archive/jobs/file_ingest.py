"""Shared lifecycle primitives for complete file-backed LTE ingestion."""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from adcom_archive.timestamps import format_timestamp


class FileIngestStateError(ValueError):
    """A file cannot enter or complete the requested LTE process state."""


@dataclass(frozen=True)
class ArtifactStat:
    device: int
    inode: int
    size: int
    mtime_ns: int


def fetch_lte(connection: sqlite3.Connection, lte_guid: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT lteKey, lteGuid, lteName, ingestMethod, ingestFilePath,
               ingestFileSha256, ingestProcessStatus, ingestProcessDateStart,
               ingestProcessDateFinish, ingestProcessLastError
        FROM lte
        WHERE lteGuid = ?
        """,
        (lte_guid,),
    ).fetchone()


def canonical_player_count(connection: sqlite3.Connection, lte_key: int) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM lte_player WHERE lteKey = ?", (lte_key,)
    ).fetchone()[0]


def validate_existing_state(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    method: str,
    compatible_methods: Collection[str],
    source_name: str,
    artifact_path: Path,
    artifact_hash: str,
) -> bool:
    """Validate ownership and return whether this is a completed exact no-op."""

    existing_method = row["ingestMethod"]
    status_value = row["ingestProcessStatus"]
    if existing_method == "unused":
        raise FileIngestStateError("LTE is classified as unused")
    if existing_method is not None and existing_method not in compatible_methods:
        raise FileIngestStateError(
            f"LTE is already classified with incompatible {source_name} method "
            f"{existing_method}"
        )

    canonical_count = canonical_player_count(connection, row["lteKey"])
    if status_value != "complete" and canonical_count:
        raise FileIngestStateError(
            f"canonical player rows exist while {source_name} ingestion is not complete"
        )
    if status_value == "complete":
        if canonical_count <= 0:
            raise FileIngestStateError("completed LTE has no canonical player rows")
        if existing_method == method and row["ingestFileSha256"] == artifact_hash:
            return True
        raise FileIngestStateError(
            "completed LTE conflicts with the selected method or exact artifact SHA-256"
        )
    if status_value == "inProgress":
        if not (
            existing_method == method
            and row["ingestFilePath"] == str(artifact_path)
            and row["ingestFileSha256"] == artifact_hash
        ):
            raise FileIngestStateError(
                "in-progress LTE conflicts with the selected method, path, or SHA-256"
            )
    return False


def enter_in_progress(
    connection: sqlite3.Connection,
    *,
    lte_key: int,
    method: str,
    compatible_methods: Collection[str],
    source_name: str,
    artifact_path: Path,
    artifact_hash: str,
    clock: Callable[[], datetime],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = connection.execute(
            """
            SELECT lteKey, lteGuid, ingestMethod, ingestFilePath,
                   ingestFileSha256, ingestProcessStatus,
                   ingestProcessDateStart, ingestProcessDateFinish,
                   ingestProcessLastError
            FROM lte WHERE lteKey = ?
            """,
            (lte_key,),
        ).fetchone()
        if row is None:
            raise FileIngestStateError(
                "LTE schedule row disappeared before ingestion"
            )
        complete_no_op = validate_existing_state(
            connection,
            row,
            method=method,
            compatible_methods=compatible_methods,
            source_name=source_name,
            artifact_path=artifact_path,
            artifact_hash=artifact_hash,
        )
        if complete_no_op:
            raise FileIngestStateError(
                "LTE completed concurrently before ingestion started"
            )
        if row["ingestProcessStatus"] != "inProgress":
            connection.execute(
                """
                UPDATE lte
                SET ingestMethod = ?, ingestFilePath = ?, ingestFileSha256 = ?,
                    ingestProcessStatus = 'inProgress',
                    ingestProcessDateStart = ?, ingestProcessDateFinish = NULL,
                    ingestProcessLastError = NULL
                WHERE lteKey = ?
                """,
                (
                    method,
                    str(artifact_path),
                    artifact_hash,
                    format_timestamp(clock()),
                    lte_key,
                ),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def process_state_matches(
    connection: sqlite3.Connection,
    *,
    lte_key: int,
    method: str,
    artifact_path: Path,
    artifact_hash: str,
) -> bool:
    row = connection.execute(
        """
        SELECT ingestMethod, ingestFilePath, ingestFileSha256,
               ingestProcessStatus
        FROM lte WHERE lteKey = ?
        """,
        (lte_key,),
    ).fetchone()
    return row is not None and (
        row["ingestMethod"] == method
        and row["ingestFilePath"] == str(artifact_path)
        and row["ingestFileSha256"] == artifact_hash
        and row["ingestProcessStatus"] == "inProgress"
    )


def complete_process(
    connection: sqlite3.Connection,
    *,
    lte_key: int,
    method: str,
    artifact_path: Path,
    artifact_hash: str,
    clock: Callable[[], datetime],
) -> None:
    cursor = connection.execute(
        """
        UPDATE lte
        SET ingestProcessStatus = 'complete',
            ingestProcessDateFinish = ?, ingestProcessLastError = NULL
        WHERE lteKey = ?
          AND ingestMethod = ?
          AND ingestFilePath = ?
          AND ingestFileSha256 = ?
          AND ingestProcessStatus = 'inProgress'
        """,
        (
            format_timestamp(clock()),
            lte_key,
            method,
            str(artifact_path),
            artifact_hash,
        ),
    )
    if cursor.rowcount != 1:
        raise FileIngestStateError("could not atomically complete LTE process state")


def record_terminal_error(
    connection: sqlite3.Connection,
    *,
    lte_key: int,
    method: str,
    artifact_path: Path,
    artifact_hash: str,
    error: str,
    clock: Callable[[], datetime],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            """
            UPDATE lte
            SET ingestProcessStatus = 'error', ingestProcessDateFinish = ?,
                ingestProcessLastError = ?
            WHERE lteKey = ?
              AND ingestMethod = ?
              AND ingestFilePath = ?
              AND ingestFileSha256 = ?
              AND ingestProcessStatus = 'inProgress'
            """,
            (
                format_timestamp(clock()),
                error,
                lte_key,
                method,
                str(artifact_path),
                artifact_hash,
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def read_artifact_stat(path: Path) -> ArtifactStat:
    details = path.lstat()
    if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
        raise FileIngestStateError(
            f"artifact is no longer a regular non-symlink file: {path}"
        )
    return ArtifactStat(
        details.st_dev,
        details.st_ino,
        details.st_size,
        details.st_mtime_ns,
    )


def assert_artifact_unchanged(path: Path, initial: ArtifactStat) -> None:
    if read_artifact_stat(path) != initial:
        raise FileIngestStateError(
            "artifact identity, size, or mtime changed during validation"
        )


def format_file_mtime(mtime_ns: int) -> str:
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    value = datetime.fromtimestamp(seconds, timezone.utc).replace(
        microsecond=nanoseconds // 1_000
    )
    return format_timestamp(value)
