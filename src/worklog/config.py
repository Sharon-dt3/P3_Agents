"""Per-project configuration: who is on the project, what a full day is, when reports run, where they are posted.

A project's identities are the part nobody can guess: the same person is a Jira account id, an Azure DevOps name and a name
in an employee timesheet. They are listed by hand here, and a loading error names exactly what is wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, available_timezones

import yaml
from spine.config.calendar import WEEKDAY_NAMES

from worklog.sources.azure_devops import AzureDevOpsSettings
from worklog.sources.jira import JiraSettings
from worklog.timesheet_settings import (
    DEFAULT_NAME_PATTERN,
    GraphPerson,
    GraphSettings,
    TimesheetSettings,
)

DEFAULT_EXPECTED_MINUTES = 480
KNOWN_SOURCES = ("jira", "azure_devops", "excel", "mock")
WORK_RECORDS, JIRA_ACTIVITY, TIMESHEET_ACTIVITY = "work_records", "jira_activity", "timesheet_activity"
AZURE_DEVOPS_ACTIVITY = "azure_devops_activity"
REPORTS = (WORK_RECORDS, JIRA_ACTIVITY, TIMESHEET_ACTIVITY, AZURE_DEVOPS_ACTIVITY)
WHOLE_ORGANISATION_REPORTS = (JIRA_ACTIVITY, TIMESHEET_ACTIVITY, AZURE_DEVOPS_ACTIVITY)  # reports that read many people at once, so the file needs no people list


class ConfigError(ValueError):
    """The project file cannot be used, and the message says which part and why."""


def normalise_identity(value: str) -> str:
    return " ".join(value.split()).casefold()


@dataclass(frozen=True)
class PersonConfig:
    person_id: str
    display_name: str
    identities: tuple[tuple[str, str], ...]  # (source, identity as that source writes it)
    expected_minutes_per_day: int | None = None  # None means the project's own
    leave_dates: frozenset[date] = frozenset()  # days off: leave, or a public holiday in the person's own country
    timezone: str | None = None  # where the person works, when that differs from the project's; None means the project's own


@dataclass(frozen=True)
class ProjectConfig:
    project_id: str
    display_name: str
    timezone: str
    working_days: tuple[str, ...]
    non_working_dates: frozenset[date]
    expected_minutes_per_day: int
    full_day_tolerance_minutes: int
    people: tuple[PersonConfig, ...]
    sources: tuple[str, ...]
    target_channel_id: str
    daily_report_time: str  # local HH:MM
    weekly_report_day: str
    weekly_report_time: str
    auto_approve_after_first: bool
    approvers: tuple[str, ...] = ()  # who may approve or reject this project's reports; empty means anyone who names themselves
    jira: JiraSettings | None = None  # how to read Jira, when "jira" is one of the sources
    azure_devops: AzureDevOpsSettings | None = None
    excel_files: tuple[tuple[str, str], ...] = ()  # (workbook path, template path) pairs
    mock_entries: str | None = None  # a JSON file of records, for trying the agent with no real system
    require_task: bool = False  # the project expects every Excel row to name its ticket (the PBI column); the report says which rows do not
    require_approval: bool = True  # false: every report is approved automatically and posted as soon as it is made (never for a report that is incomplete or more than 6 hours late)
    timesheets: TimesheetSettings | None = None  # where a timesheet activity report finds the timesheets
    report: str = WORK_RECORDS  # work_records: who recorded time, against the day. jira_activity / azure_devops_activity: what happened in Jira / Azure DevOps (who changed what, progress, time logged)
    report_for: str = "same_day"  # same_day: the report at 17:30 is about today. previous_day: it runs after every timezone's day has ended and is about yesterday
    alert_channel_id: str | None = None  # where problems with the agent itself (a run that failed or never happened, a report nobody approved) are posted
    alert_after_minutes: int = 120  # a run that has not happened this long after its time is reported as missed
    approval_overdue_hours: int = 24  # a report waiting for a decision (or approved and not sent) this long is reported
    agent_name: str | None = None  # the name DEB gives the agent that runs this file; set only for an agent DEB made, and then every report says who made it
    channel_name: str | None = None  # what people call target_channel_id, written beside it by DEB; said on the report so a reader knows where it was posted
    team_id: str | None = None  # the Teams team of target_channel_id, written by DEB from the channel's link; none means the posting flow's own team

    @property
    def day_offset(self) -> int:
        """How many days after the day a report covers it is made: 0 for same_day, 1 for previous_day."""
        return 1 if self.report_for == "previous_day" else 0

    def timezone_for(self, person: PersonConfig) -> str:
        return person.timezone or self.timezone

    def expected_for(self, person: PersonConfig) -> int:
        return person.expected_minutes_per_day if person.expected_minutes_per_day is not None else self.expected_minutes_per_day


def _require(data: dict, key: str, where: str):
    if key not in data or data[key] in (None, ""):
        raise ConfigError(f"{where}: '{key}' is required")
    return data[key]


def _minutes(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: must be a number of hours, got {value!r}")
    minutes = round(float(value) * 60)
    if minutes <= 0 or minutes > 24 * 60:
        raise ConfigError(f"{where}: {value} hours is not a possible day")
    return minutes


def _dates(values, where: str) -> frozenset[date]:
    out = set()
    for value in values or []:
        if isinstance(value, date):
            out.add(value)
            continue
        try:
            out.add(date.fromisoformat(str(value)))
        except ValueError:
            raise ConfigError(f"{where}: {value!r} is not a date like 2026-10-12") from None
    return frozenset(out)


def _hhmm(value, where: str) -> str:
    text = str(value)
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not (0 <= int(parts[0]) < 24 and 0 <= int(parts[1]) < 60):
        raise ConfigError(f"{where}: {value!r} is not a time like 17:30")
    return f"{int(parts[0]):02d}:{int(parts[1]):02d}"


@lru_cache(maxsize=1)
def _known_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def _check_timezone(name: str, where: str) -> None:
    """The name must be exactly one the timezone database lists, such as Asia/Colombo. A region alone ("Asia"), a city alone ("Colombo") or a
    different capitalisation is refused, because some machines accept them and some do not, and a settings file must work on both."""
    zones = _known_timezones()
    if name in zones:
        return
    lowered = name.lower()
    close = sorted(z for z in zones if z.lower() == lowered or z.lower().rsplit("/", 1)[-1] == lowered)[:3]
    hint = f"; did you mean {' or '.join(close)}?" if close else ""
    raise ConfigError(f"{where}: timezone {name!r} is not a timezone name like Asia/Colombo (a region and a city, spelled exactly){hint}")


REPORT_FOR = ("same_day", "previous_day")
_WINTER = date(2026, 1, 14)
_SUMMER = date(2026, 7, 14)


def _utc_offsets(name: str) -> tuple[timedelta | None, timedelta | None]:
    zone = ZoneInfo(name)
    return tuple(datetime.combine(day, time(12), tzinfo=zone).utcoffset() for day in (_WINTER, _SUMMER))  # type: ignore[return-value]


def _check_timezones_fit(where: str, project_tz: str, people: list[PersonConfig], report_for: str, report_time: str) -> None:
    """A report can only judge a day that has ended for the person it judges.

    same_day: the report is made on the day itself, so everyone must be on the project's clock (the same offset in winter and in summer).
    previous_day: the report is made the next day at report_time in the project's timezone, so that moment must be at or after midnight, in each
    person's own timezone, ending the day being judged. The error says what time would work."""
    project_zone = ZoneInfo(project_tz)
    project_offsets = _utc_offsets(project_tz)
    hour, minute = (int(part) for part in report_time.split(":"))
    for person in people:
        if not person.timezone or person.timezone == project_tz:
            continue
        if report_for == "same_day":
            if _utc_offsets(person.timezone) != project_offsets:
                raise ConfigError(
                    f"{where} person {person.person_id}: works in {person.timezone}, which is not on the project's clock ({project_tz}), so a same-day report would "
                    "judge their day before it has happened. Set schedule.report_for: previous_day."
                )
            continue
        needed: time | None = None
        for sample in (_WINTER, _SUMMER):
            report_moment = datetime.combine(sample + timedelta(days=1), time(hour, minute), tzinfo=project_zone)
            day_end = datetime.combine(sample + timedelta(days=1), time(0, 0), tzinfo=ZoneInfo(person.timezone))
            if report_moment < day_end:
                at = day_end.astimezone(project_zone).time()
                needed = at if needed is None or at > needed else needed
        if needed is not None:
            raise ConfigError(
                f"{where} person {person.person_id}: their day in {person.timezone} ends at {needed.strftime('%H:%M')} {project_tz} the next day, which is after "
                f"the report time {report_time}. Set schedule.daily_report_time to {needed.strftime('%H:%M')} or later."
            )


def _text_or_none(value) -> str | None:
    """A setting that is only a name: blank or missing means it is not set."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _parse_require_approval(publish: dict, where: str) -> bool:
    value = publish.get("require_approval", True)
    if not isinstance(value, bool):
        raise ConfigError(f"{where} publish: 'require_approval' must be true or false, got {value!r}")
    return value


def _parse_approvers(raw, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(a, str) and a.strip() for a in raw):
        raise ConfigError(f"{where} publish: 'approvers' must be a list of names or emails")
    return tuple(a.strip() for a in raw)


def _mapping(raw, where: str) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping of settings")
    return raw


def _string(raw: dict, key: str, where: str, default: str | None = None) -> str | None:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (str, int)) or str(value).strip() == "":
        raise ConfigError(f"{where}: '{key}' must be text")
    return str(value).strip()


def _whole(raw: dict, key: str, where: str, low: int, high: int | None = None) -> int | None:
    if key not in raw:
        return None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        limit = f"{low} or more" if high is None else f"between {low} and {high}"
        raise ConfigError(f"{where}: '{key}' must be a whole number {limit}")
    return value


def _choice(raw: dict, key: str, where: str, choices: tuple[str, ...]) -> str | None:
    value = _string(raw, key, where)
    if value is not None and value not in choices:
        raise ConfigError(f"{where}: '{key}' must be one of {', '.join(choices)}, got {value!r}")
    return value


def _web_address(raw: dict, key: str, where: str) -> str:
    value = str(_require(raw, key, where)).strip()
    if not value.startswith(("http://", "https://")):
        raise ConfigError(f"{where}: '{key}' must be a web address starting with https://, got {value!r}")
    return value.rstrip("/")


def _parse_alerts(raw, where: str) -> tuple[str | None, int, int]:
    """The optional `alerts` section: (channel, minutes before a missed run is reported, hours before a stuck report is reported)."""
    if raw is None:
        return None, 120, 24
    section = _mapping(raw, f"{where} alerts")
    unknown = sorted(set(section) - {"channel", "missed_after_minutes", "approval_overdue_hours"})
    if unknown:
        raise ConfigError(f"{where} alerts: unknown setting {', '.join(map(repr, unknown))}; the settings are channel, missed_after_minutes and approval_overdue_hours")
    channel = _string(section, "channel", f"{where} alerts")
    minutes = _whole(section, "missed_after_minutes", f"{where} alerts", 15, 1440)
    hours = _whole(section, "approval_overdue_hours", f"{where} alerts", 1, 720)
    return channel, minutes if minutes is not None else 120, hours if hours is not None else 24


def _parse_timesheets(raw, where: str, has_jira: bool) -> TimesheetSettings | None:
    """The `timesheets` section of a timesheet activity report."""
    import re

    where = f"{where} timesheets"
    section = _mapping(raw, where) if raw is not None else {}
    unknown = sorted(set(section) - {"template", "name_pattern", "folder", "graph", "jira_lookup"})
    if unknown:
        raise ConfigError(f"{where}: unknown setting {', '.join(map(repr, unknown))}; the settings are template, name_pattern, folder, graph and jira_lookup")
    template = _string(section, "template", where)
    if template is None:
        raise ConfigError(f"{where}: 'template' is required: the layout file in config/timesheets/ that says how to read a timesheet")
    pattern = _string(section, "name_pattern", where, DEFAULT_NAME_PATTERN)
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"{where}: 'name_pattern' is not a valid pattern: {exc}") from None
    folder = _string(section, "folder", where)
    graph_raw = section.get("graph")
    if (folder is None) == (graph_raw is None):
        raise ConfigError(f"{where}: give exactly one of 'folder' (timesheets in a folder on this machine) or 'graph' (each person's OneDrive)")
    lookup = section.get("jira_lookup")
    if lookup is not None and not isinstance(lookup, bool):
        raise ConfigError(f"{where}: 'jira_lookup' must be true or false, got {lookup!r}")
    if lookup is True and not has_jira:
        raise ConfigError(f"{where}: 'jira_lookup: true' needs a 'jira' section with the base_url, to look the PBIs up in")
    graph = _parse_graph(graph_raw, where) if graph_raw is not None else None
    return TimesheetSettings(template=template, name_pattern=pattern, local_folder=folder, graph=graph, jira_lookup=True if lookup is None else lookup)


def _parse_graph(raw, where: str) -> GraphSettings:
    where = f"{where} graph"
    section = _mapping(raw, where)
    unknown = sorted(set(section) - {"people", "folder", "search_text", "tenant_id_secret", "client_id_secret", "client_secret_secret"})
    if unknown:
        raise ConfigError(f"{where}: unknown setting {', '.join(map(repr, unknown))}")
    raw_people = section.get("people")
    if not isinstance(raw_people, list) or not raw_people:
        raise ConfigError(f"{where}: 'people' must list the sign-in names (emails) whose OneDrive holds a timesheet")
    people: list[GraphPerson] = []
    for item in raw_people:
        email, name = (item, None) if isinstance(item, str) else (str(_require(item, "email", where)), item.get("name")) if isinstance(item, dict) else (None, None)
        if not email or "@" not in email or email != email.strip():
            raise ConfigError(f"{where}: {item!r} is not a sign-in name like ann@yourcompany.com")
        if any(p.email.casefold() == email.casefold() for p in people):
            raise ConfigError(f"{where}: {email} is listed twice")
        people.append(GraphPerson(email.strip(), str(name).strip() if name else None))
    options = {}
    for key in ("folder", "search_text", "tenant_id_secret", "client_id_secret", "client_secret_secret"):
        value = _string(section, key, where)
        if value is not None:
            options[key] = value
    return GraphSettings(people=tuple(people), **options)


def _parse_jira(raw, where: str, timezone: str, *, keys_optional: bool = False) -> JiraSettings | None:
    if raw is None:
        return None
    where = f"{where} jira"
    raw = _mapping(raw, where)
    keys = raw.get("project_keys")
    if keys_optional and keys is None:
        keys = []  # a Jira activity report with no keys covers every project the account can see
    elif not isinstance(keys, list) or (not keys and not keys_optional) or not all(isinstance(k, str) and k.strip() for k in keys):
        raise ConfigError(f"{where}: 'project_keys' must list at least one project key, like [PROJ]")
    options: dict = {}
    for key in ("email_secret", "token_secret", "api_version"):
        value = _string(raw, key, where)
        if value is not None:
            options[key] = value
    for key, choices in (("auth_mode", ("basic", "bearer")), ("since_unit", ("ms", "s"))):
        value = _choice(raw, key, where, choices)
        if value is not None:
            options[key] = value
    for key, low, high in (("lookback_days", 0, 90), ("batch_size", 1, 1000)):
        value = _whole(raw, key, where, low, high)
        if value is not None:
            options[key] = value
    return JiraSettings(base_url=_web_address(raw, "base_url", where), project_keys=tuple(k.strip() for k in keys), timezone=timezone, **options)


def _parse_azure_devops(raw, where: str, timezone: str, *, project_optional: bool = False) -> AzureDevOpsSettings | None:
    if raw is None:
        return None
    where = f"{where} azure_devops"
    raw = _mapping(raw, where)
    options: dict = {}
    for key in ("area_path", "token_secret", "api_version"):
        value = _string(raw, key, where)
        if value is not None:
            options[key] = value
    auth = _choice(raw, "auth_mode", where, ("pat", "bearer"))
    if auth is not None:
        options["auth_mode"] = auth
    items = _whole(raw, "max_work_items", where, 1)
    if items is not None:
        options["max_work_items"] = items
    if "max_hours_per_edit" in raw:
        hours = raw["max_hours_per_edit"]
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
            raise ConfigError(f"{where}: 'max_hours_per_edit' must be a number of hours above 0")
        options["max_hours_per_edit"] = float(hours)
    projects = raw.get("projects")
    if projects is not None:
        if not project_optional or not isinstance(projects, list) or not projects or not all(isinstance(p, str) and p.strip() for p in projects):
            raise ConfigError(f"{where}: 'projects' (an Azure DevOps activity report only) must list at least one project name, like [Proj A, Proj B]")
        options["projects"] = tuple(p.strip() for p in projects)
    if project_optional and "project" not in raw:
        project = ""  # an activity report with neither project nor projects covers every project the token can see
    else:
        project = str(_require(raw, "project", where)).strip()
    return AzureDevOpsSettings(organization_url=_web_address(raw, "organization_url", where), project=project, timezone=timezone, **options)


def _parse_require_task(raw, where: str) -> bool:
    if raw is None or "require_task" not in _mapping(raw, f"{where} excel"):
        return False
    value = raw["require_task"]
    if not isinstance(value, bool):
        raise ConfigError(f"{where} excel: 'require_task' must be true or false, got {value!r}")
    return value


def _parse_excel(raw, where: str) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    where = f"{where} excel"
    files = _mapping(raw, where).get("files")
    if not isinstance(files, list) or not files:
        raise ConfigError(f"{where}: 'files' must list at least one workbook with its template")
    out = []
    for index, entry in enumerate(files, start=1):
        entry = _mapping(entry, f"{where} file {index}")
        out.append((str(_require(entry, "path", f"{where} file {index}")), str(_require(entry, "template", f"{where} file {index}"))))
    return tuple(out)


def _parse_mock(raw, where: str) -> str | None:
    if raw is None:
        return None
    where = f"{where} mock"
    return str(_require(_mapping(raw, where), "entries", where))


def parse_project_config(data: dict) -> ProjectConfig:
    if not isinstance(data, dict):
        raise ConfigError("the project file must be a mapping of settings")
    project_id = str(_require(data, "project_id", "project"))
    where = f"project {project_id}"

    working_days = tuple(data.get("working_days") or ("Mon", "Tue", "Wed", "Thu", "Fri"))
    unknown_days = [d for d in working_days if d not in WEEKDAY_NAMES]
    if unknown_days:
        raise ConfigError(f"{where}: working_days has {unknown_days}, expected names like Mon, Tue")

    report = str(data.get("report", WORK_RECORDS))
    if report not in REPORTS:
        raise ConfigError(f"{where}: 'report' must be one of {', '.join(REPORTS)}, got {report!r}")
    implied = {JIRA_ACTIVITY: ("jira",), TIMESHEET_ACTIVITY: ("excel",), AZURE_DEVOPS_ACTIVITY: ("azure_devops",)}.get(report, ())
    sources = tuple(data.get("sources") or implied)
    if not sources:
        raise ConfigError(f"{where}: 'sources' must list at least one of {', '.join(KNOWN_SOURCES)}")
    if report in (JIRA_ACTIVITY, TIMESHEET_ACTIVITY, AZURE_DEVOPS_ACTIVITY) and sources != implied:
        only = {JIRA_ACTIVITY: "Jira", TIMESHEET_ACTIVITY: "Excel timesheets", AZURE_DEVOPS_ACTIVITY: "Azure DevOps"}[report]
        raise ConfigError(f"{where}: a {report} report reads {only} only, so 'sources' must be {list(implied)} (or left out)")
    bad_sources = [s for s in sources if s not in KNOWN_SOURCES]
    if bad_sources:
        raise ConfigError(f"{where}: unknown source {bad_sources}; known sources are {', '.join(KNOWN_SOURCES)}")

    expected = _minutes(data.get("expected_hours_per_day", DEFAULT_EXPECTED_MINUTES / 60), f"{where} expected_hours_per_day")
    tolerance = data.get("full_day_tolerance_minutes", 0)
    if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
        raise ConfigError(f"{where}: full_day_tolerance_minutes must be a whole number of minutes, 0 or more")

    people: list[PersonConfig] = []
    owners: dict[tuple[str, str], str] = {}
    seen_ids: set[str] = set()
    raw_people = data.get("people") or []
    if not raw_people and report not in WHOLE_ORGANISATION_REPORTS:
        raise ConfigError(f"{where}: 'people' must list everyone the report is about")
    for raw in raw_people:
        person_id = str(_require(raw, "person_id", f"{where} person"))
        pwhere = f"{where} person {person_id}"
        if person_id in seen_ids:
            raise ConfigError(f"{pwhere}: listed twice")
        seen_ids.add(person_id)
        identities: list[tuple[str, str]] = []
        for source, names in (raw.get("identities") or {}).items():
            if source not in KNOWN_SOURCES:
                raise ConfigError(f"{pwhere}: identities for unknown source '{source}'")
            for name in names if isinstance(names, list) else [names]:
                key = (source, normalise_identity(str(name)))
                if key in owners and owners[key] != person_id:
                    raise ConfigError(f"{pwhere}: {source} identity {name!r} already belongs to {owners[key]}")
                owners[key] = person_id
                identities.append((source, str(name)))
        if not identities:
            raise ConfigError(f"{pwhere}: needs at least one identity, or nothing they record can be matched to them")
        own_expected = raw.get("expected_hours_per_day")
        person_tz = raw.get("timezone")
        if person_tz is not None:
            person_tz = str(person_tz)
            _check_timezone(person_tz, f"{pwhere}")
        people.append(
            PersonConfig(
                person_id=person_id,
                display_name=str(raw.get("display_name") or person_id),
                identities=tuple(identities),
                expected_minutes_per_day=_minutes(own_expected, f"{pwhere} expected_hours_per_day") if own_expected is not None else None,
                leave_dates=_dates(raw.get("leave_dates"), f"{pwhere} leave_dates"),
                timezone=person_tz,
            )
        )

    publish = data.get("publish") or {}
    schedule = data.get("schedule") or {}
    weekly_day = str(schedule.get("weekly_report_day", "Fri"))
    if weekly_day not in WEEKDAY_NAMES:
        raise ConfigError(f"{where}: weekly_report_day {weekly_day!r} is not one of {', '.join(WEEKDAY_NAMES)}")

    timezone = str(_require(data, "timezone", where))
    _check_timezone(timezone, where)
    report_for = str(schedule.get("report_for", "same_day"))
    if report_for not in REPORT_FOR:
        raise ConfigError(f"{where}: schedule.report_for must be one of {', '.join(REPORT_FOR)}, got {report_for!r}")
    daily_time = _hhmm(schedule.get("daily_report_time", "17:30"), f"{where} daily_report_time")
    _check_timezones_fit(where, timezone, people, report_for, daily_time)
    alert_channel, alert_minutes, approval_hours = _parse_alerts(data.get("alerts"), where)

    return ProjectConfig(
        project_id=project_id,
        display_name=str(data.get("display_name") or project_id),
        timezone=timezone,
        working_days=working_days,
        non_working_dates=_dates(data.get("non_working_dates"), f"{where} non_working_dates"),
        expected_minutes_per_day=expected,
        full_day_tolerance_minutes=tolerance,
        people=tuple(people),
        sources=sources,
        target_channel_id=str(_require(publish, "target_channel_id", f"{where} publish")),
        daily_report_time=daily_time,
        weekly_report_day=weekly_day,
        weekly_report_time=_hhmm(schedule.get("weekly_report_time", "17:45"), f"{where} weekly_report_time"),
        auto_approve_after_first=bool(publish.get("auto_approve_after_first", False)),
        approvers=_parse_approvers(publish.get("approvers"), where),
        require_approval=_parse_require_approval(publish, where),
        jira=_parse_jira(data.get("jira"), where, timezone, keys_optional=report in WHOLE_ORGANISATION_REPORTS),
        timesheets=_parse_timesheets(data.get("timesheets"), where, data.get("jira") is not None) if report == TIMESHEET_ACTIVITY else None,
        azure_devops=_parse_azure_devops(data.get("azure_devops"), where, timezone, project_optional=report == AZURE_DEVOPS_ACTIVITY),
        excel_files=_parse_excel(data.get("excel"), where),
        mock_entries=_parse_mock(data.get("mock"), where),
        require_task=_parse_require_task(data.get("excel"), where),
        report=report,
        report_for=report_for,
        alert_channel_id=alert_channel,
        alert_after_minutes=alert_minutes,
        approval_overdue_hours=approval_hours,
        agent_name=_text_or_none(data.get("agent_name")),
        channel_name=_text_or_none(publish.get("channel_name")),
        team_id=_text_or_none(publish.get("team_id")),
    )


def load_project_config(path: str | Path) -> ProjectConfig:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    return parse_project_config(data)
