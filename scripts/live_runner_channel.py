"""The live runner for a channel added in DEB: the same runner as the first two channels, pointed at its own folder.

    uv run python scripts/live_runner_channel.py --instance instances/channel-<name> [--mode log-only|live] [--once]

Nothing here is a second copy of the runner: it sets the instance's folder, channel and names on the one in
live_runner_p1_agent_test.py, which reads them each time it uses them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE, _HERE.parent / "src", _HERE.parent / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from p1.channel_instance import ChannelInstance, enter
from p1.config.loader import ChannelConfigStore
from p1.ingestion.channel_roster import ChannelRoster, nobody_yet


def point_at(runner, instance: ChannelInstance) -> None:
    """Set the runner's channel, database and names to the instance's, and have it read the roster as it is now."""
    runner.CHANNEL_ID = instance.channel_id
    runner.RUNNER = instance.name
    runner.LIVE_DB_PATH = instance.db_path
    plain_log = runner._log

    def log(message: str) -> None:
        plain_log(f"[{instance.display_name}] {message}")

    runner._log = log
    names, roster = runner._member_names, ChannelRoster()

    class NamesThenRoster:
        def refresh(self, reader, channel_id, db_path, log):
            names.refresh(reader, channel_id, db_path, log)
            roster.keep(reader, channel_id, db_path, log)

    runner._member_names = NamesThenRoster()
    _publish_with_the_current_roster(runner, instance, log)


def _publish_with_the_current_roster(runner, instance: ChannelInstance, log) -> None:
    """The runner gives its summary jobs the channel file as it was at start. An instance's file starts with a
    stand-in roster, so its jobs are given the settings as they are now, and nothing is posted before its people are
    known (the next catch-up, five minutes on, posts it)."""
    publish, catch_up = runner._run_with_retries_locked, runner._catch_up

    def current():
        try:
            config = ChannelConfigStore().get_effective_config(instance.channel_id, db_path=instance.db_path)
        except Exception as exc:  # noqa: BLE001 -- a publishing tick must never crash the scheduler
            log(f"[publish] SKIPPED -- the channel's settings could not be read ({type(exc).__name__})")
            return None
        if nobody_yet(config.roster):
            log("[publish] waiting: nobody in this channel is known yet")
            return None
        return config

    def publish_now(label, job, kwargs):
        if (config := current()) is not None:
            publish(label, job, {**kwargs, "config": config})

    def catch_up_now(**kwargs):
        if (config := current()) is not None:
            catch_up(**{**kwargs, "config": config})

    runner._run_with_retries_locked, runner._catch_up = publish_now, catch_up_now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--instance", required=True, type=Path, help="the instance's folder")
    args, rest = parser.parse_known_args(argv)
    instance = enter(args.instance)
    Path(instance.db_path).parent.mkdir(parents=True, exist_ok=True)

    import live_runner_p1_agent_test as runner

    point_at(runner, instance)
    if "--heartbeat-file" not in rest:
        rest = [*rest, "--heartbeat-file", instance.heartbeat_file]
    return runner.main(rest)


if __name__ == "__main__":
    raise SystemExit(main())
