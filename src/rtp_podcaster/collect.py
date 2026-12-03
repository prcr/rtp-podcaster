"""Collect episodes on an ordinary connection and commit them as a JSON snapshot.

RTP's edge challenges datacenter egress, so GitHub Actions cannot scrape rtp.pt. Run
this on a machine with an ordinary ISP connection (weekly is plenty for a show that
publishes a few episodes a week). It refreshes the committed snapshot, fetches only the
episodes it does not already know about, and pushes the result, which triggers the
publish workflow and rebuilds the feed.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from rtp_podcaster.extractor import (
    BotChallengeError,
    Episode,
    RTPPlayExtractor,
    extract_program_id,
)
from rtp_podcaster.snapshot import (
    SnapshotError,
    build_snapshot,
    load_snapshot,
    snapshot_episodes,
    write_snapshot,
)

DEFAULT_SHOW_URL = "https://www.rtp.pt/play/p254/alta-tensao"
DEFAULT_MAX_EPISODES = 128
SNAPSHOT_DIR = "data"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Prepare the collector's command line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Scrape RTP Play from an ordinary connection and update the committed JSON "
            "snapshot that the publish workflow builds the feed from."
        )
    )
    parser.add_argument(
        "--show-url",
        type=str,
        default=DEFAULT_SHOW_URL,
        help="Full URL of the RTP Play show page.",
    )
    parser.add_argument(
        "--snapshot",
        type=str,
        default=None,
        help="Snapshot path. Defaults to data/p<program_id>_episodes.json",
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
        help="Commit and push the updated snapshot, which triggers the publish workflow.",
    )
    parser.add_argument(
        "--no-pull",
        action="store_true",
        help="Skip refreshing the checkout before reading the snapshot.",
    )
    parser.add_argument(
        "--remote",
        type=str,
        default="origin",
        help="Git remote to pull from and push to.",
    )
    parser.add_argument(
        "--branch",
        type=str,
        default="main",
        help="Git branch to pull from and push to.",
    )
    return parser.parse_args(argv)


def git(logger: logging.Logger, *args: str) -> str:
    """Run a git command, returning stdout and raising with its stderr on failure."""
    logger.debug("Running: git %s", " ".join(args))
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed with exit code {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout.strip()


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


def collect(logger: logging.Logger, args: argparse.Namespace) -> int:
    """Refresh the snapshot and optionally push it. Returns a process exit code."""
    program_id = extract_program_id(args.show_url)
    snapshot_path = args.snapshot or os.path.join(SNAPSHOT_DIR, f"p{program_id}_episodes.json")

    if args.push and not args.no_pull:
        # Start from the committed state so the push is a fast-forward
        logger.info("Refreshing %s/%s before reading the snapshot...", args.remote, args.branch)
        git(logger, "pull", "--ff-only", args.remote, args.branch)

    known: list[Episode] = []
    if os.path.exists(snapshot_path) and not args.force_refresh:
        try:
            known = snapshot_episodes(load_snapshot(snapshot_path))
            logger.info("Snapshot %s holds %d episodes.", snapshot_path, len(known))
        except SnapshotError as exc:
            logger.error("%s", exc)
            return 1
    elif args.force_refresh:
        logger.info("Flag --force-refresh active: re-fetching every listed episode.")
    else:
        logger.info("No snapshot at %s yet, starting a new one.", snapshot_path)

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

    known_guids = {ep.guid for ep in known}
    to_fetch = [ep for ep in listed if ep.guid not in known_guids]

    if to_fetch:
        logger.info("Fetching metadata for %d episode(s) not yet in the snapshot...", len(to_fetch))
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

    # Compare episode payloads only: generated_at changes on every run and would make
    # every run look like a change
    previous_episodes = None
    if os.path.exists(snapshot_path):
        try:
            with open(snapshot_path, encoding="utf-8") as handle:
                previous_episodes = json.load(handle).get("episodes")
        except (OSError, json.JSONDecodeError):
            previous_episodes = None

    if previous_episodes == data["episodes"]:
        logger.info("Snapshot already up to date with %d episodes. Nothing to do.", len(merged))
        return 0

    write_snapshot(snapshot_path, data)
    logger.info("Wrote %s with %d episodes (%d new).", snapshot_path, len(merged), len(usable))

    if not args.push:
        logger.info("Not pushing (pass --push to commit and trigger the publish workflow).")
        return 0

    logger.info("Committing and pushing %s...", snapshot_path)
    git(logger, "add", "--", snapshot_path)
    if not git(logger, "status", "--porcelain", "--", snapshot_path):
        logger.info("Git reports no change to %s. Nothing to push.", snapshot_path)
        return 0

    summary = f"data: Refresh {os.path.basename(snapshot_path)} ({len(usable)} new)"
    git(logger, "commit", "-m", summary)
    git(logger, "push", args.remote, f"HEAD:{args.branch}")
    logger.info("Pushed. The publish workflow will rebuild the feed.")
    return 0


def main() -> None:
    """Run the collector as a console script."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logger = logging.getLogger(__name__)
    args = parse_args()

    try:
        sys.exit(collect(logger, args))
    except BotChallengeError as exc:
        logger.error("%s", exc)
        logger.error(
            "Run this from a machine on an ordinary ISP connection. A VPS, cloud runner "
            "or other datacenter host will always be challenged."
        )
        sys.exit(1)
    except RuntimeError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    except Exception as exc:
        logger.exception("Aborting: unexpected %s while collecting episodes.", type(exc).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
