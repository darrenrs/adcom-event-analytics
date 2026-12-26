"""Reads the game's files from the adcom-assets server."""

from __future__ import annotations

from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx


TITLE_ID = "6bf5"
_NOT_EVENTS = {"common", "evergreen"}


class AssetServerError(RuntimeError):
    """The asset server is unavailable or gave an unexpected answer."""


@dataclass(frozen=True)
class AssetStatus:
    game_version: str
    updated_at: str


class AssetServer:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 30,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url, timeout=timeout_seconds, transport=transport
        )

    def __enter__(self) -> AssetServer:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def status(self) -> AssetStatus:
        payload = self._get("/").json()
        try:
            title = payload["titles"][TITLE_ID]
            return AssetStatus(str(title["dataVersion"]), str(title["jobCompleteAt"]))
        except (KeyError, TypeError) as exc:
            raise AssetServerError("asset server has no data for the game") from exc

    def file(self, path: str) -> bytes:
        return self._get(f"/assets/{TITLE_ID}/{path}").content

    def json(self, path: str) -> Any:
        return self._get(f"/assets/{TITLE_ID}/{path}").json()

    def event_themes(self) -> dict[str, str]:
        """Theme ID of every event, with the folder its files are in."""

        themes: dict[str, str] = {}
        for entry in self.json("balance_manifest.json")["balances"]:
            name, separator, _ = entry["balanceId"].rpartition("-bal-")
            if separator and name not in _NOT_EVENTS:
                themes[name] = entry.get("assetBalanceId", name)
        return themes

    def _get(self, path: str) -> httpx.Response:
        try:
            response = self._client.get(path)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise AssetServerError(f"could not read {path}: {exc}") from exc
        return response
