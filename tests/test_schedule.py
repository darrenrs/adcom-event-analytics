from __future__ import annotations

import copy
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from adcom_archive.database import connect_database, initialize_database
from adcom_archive.models import LteSchedule
from adcom_archive.schedule import ScheduleError, parse_schedule_response, sync_schedule


FIXTURE = Path(__file__).parent / "fixtures" / "schedule.json"
REAL_RESPONSE = (
    Path(__file__).parent.parent
    / "investigation"
    / "endpointComparison"
    / "schedule.json"
)


def fixture_payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class ScheduleTests(unittest.TestCase):
    def test_parses_past_active_and_future_adcom_records_only(self) -> None:
        records = parse_schedule_response(fixture_payload())
        self.assertEqual(len(records), 3)
        self.assertEqual(
            {record.lte_guid for record in records},
            {"TEST-PAST-LTE", "TEST-ACTIVE-LTE", "TEST-FUTURE-LTE"},
        )
        active = next(r for r in records if r.lte_guid == "TEST-ACTIVE-LTE")
        self.assertEqual(active.date_from, "2026-08-10T16:00:00.000000Z")

    def test_rejects_duplicate_guid_mismatched_guid_and_invalid_date(self) -> None:
        base = fixture_payload()

        duplicate = copy.deepcopy(base)
        duplicate["data"].append(copy.deepcopy(duplicate["data"][0]))

        mismatch = copy.deepcopy(base)
        mismatch["data"][0]["instance"]["status"]["guid"] = "OTHER-GUID"

        invalid_date = copy.deepcopy(base)
        requirement = invalid_date["data"][0]["instance"]["definition"][
            "requirements"
        ][0]
        requirement["dateTo"] = requirement["dateFrom"]

        for payload, message in (
            (duplicate, "duplicate"),
            (mismatch, "mismatched GUIDs"),
            (invalid_date, "dateFrom must precede"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(
                ScheduleError, message
            ):
                parse_schedule_response(payload)

    def test_rejects_invalid_top_level_date_and_prefix_shapes(self) -> None:
        cases = []

        bad_status = fixture_payload()
        bad_status["status"] = "error"
        cases.append((bad_status, "status is not ok"))

        non_array = fixture_payload()
        non_array["data"] = None
        cases.append((non_array, "data must be an array"))

        missing_date = fixture_payload()
        missing_date["data"][0]["instance"]["definition"]["requirements"] = []
        cases.append((missing_date, "exactly one date requirement"))

        multiple_dates = fixture_payload()
        requirements = multiple_dates["data"][0]["instance"]["definition"][
            "requirements"
        ]
        requirements.append(copy.deepcopy(requirements[0]))
        cases.append((multiple_dates, "exactly one date requirement"))

        bad_prefix = fixture_payload()
        bad_prefix["data"][0]["instance"]["definition"]["segmentDefinition"][
            "configuration"
        ]["SEGMENT_PREFIX"] = "different"
        cases.append((bad_prefix, "mismatched segment prefix"))

        negated = fixture_payload()
        negated["data"][0]["instance"]["definition"]["requirements"][0][
            "not"
        ] = True
        cases.append((negated, "negated date requirement"))

        for payload, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                ScheduleError, message
            ):
                parse_schedule_response(payload)

    def test_sync_is_idempotent_updates_in_place_and_never_deletes(self) -> None:
        records = parse_schedule_response(fixture_payload())
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            try:
                first = sync_schedule(connection, records, dry_run=False)
                second = sync_schedule(connection, records, dry_run=False)
                self.assertEqual((first.inserted, first.updated), (3, 0))
                self.assertEqual(second.unchanged, 3)

                original = connection.execute(
                    "SELECT lteKey FROM lte WHERE lteGuid='TEST-FUTURE-LTE'"
                ).fetchone()[0]
                connection.execute(
                    "UPDATE lte SET ingestMethod='csvNewSchema' WHERE lteGuid='TEST-FUTURE-LTE'"
                )
                connection.commit()

                future = next(r for r in records if r.lte_guid == "TEST-FUTURE-LTE")
                changed = replace(
                    future,
                    lte_name="future-updated",
                    date_to="2026-09-05T15:59:00.000000Z",
                )
                result = sync_schedule(connection, (changed,), dry_run=False)
                row = connection.execute(
                    """
                    SELECT lteKey, lteName, lteDateTo, ingestMethod
                    FROM lte WHERE lteGuid='TEST-FUTURE-LTE'
                    """
                ).fetchone()
                self.assertEqual(result.updated, 1)
                self.assertEqual(row["lteKey"], original)
                self.assertEqual(row["lteName"], "future-updated")
                self.assertEqual(row["ingestMethod"], "csvNewSchema")
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM lte").fetchone()[0], 3
                )
            finally:
                connection.close()

    def test_dry_run_and_failed_batch_write_nothing(self) -> None:
        records = parse_schedule_response(fixture_payload())
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "archive.sqlite"
            initialize_database(database)
            connection = connect_database(database)
            try:
                result = sync_schedule(connection, records, dry_run=True)
                self.assertEqual(result.inserted, 3)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 0)

                invalid = LteSchedule(
                    "INVALID-LTE", "invalid", "2026-02-02", "2026-02-01"
                )
                with self.assertRaises(Exception):
                    sync_schedule(connection, (records[0], invalid), dry_run=False)
                self.assertEqual(connection.execute("SELECT count(*) FROM lte").fetchone()[0], 0)
            finally:
                connection.close()

    @unittest.skipUnless(REAL_RESPONSE.is_file(), "real ignored schedule response unavailable")
    def test_real_ignored_response_has_expected_adcom_population(self) -> None:
        payload = json.loads(REAL_RESPONSE.read_text(encoding="utf-8"))
        records = parse_schedule_response(payload)
        self.assertEqual(len(records), 418)
        self.assertEqual(len({record.lte_guid for record in records}), 418)


if __name__ == "__main__":
    unittest.main()
