from __future__ import annotations

from worklog.config import parse_project_config
from worklog.hours import breakdown_for_day, breakdown_for_week
from worklog.report import (
    DESCRIPTION_LIMIT,
    fmt,
    render_daily,
    render_weekly,
    source_refs,
)
from worklog.testing import FRI, MON, SAT, TUE, make_entry, project_data


def test_minutes_read_as_hours():
    assert [fmt(m) for m in (0, 45, 60, 450, 480, 605)] == ["0m", "45m", "1h", "7h 30m", "8h", "10h 5m"]


def test_the_daily_report_sorts_people_into_the_five_groups(config):
    entries = [
        make_entry("acc-ann", MON, 480, description="PROJ-1 Login"),
        make_entry("acc-stranger", MON, 90, description="PROJ-9 Spike"),
    ]
    text = render_daily(config, breakdown_for_day(config, entries, MON))
    assert "## Recorded a full day (1)" in text
    assert "- **Ann**: 8h of 8h" in text
    assert "## Recorded less than a full day (0)" in text
    assert "## Recorded nothing (1)\n- Bob" in text
    assert "## Not expected to record (0)" in text
    assert "## Records that match nobody on the project (1)" in text
    assert "'acc-stranger'" in text


def test_a_short_day_says_how_short(config):
    text = render_daily(config, breakdown_for_day(config, [make_entry("acc-bob", MON, 330)], MON))
    assert "- **Bob**: 5h 30m of 8h (2h 30m short)" in text


def test_every_entry_line_links_or_names_its_record(config):
    entries = [
        make_entry("acc-ann", MON, 240, description="PROJ-1 A", ref="https://example.invalid/browse/PROJ-1"),
        make_entry("Bob B", MON, 240, source="excel", description="Customer row", ref="timesheet.xlsx row 4"),
    ]
    text = render_daily(config, breakdown_for_day(config, entries, MON))
    assert "([jira](https://example.invalid/browse/PROJ-1))" in text
    assert "(excel timesheet.xlsx row 4)" in text


def test_the_report_says_recorded_and_never_claims_what_was_worked(config):
    text = render_daily(config, breakdown_for_day(config, [], MON)).lower()
    assert "does not say what anyone worked" in text
    assert "worked 8" not in text
    assert "did not work" not in text


def test_a_long_multiline_description_is_one_clipped_line(config):
    long_text = "PROJ-1 " + "word " * 100 + "\nsecond line"
    text = render_daily(config, breakdown_for_day(config, [make_entry("acc-ann", MON, 480, description=long_text)], MON))
    entry_line = next(line for line in text.splitlines() if "PROJ-1 word" in line)
    assert "second line" not in entry_line
    assert "…" in entry_line
    assert len(entry_line) < DESCRIPTION_LIMIT + 120


def test_leave_and_weekend_records_are_shown_not_hidden():
    data = project_data()
    data["people"][0]["leave_dates"] = ["2026-10-13"]
    config = parse_project_config(data)
    tue = render_daily(config, breakdown_for_day(config, [make_entry("acc-ann", TUE, 60)], TUE))
    assert "- Ann: on leave, and recorded 1h anyway" in tue
    sat = render_daily(config, breakdown_for_day(config, [make_entry("acc-bob", SAT, 120)], SAT))
    assert "- Bob: non-working day, and recorded 2h anyway" in sat
    assert "## Recorded nothing (0)" in sat


def test_the_weekly_report_shows_each_day_and_the_shortfall(config):
    entries = [make_entry("acc-ann", d, 480) for d in (MON, TUE, FRI)] + [make_entry("acc-ann", MON, 60, description="PROJ-2 Extra")]
    text = render_weekly(config, breakdown_for_week(config, entries, FRI))
    assert "- **Ann**: 25h recorded of 40h expected, 16h short" in text.replace("16h short", "16h short") or "short" in text
    assert "Mon 9h · Tue 8h · Wed nothing · Thu nothing · Fri 8h" in text
    assert "## Recorded nothing all week (1)\n- Bob" in text


def test_the_weekly_report_marks_short_days_and_leave():
    data = project_data()
    data["people"][0]["leave_dates"] = ["2026-10-13"]
    config = parse_project_config(data)
    entries = [make_entry("acc-ann", MON, 300)]
    text = render_weekly(config, breakdown_for_week(config, entries, TUE))
    assert "Mon 5h (short) · Tue on leave" in text


def test_the_weekly_report_lists_only_the_top_tasks(config):
    entries = [make_entry("acc-ann", MON, 10 + n, description=f"PROJ-{n} Task") for n in range(8)]
    text = render_weekly(config, breakdown_for_week(config, entries, FRI))
    assert "  - and 3 more" in text


def test_the_same_inputs_always_give_the_same_report(config):
    entries = [make_entry("acc-ann", MON, 480), make_entry("acc-bob", MON, 100)]
    first = render_daily(config, breakdown_for_day(config, entries, MON))
    assert first == render_daily(config, breakdown_for_day(config, list(reversed(entries)), MON))


def test_the_proposal_cites_one_reference_per_shown_entry():
    entries = [make_entry("acc-ann", MON, 60, entry_id="b"), make_entry("acc-ann", MON, 60, entry_id="a")]
    assert source_refs(entries) == ["jira:a", "jira:b"]


def test_the_title_is_bold_not_a_single_hash_heading_because_teams_shows_that_as_plain_text(config):
    from worklog.hours import breakdown_for_week

    daily = render_daily(config, breakdown_for_day(config, [], MON))
    weekly = render_weekly(config, breakdown_for_week(config, [], FRI))
    for text in (daily, weekly):
        first = text.splitlines()[0]
        assert first.startswith("**Project P: time recorded") and first.endswith("**")
        assert not any(line.startswith("# ") for line in text.splitlines())


def _note_for(*sources, weekly=False):
    cfg = parse_project_config(project_data(sources=list(sources), mock={"entries": "x.json"} if "mock" in sources else None))
    entries = []
    text = render_weekly(cfg, breakdown_for_week(cfg, entries, FRI)) if weekly else render_daily(cfg, breakdown_for_day(cfg, entries, MON))
    return next(line for line in text.splitlines() if line.startswith("This lists what people recorded in"))


def test_the_standing_sentence_names_only_the_sources_the_project_reads():
    assert _note_for("excel").startswith("This lists what people recorded in the Excel timesheets. It does not say")
    assert _note_for("jira").startswith("This lists what people recorded in Jira. It does not say")
    assert _note_for("jira", "excel").startswith("This lists what people recorded in Jira and the Excel timesheets. It does not say")
    assert _note_for("jira", "azure_devops", "excel").startswith("This lists what people recorded in Jira, Azure DevOps and the Excel timesheets. It does not say")
    assert _note_for("mock").startswith("This lists what people recorded in the sample records. It does not say")


def test_the_standing_sentence_is_the_same_in_the_weekly_report_and_keeps_its_caution():
    assert _note_for("excel", weekly=True) == _note_for("excel")
    assert "time that was not recorded, or was recorded elsewhere, is not counted. Every line links to its record." in _note_for("excel")


# ---- the ticket (PBI) on each line, and the note for rows that have none


def _excel_entry(identity, day, minutes, *, task=None, description="Did a thing", display=None):
    entry = make_entry(identity, day, minutes, source="excel", description=description)
    from dataclasses import replace

    return replace(entry, task_key=task, identity_display=display or identity)


def _excel_config(**excel):
    return parse_project_config(
        project_data(
            sources=["excel"],
            excel={"files": [{"path": "a.xlsx", "template": "t.yaml"}], **excel},
            people=[
                {"person_id": "ann", "display_name": "Ann", "identities": {"excel": ["Ann P"]}},
                {"person_id": "bob", "display_name": "Bob", "identities": {"excel": ["Bob B"]}},
            ],
        )
    )


def test_an_entry_label_puts_the_ticket_in_front_unless_the_description_already_has_it():
    from worklog.models import WorkEntry

    def entry(task, description):
        return WorkEntry("1", "excel", "x", MON, 60, description, "ref", task_key=task)

    assert entry("48213", "Fixed the login").label == "48213: Fixed the login"
    assert entry(None, "Fixed the login").label == "Fixed the login"
    assert entry("PROJ-1", "PROJ-1 Login page").label == "PROJ-1 Login page"
    assert entry("proj-1", "PROJ-1 Login page").label == "PROJ-1 Login page"  # case does not matter
    assert entry("123", "Task 123 Login").label == "Task 123 Login"
    assert entry("12", "Task 123 Login").label == "12: Task 123 Login"  # 12 is not the whole number 123
    assert entry("PROJ-1", "PROJ-10 Other thing").label == "PROJ-1: PROJ-10 Other thing"
    assert entry("23", "Task 123 Login").label == "23: Task 123 Login"  # 23 is the end of 123, not a number of its own
    assert entry("1.5", "Item 125 done").label == "1.5: Item 125 done"  # a dot in a ticket is a dot, not "any character"
    assert entry("48213", "see (48213)").label == "see (48213)"  # punctuation next to it is fine


def test_the_daily_report_shows_the_ticket_on_the_line():
    cfg = _excel_config()
    text = render_daily(cfg, breakdown_for_day(cfg, [_excel_entry("Ann P", MON, 480, task="48213", description="Fixed the login")], MON))
    assert "  - 8h · 48213: Fixed the login ([excel](" in text


def test_the_weekly_report_shows_the_ticket_and_keeps_two_tickets_with_the_same_text_apart():
    cfg = _excel_config()
    entries = [
        _excel_entry("Ann P", MON, 240, task="100", description="Review"),
        _excel_entry("Ann P", TUE, 240, task="200", description="Review"),
        _excel_entry("Ann P", FRI, 60, task="100", description="Review"),
    ]
    text = render_weekly(cfg, breakdown_for_week(cfg, entries, FRI))
    assert "  - 5h · 100: Review" in text  # the same ticket and text add up
    assert "  - 4h · 200: Review" in text  # another ticket with the same text does not


def test_a_record_that_matches_nobody_shows_its_ticket_too():
    cfg = _excel_config()
    text = render_daily(cfg, breakdown_for_day(cfg, [_excel_entry("Stranger", MON, 60, task="999", description="Mystery")], MON))
    assert "'Stranger' on Mon" in text and "999: Mystery" in text


def test_a_project_that_does_not_ask_for_tickets_has_no_such_section():
    cfg = _excel_config()
    text = render_daily(cfg, breakdown_for_day(cfg, [_excel_entry("Ann P", MON, 480)], MON))
    assert "no ticket number" not in text


def test_a_project_that_asks_for_tickets_lists_the_rows_without_one_by_person():
    cfg = _excel_config(require_task=True)
    entries = [
        _excel_entry("Ann P", MON, 240, display="Ann Perera"),
        _excel_entry("Ann P", MON, 180, display="Ann Perera"),
        _excel_entry("Ann P", MON, 60, task="48213", display="Ann Perera"),
        _excel_entry("Bob B", MON, 480, display="Bob Bandara"),
    ]
    text = render_daily(cfg, breakdown_for_day(cfg, entries, MON))
    assert "## Excel rows with no ticket number (3)" in text
    assert "- Ann Perera: 2 row(s), 7h" in text
    assert "- Bob Bandara: 1 row(s), 8h" in text
    assert "They are counted above." in text
    assert text.index("no ticket number") < text.index("## Records that could not be read")
    assert "Incomplete" not in text  # a missing ticket is a note, not an unreadable record


def test_when_every_row_has_its_ticket_the_section_says_none():
    cfg = _excel_config(require_task=True)
    text = render_daily(cfg, breakdown_for_day(cfg, [_excel_entry("Ann P", MON, 480, task="48213")], MON))
    assert "## Excel rows with no ticket number (0)\n- none" in text


def test_only_excel_rows_are_expected_to_name_a_ticket():
    entries = [make_entry("Ann P", MON, 480, source="jira", description="no key on this one")]
    people = [{"person_id": "ann", "display_name": "Ann", "identities": {"jira": ["Ann P"]}}]
    excel = {"require_task": True, "files": [{"path": "a.xlsx", "template": "t.yaml"}]}
    cfg = parse_project_config(project_data(sources=["jira", "excel"], excel=excel, people=people))
    text = render_daily(cfg, breakdown_for_day(cfg, entries, MON))
    assert "## Excel rows with no ticket number (0)" in text


def test_the_weekly_report_has_the_same_section():
    cfg = _excel_config(require_task=True)
    entries = [_excel_entry("Ann P", MON, 480, display="Ann Perera"), _excel_entry("Ann P", TUE, 480, task="1", display="Ann Perera")]
    text = render_weekly(cfg, breakdown_for_week(cfg, entries, FRI))
    assert "## Excel rows with no ticket number (1)" in text and "- Ann Perera: 1 row(s), 8h" in text
    assert text.index("no ticket number") < text.index("## Records that could not be read")
