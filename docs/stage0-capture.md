# Durable File Capture

`capture-file` makes one full leaderboard request and retains one validated gzip
JSON artifact. It does not modify SQLite.

The command loads `.env` from the current project directory. Install the package
and create configuration from the sanitized template:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
cp .env.example .env
chmod 600 .env
```

Required capture configuration:

```dotenv
ADCOM_RAW_CAPTURE_DIRECTORY=/absolute/path/to/raw-captures
ADCOM_API_BASE_URL=REPLACE_WITH_API_BASE_URL
ADCOM_API_TOKEN=REPLACE_WITH_API_TOKEN
ADCOM_API_TIMEOUT_SECONDS=30
ADCOM_ANCHOR_PLAYER_IDS=REPLACE_WITH_FIRST_PLAYER_ID,REPLACE_WITH_SECOND_PLAYER_ID
ADCOM_CAPTURE_RETRY_DELAY_SECONDS=3
```

Anchor IDs are tried from left to right. An anchor-specific HTTP 404 advances
to the next anchor. Authentication failures are terminal. Transient failures
retry the same anchor when a retry cutoff was supplied.

## Inspect URLs without a request

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --print-url
```

This prints one labeled candidate URL per anchor. It does not require the token
or an output directory and never contacts the API.

## Capture now

Use the configured permanent destination:

```bash
.venv/bin/adcom-archive capture-file --lte-guid LTE_GUID
```

Override the destination for a smoke or one-off capture:

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --output-directory /absolute/path/to/smoke-captures
```

Retry failed attempts until a cutoff:

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --retry-until 2026-08-13T16:00:00Z
```

The cutoff controls when another request may start. A request started before
the cutoff may finish after it. A successful filename has this form:

```text
LTE_GUID_YYYYMMDDTHHMMSSZ.json.gz
```

If exactly one valid final artifact already exists for the LTE in the selected
directory, the command validates and returns it without making another request.

## One-time systemd example

The examples in `deploy/systemd/` are retained for one-time emergency capture.
The service expects the project-root `.env`; replace its user, paths, LTE GUID,
and retry cutoff before installing it. A future continual scheduler will
supersede the one-time timer.

## Offline tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests use fake HTTP responses and temporary files and databases.
