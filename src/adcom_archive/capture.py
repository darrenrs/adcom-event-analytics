"""Capture one full leaderboard response as a durable gzip artifact."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, ContextManager
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from adcom_archive.api import build_results_url, validate_identifier
from adcom_archive.artifacts import sha256_file
from adcom_archive.timestamps import (
    format_timestamp,
    format_timestamp_for_filename,
    utc_now,
)


class CaptureError(RuntimeError):
    """The response could not be safely captured and validated."""


class AnchorUnavailable(CaptureError):
    """The selected anchor player cannot supply this LTE."""


class TerminalCaptureError(CaptureError):
    """Retrying this request or another anchor will not fix the failure."""


@dataclass(frozen=True)
class CaptureResult:
    artifact_path: Path
    request_url: str
    request_started_at: datetime
    response_completed_at: datetime
    player_count: int
    sha256: str
    already_existed: bool = False


def capture_once(
    *,
    lte_guid: str,
    player_id: str,
    api_token: str,
    output_directory: Path,
    api_base_url: str,
    timeout_seconds: float,
    clock: Callable[[], datetime] = utc_now,
    opener: Callable[..., ContextManager[BinaryIO]] = urlopen,
) -> CaptureResult:
    """Make at most one request and retain exactly one validated final artifact."""

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if not api_token.strip():
        raise ValueError("API token must not be empty")

    validate_identifier("LTE GUID", lte_guid)
    validate_identifier("player ID", player_id)
    output_directory = output_directory.expanduser().absolute()
    output_directory.mkdir(parents=True, exist_ok=True)

    existing = _existing_artifacts(output_directory, lte_guid)
    if len(existing) > 1:
        raise CaptureError(
            f"multiple final artifacts already exist for {lte_guid}: "
            + ", ".join(str(path) for path in existing)
        )
    request_url = build_results_url(api_base_url, lte_guid, player_id)
    if existing:
        artifact_path = existing[0]
        player_count = validate_artifact(artifact_path)
        timestamp = datetime.fromtimestamp(artifact_path.stat().st_mtime, timezone.utc)
        return CaptureResult(
            artifact_path=artifact_path,
            request_url=request_url,
            request_started_at=timestamp,
            response_completed_at=timestamp,
            player_count=player_count,
            sha256=sha256_file(artifact_path),
            already_existed=True,
        )

    request_started_at = _aware_utc(clock())
    request = Request(
        request_url,
        headers={
            "_token": api_token,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "adcom-leaderboard-archiver/0.0.1",
        },
        method="GET",
    )
    temporary_path = output_directory / (
        f".{lte_guid}.{os.getpid()}.{uuid.uuid4().hex}.json.gz.part"
    )

    try:
        try:
            with opener(request, timeout=timeout_seconds) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise _error_for_http_status(status)
                with temporary_path.open("xb") as raw_file:
                    with gzip.GzipFile(
                        filename="",
                        mode="wb",
                        fileobj=raw_file,
                        mtime=0,
                    ) as gzip_file:
                        shutil.copyfileobj(response, gzip_file, length=1024 * 1024)
                    raw_file.flush()
                    os.fsync(raw_file.fileno())
        except HTTPError as exc:
            raise _error_for_http_status(exc.code) from exc

        response_completed_at = _aware_utc(clock())
        player_count = validate_artifact(temporary_path)
        final_path = output_directory / (
            f"{lte_guid}_{format_timestamp_for_filename(response_completed_at)}.json.gz"
        )
        if final_path.exists():
            raise CaptureError(f"refusing to overwrite existing artifact: {final_path}")
        os.replace(temporary_path, final_path)
        _fsync_directory(output_directory)
        return CaptureResult(
            artifact_path=final_path,
            request_url=request_url,
            request_started_at=request_started_at,
            response_completed_at=response_completed_at,
            player_count=player_count,
            sha256=sha256_file(final_path),
        )
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def capture_with_retries(
    *,
    lte_guid: str,
    player_ids: tuple[str, ...],
    retry_until: datetime | None,
    retry_delay_seconds: float,
    log: Callable[[str, str], None],
    retry_clock: Callable[[], datetime] = utc_now,
    sleeper: Callable[[float], None] = time.sleep,
    **capture_arguments: object,
) -> CaptureResult:
    """Retry transient failures and fall through unavailable anchors in order."""

    if not player_ids:
        raise ValueError("at least one anchor player ID is required")
    if retry_delay_seconds <= 0:
        raise ValueError("retry_delay_seconds must be positive")
    retry_until = _aware_utc(retry_until) if retry_until is not None else None
    anchor_index = 0
    attempt = 0

    while True:
        if retry_until is not None and _aware_utc(retry_clock()) >= retry_until:
            raise CaptureError(
                "retry deadline reached before a successful capture: "
                f"{format_timestamp(retry_until)}"
            )
        attempt += 1
        player_id = player_ids[anchor_index]
        try:
            return capture_once(
                lte_guid=lte_guid,
                player_id=player_id,
                **capture_arguments,  # type: ignore[arg-type]
            )
        except AnchorUnavailable as exc:
            log(
                "capture_anchor_unavailable",
                f"anchorIndex={anchor_index + 1} error={exc}",
            )
            anchor_index += 1
            if anchor_index >= len(player_ids):
                raise CaptureError("no configured anchor can supply this LTE") from exc
        except TerminalCaptureError:
            raise
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            log(
                "capture_attempt_failed",
                f"attempt={attempt} anchorIndex={anchor_index + 1} "
                f"error={type(exc).__name__}: {exc}",
            )
            if retry_until is None:
                raise
            remaining = (retry_until - _aware_utc(retry_clock())).total_seconds()
            if remaining <= 0:
                raise CaptureError("retry deadline reached after failed capture") from exc
            sleeper(min(retry_delay_seconds, remaining))


def validate_artifact(path: Path) -> int:
    """Return ranked-player count after validating the required response shape."""

    try:
        with gzip.open(path, "rt", encoding="utf-8") as input_file:
            payload = json.load(input_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CaptureError(f"response is not valid gzip JSON: {exc}") from exc

    try:
        ranked_entries = payload["resultMap"]["results"]["rootResults"][
            "topResults"
        ]["rankedEntry"]
    except (KeyError, TypeError) as exc:
        raise CaptureError(
            "response lacks resultMap.results.rootResults.topResults.rankedEntry"
        ) from exc

    if not isinstance(ranked_entries, list) or not ranked_entries:
        raise CaptureError("response contains no global ranked entries")

    first = ranked_entries[0]
    if not isinstance(first, dict):
        raise CaptureError("first global ranked entry is not an object")
    required_fields = {"playerId", "position", "score", "rankedScore"}
    missing_fields = sorted(required_fields.difference(first))
    if missing_fields:
        raise CaptureError(
            "first global ranked entry lacks required fields: "
            + ", ".join(missing_fields)
        )
    position = first.get("position")
    if not isinstance(position, dict) or "position" not in position:
        raise CaptureError("first global ranked entry lacks position.position")
    return len(ranked_entries)


def emit_log(event: str, message: str, *, error: bool = True) -> None:
    record = {
        "timestamp": format_timestamp(utc_now()),
        "event": event,
        "message": message,
    }
    print(
        json.dumps(record, separators=(",", ":"), sort_keys=True),
        file=sys.stderr if error else sys.stdout,
        flush=True,
    )


def _error_for_http_status(status: int) -> CaptureError:
    if status == 404:
        return AnchorUnavailable("HTTP 404 from leaderboard endpoint")
    if status in {401, 403} or 400 <= status < 500 and status != 429:
        return TerminalCaptureError(f"HTTP {status} from leaderboard endpoint")
    return CaptureError(f"HTTP {status} from leaderboard endpoint")


def _existing_artifacts(output_directory: Path, lte_guid: str) -> list[Path]:
    return sorted(output_directory.glob(f"{lte_guid}_*.json.gz"))


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
