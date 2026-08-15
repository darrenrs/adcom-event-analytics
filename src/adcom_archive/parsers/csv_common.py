"""Strict lexical helpers and canonical records for historical CSV inputs."""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from adcom_archive.timestamps import format_timestamp, parse_timestamp


CSV_METHOD_OLD = "csvOldSchema"
CSV_METHOD_NEW = "csvNewSchema"

OLD_HEADER = (
    "demographics.playFabId",
    "demographics.guid",
    "demographics.dateUpdated",
    "demographics.dateCreated",
    "demographics.ordinal",
    "leaderboard_global.position",
    "leaderboard_global.trophies",
    "leaderboard_global.tiebreaker",
    "leaderboard_segment.position",
    "leaderboard_segment.segmentId",
)

NEW_HEADER = (
    "playerId",
    "playerGuid",
    "playerSequence",
    "auditCreated",
    "auditUpdated",
    "rank",
    "playerCount",
    "trophies",
    "tiebreaker",
    "divisionRank",
    "divisionId",
    "divisionType",
    "divisionSuffix",
    "eventPlayerGuid",
    "dateJoined",
    "dateUpdated",
)

_EXPORTER_NAIVE_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$"
)


class CsvIngestError(ValueError):
    """A CSV container, field, or row violates the accepted source contract."""


@dataclass(frozen=True)
class CanonicalCsvPlayer:
    player_id: str
    position: int
    player_count: int | None
    score: float
    ranked_score: float
    ranked_score_exact: str
    playermeta_sequence: int | None
    playermeta_audit_created: str | None
    playermeta_audit_updated: str | None
    player_observed_at: str
    lte_registration_created: str | None
    lte_registration_updated: str | None
    segment_id: str | None
    segment_category: str | None
    segment_number: int | None
    segment_position_reported: int | None
    lte_registration_processed: int
    lte_registration_observed_at: str | None


def detect_csv_method(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            reader = csv.reader(source, strict=True)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise CsvIngestError("CSV file is empty") from exc
    except UnicodeDecodeError as exc:
        raise CsvIngestError(f"CSV is not valid UTF-8: {exc}") from exc
    except csv.Error as exc:
        raise CsvIngestError(f"malformed CSV header: {exc}") from exc

    if any("\x00" in field for field in header):
        raise CsvIngestError("CSV header contains NUL data")
    candidate = tuple(header)
    if candidate == OLD_HEADER:
        return CSV_METHOD_OLD
    if candidate == NEW_HEADER:
        return CSV_METHOD_NEW
    raise CsvIngestError("CSV header does not exactly match an accepted schema")


def required_player_id(value: str, *, field: str, line_number: int) -> str:
    if not value:
        raise _field_error(line_number, field, "must not be empty")
    if value != value.strip():
        raise _field_error(
            line_number, field, "must not have leading or trailing whitespace"
        )
    return value


def required_decimal(value: str, *, field: str, line_number: int) -> Decimal:
    if not value:
        raise _field_error(line_number, field, "must not be empty")
    if value != value.strip():
        raise _field_error(
            line_number, field, "must not have leading or trailing whitespace"
        )
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise _field_error(line_number, field, "must be a decimal number") from exc
    if not parsed.is_finite():
        raise _field_error(line_number, field, "must be finite")
    return parsed


def required_integral(value: str, *, field: str, line_number: int) -> int:
    parsed = required_decimal(value, field=field, line_number=line_number)
    integral = parsed.to_integral_value()
    if parsed != integral:
        raise _field_error(line_number, field, "must have an integral value")
    return int(integral)


def optional_sequence(value: str, *, field: str, line_number: int) -> int | None:
    if value == "":
        return None
    parsed = required_integral(value, field=field, line_number=line_number)
    if parsed < 0:
        raise _field_error(line_number, field, "must not be negative")
    return parsed or None


def canonical_scores(
    trophies: str,
    tiebreaker: str,
    *,
    trophies_field: str,
    tiebreaker_field: str,
    line_number: int,
) -> tuple[float, float, str]:
    score_decimal = required_decimal(
        trophies, field=trophies_field, line_number=line_number
    )
    tiebreaker_decimal = required_decimal(
        tiebreaker, field=tiebreaker_field, line_number=line_number
    )
    ranked_decimal = score_decimal + tiebreaker_decimal
    if not ranked_decimal.is_finite():
        raise _field_error(line_number, "rankedScore", "must be finite")
    score = float(score_decimal)
    ranked_score = float(ranked_decimal)
    if not math.isfinite(score) or not math.isfinite(ranked_score):
        raise _field_error(
            line_number, "score/rankedScore", "is outside SQLite REAL range"
        )
    return score, ranked_score, str(ranked_decimal)


def optional_aware_timestamp(
    value: str, *, field: str, line_number: int
) -> str | None:
    if value == "":
        return None
    try:
        return format_timestamp(parse_timestamp(value))
    except ValueError as exc:
        raise _field_error(line_number, field, str(exc)) from exc


def optional_new_timestamp(
    value: str, *, field: str, line_number: int
) -> str | None:
    if value == "":
        return None
    if _EXPORTER_NAIVE_TIMESTAMP.fullmatch(value):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise _field_error(line_number, field, "invalid exporter timestamp") from exc
        return format_timestamp(parsed.replace(tzinfo=timezone.utc))
    return optional_aware_timestamp(value, field=field, line_number=line_number)


def field_map(header: tuple[str, ...], row: list[str]) -> dict[str, str]:
    return dict(zip(header, row, strict=True))


def _field_error(line_number: int, field: str, message: str) -> CsvIngestError:
    return CsvIngestError(f"CSV record {line_number} field {field}: {message}")
