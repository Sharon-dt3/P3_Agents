"""The settings of a timesheet activity report: where the timesheets are, and how to read them. Plain data, so the project file loader and the reader can both use it."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_NAME_PATTERN = r"(?i)timesheet.*\.xlsx$"


@dataclass(frozen=True)
class GraphPerson:
    email: str  # the sign-in name whose OneDrive holds the timesheet
    name: str | None = None  # how to show them when their sheet cannot be read


@dataclass(frozen=True)
class GraphSettings:
    people: tuple[GraphPerson, ...]
    folder: str | None = None  # a folder inside each OneDrive; None searches the whole OneDrive
    search_text: str = "timesheet"
    tenant_id_secret: str = "GRAPH_APP_TENANT_ID"
    client_id_secret: str = "GRAPH_APP_CLIENT_ID"
    client_secret_secret: str = "GRAPH_APP_CLIENT_SECRET"


@dataclass(frozen=True)
class TimesheetSettings:
    template: str  # the layout file, in config/timesheets/
    name_pattern: str = DEFAULT_NAME_PATTERN  # which file names are timesheets
    local_folder: str | None = None  # a folder of .xlsx files on this machine, used when there is no graph section
    graph: GraphSettings | None = None  # read each person's OneDrive through Microsoft Graph
    jira_lookup: bool = True  # resolve PBIs that are Jira keys (needs the file's jira section)
