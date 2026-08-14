"""Schedule response parsing and deterministic SQLite synchronization."""

from __future__ import annotations

import sqlite3
from typing import Any

from adcom_archive.models import LteSchedule, ScheduleChange, ScheduleSyncResult
from adcom_archive.timestamps import format_timestamp, parse_timestamp


class ScheduleError(ValueError):
    """The schedule response does not have the required coherent shape."""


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
                if not dry_run:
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
            if not dry_run:
                connection.execute(
                    """
                    UPDATE lte
                    SET lteName = ?, lteDateFrom = ?, lteDateTo = ?
                    WHERE lteGuid = ?
                    """,
                    (*new_values, record.lte_guid),
                )
        if dry_run:
            connection.rollback()
        else:
            connection.commit()
    except Exception:
        connection.rollback()
        raise

    return ScheduleSyncResult(
        inserted=inserted,
        updated=updated,
        unchanged=unchanged,
        changes=tuple(changes),
        dry_run=dry_run,
    )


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
