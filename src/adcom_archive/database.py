"""SQLite initialization, migration validation, checks, and connections."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from adcom_archive.artifacts import sha256_file
from adcom_archive.timestamps import format_timestamp, utc_now


MIGRATION_TABLE = "schema_migration"
REQUIRED_TABLES = {
    MIGRATION_TABLE,
    "balance_file",
    "game_version",
    "lte",
    "lte_player",
    "lte_registration_conflict",
    "lte_trophy_maximum",
    "missing_archived_player",
    "missing_archived_probe",
}
REQUIRED_INDEXES: set[str] = {
    "lte_player_player_idx",
    "missing_archived_probe_status_idx",
}
REQUIRED_TRIGGERS = {
    "lte_unused_no_players_before_update",
    "lte_player_unused_before_insert",
    "lte_player_unused_before_lte_update",
}

# Migration 3 rebuilds lte_player. Older SQLite releases reject the temporary
# missing-table reference from this migration-2 trigger while the replacement
# table is being renamed, even though the whole operation is transactional.
_MIGRATION_3_SUSPENDED_TRIGGERS = ("lte_unused_no_players_before_update",)


class DatabaseError(RuntimeError):
    """The archive database is absent, incompatible, or unhealthy."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    sha256: str
    requires_foreign_keys_off: bool = False


@dataclass(frozen=True)
class DatabaseInitResult:
    database_path: Path
    created: bool
    applied_versions: tuple[int, ...]


@dataclass(frozen=True)
class DatabaseCheckResult:
    database_path: Path
    migration_version: int
    artifacts_checked: int


def migrations() -> tuple[Migration, ...]:
    definitions = (
        (1, "0001_initial.sql", False),
        (2, "0002_unused_ingest_method.sql", True),
        (3, "0003_player_count_not_null.sql", True),
        (4, "0004_defer_secondary_indexes.sql", False),
        (5, "0005_registration_enrichment.sql", True),
        (6, "0006_player_index.sql", False),
        (7, "0007_missing_archive.sql", True),
        (8, "0008_found_excluded_probe.sql", True),
        (9, "0009_process_error_history.sql", True),
        (10, "0010_missing_archive_process_queue.sql", True),
        (11, "0011_statistics.sql", False),
    )
    result = []
    for version, name, requires_foreign_keys_off in definitions:
        sql = files("adcom_archive").joinpath("sql", name).read_text(encoding="utf-8")
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        result.append(
            Migration(version, name, sql, digest, requires_foreign_keys_off)
        )
    return tuple(result)


def connect_database(path: Path) -> sqlite3.Connection:
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        raise DatabaseError(f"could not open SQLite database {path}: {exc}") from exc


def initialize_database(path: Path) -> DatabaseInitResult:
    path = path.absolute()
    if not path.parent.is_dir():
        raise DatabaseError(f"database parent directory does not exist: {path.parent}")
    if path.exists() and not path.is_file():
        raise DatabaseError(f"database path is not a file: {path}")
    created = not path.exists()
    connection = connect_database(path)
    try:
        table_names = _object_names(connection, "table")
        if table_names and MIGRATION_TABLE not in table_names:
            raise DatabaseError(
                "database has tables but no recognized schema_migration table"
            )
        applied: list[int] = []
        if MIGRATION_TABLE not in table_names:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    CREATE TABLE schema_migration (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL UNIQUE,
                        sha256 TEXT NOT NULL,
                        appliedAt TEXT NOT NULL
                    ) STRICT
                    """
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        else:
            _validate_applied_migrations(connection, require_current=False)
        applied_versions = {
            row["version"]
            for row in connection.execute(
                "SELECT version FROM schema_migration"
            ).fetchall()
        }
        pending = [m for m in migrations() if m.version not in applied_versions]
        for migration in pending:
            _apply_migration(connection, migration)
            applied.append(migration.version)
        _validate_applied_migrations(connection, require_current=True)
        return DatabaseInitResult(path, created, tuple(applied))
    except (sqlite3.Error, OSError) as exc:
        raise DatabaseError(f"could not initialize database {path}: {exc}") from exc
    finally:
        connection.close()


def check_database(
    path: Path,
    *,
    verify_artifacts: bool,
    verify_integrity: bool = True,
) -> DatabaseCheckResult:
    path = path.absolute()
    if not path.is_file():
        raise DatabaseError(f"database does not exist: {path}")
    connection = connect_database(path)
    try:
        _validate_applied_migrations(connection, require_current=True)
        tables = _object_names(connection, "table")
        missing_tables = sorted(REQUIRED_TABLES - tables)
        if missing_tables:
            raise DatabaseError("missing tables: " + ", ".join(missing_tables))
        indexes = _object_names(connection, "index")
        missing_indexes = sorted(REQUIRED_INDEXES - indexes)
        if missing_indexes:
            raise DatabaseError("missing indexes: " + ", ".join(missing_indexes))
        triggers = _object_names(connection, "trigger")
        missing_triggers = sorted(REQUIRED_TRIGGERS - triggers)
        if missing_triggers:
            raise DatabaseError("missing triggers: " + ", ".join(missing_triggers))

        if verify_integrity:
            integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
            if [row[0] for row in integrity_rows] != ["ok"]:
                raise DatabaseError(
                    "integrity_check failed: "
                    + "; ".join(row[0] for row in integrity_rows)
                )
            foreign_key_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_rows:
                raise DatabaseError("foreign_key_check reported violations")

        artifacts_checked = 0
        if verify_artifacts:
            rows = connection.execute(
                """
                SELECT lteGuid, ingestFilePath, ingestFileSha256
                FROM lte
                WHERE ingestProcessStatus = 'complete'
                  AND ingestMethod != 'missingArchived'
                ORDER BY lteGuid
                """
            ).fetchall()
            for row in rows:
                artifact_path = Path(row["ingestFilePath"])
                if not artifact_path.is_file():
                    raise DatabaseError(
                        f"artifact does not exist for LTE {row['lteGuid']}: {artifact_path}"
                    )
                actual = sha256_file(artifact_path)
                if actual != row["ingestFileSha256"]:
                    raise DatabaseError(
                        f"artifact SHA-256 mismatch for LTE {row['lteGuid']}: {artifact_path}"
                    )
                artifacts_checked += 1

        version = connection.execute(
            "SELECT max(version) FROM schema_migration"
        ).fetchone()[0]
        return DatabaseCheckResult(path, version, artifacts_checked)
    except sqlite3.Error as exc:
        raise DatabaseError(f"could not check database {path}: {exc}") from exc
    finally:
        connection.close()


def _validate_applied_migrations(
    connection: sqlite3.Connection, *, require_current: bool
) -> None:
    tables = _object_names(connection, "table")
    if MIGRATION_TABLE not in tables:
        raise DatabaseError("schema_migration table is missing")
    expected = {migration.version: migration for migration in migrations()}
    try:
        rows = connection.execute(
            "SELECT version, name, sha256 FROM schema_migration ORDER BY version"
        ).fetchall()
    except sqlite3.Error as exc:
        raise DatabaseError(f"schema_migration table is incompatible: {exc}") from exc
    for row in rows:
        migration = expected.get(row["version"])
        if migration is None:
            raise DatabaseError(
                f"database has unknown migration version {row['version']}"
            )
        if row["name"] != migration.name or row["sha256"] != migration.sha256:
            raise DatabaseError(
                f"migration {row['version']} does not match this application"
            )
    versions = [row["version"] for row in rows]
    if versions != list(range(1, len(versions) + 1)):
        raise DatabaseError("database migration versions are not contiguous")
    if require_current and versions != list(range(1, len(expected) + 1)):
        raise DatabaseError("database has pending migrations; run db-init")


def _record_migration(connection: sqlite3.Connection, migration: Migration) -> None:
    connection.execute(
        """
        INSERT INTO schema_migration (version, name, sha256, appliedAt)
        VALUES (?, ?, ?, ?)
        """,
        (
            migration.version,
            migration.name,
            migration.sha256,
            format_timestamp(utc_now()),
        ),
    )


def _apply_migration(connection: sqlite3.Connection, migration: Migration) -> None:
    if connection.in_transaction:
        raise DatabaseError("cannot apply a migration inside an existing transaction")
    if migration.requires_foreign_keys_off:
        connection.execute("PRAGMA foreign_keys = OFF")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise DatabaseError(
                f"could not disable foreign keys for migration {migration.version}"
            )
    try:
        connection.execute("BEGIN IMMEDIATE")
        suspended_triggers = _suspend_compatibility_triggers(
            connection,
            migration,
        )
        _execute_script(connection, migration.sql)
        for trigger_sql in suspended_triggers:
            connection.execute(trigger_sql)
        if migration.requires_foreign_keys_off:
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise DatabaseError(
                    f"migration {migration.version} introduced foreign-key violations"
                )
        _record_migration(connection, migration)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        if migration.requires_foreign_keys_off:
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise DatabaseError(
                    f"could not re-enable foreign keys after migration {migration.version}"
                )


def _suspend_compatibility_triggers(
    connection: sqlite3.Connection,
    migration: Migration,
) -> tuple[str, ...]:
    if migration.version != 3:
        return ()

    definitions: list[str] = []
    for trigger_name in _MIGRATION_3_SUSPENDED_TRIGGERS:
        row = connection.execute(
            """
            SELECT sql
            FROM sqlite_master
            WHERE type = 'trigger' AND name = ?
            """,
            (trigger_name,),
        ).fetchone()
        if row is None or not row["sql"]:
            raise DatabaseError(
                f"migration 3 requires trigger {trigger_name} from migration 2"
            )
        definitions.append(row["sql"])
        connection.execute(f'DROP TRIGGER "{trigger_name}"')
    return tuple(definitions)


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            if statement.strip():
                connection.execute(statement)
            statement = ""
    if statement.strip():
        raise DatabaseError("migration ends with an incomplete SQL statement")


def _object_names(connection: sqlite3.Connection, object_type: str) -> set[str]:
    try:
        return {
            row[0]
            for row in connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = ? AND name NOT LIKE 'sqlite_%'
                """,
                (object_type,),
            ).fetchall()
        }
    except sqlite3.Error as exc:
        raise DatabaseError(f"could not inspect SQLite schema: {exc}") from exc
