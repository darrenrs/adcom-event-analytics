# Stage 4: Registration Enrichment Proposal

Status: Planning; Stages 0-3 implemented and historical JSON/CSV data imported
Last revised: 2026-08-17

This is the working proposal for Stage 4 of the AdCom leaderboard archive.
Requirements and acceptance criteria remain subject to review before
implementation. Canonical field semantics remain in `docs/schema.md`; once
accepted, this document will control the Stage 4 command and workflow details.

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

## Baseline Stage 4 requirements

### Registration enrichment

This is the next agreed implementation stage. It runs before missing-archived
leaderboard reconstruction.

- Write and review the Stage 4 proposal and acceptance criteria.
- Select canonical rows with `lteRegistrationProcessed = 0` from the methods
  that require registration enrichment. The imported database currently has
  6,498,710 such player-LTE rows.
- Use the LTE registration endpoint to obtain authoritative registration
  timestamps and segment IDs.
- Keep global position, player count, score, and ranked score authoritative
  from the original full-board or CSV source. Log registration disagreements
  without overwriting those values.
- Treat the manually verified population differences in
  `docs/known-player-count-discrepancies.md` as later API observations, not as
  corrections to the saved historical populations.
- Reparse the authoritative segment ID and clear an incompatible reported
  segment position when the registration segment differs from the source.
- Derive coherent segment positions after registration data is committed; do
  not trust the original full-response segment rank.
- Add a configurable global request rate, bounded concurrency, timeouts,
  bounded exponential backoff, and explicit 429 handling. The earlier
  200-requests-per-minute figure is not a default because the VPS is currently
  receiving source-IP-specific 429 responses.
- Commit small batches and resume from `lteRegistrationProcessed` without
  repeating completed work.
- Compute progress from canonical rows:

  ```text
  processed registration rows / intended registration rows
  ```

- Provide a dry-run that reports intended LTEs and row counts without making
  HTTP requests or changing the database.
- Add mocked tests for positive data, successful `data: null`, 404/terminal
  absence, 429, transient 5xx, timeout, conflicts, interruption, and resume.
- Have the operator run a small real canary after automated tests pass. Do not
  run the full real enrichment command automatically.

#### Decision to record in the Stage 4 proposal

For an HTTP-success registration response whose `data` remains null, use a
small bounded retry count, then mark the row terminally processed with nullable
registration fields and emit a warning. A permanently null response must not
prevent an LTE from ever completing enrichment.

### Temporary index strategy

Migration `0004` removes `lte_player_player_observation_idx` and
`lte_player_segment_idx` before enrichment. Neither has a current command
consumer, the observation timestamp is mostly a file-mtime proxy, and the
segment index would otherwise be maintained while Stage 4 populates segment
IDs. Do not recreate either index as part of Stage 4 startup.

After the real enrichment run completes, evaluate and add replacements under
new names in a separate migration. Candidate shapes are a player-first index
and a partial `(lteKey, segmentId, position)` index for non-null segments. Use
the accepted downstream queries and query plans to decide their final forms.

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

- Choose and record the candidate cohort, such as ever top 1% or ever top
  1,000. Do not silently change the cohort during a run.
- Apply the agreed safe account-creation and credible activity exclusions.
- Store positive archived results in the canonical database.
- Store per-candidate pending, retry, skipped, not-found, found, and error
  checkpoints in the separate operational work database.
- Request registration only for positive missing-result matches.
- Compute live progress from the work database, joined to canonical
  `lteRegistrationProcessed` for positive matches.
- Preserve a compact permanent summary for every missing-coverage run: LTE,
  candidate policy, candidate snapshot time, total, skipped, not found, found,
  incomplete/error counts, and run timestamps. Detailed negative checkpoints
  may remain disposable.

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
