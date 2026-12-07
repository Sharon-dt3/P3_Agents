from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import yaml
from spine.approval.proposals import APPLIED, APPROVED, PENDING, REJECTED, ProposalStore

from p1.storage.db import init_db
from worklog import approval, job
from worklog.approval import ApprovalError
from worklog.approval_cli import main
from worklog.audit import read_audit, scrub
from worklog.config import parse_project_config
from worklog.secrets import (
    EnvSecretProvider,  # noqa: F401 -- kept so the module's public pieces are exercised together
)
from worklog.testing import MON, RecordingPublisher, make_entry, project_data


class FixedSource:
    name = "mock"

    def __init__(self, entries=None):
        self.entries = entries if entries is not None else [make_entry()]

    def fetch(self, project_id, first_day, last_day):
        return [e for e in self.entries if first_day <= e.work_date <= last_day]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


def propose(db, config=None, day=MON, entries=None):
    config = config or parse_project_config(project_data())
    publisher = RecordingPublisher()
    result = job.run_daily_report(config, FixedSource(entries), day, publisher=publisher, db_path=db)
    assert result.status == job.AWAITING_APPROVAL
    return result.proposal_id, publisher


def actions(db, proposal_id):
    return [row["action"] for row in read_audit(db, proposal_id)]


def test_the_job_records_that_it_created_a_report(db):
    pid, _ = propose(db)
    (row,) = read_audit(db, pid)
    assert (row["actor"], row["action"]) == ("agent", "proposal.created")
    assert row["details"]["project"] == "p" and row["details"]["records"] == 1


def test_only_pending_work_record_reports_are_listed(db):
    pid, _ = propose(db)
    ProposalStore(db).create(type="daily_digest_publish", payload={"x": 1}, original_model_output={}, source_refs=[], idempotency_key="other")
    rows = approval.list_reports(db)
    assert [r.proposal_id for r in rows] == [pid]
    assert (rows[0].project_id, rows[0].kind, rows[0].day, rows[0].incomplete) == ("p", "daily", "2026-10-12", False)


def test_approving_sends_once_to_the_target_and_records_who_and_what(db):
    pid, _ = propose(db)
    publisher = RecordingPublisher()
    result = approval.approve_and_send(pid, approver_id="lead@example.invalid", publisher=publisher, db_path=db)
    assert (result.outcome, result.detail) == (approval.SENT, "sent to summary-channel")
    assert len(publisher.posts) == 1
    assert publisher.posts[0][0] == "summary-channel"
    assert "time recorded on Mon 12 Oct" in publisher.posts[0][1]
    assert ProposalStore(db).get(pid).status == APPLIED
    assert actions(db, pid) == ["proposal.created", "proposal.approved", "proposal.sent"]
    assert read_audit(db, pid)[1]["actor"] == "lead@example.invalid"


def test_approving_twice_never_sends_twice(db):
    pid, _ = propose(db)
    publisher = RecordingPublisher()
    approval.approve_and_send(pid, approver_id="a", publisher=publisher, db_path=db)
    again = approval.approve_and_send(pid, approver_id="a", publisher=publisher, db_path=db)
    assert (again.outcome, again.detail) == (approval.REFUSED, "this report was already sent")
    assert len(publisher.posts) == 1


def test_a_short_id_finds_the_report_and_an_unknown_one_is_an_error(db):
    pid, _ = propose(db)
    assert approval.resolve(db, pid[:6]).id == pid
    with pytest.raises(ApprovalError, match="no report with id"):
        approval.resolve(db, "zzzzzz")
    with pytest.raises(ApprovalError, match="give the id"):
        approval.resolve(db, "  ")


def test_an_id_that_matches_two_reports_must_be_made_longer(db):
    import sqlite3
    from contextlib import closing

    payload = json.dumps({"project_id": "p", "date": "2026-10-12", "target_channel": "c", "content": "c"})
    with closing(sqlite3.connect(db)) as conn:
        for pid, key in (("aaaa1111", "k1"), ("aaaa2222", "k2")):
            conn.execute(
                "INSERT INTO proposals (id, type, status, payload, original_model_output, source_refs, idempotency_key) VALUES (?, ?, 'pending', ?, '{}', '[]', ?)",
                (pid, job.DAILY_TYPE, payload, key),
            )
        conn.commit()
    with pytest.raises(ApprovalError, match="matches 2 reports"):
        approval.resolve(db, "aaaa")
    assert approval.resolve(db, "aaaa1").id == "aaaa1111"
    assert approval.resolve(db, "AAAA2222").id == "aaaa2222"


def test_this_command_refuses_a_proposal_that_is_not_a_work_record_report(db):
    other = ProposalStore(db).create(type="daily_digest_publish", payload={"target_channel": "c", "content": "x"}, original_model_output={}, source_refs=[], idempotency_key="p1")
    with pytest.raises(ApprovalError, match="is not a work-record report"):
        approval.approve_and_send(other.id, approver_id="a", publisher=RecordingPublisher(), db_path=db)
    assert ProposalStore(db).get(other.id).status == PENDING


def test_someone_not_on_the_approvers_list_cannot_approve_or_reject(db):
    pid, _ = propose(db)
    publisher = RecordingPublisher()
    with pytest.raises(ApprovalError, match="not one of this project's approvers"):
        approval.approve_and_send(pid, approver_id="intruder@example.invalid", publisher=publisher, db_path=db, allowed_approvers=("lead@example.invalid",))
    with pytest.raises(ApprovalError, match="not one of this project's approvers"):
        approval.reject(pid, approver_id="intruder@example.invalid", db_path=db, allowed_approvers=("lead@example.invalid",))
    assert ProposalStore(db).get(pid).status == PENDING
    assert publisher.posts == []
    assert actions(db, pid) == ["proposal.created"]


def test_the_approvers_list_ignores_case_and_spaces(db):
    pid, _ = propose(db)
    result = approval.approve_and_send(pid, approver_id="  Lead@Example.Invalid ", publisher=RecordingPublisher(), db_path=db, allowed_approvers=("lead@example.invalid",))
    assert result.outcome == approval.SENT


def test_a_decision_needs_a_name(db):
    pid, _ = propose(db)
    with pytest.raises(ApprovalError, match="say who you are"):
        approval.approve_and_send(pid, approver_id="  ", publisher=RecordingPublisher(), db_path=db)


def test_rejecting_keeps_the_reason_and_the_report_is_never_sent(db):
    pid, _ = propose(db)
    result = approval.reject(pid, approver_id="lead@example.invalid", db_path=db, reason="wrong week")
    assert result.outcome == approval.REJECTED_OUTCOME
    assert ProposalStore(db).get(pid).status == REJECTED
    assert read_audit(db, pid)[-1]["details"]["reason"] == "wrong week"
    publisher = RecordingPublisher()
    later = approval.approve_and_send(pid, approver_id="lead@example.invalid", publisher=publisher, db_path=db)
    assert (later.outcome, later.detail) == (approval.REFUSED, "this report was rejected and cannot be sent")
    assert publisher.posts == []
    assert approval.list_reports(db) == []  # a rejected report is not waiting any more


def test_a_decided_report_cannot_be_rejected(db):
    pid, _ = propose(db)
    approval.approve_and_send(pid, approver_id="a", publisher=RecordingPublisher(), db_path=db)
    again = approval.reject(pid, approver_id="a", db_path=db)
    assert again.outcome == approval.REFUSED and "already applied" in again.detail


class FailingOnce:
    def __init__(self):
        self.calls = 0
        self.posts = []

    def post_channel_message(self, channel_id, content):
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("could not reach https://prod.example.invalid/flow?sig=SECRETSIGNATURE")
        self.posts.append((channel_id, content))


def test_a_failed_send_leaves_the_report_approved_and_a_retry_sends_it_once(db):
    pid, _ = propose(db)
    publisher = FailingOnce()
    first = approval.approve_and_send(pid, approver_id="a", publisher=publisher, db_path=db)
    assert first.outcome == approval.SEND_FAILED
    assert "approve it again to retry" in first.detail
    assert ProposalStore(db).get(pid).status == APPROVED
    retry = approval.approve_and_send(pid, approver_id="a", publisher=publisher, db_path=db)
    assert retry.outcome == approval.SENT
    assert len(publisher.posts) == 1
    assert ProposalStore(db).get(pid).status == APPLIED
    assert actions(db, pid) == ["proposal.created", "proposal.approved", "proposal.send_failed", "proposal.sent"]


def test_the_audit_trail_never_holds_a_web_address_or_a_signature(db):
    pid, _ = propose(db)
    approval.approve_and_send(pid, approver_id="a", publisher=FailingOnce(), db_path=db)
    everything = json.dumps(read_audit(db, pid))
    assert "SECRETSIGNATURE" not in everything and "prod.example.invalid" not in everything
    assert "<address removed>" in everything


def test_scrub_removes_addresses_and_shortens():
    assert scrub("failed at https://x.example.invalid/a?b=c and http://y.example.invalid") == "failed at <address removed> and <address removed>"
    assert len(scrub("word " * 200)) <= 300


def test_the_job_audits_an_automatic_approval_and_the_send(db):
    config = parse_project_config(project_data(publish={"target_channel_id": "c", "auto_approve_after_first": True}))
    publisher = RecordingPublisher()
    first = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)
    approval.approve_and_send(first.proposal_id, approver_id="lead@example.invalid", publisher=publisher, db_path=db)
    tue = datetime(2026, 10, 13, tzinfo=timezone.utc).date()
    second = job.run_daily_report(config, FixedSource([make_entry(day=tue)]), tue, publisher=publisher, db_path=db)
    assert second.status == job.PUBLISHED
    rows = read_audit(db, second.proposal_id)
    assert [(r["actor"], r["action"]) for r in rows] == [("agent", "proposal.created"), ("system:auto-approve", "proposal.approved"), ("agent", "proposal.sent")]


def test_the_approvers_setting_is_read_from_the_project_file():
    config = parse_project_config(project_data(publish={"target_channel_id": "c", "approvers": ["lead@example.invalid", "pm@example.invalid"]}))
    assert config.approvers == ("lead@example.invalid", "pm@example.invalid")
    assert parse_project_config(project_data()).approvers == ()
    from worklog.config import ConfigError

    with pytest.raises(ConfigError, match="approvers"):
        parse_project_config(project_data(publish={"target_channel_id": "c", "approvers": "lead@example.invalid"}))


# ---- the command line

def cli_base(tmp_path, approvers=None):
    folder = tmp_path / "config" / "projects"
    folder.mkdir(parents=True)
    publish = {"target_channel_id": "summary-channel"}
    if approvers is not None:
        publish["approvers"] = approvers
    (folder / "p.yaml").write_text(yaml.safe_dump(project_data(publish=publish)), encoding="utf-8")
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "worklog.db"
    init_db(db)
    config = parse_project_config(project_data(publish=publish))
    pid = job.run_daily_report(config, FixedSource(), MON, publisher=RecordingPublisher(), db_path=db).proposal_id
    return pid


def cli(tmp_path, *args):
    out: list[str] = []
    code = main(list(args), base_dir=tmp_path, print_fn=out.append)
    return code, "\n".join(out)


def test_the_command_lists_shows_approves_and_the_report_lands_in_the_shadow_file(tmp_path):
    pid = cli_base(tmp_path)
    code, text = cli(tmp_path, "list")
    assert code == 0 and text.startswith(pid[:8]) and "p  daily 2026-10-12  pending" in text
    code, text = cli(tmp_path, "show", pid[:8])
    assert code == 0 and "would post to: summary-channel" in text and "- **Ann**: 8h of 8h" in text and "proposal.created" in text
    code, text = cli(tmp_path, "--as", "lead@example.invalid", "approve", pid[:8])
    assert code == 0 and text == "sent: sent to summary-channel"
    shadow = (tmp_path / "data" / "logs" / "worklog_shadow.log").read_text(encoding="utf-8")
    assert "would post to summary-channel" in shadow and "- **Ann**: 8h of 8h" in shadow
    assert cli(tmp_path, "list")[1] == "No pending reports."
    assert "proposal.sent" in cli(tmp_path, "show", pid[:8])[1]


def test_the_command_rejects_with_a_reason_and_nothing_is_written(tmp_path):
    pid = cli_base(tmp_path)
    code, text = cli(tmp_path, "--as", "lead@example.invalid", "reject", pid[:8], "--reason", "wrong week")
    assert code == 0 and text.startswith("rejected")
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()
    assert "reason=wrong week" in cli(tmp_path, "show", pid[:8])[1]
    assert cli(tmp_path, "list", "--status", "rejected")[1].startswith(pid[:8])


def test_the_command_needs_a_name_and_checks_the_projects_approvers(tmp_path):
    pid = cli_base(tmp_path, approvers=["lead@example.invalid"])
    code, text = cli(tmp_path, "approve", pid[:8])
    assert code == 2 and "say who you are" in text
    code, text = cli(tmp_path, "--as", "intruder@example.invalid", "approve", pid[:8])
    assert code == 2 and "not one of this project's approvers" in text
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()
    code, text = cli(tmp_path, "--as", "Lead@example.invalid", "approve", pid[:8])
    assert code == 0


def test_the_command_fails_closed_when_the_projects_file_is_gone(tmp_path):
    pid = cli_base(tmp_path)
    (tmp_path / "config" / "projects" / "p.yaml").unlink()
    code, text = cli(tmp_path, "--as", "lead@example.invalid", "approve", pid[:8])
    assert code == 2 and "project file was not found" in text
    assert cli(tmp_path, "show", pid[:8])[0] == 0  # reading is still allowed


def test_the_command_says_so_when_there_is_no_database_yet(tmp_path):
    code, text = cli(tmp_path, "list")
    assert code == 2 and "No database" in text


def test_the_command_defaults_to_the_shadow_publisher(tmp_path):
    pid = cli_base(tmp_path)
    cli(tmp_path, "--as", "a", "approve", pid[:8])
    assert (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


def test_the_command_exits_with_an_error_when_a_decision_is_refused(tmp_path):
    pid = cli_base(tmp_path)
    assert cli(tmp_path, "--as", "lead@example.invalid", "approve", pid[:8])[0] == 0
    code, text = cli(tmp_path, "--as", "lead@example.invalid", "approve", pid[:8])
    assert code == 1 and text == "refused: this report was already sent"
    code, text = cli(tmp_path, "--as", "lead@example.invalid", "reject", pid[:8])
    assert code == 1 and text.startswith("refused:")


def test_a_rejected_report_drops_out_of_the_pending_list(tmp_path):
    pid = cli_base(tmp_path)
    assert cli(tmp_path, "list")[1].startswith(pid[:8])
    cli(tmp_path, "--as", "lead@example.invalid", "reject", pid[:8])
    assert cli(tmp_path, "list")[1] == "No pending reports."


def test_a_report_sent_while_you_were_reading_it_is_refused_not_a_crash(db):
    from worklog.refresh import Refresh

    pid, publisher = propose(db)
    store = ProposalStore(db)

    def sent_meanwhile(proposal):
        store.approve(proposal.id, approver_id="system:auto-approve")
        store.apply(proposal.id)  # the worker (or another screen) sent it between the page loading and this re-read
        return Refresh(changed=False, content="newer text", refs=[])

    result = approval.approve_and_send(pid, approver_id="a@example.invalid", publisher=publisher, db_path=db, refresher=sent_meanwhile)
    assert result.outcome == approval.REFUSED and "already sent" in result.detail
    assert publisher.posts == []  # nothing was posted by this attempt
    assert store.get(pid).status == APPLIED


def test_a_report_rejected_while_you_were_reading_it_is_refused_not_a_crash(db):
    from worklog.refresh import Refresh

    pid, publisher = propose(db)
    store = ProposalStore(db)

    def rejected_meanwhile(proposal):
        store.reject(proposal.id, approver_id="b@example.invalid")
        return Refresh(changed=False, content="newer text", refs=[])

    result = approval.approve_and_send(pid, approver_id="a@example.invalid", publisher=publisher, db_path=db, refresher=rejected_meanwhile)
    assert result.outcome == approval.REFUSED and "rejected" in result.detail
    assert publisher.posts == []


def test_settings_say_whether_the_name_is_accepted_without_naming_the_approvers(tmp_path):
    cli_base(tmp_path, approvers=["lead@example.invalid", "other@example.invalid"])

    code, accepted = cli(tmp_path, "--as", "Lead@example.invalid", "settings", "--project", "p")
    _, refused = cli(tmp_path, "--as", "intruder@example.invalid", "settings", "--project", "p")
    _, nameless = cli(tmp_path, "settings", "--project", "p")

    assert code == 0
    assert "2 named on the project's list" in accepted and "accepted as an approver: yes" in accepted
    assert "NO" in refused and "NO" in nameless
    assert "lead@example.invalid" not in accepted.lower() and "other@example.invalid" not in refused


def test_settings_of_a_project_with_no_list_accept_anyone_who_names_themselves(tmp_path):
    cli_base(tmp_path)

    _, text = cli(tmp_path, "--as", "anyone", "settings", "--project", "p")

    assert "anyone who names themselves" in text and "accepted as an approver: yes" in text


def test_settings_need_no_database_and_change_nothing(tmp_path):
    cli_base(tmp_path, approvers=["lead@example.invalid"])
    (tmp_path / "data" / "worklog.db").unlink()

    code, _ = cli(tmp_path, "--as", "lead@example.invalid", "settings", "--project", "p")

    assert code == 0
    assert not (tmp_path / "data" / "worklog.db").exists()


def test_settings_of_a_project_that_is_not_found_say_so(tmp_path):
    cli_base(tmp_path)

    code, text = cli(tmp_path, "--as", "x", "settings", "--project", "nope")

    assert code == 2 and "project file was not found" in text
