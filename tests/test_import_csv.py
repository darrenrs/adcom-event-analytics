from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from adcom_archive.artifacts import sha256_file
from adcom_archive.cli import main
from adcom_archive.database import check_database, connect_database, initialize_database
from adcom_archive.jobs.file_ingest import FileIngestStateError
from adcom_archive.jobs.import_csv import (
    IngestCsvCommandError,
    discover_csv_inputs,
    ingest_csv_files,
)
from adcom_archive.parsers.csv_common import (
    CSV_METHOD_NEW,
    CSV_METHOD_OLD,
    NEW_HEADER,
    OLD_HEADER,
)


def add_lte(connection, lte_guid: str, method: str | None = None) -> int:
    connection.execute(
        """
        INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod)
        VALUES (?, 'fixture', '2024-01-01T00:00:00.000000Z',
                '2024-01-02T00:00:00.000000Z', ?)
        """,
        (lte_guid, method),
    )
    connection.commit()
    return connection.execute(
        "SELECT lteKey FROM lte WHERE lteGuid=?", (lte_guid,)
    ).fetchone()[0]


def old_rows() -> list[list[str]]:
    return [
        [
            "OLD-PLAYER-A",
            "ignored-guid-a",
            "2023-12-02T01:02:03.456Z",
            "2023-12-01T01:02:03Z",
            "7",
            "1.0",
            "100.0",
            "0.75",
            "1.0",
            "fixtureSPEND:4",
        ],
        [
            "OLD-PLAYER-B",
            "",
            "",
            "",
            "0",
            "3",
            "90",
            "0.5",
            "0",
            "NO DIVISION",
        ],
    ]


def new_rows() -> list[list[str]]:
    return [
        [
            "NEW-PLAYER-A",
            "ignored-guid-a",
            "9",
            "2023-12-01 01:02:03.1234567",
            "2023-12-02 01:02:03.4",
            "1",
            "2",
            "200",
            "0.9",
            "1",
            "fixtureSPEND:8",
            "ignored-type",
            "ignored-suffix",
            "ignored-event-guid",
            "2024-01-01 02:03:04.5",
            "2024-01-01T03:04:05Z",
        ],
        [
            "NEW-PLAYER-B",
            "ignored-guid-b",
            "0",
            "",
            "",
            "2",
            "2",
            "190",
            "0.8",
            "0",
            "NO DIVISION",
            "",
            "",
            "",
            "",
            "",
        ],
    ]


def write_csv(
    path: Path,
    header: tuple[str, ...],
    rows: list[list[str]],
    *,
    bom: bool = False,
) -> None:
    encoding = "utf-8-sig" if bom else "utf-8"
    with path.open("w", encoding=encoding, newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


@contextmanager
def working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class CsvIngestionTests(unittest.TestCase):
    def test_old_player_count_uses_maximum_observed_global_rank(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "OLD-COUNT.csv"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "OLD-COUNT")
            rows = old_rows()
            rows[0][5] = "2"
            rows[1][5] = "5"
            write_csv(artifact, OLD_HEADER, rows)

            result = ingest_csv_files(connection, artifact, dry_run=False)

            self.assertEqual(result.files_succeeded, 1)
            self.assertEqual(result.results[0].position_gap_count, 3)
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
            connection.close()

    def test_mixed_dry_run_import_mapping_and_no_ops(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            inputs = root / "inputs"
            inputs.mkdir()
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            old_key = add_lte(connection, "A-OLD")
            new_key = add_lte(connection, "B-NEW")
            old_path = inputs / "A-OLD.csv"
            new_path = inputs / "B-NEW.csv"
            write_csv(old_path, OLD_HEADER, old_rows())
            write_csv(new_path, NEW_HEADER, new_rows(), bom=True)
            mtime_ns = 1_704_067_200_123_456_789
            os.utime(old_path, ns=(mtime_ns, mtime_ns))
            os.utime(new_path, ns=(mtime_ns, mtime_ns))

            before = [tuple(row) for row in connection.execute("SELECT * FROM lte")]
            dry = ingest_csv_files(connection, inputs, dry_run=True)
            self.assertEqual((dry.files_succeeded, dry.rows_validated), (2, 4))
            self.assertEqual(
                [item.method for item in dry.results],
                [CSV_METHOD_OLD, CSV_METHOD_NEW],
            )
            self.assertEqual(dry.results[0].position_gap_count, 1)
            self.assertEqual(dry.results[0].null_playermeta_count, 1)
            self.assertEqual(
                before, [tuple(row) for row in connection.execute("SELECT * FROM lte")]
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM lte_player").fetchone()[0], 0
            )

            fixed_time = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
            imported = ingest_csv_files(
                connection, inputs, dry_run=False, clock=lambda: fixed_time
            )
            self.assertEqual((imported.files_succeeded, imported.rows_inserted), (2, 4))

            old_players = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position", (old_key,)
            ).fetchall()
            self.assertEqual([row["position"] for row in old_players], [0, 2])
            self.assertEqual([row["playerCount"] for row in old_players], [3, 3])
            self.assertEqual(old_players[0]["segmentId"], "fixtureSPEND:4")
            self.assertEqual(old_players[0]["segmentCategory"], "SPEND")
            self.assertEqual(old_players[0]["segmentNumber"], 4)
            self.assertEqual(old_players[0]["segmentPositionReported"], 0)
            self.assertIsNone(old_players[1]["segmentId"])
            self.assertIsNone(old_players[1]["segmentPositionReported"])
            self.assertTrue(
                all(row["lteRegistrationProcessed"] == 0 for row in old_players)
            )

            new_players = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position", (new_key,)
            ).fetchall()
            self.assertEqual([row["playerCount"] for row in new_players], [2, 2])
            self.assertEqual(new_players[0]["segmentPositionReported"], 0)
            self.assertIsNone(new_players[1]["segmentId"])
            self.assertIsNone(new_players[1]["segmentPositionReported"])
            self.assertEqual(
                new_players[0]["playermetaAuditCreated"],
                "2023-12-01T01:02:03.123456Z",
            )
            self.assertEqual(
                new_players[0]["lteRegistrationCreated"],
                "2024-01-01T02:03:04.500000Z",
            )
            self.assertEqual(
                new_players[0]["playerObservedAt"],
                "2024-01-01T00:00:00.123456Z",
            )
            self.assertTrue(
                all(row["lteRegistrationProcessed"] == 1 for row in new_players)
            )
            self.assertTrue(all(row["customDataAccepted"] == 0 for row in new_players))

            no_op = ingest_csv_files(connection, inputs, dry_run=False)
            self.assertEqual((no_op.files_no_op, no_op.rows_validated), (2, 0))
            dry_no_op = ingest_csv_files(connection, inputs, dry_run=True)
            self.assertEqual((dry_no_op.files_no_op, dry_no_op.rows_validated), (2, 4))
            connection.close()
            self.assertEqual(
                check_database(database, verify_artifacts=True).artifacts_checked, 2
            )

    def test_new_population_failure_records_error_then_retries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "RETRY.csv"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "RETRY")
            broken = new_rows()
            broken[1][6] = "3"
            write_csv(artifact, NEW_HEADER, broken)

            failed = ingest_csv_files(connection, artifact, dry_run=False)
            self.assertEqual(failed.files_failed, 1)
            state = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(state["ingestProcessStatus"], "error")
            self.assertIn("complete coherent", state["ingestProcessLastError"])
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM lte_player").fetchone()[0], 0
            )

            write_csv(artifact, NEW_HEADER, new_rows())
            retried = ingest_csv_files(connection, artifact, dry_run=False)
            self.assertEqual(retried.files_succeeded, 1)
            state = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(state["ingestProcessStatus"], "complete")
            self.assertEqual(state["ingestFileSha256"], sha256_file(artifact))
            connection.close()

    def test_exact_decimal_ordering_and_duplicate_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            add_lte(connection, "DECIMAL")
            rows = old_rows()
            rows[0][6:8] = ["1", "0.0000000000000000001"]
            rows[1][6:8] = ["1", "0.0000000000000000002"]
            artifact = root / "DECIMAL.csv"
            write_csv(artifact, OLD_HEADER, rows)
            result = ingest_csv_files(connection, artifact, dry_run=True)
            self.assertEqual(result.files_failed, 1)
            self.assertIn("rankedScore ordering", result.results[0].error)

            add_lte(connection, "DUPLICATE")
            rows = old_rows()
            rows[1][0] = rows[0][0]
            artifact = root / "DUPLICATE.csv"
            write_csv(artifact, OLD_HEADER, rows)
            result = ingest_csv_files(connection, artifact, dry_run=True)
            self.assertEqual(result.files_failed, 1)
            self.assertIn("UNIQUE constraint", result.results[0].error)
            connection.close()

    def test_invalid_header_id_whitespace_and_division_pair_fail_independently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            inputs = root / "inputs"
            inputs.mkdir()
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            for guid in ("BAD-HEADER", "BAD-ID", "BAD-DIVISION", "GOOD"):
                add_lte(connection, guid)
            write_csv(inputs / "BAD-HEADER.csv", ("unknown",), [["value"]])
            bad_id = new_rows()
            bad_id[0][0] = " PADDED "
            write_csv(inputs / "BAD-ID.csv", NEW_HEADER, bad_id)
            bad_division = new_rows()
            bad_division[1][9] = "2"
            write_csv(inputs / "BAD-DIVISION.csv", NEW_HEADER, bad_division)
            write_csv(inputs / "GOOD.csv", NEW_HEADER, new_rows())

            result = ingest_csv_files(connection, inputs, dry_run=False)
            self.assertEqual((result.files_succeeded, result.files_failed), (1, 3))
            results = {item.lte_guid: item for item in result.results}
            self.assertIsNone(results["BAD-HEADER"].method)
            self.assertIn("whitespace", results["BAD-ID"].error)
            self.assertIn("no-division", results["BAD-DIVISION"].error)
            states = {
                row["lteGuid"]: row["ingestProcessStatus"]
                for row in connection.execute(
                    "SELECT lteGuid, ingestProcessStatus FROM lte"
                )
            }
            self.assertEqual(states["BAD-HEADER"], None)
            self.assertEqual(states["BAD-ID"], "error")
            self.assertEqual(states["BAD-DIVISION"], "error")
            self.assertEqual(states["GOOD"], "complete")
            connection.close()

    def test_source_mutation_after_staging_becomes_terminal_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "MUTATE.csv"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "MUTATE")
            write_csv(artifact, NEW_HEADER, new_rows())
            with patch(
                "adcom_archive.jobs.import_csv.assert_artifact_unchanged",
                side_effect=[None, FileIngestStateError("artifact changed for test")],
            ):
                result = ingest_csv_files(connection, artifact, dry_run=False)
            self.assertEqual(result.files_failed, 1)
            state = connection.execute(
                "SELECT ingestProcessStatus, ingestProcessLastError FROM lte WHERE lteKey=?",
                (lte_key,),
            ).fetchone()
            self.assertEqual(state["ingestProcessStatus"], "error")
            self.assertIn("artifact changed", state["ingestProcessLastError"])
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM lte_player").fetchone()[0], 0
            )
            connection.close()

    def test_container_and_lexical_failures_are_bounded_to_each_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            inputs = root / "inputs"
            inputs.mkdir()
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            for guid in ("BLANK", "NUL", "WIDTH", "MALFORMED", "GOOD"):
                add_lte(connection, guid)

            write_csv(inputs / "BLANK.csv", NEW_HEADER, [])
            nul_rows = new_rows()
            nul_rows[0][0] = "PLAYER\x00ID"
            write_csv(inputs / "NUL.csv", NEW_HEADER, nul_rows)
            write_csv(inputs / "WIDTH.csv", NEW_HEADER, [new_rows()[0][:-1]])
            (inputs / "MALFORMED.csv").write_text(
                ",".join(NEW_HEADER) + '\n"unterminated\n', encoding="utf-8"
            )
            write_csv(inputs / "GOOD.csv", NEW_HEADER, new_rows())

            result = ingest_csv_files(connection, inputs, dry_run=True)
            self.assertEqual((result.files_succeeded, result.files_failed), (1, 4))
            errors = {item.lte_guid: item.error for item in result.results}
            self.assertIn("no data rows", errors["BLANK"])
            self.assertIn("NUL", errors["NUL"])
            self.assertIn("expected 16", errors["WIDTH"])
            self.assertIn("malformed CSV", errors["MALFORMED"])
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM lte_player").fetchone()[0], 0
            )
            connection.close()

    def test_completed_hash_and_incompatible_method_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            lte_key = add_lte(connection, "CONFLICT")
            artifact = root / "CONFLICT.csv"
            write_csv(artifact, NEW_HEADER, new_rows())
            self.assertEqual(
                ingest_csv_files(connection, artifact, dry_run=False).files_succeeded, 1
            )
            before_lte = tuple(
                connection.execute("SELECT * FROM lte WHERE lteKey=?", (lte_key,)).fetchone()
            )
            before_players = [
                tuple(row)
                for row in connection.execute(
                    "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position",
                    (lte_key,),
                )
            ]
            changed = new_rows()
            changed[0][2] = "10"
            write_csv(artifact, NEW_HEADER, changed)
            conflict = ingest_csv_files(connection, artifact, dry_run=False)
            self.assertEqual(conflict.files_failed, 1)
            self.assertIn("conflicts", conflict.results[0].error)
            self.assertEqual(
                before_lte,
                tuple(
                    connection.execute(
                        "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
                    ).fetchone()
                ),
            )
            self.assertEqual(
                before_players,
                [
                    tuple(row)
                    for row in connection.execute(
                        "SELECT * FROM lte_player WHERE lteKey=? ORDER BY position",
                        (lte_key,),
                    )
                ],
            )

            add_lte(connection, "JSON-OWNED", "apiJsonIngestDelayed")
            incompatible = root / "JSON-OWNED.csv"
            write_csv(incompatible, NEW_HEADER, new_rows())
            result = ingest_csv_files(connection, incompatible, dry_run=True)
            self.assertEqual(result.files_failed, 1)
            self.assertIn("incompatible CSV method", result.results[0].error)
            connection.close()

    def test_discovery_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with self.assertRaises(IngestCsvCommandError):
                discover_csv_inputs(root / "missing")
            unsupported = root / "input.CSV"
            unsupported.write_text("test", encoding="utf-8")
            with self.assertRaises(IngestCsvCommandError):
                discover_csv_inputs(unsupported)
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(IngestCsvCommandError):
                discover_csv_inputs(empty)

            inputs = root / "inputs"
            inputs.mkdir()
            target = inputs / ".target"
            target.write_text("test", encoding="utf-8")
            (inputs / "LINK.csv").symlink_to(target)
            (inputs / "notes.txt").write_text("ignored", encoding="utf-8")
            write_csv(inputs / "REAL.csv", NEW_HEADER, new_rows())
            candidates, warnings = discover_csv_inputs(inputs)
            self.assertEqual([item.path.name for item in candidates], ["REAL.csv"])
            self.assertTrue(any("symlink skipped" in item for item in warnings))
            self.assertTrue(any("notes.txt" in item for item in warnings))

    def test_cli_summary_requires_only_database_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "archive.sqlite"
            artifact = root / "CLI-CSV.csv"
            (root / ".env").write_text(
                f"ADCOM_DATABASE_PATH={database}\n", encoding="utf-8"
            )
            initialize_database(database)
            connection = connect_database(database)
            add_lte(connection, "CLI-CSV")
            connection.close()
            write_csv(artifact, NEW_HEADER, new_rows())

            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO) as output, patch(
                    "sys.stderr", new_callable=io.StringIO
                ) as errors:
                    exit_code = main(["ingest-csv", str(artifact), "--dry-run"])
            self.assertEqual(exit_code, 0)
            self.assertEqual(errors.getvalue(), "")
            summary = json.loads(output.getvalue())
            self.assertEqual(summary["event"], "csv_ingest_complete")
            self.assertEqual(summary["filesSucceeded"], 1)
            self.assertEqual(summary["rowsValidated"], 2)
            self.assertEqual(summary["rowsInserted"], 0)
            self.assertEqual(summary["results"][0]["method"], CSV_METHOD_NEW)


if __name__ == "__main__":
    unittest.main()
