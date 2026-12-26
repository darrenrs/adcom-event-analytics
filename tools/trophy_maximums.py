#!/usr/bin/env python3
"""Print theoretical LTE trophy maximums from versioned AdCom balances.

This is intentionally a read-only report. It reads canonical LTE
instances from the leaderboard archive, resolves the active app version and
balance JSON for each instance, simulates the agreed upper-bound model, and
writes tabular output to stdout. It opens the archive database in read-only
mode and never writes a report file.
"""

from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

from adcom_archive.balance_catalog import (
    VersionBalanceCatalog,
    load_version_catalogs,
)
from adcom_archive.trophy_simulation import (
    BalanceSimulator,
    EventSimulationResult,
    RevRushWindow,
    ScheduledLte,
    SimulationState,
    TrophySimulationError,
    load_json,
    parse_asset_time,
    parse_revrush_calendars,
    resolve_revrush_windows,
    simulate_event,
)


@dataclass(frozen=True)
class ScenarioTotals:
    month: int
    year: int
    continuous: int


@dataclass(frozen=True)
class ReportRow:
    event: ScheduledLte
    duration_hours: Decimal
    free_trophies: int
    totals: ScenarioTotals
    final_resources_continuous: str = ""
    final_bottom_generators_continuous: str = ""
    revrush_count: int = 0
    revrush_summary: str = ""
    optimal_wait_rank_continuous: int = 0


def _default_release_dates_path() -> Path:
    return Path(__file__).with_name("adcom_version_release_dates.json")


def _default_revrush_events_path() -> Path:
    return Path(__file__).with_name("adcom_revrush_events.json")


def _default_database_path() -> Path:
    value = os.environ.get("ADCOM_DATABASE_PATH")
    if value is None:
        env_path = Path(__file__).resolve().parents[1] / ".env"
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise TrophySimulationError(
                "database path was not supplied and the project .env could not "
                f"be read: {exc}"
            ) from exc
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, candidate = stripped.split("=", 1)
            if key.strip() == "ADCOM_DATABASE_PATH":
                value = candidate.strip()
                if value.startswith(("'", '"')) and value[-1:] == value[0]:
                    value = value[1:-1]
                break
    if not value:
        raise TrophySimulationError(
            "ADCOM_DATABASE_PATH is missing; set it in the environment or project .env"
        )
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise TrophySimulationError("ADCOM_DATABASE_PATH must be absolute")
    return path


def load_balance_paths(assets_dir: Path) -> dict[str, Path]:
    """Load the old tracker asset layout (retained for library compatibility)."""

    manifest = load_json(assets_dir / "balance_manifest.json")
    paths: dict[str, Path] = {}
    for entry in manifest.get("balances", []):
        balance_id = entry["balanceId"]
        asset_id = entry.get("assetBalanceId", balance_id)
        if balance_id in {"common", "evergreen"}:
            continue
        path = assets_dir / asset_id / "balance.json"
        if not path.is_file():
            raise TrophySimulationError(
                f"current balance {balance_id!r} is missing {path}"
            )
        paths[balance_id] = path
    return paths


def load_database_events(
    database_path: Path, catalogs: Sequence[VersionBalanceCatalog]
) -> tuple[ScheduledLte, ...]:
    """Read canonical LTE instances and resolve their versioned balances."""

    if not database_path.is_file():
        raise TrophySimulationError(
            f"archive database does not exist: {database_path}"
        )

    if not catalogs:
        raise TrophySimulationError("no version balance catalogs were loaded")
    catalogs = tuple(sorted(catalogs, key=lambda catalog: catalog.release_at))

    connection: sqlite3.Connection | None = None
    try:
        # URI mode=ro prevents SQLite from creating or modifying the database.
        # query_only provides a second guard against accidental writes.
        uri = f"{database_path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            """
            SELECT lteGuid, lteName, lteDateFrom, lteDateTo
            FROM lte
            ORDER BY lteDateFrom, lteDateTo, lteGuid
            """
        ).fetchall()
    except sqlite3.Error as exc:
        raise TrophySimulationError(
            f"could not read archive database {database_path}: {exc}"
        ) from exc
    finally:
        if connection is not None:
            connection.close()

    events: list[ScheduledLte] = []
    unresolved_prehistory: list[tuple[str, datetime]] = []
    unknown_names: set[tuple[str, str]] = set()
    for row in rows:
        lte_name = str(row["lteName"])
        start = parse_asset_time(str(row["lteDateFrom"]))
        eligible = [catalog for catalog in catalogs if catalog.release_at <= start]
        if not eligible:
            unresolved_prehistory.append((lte_name, start))
            continue
        catalog = eligible[-1]
        resolved = catalog.paths_by_name.get(lte_name)
        if resolved is None:
            unknown_names.add((catalog.version, lte_name))
            continue
        balance_id, _ = resolved
        event = ScheduledLte(
            start=start,
            end=parse_asset_time(str(row["lteDateTo"])),
            balance_id=balance_id,
            theme_id=lte_name,
            source="database",
            lte_guid=str(row["lteGuid"]),
            lte_name=lte_name,
            balance_version=catalog.version,
        )
        if event.duration_seconds <= 0:
            raise TrophySimulationError(
                f"invalid database interval for LTE {event.lte_guid!r}: "
                f"{event.start.isoformat()} to {event.end.isoformat()}"
            )
        events.append(event)

    if unresolved_prehistory:
        oldest_name, oldest_start = min(unresolved_prehistory, key=lambda item: item[1])
        first_dated = next(
            catalog
            for catalog in catalogs
            if catalog.release_at != datetime.min.replace(tzinfo=UTC)
        )
        raise TrophySimulationError(
            f"{len(unresolved_prehistory)} database LTEs predate the first indexed "
            f"release ({first_dated.version} on {first_dated.release_at.date()}); "
            f"oldest is {oldest_name!r} at {oldest_start.date()}. Supply "
            "--prehistory-version only after choosing an explicit fallback policy"
        )
    if unknown_names:
        raise TrophySimulationError(
            "database LTE names have no balance in their selected version: "
            + ", ".join(
                f"{version}:{name}" for version, name in sorted(unknown_names)
            )
        )
    return tuple(events)


def expand_schedule(schedule: dict[str, Any]) -> tuple[ScheduledLte, ...]:
    one_offs = [
        ScheduledLte(
            start=parse_asset_time(event["StartTime"]),
            end=parse_asset_time(event["EndTime"]),
            balance_id=event["BalanceId"],
            theme_id=event["ThemeId"],
            source="one-off",
        )
        for event in schedule.get("LteOneOff", [])
    ]
    for event in one_offs:
        if event.start >= event.end:
            raise TrophySimulationError(
                f"invalid one-off interval for {event.balance_id}: "
                f"{event.start.isoformat()}..{event.end.isoformat()}"
            )

    balance_metadata = {
        item["BalanceId"]: item for item in schedule.get("LteBalanceData", [])
    }
    recurring: list[ScheduledLte] = []
    day_indexes = {
        "Monday": 0,
        "Tuesday": 1,
        "Wednesday": 2,
        "Thursday": 3,
        "Friday": 4,
        "Saturday": 5,
        "Sunday": 6,
    }
    for cycle in schedule.get("LteSchedule", []):
        balance_ids = cycle["LteBalanceIds"]
        if not balance_ids:
            continue
        try:
            target_weekday = day_indexes[cycle["StartDayOfTheWeek"]]
            durations = {
                balance_id: int(balance_metadata[balance_id]["DurationHours"])
                for balance_id in balance_ids
            }
        except KeyError as exc:
            raise TrophySimulationError(
                f"recurring schedule references missing metadata: {exc}"
            ) from exc

        first_start = parse_asset_time(cycle["StartTime"])
        while first_start.weekday() != target_weekday:
            first_start += timedelta(days=1)
        first_start = first_start.replace(hour=int(cycle["StartHourUTC"]))
        cycle_end = parse_asset_time(cycle["EndTime"])
        index = 0
        current_duration = durations[balance_ids[0]]
        current_end = first_start + timedelta(hours=current_duration)

        while current_end <= cycle_end:
            current_start = current_end - timedelta(hours=current_duration)
            while any(
                current_start < one_off.end and one_off.start < current_end
                for one_off in one_offs
            ):
                current_start += timedelta(days=7)
                current_end += timedelta(days=7)
            if current_end >= cycle_end:
                break

            balance_id = balance_ids[index % len(balance_ids)]
            current_duration = durations[balance_id]
            current_start = current_end - timedelta(hours=current_duration)
            metadata = balance_metadata[balance_id]
            recurring.append(
                ScheduledLte(
                    start=current_start,
                    end=current_end,
                    balance_id=balance_id,
                    theme_id=metadata["ThemeId"],
                    source="recurring",
                )
            )

            next_balance_id = balance_ids[(index + 1) % len(balance_ids)]
            next_duration = durations[next_balance_id]
            current_end += timedelta(
                days=7, hours=next_duration - current_duration
            )
            current_duration = next_duration
            index += 1

    events = [*one_offs, *recurring]
    events.sort(key=lambda event: (event.start, event.end, event.balance_id))
    return tuple(events)


def _simulate_event_job(
    job_id: int,
    balance_path: str,
    event: ScheduledLte,
    windows: tuple[RevRushWindow, ...],
) -> tuple[int, EventSimulationResult]:
    return job_id, simulate_event(load_json(Path(balance_path)), event, windows)


def _scientific(value: float) -> str:
    return format(value, ".5e")


def _format_final_counts(
    simulator: BalanceSimulator, state: SimulationState
) -> tuple[str, str]:
    resources = ";".join(
        f"{industry.resource_id}={_scientific(state.counts[industry.resource_id])}"
        for industry in simulator.industries
    )
    generators = ";".join(
        f"{industry.last_generator_id}="
        f"{_scientific(state.counts[industry.last_generator_id])}"
        for industry in simulator.industries
    )
    return resources, generators


def _format_revrush_summary(windows: Sequence[RevRushWindow]) -> str:
    return ";".join(
        f"{window.display_name}@{_timestamp(window.start)}..{_timestamp(window.end)}"
        for window in windows
    )


def _event_simulation_signature(
    event: ScheduledLte,
    windows: Sequence[RevRushWindow],
    balance_fingerprint: str | None = None,
) -> tuple[Any, ...]:
    return (
        balance_fingerprint or f"{event.balance_version}:{event.balance_id}",
        event.duration_seconds,
        tuple(
            (
                int((window.start - event.start).total_seconds()),
                int((window.end - event.start).total_seconds()),
                window.priority,
                window.modifications,
            )
            for window in windows
        ),
    )


def build_report(
    database_path: Path,
    data_files_dir: Path,
    *,
    release_dates_path: Path | None = None,
    revrush_events_path: Path | None = None,
    legacy_data_files_dir: Path | None = None,
    prehistory_version: str | None = None,
    workers: int | None = None,
) -> tuple[ReportRow, ...]:
    catalogs = load_version_catalogs(
        data_files_dir,
        release_dates_path or _default_release_dates_path(),
        legacy_data_files_dir=legacy_data_files_dir,
        prehistory_version=prehistory_version,
    )
    events = load_database_events(database_path, catalogs)
    rush_path = revrush_events_path or _default_revrush_events_path()
    raw_calendars = load_json(rush_path)
    rush_snapshots = parse_revrush_calendars(raw_calendars)
    balance_paths = {
        (catalog.version, balance_id): path
        for catalog in catalogs
        for balance_id, path in catalog.paths_by_name.values()
    }

    simulators: dict[tuple[str, str], BalanceSimulator] = {}
    for key in sorted({(event.balance_version, event.balance_id) for event in events}):
        simulator = BalanceSimulator(":".join(key), load_json(balance_paths[key]))
        simulators[key] = simulator

    event_windows = [
        resolve_revrush_windows(event, rush_snapshots, raw_calendars)
        for event in events
    ]
    representative_jobs: dict[tuple[Any, ...], int] = {}
    event_job_ids: list[int] = []
    for event, windows in zip(events, event_windows):
        key = (event.balance_version, event.balance_id)
        signature = _event_simulation_signature(
            event, windows, balance_paths[key].name
        )
        event_job_ids.append(
            representative_jobs.setdefault(signature, len(representative_jobs))
        )
    jobs: dict[int, tuple[ScheduledLte, tuple[RevRushWindow, ...]]] = {}
    for event, windows, job_id in zip(events, event_windows, event_job_ids):
        jobs.setdefault(job_id, (event, windows))

    worker_count = workers or min(8, os.cpu_count() or 1, len(jobs))
    event_results: dict[int, EventSimulationResult] = {}
    if worker_count == 1:
        for job_id, (event, windows) in jobs.items():
            key = (event.balance_version, event.balance_id)
            _, result = _simulate_event_job(
                job_id,
                str(balance_paths[key]),
                event,
                windows,
            )
            event_results[job_id] = result
    else:
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(
                    _simulate_event_job,
                    job_id,
                    str(balance_paths[key]),
                    event,
                    windows,
                ): job_id
                for job_id, (event, windows) in jobs.items()
                for key in [(event.balance_version, event.balance_id)]
            }
            for future in as_completed(futures):
                job_id, result = future.result()
                event_results[job_id] = result

    rows: list[ReportRow] = []
    for event, windows, job_id in zip(events, event_windows, event_job_ids):
        key = (event.balance_version, event.balance_id)
        simulator = simulators[key]
        result = event_results[job_id]
        resources, generators = _format_final_counts(
            simulator, result.continuous.state
        )
        rows.append(
            ReportRow(
                event=event,
                duration_hours=Decimal(event.duration_seconds) / Decimal(3600),
                free_trophies=result.continuous.free_trophies,
                totals=ScenarioTotals(
                    month=result.month.total_trophies,
                    year=result.year.total_trophies,
                    continuous=result.continuous.total_trophies,
                ),
                final_resources_continuous=resources,
                final_bottom_generators_continuous=generators,
                revrush_count=len(windows),
                revrush_summary=_format_revrush_summary(windows),
                optimal_wait_rank_continuous=result.continuous.wait_rank,
            )
        )
    return tuple(rows)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".")


def _report_version(value: str) -> str:
    # A bare value such as 6.20 is routinely inferred as a decimal by TSV
    # consumers and displayed as 6.2.  Versions are identifiers, not numbers;
    # the conventional prefix keeps every minor component intact.
    return f"v{value}"


def write_tsv(rows: Sequence[ReportRow], stream: TextIO) -> None:
    writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
    writer.writerow(
        (
            "lte_guid",
            "lte_name",
            "start_utc",
            "end_utc",
            "duration_hours",
            "balance_version",
            "balance_id",
            "theme_id",
            "event_source",
            "max_trophies_30d",
            "max_trophies_365d",
            "max_trophies_continuous",
            "free_cycle_trophies",
            "continuous_warp_days",
            "final_resources_continuous",
            "final_bottom_generators_continuous",
            "revrush_count",
            "revrush_summary",
            "optimal_wait_rank_if_trophy_revrush_else_max",
        )
    )
    for row in rows:
        writer.writerow(
            (
                row.event.lte_guid,
                row.event.lte_name,
                _timestamp(row.event.start),
                _timestamp(row.event.end),
                _duration(row.duration_hours),
                _report_version(row.event.balance_version),
                row.event.balance_id,
                row.event.theme_id,
                row.event.source,
                row.totals.month,
                row.totals.year,
                row.totals.continuous,
                row.free_trophies,
                row.event.continuous_warp_days,
                row.final_resources_continuous,
                row.final_bottom_generators_continuous,
                row.revrush_count,
                row.revrush_summary,
                row.optimal_wait_rank_continuous,
            )
        )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read every LTE instance from the archive database and print its "
            "theoretical trophy maximums as TSV on stdout."
        ),
        epilog=(
            "The simulator never writes a report file. Redirect stdout if a saved "
            "copy is wanted."
        ),
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help=(
            "absolute path to the leaderboard archive SQLite database; it is opened "
            "read-only (default: ADCOM_DATABASE_PATH from the environment or project "
            ".env)"
        ),
    )
    parser.add_argument(
        "data_files_dir",
        type=Path,
        help=(
            "current-format versioned AdCom DataFiles root; these versions take "
            "precedence over duplicate versions in the legacy root (for example: "
            "/Users/darrenrs/code/AdCom/DataFiles/6bf5)"
        ),
    )
    parser.add_argument(
        "--release-dates",
        type=Path,
        default=_default_release_dates_path(),
        help=(
            "JSON object mapping app versions to UTC release dates (default: "
            "tools/adcom_version_release_dates.json beside this script)"
        ),
    )
    parser.add_argument(
        "--revrush-events",
        type=Path,
        default=_default_revrush_events_path(),
        help=(
            "version-signed RevRush calendar JSON (default: "
            "tools/adcom_revrush_events.json beside this script)"
        ),
    )
    parser.add_argument(
        "--legacy-data-files-dir",
        type=Path,
        help=(
            "older-format AdCom DataFiles root containing per-version "
            "_DataConfig.json and raw directories; required for LTEs whose selected "
            "version exists only in ADCOM_OLD"
        ),
    )
    parser.add_argument(
        "--prehistory-version",
        help=(
            "map every LTE before the first indexed release date to this one version; "
            "disabled by default and normally unnecessary with a complete index"
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help=(
            "positive number of simulation worker processes (default: the smallest "
            "of 8, CPU count, and unique balance simulations; use 1 for serial)"
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.workers is not None and args.workers < 1:
            raise TrophySimulationError("--workers must be at least 1")
        database_path = args.database or _default_database_path()
        rows = build_report(
            database_path.resolve(),
            args.data_files_dir.resolve(),
            release_dates_path=args.release_dates.resolve(),
            revrush_events_path=args.revrush_events.resolve(),
            legacy_data_files_dir=(
                args.legacy_data_files_dir.resolve()
                if args.legacy_data_files_dir is not None
                else None
            ),
            prehistory_version=args.prehistory_version,
            workers=args.workers,
        )
        write_tsv(rows, sys.stdout)
    except TrophySimulationError as exc:
        print(f"trophy simulation failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
