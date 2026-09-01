# Stage 4: Registration Enrichment Specification

Status: Accepted for implementation; real API canary pending
Last revised: 2026-08-17

This is the accepted Stage 4 implementation contract for the AdCom leaderboard
archive. Canonical field semantics remain in `docs/schema.md`; this document
controls the Stage 4 command, request, retry, and workflow details.

Deferred archive work and related-repository risks are retained at the end for
context. They are not part of Stage 4 and are not authorization for a general
refactor or rewrite.

## Planning boundary

Classify newly discovered work before acting on it:

- **Urgent:** security, data loss, runaway external traffic, or serious
  availability risk.
- **Blocking:** prevents the currently selected archive stage from proceeding
  safely.
- **Backlog:** everything else, including cleanup of functional spaghetti.

Only urgent and blocking work should interrupt the active archive stage. The
mission tracker remains maintenance-only. The existing leaderboard should be
stabilized rather than deeply refactored.

## Objective and scope

Stage 4 enriches known historical participants by requesting:

```text
/api/leaderboard/v3/project/adcom/leaderboards/{lteGuid}/players/{playerId}
```

It never requests individual `/results` for these known rows. Later API state
can differ from the saved historical leaderboard after moderation, late backend
changes, or archival corruption. Global position, player count, score, ranked
score, and source-provided segment observations therefore remain authoritative
from the saved JSON or CSV artifact.

The imported database currently contains 6,498,710 pending player-LTE rows.
Stage 4 runs before missing-archive reconstruction and does not implement that
later stage's two-request candidate workflow.

Eligible LTEs have a completed ingest process, at least one player with
`lteRegistrationStatus = 0`, and one of these methods:

| Method | Registration fields written | Preserved source fields |
|---|---|---|
| `csvOldSchema` | `created`, `updated` | Segment ID/category/number and reported segment position |
| `apiJsonIngest` / `apiJsonIngestDelayed` | `created`, `updated`, segment ID/category/number | Global result fields; reported segment position remains null |
| `apiLive` / `apiLiveDelayed` | Same as imported JSON | Same as imported JSON |
| `missingArchived` | `created`, `updated`, authoritative segment ID/category/number | Archived global result fields; reported segment position is cleared on segment mismatch |

`csvNewSchema`, `unused`, and unclassified LTEs are excluded. `missingArchived`
LTEs are eligible only after their Stage 6 result-probe process is complete and
they contain positive rows with `lteRegistrationStatus = 0`.
The manually verified differences in
`docs/known-player-count-discrepancies.md` are later observations rather than
corrections to saved populations.

## Per-player terminal state and conflicts

`lteRegistrationStatus` is:

```text
0 = pending
1 = registration found, including a usable response with conflicts
2 = terminal absence or incomplete registration
```

Statuses 1 and 2 are terminal and set `lteRegistrationObservedAt`. A functional
response missing either `created` or `updated` is status 2 after its retry, but
all valid fields from that response are retained. A 404 or `data: null` stores
no registration fields and becomes status 2 after its retry.

Permanent `lte_registration_conflict` rows use these types:

```text
registration404
registrationNull
registrationTimestampMissing
scoreMismatch
segmentMismatch
```

404, null, and missing-timestamp conflicts have null expected/observed values.
Score and segment conflicts store their saved and later returned values. A
positive response compares integral `score` only; `rankedScore` is neither
compared nor overwritten. An old-CSV segment mismatch is logged without
changing any saved segment field. JSON/live segment data is populated because
those methods have no source registration segment.

## Command contract

```text
adcom-archive enrich-registration (--lte-guid GUID | --all)
    [--limit TERMINAL_COMPLETIONS] [--dry-run]
```

`--all` is explicit so the complete historical job cannot start accidentally.
`--limit` applies across the selected scope and counts terminal completions,
not request attempts. With no limit, the command processes the entire selected
scope. `--dry-run` performs real requests, parsing, validation, comparison,
and reporting but changes no database or LTE lifecycle row.

The command snapshots eligible LTEs and the progress denominator at startup,
processes LTEs chronologically and players by `playerId`, and does not absorb
new LTEs appearing during the run. It commits each 100 terminal results. A
single process lock beside the database prevents concurrent enrichment jobs
from bypassing the shared request budget.

## Request and retry policy

Defaults are configurable in `.env`:

```dotenv
ADCOM_ENRICHMENT_CONCURRENCY=4
ADCOM_ENRICHMENT_REQUESTS_PER_SECOND=8
ADCOM_ENRICHMENT_ABSENCE_RETRY_DELAY_SECONDS=5
ADCOM_ENRICHMENT_RATE_LIMIT_RETRY_DELAY_SECONDS=5
ADCOM_ENRICHMENT_TRANSIENT_RETRY_DELAY_SECONDS=60
```

`ADCOM_API_TIMEOUT_SECONDS` remains the shared per-attempt timeout.
`ADCOM_CAPTURE_RETRY_DELAY_SECONDS` is unrelated and remains capture-only.

Every player receives at most two total attempts:

| First result | Coordination before second attempt | Second terminal behavior |
|---|---|---|
| 404, `data: null`, or missing timestamp | Failed worker waits 5 seconds | status 2 if repeated |
| 429 | All workers pause 5 seconds | abort job if repeated |
| 5xx, timeout, transport error, or malformed response | All workers pause 60 seconds | abort job if repeated |
| Other 4xx, including 400/401/403 | No retry | abort job immediately |

A valid second response succeeds regardless of the first result. There is no
third attempt even when the two failures differ. A non-integral score, invalid
timestamp, invalid field type, or invalid JSON is a malformed response.

At the default eight request starts per second, 6,498,710 attempts require at
least approximately 9 days 9 hours 39 minutes. Response latency above 0.5
seconds, retries, pauses, commits, and restarts increase that duration.

## LTE lifecycle, interruption, and resume

`ingestEnrichmentStatus` is null, `queued`, `inProgress`, `error`, or
`complete`:

- null means not started or not applicable;
- queued means selected but no request attempted;
- inProgress begins with the LTE's first-ever request attempt;
- complete means every intended player has status 1 or 2;
- error is used only when an API, transport, or validation failure forces the
  job to exit.

`ingestEnrichmentDateStart` is never reset. On an error, the finish timestamp is
the abort time and `ingestEnrichmentLastError` records the newest error. A retry
clears the finish timestamp but preserves both the original start and last
error; eventual completion also preserves that historical error. A clean
`--limit` exit leaves an incomplete active LTE in progress.

On Ctrl-C or service termination, stop scheduling new work, commit terminal
results already received, leave the active LTE in progress, and exit safely.
Intentional interruption never marks the LTE as error. Resume selects only
status-0 players and never repeats committed terminal work.

Progress is computed from canonical state:

```text
terminal registration rows / intended registration rows
```

Normal successes are summarized periodically. Absences, conflicts, retries,
and failures use structured logs. Conflict rows and player updates commit in
the same transaction.

## Acceptance and operator canary

Mocked tests cover positive mapping by method, 404, null, missing timestamps,
score and segment conflicts, malformed responses, 429, 5xx, timeout, limits,
dry-run, batching, error lifecycle, exclusive locking, interruption, and
resume. The complete real job is never run automatically.

After automated acceptance, the operator runs:

1. a limited `--dry-run` canary;
2. a limited real-write canary;
3. an interruption/resume canary;
4. the explicit `--all` job only after inspecting those results and adjusting
   the request rate if necessary.

### Temporary index strategy

Migration `0004` removes `lte_player_player_observation_idx` and
`lte_player_segment_idx` before enrichment. Neither has a current command
consumer, the observation timestamp is mostly a file-mtime proxy, and the
segment index would otherwise be maintained while Stage 4 populates segment
IDs. Do not recreate either index as part of Stage 4 startup.

After the real enrichment run completes, migration `0006` adds the accepted
player-first `lte_player_player_idx` on `(playerId)` for missing-archive
candidate history and audit-metadata lookups. The segment replacement remains
deferred; use an accepted downstream query and query plan before adding a
partial `(lteKey, segmentId, position)` index for non-null segments.

## Deferred archive work

### VPS operational handoff

Development, fixtures, and broad analysis remain local. Move the long-running
registration operation to the VPS only after the local canary proves rate
limiting, interruption, resume, and WAL behavior.

- Stabilize the existing leaderboard's upstream traffic before sharing the VPS
  IP with any enrichment workload.
- Checkpoint SQLite and transfer a consistent database snapshot while no writer
  is active.
- Treat the VPS database as the only writable canonical copy after handoff.
- Run enrichment under systemd with bounded logs, restart behavior, progress
  summaries, and disk-space monitoring.
- Keep expensive analytical scans on a local read-only snapshot.
- Do not run registration enrichment and missing-player probes concurrently
  until one shared request budget can coordinate them safely.

### Missing-archived leaderboard reconstruction

Begin only after registration enrichment is stable.

- Use the cumulative ever-top-centile cohort with `topCentile = 0.01` by
  default, plus explicit manual PlayFab additions.
- Probe every cohort-player/target-LTE pair. Audit creation and update metadata
  are observed source fields, not safe exclusion inputs.
- Store positive archived results in the canonical database.
- Store per-candidate pending, retry, not-found, found, found-excluded, and
  error checkpoints in canonical `missing_archived_probe` rows.
- Leave positive matches at `lteRegistrationStatus = 0`; request registration
  only through the regular `enrich-registration` command.
- Compute live progress from canonical probe rows joined to canonical
  `lteRegistrationStatus` for positive matches.
- Retain the cumulative player and probe tables so returning players, an
  explicitly increased threshold, and manual additions do not repeat terminal
  work. The complete proposal is in
  `docs/stage6-missing-player-reconstruction.md`.

### Coverage view and later operation

- Add a derived `lte_coverage` view rather than duplicating coverage state in a
  stored column. Map ingestion methods to full board with custom data, full
  board without custom data, near-complete old CSV, missing-player sample,
  unused, and unclassified.
- Keep coverage kind separate from process/enrichment lifecycle status.
- After the historical migration stages, complete continual scheduled capture,
  deployment hardening, backup verification, and supervision.

## Deferred related-repository maintenance

These are intentionally short safety lists. They are not invitations to make
all three repositories perfect.

### `adcom-leaderboard`

**Urgent stabilization only:**

- Remove the unbounded whole-history retry loop and stop immediate retry storms
  after a 429.
- Route the six game leaderboard/playermeta call sites through one controlled
  client with request counting, global concurrency/rate limits, timeouts,
  bounded retries, `Retry-After` support, and useful status/header logging.
- Bound large `Promise.all` fan-outs, especially all-event scans, Discord-player
  scans, adjacent-division lookups, and top-player registration lookups.
- Cache and coalesce the event-list request.
- Return an intentional temporary-upstream-failure response instead of hiding
  every 429 as a generic 502 or silently dropping failed records.

After stabilization, keep this application in maintenance mode. Do not deeply
modularize it solely for cleanliness. A future archive-backed replacement site
is a separate optional project.

### `adcom-mission-tracker`

Keep the existing tracker and its calculation monolith. It has significant
real usage and does not need a rewrite.

- Escape or otherwise safely transport `/api/import` data instead of embedding
  an untrusted `</script>` sequence in executable HTML.
- Protect and rate-limit the public admin update proxy unless equivalent
  protection is already enforced by the reverse proxy.
- Add short timeouts and a small in-memory, per-title cache for assembled asset
  data; coalesce simultaneous cache misses and serve a stale cached value when
  the asset server is temporarily unavailable.
- Update the pinned Node image to a patched release in the chosen supported LTS
  line. Leave the large frontend and framework migration alone unless a
  specific compatibility or security requirement forces it.

### `adcom-assets`

- Treat `static/` as operator-managed pipeline input. Mount it read-only into
  the container because it is ignored by Git and otherwise exists only as an
  image-build snapshot.
- Validate required static files before publishing so an incomplete release
  cannot report success.
- Stop copying generated files manually into `data/`; the next update deletes
  and reconstructs that directory.
- Move the CPU-, memory-, and I/O-heavy UnityPy/Pillow update pipeline out of
  the single Uvicorn serving process into a constrained background worker.
- Measure peak CPU, memory, swap, and I/O on the VPS before selecting container
  resource limits; then leave capacity for the public web services.
- Publish a completed versioned staging tree by an atomic switch instead of
  deleting the live directory and copying into the gap.
- Document container/host ownership. Running as root explains the root-owned
  bind-mounted `data/` and `work/` output; change the runtime UID only as a
  deliberate deployment task with matching host permissions.

## Explicit non-goals

- No mission-tracker rewrite.
- No full cleanup of the old leaderboard before stabilization.
- No attempt to modernize every dependency or frontend simultaneously.
- No unified AdCom platform project as a prerequisite for archive work.
- No production-scale API job from a home IP merely because short bursts are
  currently unthrottled.
- No automatic execution of a real non-dry-run historical import, enrichment,
  or missing-player migration command.
