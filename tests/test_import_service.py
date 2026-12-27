from __future__ import annotations

import contextlib
import functools
import io
import json
import re
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import analytics_fixtures as game
from adcom_analytics import import_service, site_data, totals
from adcom_analytics.import_service import ImportService, log
from adcom_analytics.site_data import SiteData
from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs import trophy_maximums
from adcom_archive.revrush_calendar import RevRushCalendarError


# The calculation is slow, and the same for every test
calculate_once = functools.cache(trophy_maximums._calculate)
ANY_PLAYFAB_ID = re.compile(r"[0-9A-F]{12,16}")


class ImportServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.enterContext(contextlib.redirect_stderr(self.output))
        self.enterContext(
            patch.object(trophy_maximums, "_calculate", calculate_once)
        )
        self.prepare()

    def prepare(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive_path = self.root / "archive.sqlite"
        self.captures = self.root / "captures"
        self.captures.mkdir()
        initialize_database(self.archive_path)
        self.assets = game.FakeAssets()
        self.game = game.FakeGame()
        self.calendars_available = True
        self.schedule_until = 4
        self.now = game.event_times(4)[1] + timedelta(minutes=5)
        self.start()

    def start(self) -> None:
        """Start the service, as after a stop: only the files on disk are left."""

        self.connection = connect_database(self.archive_path)
        self.addCleanup(self.connection.close)
        self.site = SiteData(self.root / "site")
        self.site.files.mkdir(parents=True, exist_ok=True)
        self.service = ImportService(
            connection=self.connection,
            archive_path=self.archive_path,
            capture_directory=self.captures,
            site=self.site,
            assets=self.assets.server(),
            refresh_schedule=lambda: game.add_schedule(
                self.connection, range(1, self.schedule_until + 1)
            ),
            fetch_calendars=self.fetch_calendars,
            fetch_details=lambda guid: self.game.fetch_details(
                self.connection, self.archive_path, guid, log, lambda: self.now
            ),
            capture_player_ids=(game.player_id(4), "00FFFFFFFFFFFFFF"),
            minimum_players=100,
            clock=lambda: self.now,
        )

    def fetch_calendars(self, versions: list[str]) -> dict[str, Any]:
        if not self.calendars_available:
            raise RevRushCalendarError("not available")
        return {version: [] for version in versions}

    def run_all(self) -> None:
        for _ in range(20):
            if not self.service.run_once():
                return
        self.fail("the service never finished")

    def events(self) -> dict[int, dict[str, Any]]:
        return {event["number"]: event for event in self.read("events")["events"]}

    def read(self, kind: str) -> dict[str, Any]:
        return json.loads(
            game.gzip.decompress(
                (self.site.files / f"{self.site.index()[kind]}.gz").read_bytes()
            )
        )

    # --- Tests -----------------------------------------------------------------------

    def test_a_capture_becomes_a_complete_event(self) -> None:
        game.write_capture(self.captures, 1)
        self.assertTrue(self.service.run_once())
        self.run_all()
        event = self.events()[1]
        self.assertEqual(event["state"], "complete")
        self.assertEqual(event["players"], len(game.results(1)))
        self.assertGreater(event["maximum"], 0)
        self.assertNotIn("state", self.events()[2])
        details = json.loads(
            game.gzip.decompress(
                (self.site.files / f"{event['details']}.gz").read_bytes()
            )
        )
        self.assertEqual(sum(details["joined"]["counts"]), event["players"])
        self.assertEqual([g["group"] for g in details["shortboards"]], [1, 3, 5])
        self.assertEqual(self.read("events")["icons"]["events"], [["stone", "Stone State"]])

        # Nothing more to do, and nothing asked again
        requests = self.game.requests
        before = self.site.index()
        self.assertFalse(self.service.run_once())
        self.start()
        self.run_all()
        self.assertEqual((self.game.requests, self.site.index()), (requests, before))

    def test_the_event_is_on_the_site_while_details_are_fetched(self) -> None:
        game.write_capture(self.captures, 1)
        seen = []
        fetch = self.service.fetch_details
        self.service.fetch_details = lambda guid: (
            seen.append(self.events()[1]),
            fetch(guid),
        )
        self.run_all()
        self.assertEqual(seen[0]["state"], "processing")
        self.assertEqual(seen[0]["players"], len(game.results(1)))

    def test_stopping_anywhere_changes_nothing_in_the_end(self) -> None:
        def contents() -> tuple[Any, ...]:
            index = self.site.index()
            path = self.site.directory / index["totals"]
            with contextlib.closing(totals.open_totals(path)) as connection:
                players = [
                    tuple(row)
                    for row in connection.execute("SELECT * FROM player ORDER BY playerId")
                ]
            return index["events"], index["aggregate"], players

        for key in (1, 2):
            game.write_capture(self.captures, key)
        self.run_all()
        expected = contents()
        places = [
            (import_service, "sync_balance_files"),
            (import_service, "ingest_json_files"),
            (import_service, "update_maximums"),
            (import_service, "save_shortboard_places"),
            (site_data, "build_icons"),
            (site_data, "update_totals"),
            (site_data, "aggregate_statistics"),
            (site_data, "_build_event_files"),
            (site_data, "_write"),
            (totals, "_add_event"),
        ]
        cases = [
            (module, name, call, after)
            for module, name in places
            for call in (1, 2, 3)
            for after in (False, True)
        ]
        for module, name, call, after in cases:
            with self.subTest(name=name, call=call, after=after):
                self.connection.close()
                self.prepare()
                for key in (1, 2):
                    game.write_capture(self.captures, key)
                real = getattr(module, name)
                calls = 0

                def stopping(*arguments: Any, **options: Any) -> Any:
                    nonlocal calls
                    calls += 1
                    if calls == call and not after:
                        raise KeyboardInterrupt
                    result = real(*arguments, **options)
                    if calls == call:
                        raise KeyboardInterrupt
                    return result

                with patch.object(module, name, stopping):
                    with contextlib.suppress(KeyboardInterrupt):
                        self.run_all()
                self.connection.close()
                self.start()
                self.run_all()
                self.assertEqual(contents(), expected)

    def test_details_continue_where_they_stopped(self) -> None:
        game.write_capture(self.captures, 1)
        self.game.stop_at = 60
        with self.assertRaises(KeyboardInterrupt):
            self.run_all()
        self.connection.close()
        self.start()
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "complete")
        # At most one round of four players is asked again
        self.assertLessEqual(self.game.requests, len(game.results(1)) + 4)

    def test_a_very_small_leaderboard_is_not_imported(self) -> None:
        path = game.write_capture(self.captures, 1, count=99)
        game.write_capture(self.captures, 2)
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "error")
        self.assertNotIn("players", self.events()[1])
        self.assertEqual(self.events()[2]["state"], "complete")
        self.assertIn("only 99 players", self.output.getvalue())
        self.assertTrue(path.exists())

    def test_import_does_not_wait_for_the_calendar(self) -> None:
        game.write_capture(self.captures, 1)
        self.calendars_available = False
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "complete")
        self.assertNotIn("maximum", self.events()[1])
        self.calendars_available = True
        self.service.run_once()
        self.assertNotIn("maximum", self.events()[1])
        self.now += timedelta(hours=1)
        self.service.run_once()
        self.assertGreater(self.events()[1]["maximum"], 0)

    def test_import_does_not_need_the_asset_server(self) -> None:
        game.write_capture(self.captures, 1)
        self.assets.offline = True
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "complete")
        self.assertIsNone(self.read("events")["icons"])
        self.assets.offline = False
        self.now += timedelta(hours=1)
        self.service.run_once()
        self.assertIsNotNone(self.read("events")["icons"])
        self.assertTrue((self.site.directory / "favicon.png").is_file())
        self.assertGreater(self.events()[1]["maximum"], 0)

    def test_failed_details_are_an_error_until_they_work(self) -> None:
        game.write_capture(self.captures, 1)
        self.game.fails = True
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "error")
        self.game.fails = False
        requests = self.game.requests
        self.service.run_once()
        self.assertEqual(self.game.requests, requests)
        self.now += timedelta(hours=1)
        self.run_all()
        self.assertEqual(self.events()[1]["state"], "complete")

    def test_a_new_event_is_looked_up_in_the_schedule(self) -> None:
        self.run_all()
        game.write_capture(self.captures, 5)
        self.schedule_until = 5
        self.now = game.event_times(5)[1] + timedelta(minutes=5)
        self.run_all()
        self.run_all()
        self.assertEqual(self.events()[5]["state"], "complete")

    def test_the_log_never_names_a_playfab_id(self) -> None:
        # Player 4 is on the capture list, but not in event 7
        self.schedule_until = 7
        self.now = game.event_times(7)[1] + timedelta(minutes=5)
        game.write_capture(self.captures, 1)
        game.write_capture(self.captures, 7)
        self.game.fails = True
        self.run_all()
        text = self.output.getvalue()
        self.assertIn("playerId=(hidden)", text)
        self.assertIn("player 1 of 2 on the capture list (True Chicken M)", text)
        self.assertIn("player 2 of 2 on the capture list (no known name)", text)
        self.assertEqual(ANY_PLAYFAB_ID.findall(text), [])


if __name__ == "__main__":
    unittest.main()
