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
            ingestFilePath IS NULL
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
        OR ingestMethod = 'missingArchived'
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

CREATE TABLE missing_archived_player (
    playerId TEXT PRIMARY KEY,

    selectionMethod TEXT NOT NULL
        CHECK (selectionMethod IN ('topCentile', 'manual')),

    topCentile REAL
        CHECK (
            topCentile IS NULL
            OR (topCentile > 0.0 AND topCentile <= 1.0)
        ),

    reason TEXT
        CHECK (
            reason IS NULL
            OR (length(reason) > 0 AND reason = trim(reason))
        ),

    addedAt TEXT NOT NULL,

    CHECK (
        (
            selectionMethod = 'topCentile'
            AND topCentile IS NOT NULL
        )
        OR
        (
            selectionMethod = 'manual'
            AND topCentile IS NULL
        )
    ),

    CHECK (
        selectionMethod = 'manual'
        OR reason IS NULL
    )
) STRICT, WITHOUT ROWID;

CREATE TABLE missing_archived_probe (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,

    status TEXT NOT NULL
        CHECK (
            status IN (
                'pending',
                'inProgress',
                'notFound',
                'found',
                'error'
            )
        ),

    attemptCount INTEGER NOT NULL DEFAULT 0
        CHECK (attemptCount >= 0),
    lastHttpStatus INTEGER
        CHECK (
            lastHttpStatus IS NULL
            OR lastHttpStatus BETWEEN 100 AND 599
        ),
    lastAttemptStartedAt TEXT,
    resultsObservedAt TEXT,
    processedAt TEXT,
    lastError TEXT,

    PRIMARY KEY (lteKey, playerId),

    FOREIGN KEY (playerId)
        REFERENCES missing_archived_player(playerId)
        ON DELETE CASCADE,

    FOREIGN KEY (lteKey)
        REFERENCES lte(lteKey)
        ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE INDEX missing_archived_probe_status_idx
    ON missing_archived_probe (status, lteKey, playerId);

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
