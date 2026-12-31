"""
Member display-name resolution, shared by every surface that names a
specific person for a human reader (CHN-14's participation rendering,
CHN-23's escalation messages).

resolve_display_name() moved here from p1.escalations.escalation_job's
own private _resolve_display_name (2026-09-23) so a second caller
(participation_rendering.py) can reuse it instead of re-implementing
the same lookup-with-fallback a second time -- exactly the kind of
drift escalation_job.py's own docstring already warned against for
wording, now true of this lookup too.

KNOWN_NAMES_PATH backstops resolve_display_name() for the real gap it
cannot itself close: messages_repo.py's _ensure_member_exists registers
an author_id whose message carried no name with itself as a placeholder
display_name, and ChannelMember.Read.All (the permission that would let this system
resolve one itself) is not yet granted. config/known_member_names.yaml
is the versioned-config answer to that gap: a human-confirmed mapping,
checked into git, applied by apply_known_names() to any member row
still sitting on its own placeholder -- never to a row a real Graph
sync has already resolved a richer name into.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import yaml

from p1.security.untrusted_text import safe_display_name
from p1.storage.db import DEFAULT_DB_PATH, get_connection

KNOWN_NAMES_PATH = Path("config/known_member_names.yaml")


def stored_display_name(member_id: str, *, db_path: str | Path = DEFAULT_DB_PATH) -> str:
    """This person's current members.display_name, exactly as stored -- a real name once
    either a real Graph sync or apply_known_names() has corrected the
    auto-registered placeholder (see messages_repo.py's own
    _ensure_member_exists docstring), still just their AAD id
    otherwise, since that is exactly what auto-registration stores
    until then. Falls back to member_id itself if the member row -- or
    even the members table itself -- is somehow missing entirely (a
    bare, un-migrated db_path a small standalone test hands this
    function directly, never real production data where init_db()
    always runs first): no caller of this function may ever crash over
    a missing name."""
    conn = get_connection(db_path)
    try:
        try:
            row = conn.execute("SELECT display_name FROM members WHERE id = ?", (member_id,)).fetchone()
        except sqlite3.OperationalError:
            return member_id
    finally:
        conn.close()
    return row["display_name"] if row and row["display_name"] else member_id


def resolve_display_name(member_id: str, *, db_path: str | Path = DEFAULT_DB_PATH) -> str:
    """The name to print in a digest or a Teams message: the name on file (see known_name), or else what is stored for
    them, made safe because people choose their own display names and a name must not be able to add formatting or links."""
    return known_name(member_id, db_path=db_path) or safe_display_name(stored_display_name(member_id, db_path=db_path))


def known_name(member_id: str, *, db_path: str | Path = DEFAULT_DB_PATH) -> str | None:
    """The person's name, made safe; None when only an id or an address is known for them. A channel's owner is recorded
    by email address, so an address is matched to the names on file."""
    name = stored_display_name(member_id, db_path=db_path)
    if name == member_id:
        name = _name_for_address(member_id, db_path=db_path) if "@" in member_id else None
    return safe_display_name(name) if name and "@" not in name else None


def member_ids(*, db_path: str | Path = DEFAULT_DB_PATH) -> list[str]:
    """Everyone on file."""
    conn = get_connection(db_path)
    try:
        return [row["id"] for row in conn.execute("SELECT id FROM members")]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _name_for_address(address: str, *, db_path: str | Path) -> str | None:
    """The one person on file whose name spells the address: Jane Doe for jane.doe@, janedoe@ or janed@. None when
    nobody or more than one person does, because a wrong name is worse than none."""
    wanted = re.sub(r"[^a-z0-9]", "", address.split("@")[0].lower())
    conn = get_connection(db_path)
    try:
        names = [row["display_name"] for row in conn.execute("SELECT DISTINCT display_name FROM members")]
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    matches = [name for name in names if wanted in _spellings(name)]
    return matches[0] if len(matches) == 1 else None


def _spellings(name: str) -> set[str]:
    words = [word for word in re.split(r"[^a-z0-9]+", name.lower()) if word]
    return {"".join(words), words[0] + words[-1][0]} if len(words) > 1 else set()


def load_known_names(path: str | Path = KNOWN_NAMES_PATH) -> dict[str, str]:
    """member_id -> confirmed real display_name, from the committed
    config file. An absent file (e.g. a fresh checkout before anyone
    has confirmed a name) is not an error -- it just means nothing to
    apply yet, same honest-empty-state convention this project uses
    elsewhere rather than treating "nothing recorded" as a failure."""
    file_path = Path(path)
    if not file_path.exists():
        return {}
    data = yaml.safe_load(file_path.read_text()) or {}
    return {str(member_id): str(name) for member_id, name in data.items()}


def apply_known_names(*, db_path: str | Path = DEFAULT_DB_PATH, known_names_path: str | Path = KNOWN_NAMES_PATH) -> int:
    """Applies config/known_member_names.yaml to the members table,
    updating display_name ONLY for a row still sitting on the
    auto-registration placeholder (display_name == id) -- a row a real
    Graph sync has already given a richer name to is never touched,
    same guarantee _ensure_member_exists's own INSERT OR IGNORE already
    makes for row creation. Safe to call any number of times (a no-op
    once every known row is already corrected); returns the number of
    rows actually changed this call."""
    known_names = load_known_names(known_names_path)
    if not known_names:
        return 0

    conn = get_connection(db_path)
    try:
        updated = 0
        for member_id, display_name in known_names.items():
            cursor = conn.execute(
                "UPDATE members SET display_name = ? WHERE id = ? AND display_name = ?",
                (display_name, member_id, member_id),
            )
            updated += cursor.rowcount
        conn.commit()
    finally:
        conn.close()
    return updated


def update_display_names(names: dict[str, str], *, db_path: str | Path = DEFAULT_DB_PATH) -> int:
    """Records real display names from a Graph member listing (member_id -> name), creating any
    member not seen yet. Graph is the source of truth for a name, so this overwrites the
    auto-registered placeholder and any older name; an empty name is ignored. Returns the number of
    rows changed."""
    conn = get_connection(db_path)
    try:
        changed = 0
        for member_id, display_name in names.items():
            if not member_id or not display_name:
                continue
            cursor = conn.execute(
                "INSERT INTO members (id, display_name) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET display_name = excluded.display_name "
                "WHERE members.display_name != excluded.display_name",
                (member_id, display_name),
            )
            changed += cursor.rowcount
        conn.commit()
    finally:
        conn.close()
    return changed
