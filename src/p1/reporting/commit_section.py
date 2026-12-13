"""
The day's git commits for a channel's daily digest: each author's under their name, each with a link to it on GitHub.

OFF unless P1_CHANNEL_REPOS says which repositories belong to a channel, e.g.
    P1_CHANNEL_REPOS="p1-agent-test=/path/to/P2_PM_Delivery_Steward,/path/to/P3_Agents"
(channels split by ";", a channel's repositories by ",", the channel by its display name or id). Unset, the digest is exactly what it was.

A repository may also be written "github:Owner/name", and is then fetched from GitHub first (p1.reporting.commit_history). P1_COMMIT_AUTHORS says
whose commits are listed, and under which member's name.

Read in code, never by a model. A folder is only read, with `git log`, `git remote` and `git for-each-ref`; no password is asked for, and a commit
is listed once it is there, on any branch. A commit links to the first remote known to hold it (the
organisation's copy, then this person's own); one that is not pushed is listed without a link rather than with a dead one. The day is the
channel's calendar day, so a commit made after the digest goes out is in no digest. A repository that cannot be read is said so in the section,
and never takes the digest down.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from p1.reporting.commit_history import people, readable

logger = logging.getLogger(__name__)

ENV_REPOS = "P1_CHANNEL_REPOS"
ENV_AUTHORS = "P1_COMMIT_AUTHORS"
COMMITS_PER_AUTHOR = 20  # a busy day has dozens; the rest are counted, not listed

_FIELD, _RECORD = "\x1f", "\x1e"
_LOG_FORMAT = f"%H{_FIELD}%an{_FIELD}%cI{_FIELD}%s{_RECORD}"
_TIMEOUT_SECONDS = 20
_GITHUB = re.compile(r"^(?:https://(?:[^@/]+@)?github\.com/|(?:ssh://)?git@github\.com[:/])(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?/?$")
_PREFERRED = ("dt3org", "origin")


class _Unreadable(Exception):
    pass


@dataclass(frozen=True)
class Commit:
    sha: str
    author: str
    subject: str
    committed_at: datetime
    repo: str
    url: str | None


def repos_for(display_name: str, channel_id: str) -> list[Path]:
    """The repositories set for this channel (by display name, ignoring case, or by id); empty when none."""
    raw = (os.environ.get(ENV_REPOS) or "").strip()
    for entry in filter(None, (part.strip() for part in raw.split(";"))):
        name, _, paths = entry.partition("=")
        if name.strip().lower() in (display_name.lower(), channel_id.lower()):
            return [Path(p.strip()).expanduser() for p in paths.split(",") if p.strip()]
    return []


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(  # fixed read-only subcommands; the folder is an argument, never a shell string
            ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
            timeout=_TIMEOUT_SECONDS, env=env,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise _Unreadable(f"{repo.name}: {type(exc).__name__}") from exc
    return done.stdout


def _web_pages(repo: Path) -> dict[str, str]:
    """Each GitHub remote and its web page, preferred first. A password written in an address is never kept."""
    pages = {}
    for name in _git(repo, "remote").split():
        match = _GITHUB.match(_git(repo, "remote", "get-url", name).strip())
        if match:
            pages[name] = f"https://github.com/{match['owner']}/{match['repo']}"
    order = lambda item: (_PREFERRED.index(item[0]) if item[0] in _PREFERRED else len(_PREFERRED), item[0])
    return dict(sorted(pages.items(), key=order))


def _url(repo: Path, sha: str, pages: dict[str, str]) -> str | None:
    for name, page in pages.items():
        if _git(repo, "for-each-ref", "--count=1", f"--contains={sha}", f"refs/remotes/{name}").strip():
            return f"{page}/commit/{sha}"
    return None


def _commits_of(repo: Path, day: date, zone: ZoneInfo) -> list[Commit]:
    raw = _git(repo, "log", "--branches", "--remotes", f"--format={_LOG_FORMAT}")
    today = []
    for record in filter(None, (r.strip("\n") for r in raw.split(_RECORD))):
        sha, author, when, subject = record.split(_FIELD, 3)
        committed_at = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if committed_at.astimezone(zone).date() == day:
            today.append((sha, author, subject, committed_at))
    if not today:
        return []
    pages = _web_pages(repo)
    name = next(iter(pages.values())).rsplit("/", 1)[-1] if pages else repo.resolve().name
    found = []
    for sha, author, subject, when in today:
        url = _url(repo, sha, pages)
        found.append(Commit(sha, author, subject, when, url.split("/")[-3] if url else name, url))  # named as its link is
    return found


def _plain(text: str) -> str:
    """Words from git, unable to make a disguised link or a tag: "[words](url)" becomes "[words] (url)"."""
    return re.sub(r"\]\s*\(", "] (", text).replace("<", "‹").replace(">", "›")


def commit_section(display_name: str, channel_id: str, day: date, timezone: str) -> list[str]:
    """The digest's lines for the day's commits, ending with a blank one; none at all when no repository is set for the channel."""
    configured = repos_for(display_name, channel_id)
    if not configured:
        return []
    repos, stale = readable(configured)
    zone = ZoneInfo(timezone)
    commits: list[Commit] = []
    unreadable: list[str] = []
    for repo in repos:
        try:
            commits += _commits_of(repo, day, zone)
        except (_Unreadable, ValueError) as exc:
            logger.warning("digest_commits_unreadable repo=%s error=%s", repo.name, exc)
            unreadable.append(repo.name)
    commits = list({c.sha: c for c in reversed(commits)}.values())  # one repository may be a copy of another: the first one named wins
    members = people(os.environ.get(ENV_AUTHORS))
    if members:
        commits = [replace(c, author=members[c.author.casefold()]) for c in commits if c.author.casefold() in members]
    by_author: dict[str, list[Commit]] = {}
    for commit in sorted(commits, key=lambda c: (c.committed_at, c.sha)):
        by_author.setdefault(commit.author, []).append(commit)
    out = [f"## Commits ({len(commits)})"]
    if not commits:
        nobody = "- No commits by this channel's members today." if members else "- No commits today."
        out.append(nobody if not (unreadable or stale) else "- None could be read.")
    for author, mine in sorted(by_author.items(), key=lambda pair: pair[0].casefold()):
        out.append(f"**{_plain(author)}** ({len(mine)})")
        for c in mine[:COMMITS_PER_AUTHOR]:
            source = f" ([source]({c.url}))" if c.url else ""
            out.append(f"- {c.sha[:7]}: {_plain(c.subject)} ({c.repo}){source}")
        if len(mine) > COMMITS_PER_AUTHOR:
            out.append(f"- and {len(mine) - COMMITS_PER_AUTHOR} more")
    if unreadable:
        out.append(f"- Not read: {', '.join(sorted(unreadable))}.")
    if stale:
        out.append(f"- Not brought up to date from GitHub: {', '.join(sorted(stale))}.")
    out.append("")
    return out
