"""Main entry point."""

import argparse
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NoReturn

from rtp_podcaster.extractor import Episode, RTPPlayExtractor, extract_program_id
from rtp_podcaster.generator import RSSGenerator

DEFAULT_SHOW_URL = "https://www.rtp.pt/play/p254/alta-tensao"
DEFAULT_MAX_EPISODES = 128
OUTPUT_DIR = "public/rtp-podcaster"


def parse_args() -> argparse.Namespace:
    """Prepare command line argument parser configurations."""
    parser = argparse.ArgumentParser(description="Generate RTP Play podcast feed.")
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output filename for the XML feed. Defaults to p<program_id>_feed.xml (always placed in public/rtp-podcaster/)",
    )
    parser.add_argument(
        "--show-url",
        type=str,
        default=DEFAULT_SHOW_URL,
        help="Full URL of the RTP Play show page.",
    )
    parser.add_argument(
        "--max-episodes",
        type=int,
        default=DEFAULT_MAX_EPISODES,
        help="Maximum number of episodes to process.",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Disregard the historical feed metadata and seamlessly rebuild the entire feed natively.",
    )
    return parser.parse_args()


def annotate_workflow_error(message: str) -> None:
    """Emit a GitHub Actions error annotation so a failure stands out in the workflow log."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return

    # Workflow commands are a single line and read percent escapes, so a literal % (an
    # already-encoded URL, say) or a newline has to be encoded or GitHub mangles the
    # annotation. % goes first, or the escapes introduced below get escaped in turn.
    encoded = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error::{encoded}", flush=True)


def fail(logger: logging.Logger, message: str, *args: object) -> NoReturn:
    """Report a fatal failure in the console and abort with a non-zero exit code."""
    logger.error(message, *args)

    try:
        rendered = message % args if args else message
    except (TypeError, ValueError):
        # logging tolerates a malformed format string, but % does not. Never let a slip
        # in the message raise from here and replace the failure being reported.
        rendered = message

    annotate_workflow_error(rendered)
    sys.exit(1)


def process_episode_metadata(
    ep: Episode, extractor: RTPPlayExtractor, logger: logging.Logger
) -> None:
    """Worker function to fetch metadata for a single episode."""
    mp3, desc = extractor.extract_episode_metadata(ep.url)
    if mp3:
        ep.mp3_url = mp3
    else:
        logger.error("Could not locate mp3 URL for '%s' at %s", ep.title, ep.url)

    if desc:
        ep.description = desc


def run(logger: logging.Logger) -> None:
    """Fetch the show, merge any new episodes, and write the feed."""
    args = parse_args()
    show_url = args.show_url
    program_id = extract_program_id(show_url)

    # Calculate output path from the program ID derived from the show URL
    # All feeds are consistently created under the project subdirectory
    out_dir = OUTPUT_DIR
    out_file = args.output or f"p{program_id}_feed.xml"

    # Enforce a flat filename structure inside the target directory
    args.output = os.path.join(out_dir, os.path.basename(out_file))

    extractor = RTPPlayExtractor(show_url=show_url)

    logger.info("Fetching show metadata...")
    show_name, image_url = extractor.get_show_metadata()
    if not show_name:
        # A show page without an og:title means we did not get the real page: either the
        # markup changed or RTP served a stripped variant (empty or geo-restricted edge
        # response). Both are scrape failures, so fail loudly instead of publishing a
        # feed built from an unparsed page.
        fail(
            logger,
            "Could not find show name in the og:title meta tag of %s. "
            "The show page did not parse as expected, so aborting without touching the feed.",
            show_url,
        )

    logger.info("Found show name: %s", show_name)
    if image_url:
        logger.info("Found show image: %s", image_url)
    else:
        logger.warning("Could not find show image URL.")

    generator = RSSGenerator(show_url=show_url, show_name=show_name)

    logger.info("Checking existing feed at %s...", args.output)
    if args.force_refresh:
        logger.info("Flag --force-refresh active: Rebuilding entirely from scratch.")
        guids = set()
    else:
        guids = generator.get_existing_guids(args.output)

    logger.info("Loaded %d known episodes.", len(guids))

    logger.info("Fetching master list of recent episodes from RTP Play...")
    all_episodes = extractor.get_episode_list(max_episodes=args.max_episodes)
    logger.info("Found %d recent entries.", len(all_episodes))

    if not all_episodes:
        # An active show always lists episodes, so an empty listing means the page did not
        # parse: either the markup changed or RTP served a stripped variant. Without this
        # check the run falls through to the "no new episodes" exit and reports success.
        fail(
            logger,
            "The episode listing for program %d returned no entries, so it did not parse "
            "as expected. Aborting without touching the feed.",
            program_id,
        )

    new_episodes = []
    for ep in all_episodes:
        if ep.guid not in guids:
            new_episodes.append(ep)

    if not new_episodes:
        logger.info("No new episodes found. Feed is up to date!")
        sys.exit(0)

    logger.info("Processing %d new episodes...", len(new_episodes))

    # Process episodes in parallel to speed up metadata extraction
    # Using 4 workers to balance speed and server respect
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {
            executor.submit(process_episode_metadata, ep, extractor, logger): ep
            for ep in new_episodes
        }
        for future in as_completed(futures):
            failed_ep = futures[future]
            try:
                future.result()
            except Exception:
                # The result has to be collected: an exception left inside its future is
                # discarded, which would drop the episode without any trace in the log.
                logger.exception(
                    "Failed to fetch metadata for '%s' at %s", failed_ep.title, failed_ep.url
                )

    # Episodes without an MP3 URL cannot be published, so drop them explicitly here rather
    # than letting the generator skip them silently further down
    usable_episodes = [ep for ep in new_episodes if ep.mp3_url]

    if not usable_episodes:
        fail(
            logger,
            "None of the %d new episodes yielded an MP3 URL, so the episode pages did not "
            "parse as expected. Aborting without touching the feed.",
            len(new_episodes),
        )

    if len(usable_episodes) < len(new_episodes):
        # Only published episodes end up in the feed, and GUIDs are episode URLs, so the
        # ones dropped here are seen as new again and retried on the next run.
        logger.warning(
            "Only %d of %d new episodes yielded an MP3 URL; the rest are skipped and will "
            "be retried on the next run.",
            len(usable_episodes),
            len(new_episodes),
        )

    # Build and write xml wrapper natively
    generator.create_or_update_feed(
        usable_episodes,
        existing_feed_path=args.output,
        max_episodes=args.max_episodes,
        force_refresh=args.force_refresh,
        image_url=image_url,
    )

    logger.info("Successfully generated new feed payload into %s!", args.output)


def main() -> None:
    """Execute main generation procedure block."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logger = logging.getLogger(__name__)

    try:
        run(logger)
    except SystemExit:
        # Deliberate exits already reported their own reason
        raise
    except Exception as exc:
        # Without this, a network error, a bad HTTP status or a malformed feed ends the run
        # as a bare traceback that says nothing about which step was being attempted.
        logger.exception("Aborting: unexpected %s while generating the feed.", type(exc).__name__)
        annotate_workflow_error(f"Unexpected {type(exc).__name__} while generating the feed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
