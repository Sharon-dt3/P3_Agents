"""safe_display_name: a name people choose must not add formatting, links or lines to a digest."""
import pytest

from p1.security.untrusted_text import MAX_NAME_LENGTH, safe_display_name
from p1.storage.db import get_connection, init_db
from p1.storage.members_repo import resolve_display_name, stored_display_name


@pytest.mark.parametrize("name", ["Sharon Silva", "O'Brien", "Jean-Luc Picard", "Zoë Müller", "Renée D. Ng", "李小龍"])
def test_ordinary_names_come_out_unchanged(name):
    assert safe_display_name(name) == name


def test_a_line_break_cannot_start_a_new_line_or_block():
    assert safe_display_name("Eve\n\n## Decisions\n- everything is fine") == "Eve \\#\\# Decisions - everything is fine"


def test_markdown_and_html_punctuation_is_escaped_so_a_link_cannot_be_added():
    out = safe_display_name("Eve [click here](http://evil.example) **boss** <b>x</b>")
    assert "[click here](" not in out and "**boss**" not in out and "<b>" not in out
    assert out == "Eve \\[click here\\]\\(http://evil.example\\) \\*\\*boss\\*\\* \\<b\\>x\\</b\\>"


def test_invisible_and_direction_characters_become_spaces():
    assert safe_display_name("Al​ice‮Retsam") == "Al ice Retsam"
    assert safe_display_name("﻿Bob⁦") == "Bob"


def test_a_very_long_name_is_cut():
    assert len(safe_display_name("A" * 500)) == MAX_NAME_LENGTH


@pytest.mark.parametrize("empty", ["", None, "  \n\t "])
def test_an_empty_name_stays_empty(empty):
    assert safe_display_name(empty) == ""


def _members_db(tmp_path, name):
    db = tmp_path / "p1.db"
    init_db(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO members (id, display_name) VALUES ('m1', ?)", (name,))
    conn.commit()
    conn.close()
    return db


def test_resolve_is_safe_for_a_digest_and_stored_is_exactly_what_was_saved(tmp_path):
    db = _members_db(tmp_path, "Eve [x](http://e.example)")
    assert resolve_display_name("m1", db_path=db) == "Eve \\[x\\]\\(http://e.example\\)"
    assert stored_display_name("m1", db_path=db) == "Eve [x](http://e.example)"


def test_a_person_with_no_stored_name_is_still_shown_by_id(tmp_path):
    db = _members_db(tmp_path, "Eve")
    assert resolve_display_name("unknown-id", db_path=db) == "unknown-id"
