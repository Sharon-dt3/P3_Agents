"""Text that people choose, made safe before it goes into a digest.

A Teams display name is typed by the person it belongs to, so it is data and never structure. Put
unchanged into a digest it could start a new line, add a link or bold text, or be hidden among
invisible characters.
"""

from __future__ import annotations

import re

# C0 and C1 control characters (line breaks, tabs, escape), the Unicode line and paragraph separators,
# zero-width characters, and the left-to-right / right-to-left marks and overrides that can make a name
# read as someone else's.
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f-\x9f  ​-‏‪-‮⁠⁦-⁩﻿]+")
_MARKUP = re.compile(r"([\\`*_{}\[\]()<>#+!|~])")

MAX_NAME_LENGTH = 80


def safe_display_name(name: str) -> str:
    """A person's display name made safe for a digest or a Teams message.

    Control and invisible characters (including line breaks) become a space, so the name is one
    visible line; it is cut at MAX_NAME_LENGTH; and Markdown and HTML punctuation is
    backslash-escaped, so it cannot add formatting, links or a new block. Ordinary names
    ("Sharon Silva", "O'Brien", "Jean-Luc") come out unchanged."""
    cleaned = " ".join(_INVISIBLE.sub(" ", name or "").split())[:MAX_NAME_LENGTH].strip()
    return _MARKUP.sub(r"\\\1", cleaned)
