"""Tests for the collector that runs on an ordinary connection."""

import json
import logging
import re
from datetime import datetime, timezone
import pathlib
from unittest.mock import MagicMock, patch

import pytest

from rtp_podcaster.collect import (
    MonthlyRotatingFileHandler,
    collect,
    configure_logging,
    commit_snapshot,
    fetch_data_branch,
    git,
    merge_episodes,
    parse_args,
    read_snapshot_at,
    sleep_jitter,
)
from rtp_podcaster.extractor import BotChallengeError, Episode
from rtp_podcaster.snapshot import SNAPSHOT_SCHEMA, episode_to_dict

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


def _extractor(mock_class, listed, show=("Alta Tensão", "https://i/x.png"), metadata=None):
    """Wire up a mocked extractor with the given listing and metadata behaviour."""
    extractor = MagicMock()
    mock_class.return_value = extractor
    extractor.get_show_metadata.return_value = show
    extractor.get_episode_list.return_value = listed
    extractor.extract_episode_metadata.side_effect = metadata or (
        lambda url: (f"https://cdn-ondemand.rtp.pt/{url[-14:]}.mp3", "a setlist")
    )
    return extractor


def _snapshot_doc(*episodes):
    """Build a snapshot document holding the given episodes."""
    return {
        "schema": SNAPSHOT_SCHEMA,
        "show_name": "Alta Tensão",
        "episodes": [episode_to_dict(ep) for ep in episodes],
    }


def _snapshot_json(*episodes):
    """Render a snapshot document as the JSON stored on the data branch."""
    return json.dumps(_snapshot_doc(*episodes))


def test_merge_episodes_puts_listed_first_and_dedupes():
    """Verify the listing wins over the snapshot and GUIDs are not duplicated."""
    merged = merge_episodes([_episode(3), _episode(2)], [_episode(2), _episode(1)], 10)

    assert [ep.title for ep in merged] == ["Episode 3", "Episode 2", "Episode 1"]


def test_merge_episodes_truncates():
    """Verify the merged list respects the episode cap."""
    merged = merge_episodes([_episode(3)], [_episode(2), _episode(1)], max_episodes=2)

    assert [ep.title for ep in merged] == ["Episode 3", "Episode 2"]


def test_git_error_includes_stderr():
    """Verify a failing git command reports what git said."""
    result = MagicMock(returncode=1, stderr="fatal: not a git repository", stdout="")
    with patch("rtp_podcaster.collect.subprocess.run", return_value=result):
        with pytest.raises(RuntimeError, match="not a git repository"):
            git(logger, "status")


def test_fetch_data_branch_returns_none_when_absent():
    """Verify a ref that is genuinely not there is reported as absent rather than fatal."""
    with patch("rtp_podcaster.collect.git_probe", return_value=(2, "")):
        assert fetch_data_branch(logger, "origin", "episodes") is None


def test_fetch_data_branch_raises_when_remote_is_unreachable():
    """Verify an auth or network failure is not mistaken for a brand-new branch.

    Mistaking it would make the run rebuild the snapshot from scratch and then fail the
    push as a non-fast-forward, having re-scraped every listed episode for nothing.
    """
    with patch(
        "rtp_podcaster.collect.git_probe",
        return_value=(128, "git@github.com: Permission denied (publickey)."),
    ):
        with pytest.raises(RuntimeError, match="Could not reach origin"):
            fetch_data_branch(logger, "origin", "episodes")


def test_fetch_data_branch_returns_sha():
    """Verify an existing data branch yields its commit SHA."""
    with patch("rtp_podcaster.collect.git_probe", return_value=(0, "")):
        with patch("rtp_podcaster.collect.git", side_effect=["", "abc123"]):
            assert fetch_data_branch(logger, "origin", "episodes") == "abc123"


def test_read_snapshot_at_returns_none_when_file_absent():
    """Verify a data branch without the snapshot file starts a new one."""
    with patch("rtp_podcaster.collect.git", side_effect=RuntimeError("path does not exist")):
        assert read_snapshot_at(logger, "abc123", "p254_episodes.json") is None


def test_read_snapshot_at_returns_the_document():
    """Verify the snapshot document is read straight out of the commit."""
    with patch("rtp_podcaster.collect.git", return_value=_snapshot_json(_episode(1))):
        data = read_snapshot_at(logger, "abc123", "p254_episodes.json")

    assert [ep["title"] for ep in data["episodes"]] == ["Episode 1"]


def test_commit_snapshot_builds_orphan_commit_when_branch_is_new():
    """Verify a new data branch gets a root commit, with no working tree involved."""
    calls = []

    def fake_git(_logger, *args, **kwargs):
        calls.append(args)
        return {"hash-object": "blob1", "write-tree": "tree1", "commit-tree": "commit1"}.get(
            args[0], ""
        )

    with patch("rtp_podcaster.collect.git", side_effect=fake_git):
        commit = commit_snapshot(
            logger, "origin", "episodes", "p254_episodes.json", "{}", None, "msg"
        )

    assert commit == "commit1"
    commands = [c[0] for c in calls]
    # No read-tree, because there is no parent to carry forward
    assert "read-tree" not in commands
    assert commands == ["hash-object", "update-index", "write-tree", "commit-tree", "push"]
    # Nothing checks out or stages into the real index
    assert not any(c[0] in {"checkout", "add", "commit", "worktree"} for c in calls)


def test_commit_snapshot_carries_parent_when_branch_exists():
    """Verify an existing data branch is extended rather than replaced."""
    calls = []

    def fake_git(_logger, *args, **kwargs):
        calls.append(args)
        return {"hash-object": "blob1", "write-tree": "tree1", "commit-tree": "commit2"}.get(
            args[0], ""
        )

    with patch("rtp_podcaster.collect.git", side_effect=fake_git):
        commit_snapshot(logger, "origin", "episodes", "p254_episodes.json", "{}", "parent1", "msg")

    assert ("read-tree", "parent1") in calls
    commit_tree = next(c for c in calls if c[0] == "commit-tree")
    assert "-p" in commit_tree and "parent1" in commit_tree


def test_commit_snapshot_explains_a_race():
    """Verify a branch that moved mid-run is reported as recoverable, not as data loss."""

    def fake_git(_logger, *args, **kwargs):
        if args[0] == "push":
            raise RuntimeError("! [rejected] non-fast-forward")
        return {"hash-object": "blob1", "write-tree": "tree1", "commit-tree": "c1"}.get(args[0], "")

    with patch("rtp_podcaster.collect.git", side_effect=fake_git):
        with pytest.raises(RuntimeError, match="Nothing was lost"):
            commit_snapshot(logger, "origin", "episodes", "p254_episodes.json", "{}", "p1", "msg")


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_seeds_a_new_data_branch(mock_extractor_class, _fetch, mock_commit, tmp_path):
    """Verify a first run commits every listed episode to a fresh data branch."""
    _extractor(mock_extractor_class, [_episode(2, mp3=False), _episode(1, mp3=False)])
    out = tmp_path / "local.json"

    assert collect(logger, _args(push=True, no_trigger=True, out=str(out))) == 0

    mock_commit.assert_called_once()
    content = mock_commit.call_args[0][4]
    parent = mock_commit.call_args[0][5]
    assert parent is None
    assert json.loads(content)["episode_count"] == 2
    # The local copy is for inspection only
    assert json.loads(out.read_text(encoding="utf-8"))["episode_count"] == 2


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.read_snapshot_at")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value="parent1")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_only_fetches_unknown_episodes(
    mock_extractor_class, _fetch, mock_read, mock_commit
):
    """Verify episodes already on the data branch are not fetched again."""
    mock_read.return_value = _snapshot_doc(_episode(1))
    extractor = _extractor(mock_extractor_class, [_episode(2, mp3=False), _episode(1, mp3=False)])

    assert collect(logger, _args(push=True, no_trigger=True)) == 0

    extractor.extract_episode_metadata.assert_called_once_with(_episode(2).url)
    content = json.loads(mock_commit.call_args[0][4])
    assert [ep["title"] for ep in content["episodes"]] == ["Episode 2", "Episode 1"]
    assert mock_commit.call_args[0][5] == "parent1", "must extend the existing branch"


@patch("rtp_podcaster.collect.gh_workflow_run")
@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.read_snapshot_at")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value="parent1")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_makes_no_commit_when_nothing_is_new(
    mock_extractor_class, _fetch, mock_read, mock_commit, mock_trigger
):
    """Verify an unchanged run neither commits nor triggers a publish."""
    mock_read.return_value = _snapshot_doc(_episode(1))
    _extractor(mock_extractor_class, [_episode(1, mp3=False)])

    assert collect(logger, _args(push=True)) == 0

    mock_commit.assert_not_called()
    mock_trigger.assert_not_called()


@patch("rtp_podcaster.collect.gh_workflow_run")
@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_triggers_the_publish_workflow(mock_extractor_class, _fetch, _commit, mock_trigger):
    """Verify pushing asks the publish workflow to run, since the data branch has none."""
    _extractor(mock_extractor_class, [_episode(1, mp3=False)])

    assert collect(logger, _args(push=True)) == 0

    mock_trigger.assert_called_once_with(logger, "publish.yml", "main")


@patch("rtp_podcaster.collect.gh_workflow_run")
@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_no_trigger_skips_the_workflow(
    mock_extractor_class, _fetch, mock_commit, mock_trigger
):
    """Verify --no-trigger still pushes but leaves the workflow alone."""
    _extractor(mock_extractor_class, [_episode(1, mp3=False)])

    assert collect(logger, _args(push=True, no_trigger=True)) == 0

    mock_commit.assert_called_once()
    mock_trigger.assert_not_called()


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_without_push_commits_nothing(mock_extractor_class, _fetch, mock_commit):
    """Verify the default run reports what it found without writing to the remote."""
    _extractor(mock_extractor_class, [_episode(1, mp3=False)])

    assert collect(logger, _args(push=False)) == 0

    mock_commit.assert_not_called()


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_on_empty_listing(mock_extractor_class, _fetch, mock_commit):
    """Verify an empty listing aborts without committing."""
    _extractor(mock_extractor_class, [])

    assert collect(logger, _args(push=True)) == 1
    mock_commit.assert_not_called()


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_on_missing_show_name(mock_extractor_class, _fetch, mock_commit):
    """Verify a show page that did not parse aborts without committing."""
    _extractor(mock_extractor_class, [_episode(1)], show=(None, None))

    assert collect(logger, _args(push=True)) == 1
    mock_commit.assert_not_called()


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_fails_when_no_episode_yields_audio(mock_extractor_class, _fetch, mock_commit):
    """Verify a run where no episode page yields audio aborts without committing."""
    _extractor(mock_extractor_class, [_episode(1, mp3=False)], metadata=lambda url: (None, None))

    assert collect(logger, _args(push=True)) == 1
    mock_commit.assert_not_called()


@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_propagates_bot_challenge(mock_extractor_class, _fetch):
    """Verify a challenged network surfaces as BotChallengeError for main() to explain."""
    extractor = MagicMock()
    mock_extractor_class.return_value = extractor
    extractor.get_show_metadata.side_effect = BotChallengeError("challenged")

    with pytest.raises(BotChallengeError):
        collect(logger, _args(push=True))


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.read_snapshot_at")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value="parent1")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_force_refresh_keeps_episodes_the_listing_no_longer_shows(
    mock_extractor_class, _fetch, mock_read, mock_commit
):
    """Verify --force-refresh refreshes the listing without discarding older episodes."""
    # The snapshot is the only record of anything older than the 12 the listing offers
    archive = [_episode(n) for n in range(20)]
    mock_read.return_value = _snapshot_doc(*archive)
    _extractor(mock_extractor_class, [_episode(n, mp3=False) for n in range(5)])

    assert collect(logger, _args(push=True, no_trigger=True, force_refresh=True)) == 0

    content = json.loads(mock_commit.call_args[0][4])
    assert content["episode_count"] == 20, "the archive must survive a forced refresh"
    # The listed episodes were re-fetched even though they were already known
    assert mock_extractor_class.return_value.extract_episode_metadata.call_count == 5


@patch("rtp_podcaster.collect.commit_snapshot")
@patch("rtp_podcaster.collect.read_snapshot_at")
@patch("rtp_podcaster.collect.fetch_data_branch", return_value="parent1")
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_force_refresh_commits_nothing_when_content_is_identical(
    mock_extractor_class, _fetch, mock_read, mock_commit
):
    """Verify a forced refresh that changes nothing produces no commit."""
    known = [_episode(1)]
    mock_read.return_value = _snapshot_doc(*known)
    _extractor(
        mock_extractor_class,
        [_episode(1, mp3=False)],
        metadata=lambda url: (_episode(1).mp3_url, _episode(1).description),
    )

    assert collect(logger, _args(push=True, force_refresh=True)) == 0

    mock_commit.assert_not_called()


def test_sleep_jitter_is_off_by_default():
    """Verify no sleep happens unless a jitter window is asked for."""
    with patch("rtp_podcaster.collect.time.sleep") as mock_sleep:
        sleep_jitter(logger, 0)
        sleep_jitter(logger, -5)

    mock_sleep.assert_not_called()


def test_sleep_jitter_stays_within_the_window():
    """Verify the delay is drawn from 0..seconds inclusive."""
    with patch("rtp_podcaster.collect.time.sleep") as mock_sleep:
        for _ in range(50):
            sleep_jitter(logger, 1800)

    delays = [call.args[0] for call in mock_sleep.call_args_list]
    assert len(delays) == 50
    assert all(0 <= d <= 1800 for d in delays)
    # A fixed delay would defeat the point of jittering
    assert len(set(delays)) > 1


@patch("rtp_podcaster.collect.fetch_data_branch", return_value=None)
@patch("rtp_podcaster.collect.RTPPlayExtractor")
def test_collect_sleeps_before_touching_the_network(mock_extractor_class, mock_fetch):
    """Verify the jitter is spent before the first remote call, not after."""
    order = []
    _extractor(mock_extractor_class, [_episode(1, mp3=False)])
    mock_fetch.side_effect = lambda *a, **k: order.append("fetch") or None

    with patch("rtp_podcaster.collect.time.sleep", side_effect=lambda d: order.append("sleep")):
        collect(logger, _args(jitter=600, push=False))

    assert order[:2] == ["sleep", "fetch"], f"expected sleep before fetch, got {order}"


def test_configure_logging_without_a_file_goes_to_stderr(tmp_path):
    """Verify omitting --log-file leaves the log on stderr and writes no file."""
    with patch("rtp_podcaster.collect.logging.basicConfig") as mock_basic:
        configure_logging(None, 90)

    assert mock_basic.call_args.kwargs.get("handlers") is None
    assert list(tmp_path.iterdir()) == []


def test_configure_logging_rotates_monthly_and_keeps_the_retention(tmp_path):
    """Verify --log-file installs a monthly rollover keeping retention_months of history."""
    log = tmp_path / "nested" / "collect.log"

    with patch("rtp_podcaster.collect.logging.basicConfig") as mock_basic:
        configure_logging(str(log), 3)

    handler = mock_basic.call_args.kwargs["handlers"][0]
    try:
        assert isinstance(handler, MonthlyRotatingFileHandler)
        assert handler.backupCount == 3
        assert handler.suffix == "%Y-%m"
        # The directory is created rather than the run failing on a fresh host
        assert log.parent.is_dir()
        # Timestamps are what make a once-a-day append log readable
        assert "%(asctime)s" in (handler.formatter._fmt or "")
    finally:
        handler.close()


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-12-08T10:00:00", "2027-01-01T00:00:00"),  # December wraps the year
        ("2026-01-31T23:59:59", "2026-02-01T00:00:00"),  # 31-day month
        ("2026-02-05T12:00:00", "2026-03-01T00:00:00"),  # short month
        ("2028-02-05T12:00:00", "2028-03-01T00:00:00"),  # leap February
    ],
)
def test_monthly_rollover_lands_on_the_first_of_the_next_month(tmp_path, at, expected):
    """Verify the rollover boundary is the next calendar month, including year wrap."""
    handler = MonthlyRotatingFileHandler(str(tmp_path / "c.log"), backup_count=3)
    try:
        now = datetime.fromisoformat(at).astimezone()
        rollover = handler.computeRollover(int(now.timestamp()))
        assert datetime.fromtimestamp(rollover).astimezone().isoformat()[:19] == expected
    finally:
        handler.close()


def test_monthly_backups_are_still_pruned(tmp_path):
    """Verify old monthly files are found for deletion, so retention is enforced.

    suffix and extMatch have to agree: if they disagree, getFilesToDelete silently
    matches nothing and the history grows without bound despite backupCount.
    """
    log = tmp_path / "collect.log"
    log.write_text("current\n", encoding="utf-8")
    for month in ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
        (tmp_path / f"collect.log.{month}").write_text("old\n", encoding="utf-8")

    handler = MonthlyRotatingFileHandler(str(log), backup_count=3)
    try:
        doomed = sorted(pathlib.Path(p).name for p in handler.getFilesToDelete())
    finally:
        handler.close()

    # Five backups, keeping three, so the two oldest go
    assert doomed == ["collect.log.2026-07", "collect.log.2026-08"]


def test_configure_logging_tolerates_a_zero_retention(tmp_path):
    """Verify a zero retention is clamped rather than passed through as negative."""
    with patch("rtp_podcaster.collect.logging.basicConfig") as mock_basic:
        configure_logging(str(tmp_path / "c.log"), 0)

    handler = mock_basic.call_args.kwargs["handlers"][0]
    try:
        assert handler.backupCount == 0
    finally:
        handler.close()


def test_log_file_actually_receives_timestamped_lines(tmp_path):
    """Verify a real run writes timestamped lines into the requested file."""
    log = tmp_path / "collect.log"
    configure_logging(str(log), 90)
    try:
        logging.getLogger("rtp_podcaster.collect").info("hello from the collector")
    finally:
        for h in logging.getLogger().handlers[:]:
            h.close()
            logging.getLogger().removeHandler(h)

    body = log.read_text(encoding="utf-8")
    assert "hello from the collector" in body
    # e.g. "2026-12-04 07:00:29+0000 INFO: ..."
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4} INFO: ", body)
