"""Extractor module for RTP Play episodes."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse, urlunparse

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

logger = logging.getLogger(__name__)

# Fastly Bot Management answers requests it does not trust with a small JavaScript
# interstitial instead of the page, using HTTP 200 and these markers. Requests from
# datacenter egress are challenged; an ordinary ISP connection is served normally.
BOT_CHALLENGE_MARKERS = ("Client Challenge", "/_fs-ch-")


class BotChallengeError(RuntimeError):
    """Raised when RTP answers with its bot-detection challenge instead of the page."""


@dataclass
class Episode:
    """Represents a single parsed RTP episode."""

    url: str
    title: str
    date_str: str
    guid: str
    mp3_url: Optional[str] = None
    pub_date: Optional[datetime] = None
    description: Optional[str] = None


def parse_rtp_date(date_str: str) -> Optional[datetime]:
    """Parse RTP date string like '06 abr. 2026' into a timezone-aware datetime."""
    months = {
        "jan": 1,
        "fev": 2,
        "mar": 3,
        "abr": 4,
        "mai": 5,
        "jun": 6,
        "jul": 7,
        "ago": 8,
        "set": 9,
        "out": 10,
        "nov": 11,
        "dez": 12,
    }

    # Treat all spaces and periods as explicit delimiters
    clean_str = date_str.lower().replace(".", " ").strip()
    parts = clean_str.split()

    if len(parts) >= 3:
        try:
            day = int(parts[0])
            month_str = parts[1]
            month = months.get(month_str)
            year = int(parts[2])

            if month:
                return datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
        except ValueError:
            pass

    return None


def strip_query_string(url: str) -> str:
    """Remove any query string from a URL, returning only the bare path."""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment=""))


def extract_program_id(show_url: str) -> int:
    """Extract the numeric program ID from an RTP Play show URL."""
    match = re.search(r"/p(\d+)/", show_url)
    if not match:
        raise ValueError(f"Could not extract program ID from URL: {show_url}")
    return int(match.group(1))


class RTPPlayExtractor:
    """Extracts podcast episodes from RTP Play."""

    BASE_URL = "https://www.rtp.pt"
    # User headers to impersonate regular browser activity
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:124.0) Gecko/20100101 Firefox/124.0",
        "Cookie": "rtp_cookie_parental=0; rtp_privacy=666; rtp_cookie_privacy=permit 1,2,3,4;",
    }

    def __init__(self, show_url: str):
        """Initialize the extractor with the full RTP Play show URL."""
        self.show_url = show_url
        self.program_id = extract_program_id(show_url)
        self.session = requests.Session()
        self.session.headers.update(self.HEADERS)

        # Configure retry strategy
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "HEAD", "OPTIONS"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def fetch(self, url: str) -> str:
        """Fetch contents via internal session with robust timeout bindings."""
        resp = self.session.get(url, timeout=15)
        resp.raise_for_status()
        body = resp.text

        # The challenge comes back as HTTP 200, so raise_for_status() cannot catch it.
        # Detect it here or every caller ends up parsing an interstitial as if it were
        # the page and reporting an empty result instead of a blocked one.
        if any(marker in body for marker in BOT_CHALLENGE_MARKERS):
            raise BotChallengeError(
                f"RTP answered {url} with its bot-detection challenge instead of the page. "
                "This network is not served: datacenter egress is challenged, while an "
                "ordinary ISP connection is not."
            )

        return body

    def get_episode_list(self, max_episodes: int = 20) -> list[Episode]:
        """Fetch the episode listing up to the maximum indicated count.

        Only the first page is requested, which currently carries about a dozen episodes,
        so `max_episodes` is an upper bound rather than a target: asking for 128 still
        returns what one page holds. The snapshot accumulates older episodes across runs,
        which is what lets the feed grow past a single page.
        """
        list_url = f"{self.BASE_URL}/play/bg_l_ep/?listProgram={self.program_id}&page=1"
        html = self.fetch(list_url)
        soup = BeautifulSoup(html, "html.parser")
        articles = soup.find_all("article")

        episodes: list[Episode] = []
        for article in articles:
            if len(episodes) >= max_episodes:
                break

            link = article.find("a")
            if not link:
                continue

            episode_url = self.BASE_URL + str(link["href"])
            title_el = article.find("p", class_="episode-title")
            date_el = article.find("div", class_="episode-date")

            title = title_el.get_text(strip=True) if title_el else "Unknown Title"
            date_str = date_el.get_text(strip=True) if date_el else ""
            pub_date = parse_rtp_date(date_str) if date_str else None

            if not pub_date:
                logger.warning(
                    "Failed to parse date string '%s', falling back to current time.", date_str
                )
                pub_date = datetime.now(timezone.utc)

            episodes.append(
                Episode(
                    url=episode_url,
                    title=title,
                    date_str=date_str,
                    guid=episode_url,
                    pub_date=pub_date,
                )
            )

        return episodes

    def get_show_metadata(self) -> tuple[Optional[str], Optional[str]]:
        """Fetch the show page and return (show_name, image_url) from og: meta tags."""
        html = self.fetch(self.show_url)
        soup = BeautifulSoup(html, "html.parser")

        show_name: Optional[str] = None
        og_title = soup.find("meta", property="og:title")
        if isinstance(og_title, Tag) and og_title.get("content"):
            raw_title = str(og_title["content"]).strip()
            # Strip common platform suffixes like " - RTP Play" or " | RTP"
            for sep in (" - ", " | "):
                if sep in raw_title:
                    raw_title = raw_title.split(sep)[0].strip()
                    break
            show_name = raw_title

        image_url: Optional[str] = None
        og_image = soup.find("meta", property="og:image")
        if isinstance(og_image, Tag) and og_image.get("content"):
            image_url = strip_query_string(str(og_image["content"]))

        return show_name, image_url

    def extract_episode_metadata(self, episode_url: str) -> tuple[Optional[str], Optional[str]]:
        """Parse an episode web page and return (mp3_url, description)."""
        html = self.fetch(episode_url)
        soup = BeautifulSoup(html, "html.parser")

        # 1. Extract MP3 URL
        mp3_url: Optional[str] = None
        # Attempt standard JS player variable initialization match
        match = re.search(r'f\s*=\s*"(https?://[^"]+\.mp3[^"]*)"', html)
        if match:
            mp3_url = str(match.group(1))
        else:
            # Fallback dictionary block parse strategy
            for script in soup.find_all("script"):
                text = script.string or ""
                candidate = re.search(
                    r'"(?:file|src|url)"\s*:\s*"(https?://(?:cdn|streaming)[^"]+\.mp3)"',
                    text,
                    re.IGNORECASE,
                )
                if candidate:
                    mp3_url = str(candidate.group(1))
                    break

        # 2. Extract description (Playlist / Setlist)
        description: Optional[str] = None
        # Look for specific description classes (usually contains the full setlist)
        for cls in ["vod-description", "sinopse-text", "podcast-description"]:
            desc_el = soup.find(class_=cls)
            if desc_el:
                description = desc_el.get_text(strip=True)
                break

        return mp3_url, description
