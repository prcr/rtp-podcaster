# RTP Podcaster

[![Coverage Status](https://coveralls.io/repos/github/prcr/rtp-podcaster/badge.svg?branch=main)](https://coveralls.io/github/prcr/rtp-podcaster?branch=main)

Generates an RSS 2.0 podcast feed for RTP Play shows.
It scrapes the episodes list, retrieves the mp3 for new episodes,
and updates a `p<program_id>_feed.xml` file.

## How the feed gets updated

Since 2026-11-26 RTP has had Fastly Bot Management in front of `rtp.pt`. Requests from
datacenter egress — GitHub Actions runners, any VPS — get a JavaScript "Client
Challenge" interstitial at HTTP 200 instead of the page, so **CI cannot scrape rtp.pt**.
An ordinary ISP connection is served normally.

The feed is therefore produced in two steps:

```
home machine                          GitHub
------------                          ------
rtp-collect --push                    publish workflow
  scrape rtp.pt            ──push──▶  rtp-podcaster --from-snapshot
  update data/p254_episodes.json        build feed from the JSON
  commit + push                         deploy to GitHub Pages
```

1. **Collect**, on a machine with an ordinary connection: `rtp-collect` scrapes the show,
   merges what it finds into `data/p<program_id>_episodes.json`, and pushes it.
2. **Publish**, in CI: pushing that file triggers `.github/workflows/publish.yml`, which
   runs `rtp-podcaster --from-snapshot` and deploys. It makes no requests to rtp.pt.

The snapshot is committed, so every refresh is an ordinary diff you can review or revert.

## Requirements

This repository uses [`uv`](https://github.com/astral-sh/uv) as the package manager and dependency resolver. You can install `uv` by following [their official instructions](https://docs.astral.sh/uv/getting-started/installation/).

## Setup & Development

To setup the virtual environment and install all dependencies (including dev tools like `pytest` and `ruff`):

```bash
uv sync
```

To install the pre-commit git hooks to auto-format your code automatically:

```bash
uv run pre-commit install
```

To run tests and lint checks manually:

```bash
uv run pytest
uv run ruff check .
```

## Collecting episodes (run this at home)

Run this from a clone on a machine with an ordinary ISP connection:

```bash
uv run rtp-collect --push
```

It pulls the latest snapshot, fetches only the episodes not already in it, writes the
updated JSON, commits and pushes. Pushing triggers the publish workflow, which rebuilds
and deploys the feed.

Without `--push` it writes the file and stops, so you can inspect the diff first.

Weekly is plenty for a show that airs a few episodes a week. A crontab entry for Mondays
at 09:00:

```
0 9 * * 1 cd /path/to/rtp-podcaster && /path/to/uv run rtp-collect --push >> /tmp/rtp-collect.log 2>&1
```

Cron has no access to your interactive ssh-agent, so the push needs a key it can use —
either an agent your cron session can reach, or a deploy key dedicated to this
repository. Decide which fits your setup; don't put a passphrase in the crontab.

If you run it from a VPS or any datacenter host it will stop with a clear error, because
that network is challenged:

```
ERROR: RTP answered https://www.rtp.pt/play/p254/alta-tensao with its bot-detection
       challenge instead of the page. ...
ERROR: Run this from a machine on an ordinary ISP connection. ...
```

### Collector options

- `--show-url`: Full URL of the RTP Play show page (default: `https://www.rtp.pt/play/p254/alta-tensao`).
- `--snapshot`: Snapshot path (default: `data/p<program_id>_episodes.json`).
- `--max-episodes`: Maximum episodes to keep in the snapshot (default: `128`).
- `--force-refresh`: Re-fetch every listed episode instead of only the unknown ones.
- `--push`: Commit and push the snapshot, triggering the publish workflow.
- `--no-pull`: Skip refreshing the checkout before reading the snapshot.
- `--remote` / `--branch`: Where to pull from and push to (default: `origin` / `main`).

## Usage

To build the feed from the committed snapshot, which is what CI does and needs no network
access to rtp.pt:

```bash
uv run rtp-podcaster --from-snapshot data/p254_episodes.json
```

To scrape rtp.pt directly, which only works from an ordinary connection:

```bash
uv run rtp-podcaster
```

### Options

You can override the default behavior using command-line arguments:

- `--output`: Define the filename for the generated feed (default: `p<program_id>_feed.xml`). All feeds are saved within the `public/rtp-podcaster/` directory.
- `--show-url`: Full URL of the RTP Play show page (default: `https://www.rtp.pt/play/p254/alta-tensao`). The program ID is extracted from this URL.
- `--max-episodes`: Set the maximum number of episodes to index in the feed (default: `128`).
- `--force-refresh`: Disregard the historical feed metadata and rebuild the entire feed from scratch.
- `--from-snapshot`: Build the feed from a committed JSON snapshot instead of scraping rtp.pt.

Example:
```bash
uv run rtp-podcaster --output custom_feed.xml --max-episodes 5
```
