CREATE TEMP TABLE lte_player_count_backfill (
    lteKey INTEGER PRIMARY KEY,
    playerCount INTEGER NOT NULL
) STRICT;

INSERT INTO lte_player_count_backfill (lteKey, playerCount)
SELECT
    lteKey,
    MAX(COALESCE(playerCount, position + 1))
FROM lte_player
GROUP BY lteKey;

CREATE TABLE lte_player_replacement (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,

    position INTEGER NOT NULL CHECK (position >= 0),
    playerCount INTEGER NOT NULL CHECK (playerCount > position),
    score REAL NOT NULL,
    rankedScore REAL NOT NULL,

    playermetaSequence INTEGER
        CHECK (playermetaSequence IS NULL OR playermetaSequence > 0),
    playermetaAuditCreated TEXT,
    playermetaAuditUpdated TEXT,
    playerObservedAt TEXT NOT NULL,

    playermetaCustomDataAvatarId TEXT,
    playermetaCustomDataLteRank INTEGER,
    customDataAccepted INTEGER
        CHECK (customDataAccepted IS NULL OR customDataAccepted IN (0, 1)),

    lteRegistrationCreated TEXT,
    lteRegistrationUpdated TEXT,
    segmentId TEXT,
    segmentCategory TEXT,
    segmentNumber INTEGER CHECK (segmentNumber IS NULL OR segmentNumber >= 0),

    segmentPositionReported INTEGER
        CHECK (segmentPositionReported IS NULL OR segmentPositionReported >= 0),

    lteRegistrationProcessed INTEGER NOT NULL DEFAULT 0
        CHECK (lteRegistrationProcessed IN (0, 1)),
    lteRegistrationObservedAt TEXT,

    PRIMARY KEY (lteKey, playerId),
    UNIQUE (lteKey, position),

    FOREIGN KEY (lteKey)
        REFERENCES lte(lteKey)
        ON DELETE CASCADE,

    CHECK (
        (
            lteRegistrationProcessed = 0
            AND lteRegistrationObservedAt IS NULL
        )
        OR
        (
            lteRegistrationProcessed = 1
            AND lteRegistrationObservedAt IS NOT NULL
        )
    ),

    CHECK (
        customDataAccepted = 1
        OR (
            coalesce(customDataAccepted, 0) = 0
            AND playermetaCustomDataAvatarId IS NULL
            AND playermetaCustomDataLteRank IS NULL
        )
    )
) STRICT, WITHOUT ROWID;

INSERT INTO lte_player_replacement (
    lteKey,
    playerId,
    position,
    playerCount,
    score,
    rankedScore,
    playermetaSequence,
    playermetaAuditCreated,
    playermetaAuditUpdated,
    playerObservedAt,
    playermetaCustomDataAvatarId,
    playermetaCustomDataLteRank,
    customDataAccepted,
    lteRegistrationCreated,
    lteRegistrationUpdated,
    segmentId,
    segmentCategory,
    segmentNumber,
    segmentPositionReported,
    lteRegistrationProcessed,
    lteRegistrationObservedAt
)
SELECT
    player.lteKey,
    player.playerId,
    player.position,
    counts.playerCount,
    player.score,
    player.rankedScore,
    player.playermetaSequence,
    player.playermetaAuditCreated,
    player.playermetaAuditUpdated,
    player.playerObservedAt,
    player.playermetaCustomDataAvatarId,
    player.playermetaCustomDataLteRank,
    player.customDataAccepted,
    player.lteRegistrationCreated,
    player.lteRegistrationUpdated,
    player.segmentId,
    player.segmentCategory,
    player.segmentNumber,
    player.segmentPositionReported,
    player.lteRegistrationProcessed,
    player.lteRegistrationObservedAt
FROM lte_player AS player
JOIN lte_player_count_backfill AS counts
  ON counts.lteKey = player.lteKey
ORDER BY player.lteKey, player.playerId;

DROP TABLE lte_player;

ALTER TABLE lte_player_replacement RENAME TO lte_player;

DROP TABLE lte_player_count_backfill;

CREATE INDEX lte_player_player_observation_idx
    ON lte_player (playerId, playerObservedAt);

CREATE INDEX lte_player_segment_idx
    ON lte_player (lteKey, segmentId, position);

CREATE TRIGGER lte_player_unused_before_insert
BEFORE INSERT ON lte_player
WHEN EXISTS (
    SELECT 1
    FROM lte
    WHERE lte.lteKey = NEW.lteKey
      AND lte.ingestMethod = 'unused'
)
BEGIN
    SELECT RAISE(ABORT, 'unused LTE cannot have player rows');
END;

CREATE TRIGGER lte_player_unused_before_lte_update
BEFORE UPDATE OF lteKey ON lte_player
WHEN EXISTS (
    SELECT 1
    FROM lte
    WHERE lte.lteKey = NEW.lteKey
      AND lte.ingestMethod = 'unused'
)
BEGIN
    SELECT RAISE(ABORT, 'unused LTE cannot have player rows');
END;
