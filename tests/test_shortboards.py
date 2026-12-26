from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from adcom_archive.database import connect_database, initialize_database
from adcom_archive.shortboards import (
    events_without_shortboard_places,
    save_shortboard_places,
)


OBSERVED = "2026-01-05T00:00:00.000000Z"


class ShortboardTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "archive.sqlite"
        initialize_database(path)
        self.connection = connect_database(path)
        self.addCleanup(self.connection.close)

    def add_event(self, key: int, method: str, shortboards: list[str | None]) -> None:
        file = (None, None) if method == "missingArchived" else ("/file", "a" * 64)
        enrichment = (
            (None, None, None)
            if method == "csvNewSchema"
            else ("complete", OBSERVED, OBSERVED)
        )
        self.connection.execute(
            """
            INSERT INTO lte (
                lteKey, lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
                ingestFilePath, ingestFileSha256, ingestProcessStatus,
                ingestProcessDateStart, ingestProcessDateFinish,
                ingestEnrichmentStatus, ingestEnrichmentDateStart,
                ingestEnrichmentDateFinish
            ) VALUES (?, ?, 'stone', '2026-01-01', '2026-01-05', ?, ?, ?,
                      'complete', ?, ?, ?, ?, ?)
            """,
            (key, f"event-{key}", method, *file, OBSERVED, OBSERVED, *enrichment),
        )
        self.connection.executemany(
            """
            INSERT INTO lte_player (
                lteKey, playerId, position, playerCount, score, rankedScore,
                playerObservedAt, segmentId, lteRegistrationStatus,
                lteRegistrationObservedAt
            ) VALUES (?, ?, ?, 100, 10, 10, ?, ?, 1, ?)
            """,
            (
                # IDs run opposite to positions, so the order has to come from positions
                (key, f"P{9 - position}", position, OBSERVED, shortboard, OBSERVED)
                for position, shortboard in enumerate(shortboards)
            ),
        )
        self.connection.commit()

    def places(self, key: int) -> list[tuple]:
        return [
            tuple(row)
            for row in self.connection.execute(
                """
                SELECT segmentId, segmentPosition, segmentPlayerCount
                FROM lte_player WHERE lteKey = ? ORDER BY position
                """,
                (key,),
            )
        ]

    def test_places_follow_the_global_order(self) -> None:
        self.add_event(1, "apiJsonIngest", ["a", "b", "a", None, "a", "b"])
        self.assertEqual(events_without_shortboard_places(self.connection), [1])
        self.assertEqual(save_shortboard_places(self.connection, 1), 5)
        self.assertEqual(
            self.places(1),
            [
                ("a", 0, 3),
                ("b", 0, 2),
                ("a", 1, 3),
                (None, None, None),
                ("a", 2, 3),
                ("b", 1, 2),
            ],
        )
        self.assertEqual(events_without_shortboard_places(self.connection), [])
        self.assertEqual(save_shortboard_places(self.connection, 1), 0)

    def test_events_that_can_lack_players_get_no_places(self) -> None:
        self.add_event(1, "csvNewSchema", ["a"])
        self.add_event(2, "csvOldSchema", ["a"])
        self.add_event(3, "missingArchived", ["a"])
        self.assertEqual(events_without_shortboard_places(self.connection), [1])
        for key in (2, 3):
            with self.assertRaises(ValueError):
                save_shortboard_places(self.connection, key)


if __name__ == "__main__":
    unittest.main()
