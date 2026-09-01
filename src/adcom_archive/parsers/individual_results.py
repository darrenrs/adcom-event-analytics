"""Strict parsing for one player's archived leaderboard result."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from adcom_archive.segments import SegmentParts, parse_segment
from adcom_archive.timestamps import format_timestamp, parse_timestamp


class IndividualResultError(ValueError):
    """An individual-results response does not have the accepted shape."""


@dataclass(frozen=True)
class IndividualResult:
    root: str
    player_id: str
    position: int
    player_count: int
    score: float
    ranked_score: float
    segment: SegmentParts
    segment_position_reported: int | None
    playermeta_sequence: int | None
    playermeta_audit_created: str | None
    playermeta_audit_updated: str | None
    player_observed_at: str


@dataclass(frozen=True)
class _ArchivedEntry:
    root: str
    player_id: str
    position: int
    player_count: int
    score: float
    ranked_score: float
    segment_id: str | None
    segment_position_reported: int | None


@dataclass(frozen=True)
class _ResolvedPlayer:
    sequence: int | None
    audit_created: str | None
    audit_updated: str | None


def parse_individual_result(
    payload: object,
    *,
    lte_guid: str,
    lte_name: str,
    player_id: str,
    observed_at: str,
) -> IndividualResult:
    """Parse a successful individual-results response into canonical fields."""

    root = _object(payload, "response")
    if root.get("project") != "adcom":
        raise IndividualResultError("response project is not adcom")
    if "data" not in root or root["data"] is not None:
        raise IndividualResultError("response data is not null")
    if root.get("status") != "ok":
        raise IndividualResultError("response status is not ok")
    if "error" not in root or root["error"] is not None:
        raise IndividualResultError("response error is not null")

    result_map = _object(root.get("resultMap"), "resultMap")
    results = _object(result_map.get("results"), "resultMap.results")
    root_results = _object(
        results.get("rootResults"), "resultMap.results.rootResults"
    )
    offset_results = _object(
        root_results.get("offsetResults"),
        "resultMap.results.rootResults.offsetResults",
    )
    archived = _parse_archived_entry(
        offset_results.get("archivedEntry"),
        name="resultMap.results.rootResults.offsetResults.archivedEntry",
        lte_guid=lte_guid,
        player_id=player_id,
    )

    segment_results = result_map.get("segmentResults")
    if segment_results is not None:
        segment_object = _object(segment_results, "resultMap.segmentResults")
        segment_offset = segment_object.get("offsetResults")
        if segment_offset is not None:
            segment_offset_object = _object(
                segment_offset, "resultMap.segmentResults.offsetResults"
            )
            repeated_value = segment_offset_object.get("archivedEntry")
            if repeated_value is not None:
                repeated = _parse_archived_entry(
                    repeated_value,
                    name=(
                        "resultMap.segmentResults.offsetResults.archivedEntry"
                    ),
                    lte_guid=lte_guid,
                    player_id=player_id,
                )
                if repeated != archived:
                    raise IndividualResultError(
                        "root and segment archived entries disagree"
                    )

    resolved = _parse_resolved_player(result_map.get("resolvedPlayers"), player_id)
    return IndividualResult(
        root=archived.root,
        player_id=archived.player_id,
        position=archived.position,
        player_count=archived.player_count,
        score=archived.score,
        ranked_score=archived.ranked_score,
        segment=parse_segment(archived.segment_id, lte_name),
        segment_position_reported=archived.segment_position_reported,
        playermeta_sequence=resolved.sequence if resolved else None,
        playermeta_audit_created=resolved.audit_created if resolved else None,
        playermeta_audit_updated=resolved.audit_updated if resolved else None,
        player_observed_at=observed_at,
    )


def is_not_found_response(payload: object) -> bool:
    """Return whether a 404 body is the exact accepted semantic negative."""

    if not isinstance(payload, dict):
        return False
    return (
        payload.get("project") == "adcom"
        and "data" in payload
        and payload["data"] is None
        and payload.get("status") == "error"
        and payload.get("error") == "Cannot find specified user"
        and "resultMap" in payload
        and payload["resultMap"] is None
    )


def _parse_archived_entry(
    value: object,
    *,
    name: str,
    lte_guid: str,
    player_id: str,
) -> _ArchivedEntry:
    entry = _object(value, name)
    if entry.get("playerId") != player_id:
        raise IndividualResultError(f"{name}.playerId does not match request")
    if entry.get("leaderboardGuid") != lte_guid:
        raise IndividualResultError(
            f"{name}.leaderboardGuid does not match request"
        )
    if entry.get("project") != "adcom":
        raise IndividualResultError(f"{name}.project is not adcom")
    root = entry.get("root")
    if root not in ("global", "sandbox"):
        raise IndividualResultError(
            f"{name}.root must be global or sandbox"
        )

    root_position = _object(entry.get("rootPosition"), f"{name}.rootPosition")
    position, player_count = _position(root_position, f"{name}.rootPosition")

    segment_id = entry.get("segmentId")
    if segment_id is not None and not isinstance(segment_id, str):
        raise IndividualResultError(f"{name}.segmentId must be a string or null")

    segment_position_value = entry.get("segmentPosition")
    if segment_position_value is None:
        segment_position = None
    else:
        segment_position, _ = _position(
            _object(segment_position_value, f"{name}.segmentPosition"),
            f"{name}.segmentPosition",
        )

    return _ArchivedEntry(
        root,
        player_id,
        position,
        player_count,
        _finite_number(entry.get("score"), f"{name}.score"),
        _finite_number(entry.get("rankedScore"), f"{name}.rankedScore"),
        segment_id,
        segment_position,
    )


def _parse_resolved_player(
    value: object,
    player_id: str,
) -> _ResolvedPlayer | None:
    if value is None:
        return None
    container = _object(value, "resultMap.resolvedPlayers")
    values = container.get("objectArray")
    if not isinstance(values, list):
        raise IndividualResultError(
            "resultMap.resolvedPlayers.objectArray must be an array"
        )

    for field in ("available", "offset", "count"):
        if field in container and not _is_integer(container[field]):
            raise IndividualResultError(
                f"resultMap.resolvedPlayers.{field} must be an integer"
            )
    available = container.get("available", len(values))
    offset = container.get("offset", 0)
    count = container.get("count", len(values))
    if available < 0 or offset < 0 or count < 0:
        raise IndividualResultError("resolved-player counts must be nonnegative")
    if count != len(values):
        raise IndividualResultError(
            "resultMap.resolvedPlayers.count does not match objectArray"
        )
    if offset + count > available:
        raise IndividualResultError("resolved-player range exceeds available")
    if not values:
        return None
    if len(values) != 1:
        raise IndividualResultError(
            "resultMap.resolvedPlayers.objectArray must contain at most one player"
        )

    record = _object(values[0], "resultMap.resolvedPlayers.objectArray[0]")
    if record.get("playerId") != player_id:
        raise IndividualResultError("resolved playerId does not match request")
    if record.get("project") not in (None, "adcom"):
        raise IndividualResultError("resolved player project is not adcom")

    sequence_value = record.get("sequence")
    if sequence_value is None:
        sequence = None
    elif _is_integer(sequence_value):
        if sequence_value == 0:
            sequence = None
        elif sequence_value > 0:
            sequence = sequence_value
        else:
            raise IndividualResultError(
                "resolved player sequence must be null, zero, or a positive integer"
            )
    else:
        raise IndividualResultError(
            "resolved player sequence must be null, zero, or a positive integer"
        )

    audit = record.get("audit")
    if audit is None:
        created = updated = None
    else:
        audit_object = _object(audit, "resolved player audit")
        created = _optional_timestamp(audit_object.get("created"), "audit.created")
        updated = _optional_timestamp(audit_object.get("updated"), "audit.updated")
    return _ResolvedPlayer(sequence, created, updated)


def _position(value: dict[str, Any], name: str) -> tuple[int, int]:
    position = value.get("position")
    count = value.get("count")
    if not _is_integer(position) or position < 0:
        raise IndividualResultError(f"{name}.position must be nonnegative")
    if not _is_integer(count) or count <= position:
        raise IndividualResultError(f"{name}.count must be greater than position")
    return position, count


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise IndividualResultError(f"{name} must be an object")
    return value


def _is_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise IndividualResultError(f"{name} must be a number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise IndividualResultError(f"{name} must be finite") from exc
    if not math.isfinite(result):
        raise IndividualResultError(f"{name} must be finite")
    return result


def _optional_timestamp(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IndividualResultError(f"resolved player {name} must be a timestamp")
    try:
        return format_timestamp(parse_timestamp(value))
    except ValueError as exc:
        raise IndividualResultError(
            f"resolved player {name} must be an aware timestamp: {exc}"
        ) from exc
