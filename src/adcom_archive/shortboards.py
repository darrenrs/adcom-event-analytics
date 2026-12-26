"""Each player's place within their shortboard, saved on their result."""

from __future__ import annotations

import sqlite3


# missingArchived has only some of each shortboard's players, and csvOldSchema can
# omit players, so places counted from their results would be wrong.
# csvNewSchema files already include the shortboards; every other method learns them
# during enrichment.
_ELIGIBLE = """
    lte.ingestProcessStatus = 'complete'
    AND lte.ingestMethod NOT IN ('csvOldSchema', 'missingArchived')
    AND (
        lte.ingestEnrichmentStatus = 'complete'
        OR lte.ingestMethod = 'csvNewSchema'
    )
"""


def events_without_shortboard_places(connection: sqlite3.Connection) -> list[int]:
    """Events whose shortboards are known but whose places are not saved yet."""

    return [
        row[0]
        for row in connection.execute(
            f"""
            SELECT lteKey FROM lte
            WHERE {_ELIGIBLE}
              AND EXISTS (
                  SELECT 1 FROM lte_player
                  WHERE lte_player.lteKey = lte.lteKey
                    AND segmentId IS NOT NULL AND segmentPosition IS NULL
              )
            ORDER BY lteKey
            """
        )
    ]


def save_shortboard_places(connection: sqlite3.Connection, lte_key: int) -> int:
    """Count and save the places of one event. Returns the number of results changed."""

    row = connection.execute(
        f"SELECT ({_ELIGIBLE}) FROM lte WHERE lteKey = ?", (lte_key,)
    ).fetchone()
    if row is None:
        raise ValueError(f"event does not exist: {lte_key}")
    if not row[0]:
        raise ValueError(f"event {lte_key} does not have every shortboard")

    places = connection.execute(
        """
        SELECT position, size, playerId
        FROM (
            SELECT
                playerId,
                row_number() OVER (
                    PARTITION BY segmentId ORDER BY lte_player.position
                ) - 1 AS position,
                count(*) OVER (PARTITION BY segmentId) AS size,
                segmentPosition,
                segmentPlayerCount
            FROM lte_player
            WHERE lteKey = ? AND segmentId IS NOT NULL
        )
        WHERE segmentPosition IS NOT position OR segmentPlayerCount IS NOT size
        ORDER BY playerId
        """,
        (lte_key,),
    ).fetchall()
    with connection:
        connection.executemany(
            f"""
            UPDATE lte_player SET segmentPosition = ?, segmentPlayerCount = ?
            WHERE lteKey = {int(lte_key)} AND playerId = ?
            """,
            (tuple(place) for place in places),
        )
    return len(places)
