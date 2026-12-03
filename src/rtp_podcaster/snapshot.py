"""Read and write the episode snapshot that is committed to the repository.

The snapshot exists because RTP's edge challenges datacenter egress, so GitHub Actions
cannot scrape rtp.pt. Instead the scrape runs on an ordinary connection (see
``rtp_podcaster.collect``), commits the result to the ``episodes`` branch, and the
publish workflow builds the feed from that file without touching rtp.pt. Keeping it on
its own branch leaves ``main`` free of the weekly data commits.
"""

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from rtp_podcaster.extractor import Episode, parse_rtp_date

# Bump when the on-disk shape changes incompatibly, so an older generator refuses a
# newer file instead of silently misreading it.
SNAPSHOT_SCHEMA = 1


class SnapshotError(RuntimeError):
    """Raised when a snapshot file is missing, malformed, or of an unsupported schema."""


def episode_to_dict(ep: Episode) -> dict[str, Any]:
    """Serialize an episode, keeping keys ordered so diffs stay readable."""
    return {
        "guid": ep.guid,
        "url": ep.url,
        "title": ep.title,
        "date_str": ep.date_str,
        "pub_date": ep.pub_date.isoformat() if ep.pub_date else None,
        "mp3_url": ep.mp3_url,
        "description": ep.description,
    }


def episode_from_dict(data: dict[str, Any]) -> Episode:
    """Rebuild an episode from its serialized form."""
    pub_date: Optional[datetime] = None
    raw_pub_date = data.get("pub_date")
    if raw_pub_date:
        try:
            pub_date = datetime.fromisoformat(str(raw_pub_date))
        except ValueError:
            # Fall back to the human-readable string the listing gave us
            pub_date = parse_rtp_date(str(data.get("date_str", "")))

    url = str(data["url"])
    return Episode(
        url=url,
        title=str(data.get("title") or "Unknown Title"),
        date_str=str(data.get("date_str") or ""),
        guid=str(data.get("guid") or url),
        mp3_url=data.get("mp3_url"),
        pub_date=pub_date,
        description=data.get("description"),
    )


def build_snapshot(
    show_url: str,
    program_id: int,
    show_name: str,
    image_url: Optional[str],
    episodes: list[Episode],
) -> dict[str, Any]:
    """Assemble the snapshot document for the given episodes."""
    return {
        "schema": SNAPSHOT_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "show_url": show_url,
        "program_id": program_id,
        "show_name": show_name,
        "image_url": image_url,
        "episode_count": len(episodes),
        "episodes": [episode_to_dict(ep) for ep in episodes],
    }


def dumps_snapshot(data: dict[str, Any]) -> str:
    """Render the snapshot as formatted JSON so each commit produces a legible diff."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def write_snapshot(path: str, data: dict[str, Any]) -> None:
    """Write the snapshot to disk."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    with open(path, "w", encoding="utf-8") as handle:
        handle.write(dumps_snapshot(data))


def parse_snapshot(raw: str, source: str) -> dict[str, Any]:
    """Validate snapshot JSON, naming `source` in any error so the reason is traceable."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"Snapshot {source} is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise SnapshotError(f"Snapshot {source} must contain a JSON object.")

    schema = data.get("schema")
    if schema != SNAPSHOT_SCHEMA:
        raise SnapshotError(
            f"Snapshot {source} declares schema {schema!r}, but this version only "
            f"understands schema {SNAPSHOT_SCHEMA}."
        )

    episodes = data.get("episodes")
    if not isinstance(episodes, list):
        raise SnapshotError(f"Snapshot {source} has no 'episodes' list.")

    for index, entry in enumerate(episodes):
        if not isinstance(entry, dict) or not entry.get("url"):
            raise SnapshotError(f"Snapshot {source}: episode {index} has no 'url'.")

    return data


def load_snapshot(path: str) -> dict[str, Any]:
    """Load and validate a snapshot file, failing with a precise reason."""
    if not os.path.exists(path):
        raise SnapshotError(f"Snapshot file not found: {path}")

    with open(path, encoding="utf-8") as handle:
        return parse_snapshot(handle.read(), f"file {path}")


def snapshot_episodes(data: dict[str, Any]) -> list[Episode]:
    """Return the episodes held in a loaded snapshot."""
    return [episode_from_dict(entry) for entry in data["episodes"]]
