from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from adcom_archive.artifacts import sha256_file
from adcom_archive.cli import main
from adcom_archive.database import check_database, connect_database, initialize_database
from adcom_archive.jobs.import_json import (
    IngestJsonCommandError,
    JSON_METHOD_DELAYED,
    JSON_METHOD_ON_TIME,
    discover_json_inputs,
    ingest_json_files,
)


def payload(lte_guid: str, *, invalid_order: bool = False) -> dict:
    second_ranked_score = 101 if invalid_order else 90.25
    return {
        "project": "adcom",
        "status": "ok",
        "error": None,
        "resultMap": {
            "results": {
                "rootResults": {
                    "topResults": {
                        "rankedEntry": [
                            {
                                "leaderboardGuid": lte_guid,
                                "playerId": f"{lte_guid}-PLAYER-A",
                                "position": {"position": 0, "count": 2},
                                "score": 100,
                                "rankedScore": 100.5,
                            },
                            {
                                "leaderboardGuid": lte_guid,
                                "playerId": f"{lte_guid}-PLAYER-B",
                                "position": {"position": 1, "count": 2},
                                "score": 90,
                                "rankedScore": second_ranked_score,
                            },
                        ]
                    }
                }
            },
            "resolvedPlayers": {
                "objectArray": [
                    {
                        "playerId": f"{lte_guid}-PLAYER-A",
                        "sequence": 3,
                        "audit": {
                            "created": "2026-08-13T12:00:00Z",
                            "updated": None,
                        },
                        "customData": {"avatarId": "fixture-avatar", "lteRank": 7},
                    }
                ]
            },
        },
    }


def write_payload(path: Path, value: dict) -> None:
    if path.name.endswith(".json.gz"):
        with gzip.open(path, "wt", encoding="utf-8") as output:
            json.dump(value, output)
    else:
        path.write_text(json.dumps(value), encoding="utf-8")


def add_lte(connection: sqlite3.Connection, lte_guid: str, method: str | None = None) -> int:
    connection.execute(
        """
        INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod)
        VALUES (?, 'fixture', '2026-08-13T00:00:00.000000Z',
                '2026-08-14T00:00:00.000000Z', ?)
        """,
        (lte_guid, method),
    )
    connection.commit()
    return connection.execute(
        "SELECT lteKey FROM lte WHERE lteGuid = ?", (lte_guid,)
    ).fetchone()[0]


@contextmanager
def working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class JsonIngestionTests(unittest.TestCase):
    def test_dry_run_real_import_and_idempotent_reruns(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "LTE-ONE.json.gz"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "LTE-ONE")
            write_payload(artifact, payload("LTE-ONE"))
            mtime_ns = 1_723_569_600_123_456_789
            os.utime(artifact, ns=(mtime_ns, mtime_ns))

            dry = ingest_json_files(
                connection,
                artifact,
                capture_timing="on-time",
                dry_run=True,
            )
            self.assertEqual((dry.files_succeeded, dry.players_validated), (1, 2))
            self.assertEqual(dry.results[0].outcome, "validated")
            lte_before = tuple(
                connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            )
            self.assertTrue(all(value is None for value in lte_before[5:]))
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM lte_player WHERE lteKey=?", (lte_key,)
                ).fetchone()[0],
                0,
            )

            fixed_time = datetime(2026, 8, 13, 18, 0, tzinfo=timezone.utc)
            imported = ingest_json_files(
                connection,
                artifact,
                capture_timing="on-time",
                dry_run=False,
                clock=lambda: fixed_time,
            )
            self.assertEqual((imported.files_succeeded, imported.players_inserted), (1, 2))
            self.assertEqual(imported.results[0].outcome, "imported")
            lte = connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            self.assertEqual(lte["ingestMethod"], JSON_METHOD_ON_TIME)
            self.assertEqual(lte["ingestFilePath"], str(artifact.resolve()))
            self.assertEqual(lte["ingestFileSha256"], sha256_file(artifact))
            self.assertEqual(lte["ingestProcessStatus"], "complete")
            self.assertEqual(lte["ingestProcessDateStart"], "2026-08-13T18:00:00.000000Z")
            self.assertEqual(lte["ingestProcessDateFinish"], "2026-08-13T18:00:00.000000Z")

            players = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position", (lte_key,)
            ).fetchall()
            self.assertEqual(len(players), 2)
            self.assertEqual(players[0]["playerObservedAt"], "2024-08-13T17:20:00.123456Z")
            self.assertEqual(players[0]["playermetaCustomDataAvatarId"], "fixture-avatar")
            self.assertEqual(players[0]["playermetaCustomDataLteRank"], 7)
            self.assertEqual(players[0]["customDataAccepted"], 1)
            self.assertEqual(players[0]["lteRegistrationStatus"], 0)
            self.assertIsNone(players[0]["segmentId"])
            self.assertIsNone(players[1]["playermetaSequence"])
            self.assertEqual(players[1]["customDataAccepted"], 1)

            timestamps = (
                lte["ingestProcessDateStart"],
                lte["ingestProcessDateFinish"],
            )
            no_op = ingest_json_files(
                connection,
                artifact,
                capture_timing="on-time",
                dry_run=False,
            )
            self.assertEqual((no_op.files_no_op, no_op.players_validated), (1, 0))
            self.assertIsNone(no_op.results[0].resolved_player_count)
            dry_no_op = ingest_json_files(
                connection,
                artifact,
                capture_timing="on-time",
                dry_run=True,
            )
            self.assertEqual((dry_no_op.files_no_op, dry_no_op.players_validated), (1, 2))
            self.assertEqual(dry_no_op.results[0].resolved_player_count, 1)
            lte_after = connection.execute(
                "SELECT ingestProcessDateStart, ingestProcessDateFinish FROM lte WHERE lteKey=?",
                (lte_key,),
            ).fetchone()
            self.assertEqual(tuple(lte_after), timestamps)
            self.assertNotEqual(lte_before, tuple(lte))
            connection.close()
            self.assertEqual(check_database(database, verify_artifacts=True).artifacts_checked, 1)

    def test_matching_in_progress_resumes_and_preserves_original_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "LTE-RESUME.json"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "LTE-RESUME")
            write_payload(artifact, payload("LTE-RESUME"))
            artifact = artifact.resolve()
            connection.execute(
                """
                UPDATE lte
                SET ingestMethod=?, ingestFilePath=?, ingestFileSha256=?,
                    ingestProcessStatus='inProgress', ingestProcessDateStart=?
                WHERE lteKey=?
                """,
                (
                    JSON_METHOD_DELAYED,
                    str(artifact),
                    sha256_file(artifact),
                    "2026-08-13T10:00:00.000000Z",
                    lte_key,
                ),
            )
            connection.commit()

            resumed = ingest_json_files(
                connection,
                artifact,
                capture_timing="delayed",
                dry_run=False,
                clock=lambda: datetime(2026, 8, 13, 21, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(resumed.results[0].outcome, "imported")
            row = connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            self.assertEqual(row["ingestProcessStatus"], "complete")
            self.assertEqual(row["ingestProcessDateStart"], "2026-08-13T10:00:00.000000Z")
            self.assertEqual(row["ingestProcessDateFinish"], "2026-08-13T21:00:00.000000Z")
            connection.close()

    def test_completed_changed_hash_conflicts_without_modifying_canonical_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "LTE-CONFLICT.json"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "LTE-CONFLICT")
            original_payload = payload("LTE-CONFLICT")
            write_payload(artifact, original_payload)
            imported = ingest_json_files(
                connection,
                artifact,
                capture_timing="delayed",
                dry_run=False,
            )
            self.assertEqual(imported.files_succeeded, 1)
            before = tuple(
                connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            )
            original_players = [
                tuple(row)
                for row in connection.execute(
                    "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position", (lte_key,)
                ).fetchall()
            ]

            changed_payload = payload("LTE-CONFLICT")
            changed_payload["ignored"] = "different exact bytes"
            write_payload(artifact, changed_payload)
            conflict = ingest_json_files(
                connection,
                artifact,
                capture_timing="delayed",
                dry_run=False,
            )
            self.assertEqual(conflict.files_failed, 1)
            self.assertIn("conflicts", conflict.results[0].error)
            after = tuple(
                connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            )
            after_players = [
                tuple(row)
                for row in connection.execute(
                    "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position", (lte_key,)
                ).fetchall()
            ]
            self.assertEqual(after, before)
            self.assertEqual(after_players, original_players)
            connection.close()

    def test_failure_records_error_and_explicit_retry_replaces_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "LTE-RETRY.json"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "LTE-RETRY")
            write_payload(artifact, payload("LTE-RETRY", invalid_order=True))

            first_time = datetime(2026, 8, 13, 19, 0, tzinfo=timezone.utc)
            failed = ingest_json_files(
                connection,
                artifact,
                capture_timing="delayed",
                dry_run=False,
                clock=lambda: first_time,
            )
            self.assertEqual(failed.files_failed, 1)
            row = connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            self.assertEqual(row["ingestProcessStatus"], "error")
            self.assertIn("rankedScore", row["ingestProcessLastError"])
            original_error = row["ingestProcessLastError"]
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM lte_player").fetchone()[0], 0
            )

            write_payload(artifact, payload("LTE-RETRY"))
            second_time = datetime(2026, 8, 13, 20, 0, tzinfo=timezone.utc)
            retried = ingest_json_files(
                connection,
                artifact,
                capture_timing="delayed",
                dry_run=False,
                clock=lambda: second_time,
            )
            self.assertEqual(retried.files_succeeded, 1)
            row = connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            self.assertEqual(row["ingestMethod"], JSON_METHOD_DELAYED)
            self.assertEqual(row["ingestProcessStatus"], "complete")
            self.assertEqual(row["ingestProcessDateStart"], "2026-08-13T20:00:00.000000Z")
            self.assertEqual(row["ingestProcessLastError"], original_error)
            players = connection.execute("SELECT * FROM lte_player").fetchall()
            self.assertEqual(len(players), 2)
            self.assertTrue(all(player["customDataAccepted"] == 0 for player in players))
            self.assertTrue(
                all(player["playermetaCustomDataAvatarId"] is None for player in players)
            )
            connection.close()

    def test_directory_continues_after_failures_and_rejects_duplicate_lte(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            input_directory = root / "inputs"
            input_directory.mkdir()
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            keys = {guid: add_lte(connection, guid) for guid in ("A-LTE", "B-LTE", "C-LTE")}
            write_payload(input_directory / "A-LTE.json", payload("A-LTE"))
            write_payload(
                input_directory / "B-LTE.json", payload("B-LTE", invalid_order=True)
            )
            write_payload(input_directory / "C-LTE.json", payload("C-LTE"))
            write_payload(input_directory / "C-LTE.json.gz", payload("C-LTE"))
            (input_directory / "notes.txt").write_text("ignored with a warning", encoding="utf-8")
            (input_directory / ".hidden.json").write_text("ignored", encoding="utf-8")
            (input_directory / "nested").mkdir()

            result = ingest_json_files(
                connection,
                input_directory,
                capture_timing="delayed",
                dry_run=False,
            )
            self.assertEqual(result.files_discovered, 4)
            self.assertEqual((result.files_succeeded, result.files_failed), (1, 3))
            self.assertEqual(
                [item.artifact_path.name for item in result.results],
                ["A-LTE.json", "B-LTE.json", "C-LTE.json", "C-LTE.json.gz"],
            )
            self.assertEqual(
                [item.outcome for item in result.results],
                ["imported", "failed", "failed", "failed"],
            )
            self.assertTrue(any("notes.txt" in warning for warning in result.warnings))
            self.assertTrue(any("duplicate LTE" in warning for warning in result.warnings))
            statuses = {
                guid: connection.execute(
                    "SELECT ingestProcessStatus FROM lte WHERE lteKey=?", (key,)
                ).fetchone()[0]
                for guid, key in keys.items()
            }
            self.assertEqual(statuses, {"A-LTE": "complete", "B-LTE": "error", "C-LTE": None})
            connection.close()

    def test_discovery_command_errors_and_symlink_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with self.assertRaises(IngestJsonCommandError):
                discover_json_inputs(root / "missing")
            unsupported = root / "input.txt"
            unsupported.write_text("test", encoding="utf-8")
            with self.assertRaises(IngestJsonCommandError):
                discover_json_inputs(unsupported)
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(IngestJsonCommandError):
                discover_json_inputs(empty)

            input_directory = root / "inputs"
            input_directory.mkdir()
            target = input_directory / ".target"
            target.write_text("test", encoding="utf-8")
            (input_directory / "visible.json").symlink_to(target)
            real = input_directory / "REAL.json"
            write_payload(real, payload("REAL"))
            candidates, warnings = discover_json_inputs(input_directory)
            self.assertEqual([candidate.path.name for candidate in candidates], ["REAL.json"])
            self.assertTrue(any("symlink skipped" in warning for warning in warnings))

    def test_cli_emits_exact_summary_and_requires_no_api_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "CLI-LTE.json"
            (root / ".env").write_text(
                f"ADCOM_DATABASE_PATH={database}\n", encoding="utf-8"
            )
            initialize_database(database)
            connection = connect_database(database)
            add_lte(connection, "CLI-LTE")
            connection.close()
            write_payload(artifact, payload("CLI-LTE"))

            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO) as output, patch(
                    "sys.stderr", new_callable=io.StringIO
                ) as errors:
                    exit_code = main(
                        [
                            "ingest-json",
                            str(artifact),
                            "--capture-timing",
                            "on-time",
                            "--minimum-players",
                            "1",
                            "--dry-run",
                        ]
                    )
            self.assertEqual(exit_code, 0)
            self.assertEqual(errors.getvalue(), "")
            summary = json.loads(output.getvalue())
            self.assertEqual(summary["event"], "json_ingest_complete")
            self.assertEqual(summary["captureTiming"], "on-time")
            self.assertEqual(summary["filesDiscovered"], 1)
            self.assertEqual(summary["filesSucceeded"], 1)
            self.assertEqual(summary["playersValidated"], 2)
            self.assertEqual(summary["playersInserted"], 0)
            self.assertIsInstance(summary["results"], list)
            self.assertEqual(summary["results"][0]["outcome"], "validated")


    def test_capture_name_and_minimum_players(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "LTE-ONE_20260814T000003Z.json.gz"
            initialize_database(database)
            connection = connect_database(database)
            add_lte(connection, "LTE-ONE")
            write_payload(artifact, payload("LTE-ONE"))

            refused = ingest_json_files(
                connection,
                artifact,
                capture_timing="on-time",
                dry_run=False,
                minimum_players=1_000,
            )
            row = connection.execute(
                "SELECT ingestProcessStatus, ingestProcessLastError FROM lte"
            ).fetchone()
            self.assertEqual(refused.files_failed, 1)
            self.assertEqual(row["ingestProcessStatus"], "error")
            self.assertIn("only 2 players", row["ingestProcessLastError"])
            self.assertEqual(
                connection.execute("SELECT count(*) FROM lte_player").fetchone()[0], 0
            )

            # The owner has looked at it and imports it anyway
            imported = ingest_json_files(
                connection, artifact, capture_timing="on-time", dry_run=False
            )
            connection.close()
            self.assertEqual(imported.players_inserted, 2)


if __name__ == "__main__":
    unittest.main()
