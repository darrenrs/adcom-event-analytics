"""Downloads the game's Rev Rush calendar, which is separate for each game version."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import httpx


class RevRushCalendarError(RuntimeError):
    """The calendar could not be downloaded."""


def fetch_calendars(
    versions: Iterable[str],
    *,
    base_url: str,
    token: str,
    timeout_seconds: float = 30,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, list[Any]]:
    calendars: dict[str, list[Any]] = {}
    with httpx.Client(
        headers={"_token": token, "Accept": "application/json"},
        timeout=timeout_seconds,
        transport=transport,
    ) as client:
        for version in versions:
            url = (
                f"{base_url.rstrip('/')}/api/calendar/v1/projects/adcomm"
                f"/environments/prod/tags/{version}/event"
            )
            try:
                response = client.get(url)
                response.raise_for_status()
                calendar = response.json()
            except httpx.HTTPStatusError as exc:
                raise RevRushCalendarError(
                    f"version {version}: server returned HTTP {exc.response.status_code}"
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                # The address stays out of logs, so only the kind of error is given
                raise RevRushCalendarError(
                    f"version {version}: {type(exc).__name__}"
                ) from exc
            if not isinstance(calendar, list):
                raise RevRushCalendarError(f"version {version}: not a list of events")
            calendars[version] = calendar
    return calendars
