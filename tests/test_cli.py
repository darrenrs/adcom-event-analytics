from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from adcom_archive.cli import main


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
    (root / ".env").write_text(
        "\n".join(
            (
                f"ADCOM_DATABASE_PATH={database}",
                f"ADCOM_API_BASE_URL={API_BASE_URL}",
                "ADCOM_API_TOKEN=fixture-auth-value",
                "ADCOM_API_TIMEOUT_SECONDS=12",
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
                self.assertEqual(initialized["appliedMigrations"], [1, 2, 3, 4])
                self.assertTrue(database.is_file())

                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["db-check"]), 0)
                    checked = json.loads(output.getvalue())
                self.assertEqual(checked["migrationVersion"], 4)

    def test_schedule_dry_run_then_real_sync(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = write_env(root)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["db-init"]), 0)
                with patch(
                    "adcom_archive.cli.fetch_schedule", return_value=payload
                ) as fetch, patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["sync-schedule", "--dry-run"]), 0)
                    dry_run = json.loads(output.getvalue())
                self.assertEqual(dry_run["inserted"], 3)
                self.assertTrue(dry_run["dryRun"])
                self.assertEqual(fetch.call_args.kwargs["timeout_seconds"], 12)

                connection = sqlite3.connect(database)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 0)
                connection.close()

                with patch(
                    "adcom_archive.cli.fetch_schedule", return_value=payload
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(["sync-schedule"]), 0)
                    synced = json.loads(output.getvalue())
                self.assertEqual(synced["inserted"], 3)
                connection = sqlite3.connect(database)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 3)
                connection.close()


if __name__ == "__main__":
    unittest.main()
