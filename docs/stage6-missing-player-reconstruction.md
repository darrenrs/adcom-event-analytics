# Stage 6: Missing-Archived Player Reconstruction Specification

Status: Accepted and implemented; real API canaries remain operator-gated
Last revised: 2026-08-30

This document collects the current Stage 6 decisions for reconstructing a
bounded sample of participants from AdCom LTEs that have no saved full-board
artifact. It supersedes the preliminary missing-archive sketches in
`docs/schema.md` and `docs/stage4-registration-enrichment.md` where this draft
is more specific. Canonical field meanings remain controlled by
`docs/schema.md`; accepted Stage 4 registration request and retry behavior
remains controlled by `docs/stage4-registration-enrichment.md`.

This is a design draft ready for acceptance. The final section records only the
target inventory that is intentionally added incrementally.

## Planning boundary

Stage 6 is a bounded historical reconstruction, not a general leaderboard
rewrite or a permanent whole-population crawler. Newly discovered work remains
classified as urgent, blocking, or backlog under the Stage 4 planning rule.
Only urgent or blocking work interrupts this stage.

Stage 6 begins only after:

1. known-player registration enrichment has finished;
2. the canonical database has been checked and backed up;
3. migration `0006` has added `lte_player_player_idx` on `(playerId)`;
4. the Stage 6 implementation migration has updated the `lte` lifecycle
   constraints and added the two cumulative Stage 6 tables; and
5. limited real API canaries have established the normal found and not-found
   individual-results response shapes.

Do not run Stage 6 result probes concurrently with known-player registration
enrichment. Stage 6 and `enrich-registration` must share the existing exclusive
enrichment lock and request budget unless a later accepted design provides an
equivalent cross-process coordinator.

## Objective and endpoint boundary

Stage 6 reconstructs selected participants from LTEs whose complete
leaderboards were not archived. For an eligible player/LTE pair, Stage 6 calls:

```text
/api/leaderboard/v3/project/adcom/leaderboards/{lteGuid}/players/{playerId}/results
    ?offset=0
    &topCount=9999999
    &resolvePlayers=true
```

The Stage 6 missing-player command never calls the registration endpoint. A
positive `/results` response is inserted immediately into canonical
`lte_player` with `lteRegistrationStatus = 0`. Registration is then performed
only by the existing command:

```text
adcom-archive enrich-registration (--lte-guid GUID | --all)
    [--limit TERMINAL_COMPLETIONS] [--dry-run]
```

Stage 6 therefore has two independently resumable phases:

```text
missing-player command:       individual /results
regular enrichment command:   positive-player registration
```

This separation keeps one implementation of registration parsing, rate
limiting, retry behavior, conflicts, interruption, and canonical status.

## Explicit non-goals

- Do not attempt to reconstruct complete missing leaderboards.
- Do not let players found by `missingArchived` recursively expand the cohort.
- Do not request registration for not-found candidates.
- Do not use resolved playermeta timestamps to exclude any player/LTE pair.
- Do not store negative candidates in canonical `lte_player`.
- Do not preserve millions of raw individual API bodies by default.
- Do not create named runs, parent runs, or immutable run lineages.
- Do not automatically delete players or probes when `topCentile` is lowered.
- Do not add a segment index without a separate accepted query and query plan.
- Do not start a production-scale API job automatically from tests or database
  initialization.

## Current measured scope

The canonical database measured on 2026-08-29 contains:

```text
known distinct players:                    1,859,022
players ever in the top 1%:                   49,618
expected additional manual players:              172
expected initial cumulative cohort:            49,790
ended, currently missing LTEs:                   113
expected initial player/LTE pairs:          5,626,270
```

Every one of the 5,626,270 pairs requires a semantic `/results` response unless
a matching canonical result already exists. At eight request starts per second,
the initial result pass has a theoretical floor of approximately 195 hours 21
minutes, or 8.14 days, before retries, pauses, interruption, and registration
of positive results.

### Measured probe-ledger storage

The proposed probe schema and status index were measured in SQLite using the
canonical database's 4 KiB page size, realistic 16-character player IDs, LTE
key sizes, three terminal timestamps, and one million rows of each terminal
status. Average allocated storage, including B-tree and status-index overhead,
was:

| Terminal status | Record and index payload | Allocated bytes per probe |
|---|---:|---:|
| `found` | 142.72 bytes | 171.00 bytes |
| `notFound` | 148.72 bytes | 179.19 bytes |

At a 75% not-found rate, the weighted allocation is 177.14 bytes per probe.
All 5,626,270 initial pairs therefore require approximately 996.7 MB decimal,
or 950.5 MiB, for the probe table and its index. The 49,790-row cumulative
player table adds approximately 3.82 MiB, bringing permanent Stage 6 tracking
to approximately 1.001 GB decimal, or 954.3 MiB.

This estimate excludes canonical `lte_player` rows created for positive
results, transient WAL growth, and rare error diagnostics. Full API response
bodies are not retained.

Resolved `audit.created` and `audit.updated` were evaluated and rejected as
exclusion inputs. Against known canonical participation:

```text
known pairs where the player's MAX(audit.updated)
    predates the known LTE start:             12,590,184
affected distinct players:                    1,264,635

known pairs where the player's MIN(audit.created)
    follows the known LTE end:                        615
affected distinct players:                          609
```

A recent observation can prove only that the backend recently returned a
timestamp; it cannot prove that the timestamp advances with play. Creation
metadata also has known contradictions, including earlier participant rows
whose local playermeta is null. Stage 6 therefore performs no creation-date or
last-activity skip and performs no preliminary audit-refresh request.

## Canonical target LTEs

The known Stage 6 target universe contains ended LTEs with missing full-board
coverage. A real probe for one explicit `--lte-guid`, or `probe --all` for all
eligible targets, first classifies each selected unclassified canonical `lte`
row as:

```text
ingestMethod = missingArchived
```

For `missingArchived`, the result-probe population is the ingest process. It
uses the normal `ingestProcessStatus`, `ingestProcessDateStart`,
`ingestProcessDateFinish`, and `ingestProcessLastError` lifecycle fields so a
future web client can accurately show whether reconstruction is incomplete,
failed, or complete. It still has no full-board artifact, so
`ingestFilePath` and `ingestFileSha256` remain null. Subsequent additive cohort
expansion uses the canonical LTE query:

```sql
SELECT lteKey, lteGuid, lteName, lteDateFrom, lteDateTo
FROM lte
WHERE ingestMethod = 'missingArchived'
ORDER BY lteDateFrom, lteKey;
```

`probe --all` selects both existing `missingArchived` LTEs and unclassified
LTEs that have ended, have no full-board artifact, and have no process or
enrichment lifecycle state. It excludes active or future LTEs, artifact-backed
LTEs, and every LTE already assigned another ingest method. This gives `--all`
the same operational meaning as registration enrichment while retaining a
strict eligibility boundary.

## Cumulative canonical state

Stage 6 adds two retained cumulative tables to the canonical database:

```text
missing_archived_player
missing_archived_probe
```

They use the existing canonical database configuration. There is no separate
Stage 6 database path and no `ADCOM_MISSING_ARCHIVE_DATABASE_PATH`. Cohort
membership, target lifecycle, pair checkpoints, and positive `lte_player`
results can therefore share ordinary SQLite transactions and one backup.

There is no run table and no run identifier. All accepted future scenarios are
additive:

1. a strong historical player returns in a future captured LTE and newly
   qualifies;
2. the operator explicitly increases `topCentile`; or
3. the operator adds one PlayFab ID manually.

Primary keys make cohort synchronization and target preparation idempotent.
Existing player and probe rows are not replaced, and terminal API work is not
repeated. Lowering `topCentile` does not remove previously accepted players or
their probes.

The two tables are permanent operational state because future updates must
avoid already completed player/LTE pairs. A `notFound` probe is retained for
deduplication but is not proof that the candidate participated in the LTE.

## Player table

The proposed cumulative player table is:

```sql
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
```

Field semantics are:

| Field | Meaning |
|---|---|
| `playerId` | Authoritative PlayFab identity and permanent cohort deduplication key |
| `selectionMethod` | How the player first entered the cumulative cohort |
| `topCentile` | Threshold that first admitted a percentile-selected player; null for manual selection |
| `reason` | Optional shared reason supplied when a manual player was first inserted; always null for top-centile insertion |
| `addedAt` | Local time the player first entered the cumulative cohort |

No playermeta field belongs in this operational table. Canonical `lte_player`
may continue to preserve metadata returned by its source, but Stage 6 does not
aggregate, refresh, or consult those fields when creating work.

## Cohort selection and extension

The default selection parameter is one `REAL` value:

```text
topCentile = 0.01
```

The proposed CLI option is:

```text
--top-centile FLOAT
```

with `0.01` as its default. A player qualifies when any accepted canonical
leaderboard observation satisfies the zero-based condition:

```sql
position < playerCount * :topCentile
```

Qualifying observations may come from:

```text
csvOldSchema
csvNewSchema
apiJsonIngest
apiJsonIngestDelayed
apiLive
apiLiveDelayed
```

`missingArchived`, `unused`, and unclassified LTEs never qualify a player.
This prevents successful reconstruction from feeding back into cohort
selection.

`sync-cohort` inserts absent players with `INSERT OR IGNORE`. A later invocation
recomputes the requested cohort against current canonical sources and inserts
only newly qualifying IDs. Existing players retain their original
`selectionMethod`, `topCentile`, `addedAt`, and terminal probe history. Every
newly inserted player is crossed with all already classified target LTEs.

### Manual players

Manual synchronization accepts either one PlayFab ID or a plain-text batch:

```text
--player-id PLAYFAB_ID
--player-file PATH
```

The file is UTF-8 text with exactly one PlayFab ID per line. It has no header,
delimiter, comments, or additional columns. Empty lines, outer whitespace,
invalid IDs, and duplicate IDs are validation errors. The entire file is
validated before the canonical database changes, so a bad line cannot produce a
partial import.

Every newly inserted manual player receives:

```text
selectionMethod = manual
topCentile = null
reason = value of --reason, or null when omitted
```

`--reason TEXT` is accepted only with `--player-id` or `--player-file`. One
reason applies to every player newly inserted by that invocation. It does not
modify an existing row: a player already admitted automatically remains
`selectionMethod = topCentile` with `reason = null`, and an existing manual
player retains its original reason. This preserves the first-admission fact
and prevents a rerun from rewriting history.

If an ID already exists, `sync-cohort` reports it as existing and does not
repeat terminal probe work. Every newly added manual player is crossed with
every target LTE. For the current never-missed list, importing all 329 IDs is
expected to report 157 existing top-centile players and insert 172 manual
players. The text file remains the complete 329-player list;
`missing_archived_player.reason` records why only the 172 additional players
entered the cohort.

## Command surface and execution boundary

The public Stage 6 command family is:

```text
adcom-archive missing-archive sync-cohort
    [--top-centile FLOAT | --player-id PLAYFAB_ID | --player-file PATH]
    [--reason TEXT]
    [--dry-run]

adcom-archive missing-archive probe (--lte-guid GUID | --all)
    [--player-id PLAYFAB_ID]
    [--limit TERMINAL_COMPLETIONS]
    [--dry-run]

adcom-archive missing-archive status [--lte-guid GUID]
```

`sync-cohort` is independent of any LTE. With neither selection option it uses
the default `topCentile = 0.01`. When the cumulative player table is empty, it
creates the initial cumulative player list. On later invocations it adds only
newly qualifying or manually requested players and creates their absent probe
pairs for every existing target. `--reason` is invalid without one of the two
manual input options. It never makes API requests.

The current batch addition is represented as:

```text
adcom-archive missing-archive sync-cohort
    --player-file never-missed-recorded-ltes.txt
    --reason neverMissedRecordedLtes
```

There is no public `add-target` command. A real `probe --lte-guid` or
`probe --all` performs an idempotent target-preparation phase before its first
request:

1. require a nonempty, valid cumulative cohort;
2. validate that each selected LTE is ended and has no incompatible ingest
   method or full-board artifact;
3. in one canonical transaction, change a null `ingestMethod` to
   `missingArchived` or verify the existing method;
4. set or resume the LTE's process lifecycle as `inProgress` and insert every
   absent `(lteKey, playerId)` probe pair; and
5. start requests only after that transaction commits.

If the process stops after preparation, the next identical command resumes the
pending pairs. An already prepared target also receives absent pairs defensively
before processing, so a prior cohort extension cannot be missed.

Command modes are deliberately distinct:

| Mode | Persistent writes | API requests |
|---|---:|---:|
| `sync-cohort --dry-run` | No | No |
| `sync-cohort` | Cohort, absent pairs, and reopened target lifecycle | No |
| `probe --dry-run` | No | Yes |
| `probe` | Target lifecycle, probes, and positive canonical rows | Yes |
| `status` | No | No |

`probe --dry-run` derives the target population without persisting
classification or pair rows, makes and strictly parses real requests, and
leaves the canonical database unchanged. `--limit` counts terminal
completions, matching the regular enrichment command. An optional probe
`--player-id` restricts a canary to one player already in the cumulative
cohort. Routine progress is reported after each 100 terminal completions,
independent of the configured request concurrency, matching registration
enrichment's progress batching.

## Player-first canonical index

Migration `0006` adds:

```sql
CREATE INDEX lte_player_player_idx
    ON lte_player (playerId);
```

The canonical primary key is `(lteKey, playerId)`, which cannot efficiently
find one player's history without an LTE key. The new index supports:

- detecting returning historical players; and
- manual PlayFab lookup.

Because `lte_player` is `WITHOUT ROWID`, SQLite carries the missing primary-key
columns in the secondary index as row locators. No explicit `(playerId,
lteKey)` index is needed.

The index does not cover `position` and `playerCount`. Initial top-centile
selection remains an occasional full scan of the canonical rows. This is
accepted because returning-player detection and manual lookup are player-first
operations while cohort discovery occurs rarely.

## Canonical migration

Stage 6 begins with canonical migration `0007`. The migration must:

1. rebuild `lte` so `missingArchived` may use the normal process status, start,
   finish, and last-error fields;
2. continue requiring `ingestFilePath` and `ingestFileSha256` to be null for
   `missingArchived`;
3. exempt a completed `missingArchived` process from the otherwise mandatory
   full-board artifact path and SHA-256 check;
4. preserve the existing lifecycle checks for every other ingestion method;
5. create `missing_archived_player` and `missing_archived_probe` in the
   canonical database; and
6. create the probe status index and both canonical foreign keys.

Migration tests must prove that existing canonical rows survive unchanged,
ordinary completed ingests still require artifacts, and every valid
`missingArchived` process state is accepted only with null artifact fields.

## No metadata-based exclusions

`sync-cohort` crosses new players with existing targets, and real `probe`
crosses a new target with the existing cohort. Neither operation reads
playermeta timestamps or creates a skipped state. For each pair:

- a canary-confirmed API absence is `notFound`;
- a valid HTTP 200 archived entry under `root = sandbox` is `foundExcluded`;
- an API failure is `error`;
- an existing matching canonical participant is reconciled as `found`; and
- otherwise an individual `/results` request is required.

This deliberately accepts approximately 5.63 million initial result requests
in exchange for avoiding silent false negatives.

## Probe table

The proposed cumulative pair table is:

```sql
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

CREATE INDEX missing_archived_probe_status_idx
    ON missing_archived_probe (status, lteKey, playerId);
```

Field semantics are:

| Field | Meaning |
|---|---|
| `lteKey` | Canonical target LTE key |
| `playerId` | Canonical cohort identity |
| `status` | Durable pair lifecycle described below |
| `attemptCount` | Cumulative result requests started for this pair; canonical reconciliation does not increment it |
| `lastHttpStatus` | Most recent completed HTTP response code; null before a response or after a transport-only failure |
| `lastAttemptStartedAt` | Local time the most recent result request was durably claimed |
| `resultsObservedAt` | Response-completion time when a response was received; for canonical reconciliation, the existing `playerObservedAt` |
| `processedAt` | Local time the latest terminal or error checkpoint committed |
| `lastError` | Most recent Python-style probe error; preserved as historical diagnostic context across retry, reconciliation, and terminal success/absence |

At command startup, the application resolves an explicit `lteGuid` through the
canonical `lte` table and verifies that every target it will process is
classified `missingArchived`. The canonical foreign keys prevent orphaned LTE
or cohort references. The primary key permanently prevents duplicate work for
an accepted target and player.

Probe statuses mean:

| Status | Meaning |
|---|---|
| `pending` | No request has begun |
| `inProgress` | The latest attempt was durably claimed before its request began |
| `notFound` | The canary-confirmed semantic negative response was observed |
| `found` | A matching canonical positive result exists |
| `foundExcluded` | A valid archived result exists under the sandbox/cheaterboard root and is intentionally excluded from the global archive |
| `error` | Work is incomplete and requires retry or operator action |

Both synchronization directions insert only absent `(lteKey, playerId)` pairs.
Existing terminal rows are never reclassified by a later threshold change.

## Individual-results API contract

Stage 6 reuses the existing URL builder, identifier validation, API token,
timeout, headers, connection limits, request-start rate limiter, and exclusive
process lock. Requests use:

```text
_token: configured API token
Accept: application/json
Accept-Encoding: identity
User-Agent: adcom-leaderboard-archiver/0.0.1
```

The response completion time is recorded after the complete response has been
received and before its normalized result is committed.

### Normal found response

The accepted real found canary is HTTP 200 with:

```text
project = adcom
data = null
status = ok
error = null
resultMap.results.rootResults.offsetResults.archivedEntry = object
resultMap.resolvedPlayers.objectArray = matching player object
```

`data = null` is normal for this endpoint and is not a negative or malformed
signal when the valid archived entry exists under `resultMap`. In the accepted
sample, `rankedEntry` and `topResults` are also null.

The root archived entry supplies:

- the expected player identity;
- the requested leaderboard GUID and project;
- `root = global`;
- zero-based position and coherent positive player count;
- finite numeric score and ranked score with their accepted source types;
- segment ID and optional reported segment position; and
- nullable team fields.

The accepted sample also repeats the archived entry at:

```text
resultMap.segmentResults.offsetResults.archivedEntry
```

When a segment archived entry is present, every overlapping authoritative
field must agree exactly with the root archived entry. Missing or null optional
segment results are allowed only if the root archived entry remains complete.
The parser applies the same score normalization and segment parsing rules used
by canonical imports.

With `resolvePlayers=true`, the accepted response contains one matching object
under `resultMap.resolvedPlayers.objectArray`, with coherent `available`,
`offset`, and `count` values. The parser requires its player ID to match. A
non-null project must be `adcom`, while a null or absent project is accepted for
the known sparse playermeta shape. It may preserve `sequence`, `audit.created`,
and `audit.updated` as observed canonical metadata; zero sequence and null audit
map to canonical nulls. It ignores identifiers, images, and the resolved-player
GUID. Current `customData.avatarId` and `customData.lteRank` are deliberately
discarded, because they were observed long after the historical LTE;
`customDataAccepted` remains 0.

Resolved-player data is ancillary rather than evidence that the player was in
the LTE. A complete root archived entry remains authoritative if resolved
metadata is absent or sparse. Audit values are never used for Stage 6 cohort or
probe decisions.

A later API observation does not overwrite a saved positive global result.
Reconciliation of an existing `(lteKey, playerId)` requires exact agreement on
the authoritative result fields or stops as a canonical conflict.

### Found but globally excluded response

A structurally valid HTTP 200 archived entry with `root = sandbox` means the
player was found in the event but had been moved to the cheaterboard. It becomes
terminal `foundExcluded` after one request. The parser still validates the
response project, requested player ID, leaderboard GUID, positions, scores,
segment fields, and resolved-player shape. It does not create an `lte_player`
row because the canonical archive contains global leaderboard results only.
The probe retains HTTP status 200 and both observation/processing timestamps.

Roots other than `global` and `sandbox` remain malformed and stop after the
normal bounded malformed-response retry.

### Normal not-found response

The accepted real nonparticipant response is HTTP 404 with this exact semantic
shape:

```text
project = adcom
data = null
status = error
error = Cannot find specified user
resultMap = null
```

This becomes terminal `notFound` after one request. It is not retried because a
second request for millions of ordinary negatives would nearly double traffic.
An HTTP 404 with another status, error, non-null result map, invalid JSON, or
incompatible structure is not an accepted negative.

### Unexpected successful response

An HTTP 200 response without a valid archived entry is malformed rather than
not found. Examples include:

- `resultMap` missing or null;
- root results, offset results, or `archivedEntry` missing or null;
- an empty result object or array;
- wrong or missing player identity;
- mismatched project or leaderboard GUID;
- missing position, count, score, or ranked score;
- conflicting root and segment archived entries;
- invalid field types or timestamps; and
- invalid JSON.

Malformed responses receive the accepted transient/malformed retry. A repeated
malformed response remains `error` and stops the job rather than silently
losing a possible participant. Mocked tests cover these shapes even when no
real production example is available.

### HTTP, transport, and retry categories

Stage 6 reuses the existing enrichment concurrency, request-start rate, API
timeout, rate-limit delay, transient delay, global pause behavior, and
two-attempt ceiling. It adds no result-specific retry environment settings.
The one intentional semantic difference is that the exact accepted 404
nonparticipant response is a normal terminal result and is not retried.

| First result | Coordination before second attempt | Repeated behavior |
|---|---|---|
| 429 | Pause all workers using the configured enrichment rate-limit delay | Checkpoint error and abort |
| 5xx, timeout, or transport failure | Pause all workers using the transient delay | Checkpoint error and abort |
| Malformed response | Pause all workers using the transient delay | Checkpoint error and abort |
| 400/401/403 and other unexpected 4xx | No retry | Abort immediately |
| Canary-confirmed ordinary negative | No retry | Terminal `notFound` |
| Valid sandbox/cheaterboard result | No retry | Terminal `foundExcluded` |

A valid second response succeeds regardless of the first failure. There is no
third attempt within one invocation. Resume preserves committed terminal work.

## Durable result flow

Raw positive and registration responses are not retained between commands.
Each endpoint validates in memory and commits its own normalized canonical
state. Because the probe ledger now lives in the canonical database, probe and
player checkpoints share transactions.

### Before a result request

One canonical transaction:

1. changes `pending` or retryable `error` to `inProgress`;
2. increments `attemptCount`;
3. sets `lastAttemptStartedAt`; and
4. clears the prior HTTP status, observation, processing, and error fields; and
5. commits before starting the HTTP request.

A stale `inProgress` row after a crash is recoverable work, not a terminal
result.

### Positive `/results` commit

After strict parsing, one canonical transaction inserts or verifies:

```text
lteKey
playerId

position
playerCount
score
rankedScore

playermetaSequence
playermetaAuditCreated
playermetaAuditUpdated
playerObservedAt = /results response completion time

playermetaCustomDataAvatarId = null
playermetaCustomDataLteRank = null
customDataAccepted = 0

segmentId
segmentCategory
segmentNumber
segmentPositionReported

lteRegistrationStatus = 0
lteRegistrationObservedAt = null
```

Current avatar and LTE-rank custom data are intentionally rejected because the
observation occurs after the historical LTE. The individual `/results`
response remains authoritative for global position, count, score, ranked
score, and its reported segment position.

The same canonical transaction that inserts or verifies `lte_player` also
sets the probe row:

```text
status = found
resultsObservedAt = /results response completion time
processedAt = local commit time
```

This eliminates a state in which a canonical positive exists but its probe is
not terminal. An existing conflicting canonical row stops the command. A
crash before the combined commit leaves no positive fact and the result
request may safely be retried.

### Non-canonical terminal and error commit

A semantic negative updates only the canonical probe row to `notFound` and
stores its response-completion and processing timestamps. It creates no
`lte_player` row. A valid sandbox result similarly updates only the probe row
to `foundExcluded`, stores HTTP 200 and its timestamps, and creates no canonical
player row. An incomplete failure stores status/error diagnostics and remains
resumable. `lastError` uses the same ordinary Python-style error text and
historical-preservation behavior as `ingestEnrichmentLastError`. It does not
store response hashes, excerpts, or
full raw bodies; an operator investigates a real error from the checkpoint and
normal logs.

## Registration through the regular command

`enrich-registration` must be extended to accept `missingArchived` LTEs with
positive canonical rows whose `lteRegistrationStatus = 0`.

It requires `ingestProcessStatus = complete` for `missingArchived`, exactly as
it does for other process-bearing methods. This prevents registration from
selecting positives while the target's result-probe population is incomplete.
The completed process has no artifact only because migration `0007` explicitly
defines the probe ledger, rather than a full-board file, as its durable input.

The registration command continues to use the Stage 4 request URL and complete
two-attempt contract:

```text
/api/leaderboard/v3/project/adcom/leaderboards/{lteGuid}/players/{playerId}
```

For `missingArchived`, `/results` remains authoritative for:

- position;
- player count;
- score;
- ranked score; and
- reported segment position.

Registration remains authoritative for:

- `lteRegistrationCreated`;
- `lteRegistrationUpdated`; and
- segment ID/category/number.

The regular command compares integral score and records the same permanent
conflicts used by Stage 4. A registration segment mismatch for
`missingArchived`:

1. records `segmentMismatch`;
2. stores the registration segment as authoritative;
3. reparses category and number; and
4. clears `segmentPositionReported`, because it referred to the result
   endpoint's different segment.

Registration status remains the canonical checkpoint:

```text
0 = registration pending
1 = registration found, including usable conflicts
2 = terminal absence or incomplete registration
```

There is no separate Stage 6 registration checkpoint or response payload.
A crash before a canonical registration commit leaves status 0 and the regular
command retries it. A crash after commit sees status 1 or 2 and does not repeat
the request.

## Progress, completion, and additive updates

Stage 6 result progress is computed from canonical probe state:

```sql
SELECT status, COUNT(*)
FROM missing_archived_probe
GROUP BY status;
```

Result-terminal states are:

```text
notFound
found
foundExcluded
```

`error`, `inProgress`, and `pending` are incomplete. Full reconstruction
progress additionally joins each `found` pair to canonical
`lteRegistrationStatus`; found results are fully complete only at registration
status 1 or 2.

### Initial target lifecycle

Target preparation atomically sets:

```text
ingestMethod = missingArchived
ingestProcessStatus = queued
ingestProcessDateStart = null
ingestProcessDateFinish = null
ingestProcessLastError = null
ingestEnrichmentStatus = null
ingestEnrichmentDateStart = null
ingestEnrichmentDateFinish = null
ingestEnrichmentLastError = null
```

Bulk preparation does not claim that every selected target has started. Just
before one target's work begins, it moves from `queued` to `inProgress` and
receives its process start. The process remains `inProgress` across `--limit`,
Ctrl-C, and ordinary resume; the original start is preserved. A repeated
terminal request failure sets the LTE process to `error`, records its finish
and last error, and leaves all terminal probe rows intact. Explicitly resuming
an errored target preserves the original process start and last error while
clearing the prior finish.

The process becomes `complete` only when every expected current cohort/target
pair is `found`, `foundExcluded`, or `notFound`. No `pending`, `inProgress`, or
`error` pair may remain. Completion records the process finish and clears the
active error status while preserving the most recent process error as
historical diagnostic context. An already complete process is a strict no-op:
revisiting it never changes its start or finish timestamp.

At process completion:

- if any positive row still has `lteRegistrationStatus = 0`, enrichment becomes
  `queued` with null enrichment dates and error;
- if no positive rows require registration, enrichment becomes `complete`; and
- a target with zero positives uses the process-completion time for both
  enrichment start and finish, representing a complete empty phase.

Only the regular `enrich-registration` command moves a queued target through
registration `inProgress`, `error`, and `complete` states.

### Additive reopening

When `sync-cohort` inserts one or more new pairs for a previously complete
target, the same transaction reopens its process as `inProgress`, preserves its
original process start and any historical process error, and clears the prior
finish while the additive work remains incomplete. Completion writes a new
finish without changing the original start. Per-pair rows preserve the durable
history needed to avoid repeated probes, so no run-history table is required.

Existing enrichment state is left unchanged while the reopened result
population is evaluated. The process-complete gate prevents the regular
command from selecting that LTE in the meantime. When the result process
completes:

- if every new pair is `notFound`, the existing complete enrichment state and
  dates remain unchanged; or
- if one or more new positive rows require registration and enrichment was
  previously complete or null, enrichment becomes `queued` and its dates and
  last error reset for the new registration cycle; or
- if registration work was already queued, interrupted, or errored, that
  resumable enrichment state is preserved and the new status-0 rows join its
  remaining work.

The process and enrichment transitions occur in the same canonical
transactions that add work or establish completion. This makes `lte` an
accurate summary for a future web client without duplicating lifecycle state
in another database.

Each invocation reports at least:

- existing and newly added cohort players;
- configured `topCentile` or manual source and reason, if any;
- cohort counts by `selectionMethod` and manual `reason`;
- existing and newly inserted probe pairs;
- not-found, found, found-excluded, pending, in-progress, and error counts;
- result requests and retries attempted in this invocation; and
- found registrations pending and terminal in canonical state.

A later `sync-cohort` repeats selection against current canonical non-
`missingArchived` sources and inserts only new players and absent probe pairs.
A later `probe` processes incomplete work. Neither command creates a named run
or repeats terminal work.

## Interruption and locking

Stage 6 uses bounded waves and the same request-start gate as registration
enrichment. On Ctrl-C or service termination:

1. stop scheduling new requests;
2. finish or cancel the active wave under the accepted async policy;
3. commit every validated terminal result already received;
4. leave uncommitted/stale `inProgress` rows recoverable; and
5. exit without inventing terminal negatives.

All mutating Stage 6 commands and the regular enrichment command use the same
exclusive lock beside the canonical database. This prevents cohort expansion
from reopening a target during registration, prevents concurrent operations
from bypassing the shared request budget, and prevents registration from
racing a positive canonical insert.

Scheduled capture does not need a cross-process rate coordinator with regular
enrichment. It makes one capture request only when an LTE ends, while one LTE's
registration enrichment completes within a few hours. The initial 0.01
missing-archive pass is a manual operation completed before normal production
operations; later missing-archive updates also remain manual.

## Validation and acceptance

Mocked tests must cover:

- default `topCentile = 0.01` and explicit higher values;
- zero-based centile boundaries;
- exclusion of `missingArchived` as a qualifying source;
- cohort creation with no target LTE;
- idempotent returning-player, threshold-expansion, and manual-player inserts;
- strict one-ID-per-line manual files and all-or-nothing validation;
- optional manual reason applied only to newly inserted rows;
- preservation of existing top-centile and manual admission metadata on batch
  overlap and rerun;
- new-player crossing with all existing targets;
- combined target preparation and probing for one explicit GUID;
- migration `0007` preservation and revised `missingArchived` lifecycle checks;
- migration `0008` preservation of live probe state while adding
  `foundExcluded`;
- migration `0009` preservation of LTE rows while retaining historical process
  errors across retry and completion;
- migration `0010` preservation of LTE rows while adding the missing-archive
  process `queued` state;
- canonical foreign-key enforcement for both cumulative tables;
- proof that `probe --all` classifies ended, artifact-free, fully untouched
  null-method LTEs while excluding future, artifact-backed, and incompatible
  LTEs;
- dry-run behavior before and after target preparation;
- complete player/LTE crossing regardless of all playermeta values;
- proof that playermeta timestamps never change cohort or pair creation;
- HTTP 200 found response with `data = null` and archived entry under
  `resultMap`;
- HTTP 200 sandbox/cheaterboard result mapped terminally to `foundExcluded`
  without a canonical player row;
- matching, sparse, absent, duplicate, and mismatched resolved-player payloads;
- rejection of current resolved-player custom data while preserving accepted
  sequence and audit metadata canonically;
- exact HTTP 404 `Cannot find specified user` terminal response;
- HTTP 200 null-result-map/empty/missing/wrong-type/mismatched-player
  responses;
- 429, 5xx, timeout, transport, authentication, and unexpected 4xx handling;
- process locking, rate limiting, limits, interruption, and resume;
- atomic positive `lte_player` and terminal probe commit;
- crash before and after each canonical commit boundary;
- existing matching and conflicting canonical rows;
- canonical positive field mapping and custom-data rejection;
- initial, interrupted, errored, resumed, and completed LTE process lifecycle;
- zero-positive completion and registration selection only after process
  completion;
- additive process reopening with both all-negative and new-positive outcomes;
- enrichment preservation or reopening according to its prior state and
  whether a new positive requires registration;
- authoritative registration segment replacement and reported-position clear;
- registration absence/conflicts through the regular command; and
- cumulative progress with found registrations pending and terminal.

The real canary sequence is:

1. convert the captured HTTP 200 found response into a sanitized fixture;
2. convert the captured HTTP 404 nonparticipant response into a sanitized
   fixture;
3. run mocked parsing tests using sanitized versions of the two normal shapes;
4. run a limited `--dry-run` result canary;
5. run a limited real-write result canary and inspect canonical mapping;
6. run regular `enrich-registration` for those positive rows;
7. test interruption and resume across both commands; and
8. start the explicit full cohort only after counts, rate, disk, WAL, and logs
   are accepted.

After each real-write canary and final operation, run:

```sql
PRAGMA foreign_key_check;
PRAGMA integrity_check;
```

## Remaining operational inventory

There are no unresolved Stage 6 design decisions. The only intentionally
incremental input is the remaining target inventory: record and verify each
intended GUID after the first accepted fusvehicle target. The two earlier buggy
LTEs remain explicitly excluded until separately resolved.

The initial result probe runs on the laptop against its local canonical SQLite
database. Continuous execution is not required: durable pair checkpoints,
`--limit`, interruption handling, and resume allow the approximately eight-day
request workload to be spread across multiple sessions. The laptop is selected
for its local database performance and available disk space.
