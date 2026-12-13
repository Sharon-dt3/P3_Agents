"""The daily digest's commits: by author, each linked to GitHub, only for a channel with repositories set, and never able to break the digest."""

import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from p1.reporting.commit_history import ENV_HISTORY_DIR, readable
from p1.reporting.commit_section import ENV_AUTHORS, ENV_REPOS, commit_section

DAY = date(2026, 12, 12)
CHANNEL = "19:abc@thread.tacv2"


@pytest.fixture(autouse=True)
def _nobody_named(monkeypatch):
    monkeypatch.delenv(ENV_AUTHORS, raising=False)


def git(repo, *args, who="Ada", when="2026-12-12T10:00:00+05:30"):
    env = {**os.environ, "GIT_AUTHOR_NAME": who, "GIT_AUTHOR_EMAIL": "a@example.test", "GIT_COMMITTER_NAME": who,
           "GIT_COMMITTER_EMAIL": "a@example.test", "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def make_repo(folder, *commits):
    folder.mkdir()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    for message, more in commits:
        git(folder, "commit", "-q", "--allow-empty", "-m", message, **more)
    return folder


def on_github(repo, remote="origin", url="https://github.com/me/thing.git", sha="HEAD"):
    """What a push or a fetch leaves behind: the remote, and its record of a branch holding `sha`."""
    git(repo, "remote", "add", remote, url)
    git(repo, "update-ref", f"refs/remotes/{remote}/main", sha)


def section(monkeypatch, *repos, day=DAY):
    monkeypatch.setenv(ENV_REPOS, "p1-agent-test=" + ",".join(str(r) for r in repos))
    return "\n".join(commit_section("p1-agent-test", CHANNEL, day, "Asia/Colombo"))


def test_without_the_setting_the_digest_gets_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv(ENV_REPOS, raising=False)
    assert commit_section("p1-agent-test", CHANNEL, DAY, "Asia/Colombo") == []
    monkeypatch.setenv(ENV_REPOS, f"another-channel={tmp_path}")
    assert commit_section("p1-agent-test", CHANNEL, DAY, "Asia/Colombo") == []


def test_each_authors_commits_are_under_their_name_with_a_link_to_each(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}), ("second", {"who": "Bo"}), ("third", {}))
    on_github(repo)

    text = section(monkeypatch, repo)

    assert text.startswith("## Commits (3)\n**Ada** (2)\n- ")
    assert "\n**Bo** (1)\n- " in text
    for line in [each for each in text.splitlines() if each.startswith("- ")]:
        sha = line[2:9]
        assert f" (thing) ([source](https://github.com/me/thing/commit/{sha}" in line


def test_the_organisations_copy_is_linked_when_it_holds_the_commit_and_no_password_is_shown(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}), ("second", {}))
    on_github(repo, url="https://someone:secret@github.com/me/thing.git")
    on_github(repo, "dt3org", "git@github.com:Org/thing-agent.git", sha="HEAD~1")

    text = section(monkeypatch, repo)

    first, second = [each for each in text.splitlines() if each.startswith("- ")]
    assert "(thing-agent) ([source](https://github.com/Org/thing-agent/commit/" in first
    assert "(thing) ([source](https://github.com/me/thing/commit/" in second  # named as the link is
    assert "secret" not in text


def test_a_commit_that_is_not_pushed_is_listed_without_a_link(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("local only", {}))

    text = section(monkeypatch, repo)

    assert ": local only (r)" in text and "[source]" not in text


def test_only_the_channels_own_day_is_listed_from_any_branch(monkeypatch, tmp_path):
    repo = make_repo(
        tmp_path / "r",
        ("day before", {"when": "2026-12-11T23:00:00+05:30"}),
        ("late at night in UTC", {"when": "2026-12-11T20:00:00+00:00"}),  # 01:30 on the 12th in Colombo
    )
    git(repo, "checkout", "-q", "-b", "side")
    git(repo, "commit", "-q", "--allow-empty", "-m", "on a side branch")
    git(repo, "checkout", "-q", "-")

    text = section(monkeypatch, repo)

    assert "## Commits (2)" in text and "on a side branch" in text and "late at night in UTC" in text and "day before" not in text


def test_words_from_git_cannot_disguise_a_link_or_add_a_tag(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("see [the doc](http://bad.example) <at>all</at>", {}))

    text = section(monkeypatch, repo)

    assert "](http://bad.example)" not in text and "<at>" not in text


def test_a_long_list_is_cut_and_says_how_many_more(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", *[(f"change {n}", {}) for n in range(23)])

    text = section(monkeypatch, repo)

    assert "**Ada** (23)" in text and "- and 3 more" in text
    assert sum(line.startswith("- ") for line in text.splitlines()) == 21


def test_a_quiet_day_says_so(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}))

    assert section(monkeypatch, repo, day=date(2026, 12, 13)) == "## Commits (0)\n- No commits today.\n"


def test_a_folder_that_cannot_be_read_is_named_and_the_rest_are_still_listed(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}))
    plain = tmp_path / "not_a_repo"
    plain.mkdir()

    text = section(monkeypatch, repo, plain)

    assert "first" in text and "- Not read: not_a_repo." in text


def test_only_the_named_peoples_commits_are_listed_each_under_the_members_name(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("one", {"who": "ada-lovelace"}), ("two", {"who": "Ada L"}), ("three", {"who": "Somebody Else"}))
    monkeypatch.setenv(ENV_AUTHORS, "Ada Lovelace=Ada-Lovelace|ada l")

    text = section(monkeypatch, repo)

    assert text.startswith("## Commits (2)\n**Ada Lovelace** (2)\n- ")
    assert "three" not in text and "Somebody Else" not in text


def test_a_day_with_only_other_peoples_commits_says_none_by_members(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("one", {"who": "Somebody Else"}))
    monkeypatch.setenv(ENV_AUTHORS, "Ada Lovelace=ada")

    assert "- No commits by this channel's members today." in section(monkeypatch, repo)


def test_a_commit_in_two_copies_of_a_repository_is_listed_once(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}))
    subprocess.run(["git", "clone", "-q", str(repo), str(tmp_path / "copy")], check=True, capture_output=True)

    assert section(monkeypatch, repo, tmp_path / "copy").startswith("## Commits (1)\n")


def from_disk(monkeypatch, folder):
    """Stand a folder of repositories in for https://github.com/, so fetching needs no network."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{folder}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")


def test_a_repository_on_github_is_fetched_and_each_commit_is_linked(monkeypatch, tmp_path):
    (tmp_path / "hub" / "me").mkdir(parents=True)
    source = make_repo(tmp_path / "hub" / "me" / "thing.git", ("from the organisation", {}))
    monkeypatch.setenv(ENV_HISTORY_DIR, str(tmp_path / "history"))
    from_disk(monkeypatch, tmp_path / "hub")
    folders, stale = readable([Path("github:me/thing")])
    monkeypatch.delenv("GIT_CONFIG_COUNT")  # read back as it is on a real machine, where the address is GitHub's

    assert stale == [] and folders == [tmp_path / "history" / "me__thing"] and source.exists()
    text = section(monkeypatch, "github:me/thing")
    assert "from the organisation (thing) ([source](https://github.com/me/thing/commit/" in text


def test_a_repository_that_cannot_be_fetched_is_named_and_the_rest_are_still_listed(monkeypatch, tmp_path):
    repo = make_repo(tmp_path / "r", ("first", {}))
    monkeypatch.setenv(ENV_HISTORY_DIR, str(tmp_path / "history"))
    from_disk(monkeypatch, tmp_path / "no-such-hub")

    text = section(monkeypatch, repo, "github:me/gone")

    assert "first" in text and "- Not brought up to date from GitHub: me/gone." in text


def test_an_entry_that_is_not_an_owner_and_a_name_is_not_fetched(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_HISTORY_DIR, str(tmp_path / "history"))

    assert readable([Path("github:me/thing/../../x")]) == ([], ["me/thing/../../x"])
    assert not (tmp_path / "history").exists()
