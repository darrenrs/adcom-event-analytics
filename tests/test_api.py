from __future__ import annotations

import io
import json
import unittest
from urllib.error import URLError

from adcom_archive.api import (
    ApiError,
    AuthenticationApiError,
    MalformedApiResponse,
    TerminalApiError,
    TransientApiError,
    build_registration_url,
    fetch_schedule,
)


API_BASE_URL = "https" + "://api.invalid"


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200):
        super().__init__(data)
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class ApiTests(unittest.TestCase):
    def test_registration_url_uses_exact_player_path(self) -> None:
        self.assertEqual(
            build_registration_url(API_BASE_URL, "LTE-GUID", "PLAYER-ID"),
            API_BASE_URL
            + "/api/leaderboard/v3/project/adcom/leaderboards/"
            "LTE-GUID/players/PLAYER-ID",
        )

    def test_schedule_request_uses_exact_path_header_and_timeout(self) -> None:
        requests = []
        payload = {"project": "adcom", "status": "ok", "data": []}

        def opener(request: object, timeout: float) -> FakeResponse:
            requests.append((request, timeout))
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        self.assertEqual(
            fetch_schedule(
                api_base_url=API_BASE_URL,
                api_token="fixture-auth-value",
                timeout_seconds=17,
                opener=opener,
            ),
            payload,
        )
        request, timeout = requests[0]
        self.assertEqual(
            request.full_url,
            API_BASE_URL
            + "/api/leaderboard/v3/project/adcom/leaderboards",
        )
        self.assertEqual(request.get_header("_token"), "fixture-auth-value")
        self.assertEqual(timeout, 17)

    def test_schedule_rejects_non_200_and_invalid_json(self) -> None:
        for response, message in (
            (FakeResponse(b"", status=503), "HTTP 503"),
            (FakeResponse(b"not-json"), "not valid JSON"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(
                ApiError, message
            ):
                fetch_schedule(
                    api_base_url=API_BASE_URL,
                    api_token="fixture-auth-value",
                    timeout_seconds=17,
                    opener=lambda request, timeout, response=response: response,
                )

    def test_schedule_failure_categories_are_typed(self) -> None:
        cases = (
            (401, AuthenticationApiError),
            (404, TerminalApiError),
            (429, TransientApiError),
            (503, TransientApiError),
            (302, TerminalApiError),
        )
        for status, error_type in cases:
            with self.subTest(status=status), self.assertRaises(error_type):
                fetch_schedule(
                    api_base_url=API_BASE_URL,
                    api_token="fixture-auth-value",
                    timeout_seconds=17,
                    opener=lambda request, timeout, status=status: FakeResponse(
                        b"", status=status
                    ),
                )

        with self.assertRaises(MalformedApiResponse):
            fetch_schedule(
                api_base_url=API_BASE_URL,
                api_token="fixture-auth-value",
                timeout_seconds=17,
                opener=lambda request, timeout: FakeResponse(b"not-json"),
            )

        with self.assertRaises(TransientApiError):
            fetch_schedule(
                api_base_url=API_BASE_URL,
                api_token="fixture-auth-value",
                timeout_seconds=17,
                opener=lambda request, timeout: (_ for _ in ()).throw(
                    URLError("temporary DNS failure")
                ),
            )


if __name__ == "__main__":
    unittest.main()
