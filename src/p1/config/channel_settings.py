"""What DEB shows and changes of a channel's settings: the roster, the update window and the exceptions.

DEB never opens P1's database. It runs `scripts/channel_config_cli.py`, which calls the two functions
here, and reads the one JSON line that comes back. The write goes through
`ChannelConfigStore.update_channel_config`, the same single validated path the Streamlit page and the
Copilot Studio connector use, so a change made from DEB gets the same checks, the same version bump
and the same audit row as a change made anywhere else.

`set_people` is what DEB runs when a channel is added with its members named.

Nothing here prints, and nothing here reaches the network.
"""

from __future__ import annotations

from datetime import date, time
from pathlib import Path
from typing import Any

from p1.config.loader import ChannelConfigStore
from p1.config.schema import ChannelConfig
from p1.storage.db import DEFAULT_DB_PATH, get_connection, init_db
from p1.storage.members_repo import stored_display_name, update_display_names

ROSTER_LIMIT = 1000
"""The most people one channel's roster may have through this page."""
TEXT_LIMIT = 200
"""The longest member id or reason this page accepts."""
EDITABLE = frozenset({"roster", "update_window_start", "update_window_end", "exceptions", "version"})


class SettingsRefused(Exception):
    """The change was not made, and this says why in a sentence for a person."""


def _clock(value: time) -> str:
    return value.strftime("%H:%M")


def _person(member_id: str, db_path: str | Path) -> dict[str, str]:
    return {"member_id": member_id, "name": stored_display_name(member_id, db_path=db_path)}


def _others(config: ChannelConfig, db_path: str | Path) -> list[dict[str, str]]:
    """The people this database knows who are not on the roster, by name, so one can be added without typing an id."""
    conn = get_connection(db_path)
    try:
        known = [row[0] for row in conn.execute("SELECT id FROM members ORDER BY lower(display_name), id LIMIT ?", (ROSTER_LIMIT,))]
    finally:
        conn.close()
    listed = set(config.roster)
    return [_person(member, db_path) for member in known if member not in listed]


def describe(config: ChannelConfig, db_path: str | Path) -> dict[str, Any]:
    """The channel's three editable settings, with each person's name beside their id, and who else could be added."""
    return {
        "channel_id": config.channel_id,
        "name": config.display_name,
        "version": config.version,
        "roster": [_person(member, db_path) for member in config.roster],
        "others": _others(config, db_path),
        "update_window_start": _clock(config.update_window_start),
        "update_window_end": _clock(config.update_window_end),
        "exceptions": [
            {**_person(entry.member_id, db_path), "reason": entry.reason,
             **({"until": entry.until.isoformat()} if entry.until else {})}
            for entry in config.exceptions
        ],
    }


def current_config(store: ChannelConfigStore, channel_id: str, db_path: str | Path) -> ChannelConfig:
    try:
        return store.get_effective_config(channel_id, db_path=db_path)
    except KeyError as unknown:
        raise SettingsRefused("P1 has no settings for that channel.") from unknown


def show(channel_id: str, *, db_path: str | Path = DEFAULT_DB_PATH, store: ChannelConfigStore | None = None) -> dict:
    return describe(current_config(store or ChannelConfigStore(), channel_id, db_path), db_path)


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsRefused(f"Every {what} needs some text.")
    text = value.strip()
    if len(text) > TEXT_LIMIT:
        raise SettingsRefused(f"A {what} may be at most {TEXT_LIMIT} characters.")
    return text


def _roster(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        raise SettingsRefused("The roster needs at least one person.")
    if len(value) > ROSTER_LIMIT:
        raise SettingsRefused(f"The roster may hold at most {ROSTER_LIMIT} people.")
    people = [_text(member, "member id") for member in value]
    if len(set(people)) != len(people):
        raise SettingsRefused("Someone is on the roster twice.")
    return people


def _exceptions(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise SettingsRefused("The exceptions must be a list.")
    found = []
    for entry in value:
        if not isinstance(entry, dict):
            raise SettingsRefused("Every exception names a person and a reason.")
        each = {"member_id": _text(entry.get("member_id"), "member id"), "reason": _text(entry.get("reason"), "reason")}
        if entry.get("until"):
            each["until"] = _day(entry["until"], "end of an exception")
        found.append(each)
    return found


def _day(value: object, what: str) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError as bad:
        raise SettingsRefused(f"The {what} is not a date.") from bad


def _clock_time(value: object, what: str) -> time:
    try:
        return time.fromisoformat(str(value))
    except ValueError as bad:
        raise SettingsRefused(f"The {what} is not a time of day.") from bad


def _differences(config: ChannelConfig, changes: dict[str, Any]) -> dict[str, Any]:
    """Only the settings that are not already what they were asked to be, so asking for what is
    already so writes nothing and adds no audit row."""
    given: dict[str, Any] = {}
    if "roster" in changes:
        given["roster"] = _roster(changes["roster"])
    if "update_window_start" in changes:
        given["update_window_start"] = _clock_time(changes["update_window_start"], "start of the window")
    if "update_window_end" in changes:
        given["update_window_end"] = _clock_time(changes["update_window_end"], "end of the window")
    if "exceptions" in changes:
        given["exceptions"] = _exceptions(changes["exceptions"])
    now = {
        "roster": config.roster,
        "update_window_start": config.update_window_start,
        "update_window_end": config.update_window_end,
        "exceptions": [e.model_dump(mode="json", exclude_none=True) for e in config.exceptions],
    }
    return {name: value for name, value in given.items() if value != now[name]}


def save(
    channel_id: str,
    changes: dict[str, Any],
    *,
    updated_by: str,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ChannelConfigStore | None = None,
) -> tuple[str, dict]:
    """Make the change, and say in a sentence what happened and what the settings are now.

    `changes["version"]` is the version the person was looking at: when the settings have moved on
    since, nothing is written, so one person's edit never undoes another's without being seen."""
    store = store or ChannelConfigStore()
    if not isinstance(changes, dict) or set(changes) - EDITABLE:
        raise SettingsRefused("Only the roster, the update window and the exceptions can be changed here.")
    current = current_config(store, channel_id, db_path)
    if changes.get("version") != current.version:
        raise SettingsRefused("These settings changed after you opened them. Reload them, then make your change again.")
    differences = _differences(current, changes)
    if not differences:
        return "Nothing changed: those are already the settings.", describe(current, db_path)
    try:
        saved = store.update_channel_config(channel_id, updated_by=updated_by, db_path=db_path, **differences)
    except ValueError as refused:
        raise SettingsRefused(_first_reason(refused)) from refused
    return f"Saved. The settings are now at version {saved.version}.", describe(saved, db_path)


def set_people(
    channel_id: str,
    people: object,
    *,
    updated_by: str,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ChannelConfigStore | None = None,
) -> tuple[str, dict]:
    """Make these people the roster, and keep their names. `people` is a list of {"id", "name"}. A roster written
    here is a person's, so the channel's member list never replaces it. Makes the database if it is not there yet,
    as a channel's is not until its agent first runs."""
    store = store or ChannelConfigStore()
    if not isinstance(people, list) or not all(isinstance(each, dict) for each in people):
        raise SettingsRefused("The people must be a list, each with an id and a name.")
    named = [(_text(each.get("id"), "member id"), _text(each.get("name"), "name")) for each in people]
    roster = _roster([member for member, _ in named])
    init_db(db_path)
    store.sync_to_db(db_path)  # as a runner does at start; a person's earlier settings are kept
    current_config(store, channel_id, db_path)
    update_display_names(dict(named), db_path=db_path)
    saved = store.update_channel_config(channel_id, roster=roster, updated_by=updated_by, db_path=db_path)
    count = "1 person is" if len(roster) == 1 else f"{len(roster)} people are"
    return f"Saved. {count} on the roster.", describe(saved, db_path)


def _first_reason(refused: ValueError) -> str:
    """The schema's own sentence for what is wrong, without the library's framing around it."""
    errors = getattr(refused, "errors", None)
    if callable(errors):
        for error in errors():
            message = str(error.get("msg", "")).removeprefix("Value error, ")
            if message:
                return message.capitalize() if message.islower() else message
    return "Those settings are not allowed."
