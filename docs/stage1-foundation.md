# Stage 1: Archive Foundation

Stage 1 adds project-root configuration, the canonical versioned SQLite
database, LTE schedule synchronization, shared timestamp/segment/artifact
helpers, and ordered capture anchors. It does not ingest player rows from CSV
or JSON.

## Configuration

Copy `.env.example` to `.env` at the project root and restrict its permissions.
The application does not search parent directories or accept an env-file flag.
Process `ADCOM_*` values override matching file values.

Each command validates only the settings it uses. `--help` does not require
configuration.

## Initialize or migrate SQLite

```bash
.venv/bin/adcom-archive db-init
```

The database parent directory must already exist. The command creates a missing
database, applies known migrations transactionally, and is safe to repeat. It
refuses unrecognized schemas, unknown/newer migration versions, and changed
migration checksums.

Known schedule entries that never used a leaderboard may be classified with
`ingestMethod = 'unused'`. The database requires those entries to have no
artifact, processing or enrichment state, or player rows.

## Check SQLite

```bash
.venv/bin/adcom-archive db-check
.venv/bin/adcom-archive db-check --verify-artifacts
```

The normal check verifies migrations, required schema objects, SQLite integrity,
and foreign keys. The optional check also opens and hashes every artifact
referenced by a completed LTE.

## Synchronize the LTE schedule

```bash
.venv/bin/adcom-archive sync-schedule --dry-run
.venv/bin/adcom-archive sync-schedule
```

The API response includes several projects. Synchronization retains only entries
whose `instance.definition.project` is exactly `adcom`. It maps the instance
GUID, definition name, and single date requirement into `lte`.

Existing rows are updated by `lteGuid` without changing `lteKey` or ingestion
fields. A response may insert or update but never delete LTEs. The complete
response is parsed before writes, and all changes commit in one transaction.
`--dry-run` performs the same comparison and reports changes without writing.
