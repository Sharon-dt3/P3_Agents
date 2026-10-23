# V2: report what each person recorded, from work records

V1 of P1 reads a Teams channel. V2 does the same job (say what people did) from **work records**. It was designed for Jira worklogs, Azure DevOps
time and Excel timesheets; it now covers Jira only (see the scope note below). Once attached to a project it runs a scan **every day and at the end of the
week** and says who recorded time, who did not, what the recorded time was spent on, and how each person's recorded hours
compare with a full day (8 hours by default).

Code is in `src/worklog/`, tests in `tests/worklog/`, project settings in `config/projects/`.

> **Scope (decided with the CEO on 2026-10-22): V2 is Jira only.** Excel timesheets are not needed and DT3 does not appear to use Azure DevOps. The code for both is built and tested against simulated systems, but it was never run on DT3 data and nothing loads it unless a project file asks for it. It is kept, not deleted, in case the decision changes. The sections on Azure DevOps and Excel timesheets below describe that dormant code.

## What exists (milestone 1)

Everything that does not need access to Jira, Azure DevOps or SharePoint, so it can be reviewed and run now.

| Piece | File | What it does |
|---|---|---|
| Work record | `models.py` | One normal shape for every source: who (as the source writes it), day, whole minutes, description, link to the original |
| Project settings | `config.py` | People and their identities in each source, expected day, working days, leave, report times, where to post |
| Hours | `hours.py` | Per person per day and week against the expected day: full, short, nothing, not expected |
| Reports | `report.py` | The daily and weekly text, built only from the breakdown |
| Jobs | `job.py` | Propose the report, send it only after a person approves, through the existing approval gate and write guard |
| Sources | `sources/` | The source interface, a composite, and a mock that reads a JSON file |
| Preview | `scripts/run_worklog_report.py` | Prints a report on screen; proposes and posts nothing |

Try it on the fictional sample project:

    uv run python scripts/run_worklog_report.py --kind daily  --date 2026-10-12
    uv run python scripts/run_worklog_report.py --kind weekly --date 2026-10-16

## Running it

One worker serves every project file in `config/projects/`. A project is a settings file; adding a project means adding a file.

    uv run python scripts/run_worklog_worker.py --check          # load every project, build its sources, print what would run
    uv run python scripts/run_worklog_worker.py --once --project sample-project --kind daily --date 2026-10-13
    uv run python scripts/run_worklog_worker.py                  # make up missed runs, then run on schedule until stopped

## Approving a report

**On a web page** (the easiest way for a person who does not use the command line):

    uv run streamlit run app/worklog_approvals.py --server.port 8503

Open http://localhost:8503. Type your name in the sidebar, pick a report, read it as it will be posted (the "Exact text to post" tab is the literal
text), and press Approve and send or Reject. The page is shadow by default; choosing Teams needs a tick-box confirmation, and rejecting is never
blocked by it. It calls the same code as the command below, so a decision made in either place is identical and lands in the same audit trail.

**On the command line:**

    uv run python scripts/worklog_approve.py list
    uv run python scripts/worklog_approve.py show 8911489c
    uv run python scripts/worklog_approve.py --as you@digitalt3.com approve 8911489c
    uv run python scripts/worklog_approve.py --as you@digitalt3.com reject 8911489c --reason "wrong week"

* Approving **sends at once**, through the write guard, to the shadow file by default or to Teams with `--publisher teams`. An approved report whose
  send failed stays approved, and approving it again retries. A report is never sent twice, and a rejected one is never sent.
* **Who may decide:** the project's file can list `publish.approvers`. If it does, only they are accepted. If it does not, anyone who names
  themselves is, so list approvers for any real project. The name is declared on the command line, as in P1's dashboard: this is not a login.
* **The audit trail** (`show` prints it) records who created, approved, rejected and sent each report, and why a report was rejected. It never
  holds report text or a web address.
* This is separate from P1's `approve_cli.py`. Do not use that one on these reports.

* **Shadow mode is the default.** Reports are proposed for a person to approve, and an approved report is written to
  `data/logs/worklog_shadow.log` instead of being posted. Add `--publisher teams` only when you mean it.
* **One project cannot stop another.** A project with a missing secret or a bad template is listed as "CANNOT START" with its reason, and the
  rest run.
* **After a stop,** the latest missed run of each job is made up. Nothing before the first start is ever backfilled, and a run more than six
  hours late waits for a person even if the project allows auto-approval.
* **Each project names its sources** in its settings file (`jira`, `azure_devops`, `excel`, or `mock`), each with its own section. Credentials are
  never in the file: it names the secret, and the secret is read from `.env` or the environment.

**The same page inside the P1 dashboard.** `app/pages/Work-record_reports.py` makes V2's approvals a page in the sidebar of P1's own dashboard, with no change to
P1's file: start `uv run streamlit run app/approval_dashboard.py` and Streamlit lists every script in `app/pages/`. It is the same page, so it behaves identically, and it
keeps V2's own database and settings (`WORKLOG_DB_PATH`, `WORKLOG_PROJECTS_DIR`, `WORKLOG_SHADOW_FILE`, `WORKLOG_APPROVER_ID`), separate from P1's. The standalone command above
still works. P2's dashboard is in another repository with its own database, so it is not part of this.

## First real post: the teams-agent-test channel

`config/projects/v2-teams-test.yaml` is a test project that posts to the real teams-agent-test channel. Its records are invented and its report title says
"V2 TEST (sample data, not real work records)". Only the approvers it lists can decide, and nothing is posted until one of them approves AND chooses Teams.

    uv run python scripts/run_worklog_worker.py --check
    uv run python scripts/run_worklog_worker.py --once --project v2-teams-test --kind daily --date 2026-10-13
    uv run python scripts/worklog_approve.py list
    uv run python scripts/worklog_approve.py show <id>
    uv run python scripts/worklog_approve.py --publisher teams --as SharonS@digitalt3.com approve <id>

Teams posting needs `TEAMS_PUBLISHER_MODE=power_automate` and `POWER_AUTOMATE_FLOW_URL` in `.env`; if the publisher is anything else the command stops and says so,
so a post can never silently go nowhere. If a post fails, the report stays approved and unsent; approve it again to retry. Errors from the flow are cleaned of the
flow's address before they reach the write log, the audit trail or a log line.

**Done once, on 21 Oct 2026:** the test report was posted to teams-agent-test and checked in Teams. It arrived from the Workflows bot, and everything rendered except
a single-hash title, which Teams shows as plain text with the hash; reports now start with a bold title instead.

## People in different timezones

A project has one timezone (its settings file), and each person can have their own. A person's records count toward **their own local day**, so a New York colleague who
works 9 to 5 their time gets one full 8-hour day, not two short ones cut at Colombo's midnight.

    timezone: Asia/Colombo
    schedule:
      report_for: previous_day      # the report is made the day after, once every timezone's day has ended
      daily_report_time: "13:30"    # Colombo time. Must be after the slowest person's day ends (the settings refuse an earlier time and say which)
      weekly_report_day: Sat        # covers Monday to Friday
    people:
      - person_id: sri
        display_name: Sri
        identities: {jira: [acc-sri]}
      - person_id: nina
        display_name: Nina
        identities: {jira: [acc-nina]}
        timezone: America/New_York
      - person_id: indra
        display_name: Indra
        identities: {jira: [acc-indra]}
        timezone: Asia/Kolkata

* **Jira and Azure DevOps** records carry an exact moment, so they can be placed in any person's own day exactly. **Excel** rows are plain dates the person typed, which
  are already their own day.
* **Same-day or next-day.** `same_day` (the default) suits a team on one clock: the 17:30 report is about today. India and Sri Lanka share a clock, so they can use it together.
  A team that includes the USA must use `previous_day`: a same-day report would judge a New York person's day before it has happened, so V2 refuses that combination.
* **Reports are labelled.** A person in another timezone has it shown next to their name, and the report says each person's day is counted in their own timezone.
* **Leave and holidays are per person** (`leave_dates`), because public holidays differ by country. Put a person's national holidays there.
* **Names must be exact** (`Asia/Colombo`, not `Asia` or `Colombo`). A wrong name gets a clear message with a suggestion.

## When something goes wrong: alerts

A report that does not appear is easy to miss, so the agent says so. Three situations raise an alert:

| What happened | When it is announced |
|---|---|
| A run **failed**: a source could not be read, a project could not start (for example a missing token), or something unexpected broke | At once, with the reason |
| A run was due and **nothing happened** (the worker is stopped, or never got to it) | After `missed_after_minutes` (default 120) |
| A report is **stuck**: waiting for approval, or approved and not sent | After `approval_overdue_hours` (default 24) |

* **What an alert says:** the project, which report, the day, when it was due, and a short reason with web addresses removed, plus the command to run it now. It never
  contains a person's name, hours, a task or any report text, so it needs no approval.
* **Where it goes:** always to a local file (`data/logs/worklog_alerts.log`, or `--alert-file`), and into the log. When the worker is started with `--publisher teams`
  and the project names an alerts channel, also to that Teams channel. Use a channel for the people who look after the agent, not the project's report channel.
* **Once only.** Each problem is announced once, however often it is checked. A problem that is fixed (the run later succeeds, or the report is decided on) stops
  being reported. A Teams post that fails is retried for about an hour and the alert stays in the file.
* **No false alarms at install:** nothing is reported for runs that were due before the worker was first started, or before a project was first added.
* **Only the latest run of each report type is reported**, as with the catch-up. After a long outage you get one alert per report type, not one per missed day.

Settings are optional, in the project file:

    alerts:
      channel: "19:...@thread.tacv2"   # Teams channel for alerts; leave out to use the alert file only
      missed_after_minutes: 120        # 15 to 1440
      approval_overdue_hours: 24       # 1 to 720

**A stopped worker cannot announce that it is stopped.** So the same check runs on its own and needs no credentials:

    uv run python scripts/run_worklog_worker.py --health                      # alert file only
    uv run python scripts/run_worklog_worker.py --health --publisher teams    # also post to the alerts channel

It prints each open problem, announces the new ones, and exits 1 while any problem is open, so a scheduler (cron, or a scheduled task on another
machine that can see the same database) can run it every 15 minutes or so and flag a failure. The running worker also checks every 10 minutes by itself.

## The Jira activity report (daily and weekly)

The work-record reports answer "who recorded time". At DT3 very little time is logged in Jira, so a second report answers the wider question: **what is going on in Jira**.
It is a project file with `report: jira_activity` (see `config/projects/jira-activity.yaml.example`), so it uses everything else unchanged: the schedule and timezone, the approvers,
the Teams channel, the alerts, and the approvals dashboard. It needs no people list and reads every project the Jira account can see (or only the `project_keys` you list).

* **Daily (17:30):** what happened in Jira that day, today included. **Weekly (Friday 17:45):** Monday through that day.
* **What it says:** today's changes by person; per project the issues by status (to do, in progress, done), who changed what (with the fields), status changes with who and when, what was
  created and resolved, comments, who has what assigned, and the time logged. Apps and automations are shown as "(app)".
* **Effort is shown for each person and each project.** Each active project has a line "Effort logged here": who logged hours in it, and who was active there (changing or commenting) **without logging any**.
  A section "Effort logged in Jira, against the day" lists every person who was active or logged time, with the hours logged against the project's expected day (8h by default, counting the working days
  that have started), the shortfall or excess, the hours per project, and, when they logged nothing, which projects they were active in. Only time logged in Jira is counted
  (and at DT3 almost nobody logs time in Jira, so today most people show 0 logged). Apps are not counted as people.
* **Approval and posting are as for any report by default:** it waits for a person on the dashboard, and is posted only after approval and only with `--publisher teams`.
* **To publish with no approval at all,** put `require_approval: false` under `publish:`. Every report is then approved automatically (the audit trail says `system:auto-approve`) and posted as soon as it is made,
  daily and weekly. Two things still wait for a person: a report made up more than 6 hours late after the worker was stopped, and a work-record report with unreadable records. The worker's `--check` prints
  `NO APPROVAL NEEDED`, and starting it with `--publisher teams` prints a WARNING naming the reports that post without approval. The re-read-at-approval step below does not apply, since there is no approval click.
* **Approving re-reads Jira, so what goes out is the latest, and never a text you have not read.** On Approve the report is read again. If only the "read at" time changed, the
  fresh report is sent. If anything else changed (someone changed something since you opened it), **nothing is sent**: the waiting report is replaced by the fresh one and you approve it
  again. If Jira cannot be read, nothing is sent and the report stays waiting. Untick "Re-read Jira when I approve" on the dashboard (or use `worklog_approve.py approve ID --no-refresh`)
  to send the version prepared earlier. Only a report still waiting is refreshed; an approved report whose send failed is retried exactly as approved. Work-record reports are not refreshed.
* **Every project, issue and count is a link into Jira** (daily and weekly). A project key opens the project; an issue key opens the issue; a count opens a search for exactly the issues it
  counts: "61 issues" lists those 61 by key, "87 to do" is the project's issues in the To Do status category, "5 open issues" are that person's open ones. The most recent time logged opens
  that worklog. Links only open pages; nothing is changed in Jira. A count over 100 issues stays plain text rather than a link that would show a different list. A Teams message holds about 28 KB,
  so a report over 20,000 characters is made again with shorter lists behind its counts (25 issues, then none): the wording is never cut, and the short links (projects, single issues, status
  counts) always stay.
* **Try it without the schedule:** `uv run python scripts/jira_activity_report.py` prints and saves it (read-only). `run_worklog_worker.py --once --project jira-activity --kind daily --date <day>`
  makes the proposal exactly as the schedule would.
* **Limits:** "progress" is the status each issue is in and what moved, not how finished anything is. It sees only what the account can see. A large count (for example hundreds of changes) can be
  bulk edits, since it counts changes, not effort.

## The Azure DevOps activity report (daily and weekly)

> Out of scope since 2026-10-22: DT3 does not appear to use Azure DevOps. Dormant code, never run on DT3 data.

The Jira activity report's twin, for work tracked in Azure DevOps. It is the same report (`jira_activity.render_activity`), so the two read alike: today, projects with activity, effort logged
against the day, time logged, and what could not be counted. It says "work item" and "Azure DevOps" and has its own links.

**Status: built and tested against a simulated Azure DevOps, NOT yet run against a real organisation** (no organisation or token has been given). Run `scripts/azure_devops_activity_report.py`
first, read what it prints, and compare it with the Azure DevOps boards before putting it on a schedule.

* **Turn it on:** copy `config/projects/azure-devops-activity.yaml.example` into your projects folder, set `AZURE_DEVOPS_ORG_URL` and `AZURE_DEVOPS_PAT` in `.env` (never in chat), and restart
  the worker. The token needs Work Items (Read), and Project and Team (Read) when `projects:` is not listed in the file (it then covers every project the token can see).
* **Progress** is the state each work item is in (grouped by Azure DevOps' own state categories: Proposed is to do, InProgress, Resolved and Complete are done; removed items are left out) and
  the state changes in the period. Revision 1 of a work item is its creation and is not counted as someone's change. A comment in the discussion is counted as a comment.
* **Effort** is **derived**: Azure DevOps keeps one running total of Completed Work per work item, so the hours are worked out from each edit to it. The person is whoever made the edit and
  the day is the day of the edit, which is not necessarily who did the work or when. The report says this under the effort heading. If DT3 uses a time-tracking extension such as 7pace, its own
  worklogs would be the better source.
* **Incomplete reports.** A correction that lowers Completed Work, one edit adding a very large amount (`max_hours_per_edit`), a work item whose history cannot be read, or a project the token cannot
  open are listed under "Not counted: this report is incomplete". Such a report is never posted without a person approving it, even when `require_approval: false`.
* **Links:** a project opens its page and a work item (`#123`) opens the item. Counts are not linked, because a search address that opens exactly the items a count names has not been confirmed
  against a real organisation.
* **Limits:** it cannot say when anyone last recorded time before the period (that would mean reading every work item's history). A project with more than 20,000 work items needs an `area_path`.
  An account that is not a person (a build service has no email address) is shown as "(app)".
* **Approval** works exactly as for the Jira report, including re-reading Azure DevOps when you approve.

## The timesheet activity report (everyone's Excel timesheets, daily and weekly)

> Out of scope since 2026-10-22: the CEO said Excel timesheets are not needed. Dormant code, never run on DT3's OneDrive.

The Jira activity report shows what happened in Jira. This one shows what people **recorded in their Excel timesheets**, which is where DT3's hours are. It is a project file with
`report: timesheet_activity` (see `config/projects/timesheet-activity.yaml.example`), so it has the same schedule, approvers, channel, alerts, approval dashboard and refresh at
approval as the other reports.

* **What it says**, for the day (daily) or Monday through the report day (weekly): for each person the hours logged against the expected day, split by project; each task (the PBI), how
  long, and what they wrote; a day-by-day line in the weekly; hours by project; which tasks are done in Jira; people with no rows or no timesheet; rows with no PBI; and any file or
  row that could not be read (the report is then marked **Incomplete** and is never posted without a person).
* **The project comes from the PBI.** The timesheet has no project column. A PBI that is a Jira ticket (RSA-42) is looked up in Jira, which says its title, its project and whether it is
  done. A key Jira does not know (a typo, or `PBI-48213`) is shown under "no project", never as a made-up project. A layout that does have a project column uses it. If the PBI is a plain
  number, there is no project.
* **Where the timesheets come from is one setting.** `timesheets: folder:` reads a folder on this machine (how it runs today, on one person's file). `timesheets: graph:` reads **each
  person's OneDrive through Microsoft Graph**, signed in as the app itself.
* **Nothing is guessed:** hours are as typed; "recorded", never "worked"; leave is not known, so a person on leave shows as short; a person whose timesheet is not found is named, not
  counted as having recorded nothing.

### Turning on OneDrive (when the permission is granted)

The app registration "DT3 Work-Record Summary Agent" needs the Microsoft Graph **Application** permission **`Files.Read.All`**, with admin consent. It reads `/users/{email}/drive`, which is why
the people are listed by email: the app is not given the permission to list users. Steps, none of which needs code:

1. Create a client secret on the app (Certificates & secrets) and put the three values in `.env`: `GRAPH_APP_CLIENT_ID`, `GRAPH_APP_CLIENT_SECRET`, and `GRAPH_APP_TENANT_ID` (or leave it empty: it
   falls back to `AZURE_TENANT_ID`). Never paste them into chat.
2. In the project file replace `folder:` with a `graph:` block that lists the emails (and the folder inside each OneDrive that holds the timesheet, or leave the folder out to search the whole
   OneDrive for files named like a timesheet).
3. Run the check, which goes step by step and prints counts only: `uv run python scripts/worklog_check_graph.py`. It says whether the secrets are set, whether the app can sign in, and for
   each person whether their OneDrive opens, how many timesheets match, and how many rows and hours it read.
4. Preview the report: `uv run python scripts/timesheet_activity_report.py`. Restart the worker.

**Status:** the OneDrive part is written against Microsoft Graph's documented shapes and tested against a simulated Microsoft tenant. It has **not** been run against DT3's tenant, because the
permission has not been granted. The assumptions that could be wrong are listed in `src/worklog/graph.py`, and the check script confirms each one the first time it runs. The folder source, the
reading of a real timesheet, and the Jira lookup of real tickets have all been run for real.

## Excel timesheets (tried on a real one)

> Out of scope since 2026-10-22 (see the scope note at the top).

The Excel reader has been run on one real DT3 employee timesheet: the monthly timesheet, one sheet per month, with the employee's name in cell D2, a header block
above the table, and one row per working day. Its layout is in `config/timesheets/monthly-employee-timesheet.yaml`. The file itself is not in the repository.

    uv run python scripts/worklog_check_excel.py --file "<the timesheet>.xlsx" --template config/timesheets/monthly-employee-timesheet.yaml

It prints the row count, the name the sheet gives the employee (what goes under `identities: excel:`), the dates, hours per month, and any row it could not read.
It never prints the task text. On the real timesheet it counted 22 rows on 22 distinct weekdays, 176 hours, which is the total the sheet itself shows.

What the real file showed, and what V2 does about it:

* **Dates can come out swapped.** `1/9/2026` typed day-first into an Excel set to month-first becomes 9 January, whenever the day is 12 or less, and the cell looks like a
  normal date. Without a fix, 8 of that sheet's 22 days (64 hours) were silently outside September, with no warning. If the template names the sheet's day-name column
  (`weekday: Day`), V2 settles each such date by the day name: the reading that falls on that weekday is used. If neither reading fits, both fit, or the day name is
  missing, the row is **reported as unreadable** (so the report is marked Incomplete), never guessed. Dates with a day above 12 cannot be swapped and are used as written,
  even if the day name beside them is mistyped.
* **The PBI column is meant to be filled in** with the ticket number from the backlog (DT3's rule; it was empty in the sample). V2 keeps it as the row's ticket and
  **shows it on every report line** (`48213: Fixed the login`). A project can turn on `require_task: true` under `excel:` in its settings file, and the report then adds
  a section, "Excel rows with no ticket number", counting the rows each person left empty. The rows are still counted, and the report is not marked Incomplete: it is
  a note, not an unreadable record. Only Excel rows are checked, because Jira and Azure DevOps entries always belong to a ticket.
* **Which project a ticket belongs to is not worked out yet.** Until then, all of a person's hours count for whichever project lists their file, so someone on two projects
  cannot be split. Ticket numbers from Azure DevOps are numbered across the whole organisation, so a number alone does not say the project. Telling needs a lookup in
  Azure DevOps (the work item's project or area path), which waits for access, or a list of ticket numbers kept by hand in the project file.
* **The sheet has no "when was this filled in".** A row has a date and hours, not a time it was entered. V2 cannot tell a row entered the same day from one filled in at
  month end, so the "added after the daily report" marker cannot work for Excel yet. If people fill the month in at the end, the daily report will show them as recording
  nothing until then, and the weekly report is the more meaningful one.
* **The cells at the top can be wrong** (the sample's "Timesheet Month" cell said August on a September sheet). V2 does not use them; it uses the dates in the rows.

Getting every employee's file to the agent is not built. The plan is a shared SharePoint folder per team that the agent can read, with read access to only that
folder, rather than reading every person's OneDrive. This needs an administrator to approve the permission.

## Jira (tried on DT3's real Jira)

Run on 22 Oct 2026 with a read-only token for one account on `digitalt3.atlassian.net` (Jira Cloud). The connector read the worklogs correctly, and what it found
matters more than that:

* **The connector works on the real system.** It read all 55 worklogs the account can see, from 3 people, with 0 unusable records, and the count matched Jira's own
  search. Confirmed: basic sign-in with an email and API token, the `since` time in milliseconds, paging, the worklog fields, the issue and project lookup.
* **Time tracking is on** site-wide at 8 hours a day and 5 days a week, which matches V2's 8-hour day.
* **Almost nobody logs time in Jira.** Across the 18 projects this account can see there are 55 worklogs ever, by 3 people (216.5 hours): 54 in June 2026 and 1 in
  August 2026, in two projects (CNP and JDP). **None in RSA, and none in the last 70 days.** For most projects the Jira source returns nothing, because there is
  nothing there to read, not because anything is broken.
* **So the Excel timesheets are where DT3's time is recorded.** Jira is worth keeping as a source, but a project's report should not expect it.
* **Checked end to end in shadow mode** on the one project with worklogs: for every person and every day, the connector's totals were identical to Jira's own raw data
  (18 person-days, 184.5 hours, 0 problems). The report's links have the form `.../browse/CNP-113?focusedWorklogId=10140`. A project can list both `jira` and `excel`
  as sources; one trial project did, and the Jira half simply returned nothing because that project has no worklogs.
* **Real data is messier than sample data.** Time is often logged late, in bulk: the "added after the 17:30 report" marker fired on real worklogs. One person had 22 hours
  recorded on a single day, another 12 hours and a 1-minute entry on the same ticket. V2 shows these as recorded ("Recorded a full day: 22h of 8h"); it does not yet flag an
  implausibly long day or label "8h or more" more precisely.
* **A timesheet attached to a project is counted for that project.** The trial attached one employee's timesheet to a project; its hours (which were for other work) were reported
  under it, because a timesheet row has no project. This is the ticket-to-project question again.
* **Not known:** whether worklogs in projects this account cannot browse exist (Jira omits them silently), and whether any team logs time in Tempo (a plug-in that keeps
  worklogs elsewhere). Both are worth asking.

## Rules the agent follows

* **Recorded, not worked.** The report says what people entered. It never says what anyone worked, and it says so at the top.
* **Facts come from code.** Every figure is a sum over records, and every line links to its record. No model writes any of it.
* **A person approves every report.** A report that names who recorded nothing is about individuals. Auto-approval after the
  first report is off unless the project's config turns it on, and the very first report always waits for a person.
* **An unreadable source posts nothing.** A failed read is reported as a failure. It is never turned into "nobody recorded time".
* **Nothing is dropped.** A record whose identity matches nobody on the project is listed in the report as unmatched.
* **The same record read twice counts once.** Records are identified by source and entry id.
* **Extra time never covers another day.** Ten hours on Monday does not make up for six on Tuesday.
* **Leave and non-working days expect nothing**, but anything recorded on them is still shown.

## Not built yet

* **Running Azure DevOps and the OneDrive fetching against DT3's real systems.** Both are built (the Azure DevOps time source and activity report, and the Graph reader for OneDrive) and tested
  against simulated systems, but neither has run against DT3: no Azure DevOps organisation or token has been given, and the Graph permission is pending. Jira has been run on DT3's real Jira,
  and the Excel reader on one real timesheet. The open questions are in the list below.
* **Where leave and public holidays come from.** Today they are listed by hand in the project file. None of the three inputs holds them.
* **Delivery to Teams for real, and approval from cards or a dashboard.** Approving works from the command line and writes to the shadow file. Posting to
  Teams (`--publisher teams`) is wired but has not been tried against the real flow, and approval cards or a dashboard view are not built for V2.
* **Filling the team list automatically** (from Jira project roles, Azure DevOps team members or a roster file, with a person confirming). Today it is typed by hand per project.
* **A supervisor that restarts a killed worker, and log rotation.** Alerts exist (see above), but nothing restarts the worker for you.

## Decisions to confirm with the lead

1. Is DT3's Jira Cloud or Data Center, and is Tempo used? (With Tempo, Jira's own API shows the wrong author.)
2. Does Azure DevOps use a time-tracking extension such as 7pace, or only the Completed Work field?
3. Where do the Excel timesheets live, and do all employees use the same monthly layout? (One real sample is done; more would confirm it.) Do people fill them in daily or at month end?
4. Who sees the report: a manager only, or the project channel?
5. Where does leave and holiday information come from?
6. How is time counted when a person records the same work in two sources?

## Lessons from the P1 review applied from the start

Application or service-account sign-in rather than one person's token; names shown are the ones the sources give, **but the team list itself is still kept by hand** in each project file (see "Not built yet": filling it from Jira, Azure DevOps or a roster is not built, and the P1 review asked to avoid hand-kept lists);
one generic worker rather than one script per project; no temporary test settings left in the config; a separate summary channel
(`publish.target_channel_id`) and a mock publisher for shadow mode; no copy of raw records to a third-party service.
