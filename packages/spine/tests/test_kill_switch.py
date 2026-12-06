"""
DEB's kill switch (PL-04, ADR-020), as an agent sees it: one file, named by DEB_KILL_SWITCH_FILE, that
exists while the switch is pressed. Stand-in files in a temporary folder; the real flag is never read.
(What guarded_send does with it is tested in tests/unit/test_kill_switch.py.)
"""
from __future__ import annotations

from pathlib import Path

import pytest
from spine.approval.kill_switch import KILL_SWITCH_VARIABLE, kill_switch_pressed


@pytest.fixture(autouse=True)
def _not_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KILL_SWITCH_VARIABLE, raising=False)


@pytest.fixture
def flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "kill_switch.json"
    monkeypatch.setenv(KILL_SWITCH_VARIABLE, str(path))
    return path


def test_the_setting_is_the_one_deb_passes():
    assert KILL_SWITCH_VARIABLE == "DEB_KILL_SWITCH_FILE"


def test_with_no_setting_it_is_not_pressed():
    assert kill_switch_pressed() is False


def test_an_empty_setting_is_no_setting(monkeypatch):
    monkeypatch.setenv(KILL_SWITCH_VARIABLE, "")
    assert kill_switch_pressed() is False


def test_with_no_file_it_is_not_pressed(flag):
    assert kill_switch_pressed() is False


@pytest.mark.parametrize("content", ['{"by": "someone"}', "", "garbled", "[]"])
def test_a_file_there_is_pressed_whatever_is_in_it(flag, content):
    flag.write_text(content, encoding="utf-8")
    assert kill_switch_pressed() is True


def test_a_file_that_cannot_be_looked_at_is_pressed(flag, monkeypatch):
    """Fail closed: not being able to tell is never read as not pressed."""
    def refuse(path):
        raise PermissionError("no")

    monkeypatch.setattr("spine.approval.kill_switch.os.stat", refuse)
    assert kill_switch_pressed() is True


def test_it_is_looked_at_again_every_time(flag):
    assert kill_switch_pressed() is False
    flag.write_text("{}", encoding="utf-8")
    assert kill_switch_pressed() is True
    flag.unlink()
    assert kill_switch_pressed() is False
