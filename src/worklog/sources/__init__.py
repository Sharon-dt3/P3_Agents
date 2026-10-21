"""Where work records come from. Each source turns its own records into worklog.models.WorkEntry and nothing else."""

from worklog.sources.base import (
    CompositeSource,
    SourceError,
    SourceResult,
    WorkRecordSource,
    read_source,
)
from worklog.sources.mock import MockWorkRecordSource

__all__ = ["CompositeSource", "MockWorkRecordSource", "SourceError", "SourceResult", "WorkRecordSource", "read_source"]
