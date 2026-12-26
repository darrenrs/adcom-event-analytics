"""The game's balance files as kept in local folders, one folder per game version."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from adcom_archive.trophy_simulation import TrophySimulationError, load_json


@dataclass(frozen=True)
class VersionBalanceCatalog:
    version: str
    release_at: datetime
    paths_by_name: dict[str, tuple[str, Path]]


def _tracker_balance_name(balance_id: str) -> str:
    name, separator, version = balance_id.rpartition("-bal-")
    if not separator or not name or not version:
        raise TrophySimulationError(
            f"tracker balance ID has no event-name component: {balance_id!r}"
        )
    return name


def _version_balance_section(manifest: dict[str, Any], version: str) -> dict[str, str]:
    section = manifest.get("Balance")
    if section is None:
        settings = manifest.get("VersionSettings")
        if isinstance(settings, dict):
            section = settings.get("Balance")
    if not isinstance(section, dict):
        raise TrophySimulationError(
            f"version {version} manifest has no Balance configuration"
        )

    urls = section.get("Urls")
    if urls is None:
        # Older manifests store the balance ID -> URL mapping directly in
        # Balance. Newer manifests wrap it in Balance.Urls.
        urls = section
    if not isinstance(urls, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in urls.items()
    ):
        raise TrophySimulationError(
            f"version {version} manifest has an invalid Balance URL mapping"
        )
    return urls


def _local_balance_path(version_dir: Path, locator: str, data_subdir: str) -> Path:
    filename = Path(urlparse(locator).path).name
    if filename.endswith(".gz"):
        filename = filename[:-3]
    if not filename:
        raise TrophySimulationError(
            f"version {version_dir.name} contains an empty balance locator"
        )
    return version_dir / data_subdir / filename


def _load_version_catalog(
    version_dir: Path,
    version: str,
    release_at: datetime,
    *,
    manifest_name: str,
    data_subdir: str,
) -> VersionBalanceCatalog:
    manifest_path = version_dir / manifest_name
    if not manifest_path.is_file():
        raise TrophySimulationError(
            f"version {version!r} is missing manifest {manifest_path}"
        )
    manifest = load_json(manifest_path)
    paths_by_name: dict[str, tuple[str, Path]] = {}
    for balance_id, locator in _version_balance_section(manifest, version).items():
        if balance_id in {"common", "evergreen"}:
            continue
        try:
            name = _tracker_balance_name(balance_id)
        except TrophySimulationError:
            # Title manifests also contain non-LTE balances. Only IDs following
            # the LTE naming convention participate in the database join.
            continue
        path = _local_balance_path(version_dir, locator, data_subdir)
        if not path.is_file():
            raise TrophySimulationError(
                f"version {version!r} balance {balance_id!r} is missing {path}"
            )
        previous = paths_by_name.get(name)
        if previous is not None:
            raise TrophySimulationError(
                f"version {version!r} balance name {name!r} is ambiguous between "
                f"{previous[0]!r} and {balance_id!r}"
            )
        paths_by_name[name] = (balance_id, path)
    return VersionBalanceCatalog(version, release_at, paths_by_name)


def load_version_catalogs(
    data_files_dir: Path,
    release_dates_path: Path,
    *,
    legacy_data_files_dir: Path | None = None,
    prehistory_version: str | None = None,
    only_version: str | None = None,
) -> tuple[VersionBalanceCatalog, ...]:
    """Index every dated version directory and its locally cached balances."""

    if not data_files_dir.is_dir():
        raise TrophySimulationError(
            f"versioned DataFiles directory does not exist: {data_files_dir}"
        )
    if legacy_data_files_dir is not None and not legacy_data_files_dir.is_dir():
        raise TrophySimulationError(
            f"legacy DataFiles directory does not exist: {legacy_data_files_dir}"
        )
    raw_dates = load_json(release_dates_path)
    dated: list[tuple[datetime, str]] = []
    for version, raw_date in raw_dates.items():
        if not isinstance(raw_date, str):
            raise TrophySimulationError(
                f"release date for version {version!r} must be a string"
            )
        try:
            release_at = datetime.strptime(raw_date, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as exc:
            raise TrophySimulationError(
                f"invalid release date for version {version!r}: {raw_date!r}"
            ) from exc
        dated.append((release_at, version))
    dated.sort()
    if only_version is not None:
        dated = [item for item in dated if item[1] == only_version]
    if not dated:
        raise TrophySimulationError("version release-date index is empty")

    def load_catalog(version: str, release_at: datetime) -> VersionBalanceCatalog:
        current_dir = data_files_dir / version
        if (current_dir / "manifest.json").is_file():
            return _load_version_catalog(
                current_dir,
                version,
                release_at,
                manifest_name="manifest.json",
                data_subdir="data",
            )
        if legacy_data_files_dir is not None:
            legacy_dir = legacy_data_files_dir / version
            if (legacy_dir / "_DataConfig.json").is_file():
                return _load_version_catalog(
                    legacy_dir,
                    version,
                    release_at,
                    manifest_name="_DataConfig.json",
                    data_subdir="raw",
                )
        locations = [str(current_dir / "manifest.json")]
        if legacy_data_files_dir is not None:
            locations.append(
                str(legacy_data_files_dir / version / "_DataConfig.json")
            )
        raise TrophySimulationError(
            f"version {version!r} was not found in " + " or ".join(locations)
        )

    catalogs = [load_catalog(version, release_at) for release_at, version in dated]
    if prehistory_version is not None:
        if prehistory_version in {catalog.version for catalog in catalogs}:
            raise TrophySimulationError(
                "--prehistory-version must name an undated version directory"
            )
        catalogs.insert(
            0,
            load_catalog(prehistory_version, datetime.min.replace(tzinfo=UTC)),
        )
    return tuple(catalogs)
