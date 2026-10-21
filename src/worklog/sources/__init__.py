"""Where work records come from. Each source turns its own records into worklog.models.WorkEntry and nothing else."""

from worklog.sources.azure_devops import (
    AzureDevOpsSettings,
    AzureDevOpsSource,
    build_azure_devops_source,
)
from worklog.sources.base import (
    CompositeSource,
    SourceError,
    SourceResult,
    WorkRecordSource,
    read_source,
)
from worklog.sources.excel import (
    ExcelTimesheetSource,
    TemplateError,
    TimesheetFile,
    TimesheetTemplate,
    load_template,
    parse_template,
)
from worklog.sources.jira import JiraSettings, JiraSource, build_jira_source
from worklog.sources.mock import MockWorkRecordSource

__all__ = [
    "AzureDevOpsSettings",
    "AzureDevOpsSource",
    "CompositeSource",
    "ExcelTimesheetSource",
    "JiraSettings",
    "JiraSource",
    "MockWorkRecordSource",
    "SourceError",
    "SourceResult",
    "TemplateError",
    "TimesheetFile",
    "TimesheetTemplate",
    "WorkRecordSource",
    "build_azure_devops_source",
    "build_jira_source",
    "load_template",
    "parse_template",
    "read_source",
]
