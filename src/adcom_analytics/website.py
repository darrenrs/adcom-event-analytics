"""The website. It only reads: the site data, and one player's results at a time."""

from __future__ import annotations

import gzip
import ipaddress
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from adcom_analytics.daemons import IMPORT_LOCK_NAME, Daemons
from adcom_analytics.players import Players, clean_playfab_id
from adcom_analytics.site_data import FAVICON_NAME, SiteData


WEB_ROOT = Path(__file__).parent / "web"
ID_LOOKUPS_PER_MINUTE = 10
PLAYER_PAGES_PER_MINUTE = 60

# main.js chooses the page for these addresses
_PAGES = (
    "/",
    "/events",
    "/event/{number:int}",
    "/history",
    "/history/{number:int}",
    "/player/{number:int}",
    "/aggregate",
)
_DATA_FILE = re.compile(r"[a-z0-9-]+\.(json|bin|webp)")
_MEDIA_TYPES = {
    "json": "application/json",
    "bin": "application/octet-stream",
    "webp": "image/webp",
}
_HEADERS = {
    # Tables and charts set sizes and colors in style attributes
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def commit_id() -> str | None:
    """The version of the code. Docker is told, because its image has no repository."""

    commit = os.environ.get("COMMIT_HASH", "")
    if not commit:
        try:
            commit = subprocess.run(
                ["git", "-C", WEB_ROOT, "rev-parse", "--short=7", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None
    return commit if re.fullmatch(r"[0-9a-f]{7,40}", commit) else None


class PlayerLookup(BaseModel):
    playFabId: str


class RateLimit:
    """Allows each visitor a number of requests in any 60 seconds."""

    def __init__(
        self, per_minute: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._per_minute = per_minute
        self._clock = clock
        self._visits: dict[str, deque[float]] = {}

    def allows(self, visitor: str) -> bool:
        now = self._clock()
        if len(self._visits) > 10_000:
            self._visits = {
                key: times for key, times in self._visits.items() if times[-1] > now - 60
            }
        times = self._visits.setdefault(visitor, deque())
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= self._per_minute:
            return False
        times.append(now)
        return True


def visitor_of(request: Request) -> str:
    """The visitor's address, as told by nginx on the same server."""

    address = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for")
    try:
        if forwarded and ipaddress.ip_address(address).is_private:
            # nginx adds the address it saw last. Earlier ones can be made up
            address = forwarded.rpartition(",")[2].strip()
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6:
        # One home usually has a whole /64 network
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


def create_app(
    archive_path: Path, site_directory: Path, capture_lock_path: Path
) -> FastAPI:
    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    site = SiteData(site_directory)
    players = Players(archive_path)
    daemons = Daemons([capture_lock_path, site_directory / IMPORT_LOCK_NAME])
    id_lookups = RateLimit(ID_LOOKUPS_PER_MINUTE)
    player_pages = RateLimit(PLAYER_PAGES_PER_MINUTE)

    @app.middleware("http")
    async def add_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        for name, value in _HEADERS.items():
            response.headers[name] = value
        # Files named after their content say so themselves
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        # The default answer repeats what was sent
        return _error(400, "The request is not valid.")

    def answer(find: Callable[[Path], dict[str, Any] | None]) -> Response:
        totals_path = site.totals_path()
        if totals_path is None:
            return _error(503, "The statistics are not ready yet.")
        player = find(totals_path)
        if player is None:
            return _error(404, "No results were found for this player.")
        return JSONResponse(player, headers={"Cache-Control": "no-store"})

    @app.get("/api/site")
    def current_files() -> Response:
        index = site.index()
        if not index:
            return _error(503, "The statistics are not ready yet.")
        return JSONResponse({key: index[key] for key in ("events", "aggregate")})

    @app.get("/api/status")
    def status() -> Response:
        return JSONResponse(
            {"daemon": "running" if daemons.are_running() else "stopped"},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/player")
    def player_by_id(lookup: PlayerLookup, request: Request) -> Response:
        if not id_lookups.allows(visitor_of(request)):
            return _error(429, "Too many lookups. Try again in a minute.")
        playfab_id = clean_playfab_id(lookup.playFabId)
        if playfab_id is None:
            return _error(
                400, "A PlayFab ID has up to 16 characters: 0 to 9 and A to F."
            )
        return answer(lambda totals: players.by_playfab_id(totals, playfab_id))

    @app.get("/api/player/{number}")
    def player_by_number(number: int, request: Request) -> Response:
        if not player_pages.allows(visitor_of(request)):
            return _error(429, "Too many players opened. Try again in a minute.")
        if not 0 < number < 2**31:
            return _error(404, "No results were found for this player.")
        return answer(lambda totals: players.by_number(totals, number))

    @app.get("/data/{name}")
    def data_file(name: str, request: Request) -> Response:
        match = _DATA_FILE.fullmatch(name)
        if match is None:
            return _error(404, "Not found.")
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        media_type = _MEDIA_TYPES[match[1]]
        path = site.files / name
        if match[1] != "webp":
            path = site.files / f"{name}.gz"
            headers |= {"Vary": "Accept-Encoding"}
        if not path.is_file():
            return _error(404, "Not found.")
        if path.suffix == ".gz":
            if "gzip" not in request.headers.get("accept-encoding", ""):
                return Response(
                    gzip.decompress(path.read_bytes()),
                    media_type=media_type,
                    headers=headers,
                )
            headers |= {"Content-Encoding": "gzip"}
        return FileResponse(path, media_type=media_type, headers=headers)

    @app.get("/favicon.png")
    def favicon() -> Response:
        path = site_directory / FAVICON_NAME
        return FileResponse(path) if path.is_file() else _error(404, "Not found.")

    commit = commit_id()

    def page(request: Request, status_code: int = 200) -> Response:
        html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        # nginx may keep the site in a folder that this program never sees. The way up to it
        # from this page is the same in any folder
        way_up = "../" * (request.url.path.count("/") - 1) or "./"
        html = html.replace('<base href="/" />', f'<base href="{way_up}" />')
        text = f'<span class="f">{commit}</span> •' if commit else ""
        return HTMLResponse(html.replace("<!-- commit -->", text), status_code)

    for address in _PAGES:
        app.add_api_route(address, page, methods=["GET"])

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> Response:
        if request.url.path.startswith(("/api/", "/data/", "/static/")):
            return _error(404, "Not found.")
        # The site says so itself, with its menu
        return page(request, 404)

    app.mount("/static", StaticFiles(directory=WEB_ROOT / "static"), name="static")
    return app


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": message}, status_code=status, headers={"Cache-Control": "no-store"}
    )
