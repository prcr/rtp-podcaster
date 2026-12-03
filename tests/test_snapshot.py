"""Tests for reading and writing the committed episode snapshot."""

import json
from datetime import datetime, timezone

import pytest

from rtp_podcaster.extractor import Episode
from rtp_podcaster.snapshot import (
    SNAPSHOT_SCHEMA,
    SnapshotError,
    build_snapshot,
    episode_from_dict,
    episode_to_dict,
    load_snapshot,
    snapshot_episodes,
    write_snapshot,
)


def _episode():
    """Build a fully populated episode."""
    return Episode(
        url="https://www.rtp.pt/play/p254/e1/alta-tensao",
        title="Trivium, Paradise Lost",
        date_str="02 dez. 2026",
        guid="https://www.rtp.pt/play/p254/e1/alta-tensao",
        mp3_url="https://cdn-ondemand.rtp.pt/e1.mp3",
        pub_date=datetime(2026, 12, 2, tzinfo=timezone.utc),
        description="A setlist",
    )


def test_episode_round_trip():
    """Verify an episode survives serialization unchanged."""
    original = _episode()
    restored = episode_from_dict(episode_to_dict(original))

    assert restored == original


def test_episode_from_dict_tolerates_missing_optional_fields():
    """Verify a minimal entry still produces a usable episode."""
    restored = episode_from_dict({"url": "https://www.rtp.pt/play/p254/e9/alta-tensao"})

    assert restored.guid == "https://www.rtp.pt/play/p254/e9/alta-tensao"
    assert restored.title == "Unknown Title"
    assert restored.mp3_url is None
    assert restored.pub_date is None


def test_episode_from_dict_falls_back_to_rtp_date():
    """Verify an unparseable ISO date falls back to the RTP-formatted string."""
    restored = episode_from_dict(
        {"url": "https://x/e1", "pub_date": "not-a-date", "date_str": "02 dez. 2026"}
    )

    assert restored.pub_date == datetime(2026, 12, 2, tzinfo=timezone.utc)


def test_write_then_load_snapshot(tmp_path):
    """Verify a written snapshot loads back with the same episodes."""
    path = str(tmp_path / "nested" / "p254_episodes.json")
    data = build_snapshot(
        "https://www.rtp.pt/play/p254/alta-tensao",
        254,
        "Alta Tensão",
        "https://i/x.png",
        [_episode()],
    )

    write_snapshot(path, data)
    loaded = load_snapshot(path)

    assert loaded["schema"] == SNAPSHOT_SCHEMA
    assert loaded["show_name"] == "Alta Tensão"
    assert loaded["episode_count"] == 1
    assert snapshot_episodes(loaded) == [_episode()]

    # The file should be committable: readable JSON ending in a newline
    raw = (tmp_path / "nested" / "p254_episodes.json").read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert "Alta Tensão" in raw, "non-ASCII should stay readable rather than be escaped"


def test_load_snapshot_missing_file(tmp_path):
    """Verify a missing snapshot names the path it looked for."""
    with pytest.raises(SnapshotError, match="not found"):
        load_snapshot(str(tmp_path / "absent.json"))


def test_load_snapshot_invalid_json(tmp_path):
    """Verify malformed JSON is reported as such."""
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(SnapshotError, match="not valid JSON"):
        load_snapshot(str(path))


def test_load_snapshot_rejects_unknown_schema(tmp_path):
    """Verify a newer schema is refused rather than misread."""
    path = tmp_path / "future.json"
    path.write_text(json.dumps({"schema": 99, "episodes": []}), encoding="utf-8")

    with pytest.raises(SnapshotError, match="schema"):
        load_snapshot(str(path))


def test_load_snapshot_requires_episode_list(tmp_path):
    """Verify a snapshot with no episodes list is refused."""
    path = tmp_path / "noeps.json"
    path.write_text(json.dumps({"schema": SNAPSHOT_SCHEMA}), encoding="utf-8")

    with pytest.raises(SnapshotError, match="no 'episodes' list"):
        load_snapshot(str(path))


def test_load_snapshot_requires_episode_url(tmp_path):
    """Verify an episode without a URL is refused, naming its index."""
    path = tmp_path / "nourl.json"
    path.write_text(
        json.dumps(
            {"schema": SNAPSHOT_SCHEMA, "episodes": [{"url": "https://x/1"}, {"title": "x"}]}
        ),
        encoding="utf-8",
    )

    with pytest.raises(SnapshotError, match="episode 1 has no 'url'"):
        load_snapshot(str(path))
