# Implementation Plan

Status: Stages 1-6 implemented; real API canaries remain operator-gated
Last revised: 2026-08-30

This document describes the planned Python organization and delivery order. The canonical data semantics remain in `docs/schema.md`.

## Immediate capture deadline

An LTE ends at `2026-08-13T15:59:00Z`, when no manual backup will be possible. Before broader migration work, implement and deploy a minimal unattended capture utility that:

1. accepts the LTE GUID, anchor player ID, and scheduled capture time;
2. waits or is invoked by a precisely configured systemd timer;
3. requests the full `/results?offset=0&topCount=9999999&resolvePlayers=true` response;
4. authenticates with the `_token` HTTP header sourced from a protected environment variable;
5. records `requestStartedAt` and `responseCompletedAt`;
6. writes the response as gzip to a temporary `.part` file;
7. flushes it and atomically renames it to `{lteGuid}_{responseCompletedAt:YYYYMMDDTHHMMSSZ}.json.gz`;
8. exits successfully only after validating that the JSON contains a nonempty global ranked-entry array;
9. emits a clear nonzero exit status and error log on failure.

One successfully persisted response completes the capture. No comparison snapshot is required. The utility must be test-run on the VPS against an available leaderboard before the deadline. Database insertion is not required for this emergency milestone; the saved response will later be ingested through the normal JSON importer.

## Application organization

```text
leaderboard-archiver/
├── pyproject.toml
├── .env.example
├── docs/
│   ├── schema.md
│   └── implementation.md
├── src/
│   └── adcom_archive/
│       ├── __init__.py
│       ├── cli.py
│       ├── config.py
│       ├── models.py
│       ├── database.py
│       ├── api.py
│       ├── artifacts.py
│       ├── timestamps.py
│       ├── segments.py
│       ├── parsers/
│       │   ├── csv_old.py
│       │   ├── csv_new.py
│       │   └── full_json.py
│       ├── jobs/
│       │   ├── file_ingest.py
│       │   ├── import_json.py
│       │   ├── import_csv.py
│       │   ├── enrich_registration.py
│       │   ├── missing_archive.py
│       │   └── capture_live.py
│       ├── service/
│       │   ├── scheduler.py
│       │   └── capture_service.py
│       └── sql/
│           └── 0001_initial.sql
└── tests/
    └── fixtures/
```

The layout starts compact. Files should be split further only when their responsibilities genuinely become difficult to follow.

### Responsibilities

- `cli.py`: command definitions and presentation only; no ingestion rules.
- `config.py`: validated environment and command-line configuration.
- `models.py`: typed source observations and canonical records.
- `database.py`: connections, transactions, staging, merges, and queries.
- `api.py`: HTTP requests, response timing, and transport-level results.
- `artifacts.py`: filenames, gzip, atomic writes, and SHA-256.
- `timestamps.py`: UTC parsing, normalization, and formatting.
- `segments.py`: segment sentinel normalization and parsing.
- `parsers/`: streaming conversion of the three file schemas into canonical records.
- `jobs/`: orchestration that combines parsers, artifacts, API operations, and database transactions.
- `service/`: continual schedule monitoring and time-critical capture.

Parsers yield bounded batches and do not build entire historical datasets in memory. The implementation does not use pandas for canonical ingestion.

Full-response ingestion accepts both plain UTF-8 `.json` and gzip-wrapped
`.json.gz` inputs through the same parser. Live captures remain gzip-compressed;
the database hashes the exact stored artifact rather than a recompressed or
canonicalized representation.

For the one-time historical import, source selection is explicit:

- `import-json` is passed to JSON ingestion without a timing override and maps
  to `apiJsonIngestDelayed`;
- `import-json-live` is passed with `--capture-timing on-time` and maps to
  `apiJsonIngest`;
- `investigation` is never scanned by an ingestion command;
- `raw-captures` is reserved for full API capture artifacts. A complete direct
  capture-and-ingest workflow classifies them as `apiLive` or `apiLiveDelayed`
  from exact response completion time. The temporary Stage 5 file-only workflow
  instead transfers them to the canonical laptop and uses the explicit
  `apiJsonIngest`/`apiJsonIngestDelayed` import boundary.

The directory names are an operator-facing organization convention. The
on-time assertion remains explicit at the command boundary so merely moving a
file cannot silently enable acceptance of custom data.

The initial archive's intentional-unused cutoff is absolute: every scheduled
AdCom LTE with `lteDateFrom < 2022-08-25T16:00:00.000000Z` is classified as
`unused`. This currently selects six LTEs. The selection is archive data applied
after schedule synchronization, not part of a schema migration; `0002` only
adds and enforces the `unused` classification.

Migration `0003` backfills any legacy null `lte_player.playerCount` using the
greatest observed count or global position within each LTE, rebuilds
`lte_player` with `playerCount NOT NULL`, and recreates its indexes and
method-safety triggers. Every canonical ingestion method can provide a count:
old CSV infers it from the maximum observed global rank, while positive
missing-archive results supply the archived result's global count.

Migration `0004` removes the provisional `(playerId, playerObservedAt)` and
`(lteKey, segmentId, position)` secondary indexes before registration
enrichment. No implemented command consumes them, `playerObservedAt` is mostly
a file-mtime proxy in the historical corpus, and maintaining the segment index
would add work while Stage 4 fills segment IDs. Post-enrichment replacements
will be introduced in a later migration after their concrete queries and query
plans are accepted.

Migration `0005` prepares registration enrichment. It renames the per-player
checkpoint to `lteRegistrationStatus`, adds terminal status 2, adds the
`queued` LTE lifecycle state, preserves historical enrichment errors across
resume/completion, and creates `lte_registration_conflict`. The migration
rebuilds the two canonical tables and intentionally does not restore either
deferred secondary index.

Migration `0006` adds `lte_player_player_idx` on `(playerId)` after known-player
registration enrichment. This player-first index supports missing-archive
returning-player detection and manual PlayFab lookup.
The segment index remains deferred until a concrete analytical query justifies
its final shape.

Migration `0007` makes the cumulative missing-archive ledger canonical. It
revises `missingArchived` to use normal process lifecycle fields without a
full-board artifact and creates `missing_archived_player`,
`missing_archived_probe`, and the probe status index.

Migration `0008` adds terminal `foundExcluded` probe outcomes for valid
sandbox/cheaterboard results while preserving the live Stage 6 ledger.

Migration `0009` aligns process error history with enrichment error history.
It permits `ingestProcessLastError` to remain populated during retry and after
successful completion while preserving every existing LTE row.

Migration `0010` gives missing-archive processing the same queued/start/finish
timing as registration enrichment. Bulk preparation can queue many ended LTEs
without claiming they all started, and only an actively processed LTE can
receive or update its process completion timestamp. Once populated, a process
start is permanent; additive work reopens a completed process while preserving
that original start and replaces only its finish when the new work completes.

## Permanent and operational databases

The permanent canonical database contains the archival facts in `lte` and
`lte_player`; it is backed up and retained indefinitely. Stage 5 does not copy
that large database to the VPS. Its temporary VPS database uses the same
versioned schema and normal database tooling, but schedule synchronization
populates only `lte` while `lte_player` remains empty. Captured files return to
the canonical database through the JSON importer. A later direct-ingestion
deployment can revisit where the canonical database runs.

A separate work database is not required for ingestion, capture, registration,
or missing-archive reconstruction. Negative candidate probes are not
participants, but their deduplication checkpoints are retained in dedicated
canonical Stage 6 tables so lifecycle summaries, positives, and probe outcomes
share transactions and one backup.

Known-player registration progress is represented canonically by
`lte_player.lteRegistrationStatus`; terminal conflicts are retained in
`lte_registration_conflict`. Stage 4 needs no registration work table.

## Configuration shape

The application loads `.env` from the current project directory. Stable
installation configuration uses:

```dotenv
ADCOM_DATABASE_PATH=/absolute/path/to/leaderboards.sqlite
ADCOM_RAW_CAPTURE_DIRECTORY=/absolute/path/to/raw-captures
ADCOM_API_BASE_URL=REPLACE_WITH_API_BASE_URL
ADCOM_API_TOKEN=REPLACE_WITH_API_TOKEN
ADCOM_API_TIMEOUT_SECONDS=30
ADCOM_ANCHOR_PLAYER_IDS=REPLACE_WITH_FIRST_PLAYER_ID,REPLACE_WITH_SECOND_PLAYER_ID
ADCOM_CAPTURE_RETRY_DELAY_SECONDS=3
ADCOM_ENRICHMENT_CONCURRENCY=4
ADCOM_ENRICHMENT_REQUESTS_PER_SECOND=8
ADCOM_ENRICHMENT_ABSENCE_RETRY_DELAY_SECONDS=5
ADCOM_ENRICHMENT_RATE_LIMIT_RETRY_DELAY_SECONDS=5
ADCOM_ENRICHMENT_TRANSIENT_RETRY_DELAY_SECONDS=60
```

The schedule endpoint is the fixed path `/api/leaderboard/v3/project/adcom/leaderboards` under the configured API base URL. API origins, tokens, timeouts, retry delays, and anchor IDs are not command-line parameters. `capture-file --output-directory` is the intentional override for one-off artifacts.

Stage 4 starts with four concurrent connections and a shared eight-request-per-
second start rate. The operator may lower these environment settings after the
real canary; the exact retry policy is in
`docs/stage4-registration-enrichment.md`.

## Logging

Runtime logs are not canonical SQL records. They are structured application logs written to standard output/error and retained by systemd/journald or the container logging driver with an explicit size limit.

The permanent SQLite database stores durable state, source provenance, and
retained operational checkpoints. Logs explain behavior and failures but are
not used as the sole indication that a player or LTE was processed.

Normal successful per-player requests are counted in periodic progress summaries rather than individually logged. Errors and data conflicts include the LTE GUID, player ID when applicable, operation, attempt number, HTTP status, and exception details.

## Delivery stages

### Stage 0: emergency live-file capture

Build, test, and deploy the standalone capture path before `2026-08-13T15:59:00Z`. It may initially be invoked by a dedicated systemd timer. The same artifact and API components will later be reused by the continual service.

### Stage 1: foundation

Implemented together:

1. package, configuration, and command-line skeleton;
2. SQLite initialization, schema versioning, and LTE schedule insertion;
3. shared typed models, timestamp normalization, segment parsing, artifact hashing, and transaction helpers.

### Stage 2: JSON ingestion

Implement the full-response JSON fast-ingestion pipeline for plain `.json` and
gzip-wrapped `.json.gz` files. It includes delayed and explicitly on-time modes,
dry-run validation, bounded database batches, staging, atomic per-LTE merges,
artifact provenance, and deterministic reruns. The complete implementation and
acceptance contract is in `docs/stage2-json-ingestion.md`.

### Stage 3: CSV source parsers

Implemented the new-schema and old-schema CSV importers after JSON ingestion was
accepted. CSV work reuses the Stage 2 artifact lifecycle, provenance, and
idempotency infrastructure where the source semantics agree while retaining
source-specific staging and validation. The full private dry-run accepted all
207 files and 19,331,794 rows. Only the operator will run the non-dry-run
command.

### Stage 4: registration enrichment

Implemented the bounded asynchronous registration client, permanent conflict
records, method-specific writes, resumable canonical checkpoints, process
locking, clean terminal-completion limits, dry-run validation, and safe
Ctrl-C/SIGTERM flushing. The accepted contract and canary sequence are in
`docs/stage4-registration-enrichment.md`.

### Stage 5: schedule-driven file capture

Implemented as a database-backed scheduler with file-only capture output. The VPS
uses the normal `ADCOM_DATABASE_PATH`, `db-init`, and `db-check`; automatic
startup/hourly synchronization populates `lte` while `lte_player` remains empty
for this deployment. A successful scheduled capture stops after writing and
validating the gzip artifact. The complete orchestration shape is retained with
explicit TODOs at omitted database-write boundaries. The artifact is
transferred and imported on the canonical laptop database as explicitly on-time
`apiJsonIngest` or safe-default `apiJsonIngestDelayed`. The accepted contract is
in `docs/stage5-scheduled-capture.md`; the VPS installation procedure is in
`docs/stage5-vps-deployment.md`.

### Stage 6: missing-archived player reconstruction

Implemented as a bounded, cumulative reconstruction of selected players from the
113 ended LTEs without full-board artifacts. The current design fixes the
default cohort at players ever observed in the top one percent, represented by
the single configurable `topCentile = 0.01`, while supporting additive future
qualification and manual PlayFab IDs without repeating terminal work.

The implementation separates individual-result probing from registration: the missing-
player command calls only `/results`, while every positive canonical row is
later processed through the regular `enrich-registration` command. Audit
timestamps are explicitly rejected as exclusion inputs, so all approximately
5.6 million initial player/LTE pairs require a result or an existing canonical
match. An LTE-independent `sync-cohort` command creates and extends the
cumulative player list. The `probe` command idempotently prepares one explicit
target and then executes it, so there is no separate public add-target command.
The implementation includes canonical cumulative tables, lifecycle reopening,
strict response classification, durable per-attempt claims, error checkpoints,
real-request dry-run mode, manual text-file additions, and status reporting. The
accepted specification and laptop execution flow are in
`docs/stage6-missing-player-reconstruction.md`.

### Later stages

Expected later work includes deployment hardening beyond Stage 5, any query-
driven additional index design, and broader systemd supervision.

## Decisions still required before later stages

1. Measured Stage 4 rate/concurrency adjustments after the real API canary.
2. The incremental Stage 6 target GUID inventory after the first accepted
   canary target.
3. Whether an additional segment-oriented index is justified by an accepted
   query and query plan.
4. Whether source replacement is ever needed after initial migration.
