from __future__ import annotations

import gzip
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from adcom_archive.capture import (
    CaptureError,
    build_results_url,
    capture_once,
    validate_artifact,
)
from adcom_archive.cli import main


LTE_GUID = "TEST-LTE-GUID"
PLAYER_ID = "TEST-PLAYER-ID"
OTHER_PLAYER_ID = "OTHER-TEST-PLAYER-ID"
API_BASE_URL = "test:"
API_TOKEN = "fixture-auth-value"
EXPECTED_URL = (
    "test:/"
    "api/leaderboard/v3/project/adcom/leaderboards/"
    "TEST-LTE-GUID/players/"
    "TEST-PLAYER-ID/results?offset=0&topCount=9999999&resolvePlayers=true"
)


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class Clock:
    def __init__(self, *values: datetime):
        self._values = iter(values)

    def __call__(self) -> datetime:
        return next(self._values)


def valid_payload() -> bytes:
    return json.dumps(
        {
            "project": "adcom",
            "status": "ok",
            "error": None,
            "resultMap": {
                "results": {
                    "rootResults": {
                        "topResults": {
                            "rankedEntry": [
                                {
                                    "position": {"position": 0, "count": 2},
                                    "playerId": PLAYER_ID,
                                    "score": 100.0,
                                    "rankedScore": 100.9,
                                },
                                {
                                    "position": {"position": 1, "count": 2},
                                    "playerId": OTHER_PLAYER_ID,
                                    "score": 90.0,
                                    "rankedScore": 90.8,
                                },
                            ]
                        }
                    }
                }
            },
        }
    ).encode("utf-8")


class CaptureTests(unittest.TestCase):
    def test_exact_results_url(self) -> None:
        self.assertEqual(
            build_results_url(LTE_GUID, PLAYER_ID, API_BASE_URL), EXPECTED_URL
        )

    def test_print_url_makes_no_request(self) -> None:
        with patch("adcom_archive.capture.urlopen") as mocked_urlopen:
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                exit_code = main(
                    [
                        "capture-file",
                        "--lte-guid",
                        LTE_GUID,
                        "--player-id",
                        PLAYER_ID,
                        "--api-base-url",
                        API_BASE_URL,
                        "--output-directory",
                        "/unused",
                        "--print-url",
                    ]
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(output.getvalue().strip(), EXPECTED_URL)
        mocked_urlopen.assert_not_called()

    def test_capture_writes_one_valid_atomic_artifact(self) -> None:
        request_started = datetime(2026, 8, 11, 15, 59, 59, tzinfo=timezone.utc)
        response_completed = datetime(2026, 8, 11, 16, 0, 9, tzinfo=timezone.utc)
        requests = []

        def opener(request: object, timeout: float) -> FakeResponse:
            requests.append((request, timeout))
            return FakeResponse(valid_payload())

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_directory = Path(temporary_directory)
            result = capture_once(
                lte_guid=LTE_GUID,
                player_id=PLAYER_ID,
                api_token=API_TOKEN,
                output_directory=output_directory,
                api_base_url=API_BASE_URL,
                timeout_seconds=15,
                clock=Clock(request_started, response_completed),
                opener=opener,
            )

            expected_path = output_directory / (
                f"{LTE_GUID}_20260811T160009Z.json.gz"
            )
            self.assertEqual(result.artifact_path, expected_path)
            self.assertEqual(result.player_count, 2)
            self.assertEqual(validate_artifact(expected_path), 2)
            with gzip.open(expected_path, "rb") as artifact:
                self.assertEqual(artifact.read(), valid_payload())
            self.assertEqual(list(output_directory.glob("*.part")), [])
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0].full_url, EXPECTED_URL)
            self.assertEqual(requests[0][0].get_header("_token"), API_TOKEN)
            self.assertEqual(requests[0][1], 15)

    def test_invalid_response_leaves_no_artifact(self) -> None:
        now = datetime(2026, 8, 11, 16, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_directory = Path(temporary_directory)
            with self.assertRaises(CaptureError):
                capture_once(
                    lte_guid=LTE_GUID,
                    player_id=PLAYER_ID,
                    api_token=API_TOKEN,
                    output_directory=output_directory,
                    api_base_url=API_BASE_URL,
                    clock=Clock(now, now),
                    opener=lambda request, timeout: FakeResponse(b"not JSON"),
                )
            self.assertEqual(list(output_directory.iterdir()), [])

    def test_existing_artifact_prevents_second_request(self) -> None:
        now = datetime(2026, 8, 11, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temporary_directory:
            output_directory = Path(temporary_directory)
            existing_path = output_directory / (
                f"{LTE_GUID}_20260811T160000Z.json.gz"
            )
            with gzip.open(existing_path, "wb") as artifact:
                artifact.write(valid_payload())

            called = False

            def opener(request: object, timeout: float) -> FakeResponse:
                nonlocal called
                called = True
                return FakeResponse(valid_payload())

            result = capture_once(
                lte_guid=LTE_GUID,
                player_id=PLAYER_ID,
                api_token=API_TOKEN,
                output_directory=output_directory,
                api_base_url=API_BASE_URL,
                clock=Clock(now),
                opener=opener,
            )
            self.assertTrue(result.already_existed)
            self.assertFalse(called)
            self.assertEqual(result.artifact_path, existing_path)

    def test_real_capture_requires_token_environment_variable(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with patch("sys.stderr", new_callable=io.StringIO) as errors:
                exit_code = main(
                    [
                        "capture-file",
                        "--lte-guid",
                        LTE_GUID,
                        "--player-id",
                        PLAYER_ID,
                        "--api-base-url",
                        API_BASE_URL,
                        "--output-directory",
                        "/unused",
                    ]
                )
        self.assertEqual(exit_code, 2)
        self.assertIn("ADCOM_API_TOKEN is required", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
