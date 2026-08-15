"""Row conversion for the historical old-schema leaderboard CSV."""

from __future__ import annotations

from adcom_archive.parsers.csv_common import (
    OLD_HEADER,
    CanonicalCsvPlayer,
    CsvIngestError,
    canonical_scores,
    field_map,
    optional_aware_timestamp,
    optional_sequence,
    required_integral,
    required_player_id,
)
from adcom_archive.segments import parse_segment


def parse_old_row(
    row: list[str],
    *,
    line_number: int,
    lte_name: str,
    observed_at: str,
) -> CanonicalCsvPlayer:
    values = field_map(OLD_HEADER, row)
    player_id = required_player_id(
        values["demographics.playFabId"],
        field="demographics.playFabId",
        line_number=line_number,
    )
    source_position = required_integral(
        values["leaderboard_global.position"],
        field="leaderboard_global.position",
        line_number=line_number,
    )
    if source_position <= 0:
        raise CsvIngestError(
            f"CSV record {line_number} field leaderboard_global.position: "
            "must be a positive one-based rank"
        )
    score, ranked_score, ranked_score_exact = canonical_scores(
        values["leaderboard_global.trophies"],
        values["leaderboard_global.tiebreaker"],
        trophies_field="leaderboard_global.trophies",
        tiebreaker_field="leaderboard_global.tiebreaker",
        line_number=line_number,
    )
    parts = parse_segment(values["leaderboard_segment.segmentId"], lte_name)
    segment_position: int | None = None
    if parts.segment_id is not None:
        source_segment_position = required_integral(
            values["leaderboard_segment.position"],
            field="leaderboard_segment.position",
            line_number=line_number,
        )
        if source_segment_position <= 0:
            raise CsvIngestError(
                f"CSV record {line_number} field leaderboard_segment.position: "
                "must be a positive one-based rank for a real segment"
            )
        segment_position = source_segment_position - 1

    return CanonicalCsvPlayer(
        player_id=player_id,
        position=source_position - 1,
        player_count=None,
        score=score,
        ranked_score=ranked_score,
        ranked_score_exact=ranked_score_exact,
        playermeta_sequence=optional_sequence(
            values["demographics.ordinal"],
            field="demographics.ordinal",
            line_number=line_number,
        ),
        playermeta_audit_created=optional_aware_timestamp(
            values["demographics.dateCreated"],
            field="demographics.dateCreated",
            line_number=line_number,
        ),
        playermeta_audit_updated=optional_aware_timestamp(
            values["demographics.dateUpdated"],
            field="demographics.dateUpdated",
            line_number=line_number,
        ),
        player_observed_at=observed_at,
        lte_registration_created=None,
        lte_registration_updated=None,
        segment_id=parts.segment_id,
        segment_category=parts.category,
        segment_number=parts.number,
        segment_position_reported=segment_position,
        lte_registration_processed=0,
        lte_registration_observed_at=None,
    )
