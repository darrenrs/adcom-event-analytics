DROP TRIGGER lte_unused_no_players_before_update;
DROP TRIGGER lte_player_unused_before_insert;
DROP TRIGGER lte_player_unused_before_lte_update;

CREATE TABLE lte_replacement (
    lteKey INTEGER PRIMARY KEY,
    lteGuid TEXT NOT NULL UNIQUE,
    lteName TEXT NOT NULL,
    lteDateFrom TEXT NOT NULL,
    lteDateTo TEXT NOT NULL,

    ingestMethod TEXT
        CHECK (
            ingestMethod IN (
                'unused',
                'csvOldSchema',
                'csvNewSchema',
                'missingArchived',
                'apiJsonIngest',
                'apiJsonIngestDelayed',
                'apiLive',
                'apiLiveDelayed'
            )
        ),

    ingestFilePath TEXT,
    ingestFileSha256 TEXT,

    ingestProcessStatus TEXT
        CHECK (
            ingestProcessStatus IS NULL OR
            ingestProcessStatus IN ('inProgress', 'error', 'complete')
        ),
    ingestProcessDateStart TEXT,
    ingestProcessDateFinish TEXT,
    ingestProcessLastError TEXT,

    ingestEnrichmentStatus TEXT
        CHECK (
            ingestEnrichmentStatus IS NULL OR
            ingestEnrichmentStatus IN (
                'queued', 'inProgress', 'error', 'complete'
            )
        ),
    ingestEnrichmentDateStart TEXT,
    ingestEnrichmentDateFinish TEXT,
    ingestEnrichmentLastError TEXT,

    CHECK (lteDateFrom < lteDateTo),

    CHECK (
        (ingestFilePath IS NULL AND ingestFileSha256 IS NULL)
        OR
        (ingestFilePath IS NOT NULL AND ingestFileSha256 IS NOT NULL)
    ),

    CHECK (
        ingestFileSha256 IS NULL OR (
            length(ingestFileSha256) = 64
            AND ingestFileSha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),

    CHECK (
        (
            ingestProcessStatus IS NULL
            AND ingestProcessDateStart IS NULL
            AND ingestProcessDateFinish IS NULL
            AND ingestProcessLastError IS NULL
        )
        OR
        (
            ingestProcessStatus = 'inProgress'
            AND ingestProcessDateStart IS NOT NULL
            AND ingestProcessDateFinish IS NULL
            AND ingestProcessLastError IS NULL
        )
        OR
        (
            ingestProcessStatus = 'error'
            AND ingestProcessDateStart IS NOT NULL
            AND ingestProcessDateFinish IS NOT NULL
            AND ingestProcessLastError IS NOT NULL
        )
        OR
        (
            ingestProcessStatus = 'complete'
            AND ingestProcessDateStart IS NOT NULL
            AND ingestProcessDateFinish IS NOT NULL
            AND ingestProcessLastError IS NULL
        )
    ),

    CHECK (
        (
            ingestEnrichmentStatus IS NULL
            AND ingestEnrichmentDateStart IS NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
        )
        OR
        (
            ingestEnrichmentStatus = 'queued'
            AND ingestEnrichmentDateStart IS NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
        )
        OR
        (
            ingestEnrichmentStatus = 'inProgress'
            AND ingestEnrichmentDateStart IS NOT NULL
            AND ingestEnrichmentDateFinish IS NULL
        )
        OR
        (
            ingestEnrichmentStatus = 'error'
            AND ingestEnrichmentDateStart IS NOT NULL
            AND ingestEnrichmentDateFinish IS NOT NULL
            AND ingestEnrichmentLastError IS NOT NULL
        )
        OR
        (
            ingestEnrichmentStatus = 'complete'
            AND ingestEnrichmentDateStart IS NOT NULL
            AND ingestEnrichmentDateFinish IS NOT NULL
        )
    ),

    CHECK (
        ingestMethod != 'missingArchived'
        OR (
            ingestProcessStatus IS NULL
            AND ingestProcessDateStart IS NULL
            AND ingestProcessDateFinish IS NULL
            AND ingestProcessLastError IS NULL
            AND ingestFilePath IS NULL
            AND ingestFileSha256 IS NULL
        )
    ),

    CHECK (
        ingestMethod != 'unused'
        OR (
            ingestFilePath IS NULL
            AND ingestFileSha256 IS NULL
            AND ingestProcessStatus IS NULL
            AND ingestProcessDateStart IS NULL
            AND ingestProcessDateFinish IS NULL
            AND ingestProcessLastError IS NULL
            AND ingestEnrichmentStatus IS NULL
            AND ingestEnrichmentDateStart IS NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
        )
    ),

    CHECK (
        ingestMethod != 'csvNewSchema'
        OR (
            ingestEnrichmentStatus IS NULL
            AND ingestEnrichmentDateStart IS NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
        )
    ),

    CHECK (
        ingestProcessStatus != 'complete'
        OR (
            ingestFilePath IS NOT NULL
            AND ingestFileSha256 IS NOT NULL
        )
    )
) STRICT;

INSERT INTO lte_replacement (
    lteKey, lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
    ingestFilePath, ingestFileSha256, ingestProcessStatus,
    ingestProcessDateStart, ingestProcessDateFinish, ingestProcessLastError,
    ingestEnrichmentStatus, ingestEnrichmentDateStart,
    ingestEnrichmentDateFinish, ingestEnrichmentLastError
)
SELECT
    lteKey, lteGuid, lteName, lteDateFrom, lteDateTo, ingestMethod,
    ingestFilePath, ingestFileSha256, ingestProcessStatus,
    ingestProcessDateStart, ingestProcessDateFinish, ingestProcessLastError,
    ingestEnrichmentStatus, ingestEnrichmentDateStart,
    ingestEnrichmentDateFinish, ingestEnrichmentLastError
FROM lte;

DROP TABLE lte;
ALTER TABLE lte_replacement RENAME TO lte;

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

    lteRegistrationStatus INTEGER NOT NULL DEFAULT 0
        CHECK (lteRegistrationStatus IN (0, 1, 2)),
    lteRegistrationObservedAt TEXT,

    PRIMARY KEY (lteKey, playerId),
    UNIQUE (lteKey, position),

    FOREIGN KEY (lteKey)
        REFERENCES lte(lteKey)
        ON DELETE CASCADE,

    CHECK (
        (
            lteRegistrationStatus = 0
            AND lteRegistrationObservedAt IS NULL
        )
        OR
        (
            lteRegistrationStatus IN (1, 2)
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
    lteKey, playerId, position, playerCount, score, rankedScore,
    playermetaSequence, playermetaAuditCreated, playermetaAuditUpdated,
    playerObservedAt, playermetaCustomDataAvatarId,
    playermetaCustomDataLteRank, customDataAccepted,
    lteRegistrationCreated, lteRegistrationUpdated, segmentId,
    segmentCategory, segmentNumber, segmentPositionReported,
    lteRegistrationStatus, lteRegistrationObservedAt
)
SELECT
    lteKey, playerId, position, playerCount, score, rankedScore,
    playermetaSequence, playermetaAuditCreated, playermetaAuditUpdated,
    playerObservedAt, playermetaCustomDataAvatarId,
    playermetaCustomDataLteRank, customDataAccepted,
    lteRegistrationCreated, lteRegistrationUpdated, segmentId,
    segmentCategory, segmentNumber, segmentPositionReported,
    lteRegistrationProcessed, lteRegistrationObservedAt
FROM lte_player
ORDER BY lteKey, playerId;

DROP TABLE lte_player;
ALTER TABLE lte_player_replacement RENAME TO lte_player;

CREATE TABLE lte_registration_conflict (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,
    conflictType TEXT NOT NULL
        CHECK (
            conflictType IN (
                'registration404',
                'registrationNull',
                'registrationTimestampMissing',
                'scoreMismatch',
                'segmentMismatch'
            )
        ),
    expectedValue TEXT,
    observedValue TEXT,
    observedAt TEXT NOT NULL,
    httpStatus INTEGER NOT NULL CHECK (httpStatus BETWEEN 100 AND 599),

    PRIMARY KEY (lteKey, playerId, conflictType),

    FOREIGN KEY (lteKey, playerId)
        REFERENCES lte_player(lteKey, playerId)
        ON DELETE CASCADE,

    CHECK (
        conflictType IN (
            'scoreMismatch',
            'segmentMismatch'
        )
        OR (
            expectedValue IS NULL
            AND observedValue IS NULL
        )
    )
) STRICT, WITHOUT ROWID;

CREATE TRIGGER lte_unused_no_players_before_update
BEFORE UPDATE OF ingestMethod ON lte
WHEN NEW.ingestMethod = 'unused'
AND EXISTS (
    SELECT 1
    FROM lte_player
    WHERE lte_player.lteKey = NEW.lteKey
)
BEGIN
    SELECT RAISE(ABORT, 'unused LTE cannot have player rows');
END;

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
