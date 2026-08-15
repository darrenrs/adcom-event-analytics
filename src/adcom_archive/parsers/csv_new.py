"""Row conversion for the historical new-schema leaderboard CSV."""

from __future__ import annotations

from adcom_archive.parsers.csv_common import (
    NEW_HEADER,
    CanonicalCsvPlayer,
    CsvIngestError,
    canonical_scores,
    field_map,
    optional_new_timestamp,
    optional_sequence,
    required_integral,
    required_player_id,
)
from adcom_archive.segments import parse_segment


def parse_new_row(
    row: list[str],
    *,
    line_number: int,
    lte_name: str,
    observed_at: str,
) -> CanonicalCsvPlayer:
    values = field_map(NEW_HEADER, row)
    player_id = required_player_id(
        values["playerId"], field="playerId", line_number=line_number
    )
    source_position = required_integral(
        values["rank"], field="rank", line_number=line_number
    )
    if source_position <= 0:
        raise CsvIngestError(
            f"CSV record {line_number} field rank: must be a positive one-based rank"
        )
    player_count = required_integral(
        values["playerCount"], field="playerCount", line_number=line_number
    )
    if player_count <= 0:
        raise CsvIngestError(
            f"CSV record {line_number} field playerCount: must be positive"
        )
    score, ranked_score, ranked_score_exact = canonical_scores(
        values["trophies"],
        values["tiebreaker"],
        trophies_field="trophies",
        tiebreaker_field="tiebreaker",
        line_number=line_number,
    )

    parts = parse_segment(values["divisionId"], lte_name)
    source_segment_rank_text = values["divisionRank"]
    segment_position: int | None = None
    if parts.segment_id is None:
        if source_segment_rank_text != "":
            source_segment_rank = required_integral(
                source_segment_rank_text,
                field="divisionRank",
                line_number=line_number,
            )
            if source_segment_rank != 0:
                raise CsvIngestError(
                    f"CSV record {line_number}: no-division ID requires an empty "
                    "or zero divisionRank"
                )
    else:
        source_segment_rank = required_integral(
            source_segment_rank_text,
            field="divisionRank",
            line_number=line_number,
        )
        if source_segment_rank <= 0:
            raise CsvIngestError(
                f"CSV record {line_number}: a real division requires a positive "
                "divisionRank"
            )
        segment_position = source_segment_rank - 1

    return CanonicalCsvPlayer(
        player_id=player_id,
        position=source_position - 1,
        player_count=player_count,
        score=score,
        ranked_score=ranked_score,
        ranked_score_exact=ranked_score_exact,
        playermeta_sequence=optional_sequence(
            values["playerSequence"],
            field="playerSequence",
            line_number=line_number,
        ),
        playermeta_audit_created=optional_new_timestamp(
            values["auditCreated"],
            field="auditCreated",
            line_number=line_number,
        ),
        playermeta_audit_updated=optional_new_timestamp(
            values["auditUpdated"],
            field="auditUpdated",
            line_number=line_number,
        ),
        player_observed_at=observed_at,
        lte_registration_created=optional_new_timestamp(
            values["dateJoined"],
            field="dateJoined",
            line_number=line_number,
        ),
        lte_registration_updated=optional_new_timestamp(
            values["dateUpdated"],
            field="dateUpdated",
            line_number=line_number,
        ),
        segment_id=parts.segment_id,
        segment_category=parts.category,
        segment_number=parts.number,
        segment_position_reported=segment_position,
        lte_registration_processed=1,
        lte_registration_observed_at=observed_at,
    )
