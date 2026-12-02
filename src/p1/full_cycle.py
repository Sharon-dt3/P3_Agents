"""One full cycle of a P1 runner, then exit (DEB's "run once").

A cycle does what the running runner's schedule would have done by now, once: it pulls the channel's
messages, then makes the digests that are due and unsent, then runs the nudges and escalations if the
update window has closed. Anything whose time has not come waits. That matters: a digest made at 10:00
would take the place of the real one (there is one per channel per day), and a nudge sent before the
window closes would chase people who still have time and use up their nudge for the day.

The cycle uses the same jobs as the runner, on the same database, with whatever publisher the mode chose.
In log-only mode nothing reaches Teams; in live mode it does.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from p1.config.calendar import WEEKDAY_NAMES, is_working_day
from p1.config.schema import ChannelConfig
from p1.escalations.escalation_job import run_escalation_job
from p1.nudges.nudge_job import run_nudge_job
from p1.publishing.catchup import run_missed_publishing
from p1.publishing.daily_job import run_daily_digest_job
from p1.publishing.weekly_job import run_weekly_rollup_job


@dataclass(frozen=True)
class StepOutcome:
    step: str
    ok: bool
    detail: str
    due: bool = True

    def line(self) -> str:
        if not self.due:
            return f"waiting {self.step}: {self.detail}"
        return f"{'ok' if self.ok else 'FAILED'} {self.step}: {self.detail}"


def run_full_cycle(
    config: ChannelConfig,
    gateway,
    publisher,
    *,
    ingest: Callable[[], None],
    db_path: str | Path,
    now: datetime | None = None,
    live_config: Callable[[], ChannelConfig] | None = None,
) -> list[StepOutcome]:
    """The steps of one cycle, in the runner's own order. A step that fails does not stop the ones after it,
    except that nothing is built on messages that could not be pulled.

    `live_config` reads the channel's config as it is now, with any edit made since the runner was deployed
    (roster, window, exceptions). The runner reads it again on every nudge tick, so the nudge step does too:
    a person excused from nudges a minute ago must not be nudged. Without it the given config is used."""
    zone = ZoneInfo(config.timezone)
    local = (now or datetime.now(zone)).astimezone(zone)

    pulled = _attempt("ingest", ingest, lambda _: "pulled and classified the latest messages")
    if not pulled.ok:
        stale = f"nothing else was run, because it would use out-of-date messages ({pulled.detail})"
        return [pulled, StepOutcome("cycle", False, stale)]

    outcomes = [pulled]
    outcomes += _publishing(config, gateway, publisher, db_path, local)
    outcomes += _nudging(config, live_config, publisher, db_path, local)
    return outcomes


def run_once(
    config: ChannelConfig, gateway, publisher, *, ingest: Callable[[], None], db_path: str | Path,
    log: Callable[[str], None], live_config: Callable[[], ChannelConfig] | None = None,
) -> int:
    """A full cycle, printed line by line. The exit code is 0 when nothing failed, else 1."""
    outcomes = run_full_cycle(config, gateway, publisher, ingest=ingest, db_path=db_path, live_config=live_config)
    for outcome in outcomes:
        log(outcome.line())
    log(summarise(outcomes))
    return 0 if succeeded(outcomes) else 1


def summarise(outcomes: Iterable[StepOutcome]) -> str:
    outcomes = list(outcomes)
    waiting = sum(1 for o in outcomes if not o.due)
    failed = sum(1 for o in outcomes if o.due and not o.ok)
    ran = len(outcomes) - waiting - failed
    text = f"Full cycle: {ran} ran, {waiting} not due yet"
    return text + (f", {failed} FAILED." if failed else ".")


def succeeded(outcomes: Iterable[StepOutcome]) -> bool:
    return all(o.ok or not o.due for o in outcomes)


def _publishing(config, gateway, publisher, db_path, local: datetime) -> list[StepOutcome]:
    day = local.date()
    try:
        # the jobs are told the day, so the one that is overdue and the one that is made are the same day
        ran = run_missed_publishing(
            config, gateway, publisher, db_path=db_path, now=local, grace_minutes=0,
            daily_job=partial(run_daily_digest_job, day=day), weekly_job=partial(run_weekly_rollup_job, week_end=day),
        )
    except Exception as error:  # noqa: BLE001 - reported; the nudges still run
        outcomes = [StepOutcome("publishing", False, f"{type(error).__name__}: {error}")]
    else:
        outcomes = [
            StepOutcome(kind, True, f"{result.date}: {result.status} - {result.detail}") for kind, result in ran
        ]
    if is_working_day(day, config) and local.time() < config.daily_digest_time:
        outcomes.append(_waiting("digest", config.daily_digest_time, config))
    weekly_today = WEEKDAY_NAMES[local.weekday()] == config.weekly_digest_day and day not in config.non_working_dates
    if weekly_today and local.time() < config.weekly_digest_time:
        outcomes.append(_waiting("weekly", config.weekly_digest_time, config))
    return outcomes


def _nudging(config, live_config, publisher, db_path, local: datetime) -> list[StepOutcome]:
    if not is_working_day(local.date(), config):
        return []
    if local.time() < config.update_window_end:
        return [_waiting("nudge", config.update_window_end, config, "the update window is still open")]
    try:
        current = live_config() if live_config else config
    except Exception as error:  # noqa: BLE001 - as the runner does: neither job runs on a config it cannot read
        why = f"could not load the live config ({type(error).__name__}: {error})"
        return [StepOutcome("nudge", False, why), StepOutcome("escalation", False, "skipped, " + why)]
    day = local.date()
    return [
        _attempt(name, lambda job=job: job(config.channel_id, current, publisher, day=day, db_path=db_path), _by_status)
        for name, job in (("nudge", run_nudge_job), ("escalation", run_escalation_job))
    ]


def _waiting(step: str, at, config: ChannelConfig, why: str = "not due yet") -> StepOutcome:
    return StepOutcome(step, True, f"{why}, due at {at:%H:%M} {config.timezone}", due=False)


def _attempt(step: str, action: Callable[[], object], describe: Callable[[object], str]) -> StepOutcome:
    try:
        return StepOutcome(step, True, describe(action()))
    except Exception as error:  # noqa: BLE001 - a step that fails is reported, and the cycle goes on
        return StepOutcome(step, False, f"{type(error).__name__}: {error}")


def _by_status(results: object) -> str:
    """'sent 1, already_sent 2' for a list of nudge or escalation results."""
    counts = Counter(result.status for result in results)  # type: ignore[attr-defined]
    return ", ".join(f"{status} {count}" for status, count in sorted(counts.items())) or "nobody to chase"
