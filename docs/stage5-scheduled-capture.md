# Stage 5: Schedule-Driven File Capture Specification

Status: Implemented; VPS deployment and real canary pending
Last revised: 2026-08-23

This document defines the implemented Stage 5 contract for continual,
schedule-driven leaderboard capture. It deliberately stops after writing a
validated gzip artifact. The captured file will be transferred from the VPS
and imported into the canonical laptop database as `apiJsonIngest` through the
existing explicit on-time JSON-import path.

Canonical artifact and ingestion semantics remain in `docs/schema.md`. The
existing one-time capture behavior remains documented in
`docs/stage0-capture.md`.

## Objective

Run a supervised service on the VPS that:

1. uses the existing SQLite `lte` table as its durable schedule;
2. refreshes that table through the same application operation used by the
   existing `sync-schedule` command and notices any independent committed
   changes;
3. starts one full-leaderboard capture when an LTE reaches `lteDateTo`;
4. uses the existing capture request, retry, validation, gzip, fsync, atomic
   rename, anchor fallback, and structured logging behavior;
5. publishes at most one timestamped `.json.gz` artifact per LTE and recognizes
   success only when exactly one valid final artifact exists; and
6. does not parse that artifact into SQLite or modify any ingestion state.

The VPS database is initialized and checked exactly like the normal archive
database. For this temporary deployment its `lte_player` table remains empty;
only the normal schedule synchronization populates `lte`. The implementation
must nevertheless be organized as the eventual complete scheduled-capture path,
with explicit TODO markers at the omitted database lifecycle and artifact-
ingestion calls.

## Deployment paths

The accepted VPS paths are:

```text
project:      /home/darrenrs/AdCom/leaderboard-archiver
raw captures: /home/darrenrs/AdCom/leaderboard-data/raw-captures
```

The command-by-command installation and service-control procedure is in
`docs/stage5-vps-deployment.md`.

The database path is not a scheduler-specific setting and must not be
hard-coded. It is the normal `ADCOM_DATABASE_PATH` in the project-root `.env`.
That file contains at least:

```dotenv
ADCOM_DATABASE_PATH=/absolute/path/to/leaderboards.sqlite
ADCOM_RAW_CAPTURE_DIRECTORY=/home/darrenrs/AdCom/leaderboard-data/raw-captures
ADCOM_API_BASE_URL=REPLACE_WITH_API_BASE_URL
ADCOM_API_TOKEN=REPLACE_WITH_API_TOKEN
ADCOM_API_TIMEOUT_SECONDS=30
ADCOM_ANCHOR_PLAYER_IDS=REPLACE_WITH_FIRST_PLAYER_ID,REPLACE_WITH_SECOND_PLAYER_ID
ADCOM_CAPTURE_RETRY_DELAY_SECONDS=3
```

No separate schedule JSON cache, scheduler state directory, or scheduler state
database is introduced.

## Persistent-state boundary

Stage 5 uses only two existing durable representations:

| State | Durable representation |
|---|---|
| Known LTE GUID, name, start, and end | Existing `lte` rows in SQLite |
| Successful capture | Existing `{lteGuid}_{timestamp}.json.gz` artifact |

This temporary deployment must not yet write any of these `lte` fields:

- `ingestMethod`;
- `ingestFilePath` or `ingestFileSha256`;
- `ingestProcessStatus` or its timestamps/error;
- enrichment lifecycle fields.

It must not yet insert `lte_player` or `lte_registration_conflict` rows. Those
tables still exist because the VPS database uses the normal versioned schema,
`db-init`, and `db-check`, not a reduced scheduler-specific schema.

Exactly one valid final artifact is the idempotency checkpoint. The current
capture code validates and returns such an artifact without making another
request. A `.part` file, an invalid final artifact, or multiple matching final
artifacts never count as success.

## Database initialization and schedule synchronization

The VPS database is created using the existing commands:

```bash
cd /home/darrenrs/AdCom/leaderboard-archiver
mkdir -p /home/darrenrs/AdCom/leaderboard-data/raw-captures
.venv/bin/adcom-archive db-init
.venv/bin/adcom-archive sync-schedule --dry-run
.venv/bin/adcom-archive sync-schedule
.venv/bin/adcom-archive db-check
```

`db-init` applies the complete current schema. Stage 5 does not add a migration
merely to make a smaller VPS-only schema.

`capture-scheduled` must complete one schedule synchronization during its
startup lifecycle and then once per hour while it remains running. That startup
synchronization is immediate unless a due capture from a coherent stored
schedule takes priority as defined below; in that case it runs immediately after
the capture attempt returns. The implementation reuses the same
`fetch_schedule`, `parse_schedule_response`, and `sync_schedule` operations as
the existing `sync-schedule` command. This preserves the established behavior:

- fetch and validate the complete response before writing;
- insert and update by `lteGuid` without replacing `lteKey`;
- commit the complete synchronization in one transaction;
- never delete schedule rows;
- return nonzero on configuration, API, response-shape, or database failure.

The complete response is parsed before any schedule write. Its normalized rows
must contain a usable current-or-future LTE-and-successor pair. The prospective
stored schedule, including both existing rows and inserts/updates from the
response, must then pass the Stage 5 invariants inside the same transaction
before commit. An invariant failure rolls back the transaction, so every failed
refresh leaves the previously committed schedule intact. This requires a small
transaction-boundary refactor of the current `sync_schedule` implementation; it
must not commit invalid schedule changes and validate them only afterward. Each
refresh outcome is classified immediately:

- DNS/connection failure, timeout, HTTP 429, and HTTP 5xx are transient. Log the
  failure and retry every 5 minutes until synchronization succeeds. There is no
  initial 60-second retry and no retry-count limit. Keep using the last committed
  valid schedule while retries continue.
- Invalid configuration, database failure, HTTP 401/403, any other non-429 HTTP
  4xx, invalid JSON, an invalid schedule response shape, or a violated schedule
  invariant is a serious global failure. Exit nonzero immediately for bounded
  systemd supervision.

A successful refresh resets failure retry state and schedules the next ordinary
refresh for one monotonic hour after that successful attempt completes. A failed
hourly refresh therefore never waits an additional hour: it either enters the
5-minute transient retry cycle or exits.
An empty new database simply has no capture plan while a transient startup
synchronization is failing; it never captures without a valid stored schedule.
A successful authoritative response that still produces no current-or-future
LTE with a successor is instead a serious schedule-invariant failure, not an
idle or transient condition.

A schedule-endpoint problem that begins between hourly refreshes is naturally
not discovered until the next refresh attempt. That does not invalidate the
already committed schedule. A due capture may continue from that valid local
schedule; when the next refresh detects a serious failure, the scheduler exits.

The scheduler must not invoke the `sync-schedule` CLI and parse its JSON output.
It calls one shared application operation that performs exactly one
`fetch_schedule` -> `parse_schedule_response` -> transactional validate/sync
attempt and returns `ScheduleSyncResult` or raises a typed error. The existing
`sync-schedule` command calls that same operation and retains its current
single-attempt exit behavior and output for valid schedules. It gains the same
nonzero invariant rejection for invalid schedules. Retry timing belongs only to
the long-running `capture-scheduled` orchestration; it is not added inside
`sync_schedule` or the standalone CLI command.

The existing standalone `sync-schedule` command remains available for setup,
inspection, and recovery. Stage 5 does not add a second systemd schedule timer,
because that would duplicate the refresh lifecycle already owned by
`capture-scheduled`.

## Scheduled-capture command

Add one long-running command:

```text
adcom-archive capture-scheduled
```

The command has no scope flag and never backfills arbitrary history. Starting
it authorizes continual capture only from the current schedule window forward.
It loads the normal project-root `.env`, runs
`check_database(..., verify_artifacts=False, verify_integrity=False)` once at
startup, acquires an exclusive scheduler process lock beside the database,
inspects the stored schedule, and then enters the scheduling loop. This
lightweight service-start check verifies the current migrations, required
tables, indexes, and triggers without rescanning a future large canonical
database. The deployment sequence still runs `db-check`, including its default
integrity and foreign-key verification, before enabling the service. Artifact
hash verification is optional existing behavior (`db-check --verify-artifacts`)
and is not implied by the command shown above. Neither check is repeated on
every polling cycle.

Startup also requires the configured raw-capture path to exist as a directory
and pass a service-user write/search access check. It does not wait until
`lteDateTo` to discover an obviously missing or permission-denied deployment
path. Actual I/O errors remain classified when an operation occurs. This is
path/config validation only, not a free-space threshold and not permission to
create and remove a probe file or remove a capture file.

The lock is `{database filename}.scheduled-capture.lock` beside the database and
follows the existing enrichment-process-lock pattern. It prevents a
manual second invocation from making duplicate requests despite systemd also
providing single-unit supervision. The artifact check remains the final
idempotency defense.

The standalone `sync-schedule` command may run while the scheduler owns this
process lock. It uses SQLite's existing short write transaction; the scheduler
holds no database transaction while sleeping or performing network work and
notices the committed change on its next database poll. The lock excludes only
a second scheduled-capture process, not administrative schedule synchronization.
Operators must not run `capture-file` concurrently for the same LTE: that
command does not participate in the scheduler process lock. This is an explicit
operational constraint for Stage 5; the scheduler unit and its process lock are
the sole unattended capture owner.

Startup normally performs an immediate schedule refresh before waiting. One
case takes priority: if the stored database already defines a coherent LTE that
is currently inside its capture window, the scheduler captures it immediately
and refreshes afterward. A startup network request must not consume the narrow
remaining results window. If the stored schedule is empty, overlapping, or
lacks the required successor, startup cannot capture from it and must refresh
successfully before proceeding.

## Scheduling loop

The scheduler reads normalized UTC values from `lte.lteDateFrom` and
`lte.lteDateTo`. It refreshes the API schedule hourly and re-queries SQLite at a
bounded interval so newly synchronized or revised dates take effect without a
restart. Scheduler reads must not hold a transaction or database lock while
sleeping, refreshing, or capturing; synchronization must remain free to use its
existing short write transaction.

Each iteration should:

1. read the current UTC time;
2. query and validate scheduled LTEs and their next relevant start boundary;
3. exclude closed historical LTEs and LTEs completed or terminally suppressed
   in this process;
4. select an LTE currently inside its capture window before doing any refresh;
5. when no capture is due, perform a startup, hourly, or 5-minute failure refresh
   when it is due, then re-query and revalidate committed rows after success;
6. when no capture is due after that re-query, select the earliest future end;
7. sleep no longer than the database polling interval, the next hourly refresh,
   the next 5-minute failure retry, or the selected
   `lteDateTo`, whichever comes first;
8. re-query and revalidate the schedule before starting a request; and
9. invoke the existing capture operation at exactly `lteDateTo`, with no added
   delay.

The scheduler must not begin schedule synchronization when the next capture is
due or when the configured API timeout could let that refresh cross
`lteDateTo`. It defers the refresh until the capture attempt has returned. This
makes capture timing authoritative over the approximate hourly refresh cadence.

The database polling interval is 30 seconds. This does not make an API
request and should be inexpensive for the small schedule-only database. The
sleep must use an injectable clock/sleeper for deterministic tests and must not
assume the process clock can never be corrected.

UTC wall time determines LTE boundaries. Monotonic elapsed time determines the
30-second polling, one-hour successful-refresh interval, and 5-minute transient
retry interval. After every wake, the scheduler reads UTC again and recomputes
the selected boundary, so a wall-clock correction cannot be hidden by a stale
long sleep. “Zero delay” means there is no intentional grace period: the first
request starts on the first scheduling iteration at or after `lteDateTo`.
Ordinary operating-system scheduling latency is measured by
`requestStartedAt`; it cannot be promised away by the application.

The time windows are exact and half-open:

```text
waiting:        now < lteDateTo
capture window: lteDateTo <= now < successor.lteDateFrom
expired:        now >= successor.lteDateFrom
```

At equality with `lteDateTo`, capture is due. At equality with the successor
start, no new request may begin. These definitions also govern restart recovery,
historical exclusion, and missed-capture logging.

### No historical backfill

The database will contain hundreds of past schedule rows with no artifact on
the VPS. Their absence must not cause capture attempts.

An LTE is eligible only when either:

- its `lteDateTo` is in the future; or
- its `lteDateTo` has passed but the next LTE has not started yet.

Startup does not label any already closed row as newly missed; without a
database capture status there is no durable evidence that this scheduler was
responsible for it. A `capture_missed` event is emitted only when this running
process selected or attempted that LTE and then reached its successor deadline
without a valid artifact. After a restart beyond the deadline, the LTE is simply
historical and ignored. The scheduler never scans or warns once per historical
row merely because no local gzip exists.

### Temporary in-memory capture state

The gzip remains the only durable capture checkpoint, but the running scheduler
also needs bounded in-memory state. It keeps sets of LTE GUIDs that, during this
process:

- produced or validated a final artifact; or
- reached an event-local terminal failure such as all-anchor 404 or an invalid
  existing artifact.

Both sets are bounded to current/future schedule rows and discard entries on the
first pruning pass after their successor starts. A terminally failed LTE is not
selected every 30 seconds for the rest of its window. Because the future
database error transition is deliberately not implemented, this suppression is
not durable: a complete process restart inside the same window may try the LTE
again. That temporary
limitation is explicit and is the future `ingestProcessStatus = 'error'` TODO.

### Schedule invariants

Only one LTE may be running at a time. Every authoritative refresh validates all
normalized response rows and the prospective stored schedule before commit, and
every local selection validates the committed rows it is about to use. The
schedule is rejected as a serious invariant failure if:

- two LTE active intervals overlap;
- two LTEs have the same `lteDateTo`; or
- the relevant LTE has no successor; or
- no usable relevant-LTE-and-successor pair can be selected.

The relevant LTE is selected deterministically. First choose the row whose end
has passed but whose successor has not started, if one exists. Otherwise choose
the row with the earliest future `lteDateTo`. If every row has ended and there is
no later successor, the schedule has no usable pair and is serious rather than
idle. The selected LTE may therefore be waiting for its end or already inside
its capture window. Overlap and duplicate-end checks cover all available rows,
including history; the missing-successor requirement applies to this relevant
capture candidate rather than recursively requiring a successor for the final
far-future row in every finite API response.

For consecutive rows ordered by `lteDateFrom`, overlap means
`next.lteDateFrom <= current.lteDateTo`. Equality is invalid because it leaves
no interval in which a response can complete before the successor starts. The
successor for a valid row is therefore the unique row with the minimum
`lteDateFrom` strictly greater than the current row's `lteDateTo`.

When invalidity is first found only in committed local rows, the scheduler
performs one immediate schedule refresh to distinguish a stale local view from
the authoritative API response. If an authoritative refresh itself produces an
invalid prospective schedule, no redundant second refresh is attempted: the
transaction is rolled back and the process exits nonzero. In either case the
game schedule is seriously invalid, the local schedule is unusably out of date,
or the game has stopped publishing successors. The scheduler must not guess a
successor, capture without a deadline, or silently classify the condition as
ordinary idle time.

The forced refresh uses the same classification policy as every other
refresh. A transient transport/429/5xx result leaves the unusable local rows
untouched, schedules another attempt in 5 minutes, and permits no capture until
a valid pair is committed. A global failure exits immediately.

### Capture deadline

The scheduler passes the next LTE's `lteDateFrom` to the existing capture retry
cutoff. The cutoff controls whether another attempt may start; it does not
guarantee that an already running response completes before the boundary.

After a newly completed capture, the scheduler compares the exact
`CaptureResult.response_completed_at` with the same boundary:

```text
responseCompletedAt < next lteDateFrom  -> on-time candidate
responseCompletedAt >= next lteDateFrom -> delayed candidate
```

A valid late artifact is retained because it may still be imported as
`apiJsonIngestDelayed`. The scheduler emits a prominent structured warning and
must not describe it as on time. Stage 5 does not write either ingestion method
to the VPS database.

`CaptureResult.already_existed` is different. The current capture code rebuilds
its timestamps from file mtime, which is not the exact original completion
timestamp and must not be used for timing classification. An existing valid
artifact is treated as completed and logged as `timing=unknownExisting`; it is
not relabeled on time or delayed. The original timestamped filename and original
scheduler/manual completion journal record remain available for operator review.

The successor's `lteDateFrom` is the capture retry deadline.

## Capture behavior and required error typing

Stage 5 calls `capture_with_retries` rather than adding another HTTP client. It
retains the Stage 0 request and artifact behavior:

- full `/results?offset=0&topCount=9999999&resolvePlayers=true` request;
- `_token` authentication from `.env`;
- ordered anchor IDs;
- anchor-specific 404 fallback;
- transient retry delay and cutoff;
- terminal authentication and non-retryable client errors;
- streamed gzip write to a unique `.part` path;
- flush, `fsync`, full JSON validation, and atomic final rename;
- one timestamped final artifact;
- SHA-256 and structured completion output;
- cleanup of a partial file after exceptions.

Existing final-artifact failures need terminal types. More than one matching
final artifact or failure to validate an existing final artifact cannot be
repaired by another API request, especially because Stage 5 never deletes or
replaces final files. These conditions stop the current LTE immediately, enter
the in-memory terminal set, and leave every file untouched. The manual
`capture-file` command also exits nonzero immediately for these conditions
rather than repeating the same validation until `--retry-until`.

A newly downloaded invalid response is different: its `.part` file follows the
existing cleanup behavior and the request remains transiently retryable until
the successor cutoff. Final `.json.gz` files are never deleted; failed temporary
`.part` files are not final artifacts and may be cleaned up by the existing
capture code. Interruption may leave an ignored `.part` file, but can never
publish a corrupt final artifact.

The validator currently loads the decompressed JSON document into memory after
the network stream has been compressed to disk. The deployment canary must
measure peak memory against the VPS limit; Stage 5 does not silently replace
the validator as part of scheduling work.

## Future database-integration seam

`capture-scheduled` must be structured as the eventual complete scheduled
capture workflow even though this deployment stops at the gzip file. The
orchestration should have explicit phase boundaries for:

1. schedule selection and deadline validation;
2. future `inProgress` database transition;
3. durable file capture;
4. future parsing, staging, validation, and canonical merge;
5. future `complete` database transition; and
6. future terminal `error` database transition.

At the three omitted database-write boundaries, the implementation must include
specific comments rather than a vague file-level note. For example:

```python
# TODO(Stage 5 follow-up): mark this LTE ingest process in progress.
# TODO(Stage 5 follow-up): ingest the validated capture and complete the LTE.
# TODO(Stage 5 follow-up): persist this terminal LTE capture error.
```

The TODOs must sit at the actual future call sites and name the state transition
being omitted. Stage 5 must not set placeholder `ingestMethod` or lifecycle
values merely to make the empty VPS database appear partially processed.
The later complete implementation will use these seams to select
`apiLive`/`apiLiveDelayed`, populate canonical players, and persist artifact and
lifecycle state. The transferred Stage 5 files themselves continue to be
imported into the laptop database as `apiJsonIngest`/`apiJsonIngestDelayed`.

For this deployment, a successful phase 3 returns to the scheduling loop after
logging the artifact path, SHA-256, player count, request start, response
completion, and timing classification. A terminal event-specific failure is
logged and placed in the in-memory suppression set immediately; the loop remains
alive and waits for later relevant boundaries without retrying that LTE. If the
successor boundary arrives without a valid artifact, it emits the corresponding
missed-capture event. The future database error transition remains a TODO.

## Failure, interruption, and supervision model

The intended rule is: reuse existing operation-level failure semantics, keep
the continual process alive across event-specific failures, and let systemd
supervise only serious process-level failures. Do not add an unbounded
leaderboard-results request retry loop; the separately specified 5-minute
schedule-refresh cycle is the only unbounded retry in the running process.

| Condition | Command behavior | systemd behavior |
|---|---|---|
| Existing valid artifact | Validate, report existing success, continue scheduling | No restart |
| Existing final artifact is invalid or multiple final artifacts exist | Stop this LTE immediately, preserve all files, and suppress it in memory | Continual process stays running for future LTEs |
| Transient capture failure | Existing bounded retry until cutoff | No restart while retrying |
| HTTP 401/403 authentication failure | Exit nonzero immediately | Bounded `Restart=on-failure` |
| All configured anchors return 404 | Stop this LTE exactly like manual capture; log terminal event failure | Continual process stays running for future LTEs |
| Any other terminal HTTP 4xx, excluding 404 and 429 | Exit nonzero as a serious global configuration/API-contract failure | Bounded `Restart=on-failure` |
| Repeated 429/5xx/timeout through cutoff | Stop attempts for this LTE and log missed capture | Continual process stays running for future LTEs |
| Invalid database/configuration or unwritable configured paths | Exit nonzero when detected | Bounded `Restart=on-failure` |
| Schedule-sync DNS/connection/timeout, 429, or 5xx | Keep the last committed schedule and retry every 5 minutes | Continual process stays running |
| Schedule-sync invalid JSON or response shape | Exit nonzero as a serious global API-contract failure | Bounded `Restart=on-failure` |
| Schedule overlap, duplicate end, or missing successor in authoritative validation | Exit nonzero as a serious invariant failure | Bounded `Restart=on-failure` |
| SIGINT or SIGTERM | Stop starting work, preserve atomic-final guarantees, release resources, and exit 130 | Interruption is an accepted service exit; an explicit stop is not restarted |
| Valid response completes after next LTE starts | Keep artifact and log delayed-candidate warning | Continue scheduling |
| On-time window closes with no artifact after any in-flight attempt returns | Stop attempts, emit a high-severity missed-capture event, and leave future database-error TODO unimplemented | Continue scheduling |

The current one-time unit has `StartLimitIntervalSec=120` and
`StartLimitBurst=3`. Together with `Restart=on-failure`, those settings mean
systemd launches the program again after the entire process exits nonzero. If
the process is started too many times inside the configured rolling interval,
systemd leaves the unit failed instead of creating an endless crash loop. It is
not continually restarted forever; after the limit is reached, operator action
is normally required after correcting the cause. This is what this document
means by **systemd restart limits**.

Concretely, at most three process starts are admitted during a rolling
120-second interval. After each failed process, systemd waits 5 seconds before
requesting another start. If all three admitted starts fail quickly, the next
automatic start request is denied with the unit in a start-limit-hit/failed
state. After correcting the cause, the operator resets the failed state and
starts the unit again. A process that stays running is one start, not a repeated
series of starts.

Systemd restart limits are independent of both capture retries and schedule-
refresh backoff:

- capture retries repeat a results request inside the running process until the
  successor deadline;
- schedule-refresh backoff repeats schedule synchronization inside the running
  process every 5 minutes; and
- systemd restart limits apply only after the whole process has exited.

Stage 5 exits only for failures that cannot be safely isolated to one LTE, such
as authentication/other terminal HTTP 4xx, incompatible/corrupt database state,
failure to acquire the single-process lock, or an invalid schedule after a
forced refresh.
Event-specific capture failures remain inside the long-running process and
therefore do not consume systemd restart allowance or prevent future captures.

Stage 5 implements typed categories for authentication, other terminal 4xx,
unexpected statuses, terminal transport/configuration/filesystem errors,
transient transport/429/5xx/filesystem errors, malformed schedule responses,
all-anchor exhaustion, existing-artifact invariants, and deadline exhaustion.
The scheduler decides whether to terminate or continue from those types rather
than parsing exception-message strings. The manual capture command retains its
exit codes and ordinary request/retry behavior, with the specified corrections:
unrecoverable existing-artifact invariants terminate immediately, and global
status/transport/filesystem failures do not retry as if event-local.

Non-authentication terminal statuses include HTTP 4xx responses other than the
specially handled 404 and 429 cases, such as 400, 405, 410, and 422. Stage 5
treats them as serious global configuration/API-contract failures and exits
nonzero. Results 404 retains its accepted anchor fallback and event-local
all-anchor failure; 429 remains transient.

An exposed redirect/other unexpected HTTP status, invalid URL, TLS certificate
or protocol failure, and permission/read-only-path error are also serious global
configuration or API-contract failures. DNS failure, connection failure,
timeout, 429, 5xx, `ENOSPC`, and quota exhaustion remain transient. For capture,
the transient filesystem cases use the existing event deadline and do not
authorize deleting a final artifact. Unclassified failures default to global
rather than silently entering an indefinite retry category.

Interruption follows the existing enrichment/manual-command convention: both
SIGINT and SIGTERM produce exit status 130. Signal handling stops retry sleeps
and prevents new requests, unwinds the active operation, retains any already
published final artifact, attempts the normal temporary-file cleanup, and
releases the scheduler lock. The systemd unit declares 130 successful so this
intentional exit does not appear as a service failure.

### Capture unit contract

```ini
# adcom-scheduled-capture.service
[Unit]
Description=Capture scheduled AdCom LTE leaderboard files
After=network-online.target time-sync.target
Wants=network-online.target time-sync.target
StartLimitIntervalSec=120
StartLimitBurst=3

[Service]
Type=exec
User=REPLACE_WITH_VPS_USER
WorkingDirectory=REPLACE_WITH_ARCHIVER_PATH
ExecStart=REPLACE_WITH_ARCHIVER_PATH/.venv/bin/adcom-archive capture-scheduled
Restart=on-failure
RestartSec=5
SuccessExitStatus=130
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=REPLACE_WITH_DATA_PATH

[Install]
WantedBy=multi-user.target
```

The installed unit deliberately grants write access to the one accepted data
parent, `/home/darrenrs/AdCom/leaderboard-data`, because it contains the database,
SQLite WAL/shared-memory companions, scheduler lock, and raw captures. It grants
no broader writable path. The unit must not use `ProtectHome=true`, because both
the application and writable data are under `/home/darrenrs`.

Application code continues to read the database and capture paths from `.env`;
it does not hard-code VPS paths. A version-controlled systemd example may retain
replacement placeholders. During deployment, the installed unit under
`/etc/systemd/system/` uses the accepted concrete paths, including:

```ini
User=darrenrs
WorkingDirectory=/home/darrenrs/AdCom/leaderboard-archiver
ExecStart=/home/darrenrs/AdCom/leaderboard-archiver/.venv/bin/adcom-archive capture-scheduled
SuccessExitStatus=130
ReadWritePaths=/home/darrenrs/AdCom/leaderboard-data
```

This duplication is required only for systemd sandbox permissions; systemd
cannot derive `ReadWritePaths` from the application's `.env` file. It is host
deployment configuration, not a path compiled into the program.

Before starting the installed unit,
`/home/darrenrs/AdCom/leaderboard-data` and the raw-capture directory must exist
and be writable by the installed `User`. The configured `ADCOM_DATABASE_PATH`,
its SQLite `-wal`/`-shm` companions, and the scheduler lock must all reside under
that writable data path. If the database is configured elsewhere, the installed
unit must add that actual parent to `ReadWritePaths`; otherwise
`ProtectSystem=strict` will correctly prevent the write.

## Structured logging and operator visibility

Logs remain in journald and are not canonical capture state. Stage 5 should
emit bounded structured events for:

- scheduler startup and selected database/output paths;
- successful, transiently failed, and globally failed schedule refreshes;
- next planned LTE GUID and capture timestamp;
- schedule changes noticed through SQLite;
- capture attempt failures already emitted by Stage 0;
- capture completion or existing-artifact success;
- on-time, delayed-candidate, or unknown-existing timing classification;
- missed capture windows;
- absence of a known successor deadline;
- database polling failures; and
- clean interruption.

Normal idle polling should not log every iteration. Advanced alerting is outside
Stage 5. Journald, `systemctl status`, and `systemctl --failed` are sufficient
for this temporary deployment.

The scheduler-owned completion event is `scheduled_capture_complete`. For a new
artifact it includes at least `lteGuid`, artifact path, SHA-256, player count,
`requestStartedAt`, exact `responseCompletedAt`, successor `lteDateFrom`, and
`timing` (`onTime` or `delayed`). For an existing artifact it includes the same
available artifact fields, `alreadyExisted=true`, and
`timing=unknownExisting`, without presenting mtime-derived request timestamps as
exact. Event-local terminal and missed-capture records include the LTE GUID,
successor boundary, typed failure category, and error detail. These are
scheduler wrapper events; the standalone `capture-file` JSON contract does not
need to change.

The interruption event is `scheduled_capture_interrupted`. The shared CLI
interruption handler now selects a command-specific event, so scheduled capture
never emits a misleading enrichment event.

## Transfer and laptop ingestion

The VPS artifact retains its timestamped capture name:

```text
/home/darrenrs/AdCom/leaderboard-data/raw-captures/
    {lteGuid}_{responseCompletedAt as YYYYMMDDTHHMMSSZ}.json.gz
```

Transfer should preserve timestamps and partial-download safety, for example:

```bash
rsync --archive --partial --progress \
  --include='*.json.gz' --exclude='*' \
  darrenrs@VPS_HOST:/home/darrenrs/AdCom/leaderboard-data/raw-captures/ \
  /absolute/local/path/to/incoming/
```

The existing importer expects the file stem to be the exact LTE GUID. Preserve
the original and make a metadata-preserving import copy:

```bash
cp -p -n LTE_GUID_YYYYMMDDTHHMMSSZ.json.gz LTE_GUID.json.gz
```

Use an empty import staging directory; `-n` refuses to overwrite a prior import
copy.

After synchronizing the canonical laptop schedule, an artifact explicitly
verified as on time is dry-run and imported with:

```bash
.venv/bin/adcom-archive ingest-json LTE_GUID.json.gz \
  --capture-timing on-time \
  --dry-run

.venv/bin/adcom-archive ingest-json LTE_GUID.json.gz \
  --capture-timing on-time
```

This records `apiJsonIngest`. A late or timing-uncertain artifact is imported
without `--capture-timing on-time`, producing `apiJsonIngestDelayed`.

For a newly captured file, the scheduler's structured
`scheduled_capture_complete` record contains the exact `responseCompletedAt`
and on-time/delayed comparison. That journal record is the evidence for
selecting `--capture-timing on-time`; file mtime remains only the importer's
observation-time proxy. An
`unknownExisting` result after scheduler restart is not sufficient by itself to
assert on-time capture. The whole-second timestamped filename may help locate
the original journal entry but does not replace the exact recorded comparison.

Direct recognition of timestamped live-capture filenames is convenient but is
not required by Stage 5. Renaming a preserved copy keeps this temporary stage
small and leaves the existing import contract unchanged.

The scheduler must never delete, rotate, replace, or prune a final capture
artifact. Transfer and successful laptop import do not authorize deletion.
Stage 5 adds no proactive free-space threshold. A filesystem-full error follows
the ordinary capture failure path and must never trigger cleanup. Any manual
archival decision remains an operator responsibility.

## Implementation outline

Stage 5 adds:

1. a read-only schedule-selection query/helper over the existing `lte` table;
2. a `capture-scheduled` orchestration module with injectable time and sleep;
3. a CLI entry point and structured summary/error events;
4. an exclusive scheduler process lock following the enrichment lock pattern;
5. startup and hourly synchronization through the existing schedule functions;
6. explicit future database-write TODOs at the lifecycle call sites;
7. a systemd example for continual capture;
8. deployment and recovery documentation; and
9. offline tests using fake clocks, HTTP responses, and temporary databases.

Stage 5 does not add:

- a schema migration;
- a second schedule representation;
- a second schedule-refresh service or timer;
- direct gzip-to-database ingestion;
- automatic laptop transfer or deletion from the VPS;
- `apiLive` or `apiLiveDelayed` assignment;
- notification-service integration;
- automatic historical backfill; or
- a duplicate HTTP client or duplicate single-attempt schedule-sync
  implementation. The scheduler-level hourly/5-minute orchestration wraps the
  shared single-attempt operation.

It must also never delete a final `.json.gz` capture artifact. Existing cleanup
of a failed temporary `.part` file remains part of the atomic-write contract.

## Acceptance tests

Offline tests must cover at least:

- an empty initialized database with a transiently failed startup sync waits and
  retries without attempting capture;
- startup immediately attempts schedule synchronization when no due capture
  takes priority;
- startup inside a coherent stored capture window captures first and defers
  synchronization until afterward;
- successful startup and hourly refreshes use the existing deterministic
  schedule synchronization behavior;
- prospective schedule changes are validated in their write transaction and an
  invariant failure rolls back every change;
- an authoritative success with no usable current/future LTE-and-successor pair
  is a serious invariant failure rather than idle time;
- transient refresh failure leaves committed rows intact, retries every 5
  minutes, and never stops the process by itself;
- transient failure of a forced refresh leaves an invalid local plan unused and
  retries in 5 minutes rather than capturing against it;
- malformed JSON/shape, database failure, and terminal schedule HTTP responses
  stop the scheduler immediately rather than entering transient backoff;
- past schedule rows are not backfilled;
- closed historical rows are not reported as newly missed on startup;
- a future LTE is selected by normalized UTC `lteDateTo`;
- an independently inserted or updated schedule row is noticed without restart;
- the scheduler re-checks a changed time immediately before capture;
- no schedule refresh starts when its configured timeout could cross the next
  capture boundary;
- an LTE inside its on-time window is recovered after process restart;
- an existing valid artifact prevents a request;
- an existing artifact is never timing-classified from file mtime;
- invalid or multiple existing final artifacts stop only that LTE immediately,
  preserve every final file, and are not repeatedly retried in-process;
- `.part` files do not count as completed captures;
- capture begins at the exact fake-clock boundary;
- monotonic refresh/retry durations and recomputed UTC capture boundaries remain
  correct across simulated wall-clock corrections;
- transient failures use the existing retry cutoff;
- terminal capture errors propagate according to the accepted supervision
  policy, with authentication/other terminal 4xx stopping the process and
  anchor exhaustion remaining event-local;
- schedule overlap, duplicate end time, and missing successor found during
  authoritative validation each terminate as serious invariant failures;
- completion before the successor start logs an on-time candidate;
- completion at or after the successor start retains the artifact and logs a
  delayed candidate;
- reaching the deadline without success stops that LTE and continues future
  scheduling;
- an event-local terminal failure is suppressed for the rest of the window in
  the current process, while restart-time reattempt remains an explicit
  temporary limitation;
- malformed/incompatible databases fail before the scheduling loop;
- service startup uses the lightweight structural database check while the
  deployment sequence uses the full `db-check`;
- a missing, non-directory, or unwritable raw-capture path fails during startup
  rather than at the event boundary;
- a second scheduler process cannot acquire the lock;
- a concurrent standalone `sync-schedule` commit is noticed without contending
  with a long-lived scheduler transaction;
- SIGINT and SIGTERM both exit 130, release the lock, and cannot publish a
  corrupt final artifact;
- the required future database-integration TODOs remain at their orchestration
  boundaries; and
- no scheduler path deletes an existing final artifact.

The VPS canary should then verify:

1. database initialization and a real schedule sync;
2. the selected next LTE and UTC times without making an early results request;
3. one manual capture into a separate smoke directory;
4. peak memory, artifact size, capture duration, and free space;
5. restart recovery while waiting;
6. idempotent recognition of the smoke artifact; and
7. service/journal behavior under one intentional configuration failure.

No real scheduled capture should be considered unattended until the operator
has inspected this canary.

## Resolved decisions and remaining implementation work

The operational behavior is now accepted:

- use the normal database path, initialization, and checks;
- synchronize once at startup and hourly after each success;
- retry transient synchronization failure every 5 minutes without aborting;
- exit immediately when synchronization reveals configuration, database,
  terminal HTTP, malformed-response, or schedule-invariant failure;
- call shared schedule code directly rather than parse CLI output;
- capture at `lteDateTo` with zero delay;
- prioritize a due stored-schedule capture over startup/hourly synchronization;
- enforce one LTE, unique end times, and a required successor;
- keep manual anchor-404 semantics and isolate that failure to one LTE;
- suppress event-local terminal LTEs in memory without pretending that state is
  durable;
- never classify an existing artifact from its mtime;
- treat authentication and every other non-404/429 HTTP 4xx as global failure;
- stop an LTE at its successor deadline but keep the scheduler running;
- reuse the manual service's systemd restart limits;
- use basic journald/systemd visibility only;
- add no disk-space threshold, never delete final artifacts, and retain existing
  failed-temporary cleanup; and
- defer database-ingestion implementation and function signatures.

The implementation now includes the shared single-attempt refresh operation,
transactional invariant checks, typed failures, scheduling loop, injectable
clocks, command-specific interruption, future database-transition TODOs,
systemd template, deployment runbook, and offline test coverage. Remaining work
is operational:

1. transfer and install this version on the VPS;
2. run the real API/file canary; and
3. enable and inspect the continual service before relying on its first LTE.

Future database function signatures are deliberately not part of Stage 5. The
later database-ingestion stage will design those interfaces.

The remaining list contains deployment work, not unresolved operational policy.
Stage 5 has no remaining behavioral decision marked open in this specification.

## Definition of done

Stage 5 is complete only when:

- the operational decisions above remain reflected in code and tests;
- no second schedule cache or capture-state store is introduced;
- the VPS database can be created from an empty file and synchronized normally;
- startup and hourly schedule synchronization are automatic;
- overlap, duplicate-end, and missing-successor invariants are enforced;
- due captures cannot be delayed by schedule refresh;
- scheduled capture reads but does not mutate canonical ingestion fields;
- omitted database transitions are marked by specific TODO comments at their
  future call sites;
- operation-level failures reuse the existing capture semantics;
- event-specific terminal failures do not stop future scheduling;
- temporary in-memory terminal suppression prevents repeated attempts within one
  process while documenting restart-time reattempt;
- authentication, other global terminal 4xx, and serious invariant failures
  exit nonzero;
- process-level restarts are bounded and observable through systemd;
- no code path deletes final capture artifacts;
- all offline tests pass;
- `git diff --check` passes;
- the real VPS canary passes without exposing credentials; and
- the first unattended LTE produces one validated, transferable gzip artifact.
