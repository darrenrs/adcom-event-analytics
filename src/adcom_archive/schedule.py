"""Schedule response parsing and deterministic SQLite synchronization."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, BinaryIO, Callable, ContextManager
from urllib.request import urlopen

from adcom_archive.api import fetch_schedule
from adcom_archive.database import DatabaseError
from adcom_archive.models import LteSchedule, ScheduleChange, ScheduleSyncResult
from adcom_archive.timestamps import format_timestamp, parse_timestamp, utc_now


class ScheduleError(ValueError):
    """The schedule response does not have the required coherent shape."""


class ScheduleInvariantError(ScheduleError):
    """The normalized schedule cannot safely drive continual capture."""


@dataclass(frozen=True)
class SchedulePair:
    lte_guid: str
    lte_name: str
    date_from: datetime
    date_to: datetime
    successor_guid: str
    successor_date_from: datetime


def parse_schedule_response(payload: Any) -> tuple[LteSchedule, ...]:
    if not isinstance(payload, dict):
        raise ScheduleError("schedule response must be an object")
    if payload.get("project") != "adcom":
        raise ScheduleError("schedule response project is not adcom")
    if payload.get("status") != "ok" or payload.get("error") is not None:
        raise ScheduleError("schedule response status is not ok")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ScheduleError("schedule response data must be an array")

    records: list[LteSchedule] = []
    seen_guids: set[str] = set()
    for index, item in enumerate(data):
        definition = _nested_dict(item, "instance", "definition")
        if definition is None or definition.get("project") != "adcom":
            continue
        record = _parse_adcom_record(item, index)
        if record.lte_guid in seen_guids:
            raise ScheduleError(f"duplicate AdCom LTE GUID: {record.lte_guid}")
        seen_guids.add(record.lte_guid)
        records.append(record)

    records.sort(key=lambda record: (record.date_from, record.lte_guid))
    return tuple(records)


def sync_schedule(
    connection: sqlite3.Connection,
    records: tuple[LteSchedule, ...],
    *,
    dry_run: bool,
    validation_time: datetime | None = None,
) -> ScheduleSyncResult:
    changes: list[ScheduleChange] = []
    inserted = updated = unchanged = 0

    connection.execute("BEGIN IMMEDIATE" if not dry_run else "BEGIN")
    try:
        for record in records:
            existing = connection.execute(
                """
                SELECT lteName, lteDateFrom, lteDateTo
                FROM lte
                WHERE lteGuid = ?
                """,
                (record.lte_guid,),
            ).fetchone()
            if existing is None:
                inserted += 1
                changes.append(ScheduleChange("insert", record.lte_guid))
                connection.execute(
                    """
                    INSERT INTO lte (lteGuid, lteName, lteDateFrom, lteDateTo)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        record.lte_guid,
                        record.lte_name,
                        record.date_from,
                        record.date_to,
                    ),
                )
                continue

            field_names = ("lteName", "lteDateFrom", "lteDateTo")
            new_values = (record.lte_name, record.date_from, record.date_to)
            changed_fields = tuple(
                field
                for field, old, new in zip(field_names, existing, new_values)
                if old != new
            )
            if not changed_fields:
                unchanged += 1
                continue
            updated += 1
            changes.append(
                ScheduleChange("update", record.lte_guid, changed_fields)
            )
            connection.execute(
                """
                UPDATE lte
                SET lteName = ?, lteDateFrom = ?, lteDateTo = ?
                WHERE lteGuid = ?
                """,
                (*new_values, record.lte_guid),
            )
        if validation_time is not None:
            select_schedule_pair(
                load_schedule_records(connection),
                now=validation_time,
            )
        if dry_run:
            connection.rollback()
        else:
            connection.commit()
    except BaseException:
        connection.rollback()
        raise

    return ScheduleSyncResult(
        inserted=inserted,
        updated=updated,
        unchanged=unchanged,
        changes=tuple(changes),
        dry_run=dry_run,
    )


def refresh_schedule(
    connection: sqlite3.Connection,
    *,
    api_base_url: str,
    api_token: str,
    timeout_seconds: float,
    dry_run: bool,
    now: datetime | None = None,
    opener: Callable[..., ContextManager[BinaryIO]] = urlopen,
) -> ScheduleSyncResult:
    """Fetch, parse, validate, and transactionally synchronize one schedule."""

    validation_time = _aware_utc(now or utc_now())
    payload = fetch_schedule(
        api_base_url=api_base_url,
        api_token=api_token,
        timeout_seconds=timeout_seconds,
        opener=opener,
    )
    records = parse_schedule_response(payload)
    select_schedule_pair(records, now=validation_time)
    try:
        return sync_schedule(
            connection,
            records,
            dry_run=dry_run,
            validation_time=validation_time,
        )
    except sqlite3.Error as exc:
        raise DatabaseError(f"could not synchronize LTE schedule: {exc}") from exc


def load_schedule_records(
    connection: sqlite3.Connection,
) -> tuple[LteSchedule, ...]:
    rows = connection.execute(
        """
        SELECT lteGuid, lteName, lteDateFrom, lteDateTo
        FROM lte
        ORDER BY lteDateFrom, lteGuid
        """
    ).fetchall()
    return tuple(
        LteSchedule(
            lte_guid=row["lteGuid"],
            lte_name=row["lteName"],
            date_from=row["lteDateFrom"],
            date_to=row["lteDateTo"],
        )
        for row in rows
    )


def select_schedule_pair(
    records: tuple[LteSchedule, ...],
    *,
    now: datetime,
    excluded_guids: frozenset[str] = frozenset(),
) -> SchedulePair:
    """Validate schedule invariants and select the one relevant capture pair."""

    now = _aware_utc(now)
    normalized = _validated_datetime_records(records)

    for index, (record, date_from, date_to) in enumerate(normalized[:-1]):
        successor, successor_from, _ = normalized[index + 1]
        if record.lte_guid in excluded_guids:
            continue
        if date_to <= now < successor_from:
            return SchedulePair(
                record.lte_guid,
                record.lte_name,
                date_from,
                date_to,
                successor.lte_guid,
                successor_from,
            )

    for index, (record, date_from, date_to) in enumerate(normalized):
        if record.lte_guid in excluded_guids or date_to <= now:
            continue
        if index + 1 >= len(normalized):
            raise ScheduleInvariantError(
                f"LTE {record.lte_guid} has no scheduled successor"
            )
        successor, successor_from, _ = normalized[index + 1]
        return SchedulePair(
            record.lte_guid,
            record.lte_name,
            date_from,
            date_to,
            successor.lte_guid,
            successor_from,
        )

    raise ScheduleInvariantError(
        "schedule has no usable current-or-future LTE and successor"
    )


def _validated_datetime_records(
    records: tuple[LteSchedule, ...],
) -> tuple[tuple[LteSchedule, datetime, datetime], ...]:
    if not records:
        raise ScheduleInvariantError("schedule contains no AdCom LTEs")

    normalized: list[tuple[LteSchedule, datetime, datetime]] = []
    end_to_guid: dict[datetime, str] = {}
    for record in records:
        try:
            date_from = parse_timestamp(record.date_from)
            date_to = parse_timestamp(record.date_to)
        except ValueError as exc:
            raise ScheduleInvariantError(
                f"LTE {record.lte_guid} has an invalid stored timestamp: {exc}"
            ) from exc
        if date_from >= date_to:
            raise ScheduleInvariantError(
                f"LTE {record.lte_guid} dateFrom must precede dateTo"
            )
        duplicate_guid = end_to_guid.get(date_to)
        if duplicate_guid is not None:
            raise ScheduleInvariantError(
                "LTEs have duplicate dateTo: "
                f"{duplicate_guid} and {record.lte_guid}"
            )
        end_to_guid[date_to] = record.lte_guid
        normalized.append((record, date_from, date_to))

    normalized.sort(key=lambda item: (item[1], item[0].lte_guid))
    for current, successor in zip(normalized, normalized[1:]):
        current_record, _, current_to = current
        successor_record, successor_from, _ = successor
        if successor_from <= current_to:
            raise ScheduleInvariantError(
                "LTE intervals overlap or leave no capture window: "
                f"{current_record.lte_guid} and {successor_record.lte_guid}"
            )
    return tuple(normalized)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_adcom_record(item: Any, index: int) -> LteSchedule:
    instance = _require_dict(item, f"data[{index}]").get("instance")
    instance = _require_dict(instance, f"data[{index}].instance")
    definition = _require_dict(
        instance.get("definition"), f"data[{index}].instance.definition"
    )
    status = _require_dict(instance.get("status"), f"data[{index}].instance.status")

    guids = (instance.get("guid"), definition.get("guid"), status.get("guid"))
    if any(not isinstance(guid, str) or not guid for guid in guids):
        raise ScheduleError(f"data[{index}] has a missing GUID")
    if len(set(guids)) != 1:
        raise ScheduleError(f"data[{index}] has mismatched GUIDs")
    lte_guid = guids[0]

    name = definition.get("name")
    if not isinstance(name, str) or not name:
        raise ScheduleError(f"data[{index}] has a missing LTE name")
    segment_definition = _require_dict(
        definition.get("segmentDefinition"),
        f"data[{index}].instance.definition.segmentDefinition",
    )
    segment_configuration = _require_dict(
        segment_definition.get("configuration"),
        f"data[{index}].instance.definition.segmentDefinition.configuration",
    )
    if segment_configuration.get("SEGMENT_PREFIX") != name:
        raise ScheduleError(f"data[{index}] has a mismatched segment prefix")

    requirements = definition.get("requirements")
    if not isinstance(requirements, list):
        raise ScheduleError(f"data[{index}] requirements must be an array")
    date_requirements = [
        requirement
        for requirement in requirements
        if isinstance(requirement, dict) and requirement.get("name") == "date"
    ]
    if len(date_requirements) != 1:
        raise ScheduleError(f"data[{index}] must have exactly one date requirement")
    date_requirement = date_requirements[0]
    if date_requirement.get("not") is not False:
        raise ScheduleError(f"data[{index}] has a negated date requirement")
    date_from = _normalize_date(date_requirement.get("dateFrom"), index, "dateFrom")
    date_to = _normalize_date(date_requirement.get("dateTo"), index, "dateTo")
    if date_from >= date_to:
        raise ScheduleError(f"data[{index}] dateFrom must precede dateTo")

    return LteSchedule(lte_guid, name, date_from, date_to)


def _normalize_date(value: Any, index: int, field: str) -> str:
    if not isinstance(value, str):
        raise ScheduleError(f"data[{index}] has a missing {field}")
    try:
        return format_timestamp(parse_timestamp(value))
    except ValueError as exc:
        raise ScheduleError(f"data[{index}] has an invalid {field}: {value!r}") from exc


def _nested_dict(value: Any, *keys: str) -> dict[str, Any] | None:
    current = value
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, dict) else None


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ScheduleError(f"{label} must be an object")
    return value
