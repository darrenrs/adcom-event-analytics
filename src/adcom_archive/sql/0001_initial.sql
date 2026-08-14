CREATE TABLE lte (
    lteKey INTEGER PRIMARY KEY,
    lteGuid TEXT NOT NULL UNIQUE,
    lteName TEXT NOT NULL,
    lteDateFrom TEXT NOT NULL,
    lteDateTo TEXT NOT NULL,

    ingestMethod TEXT
        CHECK (
            ingestMethod IN (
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
            ingestEnrichmentStatus IN ('inProgress', 'error', 'complete')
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
            ingestEnrichmentStatus = 'inProgress'
            AND ingestEnrichmentDateStart IS NOT NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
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
            AND ingestEnrichmentLastError IS NULL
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

CREATE TABLE lte_player (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,

    position INTEGER NOT NULL CHECK (position >= 0),
    playerCount INTEGER CHECK (playerCount IS NULL OR playerCount > position),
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

CREATE INDEX lte_player_player_observation_idx
    ON lte_player (playerId, playerObservedAt);

CREATE INDEX lte_player_segment_idx
    ON lte_player (lteKey, segmentId, position);
