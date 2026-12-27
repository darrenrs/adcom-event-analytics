"""Command-line interface for the website and its data."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from adcom_analytics.site_data import SiteData
from adcom_archive.asset_server import AssetServer, AssetServerError
from adcom_archive.capture import emit_log
from adcom_archive.config import Config, ConfigError, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adcom-analytics")
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser(
        "build", help="bring the site's data up to date with the archive"
    )
    build.add_argument(
        "--rebuild", action="store_true", help="build everything again from nothing"
    )
    build.add_argument("--workers", type=int, default=1, help="processes to use")

    commands.add_parser(
        "import-service",
        help="keep running and turn every captured event into site data",
    )

    serve = commands.add_parser("serve", help="run the website")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=3000)
    return parser


def main(arguments: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(arguments)
    try:
        # Containers get their settings from the environment instead of a file
        config = load_config(require_file=False)
        return {
            "build": _build,
            "import-service": _import_service,
            "serve": _serve,
        }[args.command](args, config)
    except ConfigError as exc:
        emit_log("configuration_failed", str(exc))
        return 2
    except KeyboardInterrupt:
        return 130


def _build(args: argparse.Namespace, config: Config) -> int:
    site = SiteData(config.site_data_directory())
    site.files.mkdir(parents=True, exist_ok=True)
    try:
        with AssetServer(config.assets_url()) as assets:
            site.update_icons(assets)
    except AssetServerError as exc:
        emit_log("icons_not_updated", str(exc))
    changed = site.update(
        config.database_path(),
        rebuild=args.rebuild,
        workers=args.workers,
        progress=lambda message: emit_log("site_data", message),
    )
    emit_log("site_data", "updated" if changed else "already up to date")
    return 0


def _import_service(args: argparse.Namespace, config: Config) -> int:
    from adcom_analytics.import_service import run_import_service

    run_import_service(config)
    return 0


def _serve(args: argparse.Namespace, config: Config) -> int:
    import uvicorn

    from adcom_analytics.website import create_app
    from adcom_archive.jobs.capture_scheduled import scheduled_capture_lock_path

    archive_path = config.database_path()
    app = create_app(
        archive_path,
        config.site_data_directory(),
        config.capture_lock_path() or scheduled_capture_lock_path(archive_path),
    )
    # Visitors' requests are not logged
    uvicorn.run(
        app, host=args.host, port=args.port, access_log=False, proxy_headers=False
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
