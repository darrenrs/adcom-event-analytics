from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adcom_archive import database as database_module
from adcom_archive.artifacts import sha256_file
from adcom_archive.database import (
    DatabaseError,
    check_database,
    connect_database,
    initialize_database,
    migrations,
)


class DatabaseTests(unittest.TestCase):
    def test_initialization_is_idempotent_and_database_is_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            first = initialize_database(path)
            second = initialize_database(path)
            checked = check_database(path, verify_artifacts=False)

            self.assertTrue(first.created)
            self.assertEqual(
                first.applied_versions, (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
            )
            self.assertFalse(second.created)
            self.assertEqual(second.applied_versions, ())
            self.assertEqual(checked.migration_version, 11)

            connection = connect_database(path)
            try:
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            finally:
                connection.close()

    def test_parent_directory_must_exist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "missing" / "archive.sqlite"
            with self.assertRaisesRegex(DatabaseError, "parent directory"):
                initialize_database(path)

    def test_unrecognized_database_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE unexpected (value TEXT)")
            connection.commit()
            connection.close()
            with self.assertRaisesRegex(DatabaseError, "no recognized"):
                initialize_database(path)

    def test_unknown_or_changed_migration_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = sqlite3.connect(path)
            connection.execute(
                "UPDATE schema_migration SET sha256=? WHERE version=1", ("0" * 64,)
            )
            connection.commit()
            connection.close()
            with self.assertRaisesRegex(DatabaseError, "does not match"):
                check_database(path, verify_artifacts=False)

        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = sqlite3.connect(path)
            connection.execute(
                """
                INSERT INTO schema_migration (version, name, sha256, appliedAt)
                VALUES (12, 'future.sql', ?, '2026-01-01T00:00:00.000000Z')
                """,
                ("0" * 64,),
            )
            connection.commit()
            connection.close()
            with self.assertRaisesRegex(DatabaseError, "unknown migration"):
                check_database(path, verify_artifacts=False)

    def test_unused_migration_preserves_rows_and_enforces_empty_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:1],
            ):
                initialize_database(path)

            connection = connect_database(path)
            try:
                connection.execute(
                    """
                    INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo)
                    VALUES ('PRESERVED-LTE', 'preserved', '2026-01-01', '2026-01-02')
                    """
                )
                lte_key = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='PRESERVED-LTE'"
                ).fetchone()[0]
                connection.execute(
                    """
                    INSERT INTO lte_player (
                        lteKey, playerId, position, playerCount, score, rankedScore,
                        playerObservedAt
                    ) VALUES (?, 'PRESERVED-PLAYER', 0, 1, 1, 1, 'observed')
                    """,
                    (lte_key,),
                )
                connection.commit()
            finally:
                connection.close()

            result = initialize_database(path)
            self.assertEqual(
                result.applied_versions, (2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
            )

            connection = connect_database(path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM lte WHERE lteKey=?",
                        (lte_key,),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM lte_player WHERE lteKey=?",
                        (lte_key,),
                    ).fetchone()[0],
                    1,
                )
                with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot have"):
                    connection.execute(
                        "UPDATE lte SET ingestMethod='unused' WHERE lteKey=?",
                        (lte_key,),
                    )

                connection.execute(
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod
                    ) VALUES ('UNUSED-LTE', 'unused', '2026-01-03', '2026-01-04', 'unused')
                    """
                )
                unused_key = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='UNUSED-LTE'"
                ).fetchone()[0]
                with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot have"):
                    connection.execute(
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt
                        ) VALUES (?, 'NOT-ALLOWED', 0, 1, 1, 1, 'observed')
                        """,
                        (unused_key,),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        UPDATE lte
                        SET ingestProcessStatus='inProgress',
                            ingestProcessDateStart='2026-01-03'
                        WHERE lteKey=?
                        """,
                        (unused_key,),
                    )
            finally:
                connection.close()

    def test_player_count_migration_backfills_and_enforces_not_null(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:2],
            ):
                initialize_database(path)

            connection = connect_database(path)
            try:
                connection.execute(
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod
                    ) VALUES (
                        'OLD-COUNT-MIGRATION', 'fixture', '2026-01-01',
                        '2026-01-02', 'csvOldSchema'
                    )
                    """
                )
                lte_key = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='OLD-COUNT-MIGRATION'"
                ).fetchone()[0]
                connection.executemany(
                    """
                    INSERT INTO lte_player (
                        lteKey, playerId, position, playerCount, score,
                        rankedScore, playerObservedAt
                    ) VALUES (?, ?, ?, NULL, 1, 1, 'observed')
                    """,
                    ((lte_key, "PLAYER-A", 1), (lte_key, "PLAYER-B", 4)),
                )
                connection.commit()
            finally:
                connection.close()

            result = initialize_database(path)
            self.assertEqual(
                result.applied_versions, (3, 4, 5, 6, 7, 8, 9, 10, 11)
            )

            connection = connect_database(path)
            try:
                players = connection.execute(
                    """
                    SELECT position, playerCount
                    FROM lte_player
                    WHERE lteKey = ?
                    ORDER BY position
                    """,
                    (lte_key,),
                ).fetchall()
                self.assertEqual(
                    [(row["position"], row["playerCount"]) for row in players],
                    [(1, 5), (4, 5)],
                )
                player_count_column = next(
                    row
                    for row in connection.execute("PRAGMA table_info(lte_player)")
                    if row["name"] == "playerCount"
                )
                self.assertEqual(player_count_column["notnull"], 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score,
                            rankedScore, playerObservedAt
                        ) VALUES (?, 'NULL-COUNT', 0, NULL, 1, 1, 'observed')
                        """,
                        (lte_key,),
                    )
            finally:
                connection.close()

    def test_player_count_migration_suspends_dependent_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:2],
            ):
                initialize_database(path)

            original_execute_script = database_module._execute_script
            observed_migration_3 = False

            def observe_trigger_state(
                connection: sqlite3.Connection,
                script: str,
            ) -> None:
                nonlocal observed_migration_3
                if script == available_migrations[2].sql:
                    observed_migration_3 = True
                    trigger = connection.execute(
                        """
                        SELECT 1
                        FROM sqlite_master
                        WHERE type = 'trigger'
                          AND name = 'lte_unused_no_players_before_update'
                        """
                    ).fetchone()
                    self.assertIsNone(trigger)
                original_execute_script(connection, script)

            with patch(
                "adcom_archive.database._execute_script",
                side_effect=observe_trigger_state,
            ):
                result = initialize_database(path)

            self.assertTrue(observed_migration_3)
            self.assertEqual(
                result.applied_versions, (3, 4, 5, 6, 7, 8, 9, 10, 11)
            )
            connection = connect_database(path)
            try:
                trigger = connection.execute(
                    """
                    SELECT 1
                    FROM sqlite_master
                    WHERE type = 'trigger'
                      AND name = 'lte_unused_no_players_before_update'
                    """
                ).fetchone()
                self.assertIsNotNone(trigger)
            finally:
                connection.close()

    def test_deferred_index_migration_drops_both_secondary_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:3],
            ):
                initialize_database(path)

            connection = connect_database(path)
            try:
                indexes_before = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_schema WHERE type='index'"
                    )
                }
                self.assertIn("lte_player_player_observation_idx", indexes_before)
                self.assertIn("lte_player_segment_idx", indexes_before)
            finally:
                connection.close()

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (4, 5, 6, 7, 8, 9, 10, 11))

            connection = connect_database(path)
            try:
                indexes_after = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_schema WHERE type='index'"
                    )
                }
                self.assertNotIn("lte_player_player_observation_idx", indexes_after)
                self.assertNotIn("lte_player_segment_idx", indexes_after)
            finally:
                connection.close()

    def test_registration_enrichment_migration_preserves_progress_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:4],
            ):
                initialize_database(path)

            connection = connect_database(path)
            try:
                connection.execute(
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo,
                        ingestMethod, ingestFilePath, ingestFileSha256,
                        ingestProcessStatus, ingestProcessDateStart,
                        ingestProcessDateFinish, ingestEnrichmentStatus,
                        ingestEnrichmentDateStart, ingestEnrichmentDateFinish,
                        ingestEnrichmentLastError
                    ) VALUES (
                        'ENRICH-MIGRATION', 'fixture', '2026-01-01',
                        '2026-01-02', 'csvOldSchema', '/tmp/source.csv', ?,
                        'complete', '2026-01-02', '2026-01-02', 'error',
                        '2026-01-03', '2026-01-04', 'old failure'
                    )
                    """,
                    ("a" * 64,),
                )
                lte_key = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='ENRICH-MIGRATION'"
                ).fetchone()[0]
                connection.execute(
                    """
                    INSERT INTO lte_player (
                        lteKey, playerId, position, playerCount, score,
                        rankedScore, playerObservedAt,
                        lteRegistrationProcessed, lteRegistrationObservedAt
                    ) VALUES (?, 'PLAYER', 0, 1, 10, 10, 'observed', 1, 'later')
                    """,
                    (lte_key,),
                )
                connection.commit()
            finally:
                connection.close()

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (5, 6, 7, 8, 9, 10, 11))

            connection = connect_database(path)
            try:
                columns = {
                    row["name"] for row in connection.execute(
                        "PRAGMA table_info(lte_player)"
                    )
                }
                self.assertIn("lteRegistrationStatus", columns)
                self.assertNotIn("lteRegistrationProcessed", columns)
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT lteRegistrationStatus FROM lte_player
                        WHERE lteKey=? AND playerId='PLAYER'
                        """,
                        (lte_key,),
                    ).fetchone()[0],
                    1,
                )
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestEnrichmentStatus='inProgress',
                        ingestEnrichmentDateFinish=NULL
                    WHERE lteKey=?
                    """,
                    (lte_key,),
                )
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestEnrichmentStatus='complete',
                        ingestEnrichmentDateFinish='2026-01-05'
                    WHERE lteKey=?
                    """,
                    (lte_key,),
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT ingestEnrichmentLastError FROM lte WHERE lteKey=?",
                        (lte_key,),
                    ).fetchone()[0],
                    "old failure",
                )
                connection.execute(
                    """
                    INSERT INTO lte_registration_conflict (
                        lteKey, playerId, conflictType, expectedValue,
                        observedValue, observedAt, httpStatus
                    ) VALUES (?, 'PLAYER', 'registration404', NULL, NULL, 'now', 404)
                    """,
                    (lte_key,),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        UPDATE lte_player
                        SET lteRegistrationStatus=3
                        WHERE lteKey=? AND playerId='PLAYER'
                        """,
                        (lte_key,),
                    )
            finally:
                connection.close()

    def test_player_index_migration_creates_player_first_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()

            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:5],
            ):
                initialize_database(path)

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (6, 7, 8, 9, 10, 11))

            connection = connect_database(path)
            try:
                columns = [
                    row["name"]
                    for row in connection.execute(
                        "PRAGMA index_info('lte_player_player_idx')"
                    )
                ]
                self.assertEqual(columns, ["playerId"])
            finally:
                connection.close()

    def test_constraints_reject_incoherent_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo)
                        VALUES ('BAD-DATES', 'bad', '2026-01-02', '2026-01-01')
                        """
                    )
                connection.rollback()
                connection.execute(
                    """
                    INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo)
                    VALUES ('GOOD-LTE', 'good', '2026-01-01', '2026-01-02')
                    """
                )
                lte_key = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='GOOD-LTE'"
                ).fetchone()[0]
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt, customDataAccepted,
                            playermetaCustomDataAvatarId
                        ) VALUES (?, 'TEST-PLAYER', 0, 1, 1, 1, '2026-01-01', 0, 'avatar')
                        """,
                        (lte_key,),
                    )

                invalid_lte_statements = (
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo,
                        ingestFilePath
                    ) VALUES ('PATH-ONLY', 'test', '1', '2', '/tmp/file')
                    """,
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo,
                        ingestFilePath, ingestFileSha256
                    ) VALUES ('BAD-HASH', 'test', '1', '2', '/tmp/file', 'ABC')
                    """,
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo,
                        ingestProcessStatus, ingestProcessDateStart
                    ) VALUES ('BAD-STATUS', 'test', '1', '2', 'complete', 'start')
                    """,
                )
                for statement in invalid_lte_statements:
                    with self.subTest(statement=statement), self.assertRaises(
                        sqlite3.IntegrityError
                    ):
                        connection.execute(statement)

                invalid_player_statements = (
                    (
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt
                        ) VALUES (?, 'NEGATIVE', -1, 1, 1, 1, 'observed')
                        """,
                        (lte_key,),
                    ),
                    (
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt, lteRegistrationStatus
                        ) VALUES (?, 'NO-OBSERVATION', 1, 2, 1, 1, 'observed', 1)
                        """,
                        (lte_key,),
                    ),
                    (
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt
                        ) VALUES (999999, 'NO-LTE', 2, 3, 1, 1, 'observed')
                        """,
                        (),
                    ),
                )
                for statement, parameters in invalid_player_statements:
                    with self.subTest(statement=statement), self.assertRaises(
                        sqlite3.IntegrityError
                    ):
                        connection.execute(statement, parameters)

                connection.execute(
                    """
                    INSERT INTO lte_player (
                        lteKey, playerId, position, playerCount, score, rankedScore,
                        playerObservedAt
                    ) VALUES (?, 'FIRST', 0, 1, 1, 1, 'observed')
                    """,
                    (lte_key,),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO lte_player (
                            lteKey, playerId, position, playerCount, score, rankedScore,
                            playerObservedAt
                        ) VALUES (?, 'DUPLICATE-POSITION', 0, 1, 1, 1, 'observed')
                        """,
                        (lte_key,),
                    )
            finally:
                connection.close()

    def test_artifact_verification_detects_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            path = root / "archive.sqlite"
            artifact = root / "artifact.json.gz"
            artifact.write_bytes(b"one")
            initialize_database(path)
            connection = connect_database(path)
            try:
                connection.execute(
                    """
                    INSERT INTO lte (
                        lteGuid, lteName, lteDateFrom, lteDateTo,
                        ingestMethod, ingestFilePath, ingestFileSha256,
                        ingestProcessStatus, ingestProcessDateStart,
                        ingestProcessDateFinish
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'complete', ?, ?)
                    """,
                    (
                        "TEST-LTE",
                        "test",
                        "2026-01-01T00:00:00.000000Z",
                        "2026-01-02T00:00:00.000000Z",
                        "apiJsonIngestDelayed",
                        str(artifact),
                        sha256_file(artifact),
                        "2026-01-02T00:00:01.000000Z",
                        "2026-01-02T00:00:02.000000Z",
                    ),
                )
                connection.commit()
            finally:
                connection.close()
            self.assertEqual(
                check_database(path, verify_artifacts=True).artifacts_checked, 1
            )
            artifact.write_bytes(b"two")
            with self.assertRaisesRegex(DatabaseError, "SHA-256 mismatch"):
                check_database(path, verify_artifacts=True)

    def test_missing_archive_migration_preserves_lte_and_revises_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:6],
            ):
                initialize_database(path)
            connection = connect_database(path)
            connection.execute(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod
                ) VALUES (
                    'MISSING', 'missing', '2024-01-01', '2024-01-02',
                    'missingArchived'
                )
                """
            )
            key = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid='MISSING'"
            ).fetchone()[0]
            connection.commit()
            connection.close()

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (7, 8, 9, 10, 11))
            connection = connect_database(path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT lteGuid FROM lte WHERE lteKey=?", (key,)
                    ).fetchone()[0],
                    "MISSING",
                )
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestProcessStatus='complete',
                        ingestProcessDateStart='2024-01-02',
                        ingestProcessDateFinish='2024-01-03'
                    WHERE lteKey=?
                    """,
                    (key,),
                )
                connection.commit()
                self.assertIsNone(
                    connection.execute(
                        "SELECT ingestFilePath FROM lte WHERE lteKey=?", (key,)
                    ).fetchone()[0]
                )
                self.assertEqual(
                    check_database(path, verify_artifacts=True).artifacts_checked,
                    0,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO lte (
                            lteGuid, lteName, lteDateFrom, lteDateTo,
                            ingestMethod, ingestProcessStatus,
                            ingestProcessDateStart, ingestProcessDateFinish
                        ) VALUES (
                            'NO-ARTIFACT', 'bad', '2024-01-01', '2024-01-02',
                            'apiLive', 'complete', '2024-01-02', '2024-01-03'
                        )
                        """
                    )
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("missing_archived_player", tables)
                self.assertIn("missing_archived_probe", tables)
            finally:
                connection.close()

    def test_found_excluded_migration_preserves_probe_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:7],
            ):
                initialize_database(path)
            connection = connect_database(path)
            connection.execute(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo,
                    ingestMethod, ingestProcessStatus,
                    ingestProcessDateStart, ingestProcessDateFinish,
                    ingestProcessLastError
                ) VALUES (
                    'MISSING', 'missing', '2024-01-01', '2024-01-02',
                    'missingArchived', 'error', '2024-01-02', '2024-01-03',
                    'sandbox response'
                )
                """
            )
            lte_key = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid='MISSING'"
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO missing_archived_player (
                    playerId, selectionMethod, topCentile, addedAt
                ) VALUES ('PLAYER', 'manual', NULL, '2024-01-02')
                """
            )
            connection.execute(
                """
                INSERT INTO missing_archived_probe (
                    lteKey, playerId, status, attemptCount, lastHttpStatus,
                    lastAttemptStartedAt, resultsObservedAt, processedAt,
                    lastError
                ) VALUES (
                    ?, 'PLAYER', 'error', 2, 200, 'start', 'observed',
                    'processed', 'sandbox response'
                )
                """,
                (lte_key,),
            )
            connection.commit()
            connection.close()

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (8, 9, 10, 11))
            connection = connect_database(path)
            try:
                probe = connection.execute(
                    "SELECT * FROM missing_archived_probe"
                ).fetchone()
                self.assertEqual(probe["status"], "error")
                self.assertEqual(probe["attemptCount"], 2)
                lte = connection.execute(
                    "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
                ).fetchone()
                self.assertEqual(lte["ingestProcessLastError"], "sandbox response")
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestProcessStatus='inProgress',
                        ingestProcessDateFinish=NULL
                    WHERE lteKey=?
                    """,
                    (lte_key,),
                )
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestProcessStatus='complete',
                        ingestProcessDateFinish='2024-01-04'
                    WHERE lteKey=?
                    """,
                    (lte_key,),
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT ingestProcessLastError FROM lte WHERE lteKey=?",
                        (lte_key,),
                    ).fetchone()[0],
                    "sandbox response",
                )
                connection.execute(
                    """
                    UPDATE missing_archived_probe
                    SET status='foundExcluded'
                    WHERE lteKey=? AND playerId='PLAYER'
                    """,
                    (lte_key,),
                )
                connection.commit()
            finally:
                connection.close()

    def test_missing_archive_process_queue_migration_preserves_lte_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            available_migrations = migrations()
            with patch(
                "adcom_archive.database.migrations",
                return_value=available_migrations[:9],
            ):
                initialize_database(path)
            connection = connect_database(path)
            connection.execute(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo,
                    ingestMethod, ingestProcessStatus,
                    ingestProcessDateStart, ingestProcessDateFinish,
                    ingestProcessLastError
                ) VALUES (
                    'MISSING', 'missing', '2024-01-01', '2024-01-02',
                    'missingArchived', 'complete', '2024-01-02',
                    '2024-01-03', 'historical error'
                )
                """
            )
            missing_key = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid='MISSING'"
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo,
                    ingestMethod, ingestFilePath, ingestFileSha256,
                    ingestProcessStatus, ingestProcessDateStart,
                    ingestProcessDateFinish
                ) VALUES (
                    'API', 'api', '2024-02-01', '2024-02-02', 'apiLive',
                    '/tmp/api', ?, 'complete', '2024-02-02', '2024-02-03'
                )
                """,
                ("a" * 64,),
            )
            api_key = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid='API'"
            ).fetchone()[0]
            connection.commit()
            connection.close()

            result = initialize_database(path)
            self.assertEqual(result.applied_versions, (10, 11))
            connection = connect_database(path)
            try:
                connection.execute(
                    """
                    UPDATE lte
                    SET ingestProcessStatus='queued',
                        ingestProcessDateStart=NULL,
                        ingestProcessDateFinish=NULL
                    WHERE lteKey=?
                    """,
                    (missing_key,),
                )
                queued = connection.execute(
                    "SELECT * FROM lte WHERE lteKey=?", (missing_key,)
                ).fetchone()
                self.assertEqual(queued["ingestProcessStatus"], "queued")
                self.assertIsNone(queued["ingestProcessDateStart"])
                self.assertIsNone(queued["ingestProcessDateFinish"])
                self.assertEqual(
                    queued["ingestProcessLastError"], "historical error"
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        UPDATE lte
                        SET ingestProcessStatus='queued',
                            ingestProcessDateStart=NULL,
                            ingestProcessDateFinish=NULL
                        WHERE lteKey=?
                        """,
                        (api_key,),
                    )
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
