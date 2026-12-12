"""One decision said twice by the same person on the same day is listed once, as the fuller message.

A person often posts a short line ("we will keep the 5 minute approval poll for now") and, a minute later, the whole
explanation. The weekly roll-up quotes messages as written, so both were listed. Here the shorter one is dropped when
nearly all of its content words are in the longer one and both are from the same author on the same day. Words, not
meaning: it is deliberately narrow, so two different decisions are never merged, and no model is involved (this module
has no prompt, like facts.py).
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from typing import TypeVar

MIN_CONTENT_WORDS = 4  # a shorter message with fewer content words is too thin to call a restatement
CONTAINED_SHARE = 0.8  # this share of the shorter message's content words must be in the longer message

_STOPWORDS = frozenset(
    "a an and are as at be been but by can do for from had has have i if in into is it its me my no not now of on or our so "
    "that the their then there these they this to up us was we were what when which will with would you your".split()
)
_NUMBERS = dict(zip("0 1 2 3 4 5 6 7 8 9 10".split(), "zero one two three four five six seven eight nine ten".split()))

T = TypeVar("T")


def content_words(body: str) -> frozenset[str]:
    text = html.unescape(re.sub(r"<[^>]+>", " ", body or "")).lower()
    words = (_NUMBERS.get(w, w) for w in re.findall(r"[a-z0-9]+", text))
    return frozenset(w for w in words if w not in _STOPWORDS and len(w) > 2)


def drop_restatements(facts: Sequence[T]) -> list[T]:
    """Keeps order. ``facts`` need ``author_id``, ``date`` and ``body_raw`` (a WeeklyFact does)."""
    words = [content_words(f.body_raw) for f in facts]
    dropped: set[int] = set()
    for i, shorter in enumerate(facts):
        if len(words[i]) < MIN_CONTENT_WORDS:
            continue
        for j, longer in enumerate(facts):
            if i == j or (shorter.author_id, shorter.date) != (longer.author_id, longer.date):
                continue
            if len(words[j]) > len(words[i]) and len(words[i] & words[j]) >= CONTAINED_SHARE * len(words[i]):
                dropped.add(i)
                break
    return [f for k, f in enumerate(facts) if k not in dropped]
