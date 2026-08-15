"""Validation and canonical conversion for full-leaderboard JSON responses."""

from __future__ import annotations

import gzip
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adcom_archive.timestamps import format_timestamp, parse_timestamp


class FullJsonError(ValueError):
    """A full-leaderboard artifact does not have the required coherent shape."""


@dataclass(frozen=True)
class JsonPlayerRow:
    player_id: str
    position: int
    player_count: int
    score: float
    ranked_score: float
    playermeta_sequence: int | None
    playermeta_audit_created: str | None
    playermeta_audit_updated: str | None
    player_observed_at: str
    custom_avatar_id: str | None
    custom_lte_rank: int | None
    custom_data_accepted: int


@dataclass(frozen=True)
class ParsedFullJson:
    players: tuple[JsonPlayerRow, ...]
    resolved_player_count: int

    @property
    def player_count(self) -> int:
        return len(self.players)

    @property
    def missing_resolved_player_count(self) -> int:
        return self.player_count - self.resolved_player_count


def parse_full_json(
    path: Path,
    *,
    lte_guid: str,
    player_observed_at: str,
    accept_custom_data: bool,
) -> ParsedFullJson:
    """Parse one plain or gzip-wrapped full response into canonical player rows."""

    try:
        if path.name.endswith(".json.gz"):
            with gzip.open(path, "rt", encoding="utf-8") as input_file:
                payload = json.load(input_file)
        else:
            with path.open("rt", encoding="utf-8") as input_file:
                payload = json.load(input_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FullJsonError(f"artifact is not valid UTF-8 JSON: {exc}") from exc

    root = _require_object(payload, "response")
    if root.get("project") != "adcom":
        raise FullJsonError("response project is not adcom")
    if root.get("status") != "ok":
        raise FullJsonError("response status is not ok")
    if "error" not in root or root["error"] is not None:
        raise FullJsonError("response error is not null")

    result_map = _require_object(root.get("resultMap"), "resultMap")
    results = _require_object(result_map.get("results"), "resultMap.results")
    root_results = _require_object(
        results.get("rootResults"), "resultMap.results.rootResults"
    )
    top_results = _require_object(
        root_results.get("topResults"),
        "resultMap.results.rootResults.topResults",
    )
    ranked_entries = top_results.get("rankedEntry")
    if not isinstance(ranked_entries, list) or not ranked_entries:
        raise FullJsonError("rankedEntry must be a nonempty array")

    resolved_players = _require_object(
        result_map.get("resolvedPlayers"), "resultMap.resolvedPlayers"
    ).get("objectArray")
    if not isinstance(resolved_players, list):
        raise FullJsonError("resultMap.resolvedPlayers.objectArray must be an array")

    resolved_by_player = _parse_resolved_players(
        resolved_players, accept_custom_data=accept_custom_data
    )
    ranked = _parse_ranked_entries(ranked_entries, lte_guid=lte_guid)
    ranked_ids = {entry.player_id for entry in ranked}
    extra_resolved = sorted(set(resolved_by_player).difference(ranked_ids))
    if extra_resolved:
        raise FullJsonError(
            "resolved player is not present in rankedEntry: " + extra_resolved[0]
        )

    players: list[JsonPlayerRow] = []
    for entry in ranked:
        resolved = resolved_by_player.get(entry.player_id)
        players.append(
            JsonPlayerRow(
                player_id=entry.player_id,
                position=entry.position,
                player_count=entry.player_count,
                score=entry.score,
                ranked_score=entry.ranked_score,
                playermeta_sequence=(resolved.sequence if resolved else None),
                playermeta_audit_created=(resolved.audit_created if resolved else None),
                playermeta_audit_updated=(resolved.audit_updated if resolved else None),
                player_observed_at=player_observed_at,
                custom_avatar_id=(resolved.avatar_id if resolved else None),
                custom_lte_rank=(resolved.lte_rank if resolved else None),
                custom_data_accepted=1 if accept_custom_data else 0,
            )
        )
    return ParsedFullJson(tuple(players), len(resolved_by_player))


@dataclass(frozen=True)
class _RankedEntry:
    player_id: str
    position: int
    player_count: int
    score: float
    ranked_score: float


@dataclass(frozen=True)
class _ResolvedPlayer:
    sequence: int | None
    audit_created: str | None
    audit_updated: str | None
    avatar_id: str | None
    lte_rank: int | None


def _parse_ranked_entries(entries: list[Any], *, lte_guid: str) -> list[_RankedEntry]:
    parsed: list[_RankedEntry] = []
    player_ids: set[str] = set()
    positions: set[int] = set()
    reported_counts: set[int] = set()
    for index, value in enumerate(entries):
        entry = _require_object(value, f"rankedEntry[{index}]")
        if entry.get("leaderboardGuid") != lte_guid:
            raise FullJsonError(
                f"rankedEntry[{index}].leaderboardGuid does not match filename LTE GUID"
            )
        player_id = entry.get("playerId")
        if not isinstance(player_id, str) or not player_id:
            raise FullJsonError(f"rankedEntry[{index}].playerId must be a nonempty string")
        if player_id in player_ids:
            raise FullJsonError(f"duplicate ranked playerId: {player_id}")

        position_object = _require_object(
            entry.get("position"), f"rankedEntry[{index}].position"
        )
        position = _require_integer(
            position_object.get("position"),
            f"rankedEntry[{index}].position.position",
        )
        player_count = _require_integer(
            position_object.get("count"), f"rankedEntry[{index}].position.count"
        )
        if position < 0:
            raise FullJsonError(f"rankedEntry[{index}].position.position is negative")
        if player_count <= position:
            raise FullJsonError(
                f"rankedEntry[{index}].position.count must be greater than position"
            )
        if position in positions:
            raise FullJsonError(f"duplicate ranked position: {position}")

        parsed.append(
            _RankedEntry(
                player_id,
                position,
                player_count,
                _require_finite_number(entry.get("score"), f"rankedEntry[{index}].score"),
                _require_finite_number(
                    entry.get("rankedScore"), f"rankedEntry[{index}].rankedScore"
                ),
            )
        )
        player_ids.add(player_id)
        positions.add(position)
        reported_counts.add(player_count)

    if len(reported_counts) != 1:
        raise FullJsonError("ranked entries report inconsistent player counts")
    common_count = next(iter(reported_counts))
    if common_count != len(entries):
        raise FullJsonError("reported player count does not equal rankedEntry length")
    if positions != set(range(common_count)):
        raise FullJsonError("ranked positions are not the complete zero-based population")

    parsed.sort(key=lambda item: item.position)
    for previous, current in zip(parsed, parsed[1:]):
        if previous.ranked_score < current.ranked_score:
            raise FullJsonError(
                "ascending position disagrees with descending rankedScore"
            )
    return parsed


def _parse_resolved_players(
    values: list[Any], *, accept_custom_data: bool
) -> dict[str, _ResolvedPlayer]:
    result: dict[str, _ResolvedPlayer] = {}
    for index, value in enumerate(values):
        record = _require_object(value, f"resolvedPlayers.objectArray[{index}]")
        player_id = record.get("playerId")
        if not isinstance(player_id, str) or not player_id:
            raise FullJsonError(
                f"resolvedPlayers.objectArray[{index}].playerId must be a nonempty string"
            )
        if player_id in result:
            raise FullJsonError(f"duplicate resolved playerId: {player_id}")

        sequence = record.get("sequence")
        if sequence is None:
            normalized_sequence = None
        elif _is_integer(sequence):
            if sequence == 0:
                normalized_sequence = None
            elif sequence > 0:
                normalized_sequence = sequence
            else:
                raise FullJsonError(
                    f"resolved player {player_id} sequence must be null, zero, "
                    "or a positive integer"
                )
        else:
            raise FullJsonError(
                f"resolved player {player_id} sequence must be null, zero, or a positive integer"
            )

        audit = record.get("audit")
        if audit is None:
            audit_created = audit_updated = None
        else:
            audit_object = _require_object(audit, f"resolved player {player_id} audit")
            audit_created = _optional_timestamp(
                audit_object.get("created"), f"resolved player {player_id} audit.created"
            )
            audit_updated = _optional_timestamp(
                audit_object.get("updated"), f"resolved player {player_id} audit.updated"
            )

        avatar_id = lte_rank = None
        if accept_custom_data:
            custom_data = record.get("customData")
            if custom_data is not None:
                custom_object = _require_object(
                    custom_data, f"resolved player {player_id} customData"
                )
                avatar_value = custom_object.get("avatarId")
                if avatar_value is not None and not isinstance(avatar_value, str):
                    raise FullJsonError(
                        f"resolved player {player_id} customData.avatarId must be null or a string"
                    )
                rank_value = custom_object.get("lteRank")
                if rank_value is not None and not _is_integer(rank_value):
                    raise FullJsonError(
                        f"resolved player {player_id} customData.lteRank must be null or an integer"
                    )
                avatar_id = avatar_value
                lte_rank = rank_value

        result[player_id] = _ResolvedPlayer(
            normalized_sequence,
            audit_created,
            audit_updated,
            avatar_id,
            lte_rank,
        )
    return result


def _require_object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FullJsonError(f"{name} must be an object")
    return value


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_integer(value: Any, name: str) -> int:
    if not _is_integer(value):
        raise FullJsonError(f"{name} must be an integer")
    return value


def _require_finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FullJsonError(f"{name} must be a number")
    try:
        parsed = float(value)
    except OverflowError as exc:
        raise FullJsonError(f"{name} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise FullJsonError(f"{name} must be a finite number")
    return parsed


def _optional_timestamp(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise FullJsonError(f"{name} must be null or an aware timestamp")
    try:
        return format_timestamp(parse_timestamp(value))
    except ValueError as exc:
        raise FullJsonError(f"{name} must be null or an aware timestamp: {exc}") from exc
