"""Show or change one channel's roster, update window and exceptions, for DEB.

DEB runs this in P1's folder and reads the single JSON line it prints, so the console never opens P1's
database. It is a thin wrapper over p1.config.channel_settings, which goes through the same
ChannelConfigStore.update_channel_config the Streamlit page uses.

Usage:
    uv run python scripts/channel_config_cli.py --db-path data/p1_live.db show <channel_id>
    uv run python scripts/channel_config_cli.py --db-path data/p1_live.db save <channel_id> \\
        --updated-by <who> --changes '{"version": 2, "roster": ["..."]}'

    uv run python scripts/channel_config_cli.py --db-path instances/<id>/p1.db members <channel_id> \\
        --updated-by <who> --people '[{"id": "...", "name": "..."}]'

`show` prints the settings. `members` sets who is on the roster, with their names. `save` prints whether it saved, in a sentence, and the settings as they are
after. Exit 0 when it did what was asked (or there was nothing to change), 1 when it refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "spine" / "src"))

from p1.config import channel_settings
from p1.storage.db import DEFAULT_DB_PATH


def _say(**fields: object) -> None:
    print(json.dumps(fields))


def cmd_show(args: argparse.Namespace) -> int:
    try:
        _say(ok=True, settings=channel_settings.show(args.channel_id, db_path=args.db_path))
    except channel_settings.SettingsRefused as refused:
        _say(ok=False, said=str(refused))
        return 1
    return 0


def cmd_save(args: argparse.Namespace) -> int:
    try:
        changes = json.loads(args.changes)
        said, settings = channel_settings.save(
            args.channel_id, changes, updated_by=args.updated_by, db_path=args.db_path
        )
    except json.JSONDecodeError:
        _say(ok=False, said="The changes were not understood.")
        return 1
    except channel_settings.SettingsRefused as refused:
        _say(ok=False, said=str(refused))
        return 1
    _say(ok=True, said=said, settings=settings)
    return 0


def cmd_members(args: argparse.Namespace) -> int:
    try:
        people = json.loads(args.people)
        said, settings = channel_settings.set_people(
            args.channel_id, people, updated_by=args.updated_by, db_path=args.db_path
        )
    except json.JSONDecodeError:
        _say(ok=False, said="The list of people was not understood.")
        return 1
    except channel_settings.SettingsRefused as refused:
        _say(ok=False, said=str(refused))
        return 1
    _say(ok=True, said=said, settings=settings)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help=f"default: {DEFAULT_DB_PATH}")
    sub = parser.add_subparsers(dest="command", required=True)

    show = sub.add_parser("show", help="Print one channel's editable settings")
    show.add_argument("channel_id")
    show.set_defaults(func=cmd_show)

    save = sub.add_parser("save", help="Change the roster, window or exceptions of one channel")
    save.add_argument("channel_id")
    save.add_argument("--updated-by", required=True, help="who made the change, for the audit row")
    save.add_argument("--changes", required=True, help="JSON: version, then any of the settings to change")
    save.set_defaults(func=cmd_save)

    members = sub.add_parser("members", help="Set who is on the roster, by id and name")
    members.add_argument("channel_id")
    members.add_argument("--updated-by", required=True, help="who made the change, for the audit row")
    members.add_argument("--people", required=True, help='JSON: [{"id": "...", "name": "..."}]')
    members.set_defaults(func=cmd_members)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
