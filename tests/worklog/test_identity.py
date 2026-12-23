"""A report made by an agent DEB made says which agent made it, for which project, and which channel it was posted to. An agent
without a name (the original all-projects agent) posts exactly the text it always did."""

from __future__ import annotations

import pytest
from spine.approval.proposals import ProposalStore

from p1.storage.db import init_db
from worklog import job
from worklog.config import parse_project_config
from worklog.identity import identify
from worklog.testing import MON, RecordingPublisher, make_entry, project_data

REPORT = "**Project P: time recorded on Mon 7 Dec**\n\nBody.\n"


def named(**more):
    publish = {"target_channel_id": "summary-channel", **more.pop("publish", {})}
    return parse_project_config(project_data(publish=publish, **more))


def test_an_agent_without_a_name_posts_the_text_unchanged():
    assert identify(named(), REPORT) == REPORT


def test_an_agent_with_a_name_says_agent_project_and_channel_above_and_below():
    config = named(agent_name="worklog-jira-biz", publish={"channel_name": "AI Agent - Delivery Standup"})

    text = identify(config, REPORT)

    assert text.splitlines()[0] == "*Agent: worklog-jira-biz · Project: Project P · Channel: AI Agent - Delivery Standup*"
    assert text.splitlines()[-1] == "*Made by worklog-jira-biz for Project P, posted to AI Agent - Delivery Standup.*"
    assert REPORT.strip() in text
    assert text.endswith(".*\n")


def test_a_channel_not_chosen_yet_is_left_out_not_written_blank():
    text = identify(named(agent_name="worklog-jira-biz"), REPORT)

    assert text.splitlines()[0] == "*Agent: worklog-jira-biz · Project: Project P*"
    assert text.splitlines()[-1] == "*Made by worklog-jira-biz for Project P.*"


@pytest.mark.parametrize("value", ["", "   ", None])
def test_a_blank_name_means_it_is_not_set(value):
    config = named(agent_name=value, publish={"channel_name": value})

    assert (config.agent_name, config.channel_name) == (None, None)
    assert identify(config, REPORT) == REPORT


def test_the_names_are_read_from_the_settings_file():
    config = named(agent_name=" worklog-jira-biz ", publish={"channel_name": " Standup "})

    assert (config.agent_name, config.channel_name) == ("worklog-jira-biz", "Standup")


class FixedSource:
    name = "mock"

    def fetch(self, project_id, first_day, last_day):
        return [make_entry()]


def test_the_report_that_is_proposed_and_posted_carries_it(tmp_path):
    db = str(tmp_path / "w.db")
    init_db(db)
    config = named(agent_name="worklog-jira-biz", publish={"channel_name": "Standup"})
    publisher = RecordingPublisher()

    result = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)

    content = ProposalStore(db).get(result.proposal_id).payload["content"]
    assert content.startswith("*Agent: worklog-jira-biz · Project: Project P · Channel: Standup*")
    assert content.rstrip().endswith("posted to Standup.*")
