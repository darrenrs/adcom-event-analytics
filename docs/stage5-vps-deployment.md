# Stage 5 VPS Deployment Runbook

This runbook installs the continual `capture-scheduled` service at:

```text
project:      /home/darrenrs/AdCom/leaderboard-archiver
data parent:  /home/darrenrs/AdCom/leaderboard-data
raw captures: /home/darrenrs/AdCom/leaderboard-data/raw-captures
systemd unit: /etc/systemd/system/adcom-scheduled-capture.service
```

The database's exact absolute path remains the existing
`ADCOM_DATABASE_PATH` in the VPS project-root `.env`. It must be under the data
parent above unless the installed systemd unit grants its actual parent through
`ReadWritePaths`.

## 1. Disable the old one-time capture

On the VPS, inspect the installed names first:

```bash
systemctl list-timers --all | grep adcom
systemctl list-unit-files | grep adcom
```

If the Stage 0 names were used, disable them:

```bash
sudo systemctl disable --now adcom-stage0-capture.timer
sudo systemctl stop adcom-stage0-capture.service
```

An absent or already-disabled unit is harmless. The installed files do not have
to be deleted; an old timer must simply not remain enabled.

## 2. Transfer the code without replacing VPS state

From the laptop, synchronize application files while preserving the VPS `.env`
and virtual environment:

```bash
rsync --archive --progress \
  --exclude='.git/' \
  --exclude='.venv/' \
  --exclude='.env' \
  --exclude='build/' \
  /Users/darrenrs/Code/AdCom/leaderboard-archiver/ \
  darrenrs@VPS_HOST:/home/darrenrs/AdCom/leaderboard-archiver/
```

Do not add `--delete` to this deployment command. Confirm that the VPS `.env`
still contains its VPS paths and API credentials after transfer.

## 3. Install the application and prepare directories

On the VPS:

```bash
cd /home/darrenrs/AdCom/leaderboard-archiver
python3 -m venv .venv
.venv/bin/python -m pip install .
mkdir -p /home/darrenrs/AdCom/leaderboard-data/raw-captures
chmod 600 .env
```

Creating the virtual environment is idempotent for an existing `.venv`; the
package-install command must be rerun after every code deployment. Python 3.12
or newer is required.

If this is the first VPS setup, create `.env` from `.env.example`, populate it,
and then protect it. Do not copy the laptop `.env` over an established VPS
configuration.

Verify these Stage 5 settings in the VPS `.env` without changing the existing
database path or printing the API token:

```bash
grep -E '^(ADCOM_DATABASE_PATH|ADCOM_RAW_CAPTURE_DIRECTORY|ADCOM_API_BASE_URL|ADCOM_API_TIMEOUT_SECONDS|ADCOM_ANCHOR_PLAYER_IDS|ADCOM_CAPTURE_RETRY_DELAY_SECONDS)=' .env
```

In particular, the file must contain:

```dotenv
ADCOM_RAW_CAPTURE_DIRECTORY=/home/darrenrs/AdCom/leaderboard-data/raw-captures
ADCOM_CAPTURE_RETRY_DELAY_SECONDS=3
```

Keep the existing absolute `ADCOM_DATABASE_PATH`. The API base URL, token, and
ordered anchor IDs remain the same values used by manual capture.

## 4. Initialize, synchronize, and check SQLite

Still in the project directory:

```bash
.venv/bin/adcom-archive db-init
.venv/bin/adcom-archive sync-schedule --dry-run
.venv/bin/adcom-archive sync-schedule
.venv/bin/adcom-archive db-check
```

All four commands must exit zero. The resulting VPS database has the complete
normal schema and synchronized `lte` rows; `lte_player` remains empty until the
future direct-ingestion stage.

## 5. Install the continual service

Copy the template under its real systemd name:

```bash
sudo install -m 0644 \
  deploy/systemd/adcom-scheduled-capture.service.example \
  /etc/systemd/system/adcom-scheduled-capture.service
sudoedit /etc/systemd/system/adcom-scheduled-capture.service
```

Replace the four placeholders so the installed unit contains:

```ini
User=darrenrs
WorkingDirectory=/home/darrenrs/AdCom/leaderboard-archiver
ExecStart=/home/darrenrs/AdCom/leaderboard-archiver/.venv/bin/adcom-archive capture-scheduled
ReadWritePaths=/home/darrenrs/AdCom/leaderboard-data
```

Confirm that no placeholder remains:

```bash
grep -n REPLACE_WITH /etc/systemd/system/adcom-scheduled-capture.service
```

No output is the successful result.

## 6. Enable and inspect the service

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now adcom-scheduled-capture.service
systemctl status --no-pager adcom-scheduled-capture.service
journalctl -u adcom-scheduled-capture.service -n 100 --no-pager
```

The initial journal should contain `scheduled_capture_started`, a successful
`schedule_refresh_complete`, and `scheduled_capture_planned` with the expected
LTE GUID, `lteDateTo`, and successor boundary. There is no Stage 5 systemd
timer; this one service remains running and owns both schedule refresh and timed
capture.

For live logs:

```bash
journalctl -u adcom-scheduled-capture.service -f
```

For later status checks:

```bash
systemctl is-active adcom-scheduled-capture.service
systemctl --failed
```

## 7. Optional isolated API canary

Before relying on the first unattended LTE, a manual capture can verify API
access, gzip validation, runtime, and peak memory without touching the scheduled
raw directory:

```bash
mkdir -p /home/darrenrs/AdCom/leaderboard-data/smoke-captures
.venv/bin/adcom-archive capture-file \
  --lte-guid REPLACE_WITH_CURRENT_LTE_GUID \
  --output-directory /home/darrenrs/AdCom/leaderboard-data/smoke-captures
```

Do not run `capture-file` concurrently for the same LTE in the scheduled
`raw-captures` directory.

## 8. Service control and restart limits

Intentional control commands are:

```bash
sudo systemctl stop adcom-scheduled-capture.service
sudo systemctl start adcom-scheduled-capture.service
sudo systemctl restart adcom-scheduled-capture.service
```

SIGINT/SIGTERM exits are accepted and are not automatically restarted. A serious
nonzero failure waits 5 seconds and restarts, with at most three process starts
admitted in a rolling 120-second interval. After a start-limit failure, correct
the cause and run:

```bash
sudo systemctl reset-failed adcom-scheduled-capture.service
sudo systemctl start adcom-scheduled-capture.service
```

Event-local capture failures do not stop the service and do not consume these
systemd restart attempts.

## 9. Transfer and import a completed capture

The service never deletes a final `.json.gz` artifact. From the laptop, copy
completed captures into an empty local staging directory:

```bash
mkdir -p /absolute/local/path/to/incoming
rsync --archive --partial --progress \
  --include='*.json.gz' --exclude='*' \
  darrenrs@VPS_HOST:/home/darrenrs/AdCom/leaderboard-data/raw-captures/ \
  /absolute/local/path/to/incoming/
```

The current importer expects the filename to be exactly `LTE_GUID.json.gz`.
Preserve the timestamped original and create a non-overwriting import copy:

```bash
cd /absolute/local/path/to/incoming
cp -p -n LTE_GUID_YYYYMMDDTHHMMSSZ.json.gz LTE_GUID.json.gz
```

First synchronize the laptop schedule. Then dry-run and import an artifact
whose `scheduled_capture_complete` journal record says `"timing":"onTime"`:

```bash
cd /Users/darrenrs/Code/AdCom/leaderboard-archiver
.venv/bin/adcom-archive sync-schedule
.venv/bin/adcom-archive ingest-json \
  /absolute/local/path/to/incoming/LTE_GUID.json.gz \
  --capture-timing on-time \
  --dry-run
.venv/bin/adcom-archive ingest-json \
  /absolute/local/path/to/incoming/LTE_GUID.json.gz \
  --capture-timing on-time
```

That records `apiJsonIngest`. If the journal says `"timing":"delayed"`, or if
the service only found a pre-existing file and reported
`"timing":"unknownExisting"`, omit `--capture-timing on-time`; the importer
will record `apiJsonIngestDelayed`. Importing does not authorize deletion of the
VPS artifact.
