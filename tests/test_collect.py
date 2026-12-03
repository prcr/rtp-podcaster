"""Tests for the collector that runs on an ordinary connection."""

import json
import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from rtp_podcaster.collect import collect, merge_episodes, parse_args
from rtp_podcaster.extractor import BotChallengeError, Episode
from rtp_podcaster.snapshot import SNAPSHOT_SCHEMA

logger = logging.getLogger("test")


def _episode(num, mp3=True):
    """Build an episode numbered for ordering assertions."""
    url = f"https://www.rtp.pt/play/p254/e{num}/alta-tensao"
    return Episode(
        url=url,
        title=f"Episode {num}",
        date_str="02 dez. 2026",
        guid=url,
        mp3_url=f"https://cdn-ondemand.rtp.pt/e{num}.mp3" if mp3 else None,
        pub_date=datetime(2026, 12, 2, tzinfo=timezone.utc),
        description="setlist",
    )


def _args(**overrides):
    """Build collector args with the given overrides."""
    args = parse_args([])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_merge_episodes_puts_listed_first_and_dedupes():
    """Verify the listing wins over the snapshot and GUIDs are not duplicated."""
    listed = [_episode(3), _episode(2)]
    known = [_episode(2), _episode(1)]

    merged = merge_episodes(listed, known, max_episodes=10)

    assert [ep.title for ep in merged] == ["Episode 3", "Episode 2", "Episode 1"]


def test_merge_episodes_truncates():
    """Verify the merged list respects the episode cap."""
    merged = merge_episodes([_episode(3)], [_episode(2), _episode(1)], max_episodes=2)

    assert [ep.title for ep in merged] == ["Episode 3", "Episode 2"]


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_writes_new_snapshot(mock_extractor_class, tmp_path):
    """Verify a first run writes a snapshot holding the scraped episodes."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(2, mp3=False), _episode(1, mp3=False)]
    extractor.extract_episode_metadata.side_effect = lambda url: (
        f"https://cdn-ondemand.rtp.pt/{url[-12:]}.mp3",
        "a setlist",
    )

    code = collect(logger, _args(snapshot=str(path), push=False))

    assert code == 0
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema"] == SNAPSHOT_SCHEMA
    assert data["show_name"] == "Alta Tensão"
    assert data["episode_count"] == 2
    assert all(ep["mp3_url"] for ep in data["episodes"])


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_only_fetches_unknown_episodes(mock_extractor_class, tmp_path):
    """Verify episodes already in the snapshot are not fetched again."""
    path = tmp_path / "p254_episodes.json"
    path.write_text(
        json.dumps(
            {
                "schema": SNAPSHOT_SCHEMA,
                "show_name": "Alta Tensão",
                "episodes": [
                    {
                        "url": _episode(1).url,
                        "guid": _episode(1).guid,
                        "title": "Episode 1",
                        "mp3_url": "https://cdn-ondemand.rtp.pt/e1.mp3",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(2, mp3=False), _episode(1, mp3=False)]
    extractor.extract_episode_metadata.return_value = ("https://cdn/e2.mp3", "setlist")

    code = collect(logger, _args(snapshot=str(path), push=False))

    assert code == 0
    # Only the unseen episode is fetched
    extractor.extract_episode_metadata.assert_called_once_with(_episode(2).url)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert [ep["title"] for ep in data["episodes"]] == ["Episode 2", "Episode 1"]


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_leaves_snapshot_alone_when_unchanged(mock_extractor_class, tmp_path):
    """Verify an unchanged run does not rewrite the file, so no empty commit follows."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(1, mp3=False)]
    extractor.extract_episode_metadata.return_value = ("https://cdn/e1.mp3", "setlist")

    assert collect(logger, _args(snapshot=str(path), push=False)) == 0
    first = path.read_text(encoding="utf-8")

    # A second run finds nothing new
    assert collect(logger, _args(snapshot=str(path), push=False)) == 0
    assert path.read_text(encoding="utf-8") == first, "generated_at must not churn the file"


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_on_empty_listing(mock_extractor_class, tmp_path):
    """Verify an empty listing aborts without writing a snapshot."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = []

    assert collect(logger, _args(snapshot=str(path), push=False)) == 1
    assert not path.exists()


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_on_missing_show_name(mock_extractor_class, tmp_path):
    """Verify a show page that did not parse aborts without writing a snapshot."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = (None, None)

    assert collect(logger, _args(snapshot=str(path), push=False)) == 1
    assert not path.exists()


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_when_no_episode_yields_audio(mock_extractor_class, tmp_path):
    """Verify a run where no episode page yields audio aborts without writing."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(1, mp3=False)]
    extractor.extract_episode_metadata.return_value = (None, None)

    assert collect(logger, _args(snapshot=str(path), push=False)) == 1
    assert not path.exists()


@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_propagates_bot_challenge(mock_extractor_class, tmp_path):
    """Verify a challenged network surfaces as BotChallengeError for main() to explain."""
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.side_effect = BotChallengeError("challenged")

    with pytest.raises(BotChallengeError):
        collect(logger, _args(snapshot=str(tmp_path / "p254.json"), push=False))


@patch("rtp_podcaster.collect.git")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_commits_and_pushes(mock_extractor_class, mock_git, tmp_path):
    """Verify --push pulls first, then commits and pushes the snapshot."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(1, mp3=False)]
    extractor.extract_episode_metadata.return_value = ("https://cdn/e1.mp3", "setlist")
    # git status reports a staged change so the commit proceeds
    mock_git.side_effect = lambda _logger, *args: (
        "M data/p254_episodes.json" if args[0] == "status" else ""
    )

    code = collect(logger, _args(snapshot=str(path), push=True))

    assert code == 0
    commands = [args[0] for (_logger, *args), _ in (c for c in mock_git.call_args_list)]
    assert commands[0] == "pull", "must start from the committed state so the push fast-forwards"
    assert "add" in commands and "commit" in commands and "push" in commands


@patch("rtp_podcaster.collect.git")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_skips_commit_when_git_sees_no_change(mock_extractor_class, mock_git, tmp_path):
    """Verify no commit is made when git reports the snapshot as unchanged."""
    path = tmp_path / "p254_episodes.json"
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.return_value = ("Alta Tensão", "https://i/x.png")
    extractor.get_episode_list.return_value = [_episode(1, mp3=False)]
    extractor.extract_episode_metadata.return_value = ("https://cdn/e1.mp3", "setlist")
    mock_git.return_value = ""

    assert collect(logger, _args(snapshot=str(path), push=True)) == 0

    commands = [args[0] for (_logger, *args), _ in (c for c in mock_git.call_args_list)]
    assert "commit" not in commands
    assert "push" not in commands
