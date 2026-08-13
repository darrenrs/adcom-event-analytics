# Stage 0: One-LTE File Capture

This command makes one full leaderboard request and retains one validated gzip JSON artifact. It does not create or modify SQLite.

## Install locally or on the VPS

Python 3.12 or later is required. The capture command has no third-party runtime dependencies.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
```

## Inspect the exact URL without sending a request

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --player-id PLAYER_ID \
  --api-base-url API_BASE_URL \
  --output-directory /absolute/path/to/raw-captures \
  --print-url
```

`--print-url` always exits without contacting the API.

## Authentication

Real requests require the same `_token` HTTP header used by the original exporter. The capture command reads its value from `ADCOM_API_TOKEN`:

```bash
export ADCOM_API_TOKEN='REPLACE_WITH_API_TOKEN'
```

The API origin may instead be supplied through `ADCOM_API_BASE_URL`. Neither
configuration value has a repository default. The token is never included in
the command line, URL, artifact filename, or application logs. Do not commit
either value to the repository.

## Make an immediate test capture

First run the `--print-url` form and inspect the URL. Remove `--print-url` only when ready to send that request:

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --player-id PLAYER_ID \
  --api-base-url API_BASE_URL \
  --output-directory /absolute/path/to/raw-captures
```

On success, standard output contains the artifact path, player count, response-completion time, SHA-256, and requested URL. The final filename has this form:

```text
LTE_GUID_YYYYMMDDTHHMMSSZ.json.gz
```

If a validated final artifact already exists for that LTE GUID, the command verifies it and exits successfully without making another request.

## Failed-attempt retry window

The production invocation can retry failed or invalid responses until a cutoff:

```bash
.venv/bin/adcom-archive capture-file \
  --lte-guid LTE_GUID \
  --player-id PLAYER_ID \
  --api-base-url API_BASE_URL \
  --output-directory /absolute/path/to/raw-captures \
  --retry-until 2026-08-13T16:00:00Z \
  --timeout-seconds 30 \
  --retry-delay-seconds 3
```

The cutoff controls when another request may start. A request started before the cutoff is allowed to complete and, if valid, is retained. The response-completion timestamp determines later classification as on-time or delayed.

## systemd templates

Examples are under `deploy/systemd/`:

- `adcom-stage0-capture.service.example`
- `adcom-stage0-capture.timer.example`
- `adcom-stage0-capture.env.example`

Before installing them:

1. replace the service user and installation paths;
2. enter the August 13 LTE GUID in the environment file;
3. confirm the anchor player ID;
4. place the API token and API base URL in `/etc/adcom-stage0-capture.env` and restrict that file to the service user and root with mode `0600`;
5. create the raw-capture directory and make it writable by the service user;
6. decide the retry cutoff;
7. use `--print-url` to inspect the exact production URL;
8. test an immediate capture against an available leaderboard.

The timer uses `2026-08-13 15:59:00 UTC`, an accuracy of one second, and persistent execution after a reboot. The service retries internal request failures until the configured cutoff. systemd also restarts an unexpectedly crashed process, subject to its start limit.

## Offline tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The tests use an in-process fake response and send no API requests.
