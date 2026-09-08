#!/usr/bin/env python3
"""Fetch version-signed AdCom revrush event data into an ignored artifact."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
RELEASE_DATES_PATH = TOOLS_DIR / "adcom_version_release_dates.json"
OUTPUT_PATH = TOOLS_DIR / "adcom_revrush_events.json"


class RevrushFetchError(RuntimeError):
    """The configured revrush snapshot could not be fetched safely."""


def _project_environment() -> dict[str, str]:
    values: dict[str, str] = {}
    env_path = PROJECT_ROOT / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RevrushFetchError(f"could not read {env_path}: {exc}") from exc

    for line_number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise RevrushFetchError(
                f"{env_path}:{line_number}: expected KEY=value"
            )
        key, raw_value = stripped.split("=", 1)
        value = raw_value.strip()
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise RevrushFetchError(
                    f"{env_path}:{line_number}: unterminated quoted value"
                )
            value = value[1:-1]
        values[key.strip()] = value

    for key, value in os.environ.items():
        if key.startswith("ADCOM_"):
            values[key] = value
    return values


def _required(values: dict[str, str], key: str) -> str:
    value = values.get(key)
    if not value or value.startswith("REPLACE_WITH_"):
        raise RevrushFetchError(f"{key} is missing or still a placeholder")
    return value


def _load_versions() -> tuple[str, ...]:
    try:
        release_dates = json.loads(RELEASE_DATES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RevrushFetchError(
            f"could not read {RELEASE_DATES_PATH}: {exc}"
        ) from exc
    if not isinstance(release_dates, dict) or not release_dates:
        raise RevrushFetchError("release-date index must be a non-empty object")
    return tuple(release_dates)


def _fetch_version(base_url: str, token: str, version: str) -> Any:
    url = (
        f"{base_url.rstrip('/')}"
        "/api/calendar/v1/projects/adcomm/environments/prod/tags/"
        f"{version}/event"
    )
    request = urllib.request.Request(
        url,
        headers={"_token": token, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise RevrushFetchError(
            f"version {version}: server returned HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RevrushFetchError(
            f"version {version}: request failed: {exc.reason}"
        ) from exc
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RevrushFetchError(
            f"version {version}: response was not valid JSON"
        ) from exc


def _write_atomically(payload: dict[str, Any]) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=OUTPUT_PATH.parent,
            prefix=f".{OUTPUT_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
        temporary_path.replace(OUTPUT_PATH)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def main() -> int:
    try:
        values = _project_environment()
        base_url = _required(values, "ADCOM_REVRUSH_BASE_URL")
        token = _required(values, "ADCOM_REVRUSH_TOKEN")
        versions = _load_versions()
        payload = {
            version: _fetch_version(base_url, token, version)
            for version in versions
        }
        _write_atomically(payload)
    except RevrushFetchError as exc:
        print(f"revrush fetch failed: {exc}", file=sys.stderr)
        return 2

    print(f"saved {len(payload)} version snapshots to {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
