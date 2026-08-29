from __future__ import annotations

import gzip
import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from adcom_archive.api import build_results_url
from adcom_archive.capture import (
    AllAnchorsUnavailable,
    CaptureDeadlineReached,
    CaptureResult,
    ExistingArtifactError,
    TerminalCaptureError,
    capture_once,
    capture_with_retries,
    validate_artifact,
)
from adcom_archive.cli import main


LTE_GUID = "TEST-LTE-GUID"
PLAYER_ID = "TEST-PLAYER-ID"
SECOND_PLAYER_ID = "SECOND-TEST-PLAYER-ID"
OTHER_PLAYER_ID = "OTHER-TEST-PLAYER-ID"
API_BASE_URL = "https" + "://api.invalid"
API_TOKEN = "fixture-auth-value"
EXPECTED_URL = (
    API_BASE_URL
    + "/api/leaderboard/v3/project/adcom/leaderboards/"
    "TEST-LTE-GUID/players/TEST-PLAYER-ID/results?"
    "offset=0&topCount=9999999&resolvePlayers=true"
)


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200):
        super().__init__(data)
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class Clock:
    def __init__(self, *values: datetime):
        self._values = iter(values)

    def __call__(self) -> datetime:
        return next(self._values)


@contextmanager
def working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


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


def write_capture_env(root: Path, *, include_token: bool = True) -> Path:
    raw = root / "raw"
    values = [
        f"ADCOM_RAW_CAPTURE_DIRECTORY={raw}",
        f"ADCOM_API_BASE_URL={API_BASE_URL}",
        f"ADCOM_ANCHOR_PLAYER_IDS={PLAYER_ID},{SECOND_PLAYER_ID}",
        "ADCOM_API_TIMEOUT_SECONDS=15",
        "ADCOM_CAPTURE_RETRY_DELAY_SECONDS=2",
    ]
    if include_token:
        values.append(f"ADCOM_API_TOKEN={API_TOKEN}")
    (root / ".env").write_text("\n".join(values) + "\n", encoding="utf-8")
    return raw


class CaptureTests(unittest.TestCase):
    def test_exact_results_url(self) -> None:
        self.assertEqual(
            build_results_url(API_BASE_URL, LTE_GUID, PLAYER_ID), EXPECTED_URL
        )

    def test_print_url_lists_anchors_and_makes_no_request(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            write_capture_env(root, include_token=False)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    exit_code = main(
                        ["capture-file", "--lte-guid", LTE_GUID, "--print-url"]
                    )
        self.assertEqual(exit_code, 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0], f"anchor[1]={EXPECTED_URL}")
        self.assertIn(f"/players/{SECOND_PLAYER_ID}/results?", lines[1])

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
            with self.assertRaises(Exception):
                capture_once(
                    lte_guid=LTE_GUID,
                    player_id=PLAYER_ID,
                    api_token=API_TOKEN,
                    output_directory=output_directory,
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    clock=Clock(now, now),
                    opener=lambda request, timeout: FakeResponse(b"not JSON"),
                )
            self.assertEqual(list(output_directory.iterdir()), [])

    def test_existing_artifact_prevents_second_request(self) -> None:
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
                timeout_seconds=15,
                opener=opener,
            )
            self.assertTrue(result.already_existed)
            self.assertFalse(called)
            self.assertEqual(result.artifact_path, existing_path)

    def test_anchor_not_found_falls_through_and_401_is_terminal(self) -> None:
        now = datetime(2026, 8, 11, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temporary_directory:
            requests = []

            def fallback_opener(request: object, timeout: float) -> FakeResponse:
                requests.append(request.full_url)
                if f"/players/{PLAYER_ID}/" in request.full_url:
                    return FakeResponse(b"", status=404)
                return FakeResponse(valid_payload())

            result = capture_with_retries(
                lte_guid=LTE_GUID,
                player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                api_token=API_TOKEN,
                output_directory=Path(temporary_directory),
                api_base_url=API_BASE_URL,
                timeout_seconds=15,
                retry_until=None,
                retry_delay_seconds=1,
                log=lambda event, message: None,
                clock=Clock(now, now, now),
                opener=fallback_opener,
            )
            self.assertEqual(len(requests), 2)
            self.assertIn(f"/players/{SECOND_PLAYER_ID}/", result.request_url)

        with tempfile.TemporaryDirectory() as temporary_directory:
            requests = []

            def unauthorized_opener(request: object, timeout: float) -> FakeResponse:
                requests.append(request.full_url)
                return FakeResponse(b"", status=401)

            with self.assertRaises(TerminalCaptureError):
                capture_with_retries(
                    lte_guid=LTE_GUID,
                    player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                    api_token=API_TOKEN,
                    output_directory=Path(temporary_directory),
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    retry_until=None,
                    retry_delay_seconds=1,
                    log=lambda event, message: None,
                    clock=Clock(now),
                    opener=unauthorized_opener,
                )
            self.assertEqual(len(requests), 1)

    def test_transient_failure_retries_same_anchor(self) -> None:
        attempt_times = iter(
            (
                datetime(2026, 8, 11, 15, 59, 50, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 15, 59, 51, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 15, 59, 51, tzinfo=timezone.utc),
            )
        )
        request_clock = Clock(
            datetime(2026, 8, 11, 15, 59, 51, tzinfo=timezone.utc),
            datetime(2026, 8, 11, 15, 59, 52, tzinfo=timezone.utc),
            datetime(2026, 8, 11, 15, 59, 53, tzinfo=timezone.utc),
        )
        requests = []
        sleeps = []

        def opener(request: object, timeout: float) -> FakeResponse:
            requests.append(request.full_url)
            if len(requests) == 1:
                return FakeResponse(b"", status=429)
            return FakeResponse(valid_payload())

        with tempfile.TemporaryDirectory() as temporary_directory:
            capture_with_retries(
                lte_guid=LTE_GUID,
                player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                api_token=API_TOKEN,
                output_directory=Path(temporary_directory),
                api_base_url=API_BASE_URL,
                timeout_seconds=15,
                retry_until=datetime(
                    2026, 8, 11, 16, 0, 0, tzinfo=timezone.utc
                ),
                retry_delay_seconds=2,
                log=lambda event, message: None,
                retry_clock=lambda: next(attempt_times),
                sleeper=sleeps.append,
                clock=request_clock,
                opener=opener,
            )
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(f"/players/{PLAYER_ID}/" in url for url in requests))
        self.assertEqual(sleeps, [2])

    def test_multiple_existing_artifacts_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output_directory = Path(temporary_directory)
            for timestamp in ("20260811T160000Z", "20260811T160001Z"):
                with gzip.open(
                    output_directory / f"{LTE_GUID}_{timestamp}.json.gz", "wb"
                ) as artifact:
                    artifact.write(valid_payload())
            with self.assertRaisesRegex(
                ExistingArtifactError, "multiple final artifacts"
            ):
                capture_once(
                    lte_guid=LTE_GUID,
                    player_id=PLAYER_ID,
                    api_token=API_TOKEN,
                    output_directory=output_directory,
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                )

    def test_all_anchor_404_and_deadline_are_distinct_terminal_results(self) -> None:
        before_deadline = datetime(
            2026, 8, 11, 15, 59, 59, tzinfo=timezone.utc
        )
        deadline = datetime(2026, 8, 11, 16, 0, 0, tzinfo=timezone.utc)
        requests = []

        def unavailable(request: object, timeout: float) -> FakeResponse:
            requests.append(request.full_url)
            return FakeResponse(b"", status=404)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaises(AllAnchorsUnavailable):
                capture_with_retries(
                    lte_guid=LTE_GUID,
                    player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                    api_token=API_TOKEN,
                    output_directory=Path(temporary_directory),
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    retry_until=deadline,
                    retry_delay_seconds=1,
                    log=lambda event, message: None,
                    retry_clock=lambda: before_deadline,
                    opener=unavailable,
                )
        self.assertEqual(len(requests), 2)

        requests.clear()
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaises(CaptureDeadlineReached):
                capture_with_retries(
                    lte_guid=LTE_GUID,
                    player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                    api_token=API_TOKEN,
                    output_directory=Path(temporary_directory),
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    retry_until=deadline,
                    retry_delay_seconds=1,
                    log=lambda event, message: None,
                    retry_clock=lambda: deadline,
                    opener=unavailable,
                )
        self.assertEqual(requests, [])

    def test_invalid_existing_artifact_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output_directory = Path(temporary_directory)
            (output_directory / f"{LTE_GUID}_20260811T160000Z.json.gz").write_bytes(
                b"invalid"
            )
            sleeps = []
            with self.assertRaises(ExistingArtifactError):
                capture_with_retries(
                    lte_guid=LTE_GUID,
                    player_ids=(PLAYER_ID,),
                    api_token=API_TOKEN,
                    output_directory=output_directory,
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    retry_until=datetime(
                        2026, 8, 11, 17, 0, 0, tzinfo=timezone.utc
                    ),
                    retry_delay_seconds=1,
                    log=lambda event, message: None,
                    retry_clock=lambda: datetime(
                        2026, 8, 11, 16, 0, 0, tzinfo=timezone.utc
                    ),
                    sleeper=sleeps.append,
                )
            self.assertEqual(sleeps, [])

    def test_transient_retry_starts_no_request_at_successor_boundary(self) -> None:
        retry_times = iter(
            (
                datetime(2026, 8, 11, 15, 59, 58, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 15, 59, 59, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 16, 0, 0, tzinfo=timezone.utc),
            )
        )
        requests = []
        sleeps = []

        def unavailable(request: object, timeout: float) -> FakeResponse:
            requests.append(request.full_url)
            return FakeResponse(b"", status=503)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaises(CaptureDeadlineReached):
                capture_with_retries(
                    lte_guid=LTE_GUID,
                    player_ids=(PLAYER_ID, SECOND_PLAYER_ID),
                    api_token=API_TOKEN,
                    output_directory=Path(temporary_directory),
                    api_base_url=API_BASE_URL,
                    timeout_seconds=15,
                    retry_until=datetime(
                        2026, 8, 11, 16, 0, 0, tzinfo=timezone.utc
                    ),
                    retry_delay_seconds=3,
                    log=lambda event, message: None,
                    retry_clock=lambda: next(retry_times),
                    sleeper=sleeps.append,
                    clock=Clock(
                        datetime(
                            2026, 8, 11, 15, 59, 58, tzinfo=timezone.utc
                        )
                    ),
                    opener=unavailable,
                )
        self.assertEqual(len(requests), 1)
        self.assertEqual(sleeps, [1.0])

    def test_cli_uses_default_output_and_allows_override(self) -> None:
        now = datetime(2026, 8, 11, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            raw = write_capture_env(root)
            result = CaptureResult(
                raw / "artifact.json.gz",
                EXPECTED_URL,
                now,
                now,
                2,
                "a" * 64,
            )
            override = root / "override"
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch(
                    "adcom_archive.cli.capture_with_retries", return_value=result
                ) as capture, patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(["capture-file", "--lte-guid", LTE_GUID]), 0)
                    self.assertEqual(capture.call_args.kwargs["output_directory"], raw)
                    capture.reset_mock()
                    self.assertEqual(
                        main(
                            [
                                "capture-file",
                                "--lte-guid",
                                LTE_GUID,
                                "--output-directory",
                                str(override),
                            ]
                        ),
                        0,
                    )
                    self.assertEqual(
                        capture.call_args.kwargs["output_directory"], override
                    )

    def test_real_capture_requires_token_environment_variable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            write_capture_env(root, include_token=False)
            with working_directory(root), patch.dict(os.environ, {}, clear=True):
                with patch("sys.stderr", new_callable=io.StringIO) as errors:
                    exit_code = main(
                        [
                            "capture-file",
                            "--lte-guid",
                            LTE_GUID,
                            "--output-directory",
                            str(root / "unused"),
                        ]
                    )
        self.assertEqual(exit_code, 2)
        self.assertIn("ADCOM_API_TOKEN is required", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
