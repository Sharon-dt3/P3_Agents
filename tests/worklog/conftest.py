from __future__ import annotations

import pytest

from worklog.config import ProjectConfig, parse_project_config
from worklog.testing import project_data


@pytest.fixture
def config() -> ProjectConfig:
    return parse_project_config(project_data())
