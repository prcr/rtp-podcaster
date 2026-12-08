"""Collect episodes on an ordinary connection and commit them to the episodes branch.

RTP's edge challenges datacenter egress, so GitHub Actions cannot scrape rtp.pt. Run
this on a machine with an ordinary ISP connection (weekly is plenty for a show that
publishes a few episodes a week). It reads the snapshot from the ``episodes`` branch,
fetches only the episodes it does not already know about, commits the result back to
that branch, and asks the publish workflow to rebuild the feed.

The snapshot lives on its own branch so ``main`` stays free of the weekly data commits.
Nothing here touches the working tree or the checked-out branch: the commit is assembled
with git plumbing against a temporary index, so a scheduled run cannot leave the
checkout in a surprising state.
"""

import argparse
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional

from rtp_podcaster.extractor import (
    BotChallengeError,
    Episode,
    RTPPlayExtractor,
    extract_program_id,
)
from rtp_podcaster.snapshot import (
    SnapshotError,
    build_snapshot,
    dumps_snapshot,
    parse_snapshot,
    snapshot_episodes,
)

DEFAULT_SHOW_URL = "https://www.rtp.pt/play/p254/alta-tensao"
DEFAULT_MAX_EPISODES = 128
DEFAULT_DATA_BRANCH = "episodes"
DEFAULT_WORKFLOW = "publish.yml"
DEFAULT_WORKFLOW_REF = "main"
# A scheduled run appends one block a day, so a bare level prefix leaves no way to
# tell which run a line came from, or whether a run happened at all.
LOG_FORMAT = "%(asctime)s %(levelname)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S%z"
DEFAULT_LOG_RETENTION_MONTHS = 3


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Prepare the collector's command line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Scrape RTP Play from an ordinary connection and update the episode snapshot "
            "on the episodes branch, which the publish workflow builds the feed from."
        )
    )
    parser.add_argument(
        "--show-url",
        type=str,
        default=DEFAULT_SHOW_URL,
        help="Full URL of the RTP Play show page.",
    )
    parser.add_argument(
        "--snapshot-path",
        type=str,
        default=None,
        help=(
            "Path of the snapshot within the data branch. Defaults to p<program_id>_episodes.json"
        ),
    )
    parser.add_argument(
        "--max-episodes",
        type=int,
        default=DEFAULT_MAX_EPISODES,
        help="Maximum number of episodes to keep in the snapshot.",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Re-fetch every listed episode instead of only the ones not in the snapshot.",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Commit the snapshot to the data branch and trigger the publish workflow.",
    )
    parser.add_argument(
        "--jitter",
        type=int,
        default=0,
        metavar="SECONDS",
        help=(
            "Sleep a random 0..SECONDS before starting, so a scheduled run does not hit "
            "rtp.pt at the same instant every day. Default 0, i.e. start immediately."
        ),
    )
    parser.add_argument(
        "--no-trigger",
        action="store_true",
        help="Push the snapshot but do not ask the publish workflow to run.",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "Append the log to PATH, rolling it over monthly and discarding anything "
            "older than --log-retention-months. Without this the log goes to stderr."
        ),
    )
    parser.add_argument(
        "--log-retention-months",
        type=int,
        default=DEFAULT_LOG_RETENTION_MONTHS,
        metavar="MONTHS",
        help=(
            f"How many months of rotated logs to keep with --log-file "
            f"(default: {DEFAULT_LOG_RETENTION_MONTHS})."
        ),
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Also write the snapshot to this local file, for inspection.",
    )
    parser.add_argument(
        "--remote",
        type=str,
        default="origin",
        help="Git remote holding the data branch.",
    )
    parser.add_argument(
        "--data-branch",
        type=str,
        default=DEFAULT_DATA_BRANCH,
        help=f"Branch the snapshot lives on (default: {DEFAULT_DATA_BRANCH}).",
    )
    parser.add_argument(
        "--workflow",
        type=str,
        default=DEFAULT_WORKFLOW,
        help=f"Workflow to trigger after pushing (default: {DEFAULT_WORKFLOW}).",
    )
    parser.add_argument(
        "--workflow-ref",
        type=str,
        default=DEFAULT_WORKFLOW_REF,
        help=f"Ref to run the workflow from (default: {DEFAULT_WORKFLOW_REF}).",
    )
    return parser.parse_args(argv)


def git(
    logger: logging.Logger,
    *args: str,
    stdin: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Run a git command, returning stdout and raising with its stderr on failure."""
    logger.debug("Running: git %s", " ".join(args))
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        check=False,
        input=stdin,
        env={**os.environ, **(env or {})},
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed with exit code {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout.strip()


def git_probe(logger: logging.Logger, *args: str) -> tuple[int, str]:
    """Run a git command and return (exit code, stderr), for probes that expect failure."""
    logger.debug("Probing: git %s", " ".join(args))
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return result.returncode, (result.stderr or result.stdout).strip()


def fetch_data_branch(logger: logging.Logger, remote: str, branch: str) -> Optional[str]:
    """Fetch the data branch and return its commit SHA, or None if it does not exist yet.

    A missing branch and an unreachable remote have to be told apart. `git fetch` fails
    the same way for both, and treating an auth or network failure as "no branch yet"
    makes the run rebuild the snapshot from scratch and then fail the push as a
    non-fast-forward. `ls-remote --exit-code` returns 2 for a ref that simply is not
    there, and something else for a genuine failure.
    """
    code, stderr = git_probe(logger, "ls-remote", "--exit-code", remote, f"refs/heads/{branch}")
    if code == 2:
        logger.info(
            "Branch %s does not exist on %s yet; it will be created on the first push.",
            branch,
            remote,
        )
        return None
    if code != 0:
        raise RuntimeError(f"Could not reach {remote} to read branch {branch}: {stderr}")

    git(logger, "fetch", "--quiet", remote, f"refs/heads/{branch}")
    return git(logger, "rev-parse", "FETCH_HEAD")


def read_snapshot_at(logger: logging.Logger, commit: str, path: str) -> Optional[dict[str, Any]]:
    """Read the snapshot document stored at `path` in `commit`, or None if not there."""
    try:
        raw = git(logger, "show", f"{commit}:{path}")
    except RuntimeError:
        logger.info("No snapshot at %s in the data branch yet; starting a new one.", path)
        return None
    return parse_snapshot(raw, f"{commit[:8]}:{path}")


def commit_snapshot(
    logger: logging.Logger,
    remote: str,
    branch: str,
    path: str,
    content: str,
    parent: Optional[str],
    message: str,
) -> str:
    """Commit `content` to the data branch and push it, without touching the working tree."""
    # Store the new file as a loose object, then assemble a tree in a throwaway index so
    # neither the checkout nor the real index is disturbed by a scheduled run.
    blob = git(logger, "hash-object", "-w", "--stdin", stdin=content)

    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        if parent:
            git(logger, "read-tree", parent, env=env)
        git(logger, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        tree = git(logger, "write-tree", env=env)

    commit_args = ["commit-tree", tree, "-m", message]
    if parent:
        commit_args += ["-p", parent]
    commit = git(logger, *commit_args)

    try:
        git(logger, "push", remote, f"{commit}:refs/heads/{branch}")
    except RuntimeError as exc:
        if "non-fast-forward" in str(exc) or "fetch first" in str(exc):
            raise RuntimeError(
                f"{branch} moved on {remote} while this run was working. Nothing was "
                "lost; run the collector again to rebase onto the new snapshot."
            ) from exc
        raise

    return commit


def gh_workflow_run(logger: logging.Logger, workflow: str, ref: str) -> None:
    """Ask GitHub to run the publish workflow."""
    logger.debug("Running: gh workflow run %s --ref %s", workflow, ref)
    result = subprocess.run(
        ["gh", "workflow", "run", workflow, "--ref", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"gh workflow run {workflow} failed with exit code {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


def fetch_episode_metadata(
    episodes: list[Episode], extractor: RTPPlayExtractor, logger: logging.Logger
) -> None:
    """Fill in MP3 URL and description for each episode, reporting every failure."""
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {
            executor.submit(extractor.extract_episode_metadata, ep.url): ep for ep in episodes
        }
        for future in as_completed(futures):
            ep = futures[future]
            try:
                mp3_url, description = future.result()
            except BotChallengeError:
                # Nothing on this network will succeed, so stop rather than grind through
                # the rest and write a snapshot full of holes
                raise
            except Exception as exc:
                logger.error("Failed to fetch metadata for '%s' at %s: %s", ep.title, ep.url, exc)
                continue

            if mp3_url:
                ep.mp3_url = mp3_url
            else:
                logger.error("Could not locate mp3 URL for '%s' at %s", ep.title, ep.url)

            if description:
                ep.description = description


def merge_episodes(listed: list[Episode], known: list[Episode], max_episodes: int) -> list[Episode]:
    """Merge freshly listed episodes over the known ones, newest first, deduped by GUID."""
    merged: list[Episode] = []
    seen: set[str] = set()

    # Listed episodes come first: the listing is the newest view of the show
    for ep in [*listed, *known]:
        if ep.guid in seen:
            continue
        seen.add(ep.guid)
        merged.append(ep)

    return merged[:max_episodes]


def sleep_jitter(logger: logging.Logger, seconds: int) -> None:
    """Sleep a random part of `seconds`, so scheduled runs do not all start on the hour.

    Living in the collector rather than in the scheduler means it behaves the same
    however a run is started, and the delay it picked ends up in the log.
    """
    if seconds <= 0:
        return

    delay = random.randint(0, seconds)
    logger.info("Jitter: sleeping %ds of a possible %ds before starting.", delay, seconds)
    time.sleep(delay)


def collect(logger: logging.Logger, args: argparse.Namespace) -> int:
    """Refresh the snapshot and optionally push it. Returns a process exit code."""
    # Before anything reaches the network, so the whole run is displaced rather than
    # just the scrape
    sleep_jitter(logger, args.jitter)

    program_id = extract_program_id(args.show_url)
    snapshot_path = args.snapshot_path or f"p{program_id}_episodes.json"

    # The data branch holds nothing but the snapshot, so the file sits at its root
    logger.info("Reading the snapshot from %s/%s...", args.remote, args.data_branch)
    parent = fetch_data_branch(logger, args.remote, args.data_branch)

    previous: Optional[dict[str, Any]] = None
    known: list[Episode] = []
    if parent:
        # Always read the snapshot, including under --force-refresh: it is the only record
        # of episodes the listing no longer shows, and dropping it would shrink the feed.
        try:
            previous = read_snapshot_at(logger, parent, snapshot_path)
        except SnapshotError as exc:
            logger.error("%s", exc)
            return 1
        if previous:
            known = snapshot_episodes(previous)
            logger.info("Snapshot holds %d episodes.", len(known))

    extractor = RTPPlayExtractor(show_url=args.show_url)

    logger.info("Fetching show metadata...")
    show_name, image_url = extractor.get_show_metadata()
    if not show_name:
        logger.error(
            "Could not find show name in the og:title meta tag of %s. The show page did "
            "not parse as expected, so leaving the snapshot untouched.",
            args.show_url,
        )
        return 1

    logger.info("Found show name: %s", show_name)
    if not image_url:
        logger.warning("Could not find show image URL.")

    logger.info("Fetching episode listing...")
    listed = extractor.get_episode_list(max_episodes=args.max_episodes)
    logger.info("Listing returned %d entries.", len(listed))

    if not listed:
        logger.error(
            "The episode listing for program %d returned no entries, so it did not parse "
            "as expected. Leaving the snapshot untouched.",
            program_id,
        )
        return 1

    if args.force_refresh:
        # Refresh the metadata of everything on offer, while keeping the older episodes
        # the listing no longer carries
        logger.info("Flag --force-refresh active: re-fetching every listed episode.")
        to_fetch = list(listed)
    else:
        known_guids = {ep.guid for ep in known}
        to_fetch = [ep for ep in listed if ep.guid not in known_guids]

    if to_fetch:
        reason = "listed" if args.force_refresh else "not yet in the snapshot"
        logger.info("Fetching metadata for %d episode(s) %s...", len(to_fetch), reason)
        fetch_episode_metadata(to_fetch, extractor, logger)
    else:
        logger.info("Every listed episode is already in the snapshot.")

    # An episode with no audio is not worth recording; it will be retried next run
    usable = [ep for ep in to_fetch if ep.mp3_url]
    if to_fetch and not usable:
        logger.error(
            "None of the %d new episodes yielded an MP3 URL, so the episode pages did not "
            "parse as expected. Leaving the snapshot untouched.",
            len(to_fetch),
        )
        return 1

    if len(usable) < len(to_fetch):
        logger.warning(
            "Only %d of %d new episodes yielded an MP3 URL; the rest are left out and will "
            "be retried on the next run.",
            len(usable),
            len(to_fetch),
        )

    merged = merge_episodes(usable, known, args.max_episodes)
    data = build_snapshot(args.show_url, program_id, show_name, image_url, merged)
    content = dumps_snapshot(data)

    if args.out:
        from rtp_podcaster.snapshot import write_snapshot

        write_snapshot(args.out, data)
        logger.info("Wrote a local copy to %s.", args.out)

    # generated_at changes every run, so compare the episode payload rather than the whole
    # document, or every run would look like a change and produce an empty commit
    if previous is not None and previous.get("episodes") == data["episodes"]:
        logger.info("Snapshot already up to date with %d episodes. Nothing to do.", len(merged))
        return 0

    logger.info("Snapshot now holds %d episodes (%d new).", len(merged), len(usable))

    if not args.push:
        logger.info(
            "Not pushing (pass --push to commit to %s and trigger the publish workflow).",
            args.data_branch,
        )
        return 0

    message = f"data: Refresh {os.path.basename(snapshot_path)} ({len(usable)} new)"
    commit = commit_snapshot(
        logger, args.remote, args.data_branch, snapshot_path, content, parent, message
    )
    logger.info("Pushed %s to %s/%s.", commit[:8], args.remote, args.data_branch)

    if args.no_trigger:
        logger.info("Not triggering the publish workflow (--no-trigger).")
        return 0

    logger.info("Triggering %s on %s...", args.workflow, args.workflow_ref)
    gh_workflow_run(logger, args.workflow, args.workflow_ref)
    logger.info("Triggered. The publish workflow will rebuild the feed.")
    return 0


class MonthlyRotatingFileHandler(TimedRotatingFileHandler):
    """Roll the log over at the start of each calendar month.

    The stdlib handler has no monthly interval — `when` offers seconds, minutes, hours,
    days, midnight and weekdays only — so the rollover boundary is computed here instead.
    """

    def __init__(self, filename: str, backup_count: int, encoding: str = "utf-8"):
        # "D" is a placeholder: computeRollover below decides the real boundary. suffix
        # and extMatch have to agree, or getFilesToDelete finds nothing and backup_count
        # stops being enforced, which would let the history grow unbounded.
        super().__init__(
            filename, when="D", interval=1, backupCount=backup_count, encoding=encoding
        )
        self.suffix = "%Y-%m"
        self.extMatch = re.compile(r"^\d{4}-\d{2}(\.\w+)?$", re.ASCII)

    def computeRollover(self, currentTime: int) -> int:
        """Return the first instant of the month after `currentTime`."""
        now = datetime.fromtimestamp(currentTime, tz=timezone.utc).astimezone()
        year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
        return int(datetime(year, month, 1, tzinfo=now.tzinfo).timestamp())


def configure_logging(log_file: Optional[str], retention_months: int) -> None:
    """Send the log to stderr, or to a monthly-rotated file when `log_file` is given.

    Rotating in the collector rather than leaving the file to grow means a scheduled run
    needs nothing but the crontab line: no shell redirection to manage and no logrotate
    config to install on the host.
    """
    if not log_file:
        logging.basicConfig(
            level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT, force=True
        )
        return

    directory = os.path.dirname(os.path.abspath(log_file))
    os.makedirs(directory, exist_ok=True)

    # One run a day writes about nine lines, so a month per file keeps the current month
    # readable in one go while backup_count bounds the history. Rollover is decided from
    # the file's own timestamps, which is what makes it work in a process that exits
    # between runs rather than one that stays up.
    handler = MonthlyRotatingFileHandler(log_file, backup_count=max(retention_months, 0))
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
    # force=True because basicConfig is a no-op once the root logger has a handler,
    # which would leave --log-file silently writing nowhere
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def main() -> None:
    """Run the collector as a console script."""
    args = parse_args()
    configure_logging(args.log_file, args.log_retention_months)
    logger = logging.getLogger(__name__)

    if args.jitter < 0:
        logger.error("--jitter must not be negative (got %d).", args.jitter)
        sys.exit(2)
    if args.log_retention_months < 1:
        logger.error(
            "--log-retention-months must be at least 1 (got %d).", args.log_retention_months
        )
        sys.exit(2)

    try:
        sys.exit(collect(logger, args))
    except BotChallengeError as exc:
        logger.error("%s", exc)
        logger.error(
            "Run this from a machine on an ordinary ISP connection. A VPS, cloud runner "
            "or other datacenter host will always be challenged."
        )
        sys.exit(1)
    except FileNotFoundError as exc:
        # git or gh missing from PATH, which is easy to hit from cron
        logger.error("Required command not found: %s", exc)
        sys.exit(1)
    except RuntimeError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    except Exception as exc:
        logger.exception("Aborting: unexpected %s while collecting episodes.", type(exc).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
