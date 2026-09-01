# Stage 2: JSON Ingestion Specification

Status: Implemented; private-corpus acceptance pending

Stage 2 implements the fast, file-based ingestion path for saved full
leaderboard JSON responses. This document is the implementation handoff for a
new chat. Canonical field semantics remain in `docs/schema.md`; where this
document is more specific about the Stage 2 command or workflow, this document
controls Stage 2.

## Objective

Stage 2 must ingest selected saved full-leaderboard responses into the existing
`lte` and `lte_player` tables safely, deterministically, and one LTE at a time.
It must support both delayed historical responses and explicitly declared
on-time responses.

Stage 2 is complete when the importer can validate and ingest the selected
66-file private corpus into a disposable copy of the canonical database, with
all database and per-LTE acceptance checks passing.

## Dependencies and starting state

Stage 2 builds on the implemented Stage 1 behavior:

- project-root `.env` loading;
- `ADCOM_DATABASE_PATH` validation;
- schema migrations through version 2;
- schedule synchronization and stable `lteKey` assignment;
- the `unused` classification;
- UTC timestamp normalization;
- SHA-256 helpers;
- SQLite integrity checks.

The schedule must already be synchronized. JSON ingestion never creates a
schedule row from a filename or response. The file's LTE GUID must match an
existing `lte.lteGuid`.

No new environment variables are required.

## Scope

Stage 2 includes:

- a full-response JSON parser;
- plain `.json` and gzip-wrapped `.json.gz` input;
- one-file and nonrecursive directory input;
- delayed and explicitly on-time classification;
- dry-run parsing and validation;
- exact artifact provenance;
- temporary SQLite staging;
- per-LTE atomic canonical merges;
- durable process status and terminal errors;
- idempotent reruns;
- structured summaries and offline tests.

Stage 2 excludes:

- old- or new-schema CSV ingestion;
- registration enrichment or any HTTP request;
- `raw-captures` polling or automatic capture ingestion;
- `apiLive` and `apiLiveDelayed` assignment;
- missing-archive reconstruction;
- source replacement after a completed import;
- exports, reports, website integration, and deployment scheduling.

## Command-line contract

Add this command:

```text
adcom-archive ingest-json INPUT [--capture-timing on-time] [--dry-run]
```

`INPUT` is required and may be one regular file or one directory.

With no timing option:

```text
ingestMethod = apiJsonIngestDelayed
customDataAccepted = 0
```

With `--capture-timing on-time`:

```text
ingestMethod = apiJsonIngest
customDataAccepted = 1
```

`on-time` is the only accepted value. There is intentionally no explicit
`delayed` value because delayed handling is the safe default. Directory names
do not change classification automatically.

`--dry-run` performs file discovery, hashing, parsing, normalization, staging
validation, and conflict checks without changing any persistent database row.
It makes no API request.

Examples for the one-time import:

```bash
.venv/bin/adcom-archive ingest-json \
  ~/Code/AdCom/leaderboard-data/import-json \
  --dry-run

.venv/bin/adcom-archive ingest-json \
  ~/Code/AdCom/leaderboard-data/import-json-live \
  --capture-timing on-time \
  --dry-run
```

Remove `--dry-run` only after the corresponding validation succeeds.

## Input discovery

For a single-file input:

- the path must exist;
- it must be a regular file, not a directory or symlink;
- its name must end in `.json` or `.json.gz`.

For a directory input:

- scan only its immediate children;
- do not recurse;
- warn and skip visible symlinks;
- ignore dotfiles;
- accept regular `.json` and `.json.gz` files;
- warn and skip any other visible regular or nonregular file;
- ignore immediate child directories without scanning them;
- process accepted files in filename order.

An empty input directory is an error.

Historical import filenames have exactly one of these forms:

```text
{lteGuid}.json
{lteGuid}.json.gz
```

After removing the supported suffix, the remaining filename is the LTE GUID.
It must match one existing schedule row exactly. Timestamped live-capture names
belong to the later automatic capture workflow and are outside Stage 2.

If one selected directory contains duplicate candidates for the same filename
LTE GUID, including both `.json` and `.json.gz` forms, reject every candidate
for that GUID, emit a warning naming their paths, count each as a failed file,
and continue with unrelated LTEs.

The importer must resolve and store an absolute artifact path. It must not copy,
rename, decompress, recompress, or otherwise rewrite the selected source.

## File containers and provenance

Plain JSON is UTF-8 text. Gzip input must contain one UTF-8 JSON document.
Container selection is based on the complete suffix, not content guessing.

Calculate SHA-256 over the exact stored file bytes:

- plain input hashes the JSON file bytes;
- gzip input hashes the gzip file bytes, not its decompressed representation.

Capture file identity, size, and nanosecond mtime before reading. Abort if any
changes before parsing and validation finish or immediately before the
canonical merge. `playerObservedAt` is the source file mtime, converted to UTC
by truncating nanoseconds to ordinary six-digit Python microseconds.
Every player imported from one artifact receives the same `playerObservedAt`.

The mtime is a provenance proxy, not proof of the original API response time.

## Required response shape

The root must be an object satisfying:

```text
project = "adcom"
status = "ok"
error = null
resultMap = object
```

The authoritative ranked array is:

```text
resultMap.results.rootResults.topResults.rankedEntry
```

It must be a nonempty array. Each entry must contain:

```text
leaderboardGuid
playerId
position.position
position.count
score
rankedScore
```

Every `leaderboardGuid` must equal the filename LTE GUID.

Resolved player metadata is read from:

```text
resultMap.resolvedPlayers.objectArray
```

It must be an array. Resolved records join to ranked entries by `playerId`.
Resolved-player ordering has no meaning and must not be compared positionally
with the ranked array.

The importer deliberately ignores these response sections and fields:

- root offset results;
- segment results;
- ranked-entry `segmentId`, `teamId`, and `originalTeamId`;
- resolved-player `guid`, `identifiers`, `images`, and `project`;
- top-level `data`, which is not required for this multi-player response.

Initial JSON segment data is not canonical. Registration enrichment will later
provide the authoritative segment ID.

## Ranked-entry validation

For each ranked entry:

- `playerId` is a nonempty string;
- `position.position` is a non-boolean integer greater than or equal to zero;
- `position.count` is a positive non-boolean integer greater than the position;
- `score` and `rankedScore` are finite numbers, with booleans rejected;
- player IDs are unique within the LTE;
- positions are unique within the LTE;
- every reported count is identical;
- the common count equals the ranked-entry array length;
- the complete position set is `0` through `count - 1`;
- ascending position agrees with descending `rankedScore`, allowing exact ties.

The ranked array remains authoritative even when resolved player metadata is
missing or sparse.

## Resolved-player handling

Resolved records must have unique, nonempty `playerId` values. They may be
missing for ranked players. A resolved ID that is not present in the ranked
population is an error.

Join by `playerId` using ranked entries as the left side. Never inner-join and
never discard a ranked player because metadata is missing.

Mapping for a present resolved record:

```text
playermetaSequence       <- sequence; 0 or null normalizes to null
playermetaAuditCreated   <- audit.created
playermetaAuditUpdated   <- audit.updated
```

Positive sequence values are stored as integers. Negative, boolean, string, or
other sequence values are errors. Audit timestamps may be null; non-null values
must parse as aware timestamps and normalize through the existing timestamp
helper. Backend fractional precision beyond Python microseconds is simply
discarded. Do not preserve or synthesize a seventh fractional digit.

Missing or null `sequence` normalizes to null. Missing or null `audit`
normalizes both audit fields to null, and either timestamp may independently be
missing or null. A present non-null audit container must be an object, and a
present non-null audit timestamp must still be a valid aware timestamp.

When no resolved record exists, all playermeta fields are null.

### Custom data

For delayed ingestion (`apiJsonIngestDelayed`):

```text
customDataAccepted               = 0
playermetaCustomDataAvatarId     = null
playermetaCustomDataLteRank      = null
```

Do not persist delayed custom data, even when present in the source.
Delayed ingestion does not validate the ignored custom-data container or its
fields.

For explicitly on-time ingestion (`apiJsonIngest`):

```text
customDataAccepted               = 1
playermetaCustomDataAvatarId     <- customData.avatarId
playermetaCustomDataLteRank      <- customData.lteRank
```

The `customData` container may be absent or null. If present and non-null, it
must be an object. The two custom fields may independently be null or absent. A
non-null avatar ID must be a string. A non-null LTE rank must be an integer and
not a boolean. Invalid non-null types fail the file. Eligibility is represented
by `customDataAccepted = 1` even when the resolved record, container, or custom
fields are missing.

## Canonical row mapping

Each ranked entry produces exactly one `lte_player` row:

```text
lteKey                           <- existing schedule row
playerId                         <- ranked entry playerId
position                         <- position.position
playerCount                      <- position.count
score                            <- score
rankedScore                      <- rankedScore

playermetaSequence               <- resolved record or null
playermetaAuditCreated           <- resolved record or null
playermetaAuditUpdated           <- resolved record or null
playerObservedAt                 <- source file mtime in canonical UTC text

playermetaCustomDataAvatarId     <- accepted custom data or null
playermetaCustomDataLteRank      <- accepted custom data or null
customDataAccepted               <- 0 or 1 according to classification

lteRegistrationCreated          = null
lteRegistrationUpdated          = null
segmentId                        = null
segmentCategory                  = null
segmentNumber                    = null
segmentPositionReported          = null
lteRegistrationStatus           = 0
lteRegistrationObservedAt       = null
```

Cast accepted numeric scores to finite Python floats before SQLite insertion.
Do not alter the ranked score, manufacture a tie-breaker, or round it for
storage.

## Parser and memory behavior

Process one source file at a time. Never load the entire multi-file corpus into
memory. Loading one full response document is acceptable for Stage 2; database
insertion must still yield and insert bounded row batches using an internal
constant rather than an environment or CLI tuning option.

Do not add pandas. Prefer the standard library `json` and `gzip` modules.

Suggested organization:

```text
src/adcom_archive/parsers/full_json.py
src/adcom_archive/jobs/import_json.py
```

The parser converts one artifact into typed source/canonical records and has no
database or CLI responsibilities. The job owns discovery, hashing, process
state, staging, validation, and merging. `cli.py` only defines arguments,
invokes the job, and formats results.

## Database process lifecycle

Each file is an independent LTE job. A failure in one directory entry must not
roll back a previously completed different LTE.

### Precondition checks

Before changing persistent state:

1. Resolve the filename GUID to exactly one `lte` row.
2. Reject `unused` and non-JSON ingestion methods.
3. Resolve the absolute path, capture stat metadata, and calculate SHA-256.
4. Determine `apiJsonIngest` or `apiJsonIngestDelayed` from the command.
5. Apply the idempotency and conflict rules below.

### Starting or resuming

For a new run, atomically set:

```text
ingestMethod                 = selected JSON method
ingestFilePath               = absolute input path
ingestFileSha256             = exact-file SHA-256
ingestProcessStatus          = inProgress
ingestProcessDateStart       = current UTC time
ingestProcessDateFinish      = null
ingestProcessLastError       = null
```

Commit this state before lengthy parsing so an interruption is visible.

If a prior run is `inProgress`, resume only when method, path, and hash match.
Preserve the original process start. Temporary staging is disposable and may be
rebuilt from the beginning.

If a prior run is `error`, an explicit rerun may start again. Replace its start,
path, and hash; clear the finish, preserve the historical error, and enter
`inProgress`.
Invoking the command again is the explicit retry; no separate retry option is
required.

### Staging and validation

Use a connection-local temporary staging table shaped for the Stage 2 canonical
columns. Insert bounded batches. Run complete-LTE validation against staging,
including all source checks and applicable final table constraints.

No `lte_player` row may become visible before the complete staged LTE passes.

### Atomic success

In one `BEGIN IMMEDIATE` transaction:

1. Assert that the LTE still has the expected method, path, hash, and
   `inProgress` state.
2. Assert that no canonical player rows already exist for this incomplete LTE.
3. Insert the complete staged population into `lte_player`.
4. Set `ingestProcessStatus = complete`.
5. Set `ingestProcessDateFinish` to current UTC time.
6. Preserve `ingestProcessLastError` as historical diagnostic context.
7. Commit.

Leave all enrichment fields null. JSON registration enrichment is a later
stage.

### Terminal failure

On parsing, normalization, staging, validation, or merge failure:

- roll back the active staging/merge transaction;
- leave any previously canonical player population unchanged;
- when the LTE row and artifact are identifiable, set process status to
  `error`, set finish, and store a concise terminal error;
- emit detailed structured diagnostics to standard error;
- never store a token, API origin, or response body in the database error.

The terminal-error update must be conditional on the LTE still having the same
method, path, hash, and `inProgress` state. It must not overwrite a state that
another operation has advanced to `complete`.

An invalid filename or unknown LTE has no safe row on which to record process
state; report it only in command output/logs.

## Idempotency and conflicts

For an LTE already marked `complete`:

- same method and same SHA-256: return a no-op without changing timestamps,
  player rows, artifact path, or status;
- different method or different SHA-256: refuse with a conflict and leave the
  database unchanged.

The same content at a new path does not rewrite stored provenance during a
no-op. Source replacement is outside Stage 2.

A real same-hash no-op may return after hashing and conflict checks without
parsing. A dry-run must still parse, normalize, stage, and validate a matching
completed artifact before reporting `noOp`; it changes no persistent status or
timestamp.

If canonical player rows exist while the LTE is not complete, treat that as an
integrity error rather than deleting or repairing them automatically.

## Directory-run behavior

Process files in deterministic filename order. Continue to later files after a
file-level error so a long initial run reports all problems and safely commits
independent successes.

Exit status:

- `0` when every selected file validates/imports or is a valid same-hash no-op;
- `1` when any file fails validation, conflicts, or cannot be ingested;
- `2` for command/configuration errors, consistent with existing CLI behavior.

The final stdout JSON summary must include these scalar fields and one array:

```text
event
dryRun
captureTiming
filesDiscovered
filesSucceeded
filesNoOp
filesFailed
playersValidated
playersInserted
results[]
```

`event` is `json_ingest_complete`; `captureTiming` is `delayed` or `on-time`.
All `files*` and `players*` fields are integer counters. `results` is the only
array. The counter invariants are:

```text
filesDiscovered = filesSucceeded + filesNoOp + filesFailed
len(results) = filesDiscovered
```

`filesDiscovered` counts supported candidates, including duplicate candidates,
but not warned-and-skipped unsupported entries. `filesSucceeded` counts
`imported` results on a real run or `validated` results on a dry-run.
`playersValidated` counts rows that completed staging validation; a real no-op
does not add to it, while a validated dry-run no-op does. `playersInserted`
counts only committed canonical rows and is always zero on dry-run.

Each result is one object with scalar-or-null fields `lteGuid`, `artifactPath`,
`method`, `outcome`, `playerCount`, `resolvedPlayerCount`,
`missingResolvedPlayerCount`, and `error`. Outcomes are exactly `imported`,
`validated`, `noOp`, and `failed`. A real no-op reads `playerCount` from the
canonical table and may leave both resolved-player counts null because it does
not reparse the artifact. Do not emit every player.

Example dry-run summary:

```json
{
  "event": "json_ingest_complete",
  "dryRun": true,
  "captureTiming": "delayed",
  "filesDiscovered": 1,
  "filesSucceeded": 1,
  "filesNoOp": 0,
  "filesFailed": 0,
  "playersValidated": 120,
  "playersInserted": 0,
  "results": [
    {
      "lteGuid": "SANITIZED-LTE-GUID",
      "artifactPath": "/absolute/path/SANITIZED-LTE-GUID.json.gz",
      "method": "apiJsonIngestDelayed",
      "outcome": "validated",
      "playerCount": 120,
      "resolvedPlayerCount": 118,
      "missingResolvedPlayerCount": 2,
      "error": null
    }
  ]
}
```

## Required offline tests

Create small sanitized fixtures containing no real player IDs, tokens, or API
origins. Generate gzip variants inside temporary test directories rather than
depending on private files.

### Discovery and CLI

- one plain file;
- one gzip file;
- directory order is deterministic;
- dotfiles are ignored;
- nested directories are not scanned;
- symlinks and unsupported visible files are warned and skipped;
- duplicate candidates for one LTE are both rejected without stopping other LTEs;
- empty directory is rejected;
- missing input is rejected;
- help requires no `.env`;
- dry-run writes nothing.

### Container and response validation

- plain and gzip forms produce identical canonical rows;
- corrupt gzip, invalid UTF-8, and invalid JSON fail cleanly;
- wrong project/status/error shape fails;
- missing or empty ranked array fails;
- filename GUID, schedule GUID, and every ranked `leaderboardGuid` must agree.

### Ranked entries

- valid complete population;
- duplicate player ID;
- duplicate, negative, missing, or non-integer position;
- inconsistent player counts;
- count/array-length disagreement;
- position gap;
- non-finite or nonnumeric score;
- ranked-score ordering conflict;
- exact ranked-score ties are accepted.

### Resolved players and normalization

- resolved array order differs from ranked order;
- missing resolved player is retained through the left join;
- duplicate resolved player fails;
- extra resolved player fails;
- sequence zero becomes null;
- positive sequence is retained;
- invalid sequence fails;
- null audit fields are accepted;
- aware timestamps normalize to UTC with six microseconds;
- a seventh fractional digit is discarded, not preserved or synthesized.

### Timing and custom data

- omitted timing selects `apiJsonIngestDelayed`;
- explicit on-time selects `apiJsonIngest`;
- delayed mode forces both custom fields null and accepted flag false;
- on-time mode retains valid custom values and sets accepted flag true;
- on-time missing custom data still sets accepted flag true with null values;
- invalid non-null on-time custom-data containers or avatar/rank types fail.

### Database lifecycle

- successful import creates one row per ranked player;
- method, path, hash, status, and timestamps are correct;
- registration/enrichment fields remain unprocessed/null;
- complete merge is atomic;
- parser or validation failure creates no player rows and records `error`;
- same-hash completed rerun is a no-op;
- changed-hash completed rerun is refused;
- crashed matching `inProgress` work resumes without replacing its start;
- an explicit retry of `error` starts a new run;
- one bad directory file does not roll back successful independent files;
- `PRAGMA foreign_key_check` and `PRAGMA integrity_check` pass.

## Private-corpus acceptance run

Private data must remain outside Git. Do not hard-code the user's absolute
filesystem paths in committed tests.

Current selected corpus baseline:

| Selection | Files | Expected ranked rows | Method |
|---|---:|---:|---|
| `import-json` | 64 | 2,713,870 | `apiJsonIngestDelayed` |
| `import-json-live` | 2 | 64,520 | `apiJsonIngest` |
| Total | 66 | 2,778,390 | mixed as above |

Acceptance procedure:

1. Make a SQLite-safe disposable copy of the synchronized database.
2. Point a temporary project-root `.env` at that copy without exposing secrets.
3. Run delayed-directory dry-run and require 64 successes.
4. Run on-time-directory dry-run and require 2 successes.
5. Run both real imports against the disposable database.
6. Require 66 completed LTEs and exactly 2,778,390 `lte_player` rows.
7. Require 2,713,870 rows with `customDataAccepted = 0` and 64,520 with
   `customDataAccepted = 1`.
8. Require all delayed custom avatar/rank fields to be null.
9. Require all 66 imported LTEs to retain an absolute path and matching SHA-256.
10. Rerun both commands and require 66 no-ops with no row or timestamp changes.
11. Run `db-check --verify-artifacts` while the private inputs remain at their
    recorded local paths.
12. Run foreign-key and integrity checks.

The private corpus is an acceptance test, not a committed unit-test dependency.

## Definition of done

Stage 2 is done only when:

- all required offline tests pass;
- the existing Stage 0 and Stage 1 tests still pass;
- `git diff --check` passes;
- the package includes any new parser/job modules;
- no private artifact, player ID, token, or real API origin is trackable;
- both private-directory dry-runs pass;
- the disposable full import produces the exact baseline row counts;
- idempotent reruns are verified;
- database integrity and artifact verification pass;
- user-facing documentation shows the final command examples and expected
  output.

Do not begin CSV parsing or registration enrichment as part of Stage 2.
