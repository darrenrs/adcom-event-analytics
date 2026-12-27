"""Whether the background services are running.

Each of them keeps a file locked for as long as it runs. The system releases the lock
when the service ends in any way, so nothing has to be written or cleaned up.
"""

from __future__ import annotations

import fcntl
import time
from collections.abc import Callable
from pathlib import Path


IMPORT_LOCK_NAME = "import-service.lock"

CHECK_AGAIN_AFTER_SECONDS = 10


def holds_lock(path: Path) -> bool:
    try:
        with path.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False  # The service never ran here
    return False


class Daemons:
    def __init__(
        self, lock_paths: list[Path], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lock_paths = lock_paths
        self._clock = clock
        self._checked_at: float | None = None
        self._running = False

    def are_running(self) -> bool:
        """True only if all of them are."""

        # A service cannot start in the instant of a check, so there are not many
        now = self._clock()
        if self._checked_at is None or now - self._checked_at >= CHECK_AGAIN_AFTER_SECONDS:
            self._running = all(holds_lock(path) for path in self._lock_paths)
            self._checked_at = now
        return self._running
