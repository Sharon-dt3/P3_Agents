"""Where work records come from. Each source turns its own records into worklog.models.WorkEntry and nothing else."""

from worklog.sources.base import CompositeSource, SourceError, WorkRecordSource
from worklog.sources.mock import MockWorkRecordSource

__all__ = ["CompositeSource", "MockWorkRecordSource", "SourceError", "WorkRecordSource"]
