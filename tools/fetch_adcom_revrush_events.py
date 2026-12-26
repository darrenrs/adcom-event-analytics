#!/usr/bin/env python3
"""Save the Rev Rush calendar of every game version for tools/trophy_maximums.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from adcom_archive.config import ConfigError, load_config
from adcom_archive.revrush_calendar import RevRushCalendarError, fetch_calendars


TOOLS_DIR = Path(__file__).resolve().parent
RELEASE_DATES_PATH = TOOLS_DIR / "adcom_version_release_dates.json"
OUTPUT_PATH = TOOLS_DIR / "adcom_revrush_events.json"


def main() -> int:
    try:
        config = load_config(project_root=TOOLS_DIR.parent)
        calendars = fetch_calendars(
            json.loads(RELEASE_DATES_PATH.read_text(encoding="utf-8")),
            base_url=config.revrush_base_url(),
            token=config.revrush_token(),
        )
    except (ConfigError, OSError, RevRushCalendarError, ValueError) as exc:
        print(f"revrush fetch failed: {exc}", file=sys.stderr)
        return 2

    temporary_path = OUTPUT_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(calendars, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary_path.replace(OUTPUT_PATH)
    print(f"saved {len(calendars)} version snapshots to {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
