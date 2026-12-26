from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import httpx

from adcom_archive.asset_server import AssetServer, AssetServerError
from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs.trophy_maximums import (
    events_without_current_maximum,
    finished_events,
    save_balance_files,
    set_game_version,
    sync_balance_files,
    update_maximums,
)
from adcom_archive.revrush_calendar import RevRushCalendarError, fetch_calendars
from test_trophy_maximums import small_balance


NOW = datetime(2026, 3, 1, tzinfo=UTC)


def rush(start: str, end: str, multiplier: int = 2) -> dict:
    return {
        "id": "rush-1",
        "displayName": "Trophies",
        "type": "rev_rush",
        "isActive": True,
        "priority": 0,
        "startTime": start,
        "endTime": end,
        "data": {
            "ModificationPairs": [
                {
                    "Original": {
                        "ModificationType": "Variables",
                        "Overrides": [
                            {
                                "Key": "calendar_trophy_count_multiplier",
                                "Value": multiplier,
                            }
                        ],
                    }
                }
            ]
        },
    }


class SavedMaximumTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "archive.sqlite"
        initialize_database(path)
        self.connection = connect_database(path)
        self.addCleanup(self.connection.close)
        self.content = json.dumps(small_balance()).encode()
        for key, start, end in (
            (1, "2026-01-01", "2026-01-02"),
            (2, "2026-02-01", "2026-02-02"),
            (3, "2026-02-28", "2026-03-03"),
        ):
            self.connection.execute(
                """
                INSERT INTO lte (lteKey, lteGuid, lteName, lteDateFrom, lteDateTo)
                VALUES (?, ?, 'stone', ?, ?)
                """,
                (
                    key,
                    f"event-{key}",
                    f"{start}T16:00:00.000000Z",
                    f"{end}T16:00:00.000000Z",
                ),
            )
        self.connection.commit()

    def save(self, version: str, day: str, content: bytes | None = None) -> None:
        set_game_version(self.connection, version, day)
        save_balance_files(
            self.connection, version, {"stone": content or self.content}, now=NOW
        )

    def targets(self) -> list:
        return finished_events(self.connection, now=NOW)

    def test_an_event_keeps_the_version_it_started_with(self) -> None:
        self.save("6.1", "2025-12-01")
        self.save("6.2", "2026-01-02")
        self.assertEqual(
            [(t.lte_key, t.event.balance_version) for t in self.targets()],
            [(1, "6.1"), (2, "6.2")],
        )
        set_game_version(self.connection, "6.2", "2026-02-02")
        self.assertEqual(self.targets()[1].event.balance_version, "6.1")

    def test_only_changed_events_are_calculated_again(self) -> None:
        self.save("6.1", "2025-12-01")
        calendars = {"6.1": []}
        first = update_maximums(self.connection, self.targets(), calendars)
        self.assertEqual((first.calculated, first.failed), ((1, 2), {}))
        again = update_maximums(self.connection, self.targets(), calendars)
        self.assertEqual((again.calculated, again.unchanged), ((), 2))

        before = self.maximums()
        calendars = {"6.1": [rush("2026-02-01T00:00:00Z", "2026-02-03T00:00:00Z")]}
        changed = update_maximums(self.connection, self.targets(), calendars)
        self.assertEqual(changed.calculated, (2,))
        after = self.maximums()
        self.assertEqual(after[1], before[1])
        self.assertGreater(after[2], before[2])

        parallel = {"6.1": [rush("2026-01-01T00:00:00Z", "2026-02-03T00:00:00Z")]}
        result = update_maximums(
            self.connection, self.targets(), parallel, workers=2
        )
        self.assertEqual(result.calculated, (1, 2))
        self.assertEqual(self.maximums()[2], after[2])

    def maximums(self) -> dict[int, int]:
        return dict(
            tuple(row)
            for row in self.connection.execute(
                "SELECT lteKey, maximumYear FROM lte_trophy_maximum"
            )
        )

    def test_missing_or_unreadable_files_leave_no_maximum(self) -> None:
        self.save("6.1", "2026-01-15", b'{"Unknown": "format"}')
        result = update_maximums(self.connection, self.targets(), {"6.1": []})
        self.assertEqual(set(result.failed), {1, 2})
        self.assertIn("no game version", result.failed[1])
        self.assertEqual(self.maximums(), {})

    def test_another_format_of_the_same_file_is_not_new(self) -> None:
        self.save("6.1", "2025-12-01")
        self.save("6.1", "2025-12-01", json.dumps(small_balance(), indent=2).encode())
        self.assertEqual(
            self.connection.execute("SELECT count(*) FROM balance_file").fetchone()[0], 1
        )

    def test_file_changed_within_a_version(self) -> None:
        set_game_version(self.connection, "6.1", "2025-12-01")
        for day, content in ((5, b"early"), (20, b"late")):
            save_balance_files(
                self.connection,
                "6.1",
                {"stone": content},
                now=datetime(2026, 1, day, tzinfo=UTC),
            )
        first, second = (t.balance_file_id for t in self.targets())
        self.assertEqual((first, second), (1, 2))

    def test_events_to_calculate(self) -> None:
        self.save("6.1", "2025-12-01")
        # Not imported yet, so not on the list
        self.assertEqual(events_without_current_maximum(self.connection, now=NOW), [])
        self.connection.execute(
            """
            UPDATE lte SET ingestMethod = 'missingArchived',
                ingestProcessStatus = 'complete', ingestProcessDateStart = 'x',
                ingestProcessDateFinish = 'x'
            """
        )
        pending = events_without_current_maximum(self.connection, now=NOW)
        self.assertEqual([t.lte_key for t in pending], [1, 2])
        update_maximums(self.connection, pending, {"6.1": []})
        self.assertEqual(events_without_current_maximum(self.connection, now=NOW), [])


class AssetServerTests(unittest.TestCase):
    def test_new_version_counts_from_the_update_of_the_asset_server(self) -> None:
        answers = {
            "/": {
                "titles": {
                    "6bf5": {
                        "dataVersion": "6.9",
                        "jobCompleteAt": "2026-02-03T04:05:06+00:00",
                    }
                }
            },
            "/assets/6bf5/balance_manifest.json": {
                "balances": [
                    {"balanceId": "evergreen", "assetBalanceId": "evergreen"},
                    {"balanceId": "stone-bal-4", "assetBalanceId": "stone"},
                ]
            },
            "/assets/6bf5/stone/balance.json": {"Any": "balance"},
        }

        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path not in answers:
                return httpx.Response(404)
            return httpx.Response(200, json=answers[request.url.path])

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            self.addCleanup(connection.close)
            with AssetServer(
                "http://assets.invalid", transport=httpx.MockTransport(answer)
            ) as assets:
                self.assertEqual(sync_balance_files(connection, assets), 1)
                self.assertEqual(sync_balance_files(connection, assets), 0)
                with self.assertRaises(AssetServerError):
                    assets.file("missing.json")
            self.assertEqual(
                tuple(connection.execute("SELECT * FROM game_version").fetchone()),
                ("6.9", "2026-02-03"),
            )

    def test_calendar_errors_do_not_name_the_address(self) -> None:
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url}")

        with self.assertRaises(RevRushCalendarError) as caught:
            fetch_calendars(
                ["6.9"],
                base_url="http://game.invalid",
                token="secret",
                transport=httpx.MockTransport(fail),
            )
        self.assertNotIn("game.invalid", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
