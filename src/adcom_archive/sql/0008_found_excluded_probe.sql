DROP INDEX missing_archived_probe_status_idx;

CREATE TABLE missing_archived_probe_replacement (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,

    status TEXT NOT NULL
        CHECK (
            status IN (
                'pending',
                'inProgress',
                'notFound',
                'found',
                'foundExcluded',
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

INSERT INTO missing_archived_probe_replacement (
    lteKey, playerId, status, attemptCount, lastHttpStatus,
    lastAttemptStartedAt, resultsObservedAt, processedAt, lastError
)
SELECT
    lteKey, playerId, status, attemptCount, lastHttpStatus,
    lastAttemptStartedAt, resultsObservedAt, processedAt, lastError
FROM missing_archived_probe;

DROP TABLE missing_archived_probe;
ALTER TABLE missing_archived_probe_replacement RENAME TO missing_archived_probe;

CREATE INDEX missing_archived_probe_status_idx
    ON missing_archived_probe (status, lteKey, playerId);
