"""Mending a cache that holds one good document and stray text after it. A person does it, never a runner, and
nothing about the file's text is ever shown. Every test uses a file in tmp_path."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import graph_repair_token_cache as script

from p1.adapters.graph_auth import GraphAuthError, exclusive_access, get_access_token
from p1.adapters.graph_cache_repair import CacheState, diagnose, repair

SECRET = "REFRESH-TOKEN-MARKER-4b77"
GOOD = json.dumps({"RefreshToken": {"k": {"secret": SECRET}}, "Account": {"a": {"username": "x@example.test"}}}, indent=4)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "graph_token_cache.bin"


def test_a_healthy_file_is_left_alone(path):
    path.write_text(GOOD)
    assert diagnose(path).state is CacheState.HEALTHY
    assert repair(path).state is CacheState.HEALTHY
    assert path.read_text() == GOOD


def test_a_missing_file_is_missing(path):
    assert diagnose(path).state is CacheState.MISSING


def test_a_good_document_with_stray_text_after_it_is_repairable_and_counts_the_stray_characters(path):
    path.write_text(GOOD + "}")  # the live damage: one character too many
    found = diagnose(path)
    assert (found.state, found.stray, found.size) == (CacheState.REPAIRABLE, 1, len(GOOD) + 1)


def test_repair_keeps_the_good_document_exactly_and_drops_what_follows(path):
    path.write_text(GOOD + '}\n{"junk": 1}')
    after = repair(path)
    assert after.state is CacheState.HEALTHY
    assert path.read_text() == GOOD


def test_a_repaired_cache_signs_a_runner_in_again(path):
    path.write_text(GOOD + "}")
    repair(path)

    class App:
        def __init__(self, client_id, authority, token_cache, timeout=None):
            self.cache = token_cache

        def get_accounts(self):
            return [{"home_account_id": "a"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "back"}

    assert get_access_token(tenant_id="t", client_id="c", cache_path=path, allow_interactive=False, app_factory=App) == "back"


@pytest.mark.parametrize("content", ["", "garbage", "[]", GOOD[: len(GOOD) // 2], "}" + GOOD])
def test_anything_else_cannot_be_mended_and_is_left_exactly_as_it_was(path, content):
    path.write_text(content)
    assert diagnose(path).state is CacheState.UNUSABLE
    with pytest.raises(GraphAuthError, match="cannot be mended"):
        repair(path)
    assert path.read_text() == content


def test_repair_waits_for_a_runner_that_is_refreshing_and_gives_up_if_it_never_finishes(path):
    path.write_text(GOOD + "}")
    with exclusive_access(path), pytest.raises(GraphAuthError, match="Another runner"):
        repair(path, lock_wait_seconds=0.2)
    assert path.read_text() == GOOD + "}"


def test_repair_is_atomic_so_a_reader_never_sees_it_half_done(path):
    path.write_text(GOOD + "}")
    stop, failures = threading.Event(), []

    def reader():
        while not stop.is_set():
            text = path.read_text()
            if text not in (GOOD, GOOD + "}"):
                failures.append(len(text))

    thread = threading.Thread(target=reader)
    thread.start()
    repair(path)
    stop.set()
    thread.join()
    assert failures == []


# ------------------------------------------------------------------------------ the script


def run(capsys, *args) -> tuple[int, str]:
    code = script.main(list(args))
    return code, capsys.readouterr().out


def test_the_script_only_looks_without_apply_and_says_what_it_would_do(path, capsys):
    path.write_text(GOOD + "}")
    code, out = run(capsys, "--cache", str(path))
    assert code == 3
    assert "repairable" in out and "1 stray" in out and "--apply" in out
    assert path.read_text() == GOOD + "}"


def test_the_script_mends_with_apply(path, capsys):
    path.write_text(GOOD + "}")
    code, out = run(capsys, "--cache", str(path), "--apply")
    assert code == 0
    assert "Mended: now healthy" in out
    assert path.read_text() == GOOD


def test_the_script_never_prints_the_files_text(path, capsys):
    for content in (GOOD, GOOD + "}", "garbage " + SECRET):
        path.write_text(content)
        for arguments in (["--cache", str(path)], ["--cache", str(path), "--apply"]):
            _, out = run(capsys, *arguments)
            assert SECRET not in out and "RefreshToken" not in out


def test_the_script_says_so_when_there_is_nothing_to_mend_or_no_hope(path, capsys):
    assert run(capsys, "--cache", str(path))[0] == 1  # missing
    path.write_text(GOOD)
    assert run(capsys, "--cache", str(path)) [0] == 0  # healthy
    path.write_text("garbage")
    code, out = run(capsys, "--cache", str(path), "--apply")
    assert code == 1 and "cannot be mended" in out
