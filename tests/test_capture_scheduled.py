from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from adcom_archive.api import TerminalApiError, TransientApiError
from adcom_archive.capture import AllAnchorsUnavailable, CaptureResult
from adcom_archive.database import connect_database, initialize_database
from adcom_archive.jobs.capture_scheduled import (
    ScheduledCaptureError,
    run_scheduled_capture,
    scheduled_capture_process_lock,
)
from adcom_archive.models import LteSchedule, ScheduleSyncResult
from adcom_archive.schedule import sync_schedule


class StopLoop(Exception):
    pass


class FakeTime:
    def __init__(self, wall: datetime, *, stop_after_sleeps: int):
        self.wall = wall
        self.monotonic_value = 0.0
        self.stop_after_sleeps = stop_after_sleeps
        self.sleeps: list[float] = []

    def wall_clock(self) -> datetime:
        return self.wall

    def monotonic_clock(self) -> float:
        return self.monotonic_value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.wall += timedelta(seconds=seconds)
        self.monotonic_value += seconds
        if len(self.sleeps) >= self.stop_after_sleeps:
            raise StopLoop()


def schedule_records() -> tuple[LteSchedule, ...]:
    return (
        LteSchedule(
            "LTE-A",
            "A",
            "2026-08-23T16:00:00.000000Z",
            "2026-08-24T15:59:00.000000Z",
        ),
        LteSchedule(
            "LTE-B",
            "B",
            "2026-08-24T16:00:00.000000Z",
            "2026-08-25T15:59:00.000000Z",
        ),
        LteSchedule(
            "LTE-C",
            "C",
            "2026-08-25T16:00:00.000000Z",
            "2026-08-26T15:59:00.000000Z",
        ),
    )


def prepare_database(root: Path) -> Path:
    database = root / "archive.sqlite"
    initialize_database(database)
    connection = connect_database(database)
    try:
        sync_schedule(connection, schedule_records(), dry_run=False)
    finally:
        connection.close()
    return database


def sync_result() -> ScheduleSyncResult:
    return ScheduleSyncResult(0, 0, 3, (), False)


class ScheduledCaptureTests(unittest.TestCase):
    def test_startup_refreshes_then_captures_at_exact_end(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 15, 58, tzinfo=timezone.utc),
                stop_after_sleeps=3,
            )
            operations = []
            logs = []

            def refresh(connection, **kwargs):
                operations.append(("refresh", fake_time.wall))
                return sync_result()

            def capture(**kwargs):
                operations.append(("capture", fake_time.wall, kwargs))
                return CaptureResult(
                    output / "LTE-A_20260824T155901Z.json.gz",
                    "https://api.invalid/results",
                    fake_time.wall,
                    fake_time.wall + timedelta(seconds=1),
                    2,
                    "a" * 64,
                )

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=refresh,
                    capture_operation=capture,
                    logger=lambda event, fields, error: logs.append(
                        (event, dict(fields), error)
                    ),
                    install_signal_handlers=False,
                )

            self.assertEqual(operations[0][0], "refresh")
            capture_operation = next(item for item in operations if item[0] == "capture")
            self.assertEqual(
                capture_operation[1],
                datetime(2026, 8, 24, 15, 59, tzinfo=timezone.utc),
            )
            self.assertEqual(
                capture_operation[2]["retry_until"],
                datetime(2026, 8, 24, 16, 0, tzinfo=timezone.utc),
            )
            complete = next(item for item in logs if item[0] == "scheduled_capture_complete")
            self.assertEqual(complete[1]["timing"], "onTime")

            connection = connect_database(database)
            try:
                row = connection.execute(
                    """
                    SELECT ingestMethod, ingestProcessStatus, ingestFilePath
                    FROM lte WHERE lteGuid = 'LTE-A'
                    """
                ).fetchone()
                self.assertEqual(tuple(row), (None, None, None))
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM lte_player").fetchone()[0],
                    0,
                )
            finally:
                connection.close()

    def test_due_capture_precedes_startup_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 15, 59, 10, tzinfo=timezone.utc),
                stop_after_sleeps=1,
            )
            operations = []

            def capture(**kwargs):
                operations.append("capture")
                return CaptureResult(
                    output / "LTE-A_20260824T155911Z.json.gz",
                    "https://api.invalid/results",
                    fake_time.wall,
                    fake_time.wall + timedelta(seconds=1),
                    2,
                    "b" * 64,
                )

            def refresh(connection, **kwargs):
                operations.append("refresh")
                return sync_result()

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=refresh,
                    capture_operation=capture,
                    logger=lambda event, fields, error: None,
                    install_signal_handlers=False,
                )
            self.assertEqual(operations[:2], ["capture", "refresh"])

    def test_refresh_is_deferred_when_timeout_could_cross_capture_end(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 15, 58, 55, tzinfo=timezone.utc),
                stop_after_sleeps=2,
            )
            operations = []

            def capture(**kwargs):
                operations.append(("capture", fake_time.wall))
                return CaptureResult(
                    output / "LTE-A_20260824T155901Z.json.gz",
                    "https://api.invalid/results",
                    fake_time.wall,
                    fake_time.wall + timedelta(seconds=1),
                    2,
                    "d" * 64,
                )

            def refresh(connection, **kwargs):
                operations.append(("refresh", fake_time.wall))
                return sync_result()

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=refresh,
                    capture_operation=capture,
                    logger=lambda event, fields, error: None,
                    install_signal_handlers=False,
                )
            self.assertEqual(
                operations[:2],
                [
                    (
                        "capture",
                        datetime(2026, 8, 24, 15, 59, tzinfo=timezone.utc),
                    ),
                    (
                        "refresh",
                        datetime(2026, 8, 24, 15, 59, tzinfo=timezone.utc),
                    ),
                ],
            )

    def test_all_anchor_404_is_suppressed_and_missed_without_process_exit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 15, 59, 10, tzinfo=timezone.utc),
                stop_after_sleeps=3,
            )
            captures = []
            logs = []

            def capture(**kwargs):
                captures.append(kwargs["lte_guid"])
                raise AllAnchorsUnavailable("all anchors returned 404")

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=lambda connection, **kwargs: sync_result(),
                    capture_operation=capture,
                    logger=lambda event, fields, error: logs.append(
                        (event, dict(fields), error)
                    ),
                    install_signal_handlers=False,
                )
            self.assertEqual(captures, ["LTE-A"])
            self.assertTrue(any(event == "scheduled_capture_terminal" for event, _, _ in logs))
            self.assertTrue(any(event == "scheduled_capture_missed" for event, _, _ in logs))

    def test_transient_schedule_refresh_retries_after_five_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 14, 0, tzinfo=timezone.utc),
                stop_after_sleeps=11,
            )
            refresh_times = []

            def refresh(connection, **kwargs):
                refresh_times.append(fake_time.monotonic_value)
                if len(refresh_times) == 1:
                    raise TransientApiError("temporary failure")
                return sync_result()

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=refresh,
                    capture_operation=lambda **kwargs: self.fail(
                        "capture was not due"
                    ),
                    logger=lambda event, fields, error: None,
                    install_signal_handlers=False,
                )
            self.assertEqual(refresh_times, [0.0, 300.0])

    def test_terminal_schedule_refresh_exits_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 14, 0, tzinfo=timezone.utc),
                stop_after_sleeps=1,
            )
            logs = []

            with self.assertRaises(TerminalApiError):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=lambda connection, **kwargs: (_ for _ in ()).throw(
                        TerminalApiError("authentication failed")
                    ),
                    capture_operation=lambda **kwargs: self.fail(
                        "capture was not due"
                    ),
                    logger=lambda event, fields, error: logs.append(
                        (event, dict(fields), error)
                    ),
                    install_signal_handlers=False,
                )
            self.assertEqual(fake_time.sleeps, [])
            self.assertTrue(
                any(event == "schedule_refresh_global_failure" for event, _, _ in logs)
            )

    def test_missing_capture_directory_is_global_startup_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            with self.assertRaises(ScheduledCaptureError):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=root / "missing",
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    install_signal_handlers=False,
                )

    def test_existing_artifact_timing_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = prepare_database(root)
            output = root / "raw"
            output.mkdir()
            fake_time = FakeTime(
                datetime(2026, 8, 24, 15, 59, 10, tzinfo=timezone.utc),
                stop_after_sleeps=1,
            )
            logs = []

            def capture(**kwargs):
                return CaptureResult(
                    output / "LTE-A_20260824T155901Z.json.gz",
                    "https://api.invalid/results",
                    fake_time.wall,
                    fake_time.wall,
                    2,
                    "c" * 64,
                    already_existed=True,
                )

            with self.assertRaises(StopLoop):
                run_scheduled_capture(
                    database_path=database,
                    output_directory=output,
                    api_base_url="https://api.invalid",
                    api_token="token",
                    timeout_seconds=10,
                    player_ids=("PLAYER",),
                    capture_retry_delay_seconds=3,
                    wall_clock=fake_time.wall_clock,
                    monotonic_clock=fake_time.monotonic_clock,
                    sleeper=fake_time.sleep,
                    refresh_operation=lambda connection, **kwargs: sync_result(),
                    capture_operation=capture,
                    logger=lambda event, fields, error: logs.append(
                        (event, dict(fields), error)
                    ),
                    install_signal_handlers=False,
                )
            complete = next(item for item in logs if item[0] == "scheduled_capture_complete")
            self.assertEqual(complete[1]["timing"], "unknownExisting")
            self.assertNotIn("responseCompletedAt", complete[1])

    def test_process_lock_is_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "archive.sqlite"
            with scheduled_capture_process_lock(database):
                with self.assertRaises(ScheduledCaptureError):
                    with scheduled_capture_process_lock(database):
                        self.fail("second lock unexpectedly succeeded")


if __name__ == "__main__":
    unittest.main()
