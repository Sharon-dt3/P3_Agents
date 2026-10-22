"""From settings files to running parts: load every project, and build each project's sources from what its file says.

One project that cannot start must never stop the others. A file that does not parse, a source section that is missing, a secret that is
not set, or a template that cannot be read: each is reported against that project, by name, and the rest carry on.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from worklog.azure_devops_activity import AzureDevOpsActivityReader
from worklog.config import (
    AZURE_DEVOPS_ACTIVITY,
    JIRA_ACTIVITY,
    TIMESHEET_ACTIVITY,
    ConfigError,
    ProjectConfig,
    load_project_config,
)
from worklog.graph import GraphAuth, GraphClient
from worklog.http import HttpClient
from worklog.jira_activity import JiraActivityReader
from worklog.secrets import MissingSecretError, SecretProvider
from worklog.sources import (
    CompositeSource,
    MockWorkRecordSource,
    TemplateError,
    TimesheetFile,
    WorkRecordSource,
    build_azure_devops_source,
    build_jira_source,
    load_template,
)
from worklog.sources.azure_devops import AzureDevOpsSettings
from worklog.sources.excel import ExcelTimesheetSource
from worklog.sources.jira import JiraSettings
from worklog.timesheet_activity import (
    GraphLibrary,
    JiraIssueLookup,
    LocalLibrary,
    TimesheetReader,
)


@dataclass(frozen=True)
class LoadedProjects:
    projects: list[ProjectConfig]
    errors: list[str]  # one line per file that could not be used, naming the file and why


def load_projects(directory: str | Path) -> LoadedProjects:
    """Every *.yaml project file in a folder. A bad file is an error line, never an exception that stops the rest."""
    folder = Path(directory)
    if not folder.is_dir():
        return LoadedProjects([], [f"{folder}: no such folder of project files"])
    projects: list[ProjectConfig] = []
    errors: list[str] = []
    seen: dict[str, Path] = {}
    for path in sorted(folder.glob("*.yaml")):
        try:
            config = load_project_config(path)
        except ConfigError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        if config.project_id in seen:
            errors.append(f"{path.name}: project_id {config.project_id!r} is already used by {seen[config.project_id].name}")
            continue
        seen[config.project_id] = path
        projects.append(config)
    return LoadedProjects(projects, errors)


def _resolve(base_dir: Path, text: str) -> Path:
    path = Path(text)
    return path if path.is_absolute() else base_dir / path


def build_sources(
    config: ProjectConfig,
    secrets: SecretProvider,
    *,
    base_dir: str | Path,
    transport: httpx.BaseTransport | None = None,
    **client_options: Any,
) -> WorkRecordSource:
    """The project's sources, joined so that one failing read fails the whole read.

    Raises ConfigError, MissingSecretError or TemplateError, each saying exactly what the project's file or environment lacks."""
    if config.report == JIRA_ACTIVITY:
        if config.jira is None:
            raise ConfigError(f"project {config.project_id}: a jira_activity report needs a 'jira' section with the base_url")
        return build_activity_reader(config.jira, secrets, transport=transport, **client_options)
    if config.report == AZURE_DEVOPS_ACTIVITY:
        if config.azure_devops is None:
            raise ConfigError(f"project {config.project_id}: an azure_devops_activity report needs an 'azure_devops' section with the organization_url")
        return build_azure_devops_activity_reader(config.azure_devops, secrets, transport=transport, **client_options)
    if config.report == TIMESHEET_ACTIVITY:
        return build_timesheet_reader(config, secrets, base_dir=base_dir, transport=transport, **client_options)
    base = Path(base_dir)
    parts: list[WorkRecordSource] = []
    for name in config.sources:
        if name == "jira":
            if config.jira is None:
                raise ConfigError(f"project {config.project_id}: 'jira' is a source but the file has no 'jira' section")
            parts.append(build_jira_source(config.jira, secrets, transport=transport, **client_options))
        elif name == "azure_devops":
            if config.azure_devops is None:
                raise ConfigError(f"project {config.project_id}: 'azure_devops' is a source but the file has no 'azure_devops' section")
            parts.append(build_azure_devops_source(config.azure_devops, secrets, transport=transport, **client_options))
        elif name == "excel":
            if not config.excel_files:
                raise ConfigError(f"project {config.project_id}: 'excel' is a source but the file has no 'excel' section with files")
            files = []
            for workbook, template in config.excel_files:
                files.append(TimesheetFile(_resolve(base, workbook), load_template(_resolve(base, template))))
            parts.append(ExcelTimesheetSource(files))
        elif name == "mock":
            if config.mock_entries is None:
                raise ConfigError(f"project {config.project_id}: 'mock' is a source but the file has no 'mock' section with entries")
            parts.append(MockWorkRecordSource(_resolve(base, config.mock_entries)))
    if not parts:
        raise ConfigError(f"project {config.project_id}: no sources to read")
    return parts[0] if len(parts) == 1 else CompositeSource(parts)


def _jira_client(settings: JiraSettings, secrets: SecretProvider, transport: httpx.BaseTransport | None, client_options: dict[str, Any]) -> HttpClient:
    if settings.auth_mode == "basic":
        return HttpClient(settings.base_url, auth=(secrets.get(settings.email_secret), secrets.get(settings.token_secret)), transport=transport, **client_options)
    if settings.auth_mode == "bearer":
        return HttpClient(settings.base_url, headers={"Authorization": f"Bearer {secrets.get(settings.token_secret)}"}, transport=transport, **client_options)
    raise ValueError(f"auth_mode must be basic or bearer, got {settings.auth_mode!r}")


def build_activity_reader(settings: JiraSettings, secrets: SecretProvider, *, transport: httpx.BaseTransport | None = None, **client_options: Any) -> JiraActivityReader:
    """The reader for a Jira activity report. The same sign-in as the Jira worklog source; it only reads."""
    return JiraActivityReader(_jira_client(settings, secrets, transport, client_options), settings)


def build_azure_devops_activity_reader(
    settings: AzureDevOpsSettings, secrets: SecretProvider, *, transport: httpx.BaseTransport | None = None, **client_options: Any
) -> AzureDevOpsActivityReader:
    """The reader for an Azure DevOps activity report. The same sign-in as the Azure DevOps time source; it only reads."""
    token = secrets.get(settings.token_secret)
    if settings.auth_mode == "pat":
        client = HttpClient(settings.organization_url, auth=("", token), transport=transport, **client_options)
    elif settings.auth_mode == "bearer":
        client = HttpClient(settings.organization_url, headers={"Authorization": f"Bearer {token}"}, transport=transport, **client_options)
    else:
        raise ValueError(f"auth_mode must be pat or bearer, got {settings.auth_mode!r}")
    return AzureDevOpsActivityReader(client, settings)


def _app_secret(secrets: SecretProvider, name: str, fallback: str | None = None) -> str:
    try:
        return secrets.get(name)
    except MissingSecretError:
        if fallback is None:
            raise
        return secrets.get(fallback)


def build_timesheet_reader(
    config: ProjectConfig,
    secrets: SecretProvider,
    *,
    base_dir: str | Path,
    transport: httpx.BaseTransport | None = None,
    **client_options: Any,
) -> TimesheetReader:
    """The reader for a timesheet activity report: each person's OneDrive through Microsoft Graph when the file has a graph section (the app's own sign-in, never a
    person's), otherwise a folder on this machine. The Jira sign-in is used only to say what each PBI is."""
    settings = config.timesheets
    if settings is None:
        raise ConfigError(f"project {config.project_id}: a timesheet_activity report needs a 'timesheets' section")
    base = Path(base_dir)
    template = load_template(_resolve(base, settings.template))
    if settings.graph is not None:
        graph = settings.graph
        auth = GraphAuth(
            _app_secret(secrets, graph.tenant_id_secret, "AZURE_TENANT_ID"),
            secrets.get(graph.client_id_secret),
            secrets.get(graph.client_secret_secret),
            transport=transport,
        )
        library = GraphLibrary(GraphClient(auth, transport=transport, **client_options), graph, settings.name_pattern)
    else:
        library = LocalLibrary(_resolve(base, settings.local_folder or ""), settings.name_pattern)
    lookup = None
    if config.jira is not None and settings.jira_lookup:
        lookup = JiraIssueLookup(_jira_client(config.jira, secrets, transport, client_options), api_version=config.jira.api_version)
    return TimesheetReader(library, template, timezone=config.timezone, issues=lookup)


def try_build_sources(config: ProjectConfig, secrets: SecretProvider, *, base_dir: str | Path, **kwargs: Any) -> tuple[WorkRecordSource | None, str | None]:
    """(source, None) when the project can start, or (None, the reason it cannot)."""
    try:
        return build_sources(config, secrets, base_dir=base_dir, **kwargs), None
    except (ConfigError, MissingSecretError, TemplateError, ValueError) as exc:
        return None, str(exc)
