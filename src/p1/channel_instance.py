"""One Teams channel's summarizer, made from a folder (DEB's `channel` template).

The folder holds what is the channel's own: `channels/channel.yaml` (the same file as in config/channels), its database,
outcome records, logs and heartbeat. The code and the sign-ins in `.env` are shared, and everything in `.env` that
belongs to the first two channels is turned off here, so an instance can never write their database, mirror or
repositories: its summary lists the commits of the repositories its own channel file names, by every author. It nudges
and escalates as its channel file says, within the one daily nudge limit all channels share;
the blocker agent is off.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from p1.config.loader import CONFIG_DIR_ENV, ChannelConfigStore
from p1.config.schema import ChannelConfig


@dataclass(frozen=True)
class ChannelInstance:
    name: str
    folder: Path
    channel_id: str
    display_name: str

    @property
    def db_path(self) -> str:
        return str(self.folder / "p1.db")

    @property
    def heartbeat_file(self) -> str:
        return str(self.folder / "heartbeat" / "runner.beat")


def settings_for(folder: Path, channel: ChannelConfig | None = None) -> dict[str, str]:
    """What the process is given, over whatever `.env` says (a value set here, even empty, is not replaced by `.env`)."""
    return {
        CONFIG_DIR_ENV: str(folder / "channels"),
        "P1_DB_PATH": str(folder / "p1.db"),
        "P1_OUTCOMES_DIR": str(folder / "outcomes"),
        "P1_AUTO_APPROVE_FIRST_PUBLISH": "1",
        "P1_AUTO_APPROVE_FIRST_NUDGE": "1",
        "P1_BLOCKER_AGENT": "0",
        "P1_BLOCKER_AGENT_SENDS": "0",
        "P1_CHANNEL_REPOS": _repositories(channel),
        # The first channels' list of whose commits count would hide everyone else's here.
        "P1_COMMIT_AUTHORS": "",
        "SUPABASE_DB_URL": "",
    }


def _repositories(channel: ChannelConfig | None) -> str:
    """The channel's own repositories, as P1_CHANNEL_REPOS names them; empty when it has none."""
    if channel is None or not channel.repositories:
        return ""
    return f"{channel.channel_id}={','.join(channel.repositories)}"


def enter(folder: str | Path, environ: dict[str, str] | None = None) -> ChannelInstance:
    """Point this process at one instance's folder. Call it before the runner is imported, which loads `.env`."""
    folder = Path(folder).resolve()
    configs = ChannelConfigStore(folder / "channels").list_configured_channels()
    if len(configs) != 1:
        raise ValueError(f"{folder / 'channels'} must hold exactly one channel file, not {len(configs)}")
    (os.environ if environ is None else environ).update(settings_for(folder, configs[0]))
    return ChannelInstance(folder.name, folder, configs[0].channel_id, configs[0].display_name)
