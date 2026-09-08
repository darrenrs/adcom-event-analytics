from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import httpx

from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs.enrich_registration import EnrichmentPolicy
from adcom_archive.jobs.missing_archive import (
    MissingArchiveCommandError,
    missing_archive_status,
    probe_missing_archive,
    sync_cohort,
)
from adcom_archive.timestamps import format_timestamp
from tests.test_individual_results import found_payload


API_BASE_URL = "https" + "://api.invalid"
TARGET_GUID = "TEST-LTE"
NOW = datetime(2026, 8, 30, 12, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)


def policy_for_test(*, concurrency: int = 2) -> EnrichmentPolicy:
    return EnrichmentPolicy(
        concurrency=concurrency,
        requests_per_second=1_000_000,
        timeout_seconds=1,
        absence_retry_delay_seconds=0,
        rate_limit_retry_delay_seconds=0,
        transient_retry_delay_seconds=0,
    )


def add_target(connection, *, guid: str = TARGET_GUID) -> int:
    connection.execute(
        """
        INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo)
        VALUES (?, 'Fixture LTE',
                '2024-01-01T00:00:00.000000Z',
                '2024-01-02T00:00:00.000000Z')
        """,
        (guid,),
    )
    connection.commit()
    return connection.execute(
        "SELECT lteKey FROM lte WHERE lteGuid=?", (guid,)
    ).fetchone()[0]


def add_qualifying_source(connection) -> None:
    connection.execute(
        """
        INSERT INTO lte (
            lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
            ingestFilePath, ingestFileSha256, ingestProcessStatus,
            ingestProcessDateStart, ingestProcessDateFinish
        ) VALUES (
            'SOURCE', 'Source', '2025-01-01T00:00:00.000000Z',
            '2025-01-02T00:00:00.000000Z', 'apiLive', '/tmp/source', ?,
            'complete', '2025-01-02T00:00:00.000000Z',
            '2025-01-02T00:00:01.000000Z'
        )
        """,
        ("a" * 64,),
    )
    key = connection.execute(
        "SELECT lteKey FROM lte WHERE lteGuid='SOURCE'"
    ).fetchone()[0]
    connection.executemany(
        """
        INSERT INTO lte_player (
            lteKey, playerId, position, playerCount, score, rankedScore,
            playerObservedAt
        ) VALUES (?, ?, ?, 2, 1, 1, 'observed')
        """,
        ((key, "TOP", 0), (key, "BOTTOM", 1)),
    )
    connection.commit()


def exact_not_found() -> dict[str, object]:
    return {
        "project": "adcom",
        "data": None,
        "status": "error",
        "error": "Cannot find specified user",
        "resultMap": None,
    }


def player_from_request(request: httpx.Request) -> str:
    return unquote(request.url.path.split("/players/", 1)[1].split("/", 1)[0])


class MissingArchiveTests(unittest.TestCase):
    def test_probe_progress_is_reported_per_hundred_not_per_wave(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            add_target(connection)
            connection.executemany(
                """
                INSERT INTO missing_archived_player (
                    playerId, selectionMethod, topCentile, reason, addedAt
                ) VALUES (?, 'manual', NULL, NULL, 'observed')
                """,
                ((f"PLAYER{number:03d}",) for number in range(100)),
            )
            connection.commit()
            progress: list[tuple[str, str, bool]] = []
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(404, json=exact_not_found())
                )
            )
            try:
                result = asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(concurrency=6),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=None,
                        limit=100,
                        dry_run=True,
                        client=client,
                        clock=lambda: NOW,
                        log=lambda event, message, error: progress.append(
                            (event, message, error)
                        ),
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual(result.terminal_completions, 100)
            self.assertEqual(
                progress,
                [
                    (
                        "missing_archive_progress",
                        (
                            f"lteGuid={TARGET_GUID} terminalCompletions=100 "
                            "requests=100"
                        ),
                        False,
                    )
                ],
            )
            connection.close()

    def test_sync_cohort_default_selection_and_manual_batch_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            add_qualifying_source(connection)

            first = sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id=None,
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )
            self.assertEqual((first.added_players, first.cohort_total), (1, 1))
            self.assertEqual(
                tuple(connection.execute(
                    "SELECT playerId, selectionMethod, topCentile "
                    "FROM missing_archived_player"
                ).fetchone()),
                ("TOP", "topCentile", 0.01),
            )

            player_file = Path(temporary_directory) / "players.txt"
            player_file.write_text("TOP\nMANUAL\n", encoding="utf-8")
            manual = sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id=None,
                player_file=player_file,
                reason="neverMissedRecordedLtes",
                dry_run=False,
                clock=lambda: NOW,
            )
            self.assertEqual((manual.existing_players, manual.added_players), (1, 1))
            rows = connection.execute(
                """
                SELECT playerId, selectionMethod, topCentile, reason
                FROM missing_archived_player ORDER BY playerId
                """
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in rows],
                [
                    ("MANUAL", "manual", None, "neverMissedRecordedLtes"),
                    ("TOP", "topCentile", 0.01, None),
                ],
            )
            rerun = sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id=None,
                player_file=player_file,
                reason="differentReason",
                dry_run=False,
                clock=lambda: NOW,
            )
            self.assertEqual((rerun.added_players, rerun.pairs_added), (0, 0))
            self.assertEqual(
                connection.execute(
                    "SELECT reason FROM missing_archived_player WHERE playerId='MANUAL'"
                ).fetchone()[0],
                "neverMissedRecordedLtes",
            )
            connection.close()

    def test_player_file_validation_is_all_or_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            player_file = Path(temporary_directory) / "players.txt"
            player_file.write_text("GOOD\n GOOD2\n", encoding="utf-8")
            with self.assertRaisesRegex(MissingArchiveCommandError, "outer whitespace"):
                sync_cohort(
                    connection,
                    database_path=path,
                    top_centile=None,
                    player_id=None,
                    player_file=player_file,
                    reason=None,
                    dry_run=False,
                )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM missing_archived_player"
                ).fetchone()[0],
                0,
            )
            connection.close()

    def test_probe_all_classifies_only_eligible_unstarted_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            unstarted_key = add_target(connection)
            existing_key = add_target(connection, guid="EXISTING-LTE")
            connection.execute(
                """
                UPDATE lte
                SET ingestMethod='missingArchived',
                    ingestProcessStatus='inProgress',
                    ingestProcessDateStart=?
                WHERE lteKey=?
                """,
                (format_timestamp(NOW), existing_key),
            )
            connection.executemany(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
                    ingestFilePath, ingestFileSha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        "FUTURE-LTE", "Future", "2026-08-31T00:00:00.000000Z",
                        "2026-09-01T00:00:00.000000Z", None, None, None,
                    ),
                    (
                        "ARTIFACT-LTE", "Artifact", "2024-02-01T00:00:00.000000Z",
                        "2024-02-02T00:00:00.000000Z", None, "/tmp/artifact",
                        "a" * 64,
                    ),
                    (
                        "UNUSED-LTE", "Unused", "2024-03-01T00:00:00.000000Z",
                        "2024-03-02T00:00:00.000000Z", "unused", None, None,
                    ),
                ),
            )
            connection.commit()
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )

            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(404, json=exact_not_found())
                )
            )
            try:
                result = asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=None,
                        all_ltes=True,
                        player_id=None,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: NOW,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual(result.targets_selected, 2)
            self.assertEqual(result.intended_pairs, 2)
            self.assertEqual(result.incomplete_at_start, 2)
            self.assertEqual(result.terminal_completions, 2)
            self.assertEqual(result.not_found, 2)
            self.assertEqual(result.requests_attempted, 2)
            self.assertEqual(result.ltes_completed, 2)
            selected = connection.execute(
                """
                SELECT lteGuid, ingestMethod, ingestProcessStatus
                FROM lte WHERE lteKey IN (?, ?) ORDER BY lteGuid
                """,
                (unstarted_key, existing_key),
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in selected],
                [
                    ("EXISTING-LTE", "missingArchived", "complete"),
                    (TARGET_GUID, "missingArchived", "complete"),
                ],
            )
            excluded = connection.execute(
                """
                SELECT lteGuid, ingestMethod FROM lte
                WHERE lteGuid IN ('FUTURE-LTE', 'ARTIFACT-LTE', 'UNUSED-LTE')
                ORDER BY lteGuid
                """
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in excluded],
                [
                    ("ARTIFACT-LTE", None),
                    ("FUTURE-LTE", None),
                    ("UNUSED-LTE", "unused"),
                ],
            )
            self.assertEqual(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM missing_archived_probe
                    WHERE lteKey NOT IN (?, ?)
                    """,
                    (unstarted_key, existing_key),
                ).fetchone()[0],
                0,
            )
            connection.close()

    def test_probe_all_queues_unreached_targets_and_preserves_completed_dates(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            first_key = add_target(connection)
            second_key = add_target(connection, guid="SECOND-LTE")
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )

            requests = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal requests
                requests += 1
                return httpx.Response(404, json=exact_not_found())

            async def run(
                *, lte_guid: str | None, all_ltes: bool, limit: int | None,
                now: datetime,
            ):
                client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
                try:
                    return await probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=lte_guid,
                        all_ltes=all_ltes,
                        player_id=None,
                        limit=limit,
                        dry_run=False,
                        client=client,
                        clock=lambda: now,
                    )
                finally:
                    await client.aclose()

            result = asyncio.run(
                run(lte_guid=None, all_ltes=True, limit=1, now=NOW)
            )
            self.assertTrue(result.limit_reached)
            first = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (first_key,)
            ).fetchone()
            second = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (second_key,)
            ).fetchone()
            self.assertEqual(first["ingestProcessStatus"], "complete")
            self.assertEqual(first["ingestProcessDateStart"], format_timestamp(NOW))
            original_finish = first["ingestProcessDateFinish"]
            self.assertEqual(second["ingestProcessStatus"], "queued")
            self.assertIsNone(second["ingestProcessDateStart"])
            self.assertIsNone(second["ingestProcessDateFinish"])
            self.assertEqual(requests, 1)

            rerun = asyncio.run(
                run(
                    lte_guid=TARGET_GUID,
                    all_ltes=False,
                    limit=None,
                    now=LATER,
                )
            )
            self.assertEqual(rerun.ltes_completed, 0)
            self.assertEqual(requests, 1)
            unchanged = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (first_key,)
            ).fetchone()
            self.assertEqual(unchanged["ingestProcessDateStart"], format_timestamp(NOW))
            self.assertEqual(unchanged["ingestProcessDateFinish"], original_finish)
            connection.close()

    def test_probe_found_and_not_found_complete_process_and_queue_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            for player_id in ("PLAYER", "FOUND-EXCLUDED", "NOT-FOUND"):
                sync_cohort(
                    connection,
                    database_path=path,
                    top_centile=None,
                    player_id=player_id,
                    player_file=None,
                    reason="fixture",
                    dry_run=False,
                    clock=lambda: NOW,
                )
            attempts: dict[str, int] = {}

            def handler(request: httpx.Request) -> httpx.Response:
                player_id = player_from_request(request)
                attempts[player_id] = attempts.get(player_id, 0) + 1
                if player_id == "NOT-FOUND":
                    return httpx.Response(404, json=exact_not_found())
                if player_id == "FOUND-EXCLUDED":
                    payload = found_payload(player_id=player_id)
                    payload["resultMap"]["results"]["rootResults"][
                        "offsetResults"
                    ]["archivedEntry"]["root"] = "sandbox"
                    payload["resultMap"]["segmentResults"] = None
                    return httpx.Response(200, json=payload)
                return httpx.Response(200, json=found_payload())

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                result = asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=None,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: NOW,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual(
                (result.found, result.found_excluded, result.not_found),
                (1, 1, 1),
            )
            self.assertEqual(result.requests_attempted, 3)
            self.assertEqual(
                attempts,
                {"FOUND-EXCLUDED": 1, "NOT-FOUND": 1, "PLAYER": 1},
            )
            probes = connection.execute(
                """
                SELECT playerId, status, attemptCount, lastHttpStatus
                FROM missing_archived_probe ORDER BY playerId
                """
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in probes],
                [
                    ("FOUND-EXCLUDED", "foundExcluded", 1, 200),
                    ("NOT-FOUND", "notFound", 1, 404),
                    ("PLAYER", "found", 1, 200),
                ],
            )
            player = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(player["playerId"], "PLAYER")
            self.assertEqual((player["position"], player["playerCount"]), (2, 20))
            self.assertEqual(player["playermetaSequence"], 9)
            self.assertIsNone(player["playermetaCustomDataAvatarId"])
            self.assertEqual(player["customDataAccepted"], 0)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM lte_player WHERE lteKey=?", (lte_key,)
                ).fetchone()[0],
                1,
            )
            lte = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(lte["ingestMethod"], "missingArchived")
            self.assertEqual(lte["ingestProcessStatus"], "complete")
            self.assertEqual(lte["ingestEnrichmentStatus"], "queued")
            status = missing_archive_status(connection, lte_guid=TARGET_GUID)[0]
            self.assertEqual(
                (status.found, status.found_excluded, status.not_found),
                (1, 1, 1),
            )
            self.assertEqual(status.registrations_pending, 1)
            connection.close()

    def test_malformed_error_resume_preserves_original_process_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )
            attempts = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal attempts
                attempts += 1
                return httpx.Response(200, json={"resultMap": None})

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                with self.assertRaisesRegex(MissingArchiveCommandError, "malformed"):
                    asyncio.run(
                        probe_missing_archive(
                            connection,
                            database_path=path,
                            api_base_url=API_BASE_URL,
                            api_token="token",
                            policy=policy_for_test(),
                            lte_guid=TARGET_GUID,
                            all_ltes=False,
                            player_id=None,
                            limit=None,
                            dry_run=False,
                            client=client,
                            clock=lambda: NOW,
                        )
                    )
            finally:
                asyncio.run(client.aclose())
            self.assertEqual(attempts, 2)
            probe = connection.execute(
                "SELECT * FROM missing_archived_probe"
            ).fetchone()
            self.assertEqual(probe["status"], "error")
            self.assertEqual(probe["attemptCount"], 2)
            self.assertIn("MissingArchiveFatalError", probe["lastError"])
            original_probe_error = probe["lastError"]
            lte = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(lte["ingestProcessStatus"], "error")
            self.assertIn("MissingArchiveFatalError", lte["ingestProcessLastError"])
            original_start = lte["ingestProcessDateStart"]
            original_error = lte["ingestProcessLastError"]

            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(404, json=exact_not_found())
                )
            )
            try:
                asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=None,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: LATER,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            resumed = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(resumed["ingestProcessStatus"], "complete")
            self.assertEqual(resumed["ingestProcessDateStart"], original_start)
            self.assertEqual(
                resumed["ingestProcessDateFinish"], format_timestamp(LATER)
            )
            self.assertEqual(resumed["ingestProcessLastError"], original_error)
            resumed_probe = connection.execute(
                "SELECT * FROM missing_archived_probe"
            ).fetchone()
            self.assertEqual(resumed_probe["status"], "notFound")
            self.assertEqual(resumed_probe["lastError"], original_probe_error)
            connection.close()

    def test_canonical_reconciliation_preserves_probe_error_history(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )
            connection.execute(
                """
                UPDATE lte
                SET ingestMethod='missingArchived',
                    ingestProcessStatus='error',
                    ingestProcessDateStart=?, ingestProcessDateFinish=?,
                    ingestProcessLastError='historical process error'
                WHERE lteKey=?
                """,
                (format_timestamp(NOW), format_timestamp(NOW), lte_key),
            )
            connection.execute(
                """
                INSERT INTO missing_archived_probe (
                    lteKey, playerId, status, attemptCount, processedAt,
                    lastError
                ) VALUES (?, 'PLAYER', 'error', 1, ?, 'historical probe error')
                """,
                (lte_key, format_timestamp(NOW)),
            )
            connection.execute(
                """
                INSERT INTO lte_player (
                    lteKey, playerId, position, playerCount, score,
                    rankedScore, playerObservedAt
                ) VALUES (?, 'PLAYER', 0, 1, 1, 1, 'observed')
                """,
                (lte_key,),
            )
            connection.commit()

            requests = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal requests
                requests += 1
                return httpx.Response(404, json=exact_not_found())

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=None,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: LATER,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual(requests, 0)
            probe = connection.execute(
                "SELECT * FROM missing_archived_probe"
            ).fetchone()
            self.assertEqual(probe["status"], "found")
            self.assertEqual(probe["lastError"], "historical probe error")
            connection.close()

    def test_dry_run_requests_without_classifying_or_creating_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(404, json=exact_not_found())
                )
            )
            try:
                result = asyncio.run(
                    probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=None,
                        limit=None,
                        dry_run=True,
                        client=client,
                        clock=lambda: NOW,
                    )
                )
            finally:
                asyncio.run(client.aclose())
            self.assertEqual(result.not_found, 1)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM missing_archived_probe"
                ).fetchone()[0],
                0,
            )
            self.assertIsNone(
                connection.execute(
                    "SELECT ingestMethod FROM lte WHERE lteKey=?", (lte_key,)
                ).fetchone()[0]
            )
            connection.close()

    def test_additive_player_reopens_process_but_all_negative_keeps_enrichment_complete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="FIRST",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )

            async def run(player_id: str | None, now: datetime = NOW) -> None:
                client = httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(404, json=exact_not_found())
                    )
                )
                try:
                    await probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=player_id,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: now,
                    )
                finally:
                    await client.aclose()

            asyncio.run(run(None))
            before = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(before["ingestEnrichmentStatus"], "complete")
            enrichment_start = before["ingestEnrichmentDateStart"]

            added = sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="SECOND",
                player_file=None,
                reason="returned",
                dry_run=False,
                clock=lambda: LATER,
            )
            self.assertEqual((added.pairs_added, added.targets_reopened), (1, 1))
            reopened = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(reopened["ingestProcessStatus"], "inProgress")
            self.assertEqual(
                reopened["ingestProcessDateStart"], format_timestamp(NOW)
            )
            self.assertIsNone(reopened["ingestProcessDateFinish"])
            self.assertEqual(reopened["ingestEnrichmentStatus"], "complete")

            asyncio.run(run("SECOND", LATER))
            completed = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(completed["ingestProcessStatus"], "complete")
            self.assertEqual(
                completed["ingestProcessDateStart"], format_timestamp(NOW)
            )
            self.assertEqual(
                completed["ingestProcessDateFinish"], format_timestamp(LATER)
            )
            self.assertEqual(completed["ingestEnrichmentStatus"], "complete")
            self.assertEqual(
                completed["ingestEnrichmentDateStart"], enrichment_start
            )
            connection.close()

    def test_additive_positive_reopens_completed_enrichment_as_queued(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_target(connection)
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="FIRST",
                player_file=None,
                reason=None,
                dry_run=False,
                clock=lambda: NOW,
            )

            async def run(response: httpx.Response, player_id: str | None) -> None:
                client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda request: response)
                )
                try:
                    await probe_missing_archive(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=TARGET_GUID,
                        all_ltes=False,
                        player_id=player_id,
                        limit=None,
                        dry_run=False,
                        client=client,
                        clock=lambda: NOW,
                    )
                finally:
                    await client.aclose()

            asyncio.run(run(httpx.Response(404, json=exact_not_found()), None))
            sync_cohort(
                connection,
                database_path=path,
                top_centile=None,
                player_id="PLAYER",
                player_file=None,
                reason="returned",
                dry_run=False,
                clock=lambda: NOW,
            )
            asyncio.run(run(httpx.Response(200, json=found_payload()), "PLAYER"))
            lte = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(lte["ingestProcessStatus"], "complete")
            self.assertEqual(lte["ingestEnrichmentStatus"], "queued")
            self.assertIsNone(lte["ingestEnrichmentDateStart"])
            self.assertIsNone(lte["ingestEnrichmentDateFinish"])
            connection.close()

    def test_cancellation_commits_completed_probe_without_inventing_error(self) -> None:
        class InterruptibleClient:
            def __init__(self) -> None:
                self.first_returned = asyncio.Event()

            async def get(self, url: str) -> httpx.Response:
                if "/players/A/" in url:
                    self.first_returned.set()
                    return httpx.Response(404, json=exact_not_found())
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

        async def scenario(connection, path: Path) -> None:
            client = InterruptibleClient()
            task = asyncio.create_task(
                probe_missing_archive(
                    connection,
                    database_path=path,
                    api_base_url=API_BASE_URL,
                    api_token="token",
                    policy=policy_for_test(concurrency=2),
                    lte_guid=TARGET_GUID,
                    all_ltes=False,
                    player_id=None,
                    limit=None,
                    dry_run=False,
                    client=client,  # type: ignore[arg-type]
                    clock=lambda: NOW,
                )
            )
            await client.first_returned.wait()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            add_target(connection)
            for player_id in ("A", "B"):
                sync_cohort(
                    connection,
                    database_path=path,
                    top_centile=None,
                    player_id=player_id,
                    player_file=None,
                    reason=None,
                    dry_run=False,
                    clock=lambda: NOW,
                )
            asyncio.run(scenario(connection, path))
            probes = {
                row["playerId"]: row
                for row in connection.execute(
                    "SELECT * FROM missing_archived_probe"
                )
            }
            self.assertEqual(probes["A"]["status"], "notFound")
            self.assertIn(probes["B"]["status"], {"pending", "inProgress"})
            lte = connection.execute(
                "SELECT * FROM lte WHERE lteGuid=?", (TARGET_GUID,)
            ).fetchone()
            self.assertEqual(lte["ingestProcessStatus"], "inProgress")
            self.assertIsNone(lte["ingestProcessLastError"])
            connection.close()


if __name__ == "__main__":
    unittest.main()
