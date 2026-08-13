"""Command-line interface for the leaderboard archiver."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

from adcom_archive.capture import (
    CaptureError,
    build_results_url,
    capture_with_retries,
    emit_log,
    format_timestamp_for_log,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adcom-archive")
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture_parser = subparsers.add_parser(
        "capture-file",
        help="capture one full leaderboard response to a gzip JSON artifact",
    )
    capture_parser.add_argument("--lte-guid", required=True)
    capture_parser.add_argument("--player-id", required=True)
    capture_parser.add_argument("--output-directory", type=Path, required=True)
    capture_parser.add_argument(
        "--api-base-url",
        default=os.environ.get("ADCOM_API_BASE_URL"),
        help="API origin; defaults to ADCOM_API_BASE_URL",
    )
    capture_parser.add_argument("--timeout-seconds", type=float, default=60.0)
    capture_parser.add_argument(
        "--retry-until",
        type=_parse_utc_timestamp,
        help="do not start another attempt at or after this UTC timestamp",
    )
    capture_parser.add_argument("--retry-delay-seconds", type=float, default=3.0)
    capture_parser.add_argument(
        "--print-url",
        action="store_true",
        help="print the exact request URL and exit without making a request",
    )
    return parser


def main(arguments: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(arguments)

    if args.command == "capture-file":
        return _capture_file(args)
    parser.error(f"unsupported command: {args.command}")
    return 2


def _capture_file(args: argparse.Namespace) -> int:
    if not args.api_base_url:
        emit_log(
            "capture_failed",
            "--api-base-url or ADCOM_API_BASE_URL is required",
        )
        return 2

    request_url = build_results_url(
        args.lte_guid,
        args.player_id,
        args.api_base_url,
    )
    if args.print_url:
        print(request_url)
        return 0

    api_token = os.environ.get("ADCOM_API_TOKEN")
    if not api_token:
        emit_log(
            "capture_failed",
            "ADCOM_API_TOKEN is required for a real capture",
        )
        return 2

    emit_log("capture_start", f"url={request_url}", error=False)
    try:
        result = capture_with_retries(
            lte_guid=args.lte_guid,
            player_id=args.player_id,
            api_token=api_token,
            output_directory=args.output_directory,
            api_base_url=args.api_base_url,
            timeout_seconds=args.timeout_seconds,
            retry_until=args.retry_until,
            retry_delay_seconds=args.retry_delay_seconds,
            log=emit_log,
        )
    except (CaptureError, OSError, ValueError) as exc:
        emit_log("capture_failed", f"{type(exc).__name__}: {exc}")
        return 1

    print(
        json.dumps(
            {
                "event": "capture_already_exists"
                if result.already_existed
                else "capture_complete",
                "artifactPath": str(result.artifact_path),
                "requestUrl": result.request_url,
                "requestStartedAt": format_timestamp_for_log(
                    result.request_started_at
                ),
                "responseCompletedAt": format_timestamp_for_log(
                    result.response_completed_at
                ),
                "playerCount": result.player_count,
                "sha256": result.sha256,
            },
            separators=(",", ":"),
            sort_keys=True,
        ),
        flush=True,
    )
    return 0


def _parse_utc_timestamp(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timestamp: {value}") from exc
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamp must include a UTC offset or Z")
    return parsed


if __name__ == "__main__":
    sys.exit(main())
