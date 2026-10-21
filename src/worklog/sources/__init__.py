"""Where work records come from. Each source turns its own records into worklog.models.WorkEntry and nothing else."""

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
from worklog.sources.mock import MockWorkRecordSource

__all__ = [
    "CompositeSource",
    "ExcelTimesheetSource",
    "MockWorkRecordSource",
    "SourceError",
    "SourceResult",
    "TemplateError",
    "TimesheetFile",
    "TimesheetTemplate",
    "WorkRecordSource",
    "load_template",
    "parse_template",
    "read_source",
]
