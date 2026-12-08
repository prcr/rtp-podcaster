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

The feed is therefore produced in two steps, and the episode snapshot lives on its own
`episodes` branch so `main`'s history stays free of the weekly data commits:

```
home machine                                 GitHub
------------                                 ------
rtp-collect --push
  read snapshot from origin/episodes
  scrape rtp.pt for what is missing
  commit p254_episodes.json  ──push──▶       episodes branch   (data only)
  gh workflow run publish.yml ─trigger──▶    publish workflow  (on main)
                                               checks out main + episodes
                                               rtp-podcaster --from-snapshot
                                               deploy to GitHub Pages
```

1. **Collect**, on a machine with an ordinary connection: `rtp-collect` reads the
   snapshot from `origin/episodes`, fetches only the episodes missing from it, commits
   the result back to that branch, and triggers the publish workflow.
2. **Publish**, in CI: the workflow checks out `main` for the code and `episodes` for
   the snapshot, runs `rtp-podcaster --from-snapshot`, and deploys. It makes no requests
   to rtp.pt.

The `episodes` branch holds nothing but `p254_episodes.json` at its root. The collector
writes to it with git plumbing against a temporary index, so it never touches your
working tree, your index or your checked-out branch — safe to run from cron on a machine
you also use, whatever branch you happen to have checked out.

Why the collector triggers the workflow rather than the push doing it: Actions reads
workflow files from the ref that was pushed, so a push to a data-only branch cannot
trigger anything. Triggering explicitly keeps the branch free of workflow files.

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

Without `--push` it reports what it found and writes nothing. Add `--out local.json` to
drop a copy on disk for inspection.

Daily is cheap, since a run with nothing new writes nothing and makes about seven
requests. A crontab entry for 06:45 with up to 30 minutes of jitter, so the run lands
somewhere in 06:45–07:15 rather than on the hour every day:

```
0 7 * * * cd /path/to/rtp-podcaster && git pull --ff-only --quiet origin main; /path/to/uv run rtp-collect --push --jitter 900 --log-file /path/to/rtp-collect.log 2>> /path/to/rtp-collect.err
```

`--jitter` picks the delay inside the collector, so it works the same however the run is
scheduled, and the chosen delay is written to the log.

`--log-file` appends to the given path, rolls it over at the start of each calendar
month and keeps `--log-retention-months` of history (3 by default), so the log does not
grow without bound and no logrotate config is needed on the host. Rotated files are
named for their month, e.g. `rtp-collect.log.2026-12`. Each line is timestamped, since a
scheduled run appends one block a day to the same file. Without `--log-file` the log
goes to stderr as before.

The `git pull` picks up fixes before the run. It is separated by `;` rather than `&&` on
purpose: if the pull fails — no network, a dirty tree, a detached HEAD — the collector
still runs against the code already on disk, which is better than skipping the day
entirely. Pull errors land in the `.err` file, which also catches anything that fails
before logging is configured.

### Running without uv

`uv` has no ARMv6 build, so on an older Raspberry Pi run the module straight from the
checkout. The collector needs only `requests` and `beautifulsoup4` — `feedgen`,
`feedparser` and `lxml` are used for feed generation, which happens in CI:

```bash
sudo apt install python3-bs4            # requests is usually already present
cd /path/to/rtp-podcaster && PYTHONPATH=src python3 -m rtp_podcaster.collect --push
```

### Credentials for an unattended run

The collector pushes to the data branch and calls `gh`, so cron needs both to work
without a prompt. If the remote is HTTPS, `gh auth setup-git` makes git authenticate
through `gh`'s own token, which avoids an ssh key with a passphrase that cron cannot
unlock. Note that this stores the token in `~/.config/gh/hosts.yml` in plaintext —
decide whether that is acceptable on the machine in question. Git also needs an identity
for the commit:

```bash
gh auth setup-git
git config --global user.name  "Your Name"
git config --global user.email "you@example.com"
```

Commits made this way are unsigned, so they appear unverified on GitHub. A branch
protection rule requiring signed commits on `episodes` would block the collector.

If you run it from a VPS or any datacenter host it stops with a clear error, because
that network is challenged:

```
ERROR: RTP answered https://www.rtp.pt/play/p254/alta-tensao with its bot-detection
       challenge instead of the page. ...
ERROR: Run this from a machine on an ordinary ISP connection. ...
```

### Collector options

- `--show-url`: Full URL of the RTP Play show page (default: `https://www.rtp.pt/play/p254/alta-tensao`).
- `--snapshot-path`: Path within the data branch (default: `p<program_id>_episodes.json`).
- `--max-episodes`: Maximum episodes to keep in the snapshot (default: `128`). RTP serves
  only one listing page (about a dozen episodes), so this caps retention rather than how
  far back a single run can see; the snapshot grows past one page by accumulating.
- `--force-refresh`: Re-fetch metadata for every listed episode instead of only the unknown ones. The existing snapshot is still read, so episodes the listing no longer carries are kept.
- `--push`: Commit to the data branch and trigger the publish workflow.
- `--jitter SECONDS`: Sleep a random 0..SECONDS before starting. Default 0.
- `--log-file PATH`: Append the log to PATH, rotated monthly. Without it the log goes to stderr.
- `--log-retention-months MONTHS`: Months of rotated logs to keep (default 3).
- `--no-trigger`: Push, but do not ask the workflow to run.
- `--out`: Also write the snapshot to a local file, for inspection.
- `--remote` / `--data-branch`: Where the snapshot lives (default: `origin` / `episodes`).
- `--workflow` / `--workflow-ref`: What to trigger (default: `publish.yml` on `main`).

## Usage

To build the feed from the committed snapshot, which is what CI does and needs no network
access to rtp.pt:

```bash
git show origin/episodes:p254_episodes.json > /tmp/snapshot.json
uv run rtp-podcaster --from-snapshot /tmp/snapshot.json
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
  When scraping, only one listing page is available, so this is an upper bound rather than a target.
- `--force-refresh`: Disregard the historical feed metadata and rebuild the entire feed from scratch.
- `--from-snapshot`: Build the feed from a committed JSON snapshot instead of scraping rtp.pt.

Example:
```bash
uv run rtp-podcaster --output custom_feed.xml --max-episodes 5
```
