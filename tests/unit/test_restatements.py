"""A decision restated by the same person on the same day is listed once, as the fuller message."""

from p1.reporting.restatements import content_words, drop_restatements
from p1.reporting.weekly_facts import WeeklyFact

SHORT = '<span style="font-size:inherit">we will keep the 5 minute approval poll for now</span> '
LONG = (
    "We discussed the approval flow today and decided to keep the five minute poll for now instead of moving to "
    "webhooks. The reasons: webhooks need a tenant admin to approve a new connector, the delay is acceptable."
)


def fact(message_id, body, author="sharon", date="2026-10-27"):
    return WeeklyFact(message_id=message_id, author_id=author, body_raw=body, permalink="l", label="decision", date=date)


def test_the_short_line_is_dropped_and_the_long_original_is_kept():
    kept = drop_restatements([fact("short", SHORT), fact("long", LONG)])

    assert [f.message_id for f in kept] == ["long"]


def test_the_order_of_the_two_does_not_matter():
    kept = drop_restatements([fact("long", LONG), fact("short", SHORT)])

    assert [f.message_id for f in kept] == ["long"]


def test_two_different_decisions_by_the_same_person_on_the_same_day_are_both_kept():
    a = fact("a", "We will move the demo to Friday morning for the whole team")
    b = fact("b", "We decided to keep the five minute approval poll instead of moving to webhooks")

    assert drop_restatements([a, b]) == [a, b]


def test_the_same_words_from_another_person_or_on_another_day_are_kept():
    other_person = fact("p", LONG, author="esandu")
    other_day = fact("d", LONG, date="2026-10-28")

    assert drop_restatements([fact("short", SHORT), other_person]) == [fact("short", SHORT), other_person]
    assert drop_restatements([fact("short", SHORT), other_day]) == [fact("short", SHORT), other_day]


def test_a_very_short_line_is_never_called_a_restatement():
    thin = fact("thin", "Agreed, ship it")

    assert drop_restatements([thin, fact("long", "Agreed, we will ship it on Friday after the review " + LONG)]) == [
        thin,
        fact("long", "Agreed, we will ship it on Friday after the review " + LONG),
    ]


def test_numbers_and_their_words_count_as_the_same_word():
    assert content_words("keep the 5 minute poll") == content_words("keep the five minute poll")


def test_markup_and_stop_words_are_ignored():
    assert content_words('<p>We will <b>keep</b> it&nbsp;for now</p>') == frozenset({"keep"})
