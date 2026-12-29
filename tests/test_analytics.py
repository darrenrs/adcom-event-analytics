from __future__ import annotations

import contextlib
import gzip
import json
import re
import sqlite3
import struct
import tempfile
import unittest
from array import array
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urljoin

from fastapi.testclient import TestClient

import analytics_fixtures as game
from adcom_analytics import rules, site_data, totals
from adcom_analytics.archive import load_events, open_archive
from adcom_analytics.daemons import CHECK_AGAIN_AFTER_SECONDS, Daemons
from adcom_analytics.import_service import _only_one
from adcom_analytics.players import clean_playfab_id
from adcom_analytics.site_data import SiteData
from adcom_analytics.website import WEB_ROOT, RateLimit, create_app
from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs.capture_scheduled import (
    scheduled_capture_lock_path,
    scheduled_capture_process_lock,
)
from adcom_archive.jobs.import_json import ingest_json_files
from adcom_archive.shortboards import save_shortboard_places
from adcom_archive.timestamps import format_timestamp


class RuleTests(unittest.TestCase):
    def test_event_types(self) -> None:
        self.assertEqual(
            [rules.event_type(h) for h in (268, 200, 148, 100, 52, 24)], [0, 0, 1, 2, 3, 4]
        )
        self.assertEqual([rules.bracket_type(h) for h in (268, 148, 100, 24)], [0, 0, 1, 3])

    def test_bracket_scores(self) -> None:
        places = [1, 2, 5, 25, 100, 200, 500, 1000, 2500, 5000, 7500, 20000]
        self.assertEqual(
            [round(rules.bracket_score(place, 20_000), 4) for place in places],
            [10, 9.75, 9, 8, 7, 6, 5.625, 5, 3.8333, 3, 2.5, 0],
        )
        # Never worse for a better place, for small and large events
        for players in (101, 119, 1_000, 10_100, 25_000):
            scores = [rules.bracket_score(p, players) for p in range(1, players + 1)]
            self.assertEqual(scores, sorted(scores, reverse=True))

    def test_quarters_and_names(self) -> None:
        self.assertEqual(rules.quarter_name(rules.quarter_of(datetime(2026, 12, 1))), "2026 Q4")
        self.assertEqual(rules.player_name(2433094 % 1456), rules.player_name(2433094))
        self.assertEqual(rules.player_name(2433094), "Prosperous Soldier V")


class AnalyticsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive_path = self.root / "archive.sqlite"
        initialize_database(self.archive_path)
        self.connection = connect_database(self.archive_path)
        self.addCleanup(self.connection.close)
        game.add_schedule(self.connection, range(1, 7))
        self.site = SiteData(self.root / "site")

    def add_events(self, *keys: int) -> None:
        for key in keys:
            path = game.write_capture(self.root, key)
            ingest_json_files(
                self.connection, path, capture_timing="on-time", dry_run=False
            )
            for row in game.results(key):
                self.connection.execute(
                    """
                    UPDATE lte_player SET segmentId = ?, segmentCategory = ?,
                        segmentNumber = ?, lteRegistrationStatus = 1,
                        lteRegistrationObservedAt = 'observed',
                        lteRegistrationCreated = ?, lteRegistrationUpdated = ?
                    WHERE lteKey = ? AND playerId = ?
                    """,
                    (
                        f"stone{row['group']}:{row['shortboard']}",
                        row["group"],
                        row["shortboard"],
                        *(t.strftime("%Y-%m-%dT%H:%M:%S.000000Z") for t in game.event_times(key)),
                        key,
                        row["id"],
                    ),
                )
            self.connection.execute(
                """
                UPDATE lte SET ingestEnrichmentStatus = 'complete',
                    ingestEnrichmentDateStart = ingestProcessDateStart,
                    ingestEnrichmentDateFinish = ingestProcessDateFinish
                WHERE lteKey = ?
                """,
                (key,),
            )
            self.connection.commit()
            save_shortboard_places(self.connection, key)

    def update(self, site: SiteData | None = None, **options: Any) -> bool:
        return (site or self.site).update(self.archive_path, **options)

    def read(self, name: str, site: SiteData | None = None) -> bytes:
        return gzip.decompress(((site or self.site).files / f"{name}.gz").read_bytes())

    def totals(self, site: SiteData | None = None) -> dict[str, list[tuple]]:
        path = (site or self.site).totals_path()
        with contextlib.closing(totals.open_totals(path)) as connection:
            return {
                table: [tuple(r) for r in connection.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("player", "included_event", "quarter_first_number")
            }

    # --- Totals ----------------------------------------------------------------------

    def test_totals_are_right(self) -> None:
        self.add_events(1, 2, 3)
        self.update()
        expected: dict[str, list[int]] = {}
        for key in (1, 2, 3):
            for row in game.results(key):
                entry = expected.setdefault(row["id"], [0, 0])
                entry[0] += 1
                entry[1] += row["trophies"]
        rows = self.totals()["player"]
        self.assertEqual({row[0]: [row[2], row[3]] for row in rows}, expected)
        aggregate = json.loads(self.read(self.site.index()["aggregate"]))
        self.assertEqual(
            [row["trophies"] for row in aggregate["topTrophies"]],
            sorted((trophies for _, trophies in expected.values()), reverse=True)[:10],
        )
        self.assertEqual(
            aggregate["neverMissed"], sum(events == 3 for events, _ in expected.values())
        )
        self.assertEqual(aggregate["accounts"], max(row[1] or 0 for row in rows))

    def test_events_played_covers_the_complete_events_of_the_last_year(self) -> None:
        # Events are a week apart, so event 1 is more than a year before event 54
        game.add_schedule(self.connection, range(54, 58))
        self.add_events(1, 2, 3, 4, 54)
        for key in (2, 4):
            self.connection.execute(
                "UPDATE lte SET ingestMethod = 'missingArchived', "
                "ingestFilePath = NULL, ingestFileSha256 = NULL WHERE lteKey = ?",
                (key,),
            )
        self.connection.commit()
        self.update()

        def events_played() -> dict[str, Any]:
            return json.loads(self.read(self.site.index()["aggregate"]))["eventsPlayed"]

        def expected(*keys: int) -> list[int]:
            played = Counter(row["id"] for key in keys for row in game.results(key))
            counts = Counter(played.values())
            return [counts[events] for events in range(1, len(keys) + 1)]

        shown = events_played()
        self.assertEqual((shown["events"], shown["players"]), (2, expected(3, 54)))
        self.assertEqual(shown["since"], format_timestamp(game.event_times(3)[0]))
        self.assertFalse(shown["isFullYear"])  # It begins with event 2

        self.add_events(56)
        self.update()
        shown = events_played()
        self.assertEqual((shown["events"], shown["players"]), (2, expected(54, 56)))
        self.assertFalse(shown["isFullYear"])  # It begins with event 4

        self.add_events(57)
        self.update()
        self.assertEqual(events_played()["players"], expected(54, 56, 57))
        self.assertTrue(events_played()["isFullYear"])

    def test_adding_events_one_at_a_time_equals_a_rebuild(self) -> None:
        other = SiteData(self.root / "other")
        # Also in another order than they took place
        for key in (2, 1, 4, 3):
            self.add_events(key)
            self.update()
        self.assertEqual(self.site.totals_path().name, "players-1.sqlite")
        self.update(other)
        self.assertEqual(self.totals(), self.totals(other))
        self.assertEqual(self.site.index(), other.index())
        self.update(rebuild=True, workers=2)
        self.assertEqual(self.totals(), self.totals(other))
        self.assertEqual(self.site.totals_path().name, "players-2.sqlite")

    def test_a_changed_event_is_never_counted_twice(self) -> None:
        self.add_events(1, 2)
        self.update()
        before = self.site.index()
        self.assertFalse(self.update())
        self.connection.execute("UPDATE lte SET ingestFileSha256 = ? WHERE lteKey = 1", ("b" * 64,))
        self.connection.execute(
            "UPDATE lte SET ingestProcessDateFinish = '2026-12-01T00:00:00.000000Z' WHERE lteKey = 1"
        )
        self.connection.commit()
        self.assertTrue(self.update())
        self.assertNotEqual(self.site.index()["totals"], before["totals"])
        self.assertEqual({row[2] for row in self.totals()["player"]}, {1, 2})

    def test_a_stopped_rebuild_continues(self) -> None:
        self.add_events(1, 2, 3)
        real = totals._add_event
        added = []

        def stop_at_third(archive: Any, connection: Any, event: Any) -> None:
            if len(added) == 2:
                raise KeyboardInterrupt
            real(archive, connection, event)
            added.append(event.key)

        with patch.object(totals, "_add_event", stop_at_third):
            with self.assertRaises(KeyboardInterrupt):
                self.update()
        self.assertEqual(self.site.index(), {})
        with patch.object(
            totals, "_add_event", side_effect=real
        ) as add:
            self.update()
        self.assertEqual([call.args[2].key for call in add.call_args_list], [3])

    # --- Files of one event ----------------------------------------------------------

    def event(self, key: int) -> dict[str, Any]:
        return json.loads(self.read(self.site.index()["events"]))["events"][key - 1]

    def test_the_player_table_has_every_result(self) -> None:
        self.add_events(1)
        self.update()
        content = self.read(self.event(1)["table"])
        count, score = struct.unpack("<II", content[:8])
        expected = game.results(1)
        self.assertEqual(count, len(expected))
        offset, columns = 8, []
        for code in "IIIIHHBBBB":
            column = array(code)
            size = count * column.itemsize
            column.frombytes(content[offset : offset + size])
            columns.append(column)
            offset += size
        self.assertEqual(offset, len(content))
        drop, step, number, seconds, avatar, shortboard, rank, group, place, size = columns
        groups = {name: rules.SHORTBOARD_GROUPS.index(name) + 1 for name in game.GROUPS}
        global_place = 0
        for i, row in enumerate(expected):
            score -= drop[i]
            global_place += step[i]
            # The game knows neither rank nor icon of a player without a number
            known = row["number"] is not None
            self.assertEqual(
                (score, global_place, rank[i], group[i], shortboard[i], avatar[i]),
                (
                    row["trophies"],
                    row["place"],
                    row["rank"] if known else 0,
                    groups[row["group"]],
                    row["shortboard"],
                    int(known),
                ),
            )
            self.assertEqual(number[i] & 0x7FFFFFFF, row["number"] or 0)
            # A number that two players share is no link
            self.assertEqual(number[i] >> 31, int(row["number"] == game.FIRST_NUMBER + 2))
            mates = [r["place"] for r in expected if (r["group"], r["shortboard"]) == (row["group"], row["shortboard"])]
            self.assertEqual((place[i], size[i]), (mates.index(row["place"]) + 1, len(mates)))
            self.assertEqual(seconds[i], 52 * 3600)

    def test_only_changed_files_are_built(self) -> None:
        self.add_events(1, 2)
        self.update()
        self.add_events(3)
        with patch.object(
            site_data, "_build_event_files", side_effect=site_data._build_event_files
        ) as build:
            self.update()
        self.assertEqual([call.args[2].key for call in build.call_args_list], [3])

    def test_states(self) -> None:
        self.add_events(1, 2)
        self.connection.execute(
            "UPDATE lte SET ingestEnrichmentStatus = 'inProgress', ingestEnrichmentDateFinish = NULL WHERE lteKey = 2"
        )
        self.connection.execute("UPDATE lte SET ingestMethod = 'unused' WHERE lteKey = 3")
        self.connection.commit()
        states = [event.state for event in load_events(self.connection, {})]
        self.assertEqual(states, ["complete", "processing", "none", None, None, None])

    def test_results_without_places_are_not_searched_for_them(self) -> None:
        # The import service does this every minute. Older versions of SQLite, like the
        # one in the Docker image, read every such result if the query lets them
        def steps() -> int:
            count = 0

            def step() -> None:
                nonlocal count
                count += 1

            self.connection.set_progress_handler(step, 1)
            load_events(self.connection, {})
            self.connection.set_progress_handler(None, 0)
            return count

        self.add_events(1)
        with_places = steps()
        self.connection.execute("UPDATE lte SET ingestMethod = 'csvOldSchema' WHERE lteKey = 1")
        self.connection.execute(
            "UPDATE lte_player SET segmentPosition = NULL, segmentPlayerCount = NULL"
        )
        self.connection.commit()
        self.assertLessEqual(steps(), with_places)

    def test_the_archive_opens_with_and_without_another_program(self) -> None:
        for expected in (True, False):
            self.assertEqual(Path(f"{self.archive_path}-wal").exists(), expected)
            with contextlib.closing(open_archive(self.archive_path)) as archive:
                self.assertEqual(len(load_events(archive)), 6)
                with self.assertRaises(sqlite3.OperationalError):
                    archive.execute("DELETE FROM lte")
            if not expected:
                return
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.connection.close()
            # Linux deletes these when the last program closes the archive, macOS does not
            for suffix in ("-wal", "-shm"):
                Path(f"{self.archive_path}{suffix}").unlink(missing_ok=True)

    # --- Website ---------------------------------------------------------------------

    def client(self, **options: Any) -> TestClient:
        app = create_app(
            self.archive_path,
            self.site.directory,
            scheduled_capture_lock_path(self.archive_path),
        )
        return TestClient(app, client=("127.0.0.1", 1), **options)

    def test_a_player_is_found_by_id_and_by_number(self) -> None:
        self.add_events(1, 2)
        self.update()
        client = self.client()
        # Player 20's ID is stored without the leading zeros that the game may show
        wanted = game.player_id(20)
        answer = client.post("/api/player", json={"playFabId": f" 00{wanted.lower()} "})
        self.assertEqual(answer.status_code, 200)
        player = answer.json()
        self.assertEqual((player["number"], player["link"]), (1020, True))
        expected = [
            [key, row["place"], len(game.results(key)), row["trophies"], row["rank"]]
            for key in (1, 2)
            for row in game.results(key)
            if row["id"] == wanted
        ]
        self.assertEqual([row[:5] for row in player["results"]], expected)
        self.assertEqual(client.get("/api/player/1020").json(), player)

        # No number, or a shared one
        for index in (1, 2, 3):
            answer = client.post("/api/player", json={"playFabId": game.player_id(index)})
            self.assertFalse(answer.json()["link"])
        self.assertEqual(client.get(f"/api/player/{game.FIRST_NUMBER + 2}").status_code, 404)
        self.assertEqual(client.get("/api/player/99999999999999999999").status_code, 404)

    def test_status_is_running_only_while_both_services_run(self) -> None:
        capture_lock = scheduled_capture_lock_path(self.archive_path)
        import_lock = self.root / "import.lock"
        now = 0.0
        daemons = Daemons([capture_lock, import_lock], clock=lambda: now)

        def after_a_while() -> bool:
            nonlocal now
            now += CHECK_AGAIN_AFTER_SECONDS
            return daemons.are_running()

        self.assertFalse(after_a_while())  # They never ran
        with scheduled_capture_process_lock(self.archive_path):
            self.assertFalse(after_a_while())
            with _only_one(import_lock):
                self.assertTrue(after_a_while())
            self.assertFalse(after_a_while())
        self.assertFalse(after_a_while())
        # The check itself keeps nothing locked
        with scheduled_capture_process_lock(self.archive_path), _only_one(import_lock):
            self.assertTrue(after_a_while())

        self.assertEqual(self.client().get("/api/status").json(), {"daemon": "stopped"})

    def test_the_commit_is_shown_on_every_page(self) -> None:
        with patch.dict("os.environ", COMMIT_HASH="abc1234"):
            client = self.client()
        for address, status in (("/", 200), ("/event/1", 200), ("/nothing", 404)):
            answer = client.get(address)
            self.assertEqual(answer.status_code, status)
            self.assertIn("text/html", answer.headers["content-type"])
            self.assertIn('<span class="f">abc1234</span> •', answer.text)
        with patch.dict("os.environ", COMMIT_HASH="<b>"):
            self.assertNotIn('class="f"', self.client().get("/").text)

    def test_playfab_ids_are_never_shown(self) -> None:
        self.add_events(1, 2)
        self.update()
        client = self.client()
        ids = [game.player_id(i).encode() for i in range(game.PLAYERS)]
        shown = [self.read(p.name.removesuffix(".gz")) for p in self.site.files.glob("*.gz")]
        self.assertGreaterEqual(len(shown), 6)
        for body in (
            {"playFabId": game.player_id(5)},
            {"playFabId": f"{game.player_id(5)}?"},
            {"playFabId": game.player_id(5)[:-1]},
            {"other": game.player_id(5)},
            [game.player_id(5)],
        ):
            shown.append(client.post("/api/player", json=body).content)
        shown.append(client.get("/api/player/1005").content)
        self.assertEqual(client.get(f"/api/player/{game.player_id(5)}").status_code, 400)
        for content in shown:
            self.assertFalse(any(i in content.upper() for i in ids))

    def test_ids_are_cleaned(self) -> None:
        self.assertEqual(clean_playfab_id(" 00a1b2 "), "A1B2")
        for text in ("", "0000", "XYZ", "1' OR 1=1", "A" * 17):
            self.assertIsNone(clean_playfab_id(text))

    def test_requests_are_limited_for_each_visitor(self) -> None:
        self.add_events(1)
        self.update()
        client = self.client()

        def lookup(address: str) -> int:
            return client.post(
                "/api/player",
                json={"playFabId": game.player_id(5)},
                headers={"X-Forwarded-For": address},
            ).status_code

        self.assertEqual([lookup("9.9.9.9") for _ in range(11)], [200] * 10 + [429])
        # An address the visitor made up does not help, and others are not affected
        self.assertEqual(lookup("1.2.3.4, 9.9.9.9"), 429)
        self.assertEqual(lookup("8.8.8.8"), 200)
        # One home has many IPv6 addresses
        self.assertEqual([lookup(f"2001:db8::{i}") for i in range(1, 12)][-1], 429)
        pages = [client.get("/api/player/1005").status_code for _ in range(61)]
        self.assertEqual(pages, [200] * 60 + [429])

    def test_the_limit_ends_after_a_minute(self) -> None:
        now = 0.0
        limit = RateLimit(2, clock=lambda: now)
        self.assertEqual([limit.allows("a") for _ in range(3)], [True, True, False])
        now = 61.0
        self.assertTrue(limit.allows("a"))

    def test_files_and_headers(self) -> None:
        client = self.client()
        self.assertEqual(client.get("/api/site").status_code, 503)
        self.assertEqual(client.post("/api/player", json={"playFabId": "A1"}).status_code, 503)
        self.add_events(1)
        self.update()
        names = client.get("/api/site").json()
        self.assertEqual(set(names), {"events", "aggregate"})
        packed = client.get(f"/data/{names['events']}")
        plain = client.get(f"/data/{names['events']}", headers={"Accept-Encoding": "identity"})
        self.assertEqual(packed.headers["content-encoding"], "gzip")
        self.assertNotIn("content-encoding", plain.headers)
        self.assertEqual(packed.json(), plain.json())
        self.assertIn("immutable", packed.headers["cache-control"])
        for path in ("site.json", "..%2Fsite.json", "%2E%2E%2Fplayers-1.sqlite", "missing-1.json"):
            self.assertEqual(client.get(f"/data/{path}").status_code, 404, path)
        page = client.get("/")
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["cache-control"], "no-cache")
        links = re.findall(r'(?:src|href)="(static/[^"]+)"', page.text)
        self.assertIn("static/js/main.js", links)
        for link in links:
            self.assertEqual(client.get(f"/{link}").status_code, 200, link)
        self.assertEqual(client.get("/favicon.png").status_code, 404)
        (self.site.directory / "favicon.png").write_bytes(b"podium")
        self.assertEqual(client.get("/favicon.png").content, b"podium")
        for method in ("put", "delete"):
            self.assertEqual(getattr(client, method)("/api/site").status_code, 405)

    def test_every_page_has_its_own_address(self) -> None:
        client = self.client()
        links = re.findall(r'<a href="(?!https:)([^"]*)"', client.get("/").text)
        self.assertEqual(links, ["./", "events", "history", "aggregate"])

        def open_page(path: str, status: int) -> None:
            page = client.get(path)
            self.assertEqual(page.status_code, status, path)
            self.assertIn('<main id="main">', page.text, path)
            # Every other address starts from this one, in any folder that nginx uses
            (base,) = re.findall(r'<base href="([^"]+)" />', page.text)
            for folder in ("", "/some-folder"):
                site = f"https://example.com{folder}"
                self.assertEqual(urljoin(site + path, base), f"{site}/", path)

        for file in WEB_ROOT.rglob("*"):
            if file.suffix in (".html", ".css", ".js"):
                text = file.read_text(encoding="utf-8").replace('<base href="/" />', "")
                self.assertNotRegex(text, r"""(url\(|=["'`]|\(["'`]|: ["'`])/[a-z]""", file)

        for path in ("/", "/events", "/history", "/aggregate"):
            open_page(path, 200)
        for path in ("/event/436", "/history/7", "/player/7"):
            open_page(path, 200)
        # Unknown addresses still open the site, which says that there is no such page
        for path in ("/nothing", "/events/", "/event/x", "/player", "/player/7/x"):
            open_page(path, 404)
        for path in ("/api/nothing", "/data/a/b", "/static/js/nothing.js"):
            page = client.get(path)
            self.assertEqual((page.status_code, page.json()), (404, {"error": "Not found."}))

    def test_moments_are_utc(self) -> None:
        self.assertEqual(
            datetime.fromisoformat(self.updated_event()["start"]), game.FIRST_START.astimezone(UTC)
        )

    def updated_event(self) -> dict[str, Any]:
        self.update()
        return self.event(1)


if __name__ == "__main__":
    unittest.main()
