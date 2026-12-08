# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Read this first: rtp.pt cannot be scraped from CI

Since 2026-11-26 RTP has had **Fastly Bot Management** in front of `rtp.pt`. Requests from
datacenter egress — GitHub Actions runners, any VPS — receive a ~3 KB JavaScript
interstitial at **HTTP 200** instead of the page, carrying the markers `Client Challenge`
and `/_fs-ch-`. An ordinary ISP connection is served normally.

Because it arrives as a 200, `raise_for_status()` cannot catch it;
`RTPPlayExtractor.fetch` detects the markers and raises `BotChallengeError`.

This was investigated thoroughly: 14 request variants (cache-buster param,
`Cache-Control: no-cache`, `Accept-Language: pt-PT`, no cookie, `Accept`/`Referer`,
no `page` param, identity encoding, session ordering, all combined) were tried from a
runner and **every one returned the same challenge**. There is no request-shaping
workaround, and defeating the challenge itself is out of scope. Do not propose header
tricks, cache-busting or a headless browser to get CI scraping again.

The feed is therefore produced in two steps.

## How the feed gets updated

```
home machine (ordinary ISP)                  GitHub
---------------------------                  ------
rtp-collect --push
  read snapshot from origin/episodes
  scrape rtp.pt for what is missing
  commit p254_episodes.json  ──push──▶       episodes branch   (data only)
  gh workflow run publish.yml ─trigger──▶    publish workflow  (on main)
                                               checks out main + episodes
                                               rtp-podcaster --from-snapshot
                                               deploy to GitHub Pages
```

The `episodes` branch is an orphan branch holding nothing but `p254_episodes.json` at its
root, which keeps `main`'s history free of the weekly data commits. Actions reads workflow
files from the ref that was pushed, so a push to a data-only branch cannot trigger
anything — hence the explicit `gh workflow run` rather than a push trigger.

## Commands

```bash
# Install dependencies (including dev tools)
uv sync

# Run all unit tests (excluding live/network tests)
uv run pytest -m "not live"

# Run a single test file
uv run pytest tests/test_extractor.py

# Run a single test by name
uv run pytest tests/test_extractor.py::test_parse_rtp_date

# Run live integration tests (needs an ordinary ISP connection; skips when challenged)
uv run pytest -m "live"

# Lint and format checks
uv run ruff check .
uv run ruff format --check .
uv run mypy .

# Collect episodes (run on an ordinary connection, not a VPS or a runner)
uv run rtp-collect                 # report only, writes nothing
uv run rtp-collect --push          # commit to the episodes branch and trigger publishing
uv run rtp-collect --push --no-trigger
uv run rtp-collect --out /tmp/snapshot.json
uv run rtp-collect --push --jitter 900 --log-file ~/rtp-collect.log   # scheduled use

# Build the feed from the snapshot (what CI runs; makes no requests to rtp.pt)
git show origin/episodes:p254_episodes.json > /tmp/snapshot.json
uv run rtp-podcaster --from-snapshot /tmp/snapshot.json

# Scrape rtp.pt directly (only works from an ordinary connection)
uv run rtp-podcaster
uv run rtp-podcaster --show-url https://www.rtp.pt/play/p254/alta-tensao --max-episodes 5
```

On an older Raspberry Pi (ARMv6) `uv` has no build, so run the module from the checkout:
`PYTHONPATH=src python3 -m rtp_podcaster.collect --push`. The collector needs only
`requests` and `beautifulsoup4`; `feedgen`/`feedparser`/`lxml` are used for feed
generation, which happens in CI, so `lxml` never has to be compiled there.

## Architecture

1. **`extractor.py`** — `RTPPlayExtractor` fetches the show's episode listing from
   `rtp.pt/play/bg_l_ep/?listProgram=<id>`, then visits each episode page to find its MP3
   URL (via JS regex on `f = "..."` or fallback JSON key search in `<script>` tags) and
   description (by CSS class: `vod-description`, `sinopse-text`, `podcast-description`).
   Show metadata (name, image) comes from `og:title` / `og:image` meta tags on the show
   page. `fetch` raises `BotChallengeError` when the edge returns the bot challenge.

2. **`snapshot.py`** — reads and writes the committed episode snapshot. Schema-versioned
   (`SNAPSHOT_SCHEMA`), so an older generator refuses a newer file rather than misreading
   it. `parse_snapshot` names its source in every error, and rejects a document that is
   malformed, of an unknown schema, or has an episode without a URL. Written with
   `indent=2`, `ensure_ascii=False` and a trailing newline so each commit is a legible
   diff.

3. **`collect.py`** — the home-side collector (`rtp-collect`). Reads the snapshot out of
   `origin/episodes` with `git show`, fetches only the episodes missing from it, merges
   newest-first deduped by GUID, and commits back to that branch. It writes with git
   plumbing against a temporary index (`hash-object` → `read-tree`/`update-index`/
   `write-tree` → `commit-tree` → `push`), so **it never touches the working tree, the
   real index or the checked-out branch** — which is what makes it safe to run from cron
   on a machine someone also uses.

4. **`generator.py`** — `RSSGenerator` reads the published feed into plain dicts
   (`read_existing_entries`), prepends new episodes, deduplicates by GUID, truncates to
   `max_episodes`, and writes RSS 2.0 XML via `feedgen` (with iTunes podcast extensions).
   Entries without an audio enclosure are dropped with a warning naming them. Pass
   `existing_entries` to reuse a feed the caller already read, which is what `__main__`
   does so the file is parsed once per run rather than twice.

5. **`__main__.py`** — parses CLI args and orchestrates the run. Episode discovery comes
   either from a snapshot (`load_from_snapshot`, no network at all) or from rtp.pt
   (`scrape_from_rtp`); everything after that — GUID filtering, the merge, truncation,
   writing — is shared. New episode metadata is fetched in parallel with a 4-worker
   `ThreadPoolExecutor`. All output feeds are written to `public/rtp-podcaster/` and the
   output filename defaults to `p<program_id>_feed.xml`.

### Key design details

- **Failures are loud, and never touch the feed.** A show page with no `og:title`, an
  empty episode listing, no new episode yielding an MP3 URL, and any unexpected exception
  each abort with their own error message and a `::error::` GitHub Actions annotation. A
  zero-episode result used to be indistinguishable from "nothing new", which let the job
  report success for seven days while publishing a stale feed. Do not relax these checks
  to make a red job green.
- **Partial failures are deliberately non-fatal.** If some episodes resolve and others do
  not, the good ones are published and the run exits 0 with a warning. GUIDs are episode
  URLs, so a dropped episode is never recorded and is retried next run. A non-zero exit
  would skip the deploy step, so failing there would publish nothing at all.
- **Worker results must be collected.** An exception left inside a `ThreadPoolExecutor`
  future is discarded silently, which dropped episodes with nothing in the log. Futures
  are collected via `as_completed` and logged with `logger.exception`.
- **One extractor per run.** `RTPPlayExtractor` owns a `requests.Session`; a second
  instance means a second session, losing connection reuse and the cookies RTP sets on
  the show page. The extractor is created once in `run()` and passed down.
- **Incremental updates**: only episodes whose GUID (= episode URL) is not already known
  are fetched and processed. `--force-refresh` on `rtp-podcaster` rebuilds the feed from
  scratch; `--force-refresh` on `rtp-collect` re-fetches every *listed* episode but still
  reads the existing snapshot, since that is the only record of episodes the listing no
  longer carries — dropping it would shrink the feed.
- **GUID identity**: episode URLs are used as GUIDs; deduplication is URL-based, and the
  generator dedupes again so an unfiltered caller cannot publish the same episode twice.
- **Scheduled runs jitter in the collector.** `--jitter SECONDS` sleeps a random
  0..SECONDS before the first remote call, so a daily job does not hit rtp.pt at the same
  instant every day. It is off by default, behaves the same however a run is scheduled,
  and logs the delay it picked.
- **The collector owns its log.** `--log-file` rolls the file over at the start of each
  calendar month and keeps `--log-retention-months` (3) of history, so a scheduled run
  needs no shell redirection and no logrotate config on the host. Lines are timestamped
  because one run a day appends to the same file. Two traps are handled in
  `MonthlyRotatingFileHandler` and `configure_logging`:
  - the stdlib `TimedRotatingFileHandler` has **no monthly interval** (`when` offers
    seconds through weekdays), so `computeRollover` is overridden to return the first
    instant of the next month, and `suffix`/`extMatch` are changed together — if they
    disagree, `getFilesToDelete` matches nothing and the history grows unbounded despite
    `backupCount`;
  - `basicConfig` is a no-op once the root logger has a handler, so it is called with
    `force=True`, otherwise `--log-file` would be accepted and silently write nowhere.
- **One listing page**: `get_episode_list` requests only `page=1`, which carries about a
  dozen episodes, so `--max-episodes` is an upper bound on *retention*, not a discovery
  depth — asking for 128 still returns one page. The snapshot accumulates older episodes
  across runs, which is what lets the feed grow past a single page. Rebuilding from
  scratch by scraping therefore cannot recover more than one page; rebuild from the
  snapshot instead.
- **Per-episode artwork is applied to every entry.** Entries read back from the feed carry
  no artwork of their own, so setting `itunes:image` only on newly added episodes left the
  published feed tagged on just the handful from the most recent run. It is now set on
  every entry, and an existing feed heals on the next full rebuild, not on an incremental
  run (which exits before rewriting when there is nothing new).
- **Enclosure length is published as `0`.** RSS wants a length, and measuring it would
  mean a HEAD request per episode against a host that challenges automated traffic.
- **Live vs. unit tests**: tests needing network access are marked `@pytest.mark.live` and
  excluded from CI's standard run (`-m "not live"`). The live suite **skips** when it
  detects the bot challenge, since it cannot exercise the DOM on a network that is never
  served it; a page that arrives but no longer parses still fails, which is the drift the
  test exists to catch. Consequence: nothing in CI watches for RTP markup drift — the
  collector is now that canary, and it fails loudly at home.
- **Output location**: always `public/rtp-podcaster/<filename>`. The `--output` flag
  accepts a filename only (no path); subdirectories are ignored via `os.path.basename`.
- **CI publishes to GitHub Pages**: `publish.yml` has no daily cron, because a scrape from
  Actions can never succeed. It runs on `workflow_dispatch` (which is what the collector
  triggers) and on pushes to `main` touching `src/**`. `rebuild.yml` rebuilds the whole
  feed from the snapshot on demand.
