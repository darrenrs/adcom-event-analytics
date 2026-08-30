# Stage 6: Missing-Archived Player Reconstruction Specification

Status: Draft for decision review; not accepted for implementation
Last revised: 2026-08-29

This document collects the current Stage 6 decisions for reconstructing a
bounded sample of participants from AdCom LTEs that have no saved full-board
artifact. It supersedes the preliminary missing-archive sketches in
`docs/schema.md` and `docs/stage4-registration-enrichment.md` where this draft
is more specific. Canonical field meanings remain controlled by
`docs/schema.md`; accepted Stage 4 registration request and retry behavior
remains controlled by `docs/stage4-registration-enrichment.md`.

This is a design draft. The final section lists decisions that remain open and
must be resolved before implementation begins.

## Planning boundary

Stage 6 is a bounded historical reconstruction, not a general leaderboard
rewrite or a permanent whole-population crawler. Newly discovered work remains
classified as urgent, blocking, or backlog under the Stage 4 planning rule.
Only urgent or blocking work interrupts this stage.

Stage 6 begins only after:

1. known-player registration enrichment has finished;
2. the canonical database has been checked and backed up;
3. migration `0006` has added `lte_player_player_idx` on `(playerId)`; and
4. limited real API canaries have established the normal found and not-found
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
    [--limit TERMINAL_COMPLETIONS] [--no-write]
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
ended, currently missing LTEs:                   113
raw top-1% player/LTE pairs:               5,606,834
```

Every one of the 5,606,834 pairs requires a semantic `/results` response unless
a matching canonical result already exists. At eight request starts per second,
the initial result pass has a theoretical floor of approximately 194 hours 41
minutes, or 8.1 days, before retries, pauses, interruption, and registration of
positive results.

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

The known Stage 6 target universe contains 113 ended LTEs with missing
full-board coverage, but targets are admitted incrementally. A real probe for
one explicit `--lte-guid` first classifies only that canonical `lte` row as:

```text
ingestMethod = missingArchived
```

`missingArchived` has no fast process and no artifact, so its
`ingestProcessStatus`, process timestamps, file path, and file hash remain
null. Subsequent additive cohort expansion uses the canonical LTE query:

```sql
SELECT lteKey, lteGuid, lteName, lteDateFrom, lteDateTo
FROM lte
WHERE ingestMethod = 'missingArchived'
ORDER BY lteDateFrom, lteKey;
```

The first accepted target is LTE key 216:

```text
lteGuid = a1ad5f84-ee9f-4ba2-aa3a-dcce42e7788f
lteName = fusvehicle
```

The two earlier unclassified targets remain untouched until their known bugs
are understood. `probe --all` means all already classified
`missingArchived` LTEs; it never silently classifies every unclassified,
active, or scheduled LTE.

## Cumulative operational state

Stage 6 uses one retained work database with two cumulative tables:

```text
missing_archived_player
missing_archived_probe
```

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

Because future updates must avoid already completed players, this work
database is no longer disposable immediately after the first pass. It must be
retained and backed up for as long as additive Stage 6 updates or manual
deduplication remain possible. It is still operational state rather than proof
that a negative candidate was an LTE participant.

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
    )
) STRICT, WITHOUT ROWID;
```

Field semantics are:

| Field | Meaning |
|---|---|
| `playerId` | Authoritative PlayFab identity and permanent cohort deduplication key |
| `selectionMethod` | How the player first entered the cumulative cohort |
| `topCentile` | Threshold that first admitted a percentile-selected player; null for manual selection |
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

### Manual player

An explicit manual option adds one PlayFab ID without applying the percentile
threshold:

```text
--player-id PLAYFAB_ID
```

The player receives:

```text
selectionMethod = manual
topCentile = null
```

If the ID already exists, `sync-cohort` reports that no player was added and
does not repeat terminal probe work. Every newly added manual player is crossed
with every target LTE.

## Command surface and execution boundary

The public Stage 6 command family is:

```text
adcom-archive missing-archive sync-cohort
    [--top-centile FLOAT | --player-id PLAYFAB_ID]
    [--dry-run]

adcom-archive missing-archive probe (--lte-guid GUID | --all)
    [--player-id PLAYFAB_ID]
    [--limit TERMINAL_COMPLETIONS]
    [--dry-run | --no-write]

adcom-archive missing-archive status [--lte-guid GUID]
```

`sync-cohort` is independent of any LTE. With neither selection option it uses
the default `topCentile = 0.01`. On an empty work database it creates the
initial cumulative player list. On later invocations it adds only newly
qualifying or manually requested players and creates their absent probe pairs
for every existing target. It never makes API requests.

There is no public `add-target` command. A real `probe --lte-guid` performs an
idempotent target-preparation phase before its first request:

1. require a nonempty, valid cumulative cohort;
2. validate that the explicit LTE is ended, unpopulated, and compatible;
3. in a canonical transaction, change a null `ingestMethod` to
   `missingArchived`, or verify the existing method;
4. in a work-database transaction, insert every absent `(lteKey, playerId)`
   probe pair; and
5. start requests only after both commits succeed.

If the process stops after preparation, the next identical command resumes the
pending pairs. An already prepared target also receives absent pairs defensively
before processing, so a prior cohort extension cannot be missed.

The two databases do not pretend to share one atomic transaction. A crash after
canonical classification but before pair insertion leaves an obviously
underprepared target; the next `probe` verifies the classification and inserts
the absent pairs before making a request.

Command modes are deliberately distinct:

| Mode | Persistent writes | API requests |
|---|---:|---:|
| `sync-cohort --dry-run` | No | No |
| `sync-cohort` | Cohort and absent pairs | No |
| `probe --dry-run` | No | No |
| `probe --no-write` | No | Yes |
| `probe` | Target preparation, probes, and positive canonical rows | Yes |
| `status` | No | No |

`probe --dry-run` reports the proposed classification, cohort size, absent
pairs, and existing status counts. `probe --no-write` derives the same target
population without persisting classification or pair rows, makes and strictly
parses real requests, and leaves both databases unchanged. `--limit` counts
terminal completions, matching the regular enrichment command. An optional
probe `--player-id` restricts a canary to one player already in the cumulative
cohort.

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

## No metadata-based exclusions

`sync-cohort` crosses new players with existing targets, and real `probe`
crosses a new target with the existing cohort. Neither operation reads
playermeta timestamps or creates a skipped state. For each pair:

- a canary-confirmed API absence is `notFound`;
- an API failure is `error`;
- an existing matching canonical participant is reconciled as `found`; and
- otherwise an individual `/results` request is required.

This deliberately accepts approximately 5.6 million initial result requests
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
        ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE INDEX missing_archived_probe_status_idx
    ON missing_archived_probe (status, lteKey, playerId);
```

`lteKey` is copied from the canonical database and has no cross-database
foreign key. The application verifies its paired `lteGuid` before processing.
The primary key permanently prevents duplicate work for an accepted target and
player.

Probe statuses mean:

| Status | Meaning |
|---|---|
| `pending` | No request has begun |
| `inProgress` | The latest attempt was durably claimed before its request began |
| `notFound` | The canary-confirmed semantic negative response was observed |
| `found` | A matching canonical positive result exists |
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

The real found-player canary must establish the exact response shape. A
positive parser must validate at least:

- the expected player identity;
- exactly one usable global result for the requested player;
- zero-based position and coherent positive player count;
- finite numeric score and ranked score with their accepted source types;
- optional resolved metadata, which is canonical payload only and never a
  Stage 6 selection or exclusion input;
- optional segment ID and reported segment position; and
- the same normalization and segment parsing rules used by canonical imports.

A later API observation does not overwrite a saved positive global result.
Reconciliation of an existing `(lteKey, playerId)` requires exact agreement on
the authoritative result fields or stops as a canonical conflict.

### Normal not-found response

The real non-found canary must establish the one or more response shapes that
mean the player did not participate. A recognized semantic negative becomes
terminal `notFound` after one request. Expected negatives are not retried by
default because a second request for millions of ordinary negatives would
nearly double traffic.

HTTP 404 is not assumed to be a valid negative until the canary confirms its
meaning for this endpoint.

### Unexpected successful response

Until a real response proves otherwise, HTTP 200 with null, absent, empty, or
incompatible data is malformed rather than not found. Examples include:

- top-level `data` missing;
- `data: null`;
- an empty result object or array not established by the canary as negative;
- wrong or missing player identity;
- missing position, count, score, or ranked score;
- invalid field types or timestamps; and
- invalid JSON.

Malformed responses receive the accepted transient/malformed retry. A repeated
malformed response remains `error` and stops the job rather than silently
losing a possible participant. Mocked tests cover these shapes even when no
real production example is available.

### HTTP, transport, and retry categories

Stage 6 starts from the Stage 4 two-attempt policy:

| First result | Coordination before second attempt | Repeated behavior |
|---|---|---|
| 429 | Pause all workers using the accepted rate-limit delay and valid `Retry-After` if supported | Checkpoint error and abort |
| 5xx, timeout, or transport failure | Pause all workers using the transient delay | Checkpoint error and abort |
| Malformed response | Pause all workers using the transient delay | Checkpoint error and abort |
| 400/401/403 and other unexpected 4xx | No retry | Abort immediately |
| Canary-confirmed ordinary negative | No retry | Terminal `notFound` |

A valid second response succeeds regardless of the first failure. There is no
third attempt within one invocation. Resume preserves committed terminal work.

## Durable result flow and cross-database recovery

Raw positive and registration responses do not wait together in the work
database. Each endpoint validates in memory and commits its own normalized
canonical state.

### Before a result request

The work database transaction:

1. changes `pending` or retryable `error` to `inProgress`;
2. increments `attemptCount`;
3. sets `lastAttemptStartedAt`; and
4. commits before starting the HTTP request.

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

Only after the canonical transaction commits does the work transaction set:

```text
status = found
resultsObservedAt = /results response completion time
processedAt = local commit time
```

The canonical database and work database do not depend on an atomic
cross-database transaction. Recovery handles the gap:

```text
canonical commit succeeds
work commit does not
→ resume finds and validates the matching canonical row
→ resume repairs the work row to found without another request
```

An existing conflicting canonical row stops the command. A crash before the
canonical commit leaves no positive fact and the result request may safely be
retried.

### Negative and error commit

A semantic negative updates only the work row to `notFound` and stores its
response-completion and processing timestamps. It creates no canonical player.
An incomplete failure stores status/error diagnostics and remains resumable.
Logs may include a bounded diagnostic excerpt or response hash, but full raw
bodies are not canonical state.

## Registration through the regular command

`enrich-registration` must be extended to accept `missingArchived` LTEs with
positive canonical rows whose `lteRegistrationStatus = 0`.

It must not require `ingestProcessStatus = complete` for `missingArchived`,
because that method intentionally has no fast process or artifact. Other
methods retain the current fast-process requirement.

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

There is no registration checkpoint or response payload in the Stage 6 work
database. A crash before a canonical registration commit leaves status 0 and
the regular command retries it. A crash after commit sees status 1 or 2 and
does not repeat the request.

## Progress, completion, and additive updates

Stage 6 result progress is computed from work state:

```sql
SELECT status, COUNT(*)
FROM missing_archived_probe
GROUP BY status;
```

Result-terminal states are:

```text
notFound
found
```

`error`, `inProgress`, and `pending` are incomplete. Full reconstruction
progress additionally joins each `found` pair to canonical
`lteRegistrationStatus`; found results are fully complete only at registration
status 1 or 2.

Each invocation reports at least:

- existing and newly added cohort players;
- configured `topCentile` and manual selection, if any;
- existing and newly inserted probe pairs;
- not-found, found, pending, in-progress, and error counts;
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

The Stage 6 command and regular enrichment command use the same exclusive lock
beside the canonical database. This prevents concurrent operations from
bypassing the shared request budget and prevents registration from racing a
positive canonical insert.

## Validation and acceptance

Mocked tests must cover:

- default `topCentile = 0.01` and explicit higher values;
- zero-based centile boundaries;
- exclusion of `missingArchived` as a qualifying source;
- cohort creation with no target LTE;
- idempotent returning-player, threshold-expansion, and manual-player inserts;
- new-player crossing with all existing targets;
- combined target preparation and probing for one explicit GUID;
- proof that `probe --all` never classifies null-method LTEs;
- dry-run and no-write behavior before and after target preparation;
- complete player/LTE crossing regardless of all playermeta values;
- proof that playermeta timestamps never change cohort or pair creation;
- found and canary-confirmed not-found responses;
- HTTP 200 null/empty/missing/wrong-type/mismatched-player responses;
- 429, 5xx, timeout, transport, authentication, and unexpected 4xx handling;
- process locking, rate limiting, limits, interruption, and resume;
- crash before and after each canonical/work commit boundary;
- existing matching and conflicting canonical rows;
- canonical positive field mapping and custom-data rejection;
- registration selection of `missingArchived` without a fast process;
- authoritative registration segment replacement and reported-position clear;
- registration absence/conflicts through the regular command; and
- cumulative progress with found registrations pending and terminal.

The real canary sequence is:

1. save and inspect one known-found individual `/results` response;
2. save and inspect one known-nonparticipant response;
3. run mocked parsing tests using sanitized versions of the two normal shapes;
4. run a limited no-write result canary;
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

## Remaining decisions before acceptance

The following questions remain open. They are intentionally not hidden behind
implementation defaults.

1. **Work database location.** Choose the `.env` key and default/no-default
   policy for the retained work database, plus its backup and transfer rules.
2. **Remaining target inventory.** Record and verify the full intended GUID
   list after the first accepted fusvehicle target. The two earlier buggy LTEs
   remain explicitly excluded until separately resolved.
3. **Found/not-found response shapes.** Incorporate the two sanitized real
   responses and decide whether HTTP 404, an empty collection, or another shape
   is the accepted ordinary negative.
4. **Result retry timing.** Decide whether Stage 6 reuses the exact Stage 4
   delay settings or receives separately configurable result-probe delays.
5. **LTE lifecycle handoff.** Define how a completed result-probe population is
   released to regular `enrich-registration`, how that command is prevented
   from selecting a partially probed `missingArchived` LTE, how a zero-positive
   LTE becomes complete, and how a later additive player reopens a previously
   complete LTE without losing lifecycle history.
6. **Result response diagnostics.** Decide whether repeated malformed responses
   store only structured error text, a body SHA-256, or a bounded sanitized
   excerpt in the work database.
7. **Operational deployment.** Decide whether the long-running result probe
   runs on the VPS or canonical laptop, and how scheduled capture is kept from
   competing for the same upstream request budget.

No Stage 6 implementation should begin until items 1 and 3 through 5 have
explicit answers. Item 2 can be completed incrementally after the first target;
items 6 and 7 must be resolved before the real full-cohort run.
