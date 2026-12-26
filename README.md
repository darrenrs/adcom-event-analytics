# AdCom Event Analytics

Saves and archives the leaderboards of limited-time events (LTEs) in the idle game AdVenture Communist. A public statistics website on top of the archive is planned and will be part of this repository.

This repository contains code only. It has no leaderboard data, player IDs, game files or credentials.

## Setup

Requires Python 3.12 or later. The commands below are for macOS and Linux.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp .env.example .env
```

Fill in `.env` before running anything; each setting is explained in the file. You need your own access to the game's leaderboard API. Keep the database and captured files outside the repository.

Create or migrate the database:

```bash
.venv/bin/adcom-archive db-init
```

## Usage

`adcom-archive COMMAND --help` lists every option.

| Command | Purpose |
|---|---|
| `sync-schedule` | Add and update events from the game's schedule |
| `capture-scheduled` | Keep running and save every event's results when it ends |
| `capture-file` | Save one event's results now |
| `ingest-json` | Import saved results files |
| `ingest-csv` | Import older CSV exports |
| `enrich-registration` | Look up when each known player joined and their shortboard |
| `missing-archive` | Look up individual players in events the game has already archived |
| `db-init` | Create or migrate the database |
| `db-check` | Check the database's structure and integrity |

From a finished event to the archive:

1. `capture-scheduled` saves the full results as a compressed JSON file. It asks as each player in `ADCOM_ANCHOR_PLAYER_IDS` in turn, because the game only answers for a player who took part.
2. `ingest-json` imports the file. Try it with `--dry-run` first.
3. `enrich-registration` makes one request per player, at the rate set in `.env`. It can be stopped and continued.

`tools/trophy_maximums.py` estimates the most trophies a player could realistically earn in each event. It needs the game's own balance files, which are not included.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

The tests use small made-up data and never contact the game.

## Documentation

- [`docs/schema.md`](docs/schema.md): what every table and field means, and how each kind of source is imported
- [`docs/stage5-vps-deployment.md`](docs/stage5-vps-deployment.md): running the capture service on a server
- [`docs/known-player-count-discrepancies.md`](docs/known-player-count-discrepancies.md): events whose player counts differ from the game's

The other files in `docs/` are the specifications each part was built from.

## License

MIT, see [LICENSE](LICENSE).

This material is not official and is not endorsed by Hyper Hippo. For more information, see [Hyper Hippo's Fan Content Policy](https://hyperhippo.com/fan-content-policy/).
