from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

import httpx

from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs.enrich_registration import (
    EnrichmentCommandError,
    EnrichmentPolicy,
    GlobalRequestGate,
    enrich_registration,
    enrichment_process_lock,
)


API_BASE_URL = "https" + "://api.invalid"
LTE_GUID = "TEST-LTE"


def response_data(
    *,
    score: int = 100,
    segment_id: str | None = "Fixture LTEBRONZE:3",
    created: str | None = "2024-01-01T00:00:00Z",
    updated: str | None = "2024-01-02T00:00:00Z",
) -> dict[str, object]:
    return {
        "data": {
            "score": score,
            "segmentId": segment_id,
            "created": created,
            "updated": updated,
        }
    }


def add_complete_lte(
    connection,
    *,
    method: str,
    players: tuple[tuple[str, int, str | None], ...],
) -> int:
    connection.execute(
        """
        INSERT INTO lte (
            lteGuid, lteName, lteDateFrom, lteDateTo,
            ingestMethod, ingestFilePath, ingestFileSha256,
            ingestProcessStatus, ingestProcessDateStart,
            ingestProcessDateFinish
        ) VALUES (
            ?, 'Fixture LTE', '2024-01-01', '2024-01-02',
            ?, '/tmp/fixture', ?, 'complete', '2024-01-02', '2024-01-02'
        )
        """,
        (LTE_GUID, method, "a" * 64),
    )
    lte_key = connection.execute(
        "SELECT lteKey FROM lte WHERE lteGuid=?", (LTE_GUID,)
    ).fetchone()[0]
    player_count = len(players)
    saved_segment = method == "csvOldSchema"
    connection.executemany(
        """
        INSERT INTO lte_player (
            lteKey, playerId, position, playerCount, score, rankedScore,
            playerObservedAt, segmentId, segmentCategory, segmentNumber,
            segmentPositionReported
        ) VALUES (?, ?, ?, ?, ?, ?, 'observed', ?, ?, ?, ?)
        """,
        (
            (
                lte_key,
                player_id,
                position,
                player_count,
                score,
                score,
                segment_id,
                "SAVED" if saved_segment else None,
                9 if saved_segment else None,
                4 if saved_segment else None,
            )
            for position, (player_id, score, segment_id) in enumerate(players)
        ),
    )
    connection.commit()
    return lte_key


def policy_for_test(*, concurrency: int = 4) -> EnrichmentPolicy:
    return EnrichmentPolicy(
        concurrency=concurrency,
        requests_per_second=1_000_000,
        timeout_seconds=1,
        absence_retry_delay_seconds=0,
        rate_limit_retry_delay_seconds=0,
        transient_retry_delay_seconds=0,
    )


def player_id_from_request(request: httpx.Request) -> str:
    return unquote(request.url.path.rsplit("/", 1)[-1])


class RegistrationEnrichmentTests(unittest.TestCase):
    def test_missing_archive_requires_complete_process_and_registration_owns_segment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            connection.execute(
                """
                INSERT INTO lte (
                    lteGuid, lteName, lteDateFrom, lteDateTo,
                    ingestMethod, ingestProcessStatus,
                    ingestProcessDateStart, ingestProcessDateFinish,
                    ingestEnrichmentStatus
                ) VALUES (
                    ?, 'Fixture LTE', '2024-01-01', '2024-01-02',
                    'missingArchived', 'complete', '2024-01-02', '2024-01-03',
                    'queued'
                )
                """,
                (LTE_GUID,),
            )
            lte_key = connection.execute(
                "SELECT lteKey FROM lte WHERE lteGuid=?", (LTE_GUID,)
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO lte_player (
                    lteKey, playerId, position, playerCount, score, rankedScore,
                    playerObservedAt, segmentId, segmentCategory, segmentNumber,
                    segmentPositionReported
                ) VALUES (
                    ?, 'PLAYER', 2, 20, 100, 101, 'observed',
                    'Fixture LTESILVER:4', 'SILVER', 4, 1
                )
                """,
                (lte_key,),
            )
            connection.commit()
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        json=response_data(
                            segment_id="Fixture LTEGOLD:7"
                        ),
                    )
                )
            )
            try:
                result = asyncio.run(
                    enrich_registration(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=LTE_GUID,
                        all_ltes=False,
                        limit=None,
                        dry_run=False,
                        client=client,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual((result.found, result.conflicts), (1, 1))
            player = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(player["segmentId"], "Fixture LTEGOLD:7")
            self.assertEqual(player["segmentCategory"], "GOLD")
            self.assertEqual(player["segmentNumber"], 7)
            self.assertIsNone(player["segmentPositionReported"])
            self.assertEqual(
                connection.execute(
                    "SELECT conflictType FROM lte_registration_conflict"
                ).fetchone()[0],
                "segmentMismatch",
            )
            connection.close()

    def test_old_csv_preserves_segment_and_logs_score_and_segment_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_complete_lte(
                connection,
                method="csvOldSchema",
                players=(("PLAYER-A", 100, "Fixture LTESILVER:9"),),
            )
            transport = httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json=response_data(score=101, segment_id="Fixture LTEGOLD:1"),
                )
            )
            client = httpx.AsyncClient(transport=transport)
            try:
                result = asyncio.run(
                    enrich_registration(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=LTE_GUID,
                        all_ltes=False,
                        limit=None,
                        dry_run=False,
                        client=client,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual((result.terminal_completions, result.conflicts), (1, 2))
            player = connection.execute(
                "SELECT * FROM lte_player WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(player["lteRegistrationStatus"], 1)
            self.assertEqual(player["lteRegistrationCreated"], "2024-01-01T00:00:00.000000Z")
            self.assertEqual(player["segmentId"], "Fixture LTESILVER:9")
            self.assertEqual(player["segmentCategory"], "SAVED")
            self.assertEqual(player["segmentNumber"], 9)
            self.assertEqual(player["segmentPositionReported"], 4)
            conflicts = connection.execute(
                """
                SELECT conflictType, expectedValue, observedValue
                FROM lte_registration_conflict ORDER BY conflictType
                """
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in conflicts],
                [
                    ("scoreMismatch", "100", "101"),
                    ("segmentMismatch", "Fixture LTESILVER:9", "Fixture LTEGOLD:1"),
                ],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT ingestEnrichmentStatus FROM lte WHERE lteKey=?", (lte_key,)
                ).fetchone()[0],
                "complete",
            )
            connection.close()

    def test_json_mapping_and_terminal_absence_variants(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_complete_lte(
                connection,
                method="apiJsonIngest",
                players=(
                    ("FOUND", 100, None),
                    ("MISSING-TIMESTAMP", 100, None),
                    ("NULL", 100, None),
                    ("NOT-FOUND", 100, None),
                ),
            )
            attempts: dict[str, int] = {}

            def handler(request: httpx.Request) -> httpx.Response:
                player_id = player_id_from_request(request)
                attempts[player_id] = attempts.get(player_id, 0) + 1
                if player_id == "NOT-FOUND":
                    return httpx.Response(404)
                if player_id == "NULL":
                    return httpx.Response(200, json={"data": None})
                if player_id == "MISSING-TIMESTAMP":
                    return httpx.Response(200, json=response_data(created=None))
                return httpx.Response(200, json=response_data())

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                result = asyncio.run(
                    enrich_registration(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=LTE_GUID,
                        all_ltes=False,
                        limit=None,
                        dry_run=False,
                        client=client,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual((result.found, result.absent_or_incomplete), (1, 3))
            self.assertEqual(result.requests_attempted, 7)
            self.assertEqual(attempts, {"FOUND": 1, "MISSING-TIMESTAMP": 2, "NULL": 2, "NOT-FOUND": 2})
            rows = {
                row["playerId"]: row
                for row in connection.execute(
                    "SELECT * FROM lte_player WHERE lteKey=?", (lte_key,)
                )
            }
            self.assertEqual(rows["FOUND"]["lteRegistrationStatus"], 1)
            self.assertEqual(rows["FOUND"]["segmentId"], "Fixture LTEBRONZE:3")
            self.assertEqual(rows["FOUND"]["segmentCategory"], "BRONZE")
            self.assertEqual(rows["FOUND"]["segmentNumber"], 3)
            self.assertIsNone(rows["FOUND"]["segmentPositionReported"])
            self.assertEqual(rows["MISSING-TIMESTAMP"]["lteRegistrationStatus"], 2)
            self.assertIsNone(rows["MISSING-TIMESTAMP"]["lteRegistrationCreated"])
            self.assertIsNotNone(rows["MISSING-TIMESTAMP"]["lteRegistrationUpdated"])
            self.assertEqual(rows["MISSING-TIMESTAMP"]["segmentId"], "Fixture LTEBRONZE:3")
            self.assertEqual(rows["NULL"]["lteRegistrationStatus"], 2)
            self.assertEqual(rows["NOT-FOUND"]["lteRegistrationStatus"], 2)
            conflict_types = {
                row[0]
                for row in connection.execute(
                    "SELECT conflictType FROM lte_registration_conflict"
                )
            }
            self.assertEqual(
                conflict_types,
                {"registration404", "registrationNull", "registrationTimestampMissing"},
            )
            connection.close()

    def test_transient_failure_records_error_and_resume_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_complete_lte(
                connection,
                method="apiLive",
                players=(("PLAYER", 100, None),),
            )
            failing = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(503)
                )
            )
            try:
                with self.assertRaisesRegex(EnrichmentCommandError, "HTTP 503"):
                    asyncio.run(
                        enrich_registration(
                            connection,
                            database_path=path,
                            api_base_url=API_BASE_URL,
                            api_token="token",
                            policy=policy_for_test(),
                            lte_guid=LTE_GUID,
                            all_ltes=False,
                            limit=None,
                            dry_run=False,
                            client=failing,
                        )
                    )
            finally:
                asyncio.run(failing.aclose())

            failed_state = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            original_start = failed_state["ingestEnrichmentDateStart"]
            old_error = failed_state["ingestEnrichmentLastError"]
            self.assertEqual(failed_state["ingestEnrichmentStatus"], "error")
            self.assertIsNotNone(failed_state["ingestEnrichmentDateFinish"])

            succeeding = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=response_data())
                )
            )
            try:
                asyncio.run(
                    enrich_registration(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=LTE_GUID,
                        all_ltes=False,
                        limit=None,
                        dry_run=False,
                        client=succeeding,
                    )
                )
            finally:
                asyncio.run(succeeding.aclose())

            completed = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(completed["ingestEnrichmentStatus"], "complete")
            self.assertEqual(completed["ingestEnrichmentDateStart"], original_start)
            self.assertEqual(completed["ingestEnrichmentLastError"], old_error)
            connection.close()

    def test_limit_and_dry_run_make_requests_without_mutating_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            initialize_database(path)
            connection = connect_database(path)
            lte_key = add_complete_lte(
                connection,
                method="apiJsonIngestDelayed",
                players=(("A", 100, None), ("B", 100, None)),
            )
            seen: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                seen.append(player_id_from_request(request))
                return httpx.Response(200, json=response_data())

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                result = asyncio.run(
                    enrich_registration(
                        connection,
                        database_path=path,
                        api_base_url=API_BASE_URL,
                        api_token="token",
                        policy=policy_for_test(),
                        lte_guid=LTE_GUID,
                        all_ltes=False,
                        limit=1,
                        dry_run=True,
                        client=client,
                    )
                )
            finally:
                asyncio.run(client.aclose())

            self.assertEqual(seen, ["A"])
            self.assertEqual(result.terminal_completions, 1)
            self.assertTrue(result.limit_reached)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM lte_player WHERE lteRegistrationStatus=0"
                ).fetchone()[0],
                2,
            )
            self.assertIsNone(
                connection.execute(
                    "SELECT ingestEnrichmentStatus FROM lte WHERE lteKey=?", (lte_key,)
                ).fetchone()[0]
            )
            connection.close()

    def test_process_lock_is_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "archive.sqlite"
            with enrichment_process_lock(path):
                with self.assertRaisesRegex(
                    EnrichmentCommandError, "another enrichment process"
                ):
                    with enrichment_process_lock(path):
                        self.fail("second lock unexpectedly succeeded")

    def test_fatal_retry_classes_use_exact_attempt_counts(self) -> None:
        cases = (
            (
                "rate-limit",
                lambda request: httpx.Response(429),
                2,
                "HTTP 429",
            ),
            (
                "unauthorized",
                lambda request: httpx.Response(401),
                1,
                "terminal HTTP 401",
            ),
            (
                "malformed",
                lambda request: httpx.Response(200, text="not-json"),
                2,
                "malformed response",
            ),
            (
                "timeout",
                lambda request: (_ for _ in ()).throw(
                    httpx.ReadTimeout("timed out", request=request)
                ),
                2,
                "ReadTimeout",
            ),
        )
        for label, response_factory, expected_attempts, error_text in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary_directory:
                path = Path(temporary_directory) / "archive.sqlite"
                initialize_database(path)
                connection = connect_database(path)
                lte_key = add_complete_lte(
                    connection,
                    method="apiJsonIngest",
                    players=(("PLAYER", 100, None),),
                )
                attempts = 0

                def handler(request: httpx.Request) -> httpx.Response:
                    nonlocal attempts
                    attempts += 1
                    return response_factory(request)

                client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
                try:
                    with self.assertRaisesRegex(EnrichmentCommandError, error_text):
                        asyncio.run(
                            enrich_registration(
                                connection,
                                database_path=path,
                                api_base_url=API_BASE_URL,
                                api_token="token",
                                policy=policy_for_test(),
                                lte_guid=LTE_GUID,
                                all_ltes=False,
                                limit=None,
                                dry_run=False,
                                client=client,
                            )
                        )
                finally:
                    asyncio.run(client.aclose())
                self.assertEqual(attempts, expected_attempts)
                lte = connection.execute(
                    "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
                ).fetchone()
                self.assertEqual(lte["ingestEnrichmentStatus"], "error")
                self.assertIn(error_text, lte["ingestEnrichmentLastError"])
                self.assertEqual(
                    connection.execute(
                        "SELECT lteRegistrationStatus FROM lte_player"
                    ).fetchone()[0],
                    0,
                )
                connection.close()

    def test_global_request_gate_applies_pause_to_later_request_starts(self) -> None:
        async def scenario() -> list[float]:
            now = [10.0]
            sleeps: list[float] = []

            async def sleeper(seconds: float) -> None:
                sleeps.append(seconds)
                now[0] += seconds

            gate = GlobalRequestGate(
                2,
                monotonic=lambda: now[0],
                sleeper=sleeper,
            )
            await gate.wait()
            await gate.pause(5)
            await gate.wait()
            return sleeps

        self.assertEqual(asyncio.run(scenario()), [5.0])

    def test_cancellation_commits_completed_wave_results_without_error_state(self) -> None:
        class InterruptibleClient:
            def __init__(self) -> None:
                self.first_returned = asyncio.Event()

            async def get(self, url: str) -> httpx.Response:
                if url.endswith("/A"):
                    self.first_returned.set()
                    return httpx.Response(200, json=response_data())
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

        async def scenario(connection, path: Path) -> None:
            client = InterruptibleClient()
            task = asyncio.create_task(
                enrich_registration(
                    connection,
                    database_path=path,
                    api_base_url=API_BASE_URL,
                    api_token="token",
                    policy=policy_for_test(concurrency=2),
                    lte_guid=LTE_GUID,
                    all_ltes=False,
                    limit=None,
                    dry_run=False,
                    client=client,  # type: ignore[arg-type]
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
            lte_key = add_complete_lte(
                connection,
                method="apiLiveDelayed",
                players=(("A", 100, None), ("B", 100, None)),
            )
            asyncio.run(scenario(connection, path))
            statuses = {
                row["playerId"]: row["lteRegistrationStatus"]
                for row in connection.execute(
                    "SELECT playerId, lteRegistrationStatus FROM lte_player"
                )
            }
            self.assertEqual(statuses, {"A": 1, "B": 0})
            lte = connection.execute(
                "SELECT * FROM lte WHERE lteKey=?", (lte_key,)
            ).fetchone()
            self.assertEqual(lte["ingestEnrichmentStatus"], "inProgress")
            self.assertIsNone(lte["ingestEnrichmentDateFinish"])
            self.assertIsNone(lte["ingestEnrichmentLastError"])
            connection.close()


if __name__ == "__main__":
    unittest.main()
