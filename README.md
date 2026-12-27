# AdCom Event Analytics

Saves and archives the leaderboards of limited-time events (LTEs) in the idle game AdVenture Communist, and shows statistics from the archive on a website.

The repository has two Python packages:

- `src/adcom_archive`: captures results from the game and keeps them in an SQLite database, the archive
- `src/adcom_analytics`: the website, and the import service that turns every finished event into statistics. It uses `adcom_archive`, never the other way around

This repository contains code only. It has no leaderboard data, player IDs, game files or credentials.

## Setup

Requires Python 3.12 or later. The commands below are for macOS and Linux.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[site]"
cp .env.example .env
```

`[site]` adds what the website needs. A computer that only captures results can leave it out.

Fill in `.env` before running anything; each setting is explained in the file. You need your own access to the game's leaderboard API. Keep the database and captured files outside the repository.

Create or migrate the database:

```bash
.venv/bin/adcom-archive db-init
```

## Archive

`adcom-archive COMMAND --help` lists every option.

| Command | Purpose |
|---|---|
| `sync-schedule` | Add and update events from the game's schedule |
| `capture-scheduled` | Keep running and save every event's results when it ends |
| `capture-file` | Save one event's results now |
| `ingest-json` | Import saved results files |
| `ingest-csv` | Import older CSV exports |
| `enrich-registration` | Look up when each known player joined and their shortboard |
| `shortboard-places` | Work out every player's place in their shortboard |
| `missing-archive` | Look up individual players in events the game has already archived |
| `balance-sync` | Save the balance files that the asset server has now |
| `balance-load` | Save older balance files from a folder |
| `game-version` | Correct the day from which a game version counts |
| `maximums` | Estimate the most trophies a player could realistically earn in each event |
| `db-init` | Create or migrate the database |
| `db-check` | Check the database's structure and integrity |

`capture-scheduled` saves the full results as a compressed JSON file. It asks as each player in `ADCOM_ANCHOR_PLAYER_IDS` in turn, because the game only answers for a player who took part. The import service does everything after that.

Event icons, names and balance files come from an [adcom-assets](https://github.com/darrenrs/adcom-assets) server. Game files are not part of this repository.

## Website

| Command | Purpose |
|---|---|
| `adcom-analytics build` | Bring the site's data up to date with the archive |
| `adcom-analytics serve` | Run the website on port 3000 |
| `adcom-analytics import-service` | Keep running and import every captured event |

To see the website, build its data once and start it:

```bash
.venv/bin/adcom-analytics build --workers 8
```

```bash
.venv/bin/adcom-analytics serve
```

The website reads two things: files in `ADCOM_SITE_DATA_DIRECTORY`, made in advance, and one player's results from the archive when a visitor opens that player. It never writes, and nothing a visitor does causes a request to the game.

The import service looks for new files in the capture folder every minute. For each one it:

1. imports the results, unless there are fewer than 1,000 players
2. downloads the Rev Rush calendar and estimates the maximum trophies
3. adds the event to the totals and the site, where it is shown as "Processing"
4. asks the game for each player's details, at the rate set in `.env`
5. works out the shortboard places and shows the event as "Complete"

It can be stopped at any moment and continues where it left off. An event that failed is shown as "Error" and tried again later, and the reason is in the service's log. If something about an old event changes, all totals are built again in a new file, and the site switches to it when it is ready.

To run both in Docker, fill in the last part of `.env` and start them:

```bash
COMMIT_HASH=$(git rev-parse --short=7 HEAD) docker compose up -d --build
```

The website works at the root of a domain or in any folder of it, without a setting. For a folder, nginx has to take the folder's name off, which the slash at the end of `proxy_pass` does:

```nginx
location /adcom-event-analytics/ {
    proxy_pass http://127.0.0.1:3000/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

### Code

| Where | What |
|---|---|
| `archive.py` | Reads events from the archive |
| `rules.py` | Event types, Bracket Score, shortboard groups |
| `issue_notices.json` | Events with a known issue |
| `totals.py` | One row per player, and the statistics from them |
| `event_files.py`, `icons.py` | The files of one event, and the icons |
| `site_data.py` | Builds all files and publishes them together |
| `players.py`, `website.py` | One player's results, and the web server |
| `import_service.py` | The steps after an event |
| `daemons.py` | Whether the capture and import services are running, shown at the top of the site |
| `web/` | The pages, in plain HTML, CSS and JavaScript without a build step |

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

The tests use small made-up data and never contact the game. They need the `[site]` packages. Two of them also need Node.js and are skipped without it.

## Documentation

- [`docs/schema.md`](docs/schema.md): what every table and field means, and how each kind of source is imported
- [`docs/stage5-vps-deployment.md`](docs/stage5-vps-deployment.md): running the capture service on a server
- [`docs/known-player-count-discrepancies.md`](docs/known-player-count-discrepancies.md): events whose player counts differ from the game's

The other files in `docs/` are the specifications each part was built from.

## License

MIT, see [LICENSE](LICENSE).

This material is not official and is not endorsed by Hyper Hippo. For more information, see [Hyper Hippo's Fan Content Policy](https://hyperhippo.com/fan-content-policy/).
