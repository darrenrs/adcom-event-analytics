"""A small made-up game: events, players and servers for the site's tests."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from adcom_archive.asset_server import AssetServer
from adcom_archive.jobs.enrich_registration import EnrichmentPolicy, enrich_registration
from test_trophy_maximums import small_balance


PLAYERS = 130
FIRST_NUMBER = 1000
GROUPS = ("RANK_UPTO_18", "SPEND_LTE_2", "SPEND_100_TO_500")
FIRST_START = datetime(2026, 1, 1, 16, tzinfo=UTC)


def player_id(index: int) -> str:
    """Looks like a real ID. Some are shorter, because the game drops leading zeros."""

    text = f"{0xA0B1C2D3E4F50000 + index * 7919:X}"
    return text[2:] if index % 10 == 0 else text


def player_number(index: int) -> int | None:
    if index == 1:
        return None
    # Players 2 and 3 share a number
    return FIRST_NUMBER + (2 if index == 3 else index)


def event_guid(key: int) -> str:
    return f"0000000{key}-aaaa-bbbb-cccc-1234567890ab"


def event_times(key: int) -> tuple[datetime, datetime]:
    start = FIRST_START + timedelta(days=7 * (key - 1))
    return start, start + timedelta(hours=(24, 52, 100, 268)[key % 4])


def add_schedule(connection: sqlite3.Connection, keys: range) -> None:
    for key in keys:
        start, end = event_times(key)
        connection.execute(
            """
            INSERT OR IGNORE INTO lte (lteKey, lteGuid, lteName, lteDateFrom, lteDateTo)
            VALUES (?, ?, 'stone', ?, ?)
            """,
            (key, event_guid(key), _stamp(start), _stamp(end)),
        )
    connection.commit()


def results(key: int) -> list[dict[str, Any]]:
    """Everyone but a few players, in another order for every event, with ties."""

    indexes = [i for i in range(PLAYERS) if (i + key) % 11]
    indexes.sort(key=lambda i: (i * 37 + key * 53) % PLAYERS)
    return [
        {
            "id": player_id(index),
            "number": player_number(index),
            "place": place,
            "trophies": 10 * ((len(indexes) - place) // 2 + 1),
            "group": GROUPS[index % 3],
            "shortboard": index % 2,
            "rank": index % 40 + 1,
        }
        for place, index in enumerate(indexes, 1)
    ]


def write_capture(directory: Path, key: int, *, count: int | None = None) -> Path:
    """The file that the capture service saves right after the event."""

    rows = results(key)[:count]
    captured_at = event_times(key)[1] + timedelta(minutes=1)
    payload = {
        "project": "adcom",
        "status": "ok",
        "error": None,
        "resultMap": {
            "results": {
                "rootResults": {
                    "topResults": {
                        "rankedEntry": [
                            {
                                "leaderboardGuid": event_guid(key),
                                "playerId": row["id"],
                                "position": {
                                    "position": row["place"] - 1,
                                    "count": len(rows),
                                },
                                "score": row["trophies"],
                                "rankedScore": 10_000 - row["place"],
                            }
                            for row in rows
                        ]
                    }
                }
            },
            "resolvedPlayers": {
                "objectArray": [
                    {
                        "playerId": row["id"],
                        "sequence": row["number"],
                        "audit": {
                            "created": "2025-11-05T12:00:00Z",
                            "updated": None,
                        },
                        "customData": {"avatarId": "AV0001", "lteRank": row["rank"]},
                    }
                    for row in rows
                    if row["number"]
                ]
            },
        },
    }
    path = directory / f"{event_guid(key)}_{captured_at:%Y%m%dT%H%M%SZ}.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as output:
        json.dump(payload, output)
    return path


# --- Servers -------------------------------------------------------------------------


class FakeAssets:
    """The asset server. Set offline to make every request fail."""

    def __init__(self) -> None:
        self.version = "6.1"
        self.offline = False

    def server(self) -> AssetServer:
        return AssetServer(
            "http://assets.invalid", transport=httpx.MockTransport(self._answer)
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        path = request.url.path.removeprefix("/assets/6bf5/")
        if path == "/":
            title = {
                "dataVersion": self.version,
                "jobCompleteAt": "2025-12-01T00:00:00Z",
            }
            return httpx.Response(200, json={"titles": {"6bf5": title}})
        if path.endswith(".png"):
            picture = io.BytesIO()
            Image.new("RGBA", (64, 64), "red").save(picture, "PNG")
            return httpx.Response(200, content=picture.getvalue())
        files: dict[str, Any] = {
            "balance_manifest.json": {"balances": [{"balanceId": "stone-bal-1"}]},
            "stone/balance.json": small_balance(),
            "common.json": {"Avatars": [{"ID": "AV0001", "VisualKey": "karl"}]},
        }
        if path == "localization.txt":
            return httpx.Response(200, text="lte.stone.name=Stone State\n")
        return httpx.Response(200, json=files[path])


class FakeGame:
    """Answers the request for one player's details of an event."""

    def __init__(self) -> None:
        self.requests = 0
        self.fails = False
        # Raise KeyboardInterrupt, like a stop signal, at this request
        self.stop_at: int | None = None

    def fetch_details(
        self,
        connection: sqlite3.Connection,
        path: Path,
        lte_guid: str,
        log: Any,
        clock: Callable[[], datetime],
    ) -> None:
        key = int(lte_guid.partition("-")[0])
        rows = {row["id"]: row for row in results(key)}
        start = event_times(key)[0]

        def answer(request: httpx.Request) -> httpx.Response:
            self.requests += 1
            if self.requests == self.stop_at:
                raise KeyboardInterrupt
            if self.fails:
                return httpx.Response(500)
            row = rows[request.url.path.rpartition("/")[2]]
            data = {
                "score": row["trophies"],
                "segmentId": f"stone{row['group']}:{row['shortboard']}",
                "created": _stamp(start + timedelta(minutes=row["place"])),
                "updated": _stamp(start + timedelta(hours=20)),
            }
            return httpx.Response(200, json={"data": data})

        async def run() -> None:
            transport = httpx.MockTransport(answer)
            async with httpx.AsyncClient(transport=transport) as client:
                await enrich_registration(
                    connection,
                    database_path=path,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    policy=EnrichmentPolicy(
                        concurrency=4,
                        requests_per_second=1_000_000,
                        timeout_seconds=1,
                        absence_retry_delay_seconds=0,
                        rate_limit_retry_delay_seconds=0,
                        transient_retry_delay_seconds=0,
                    ),
                    lte_guid=lte_guid,
                    all_ltes=False,
                    limit=None,
                    dry_run=False,
                    client=client,
                    clock=clock,
                    log=log,
                )

        asyncio.run(run())


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000000Z")
