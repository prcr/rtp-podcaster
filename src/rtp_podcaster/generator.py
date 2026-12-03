"""Generator module for standard RSS 2.0 podcast feeds."""

import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

import feedparser
from feedgen.feed import FeedGenerator

from rtp_podcaster.extractor import Episode, extract_program_id

logger = logging.getLogger(__name__)

DEFAULT_AUTHOR = "RTP Play / Antena 3"
DEFAULT_CATEGORY = "Music"
DEFAULT_EXPLICIT = "no"
DEFAULT_TYPE = "episodic"

# RSS requires a length on an enclosure. Measuring it would mean a HEAD request per
# episode against a host that challenges automated traffic, and podcast clients read the
# length from the response they get anyway, so it is published as 0.
ENCLOSURE_LENGTH = "0"


class RSSGenerator:
    """Generates an RSS 2.0 valid podcast XML stream natively applying podcast tags."""

    def __init__(self, show_url: str, show_name: Optional[str] = None):
        """Initialize the generator with the full RTP Play show URL."""
        self.show_url = show_url
        self.program_id = extract_program_id(show_url)
        self.show_name = show_name or f"RTP Play Show #{self.program_id}"

    def read_existing_entries(self, feed_path: str) -> list[dict[str, Any]]:
        """Read the published feed into plain entry dicts, newest first.

        Returns an empty list when the feed is absent or unreadable, so a first run and a
        corrupted file both behave as "no history" rather than aborting.
        """
        if not os.path.exists(feed_path):
            return []

        entries: list[dict[str, Any]] = []
        try:
            parsed = feedparser.parse(feed_path)
        except Exception as exc:
            logger.warning("Could not gracefully parse existing feed %s: %s", feed_path, exc)
            return []

        for entry in parsed.entries:
            enclosure_url = None
            if getattr(entry, "enclosures", None):
                enclosure_url = entry.enclosures[0].get("href")

            entries.append(
                {
                    "title": entry.get("title", "Unknown Title"),
                    "description": entry.get("description", ""),
                    "link": entry.get("link", ""),
                    "guid": entry.get("id") or entry.get("guid") or "",
                    "enclosure_url": enclosure_url,
                    "pubDate": entry.get("published", None),
                }
            )

        return entries

    @staticmethod
    def guids_from_entries(entries: list[dict[str, Any]]) -> set[str]:
        """Return the GUIDs held in entries read from a feed."""
        return {str(entry["guid"]) for entry in entries if entry.get("guid")}

    def get_existing_guids(self, feed_path: str) -> set[str]:
        """Return a set of episode GUIDs originally present inside the existing feed."""
        return self.guids_from_entries(self.read_existing_entries(feed_path))

    def create_or_update_feed(
        self,
        new_episodes: list[Episode],
        existing_feed_path: str,
        max_episodes: int = 128,
        force_refresh: bool = False,
        image_url: Optional[str] = None,
        existing_entries: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        """Parse external file, merge new elements natively, and securely dump to targets.

        `existing_entries` lets a caller that has already read the feed hand the entries
        over, so the file is parsed once per run instead of once here and once more for
        the GUIDs.
        """
        fg = FeedGenerator()
        fg.load_extension("podcast")

        fg.id(self.show_url)
        fg.title(self.show_name)
        fg.link(href=self.show_url, rel="alternate")
        fg.description(f"Podcast feed for {self.show_name} automatically generated from RTP Play.")
        fg.language("pt")

        # Enhanced podcast metadata
        fg.podcast.itunes_author(DEFAULT_AUTHOR)
        fg.podcast.itunes_category(DEFAULT_CATEGORY)
        fg.podcast.itunes_explicit(DEFAULT_EXPLICIT)
        fg.podcast.itunes_type(DEFAULT_TYPE)

        if image_url:
            fg.image(image_url)

        history: list[dict[str, Any]] = []
        if not force_refresh:
            if existing_entries is None:
                existing_entries = self.read_existing_entries(existing_feed_path)
            history = existing_entries

        # New episodes are newer than anything published, so they go in front
        incoming: list[dict[str, Any]] = [
            {
                "title": ep.title,
                "description": ep.description or "",
                "link": ep.url,
                "guid": ep.guid,
                "enclosure_url": ep.mp3_url,
                "pubDate": ep.pub_date or datetime.now(timezone.utc),
            }
            for ep in new_episodes
            if ep.mp3_url
        ]

        # Deduplicate by GUID, so a caller that did not filter against the feed cannot
        # produce a feed carrying the same episode twice
        all_entries_data: list[dict[str, Any]] = []
        seen: set[str] = set()
        for edata in [*incoming, *history]:
            guid = str(edata.get("guid") or "")
            if guid:
                if guid in seen:
                    continue
                seen.add(guid)
            all_entries_data.append(edata)

        # Apply maximum historic limitation logic natively
        all_entries_data = all_entries_data[:max_episodes]

        # feedgen prepends each entry, so walk backwards to end up newest first
        for edata in reversed(all_entries_data):
            if not edata.get("enclosure_url"):
                # An entry with no audio is dropped from the feed, so say which one
                logger.warning(
                    "Dropping feed entry without an audio enclosure: %s",
                    edata.get("guid") or edata.get("title") or "<unknown>",
                )
                continue

            fe = fg.add_entry()
            fe.id(str(edata["guid"]))
            fe.title(str(edata["title"]))
            fe.description(str(edata["description"]))
            fe.link(href=str(edata["link"]))

            # Explicit extension tag integrations
            fe.enclosure(edata["enclosure_url"], ENCLOSURE_LENGTH, "audio/mpeg")

            # Applied to every entry, not just the new ones: entries read back from the
            # feed carry no artwork of their own, so setting it per episode left the
            # published feed with itunes:image on only the handful added by the last run.
            if image_url:
                fe.podcast.itunes_image(image_url)

            if edata.get("pubDate"):
                try:
                    fe.published(edata["pubDate"])
                except Exception:
                    pass

        # Make sure directory exists securely
        os.makedirs(os.path.dirname(os.path.abspath(existing_feed_path)), exist_ok=True)

        # Export mapping natively bypassing ET trees entirely
        fg.rss_file(existing_feed_path, pretty=True)
