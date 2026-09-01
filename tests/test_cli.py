from __future__ import annotations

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

from adcom_archive.cli import main
from adcom_archive.jobs.capture_scheduled import ScheduledCaptureInterrupted


FIXTURE = Path(__file__).parent / "fixtures" / "schedule.json"
API_BASE_URL = "https" + "://api.invalid"


@contextmanager
def working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def write_env(root: Path) -> Path:
    database = root / "archive.sqlite"
    raw = root / "raw"
    (root / ".env").write_text(
        "\n".join(
            (
                f"ADCOM_DATABASE_PATH={database}",
                f"ADCOM_RAW_CAPTURE_DIRECTORY={raw}",
                f"ADCOM_API_BASE_URL={API_BASE_URL}",
                "ADCOM_API_TOKEN=fixture-auth-value",
                "ADCOM_API_TIMEOUT_SECONDS=12",
                "ADCOM_ANCHOR_PLAYER_IDS=PLAYER-ONE,PLAYER-TWO",
                "ADCOM_CAPTURE_RETRY_DELAY_SECONDS=3",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    return database


class CliTests(unittest.TestCase):
    def test_help_does_not_require_env(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with working_directory(Path(temporary_directory)):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as raised:
                        main(["--help"])
        self.assertEqual(raised.exception.code, 0)

    def test_db_init_and_db_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = write_env(root)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["db-init"]), 0)
                    initialized = json.loads(output.getvalue())
                self.assertEqual(
                    initialized["appliedMigrations"], [1, 2, 3, 4, 5, 6, 7, 8, 9]
                )
                self.assertTrue(database.is_file())

                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["db-check"]), 0)
                    checked = json.loads(output.getvalue())
                self.assertEqual(checked["migrationVersion"], 9)

    def test_enrichment_scope_and_limit_are_explicit(self) -> None:
        parser_errors = (
            ["enrich-registration"],
            ["enrich-registration", "--all", "--lte-guid", "LTE"],
            ["enrich-registration", "--all", "--limit", "0"],
            ["enrich-registration", "--all", "--no-write"],
        )
        for arguments in parser_errors:
            with self.subTest(arguments=arguments), patch(
                "sys.stderr", new_callable=io.StringIO
            ), self.assertRaises(SystemExit) as raised:
                main(arguments)
            self.assertEqual(raised.exception.code, 2)

    def test_missing_archive_cli_sync_and_scope_validation(self) -> None:
        parser_errors = (
            ["missing-archive", "probe"],
            ["missing-archive", "probe", "--all", "--lte-guid", "LTE"],
            ["missing-archive", "probe", "--all", "--no-write"],
            ["missing-archive", "sync-cohort", "--top-centile", "0"],
            [
                "missing-archive", "sync-cohort", "--player-id", "PLAYER",
                "--top-centile", "0.01",
            ],
        )
        for arguments in parser_errors:
            with self.subTest(arguments=arguments), patch(
                "sys.stderr", new_callable=io.StringIO
            ), self.assertRaises(SystemExit) as raised:
                main(arguments)
            self.assertEqual(raised.exception.code, 2)

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            write_env(root)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(
                        main(
                            [
                                "missing-archive", "sync-cohort",
                                "--player-id", "PLAYER",
                                "--reason", "manualRequest",
                            ]
                        ),
                        0,
                    )
                    summary = json.loads(output.getvalue())
                self.assertEqual(summary["addedPlayers"], 1)
                self.assertEqual(summary["reason"], "manualRequest")
                self.assertEqual(summary["pairsAdded"], 0)

    def test_enrichment_rejects_unknown_guid_after_lightweight_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            write_env(root)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch(
                    "adcom_archive.cli.check_database"
                ) as database_check, patch(
                    "sys.stdout", new_callable=io.StringIO
                ) as output:
                    self.assertEqual(
                        main(
                            [
                                "enrich-registration",
                                "--lte-guid",
                                "YOUR-LTE-GUID",
                                "--limit",
                                "10",
                                "--dry-run",
                            ]
                        ),
                        1,
                    )
                database_check.assert_called_once_with(
                    root / "archive.sqlite",
                    verify_artifacts=False,
                    verify_integrity=False,
                )
                self.assertIn("not scheduled", json.loads(output.getvalue())["error"])

    def test_schedule_dry_run_then_real_sync(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = write_env(root)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch(
                    "adcom_archive.schedule.fetch_schedule", return_value=payload
                ) as fetch, patch(
                    "adcom_archive.schedule.utc_now",
                    return_value=datetime(
                        2026, 8, 23, tzinfo=timezone.utc
                    ),
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["sync-schedule", "--dry-run"]), 0)
                    dry_run = json.loads(output.getvalue())
                self.assertEqual(dry_run["inserted"], 3)
                self.assertTrue(dry_run["dryRun"])
                self.assertEqual(fetch.call_args.kwargs["timeout_seconds"], 12)

                connection = sqlite3.connect(database)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 0)
                connection.close()

                with patch(
                    "adcom_archive.schedule.fetch_schedule", return_value=payload
                ), patch(
                    "adcom_archive.schedule.utc_now",
                    return_value=datetime(
                        2026, 8, 23, tzinfo=timezone.utc
                    ),
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["sync-schedule"]), 0)
                    synced = json.loads(output.getvalue())
                self.assertEqual(synced["inserted"], 3)
                connection = sqlite3.connect(database)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 3)
                connection.close()

    def test_capture_scheduled_uses_lightweight_check_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = write_env(root)
            (root / "raw").mkdir()
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch(
                    "adcom_archive.cli.check_database"
                ) as database_check, patch(
                    "adcom_archive.cli.run_scheduled_capture"
                ) as run:
                    self.assertEqual(main(["capture-scheduled"]), 0)

            database_check.assert_called_once_with(
                database,
                verify_artifacts=False,
                verify_integrity=False,
            )
            self.assertEqual(run.call_args.kwargs["database_path"], database)
            self.assertEqual(run.call_args.kwargs["output_directory"], root / "raw")
            self.assertEqual(
                run.call_args.kwargs["player_ids"],
                ("PLAYER-ONE", "PLAYER-TWO"),
            )

    def test_capture_scheduled_interruption_has_command_specific_event(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            write_env(root)
            (root / "raw").mkdir()
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch(
                    "adcom_archive.cli.run_scheduled_capture",
                    side_effect=ScheduledCaptureInterrupted(),
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["capture-scheduled"]), 130)
            self.assertEqual(
                json.loads(output.getvalue())["event"],
                "scheduled_capture_interrupted",
            )


if __name__ == "__main__":
    unittest.main()
