"""Project-root .env loading and command-specific configuration validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit


_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")


class ConfigError(ValueError):
    """The project configuration is absent or invalid."""


@dataclass(frozen=True)
class Config:
    values: Mapping[str, str]
    env_path: Path

    def database_path(self) -> Path:
        return _absolute_path(self._required("ADCOM_DATABASE_PATH"), "ADCOM_DATABASE_PATH")

    def raw_capture_directory(self) -> Path:
        return _absolute_path(
            self._required("ADCOM_RAW_CAPTURE_DIRECTORY"),
            "ADCOM_RAW_CAPTURE_DIRECTORY",
        )

    def api_base_url(self) -> str:
        value = self._required("ADCOM_API_BASE_URL").rstrip("/")
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigError("ADCOM_API_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.path not in {"", "/"}:
            raise ConfigError("ADCOM_API_BASE_URL must contain only the API origin")
        if parsed.query or parsed.fragment:
            raise ConfigError("ADCOM_API_BASE_URL must not contain a query or fragment")
        return value

    def api_token(self) -> str:
        value = self._required("ADCOM_API_TOKEN")
        if value.startswith("REPLACE_WITH_"):
            raise ConfigError("ADCOM_API_TOKEN is still a placeholder")
        if value != value.strip():
            raise ConfigError("ADCOM_API_TOKEN must not have outer whitespace")
        return value

    def api_timeout_seconds(self) -> float:
        return _positive_float(
            self.values.get("ADCOM_API_TIMEOUT_SECONDS", "30"),
            "ADCOM_API_TIMEOUT_SECONDS",
        )

    def capture_retry_delay_seconds(self) -> float:
        return _positive_float(
            self.values.get("ADCOM_CAPTURE_RETRY_DELAY_SECONDS", "3"),
            "ADCOM_CAPTURE_RETRY_DELAY_SECONDS",
        )

    def enrichment_concurrency(self) -> int:
        return _positive_int(
            self.values.get("ADCOM_ENRICHMENT_CONCURRENCY", "4"),
            "ADCOM_ENRICHMENT_CONCURRENCY",
        )

    def enrichment_requests_per_second(self) -> float:
        return _positive_float(
            self.values.get("ADCOM_ENRICHMENT_REQUESTS_PER_SECOND", "8"),
            "ADCOM_ENRICHMENT_REQUESTS_PER_SECOND",
        )

    def enrichment_absence_retry_delay_seconds(self) -> float:
        return _positive_float(
            self.values.get(
                "ADCOM_ENRICHMENT_ABSENCE_RETRY_DELAY_SECONDS", "5"
            ),
            "ADCOM_ENRICHMENT_ABSENCE_RETRY_DELAY_SECONDS",
        )

    def enrichment_rate_limit_retry_delay_seconds(self) -> float:
        return _positive_float(
            self.values.get(
                "ADCOM_ENRICHMENT_RATE_LIMIT_RETRY_DELAY_SECONDS", "5"
            ),
            "ADCOM_ENRICHMENT_RATE_LIMIT_RETRY_DELAY_SECONDS",
        )

    def enrichment_transient_retry_delay_seconds(self) -> float:
        return _positive_float(
            self.values.get(
                "ADCOM_ENRICHMENT_TRANSIENT_RETRY_DELAY_SECONDS", "60"
            ),
            "ADCOM_ENRICHMENT_TRANSIENT_RETRY_DELAY_SECONDS",
        )

    def revrush_base_url(self) -> str:
        return self._real_value("ADCOM_REVRUSH_BASE_URL")

    def revrush_token(self) -> str:
        return self._real_value("ADCOM_REVRUSH_TOKEN")

    def assets_url(self) -> str:
        return self.values.get("ADCOM_ASSETS_URL") or "http://localhost:3002"

    def capture_lock_path(self) -> Path | None:
        value = self.values.get("ADCOM_CAPTURE_LOCK_PATH")
        return _absolute_path(value, "ADCOM_CAPTURE_LOCK_PATH") if value else None

    def site_data_directory(self) -> Path:
        return _absolute_path(
            self._required("ADCOM_SITE_DATA_DIRECTORY"), "ADCOM_SITE_DATA_DIRECTORY"
        )

    def anchor_player_ids(self) -> tuple[str, ...]:
        raw = self._required("ADCOM_ANCHOR_PLAYER_IDS")
        values = tuple(part.strip() for part in raw.split(","))
        if any(not value for value in values):
            raise ConfigError("ADCOM_ANCHOR_PLAYER_IDS contains an empty entry")
        for number, value in enumerate(values, 1):
            if value.startswith("REPLACE_WITH_"):
                raise ConfigError("ADCOM_ANCHOR_PLAYER_IDS contains a placeholder")
            if not _ID_PATTERN.fullmatch(value):
                raise ConfigError(
                    f"ADCOM_ANCHOR_PLAYER_IDS: entry {number} is not a valid player ID"
                )
        if len(set(values)) != len(values):
            raise ConfigError("ADCOM_ANCHOR_PLAYER_IDS contains a duplicate entry")
        return values

    def _real_value(self, name: str) -> str:
        value = self._required(name)
        if value.startswith("REPLACE_WITH_"):
            raise ConfigError(f"{name} is still a placeholder")
        return value

    def _required(self, name: str) -> str:
        value = self.values.get(name)
        if value is None or not value:
            raise ConfigError(f"{name} is required")
        return value


def load_config(
    *,
    project_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    require_file: bool = True,
) -> Config:
    root = (project_root or Path.cwd()).absolute()
    env_path = root / ".env"
    if env_path.is_file():
        file_values = parse_env_file(env_path)
    elif require_file:
        raise ConfigError(f"configuration file does not exist: {env_path}")
    else:
        file_values = {}
    process_values = os.environ if environ is None else environ
    merged = dict(file_values)
    for key, value in process_values.items():
        if key.startswith("ADCOM_"):
            merged[key] = value
    return Config(merged, env_path)


def parse_env_file(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"could not read configuration file {path}: {exc}") from exc

    values: dict[str, str] = {}
    for line_number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ConfigError(f"{path}:{line_number}: expected KEY=value")
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        if not _KEY_PATTERN.fullmatch(key):
            raise ConfigError(f"{path}:{line_number}: invalid key {key!r}")
        if key in values:
            raise ConfigError(f"{path}:{line_number}: duplicate key {key}")
        value = raw_value.strip()
        if value.startswith(("'", '"')):
            quote = value[0]
            if len(value) < 2 or value[-1] != quote:
                raise ConfigError(f"{path}:{line_number}: unterminated quoted value")
            value = value[1:-1]
        values[key] = value
    return values


def _absolute_path(value: str, name: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{name} must be an absolute path")
    return path


def _positive_float(value: str, name: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not 0 < parsed < float("inf"):
        raise ConfigError(f"{name} must be a positive finite number")
    return parsed


def _positive_int(value: str, name: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return parsed
