from __future__ import annotations

import pytest

from worklog.config import ProjectConfig, parse_project_config
from worklog.testing import project_data


@pytest.fixture
def config() -> ProjectConfig:
    return parse_project_config(project_data())


@pytest.fixture(autouse=True)
def _no_settings_from_the_live_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing some modules loads the live ``.env`` into the test run. These settings change what the code does (who is
    taken to be approving; whether DEB's kill switch is pressed), so every test starts with them cleared. A test that
    needs one sets it itself."""
    for name in ("WORKLOG_APPROVER_ID", "DEB_KILL_SWITCH_FILE"):
        monkeypatch.delenv(name, raising=False)
