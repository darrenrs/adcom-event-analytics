# Stage 3: CSV Ingestion Proposal

Status: Implemented; private dry-run accepted, operator import pending

Stage 3 implements the fast, file-based ingestion paths for the historical old-
and new-schema CSV exports. This document is the accepted implementation
handoff. Canonical field semantics remain in `docs/schema.md`; this document's
Stage 3 command and workflow details control CSV ingestion.

## Objective

Stage 3 must ingest the explicitly selected historical CSV artifacts into the
existing `lte` and `lte_player` tables safely, deterministically, and one LTE at
a time. It must auto-detect the two known schemas from their exact headers,
preserve the known incompleteness of old-schema exports, and recognize the
new-schema exports as complete and registration-processed.

Stage 3 is only the fast CSV ingestion phase. It makes no HTTP request. Old-CSV
registration enrichment remains a later stage.

## Observed private-corpus baseline

Private data remains outside Git and must not become a committed test
dependency. Aggregate inspection of the current curated `max` selection found:

| Schema | Files | Expected rows | Schedule state |
|---|---:|---:|---|
| New CSV | 173 | 15,611,474 | Existing, unclassified LTEs |
| Old CSV | 34 | 3,720,320 | Existing, unclassified LTEs |
| Total | 207 | 19,331,794 | Existing, unclassified LTEs |

All 207 filenames are exact schedule LTE GUIDs. They select `lteKey` values from
7 through 215; two LTEs in that numeric span have no selected CSV artifact and
remain work for the later missing-archive process.

Known old-schema characteristics:

- eleven files have 242 total omitted global positions;
- 828 rows have sparse GUID/audit metadata, while their ranked result remains
  usable;
- one file serializes integer-semantic global positions and trophies with a
  `.0` suffix;
- reported segment positions can contain duplicates, gaps, and backend
  inconsistencies and remain diagnostic only.

These aggregate values are acceptance baselines, not constants for parser
behavior.

## Dependencies and starting state

Stage 3 builds on Stages 1 and 2:

- project-root `.env` loading and `ADCOM_DATABASE_PATH` validation;
- schema migrations through version 2;
- synchronized schedule rows and stable `lteKey` assignment;
- timestamp and segment normalization;
- exact-file SHA-256 and artifact verification;
- deterministic input discovery;
- temporary SQLite staging and bounded batch insertion;
- durable process lifecycle, per-LTE atomic merges, and idempotent reruns;
- structured warnings, failures, and final summaries.

The schedule must already be synchronized. CSV ingestion never creates an LTE
from a filename or row. Every selected filename GUID must match one existing
`lte.lteGuid`.

Stage 3 should first extract the narrow reusable file-artifact lifecycle from
the Stage 2 JSON job without changing accepted JSON behavior. This shared layer
is deliberately not a universal ingestion pipeline: the later
`missingArchived` method has no artifact or fast process and commits discovered
players incrementally. JSON regression tests must pass after the refactor.

No new environment variables are required.

## Scope

Stage 3 includes:

- exact-header old/new schema detection;
- plain UTF-8 CSV input, with an optional UTF-8 BOM accepted;
- one-file and nonrecursive directory input;
- streaming row parsing without pandas;
- source-specific normalization and validation;
- dry-run validation;
- exact artifact provenance and mtime observation proxies;
- temporary SQLite staging and bounded inserts;
- per-LTE atomic canonical merges;
- durable process errors and resumable retries;
- idempotent completed reruns;
- structured summaries, offline fixtures, and private-corpus acceptance.

Stage 3 excludes:

- gzip-wrapped CSV unless deliberately added before implementation;
- JSON changes other than safe lifecycle refactoring;
- registration enrichment or any HTTP request;
- missing-archive reconstruction;
- source replacement after a completed import;
- automatic scanning of historical source trees;
- reports, exports, continual capture, and deployment work.

## Command-line contract

Add one command:

```text
adcom-archive ingest-csv INPUT [--dry-run]
```

`INPUT` is required and may be one regular `.csv` file or one directory. The
schema is selected from the exact header, not a command option or directory
name:

```text
old header -> ingestMethod = csvOldSchema
new header -> ingestMethod = csvNewSchema
```

There is intentionally no `--schema` option. The two known headers are
unambiguous, and explicit header detection prevents an operator from assigning
the wrong method.

`--dry-run` performs discovery, hashing, header detection, parsing,
normalization, staging validation, and conflict checks without changing any
persistent database row. It makes no API request.

Example:

```bash
PYTHONPATH=src .venv/bin/adcom-archive ingest-csv \
  PATH_TO_SELECTED_CSV_DIRECTORY \
  --dry-run
```

Remove `--dry-run` only after validation succeeds against the intended
database. Implementation and automated acceptance may run fixtures and private
dry-runs, but the operator runs the real private-corpus import. The
implementation handoff must print or document the exact non-dry-run command
rather than executing it on the operator's behalf.

## Input discovery

Discovery follows Stage 2 where applicable.

For a single-file input:

- the path must exist;
- it must be a regular file and not a symlink;
- its filename must be exactly `{lteGuid}.csv`.

For a directory input:

- scan only immediate children in filename order;
- ignore dotfiles and child directories;
- warn and skip visible symlinks, nonregular entries, and unsupported files;
- accept only regular lowercase `.csv` files;
- interpret the filename stem as the exact LTE GUID.

Warned-and-skipped unsupported entries do not count as discovered files. An
input directory with no supported candidates is a command error.

If future filename variants such as `{lteGuid}_dp.csv` are accepted, normalize
them explicitly and reject every duplicate candidate for one LTE while
continuing with unrelated LTEs. Under the proposed curated-input contract,
suffix variants are not accepted.

Resolve and retain the absolute artifact path. Do not copy, rename, or rewrite
the source artifact.

## CSV container and lexical rules

- Decode as `utf-8-sig`, accepting UTF-8 with or without one leading BOM.
- Use the standard-library `csv` module with normal CSV quoting and newline
  handling.
- Require one header and at least one data row.
- Require every data record to have exactly the header's field count.
- Reject blank records inside the data.
- Do not trim field whitespace implicitly.
- Treat an empty optional field as null.
- Reject invalid UTF-8, NUL data, malformed quoting, and unknown headers with a
  bounded file-level error.

Hash the exact stored file bytes, including any BOM, newline convention, and
quoting differences. Capture file identity, size, and nanosecond mtime before
reading; reject the file if any changes before validation finishes or
immediately before merge.

`playerObservedAt` is the file mtime truncated to microseconds and normalized to
canonical UTC text. Every row from one artifact receives the same value.

Numeric fields are parsed from their complete text using `decimal.Decimal` or
an equivalently strict standard-library conversion:

- reject blank required numbers, NaN, infinity, and outer whitespace;
- integer-semantic fields must have an exact integral value;
- accept integral decimal spellings such as `1.0`, which occur in one known
  old-schema artifact;
- reject a nonintegral value for an integer-semantic field;
- convert canonical `score` and `rankedScore` to finite Python floats before
  SQLite insertion.

## Exact schema detection

### Old-schema header

The complete ordered header must be:

```text
demographics.playFabId
demographics.guid
demographics.dateUpdated
demographics.dateCreated
demographics.ordinal
leaderboard_global.position
leaderboard_global.trophies
leaderboard_global.tiebreaker
leaderboard_segment.position
leaderboard_segment.segmentId
```

### New-schema header

The complete ordered header must be:

```text
playerId
playerGuid
playerSequence
auditCreated
auditUpdated
rank
playerCount
trophies
tiebreaker
divisionRank
divisionId
divisionType
divisionSuffix
eventPlayerGuid
dateJoined
dateUpdated
```

Unknown, reordered, missing, or additional columns fail the file. Ignored
columns remain required in the header so a new exporter shape cannot be
silently mistaken for a known schema.

## Shared row rules

- Player ID is a nonempty string, has no leading or trailing whitespace, and is
  unique within the LTE. Reject surrounding whitespace rather than trimming or
  changing player identity.
- The filename LTE GUID is authoritative; neither CSV schema contains an LTE
  GUID column.
- Source ranks are one-based and canonical positions are zero-based.
- Global positions must be positive, unique, and preserve source gaps where the
  schema permits them.
- `trophies` and `tiebreaker` are finite numbers.
- `score = trophies`.
- `rankedScore = trophies + tiebreaker`, calculated before conversion to the
  canonical SQLite `REAL` value.
- Ascending global position must agree with descending canonical ranked score,
  allowing exact ties. Perform this ingestion-time validation with the exact
  finite decimal source values before converting them to SQLite `REAL`.
- A missing or zero sequence normalizes to null; a positive integral sequence
  is retained; negative or nonintegral values fail.
- Custom data is unavailable: set `customDataAccepted = 0` and both custom
  fields to null.
- GUID columns not represented in the canonical schema are ignored.

## Timestamp rules

Old-schema audit timestamps retain the backend `T`/`Z` form. Empty audit fields
normalize to null; nonempty values must be aware timestamps accepted by the
canonical timestamp helper.

The new exporter deliberately converted backend UTC timestamps from
`YYYY-MM-DDTHH:MM:SS...Z` to naive-looking `YYYY-MM-DD HH:MM:SS...` text by
removing `T` and `Z`. For new-schema fields only:

- accept that exporter format as UTC, not local time;
- also accept an explicitly aware backend timestamp if encountered;
- normalize both forms to canonical UTC with six microseconds;
- reject other naive timestamp forms rather than changing the shared timestamp
  helper's global aware-only rule.

The applicable fields are `auditCreated`, `auditUpdated`, `dateJoined`, and
`dateUpdated`. Optional audit values may be empty. Registration timestamps in a
valid new-schema row may be empty only if the source genuinely recorded them as
missing; the row is still terminally processed because new CSV has no later
enrichment phase.

## Old-schema mapping and validation

Mapping:

```text
playerId                         <- demographics.playFabId
position                         <- leaderboard_global.position - 1
playerCount                      <- maximum leaderboard_global.position in the LTE
score                            <- leaderboard_global.trophies
rankedScore                      <- trophies + tiebreaker

playermetaSequence               <- demographics.ordinal
playermetaAuditCreated           <- demographics.dateCreated or null
playermetaAuditUpdated           <- demographics.dateUpdated or null
playerObservedAt                 <- file mtime proxy
playermetaCustomDataAvatarId     = null
playermetaCustomDataLteRank      = null
customDataAccepted               = 0

lteRegistrationCreated           = null
lteRegistrationUpdated           = null
segmentId                        <- normalized leaderboard_segment.segmentId
segmentCategory                  <- parsed from segmentId and lteName
segmentNumber                    <- parsed from segmentId
segmentPositionReported          <- leaderboard_segment.position - 1
lteRegistrationStatus            = 0
lteRegistrationObservedAt        = null
```

`demographics.guid` is ignored. Missing GUID/audit metadata does not discard a
ranked player. If either audit value is empty, store that field as null.

Old CSV is intentionally near-complete:

- position gaps are accepted and preserved;
- duplicate player IDs or duplicate positions fail;
- infer one uniform `playerCount` for the LTE from the maximum observed
  one-based `leaderboard_global.position`; this is the best available historical
  population observation and may be approximate if trailing players are absent;
- report `maximum position + 1 - row count` as the source position-gap count;
- validate ranked-score ordering across the observed rows despite gaps.

Reported segment position is diagnostic. Normalize sentinel segment IDs through
the existing segment helper. If a segment ID normalizes to null, store
`segmentPositionReported` as null as well; otherwise its source value must be a
positive integral one-based rank before subtracting one.

Old CSV leaves every player ready for later registration enrichment and leaves
all LTE-level enrichment fields null.

## New-schema mapping and validation

Mapping:

```text
playerId                         <- playerId
position                         <- rank - 1
playerCount                      <- playerCount
score                            <- trophies
rankedScore                      <- trophies + tiebreaker

playermetaSequence               <- playerSequence
playermetaAuditCreated           <- auditCreated or null
playermetaAuditUpdated           <- auditUpdated or null
playerObservedAt                 <- file mtime proxy
playermetaCustomDataAvatarId     = null
playermetaCustomDataLteRank      = null
customDataAccepted               = 0

lteRegistrationCreated           <- dateJoined or null
lteRegistrationUpdated           <- dateUpdated or null
segmentId                        <- normalized divisionId
segmentCategory                  <- parsed from segmentId and lteName
segmentNumber                    <- parsed from segmentId
segmentPositionReported          <- normalized divisionRank - 1
lteRegistrationStatus            = 1
lteRegistrationObservedAt        <- file mtime proxy
```

`playerGuid`, `eventPlayerGuid`, `divisionType`, and `divisionSuffix` are
ignored. Category and number are always derived from the raw normalized
`divisionId`, never trusted from redundant exporter columns.

New CSV represents a complete global population:

- all `playerCount` values must be identical;
- the common count must equal the data-row count;
- positions must be exactly `0` through `playerCount - 1` after normalization;
- duplicate players or positions fail.

The exporter uses `divisionRank = 0` for `NO DIVISION`. Normalize an empty or
sentinel `divisionId` to null and store its reported position as null. A
non-sentinel division requires a positive integral `divisionRank`, which is
converted to zero-based. Other segment-position duplicates and gaps remain
accepted diagnostic observations.

New CSV performs no later enrichment. All LTE-level enrichment fields remain
null, as required by the schema.

Stage 3 stores normalized `divisionRank` only in the diagnostic
`segmentPositionReported` field. It does not materialize the analytical segment
position. Queries and reports derive that value from the current canonical
global `position` ordering within each non-null `segmentId`, as specified in
`docs/schema.md`.

## Parser and memory behavior

Process one artifact at a time and stream data rows. Do not load an entire CSV
or multi-file corpus into Python memory. Insert canonical rows into a
connection-local temporary staging table in bounded batches using an internal
constant.

The staging table, not Python sets proportional to the full file, enforces and
checks whole-LTE uniqueness, position coverage, player counts, ordering, null
rules, and applicable final-table constraints.

Do not add pandas. Suggested modules:

```text
src/adcom_archive/parsers/csv_old.py
src/adcom_archive/parsers/csv_new.py
src/adcom_archive/jobs/import_csv.py
```

Shared lexical helpers may live in a small CSV parser utility. Reusable exact-
artifact inspection, file-process state transitions, conflict checks, and
conditional terminal-error handling should be extracted only where JSON and
CSV semantics genuinely agree. Source-specific staging tables, whole-LTE
validation, and column mappings remain owned by their importers.

Canonical database writes should expose smaller method-aware operations rather
than one generic ingestion callback:

- file import atomically inserts one validated, complete staged LTE population;
- registration enrichment updates one existing participant's registration
  fields and progress;
- `missingArchived` idempotently inserts or verifies one positively discovered
  participant, then advances its disposable candidate checkpoint.

Those operations may share canonical row types, normalization helpers,
method-ownership guards, and low-level SQL utilities. They must not share an
artifact lifecycle or transaction size: file imports commit by LTE, while
missing-archive reconstruction must checkpoint and commit incrementally by
candidate or small batch. Because the canonical and checkpoint databases are
separate, recovery must tolerate a crash between those commits: on restart, an
existing matching canonical participant completes the checkpoint instead of
being treated as a duplicate conflict.

## Database lifecycle and idempotency

Each file is one independent LTE job. Follow the accepted Stage 2 lifecycle:

1. Resolve filename GUID to one existing LTE.
2. Resolve absolute path, inspect exact header, capture stat metadata, and hash
   exact bytes.
3. Select the CSV method from the header.
4. Reject `unused`, an incompatible existing method, or existing canonical rows
   on an incomplete LTE.
5. Apply completed/in-progress/error conflict rules.
6. For a real new/retry run, commit `inProgress` state before parsing the body.
7. Stream into temporary staging and run complete source-specific validation.
8. In one `BEGIN IMMEDIATE`, reassert artifact/process state, assert no canonical
   population exists, insert the staged LTE, and mark the process complete.

Starting state fields are:

```text
ingestMethod                 = detected csvOldSchema or csvNewSchema
ingestFilePath               = absolute selected path
ingestFileSha256             = exact-file SHA-256
ingestProcessStatus          = inProgress
ingestProcessDateStart       = current UTC
ingestProcessDateFinish      = null
ingestProcessLastError       = null
```

The null error is for a first attempt. An explicit retry preserves the most
recent process error while clearing the prior finish timestamp.

On terminal parsing, validation, or merge failure, conditionally mark the same
matching `inProgress` row as `error`; never overwrite a concurrently advanced
state. An unknown LTE or invalid filename has no safe row for durable status.

For a completed LTE:

- same detected method and exact SHA-256 is a no-op;
- different method or exact SHA-256 is a conflict;
- artifact path and process timestamps are unchanged on no-op;
- source replacement is outside Stage 3.

A real no-op may stop after hashing/header/conflict checks. A dry-run reparses
and validates a matching completed artifact before reporting `noOp`, without
persistent writes.

## Directory behavior and summary

Continue after file-level failures and commit independent successes. Exit codes
match Stage 2:

- `0`: every supported candidate imported, validated, or no-op;
- `1`: at least one supported candidate failed or conflicted;
- `2`: command/configuration/input-selection error.

Final stdout is one JSON object:

```text
event = csv_ingest_complete
dryRun
filesDiscovered
filesSucceeded
filesNoOp
filesFailed
rowsValidated
rowsInserted
results[]
```

The only array is `results`. Counter invariants are:

```text
filesDiscovered = filesSucceeded + filesNoOp + filesFailed
len(results) = filesDiscovered
```

Each result contains scalar-or-null fields:

```text
lteGuid
artifactPath
method
outcome                 # imported, validated, noOp, failed
rowCount
positionGapCount
nullPlayermetaCount
error
```

`rowsValidated` counts rows that completed staging validation. A real no-op does
not contribute; a fully validated dry-run no-op does. `rowsInserted` counts only
committed canonical rows and is zero on dry-run. Warnings and detailed failures
are structured bounded records on standard error and never include CSV row
bodies or player IDs unless a specific player-level diagnostic is required.

## Required offline tests

Use small sanitized fixtures with no real player IDs or API origins.

### Discovery and schema detection

- old and new single files;
- mixed-schema directory in filename order;
- optional UTF-8 BOM;
- exact accepted headers;
- reordered, missing, extra, duplicate, and unknown columns fail;
- missing input, empty directory, invalid filename, symlink, dotfile, child
  directory, and unsupported-file behavior;
- help requires no `.env`;
- no API configuration is required.

### CSV syntax and lexical parsing

- quoted fields and both normal newline conventions;
- invalid UTF-8, NUL, malformed quoting, wrong-width row, and blank data row;
- empty optional field becomes null;
- finite integer/decimal numeric forms;
- integral `.0` accepted for integer-semantic old fields;
- nonintegral integer, NaN, infinity, blank required number, and outer whitespace
  fail.

### Shared validation

- duplicate and empty player ID;
- duplicate, zero, negative, and invalid global position;
- descending ranked-score ordering and exact ties;
- sequence zero/null normalization and invalid sequence;
- custom fields always null with accepted flag false;
- file-mtime microsecond truncation;
- source mutation during validation fails.

### Old schema

- complete observed population;
- accepted global position gaps with `playerCount` inferred from the maximum
  observed global rank;
- source-gap count calculation;
- sparse GUID/audit fields retain the ranked row;
- aware audit timestamp normalization and invalid timestamp;
- segment parsing, sentinel normalization, and reported-position preservation;
- registration fields unprocessed/null.

### New schema

- complete positions and consistent `playerCount`;
- count mismatch, position gap, and inconsistent counts fail;
- exporter-naive UTC and aware timestamp normalization;
- registration timestamps, processed flag, and observed-at mapping;
- `NO DIVISION` plus rank zero normalizes both canonical fields to null;
- non-sentinel division plus positive rank maps and parses;
- redundant division/GUID columns do not control canonical fields;
- LTE-level enrichment remains not applicable/null.

### Lifecycle

- dry-run changes no persistent row;
- successful merge inserts exactly one row per CSV data row;
- method/path/hash/status/timestamps are correct;
- parser/validation failure inserts no canonical rows and records `error`;
- matching `inProgress` resumes while preserving its start;
- `error` retry starts a new run;
- same-hash complete rerun is a no-op;
- changed hash or method conflicts without modifying canonical rows;
- one bad file does not roll back other LTEs;
- JSON ingestion regression suite passes after shared-code refactoring;
- foreign-key and integrity checks pass.

## Private-corpus acceptance

Run only against a SQLite-safe disposable copy of the synchronized database
containing the accepted Stage 2 imports.

1. Dry-run the curated CSV directory and require 207 successful files.
2. Require auto-detection of 173 `csvNewSchema` and 34 `csvOldSchema` files.
3. Give the operator the exact command, and have the operator run the real CSV
   import against the disposable database.
4. Require exactly 19,331,794 inserted rows: 15,611,474 new and 3,720,320 old.
5. Require every new row to have non-null coherent `playerCount`,
   `lteRegistrationStatus = 1`, and non-null
   `lteRegistrationObservedAt`.
6. Require every old row to have the LTE's maximum observed one-based global
   rank as `playerCount`,
   `lteRegistrationStatus = 0`, and null
   `lteRegistrationObservedAt`.
7. Require all CSV rows to have `customDataAccepted = 0` and null custom fields.
8. Require the old selection to retain 242 total global-position gaps without
   fabrication or renumbering.
9. Require all 207 LTEs to retain absolute artifact paths and matching exact
   SHA-256 values.
10. Rerun the command and require 207 no-ops with no row or timestamp changes.
11. Run local `db-check --verify-artifacts` while the selected files remain at
    their recorded paths; run ordinary `db-check` on systems without artifacts.
12. Run foreign-key and SQLite integrity checks.

Dry-run acceptance completed on 2026-08-14. The command detected 173
`csvNewSchema` files and 34 `csvOldSchema` files, validated all 207 without a
failure, and reported exactly 19,331,794 rows with zero rows inserted. The
canonical database retained zero CSV-classified LTEs and no in-progress process
rows afterward. The operator-only non-dry-run step remains intentionally
pending.

## Definition of done

Stage 3 is complete only when:

- the accepted decisions below are implemented as specified;
- all offline Stage 3 and existing regression tests pass;
- `git diff --check` passes;
- parsers stream bounded batches and do not add pandas;
- no private artifact or player ID is trackable;
- the private dry-run identifies the exact expected schema/file/row counts;
- the disposable full import matches every acceptance invariant;
- idempotent reruns and artifact verification pass;
- user-facing command and summary documentation is current.

Do not begin registration enrichment or missing-archive reconstruction as part
of Stage 3.

## Accepted decisions

1. **Authoritative selection.** Treat the curated `max` selection as the only
   Stage 3 corpus and require exact `{lteGuid}.csv` filenames. The CLI accepts
   an explicitly selected file or directory and does not hardcode or require a
   directory literally named `max`. Direct ingestion from `v1`, `v2`, or
   `cheater` is outside the accepted migration.
2. **New-schema timestamp provenance.** Treat the exporter-naive timestamp text
   as UTC because the exporter explicitly removed `T` and `Z` from backend UTC
   values.
3. **CSV containers.** Support plain `.csv` only for Stage 3. The selected
   corpus is already plain CSV.
4. **No-division normalization (accepted).** Convert a new-schema `divisionId`
   sentinel plus `divisionRank = 0` to null ID and null reported position. This
   avoids storing a nonsensical canonical `-1` and matches the exporter
   behavior. A real division requires a positive integral rank; inconsistent
   ID/rank pairs reject the file.
5. **Stage boundary.** Complete fast ingestion for both schemas, but leave all
   ordinary registration enrichment for a later, independent stage. This keeps
   Stage 3 fully offline and makes its 19.3-million-row acceptance
   deterministic. Missing-archive reconstruction remains a separate workflow.
6. **String and numeric precision.** Reject player IDs with surrounding
   whitespace. Validate global ranked-score ordering at ingest time using exact
   finite decimal values before converting stored scores to SQLite `REAL`.

## Concerns

- The curated corpus is approximately 4.5 GB and produces more than 19 million
  canonical rows. Import validation will be I/O-heavy and requires adequate
  space for the destination database, indexes, temporary staging, and bounded
  WAL growth. Commit one LTE at a time and document free-space expectations
  after measuring the disposable acceptance run.
- Stage 2's current orchestration is JSON-specific. Reuse requires a narrow
  file-artifact lifecycle extraction rather than having CSV code call JSON-
  named internals or creating a universal framework that would not fit the
  later incremental `missingArchived` workflow. The JSON test suite is the
  regression boundary.
- File mtime remains only a provenance proxy. Curated copies may have mtimes
  later than the original export, so these observations must not be used for
  hard historical activity exclusions.
