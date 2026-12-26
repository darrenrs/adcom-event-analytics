# Provisional SQLite Schema and Ingestion Specification

Status: Implemented through migration 11
Last revised: 2026-12-26

This document is the current source of truth for the leaderboard archive schema and ingestion behavior. It is intentionally versioned with the application because the schema is still expected to change.

## Design principles

1. `lte.ingestMethod` selects one fully documented ingestion scenario. Code must not infer the scenario from which fields happen to be null.
2. Global leaderboard values and per-LTE registration values come from different API records and retain distinct provenance and timestamps.
3. All stored global and segment positions are zero-based.
4. Imported API and CSV values are preserved when useful, but known-inconsistent backend segment positions are never treated as authoritative.
5. Irreplaceable full API responses are persisted to disk before parsing or database insertion.
6. A failed or interrupted job must be resumable without repeating completed per-player registration work.
7. Canonical `lte_player` contains only actual participants; retained negative
   candidate probes live in the canonical Stage 6 checkpoint tables.

## API records

### Full or archived results

```text
/api/leaderboard/v3/project/adcom/leaderboards/{lteGuid}/players/{playerId}/results?offset=0&topCount=9999999&resolvePlayers=true
```

For an unarchived LTE, one request can return:

- the complete global leaderboard;
- global positions, player counts, scores, and ranked scores;
- resolved playermeta for the global players;
- the requested player's segment results.

For an archived LTE, the same request returns only the requested player's archived leaderboard entry plus one resolved playermeta observation. A positive archived entry includes:

- global position and player count;
- score and ranked score;
- segment ID;
- reported segment position and count.

### LTE registration

```text
/api/leaderboard/v3/project/adcom/leaderboards/{lteGuid}/players/{playerId}
```

For a positive registration, this returns:

- segment ID;
- score and ranked score;
- per-LTE `created` timestamp;
- per-LTE `updated` timestamp.

It does not return global position, player count, segment position, or resolved playermeta. `data` may be null.

## Ingestion methods

`ingestMethod` has exactly one of these values:

| Method | Fast process | Enrichment | Custom data accepted |
|---|---|---|---:|
| `unused` | Not applicable | Not applicable | Not applicable |
| `csvOldSchema` | Import old CSV | Registration request for every imported player | No |
| `csvNewSchema` | Import new CSV | Not applicable | No |
| `missingArchived` | Not applicable | Results request for each non-skipped candidate; registration request for positive matches | No |
| `apiJsonIngest` | Import saved JSON explicitly declared on-time by CLI | Registration request for every imported player | Yes |
| `apiJsonIngestDelayed` | Import saved JSON; this is the default JSON-import mode | Registration request for every imported player | No |
| `apiLive` | Capture and import one full API response received before the next LTE starts | Registration request for every captured player | Yes |
| `apiLiveDelayed` | Capture and import one full API response received at or after the next LTE starts | Registration request for every captured player | No |

Important endpoint rules:

- `unused` identifies a scheduled event for which the game never used a leaderboard. It has no artifact, processing state, enrichment state, or player rows.
- `csvNewSchema` makes no per-player API requests.
- `csvOldSchema`, both JSON-import methods, and both live methods do not make individual `/results` requests. The participants and global results are already known. They request only LTE registration data.
- `missingArchived` requests `/results` for each eligible candidate. It requests LTE registration only when `/results` finds a positive archived entry.

### Method selection

Imported JSON defaults to `apiJsonIngestDelayed`. Selecting `apiJsonIngest` requires an explicit command-line option asserting that the file contains an on-time capture.

The command-line form is `--capture-timing on-time`; omitting it defaults to delayed handling. A null `ingestMethod` means the LTE has not yet been classified. Known schedule entries that never used a leaderboard are explicitly classified as `unused`.

For a newly captured response:

```text
response received before next LTE's lteDateFrom -> apiLive
response received at/after next LTE's lteDateFrom -> apiLiveDelayed
```

Classification uses `responseCompletedAt`, not the request-start time or later database-processing completion time. One successfully persisted response completes the live capture; the collector does not take multiple comparison snapshots.

## Timestamp format

All timestamps are UTC RFC 3339 text with `T`, ordinary six-digit Python
microsecond precision, and `Z`:

```text
2026-08-11T16:00:32.575796Z
```

Application code parses timestamps with Python `datetime`, converts them to UTC,
and serializes fixed microseconds. Backend precision beyond Python microseconds
is not specially preserved. Fixed formatting makes lexicographic SQLite
comparison match chronological order.

## Canonical schema

### `lte`

```sql
CREATE TABLE lte (
    -- Compact internal key used by child tables. SQLite assigns this once.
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
            ingestProcessStatus IN (
                'queued', 'inProgress', 'error', 'complete'
            )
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
            ingestProcessStatus = 'queued'
            AND ingestProcessDateStart IS NULL
            AND ingestProcessDateFinish IS NULL
        )
        OR
        (
            ingestProcessStatus = 'inProgress'
            AND ingestProcessDateStart IS NOT NULL
            AND ingestProcessDateFinish IS NULL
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

    -- missingArchived uses probes as its process but never has an artifact.
    CHECK (
        ingestMethod != 'missingArchived'
        OR (
            ingestFilePath IS NULL
            AND ingestFileSha256 IS NULL
        )
    ),

    CHECK (
        ingestProcessStatus != 'queued'
        OR ingestMethod = 'missingArchived'
    ),

    -- unused is a terminal classification with no ingestion work or artifact.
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

    -- csvNewSchema has no enrichment phase.
    CHECK (
        ingestMethod != 'csvNewSchema'
        OR (
            ingestEnrichmentStatus IS NULL
            AND ingestEnrichmentDateStart IS NULL
            AND ingestEnrichmentDateFinish IS NULL
            AND ingestEnrichmentLastError IS NULL
        )
    ),

    -- Every completed process except missingArchived retains its artifact.
    CHECK (
        ingestProcessStatus != 'complete'
        OR ingestMethod = 'missingArchived'
        OR (
            ingestFilePath IS NOT NULL
            AND ingestFileSha256 IS NOT NULL
        )
    )
) STRICT;
```

#### `lte` field meanings

| Field | Meaning |
|---|---|
| `lteKey` | Compact internal LTE key used by related tables; never sourced from the API |
| `lteGuid` | Immutable, authoritative LTE instance GUID and externally meaningful identifier |
| `lteName` | Schedule name used as the segment-ID prefix, such as `crusade` |
| `lteDateFrom` | Scheduled LTE start |
| `lteDateTo` | Scheduled LTE end |
| `ingestMethod` | Exact classification or pipeline assigned to this LTE; null while the LTE remains unclassified |
| `ingestFilePath` | Absolute path of the selected imported or captured artifact |
| `ingestFileSha256` | Lowercase SHA-256 of the exact artifact processed |
| `ingestProcessStatus` | State of the method-specific capture/import or missing-player probe phase |
| `ingestProcessDateStart` | First-ever process start for the LTE; populated only when that LTE actually begins work and never changed across interruption, error resume, or later additive work |
| `ingestProcessDateFinish` | When the current process run ended as `complete` or `error` |
| `ingestProcessLastError` | Most recent terminal process error; preserved as history after retry/success |
| `ingestEnrichmentStatus` | State of the method-specific per-player request phase |
| `ingestEnrichmentDateStart` | First-ever registration request attempt for this LTE; preserved across resume and retry |
| `ingestEnrichmentDateFinish` | Most recent terminal `complete` or `error` time; cleared while work resumes |
| `ingestEnrichmentLastError` | Most recent forced-exit enrichment error; preserved as history after retry/success |

Status rules:

- `NULL`: not started or not applicable.
- `queued`: selected for missing-archive processing or enrichment but no request attempted in that cycle; timestamps remain null.
- `inProgress`: original start populated, finish null; historical enrichment error may remain populated.
- `complete` or `error`: start and finish populated.
- Transient retries inside one run do not reset the phase start.
- A service restart resumes an `inProgress` phase without replacing its original start.
- Explicitly retrying an `error` phase preserves the original start and error text while clearing the finish timestamp. Completion preserves that historical error text.

`ingestFilePath` and `ingestFileSha256` are eventually required for every
completed file/full-board process, including `apiLive` and `apiLiveDelayed`.
They remain null for `unused` and `missingArchived`; the latter instead retains
its complete candidate population in canonical probe rows.

Database triggers prevent assigning `unused` to an LTE that already has player rows and prevent inserting or moving player rows into an unused LTE.

#### LTE key policy

`lteGuid` remains the authoritative identifier used by the schedule API, filenames, logs, command-line arguments, and URLs. `lteKey` exists only to make permanent child-table keys and indexes smaller.

When first discovering an LTE, insert or upsert it by `lteGuid`, then read its assigned `lteKey`. Every later import, retry, enrichment request, and checkpoint row for that LTE must reuse the same key. Never use `INSERT OR REPLACE` on `lte`: replacement can delete the existing row and allocate a different key, cascading into participant data. Use an `ON CONFLICT(lteGuid) DO UPDATE` upsert or an explicit update instead.

There is intentionally no integer player key or separate player identity table. `playerId` remains text in `lte_player`, its primary key, indexes, API work queues, and analytical queries.

### `lte_player`

```sql
CREATE TABLE lte_player (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,

    -- Global leaderboard result
    position INTEGER NOT NULL
        CHECK (position >= 0),
    playerCount INTEGER NOT NULL
        CHECK (playerCount > position),
    score REAL NOT NULL,
    rankedScore REAL NOT NULL,

    -- Game-wide player observation
    playermetaSequence INTEGER
        CHECK (playermetaSequence IS NULL OR playermetaSequence > 0),
    playermetaAuditCreated TEXT,
    playermetaAuditUpdated TEXT,
    playerObservedAt TEXT NOT NULL,

    playermetaCustomDataAvatarId TEXT,
    playermetaCustomDataLteRank INTEGER,
    customDataAccepted INTEGER
        CHECK (
            customDataAccepted IS NULL OR
            customDataAccepted IN (0, 1)
        ),

    -- Per-LTE registration
    lteRegistrationCreated TEXT,
    lteRegistrationUpdated TEXT,
    segmentId TEXT,
    segmentCategory TEXT,
    segmentNumber INTEGER
        CHECK (segmentNumber IS NULL OR segmentNumber >= 0),

    -- Diagnostic backend/CSV observation; never authoritative
    segmentPositionReported INTEGER
        CHECK (
            segmentPositionReported IS NULL OR
            segmentPositionReported >= 0
        ),

    -- Crash-safe registration enrichment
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

    -- Rejected or pending custom data must not leak into canonical fields.
    CHECK (
        customDataAccepted = 1
        OR (
            coalesce(customDataAccepted, 0) = 0
            AND playermetaCustomDataAvatarId IS NULL
            AND playermetaCustomDataLteRank IS NULL
        )
    )
) STRICT, WITHOUT ROWID;
```

Migration `0004` removes the provisional player-observation and segment
indexes before Stage 4 so bulk registration updates do not maintain indexes
that no implemented command consumes. Migration `0006` adds
`lte_player_player_idx` on `(playerId)` after enrichment, supporting
player-first history and identity lookups required by missing-archive
reconstruction. Because `lte_player` is `WITHOUT ROWID`, the secondary index
also carries the `(lteKey, playerId)` primary-key columns needed to locate the
canonical rows. A replacement segment index remains deferred until an accepted
query requires it; the current candidate is a partial
`(lteKey, segmentId, position)` index restricted to non-null segments.

#### `lte_player` field meanings

| Field | Meaning |
|---|---|
| `lteKey`, `playerId` | Composite participant identity; `playerId` remains the authoritative text PlayFab ID |
| `position` | Zero-based global position |
| `playerCount` | Required global population reported by the API/new CSV or individual archived result, or inferred for old CSV from the LTE's maximum observed one-based global rank |
| `score` | Display score/trophies from the authoritative global result |
| `rankedScore` | Full ranked score, including tie-breaking fraction |
| `playermetaSequence` | Game-wide player sequence; sparse placeholder zero normalizes to null |
| `playermetaAuditCreated` | Game-wide metadata/account creation time observed in resolved playermeta |
| `playermetaAuditUpdated` | Game-wide last-update value observed in resolved playermeta |
| `playerObservedAt` | Time this player result was observed, even if resolved playermeta was missing |
| `playermetaCustomDataAvatarId` | Accepted capture-time avatar, otherwise null |
| `playermetaCustomDataLteRank` | Accepted capture-time custom LTE rank, otherwise null |
| `customDataAccepted` | Ternary custom-data handling result: accepted, rejected, or pending |
| `lteRegistrationCreated` | Creation/join time of this player's registration in this LTE |
| `lteRegistrationUpdated` | Last backend update of this player's registration in this LTE |
| `segmentId` | Raw segment ID from the saved source for CSV methods, or later registration for JSON/live methods |
| `segmentCategory` | Parsed category between `lteName` and the final colon |
| `segmentNumber` | Parsed integer after the final colon |
| `segmentPositionReported` | Preserved API/CSV value known to be internally inconsistent |
| `lteRegistrationStatus` | Registration state: 0 pending, 1 found (including conflicts), 2 terminal absence/incomplete registration |
| `lteRegistrationObservedAt` | Time the committed registration record was observed |

### `game_version`, `balance_file`, and `lte_trophy_maximum`

The most trophies a player could realistically earn in each event, and what it was
calculated from.

- `game_version`: the UTC date each version of the game counts from. An event uses the
  version that counted on the day it started.
- `balance_file`: the game's own balance files, compressed with gzip. A file can change
  without a new version, so a theme can have several for one version. An event uses the
  newest one saved before it ended, or the first one after.
- `lte_trophy_maximum`: one row per finished event. `maximumMonth`, `maximumYear`, and
  `maximumNonstop` assume 30 days, 365 days, and an unlimited number of time warps.
  `revRushes` lists the Rev Rushes that overlapped the event. A row is calculated again
  when its balance file, its Rev Rushes, or `calculatorVersion` no longer match.

### `lte_registration_conflict`

```sql
CREATE TABLE lte_registration_conflict (
    lteKey INTEGER NOT NULL,
    playerId TEXT NOT NULL,
    conflictType TEXT NOT NULL
        CHECK (conflictType IN (
            'registration404',
            'registrationNull',
            'registrationTimestampMissing',
            'scoreMismatch',
            'segmentMismatch'
        )),
    expectedValue TEXT,
    observedValue TEXT,
    observedAt TEXT NOT NULL,
    httpStatus INTEGER NOT NULL CHECK (httpStatus BETWEEN 100 AND 599),

    PRIMARY KEY (lteKey, playerId, conflictType),
    FOREIGN KEY (lteKey, playerId)
        REFERENCES lte_player(lteKey, playerId)
        ON DELETE CASCADE,

    CHECK (
        conflictType IN ('scoreMismatch', 'segmentMismatch')
        OR (expectedValue IS NULL AND observedValue IS NULL)
    )
) STRICT, WITHOUT ROWID;
```

This table preserves terminal differences between saved historical source data
and the later registration observation. Score and old-CSV segment mismatches
store saved/returned values while the canonical saved fields remain unchanged.
404, null-data, and missing-timestamp rows store null expected/observed values.
The conflict and corresponding terminal player status commit atomically.

### Timestamp semantics

The timestamps deliberately describe different clocks and historical layers.

| Timestamp | Clock | Meaning |
|---|---|---|
| `lteDateFrom` | Schedule API | Scheduled LTE start |
| `lteDateTo` | Schedule API | Scheduled LTE end |
| `ingestProcessDateStart` | Local system | First-ever process start for the LTE |
| `ingestProcessDateFinish` | Local system | Terminal finish of current fast-process run |
| `ingestEnrichmentDateStart` | Local system | First-ever registration request attempt for the LTE |
| `ingestEnrichmentDateFinish` | Local system | Terminal finish of current enrichment run |
| `playermetaAuditCreated` | Game backend | Creation of game-wide player metadata/account record |
| `playermetaAuditUpdated` | Game backend | Latest game-wide update claimed at observation time |
| `playerObservedAt` | Source/local system | Observation time of the player result and any attached playermeta |
| `lteRegistrationCreated` | Game backend | Creation/join time of this player's registration in this LTE |
| `lteRegistrationUpdated` | Game backend | Last update of this player's registration in this LTE |
| `lteRegistrationObservedAt` | Source/local system | Observation time of the registration data committed by the importer |

#### `playerObservedAt` by method

| Method | Value |
|---|---|
| `csvOldSchema` | Source file mtime proxy |
| `csvNewSchema` | Source file mtime proxy |
| `apiJsonIngest` | Source file mtime proxy |
| `apiJsonIngestDelayed` | Source file mtime proxy |
| `apiLive` | Full API `responseCompletedAt` timestamp |
| `apiLiveDelayed` | Full API `responseCompletedAt` timestamp |
| `missingArchived` | Individual `/results` `responseCompletedAt` timestamp |

The file mtime is explicitly a proxy, not proof of the original request time. File-mtime proxies are never used for hard activity-based exclusions.

#### Two timestamps for a positive missing-archive match

A positive missing-archive reconstruction makes two requests:

```text
individual /results response       -> playerObservedAt
individual registration response  -> lteRegistrationObservedAt
```

The second timestamp will normally be later, but it does not replace the first. Each timestamps the fields supplied by its own endpoint.

A negative `/results` probe creates no `lte_player` row. Its timestamp is
retained in canonical `missing_archived_probe` state.

#### `customDataAccepted`

| Value | Meaning |
|---:|---|
| `1` | Custom data was eligible for use. Null custom fields are genuinely missing. |
| `0` | The player observation completed, but custom data was intentionally discarded or unavailable. |
| `NULL` | The player observation has not been attempted or completed. |

Only `apiLive` and explicitly selected `apiJsonIngest` rows accept custom data. All other methods set the flag to false and force avatar/LTE rank to null.

### Segment parsing

The raw `segmentId` is preserved. For a valid ID:

```text
lteName:         defense
segmentId:       defenseSPEND_100_TO_500:20
segmentCategory: SPEND_100_TO_500
segmentNumber:   20
```

For `crusade:0`, category is null and number is zero. Sentinel strings such as
`NO DIVISION` and `NONE` normalize to a null segment ID. Any other raw segment
ID is preserved. The final suffix is stored when it is a nonnegative integer;
otherwise the number is null. Category is populated only when the LTE-name
prefix is recognized. Unexpected forms do not reject ingestion.

### Computed segment position

Reported segment positions are known to contain duplicates, gaps, and positions inconsistent with global score ordering. Analytical segment position is computed from the canonical global order:

```sql
CASE
    WHEN segmentId IS NULL THEN NULL
    ELSE ROW_NUMBER() OVER (
        PARTITION BY lteKey, segmentId
        ORDER BY position
    ) - 1
END
```

It is saved as `segmentPosition`, with the number of players in the shortboard as
`segmentPlayerCount`, by `shortboard-places` once an event is complete. Counting it
for every page view would be too slow. `segmentPositionReported` separately retains
the normalized source observation for diagnostics.

Interpretation by method:

| Method | Computed position |
|---|---|
| `csvNewSchema` | Reconstructed from complete captured population |
| `apiJsonIngest` | Reconstructed after registration enrichment completes |
| `apiJsonIngestDelayed` | Reconstructed after registration enrichment completes |
| `apiLive` | Reconstructed after registration enrichment completes |
| `apiLiveDelayed` | Reconstructed after registration enrichment completes |
| `csvOldSchema` | Not saved because the source can omit players |
| `missingArchived` | Unavailable because the selected sample does not contain complete segments |

`segmentPositionReported` is retained only for historical inspection and backend diagnostics.

## Source mappings

### New CSV

```text
position                       <- rank - 1
playerCount                    <- playerCount
score                          <- trophies
rankedScore                    <- trophies + tiebreaker

playermetaSequence             <- playerSequence
playermetaAuditCreated         <- auditCreated
playermetaAuditUpdated         <- auditUpdated
playerObservedAt               <- source file mtime proxy
customDataAccepted             <- false

lteRegistrationCreated         <- dateJoined
lteRegistrationUpdated         <- dateUpdated
segmentId                      <- divisionId
segmentPositionReported        <- divisionRank - 1 for a real division
lteRegistrationStatus          <- 1
lteRegistrationObservedAt      <- source file mtime proxy
```

Normalize `divisionId` and `divisionRank` together. A null, empty, `NONE`, or
`NO DIVISION` ID paired with a null, empty, or zero rank stores both
`segmentId` and `segmentPositionReported` as null. A real division ID requires
a positive integral rank and stores that rank minus one. A real ID with a zero
rank, or a no-division ID with a positive rank, is inconsistent source data and
rejects the file.

No enrichment is performed.

### Old CSV

```text
position                       <- leaderboard_global.position - 1
playerCount                    <- maximum leaderboard_global.position in the LTE
score                          <- leaderboard_global.trophies
rankedScore                    <- leaderboard_global.trophies
                                  + leaderboard_global.tiebreaker

playermetaSequence             <- demographics.ordinal
playermetaAuditCreated         <- demographics.dateCreated
playermetaAuditUpdated         <- demographics.dateUpdated
playerObservedAt               <- source file mtime proxy
customDataAccepted             <- false

segmentId                      <- leaderboard_segment.segmentId
segmentPositionReported        <- leaderboard_segment.position - 1
lteRegistrationStatus          <- 0
lteRegistrationObservedAt      <- NULL
```

Enrichment requests LTE registration for every imported player. The source is classified as near-complete because the old collector could omit players; 242 omissions are currently detectable.

### Imported or live full JSON

The JSON ingestion pipeline accepts both plain UTF-8 `.json` and gzip-wrapped
`.json.gz` artifacts. Compression is only a storage container: both forms feed
the same response parser and validation rules. Provenance and idempotency use
the SHA-256 of the exact stored file bytes. A differently compressed or
recompressed copy therefore has distinct provenance and conflicts with a
completed import even when its parsed JSON is equivalent. Application-generated
live captures remain gzip-compressed in `raw-captures`; historical/manual JSON
may use either supported form.

The ranked-entry array is the authoritative participant population. Resolved players are left-joined by `playerId`; an inner join must never discard a ranked player whose playermeta is sparse or missing.

```text
position                       <- position.position
playerCount                    <- position.count
score                          <- score
rankedScore                    <- rankedScore

playermetaSequence             <- resolved player sequence, zero normalized to NULL
playermetaAuditCreated         <- resolved player audit.created
playermetaAuditUpdated         <- resolved player audit.updated
playerObservedAt               <- file mtime proxy or exact response time by method
```

Custom data is stored only for `apiJsonIngest` or `apiLive`. Registration enrichment requests the registration endpoint for every imported player.

The initial full response's segment results are not used to populate canonical segment positions. Segment IDs come from registration enrichment and coherent analytical position is derived after enrichment.

### Missing archived LTE

For each eligible candidate:

1. Request individual `/results` for every player/LTE pair.
2. Checkpoint a negative response without creating an `lte_player` row.
3. Checkpoint a valid sandbox/cheaterboard archived entry as `foundExcluded`
   without creating an `lte_player` row.
4. For a positive global archived entry, insert global result, playermeta observation,
   segment ID, and `segmentPositionReported`.
5. Set `customDataAccepted` false and discard current avatar/LTE rank.
6. Leave `lteRegistrationStatus = 0` for the regular `enrich-registration`
   command.
7. Let that command store registration dates and the authoritative
   registration segment ID.

## No activity-based missing-event exclusions

Stage 6 never uses `playermetaAuditCreated` or `playermetaAuditUpdated` to skip
a player/LTE request. Empirical checks found millions of known participant
pairs that contradict the proposed maximum-update bound and hundreds that
contradict the proposed minimum-creation bound. A recent observation proves
only that the backend returned the value recently, not that the value tracks
play accurately. The canonical columns remain observed source metadata only.

## Conflict resolution

The full leaderboard artifact or archived `/results` response wins for:

- `position`;
- `playerCount`;
- `score`;
- `rankedScore`.

The LTE registration source wins for:

- `lteRegistrationCreated`;
- `lteRegistrationUpdated`;
- `segmentId`.

Registration score/ranked-score values are compared with the global result and logged on disagreement, but do not overwrite it.

If registration returns a different segment ID:

1. log the conflict;
2. store the registration segment ID;
3. reparse category and number;
4. clear `segmentPositionReported`, because it referred to a different segment.

## Ingestion lifecycle

### Ingest process

1. Select the LTE's documented `ingestMethod`.
2. Resolve its stable `lteKey` by inserting/upserting on `lteGuid` without replacing the row.
3. Mark `ingestProcessStatus` as `inProgress` and set its start.
4. For live capture, receive the response and record its exact observation time.
5. Write the response/input into the configured artifact location when applicable.
6. Flush and atomically rename a temporary live-capture file to its final path.
7. Calculate SHA-256.
8. Parse into canonical rows.
9. Normalize positions, timestamps, sentinel values, and source-specific fields.
10. Load one LTE into a temporary SQLite staging table using that `lteKey`.
11. Validate the complete staged LTE.
12. Atomically merge into `lte_player` and update the LTE artifact fields.
13. Mark the process `complete` and set its finish.

Reprocessing the same SHA-256 should be a no-op. A changed artifact must be fully validated before replacing canonical base data.

For `missingArchived`, the corresponding process is the complete cumulative
candidate/target probe population rather than a fast full-board import. It uses
an enrichment-equivalent lifecycle: bulk target preparation leaves each new
target `queued` with null dates, the target becomes `inProgress` and receives
its start immediately before its own work begins, and only that in-progress
target can receive a completion timestamp. It becomes complete only when every
probe is `found`, `foundExcluded`, or `notFound`, and retains no artifact path
or hash.

### Enrichment

1. Mark enrichment `inProgress` and set its start.
2. Select incomplete work according to `ingestMethod`.
3. Use bounded request concurrency and a global rate limiter.
4. Retry transient failures with bounded exponential backoff.
5. Commit small batches so a crash loses little work.
6. Never mark transiently failed registration work processed.
7. Mark enrichment complete only after the method's entire intended population reaches terminal results.

For `missingArchived`, terminal candidate outcomes are not found, found global,
and found excluded from the global leaderboard. Only globally found players
enter `lte_player`; every such player's registration must also reach a terminal
result before LTE enrichment is complete.

## Canonical missing-archive checkpoints

Negative candidates are not LTE participants and do not belong in
`lte_player`. The canonical database tracks the large candidate search in
cumulative `missing_archived_player` and `missing_archived_probe` tables. Their
accepted full schema and lifecycle are specified in
`docs/stage6-missing-player-reconstruction.md`; they intentionally have no
metadata-bound exclusions, skipped status, skip reason, or run lineage.

Both tables are retained operational state. Their canonical foreign keys and
shared transactions make cohort membership, target lifecycle, probe outcomes,
and positive `lte_player` insertion one backup and one consistency boundary.
`resultsObservedAt` is the response-completion time of a terminal `/results`
observation, including not-found and found-excluded results. A positive global
result copies the same time into `lte_player.playerObservedAt`; `processedAt`
is the local checkpoint commit time.

## Validation requirements

Before committing an LTE:

- player IDs are unique within the LTE;
- global positions are unique and nonnegative;
- global ordering agrees with ranked-score ordering, allowing exact ties;
- JSON ranked entries remain authoritative even when resolved playermeta is missing;
- supplied player counts agree within the source;
- old CSV `playerCount` is uniformly inferred from the LTE's maximum observed
  one-based global rank, while source position gaps remain preserved;
- all imported one-based positions are converted to zero-based;
- raw segment IDs are preserved and optional parsed fields follow the permissive segment rules;
- rejected custom data fields are null;
- file hash and path identify the exact artifact;
- all timestamps parse and normalize as UTC.

After ingestion:

```sql
PRAGMA foreign_key_check;
PRAGMA integrity_check;
```

Per-LTE validation reports should include row counts, position gaps, null playermeta counts, sparse player counts, registration nulls, segment parse failures, endpoint conflicts, and reported-versus-computed segment-position disagreements.

## Live artifact directory

The live response directory will be configured through `.env`, for example:

```dotenv
ADCOM_RAW_CAPTURE_DIRECTORY=/absolute/path/to/raw-leaderboards
```

Live captures are stored directly in that directory without year/month or per-LTE subdirectories. The filename is:

```text
{lteGuid}_{responseCompletedAt as YYYYMMDDTHHMMSSZ}.json.gz
```

For example:

```text
LTE_GUID_20260811T160009Z.json.gz
```

Only one successful live response is retained for an LTE. A temporary `.part` file may exist while it is being written, but it is atomically renamed to the final filename only after the complete response is safely flushed. The exact final artifact path and SHA-256 are stored in `lte`. An imported historical path is provenance and is not guaranteed to exist on another machine after the database is moved. API credentials must never appear in filenames, database fields, or logs.

## SQLite operational assumptions

The canonical database is stored on a local filesystem on the same VPS as the ingestion/application service. It must not be placed on NFS or another network filesystem.

Initial connection configuration should include:

```sql
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA busy_timeout = 5000;
```

Application rules:

- funnel writes through one database-writer component;
- keep write transactions short except for controlled bulk imports;
- batch enrichment updates;
- allow website/report readers to use separate read connections;
- monitor WAL checkpointing and free disk space;
- make online-safe backups using SQLite's backup API or `VACUUM INTO`, not an unsafe copy of only the main database file while WAL is active.

## Open decisions

These remain provisional rather than silently assumed:

1. Terminal retry policy for a registration response whose `data` remains null.
2. Exact source-replacement policy and durable history representation if in-place replacement is ever implemented. Initial migration builds refuse a different SHA-256 and are rebuilt locally instead.
3. Exact tested API rate limit, production request rate, and concurrency. No production value is assumed from earlier estimates.
4. Final `.env` variable prefix and names beyond the raw-capture and database paths.
