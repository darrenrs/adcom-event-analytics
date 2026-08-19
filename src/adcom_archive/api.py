"""HTTP operations and URL construction for the AdCom leaderboard API."""

from __future__ import annotations

import json
import re
from typing import Any, BinaryIO, Callable, ContextManager
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


PROJECT = "adcom"
TOP_COUNT = 9_999_999
_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")


class ApiError(RuntimeError):
    """An API response could not be retrieved or decoded."""


def build_results_url(api_base_url: str, lte_guid: str, player_id: str) -> str:
    validate_identifier("LTE GUID", lte_guid)
    validate_identifier("player ID", player_id)
    base = api_base_url.rstrip("/")
    path = (
        f"/api/leaderboard/v3/project/{PROJECT}/leaderboards/"
        f"{quote(lte_guid, safe='')}/players/{quote(player_id, safe='')}/results"
    )
    query = urlencode(
        {
            "offset": 0,
            "topCount": TOP_COUNT,
            "resolvePlayers": "true",
        }
    )
    return f"{base}{path}?{query}"


def build_registration_url(api_base_url: str, lte_guid: str, player_id: str) -> str:
    validate_identifier("LTE GUID", lte_guid)
    validate_identifier("player ID", player_id)
    base = api_base_url.rstrip("/")
    path = (
        f"/api/leaderboard/v3/project/{PROJECT}/leaderboards/"
        f"{quote(lte_guid, safe='')}/players/{quote(player_id, safe='')}"
    )
    return f"{base}{path}"


def build_schedule_url(api_base_url: str) -> str:
    return f"{api_base_url.rstrip('/')}/api/leaderboard/v3/project/{PROJECT}/leaderboards"


def fetch_schedule(
    *,
    api_base_url: str,
    api_token: str,
    timeout_seconds: float,
    opener: Callable[..., ContextManager[BinaryIO]] = urlopen,
) -> Any:
    request = Request(
        build_schedule_url(api_base_url),
        headers={
            "_token": api_token,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "adcom-leaderboard-archiver/0.0.1",
        },
        method="GET",
    )
    try:
        with opener(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise ApiError(f"HTTP {status} from schedule endpoint")
            try:
                return json.load(response)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ApiError(f"schedule response is not valid JSON: {exc}") from exc
    except HTTPError as exc:
        raise ApiError(f"HTTP {exc.code} from schedule endpoint") from exc


def validate_identifier(label: str, value: str) -> None:
    if not value or not _ID_PATTERN.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
