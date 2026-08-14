"""Typed records shared across archive operations."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LteSchedule:
    lte_guid: str
    lte_name: str
    date_from: str
    date_to: str


@dataclass(frozen=True)
class ScheduleChange:
    action: str
    lte_guid: str
    changed_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScheduleSyncResult:
    inserted: int
    updated: int
    unchanged: int
    changes: tuple[ScheduleChange, ...]
    dry_run: bool
