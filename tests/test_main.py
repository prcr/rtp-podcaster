"""Tests for the main module and CLI endpoints."""

import json
import logging
import sys
from unittest.mock import MagicMock, patch

import pytest

from rtp_podcaster.extractor import BotChallengeError, Episode
from rtp_podcaster.__main__ import annotate_workflow_error, fail, main, parse_args


def test_parse_args():
    """Verify that argparse binds to CLI parameters natively."""
    test_args = ["rtp-podcaster", "--output", "custom.xml", "--max-episodes", "5"]
    with patch.object(sys, "argv", test_args):
        parsed = parse_args()
        assert parsed.output == "custom.xml"
        assert parsed.max_episodes == 5


def test_parse_args_defaults():
    """Verify that argparse defaults map securely."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        parsed = parse_args()
        assert parsed.output is None
        assert parsed.show_url == "https://www.rtp.pt/play/p254/alta-tensao"
        assert parsed.max_episodes == 128
        assert parsed.force_refresh is False


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_no_new_episodes(mock_extractor_class, mock_generator_class):
    """Verify application exits securely on no new targets."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        # The listing parsed, but every episode in it is already in the feed
        mock_ext_instance.get_show_metadata.return_value = (
            "Alta Tensão",
            "https://example.com/image.jpg",
        )
        known_url = "https://www.rtp.pt/play/p254/e1"
        mock_ext_instance.get_episode_list.return_value = [_episode(known_url)]
        mock_gen_instance.read_existing_entries.return_value = [{"guid": known_url}]
        mock_gen_instance.guids_from_entries.return_value = {known_url}

        # Execute
        with pytest.raises(SystemExit) as exc:
            main()

        # Verification metrics
        assert exc.value.code == 0
        mock_ext_instance.get_episode_list.assert_called_once_with(max_episodes=128)
        # Verify execution terminates gracefully before executing structural maps
        mock_gen_instance.create_or_update_feed.assert_not_called()
        mock_ext_instance.extract_episode_metadata.assert_not_called()


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_missing_show_name_fails(mock_extractor_class, mock_generator_class):
    """Verify a show page without an og:title aborts the run with a non-zero exit code."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        # Simulate a show page that did not parse: no og:title and no og:image
        mock_ext_instance.get_show_metadata.return_value = (None, None)

        with pytest.raises(SystemExit) as exc:
            main()

        # A failed scrape must fail the run so CI surfaces it
        assert exc.value.code == 1

        # Nothing downstream should run, and the existing feed must be left untouched
        mock_ext_instance.get_episode_list.assert_not_called()
        mock_gen_instance.create_or_update_feed.assert_not_called()


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_missing_show_image_only_warns(mock_extractor_class, mock_generator_class):
    """Verify a missing og:image alone stays non-fatal and the run proceeds."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        mock_ext_instance.get_show_metadata.return_value = ("Alta Tensão", None)
        known_url = "https://www.rtp.pt/play/p254/e1"
        mock_ext_instance.get_episode_list.return_value = [_episode(known_url)]
        mock_gen_instance.read_existing_entries.return_value = [{"guid": known_url}]
        mock_gen_instance.guids_from_entries.return_value = {known_url}

        with pytest.raises(SystemExit) as exc:
            main()

        # Reaches the normal "no new episodes" exit rather than aborting early
        assert exc.value.code == 0
        mock_ext_instance.get_episode_list.assert_called_once_with(max_episodes=128)


def _episode(url, title="Ep", mp3_url=None):
    """Build a minimal Episode for the main-module tests."""
    return Episode(url=url, title=title, date_str="03 dez. 2026", guid=url, mp3_url=mp3_url)


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_empty_episode_listing_fails(mock_extractor_class, mock_generator_class):
    """Verify an empty episode listing aborts instead of reporting an up-to-date feed."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        mock_ext_instance.get_show_metadata.return_value = ("Alta Tensão", "https://img/x.png")
        # The show page parsed, but the listing came back with no entries at all
        mock_ext_instance.get_episode_list.return_value = []
        mock_gen_instance.read_existing_entries.return_value = [
            {"guid": "https://www.rtp.pt/play/p254/e1"}
        ]
        mock_gen_instance.guids_from_entries.return_value = {"https://www.rtp.pt/play/p254/e1"}

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        mock_gen_instance.create_or_update_feed.assert_not_called()


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_no_usable_episodes_fails(mock_extractor_class, mock_generator_class):
    """Verify the run aborts when no new episode yields an MP3 URL."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        mock_ext_instance.get_show_metadata.return_value = ("Alta Tensão", "https://img/x.png")
        mock_ext_instance.get_episode_list.return_value = [
            _episode("https://www.rtp.pt/play/p254/e1"),
            _episode("https://www.rtp.pt/play/p254/e2"),
        ]
        mock_gen_instance.read_existing_entries.return_value = []
        mock_gen_instance.guids_from_entries.return_value = set()
        # Episode pages parsed but yielded no audio
        mock_ext_instance.extract_episode_metadata.return_value = (None, None)

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        mock_gen_instance.create_or_update_feed.assert_not_called()


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_worker_exception_is_logged_not_swallowed(
    mock_extractor_class, mock_generator_class, caplog
):
    """Verify a failing episode fetch is reported and the usable episodes still publish."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_gen_instance = MagicMock()

        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = mock_gen_instance

        mock_ext_instance.get_show_metadata.return_value = ("Alta Tensão", "https://img/x.png")
        mock_ext_instance.get_episode_list.return_value = [
            _episode("https://www.rtp.pt/play/p254/e1"),
            _episode("https://www.rtp.pt/play/p254/e2"),
        ]
        mock_gen_instance.read_existing_entries.return_value = []
        mock_gen_instance.guids_from_entries.return_value = set()

        def flaky(url):
            if url.endswith("e1"):
                raise OSError("connection reset")
            return ("https://cdn.rtp.pt/e2.mp3", "setlist")

        mock_ext_instance.extract_episode_metadata.side_effect = flaky

        with caplog.at_level("ERROR"):
            main()

        # The worker failure must appear in the log rather than vanish with its future
        assert "Failed to fetch metadata" in caplog.text
        assert "connection reset" in caplog.text

        # The episode that did resolve is still published
        mock_gen_instance.create_or_update_feed.assert_called_once()
        published = mock_gen_instance.create_or_update_feed.call_args[0][0]
        assert [ep.url for ep in published] == ["https://www.rtp.pt/play/p254/e2"]


@patch("rtp_podcaster.__main__.RSSGenerator")
@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_unexpected_exception_reports_clearly(
    mock_extractor_class, mock_generator_class, caplog
):
    """Verify a network-level failure aborts with a clear message, not a bare traceback."""
    test_args = ["rtp-podcaster"]
    with patch.object(sys, "argv", test_args):
        mock_ext_instance = MagicMock()
        mock_extractor_class.return_value = mock_ext_instance
        mock_generator_class.return_value = MagicMock()

        mock_ext_instance.get_show_metadata.side_effect = OSError("name resolution failed")

        with caplog.at_level("ERROR"), pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        assert "unexpected OSError while generating the feed" in caplog.text
        assert "name resolution failed" in caplog.text


def test_annotate_workflow_error_only_inside_actions(capsys, monkeypatch):
    """Verify the GitHub Actions annotation is emitted only when running in Actions."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    annotate_workflow_error("boom")
    assert capsys.readouterr().out == ""

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    annotate_workflow_error("line one\nline two")
    # Workflow commands are single-line, so the newline has to be escaped
    assert capsys.readouterr().out == "::error::line one%0Aline two\n"


def test_annotate_workflow_error_escapes_percent(capsys, monkeypatch):
    """Verify a literal % is encoded, since GitHub reads percent escapes in annotations."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    annotate_workflow_error("https://host/alta%20tensao failed")

    # %25 for the literal %, and the escape itself must not be re-escaped
    assert capsys.readouterr().out == "::error::https://host/alta%2520tensao failed\n"


def test_fail_survives_a_malformed_message(capsys, monkeypatch):
    """Verify a format slip in the message cannot stop the failure being reported."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    # logging tolerates a bad format string in production (it prints its own error and
    # carries on) but re-raises under pytest, so match the production behaviour here
    monkeypatch.setattr(logging, "raiseExceptions", False)
    logger = logging.getLogger("test_fail")

    # "100% after %s" has a stray % that str.% cannot render against the supplied args
    with pytest.raises(SystemExit) as exc:
        fail(logger, "Aborting at 100% after %s", "the listing")

    assert exc.value.code == 1
    # The annotation falls back to the unrendered message instead of raising
    assert "Aborting at 100%25 after %25s" in capsys.readouterr().out


@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_from_snapshot_builds_feed_without_network(mock_extractor_class, tmp_path, capsys):
    """Verify snapshot mode builds the feed and never constructs an extractor."""
    snapshot = tmp_path / "p254_episodes.json"
    snapshot.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated_at": "2026-12-03T17:00:00+00:00",
                "show_name": "Alta Tensão",
                "image_url": "https://i/x.png",
                "episodes": [
                    {
                        "url": "https://www.rtp.pt/play/p254/e1/alta-tensao",
                        "guid": "https://www.rtp.pt/play/p254/e1/alta-tensao",
                        "title": "Episode 1",
                        "date_str": "02 dez. 2026",
                        "pub_date": "2026-12-02T00:00:00+00:00",
                        "mp3_url": "https://cdn-ondemand.rtp.pt/e1.mp3",
                        "description": "setlist",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "feed.xml"

    test_args = ["rtp-podcaster", "--from-snapshot", str(snapshot), "--output", str(out)]
    with (
        patch.object(sys, "argv", test_args),
        patch("rtp_podcaster.__main__.OUTPUT_DIR", str(tmp_path)),
    ):
        main()

    # rtp.pt is never contacted in snapshot mode
    mock_extractor_class.assert_not_called()

    feed = (tmp_path / "feed.xml").read_text(encoding="utf-8")
    assert "Alta Tensão" in feed
    assert "https://cdn-ondemand.rtp.pt/e1.mp3" in feed


@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_from_snapshot_rejects_bad_snapshot(mock_extractor_class, tmp_path):
    """Verify an unreadable snapshot fails the run with a clear reason."""
    snapshot = tmp_path / "broken.json"
    snapshot.write_text("{not json", encoding="utf-8")

    test_args = ["rtp-podcaster", "--from-snapshot", str(snapshot)]
    with patch.object(sys, "argv", test_args), pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 1
    mock_extractor_class.assert_not_called()


@patch("rtp_podcaster.__main__.RTPPlayExtractor")
def test_main_bot_challenge_reports_snapshot_alternative(mock_extractor_class, caplog):
    """Verify a challenged scrape explains the snapshot route instead of failing opaquely."""
    mock_ext_instance = MagicMock()
    mock_extractor_class.return_value = mock_ext_instance
    mock_ext_instance.get_show_metadata.side_effect = BotChallengeError(
        "RTP answered https://www.rtp.pt/x with its bot-detection challenge."
    )

    with patch.object(sys, "argv", ["rtp-podcaster"]), caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as exc:
            main()

    assert exc.value.code == 1
    assert "bot-detection challenge" in caplog.text
    assert "--from-snapshot" in caplog.text
