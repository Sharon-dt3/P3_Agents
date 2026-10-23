# V2 implementation plan: report what each person recorded, from Jira (Azure DevOps and Excel timesheets are out of scope)

> **Scope (decided with the CEO on 2026-10-22): V2 is Jira only.** Excel timesheets are not needed and DT3 does not appear to use Azure DevOps. The code for both is built and tested against simulated systems, but it was never run on DT3 data and nothing loads it unless a project file asks for it. It is kept, not deleted, in case the decision changes. Everything below that mentions them is the original plan, kept for the record.

Status date: 2026-10-21. Branch: `v2-worklog-summary`. Code: `src/worklog/`. Short overview: `docs/V2_WORKLOG_SUMMARY.md`.

This is the working plan. It says what V2 is for, what exists, what is still to build, in what order, what each piece must
prove, what we are waiting on, and what the research found. Task ids are `WLK-nn`, in the style of the CHN and PM ids.

---

## 1. Purpose

V1 of P1 reads a Teams channel to say what people did. **V2 says the same thing from work records**, not from chat. The three
inputs are:

1. **Jira**: the effort an engineer logs against an issue (worklogs).
2. **Azure DevOps**: who did what, for how long, on which day.
3. **Excel timesheets** that DT3 people fill in: each person's hours, dates, and the work they did.

Once deployed to a project, the agent scans **every day and at the end of the week** and says:

* who **recorded** time and who **did not**;
* **what** the people who recorded time did;
* a thorough breakdown, against an **8-hour day**, of who recorded a full day and who did not.

### 1.1 What "done" means

V2 is finished for a project when all of these are true:

| # | Acceptance statement | How it is proven |
|---|---|---|
| A1 | Each of the three real sources feeds the same report for a pilot project | Pilot run (WLK-36) |
| A2 | Every number in a report recomputes from the source records, and every line links to its record | Golden cases + a recompute check (WLK-33) |
| A3 | A person is named as "recorded nothing" only when their sources were all read successfully | Failure tests (done for the mock, repeated per connector) |
| A4 | A source that cannot be read posts nothing and says why | Done in the job; repeated per connector |
| A5 | Nobody sees a report that a person did not approve | Approval gate tests (done) + pilot |
| A6 | The same person is one person across the three systems, and an unknown account is shown, not dropped | Identity tests (WLK-13) |
| A7 | Leave, holidays, part-time days and weekends do not produce false shortfalls | Calendar tests (WLK-14) |
| A8 | One generic worker serves every configured project; no project is hard-coded | Runner test with two projects (WLK-26) |
| A9 | No credentials in the repo or in logs, and no raw records copied to a third party | Secret scan + review (WLK-30, WLK-31) |
| A10 | The pilot's report matches a manual check of the same period to the agreed tolerance | Shadow-mode pilot (WLK-36) |

### 1.2 Not in scope

* Judging performance or productivity. The report states what was recorded, not what was worked.
* Writing, editing or approving time in any source. Every connector is **read-only**.
* Reading Teams chat. That is V1.
* Payroll, billing or invoicing.

---

## 2. Principles

These come from P1, P2 and the other team's review, and are not negotiable without the lead's agreement.

1. **Recorded, not worked.** The report says so at the top.
2. **Facts come from code.** Hours are sums over records. No model writes any figure. A model-written summary, if ever added, is a separate, optional, grounded step (section 8.6).
3. **Every line points to its record.** A link or an id that opens the original entry.
4. **A person approves every report.** The report names individuals, so auto-approval is off unless the lead turns it on for a project.
5. **A failed read is a failure.** It is never turned into "nobody recorded time".
6. **Nothing is silently dropped.** Unmatched identities, unreadable rows and late entries are shown.
7. **Read-only, least privilege, service identity.** No one person's token. Credentials live in a secret store.
8. **No copy of raw records to a third party.** (The Supabase mirror problem in P1.)
9. **One generic worker.** Projects are configuration, not code. (The hard-coded-channel problem in P1.)
10. **No temporary settings left behind.** Config is clean from the first commit.

---

## 3. What exists today (milestone 1, done)

Committed locally on `v2-worklog-summary`; 74 tests; the whole repo passes (725 passed, 2 skipped); lint clean; 13 deliberate
rule-breaking mutations were all caught by a test.

| Id | Piece | File | State |
|---|---|---|---|
| WLK-01 | Work record model (whole minutes, source, identity, day, description, link) | `models.py` | Done |
| WLK-02 | Project settings: people, identities, expected day, working days, leave, schedule, target channel | `config.py` | Done |
| WLK-03 | Hours per person per day and week against the expected day | `hours.py` | Done |
| WLK-04 | Daily and weekly report text, deterministic | `report.py` | Done |
| WLK-05 | Jobs: propose, approve, send once, refresh while pending, stop on a failed source | `job.py` | Done |
| WLK-06 | Source interface, composite, mock source | `sources/` | Done |
| WLK-07 | Preview script (prints only) and a fictional sample project | `scripts/run_worklog_report.py`, `config/projects/sample-project.yaml`, `seed/worklog/` | Done |
| WLK-08 | Overview doc and tests | `docs/V2_WORKLOG_SUMMARY.md`, `tests/worklog/` | Done |

### 3.1 Progress since milestone 1 (built without real access; each item says what it was proven against)

| Id | Piece | State | Proven against |
|---|---|---|---|
| WLK-12 | Record extended: derived or logged, when recorded, task and project key, file version | Done | Tests |
| WLK-15 | Shared HTTP client: retries, rate limits, no secrets or query strings in errors or logs | Done | Tests, including a found-and-fixed leak of query strings by the httpx logger |
| WLK-19 | Excel template reader: per-layout template, decimal or hh:mm hours, merged names, total rows, unreadable rows reported | Done | Workbooks generated in several layouts. **Not yet a real DT3 timesheet** |
| WLK-22 (part) | Report marks derived hours, flags entries added after the daily report, lists unreadable records and says it is incomplete | Done | Tests |
| WLK-16 | Jira connector | Built | A simulated Jira built from the documented shapes. **Not yet a real instance.** `scripts/worklog_check_jira.py` confirms the assumptions listed at the top of `sources/jira.py` |
| WLK-30 (part) | Secret provider reading the environment | Done | Tests. The AWS Secrets Manager provider is still to build |
| WLK-18 (derived method) | Azure DevOps connector: hours inferred from Completed Work edits, labelled derived; corrections, huge edits and unknown times reported | Built | A simulated Azure DevOps. **Not yet a real organisation.** The 7pace route is not built |
| WLK-21 | Project settings carry each source's details; a builder turns them into the project's sources | Done | Tests |
| WLK-25 | Daily and weekly schedules per project timezone; make-up of missed runs after a stop (latest only, never before the ledger existed, late runs never auto-approved) | Done | Tests, including two timezones |
| WLK-26 | Generic worker: every file in `config/projects/` is served, one project that cannot start does not stop the others | Done | Tests. `scripts/run_worklog_worker.py` |
| WLK-28 | Shadow mode, the default: reports go to a local file and nothing is posted | Done | Tests |
| WLK-27 (part) | Approve, reject, list and show commands, and an approval web page (`app/worklog_approvals.py`); named approver and optional approvers list; sending through the write guard; audit trail without report text or addresses | Done | Tests, and the page was run and clicked through against a scratch database. Teams posting is not yet tried against the real flow. Approval cards in Teams are not built |
| WLK-14 (part) | People in different timezones: a timezone per person, each person's records counted toward their own day, a next-day report mode for teams that span timezones with a check on the report time, and labels in the report | Done | Tests, including a New York 9-to-5 that stays one full day, daylight saving, and the Southern Hemisphere. Needs your lead to confirm the next-day timing |
| WLK-29 (part) | Alerts: a run that failed (with its reason), a run that never happened, and a report nobody approved or that was approved and not sent. Announced once each, to a local alert file and, in Teams mode, to a per-project alerts channel. A credential-free `--health` command for a stopped worker | Done | Tests, including grace periods, no false alarm for a project added late, once-only delivery, retries, and that an alert never carries a name, hours or a web address. The supervisor that restarts a killed worker is not built |
| WLK-19 (real timesheet) | The Excel reader run on a real DT3 employee timesheet (monthly, name in a cell, header block above the table). Found that dates Excel read with day and month swapped silently dropped 8 of 22 days; added a `weekday` column rule that settles them and reports what it cannot. A check script prints counts only. Reports now name only the sources a project reads | Done | The real file reads as 22 rows, 22 weekdays, 176 hours, matching the sheet's own total; made-up workbooks with the same quirks are in the tests. One sample only: other employees' layouts are unconfirmed, and OneDrive/SharePoint fetching is not built |
| WLK-19 (ticket column) | The PBI/ticket number on every report line, and an opt-in project setting (`excel.require_task`) that adds a report section listing Excel rows with no ticket number, by person. Not an Incomplete marker | Done | Tests, and run on a scratch copy of the real timesheet with some PBIs filled in. Matching a ticket to a project is NOT built: it needs an Azure DevOps lookup (or a hand-kept list) and the format of the PBI cell is still unconfirmed |
| WLK-11 / WLK-15 (real Jira) | The Jira connector run on DT3's real Jira Cloud with a read-only token | Done | Read all 55 worklogs visible (3 people, 0 unusable), matching Jira's own count; the milliseconds `since` unit is confirmed. Finding: almost no time is logged in Jira (55 worklogs ever, none in RSA, none since 10 Aug), so Jira is a thin source at DT3. Hidden worklogs and Tempo are still unconfirmed |
| WLK-30 (Jira activity) | A Jira activity report: what happened in Jira each day and week (who changed what, status progress, who has what assigned, new and resolved issues, comments, time logged), read-only, scheduled, approved and posted like the other reports | Done | Run on DT3's real Jira (18 projects, today included); tests with a simulated Jira and mutation checks. Not yet posted anywhere real. Built because almost no time is logged in Jira, so the worklog report alone said little |
| WLK-20 / WLK-21 (timesheets for everyone) | A timesheet activity report, daily and weekly, from everyone's Excel timesheets: hours per person per day against the day, by project and PBI, how long, what they wrote, tasks done in Jira (the PBI is looked up in Jira). Reads a local folder now, or each person's OneDrive through Microsoft Graph as the app itself (Files.Read.All, Application) | Built | Run for real on your timesheet, and the Jira lookup run for real on real tickets (scratch copy). The OneDrive read is tested against a simulated tenant only: the permission is not granted yet, so `scripts/worklog_check_graph.py` has not been run. Leave is not known; the project comes only from a Jira key in the PBI |
| WLK-27 (first real post) | A V2 test report was approved and posted to the real teams-agent-test channel through the Power Automate flow on 21 Oct 2026 | Done | A real post. The audit trail shows created, approved and sent two seconds apart. Rendering in Teams: section headings, bullets, nested bullets, bold names and links all render; a single-hash title showed as plain text with the hash, so V2 reports now use a bold title |

Every rule above was also checked by deliberately breaking it and confirming a test fails (over 100 such checks so far; three gaps were found this way and fixed:
the Jira lookback, the escaping of Azure DevOps project names, and the log redaction). A simulated source proves the logic. It cannot prove the real system behaves as documented,
which is why access (WLK-10) and real samples (WLK-11) are still the gate.

Rules already enforced in code and pinned by tests: same record read twice counts once; the same entry id in two sources is two
records; identity matching ignores case and extra spaces and is per source; extra time on one day never covers another day;
leave and non-working days expect nothing but still show what was recorded; a one-off holiday is honoured; a per-person expected
day and a tolerance are honoured; a weekly report covers Monday to the given day.

---

## 4. Architecture

```
  Jira  ─┐                                                  ┌─> Teams summary channel
  Azure ─┼─> source adapters ─> WorkEntry ─> identity ─> hours ─> report text ─> proposal ─> approval gate ─> guarded_send
  DevOps │      (read-only)     (one shape)   (who)      (sums)   (no model)     (audit)     (a person)     (write guard)
  Excel ─┘
                                   ▲                       ▲
                          per-project config        calendar: working days, leave, holidays
                       (people, identities, sources,   expected hours, tolerance, counting rule
                        templates, schedule, channel)

  scheduler (spine) ── daily and weekly, per project time zone, catch-up after a stop ── generic worker
```

Reused from P1 / spine without change: the proposal store, `guarded_send`, the audit log, the scheduler and catch-up, the working-day
calendar, the Teams publisher, the approvals dashboard. New: the three connectors, identity, calendar extras, the generic worker.

### 5. Target layout

```
src/worklog/
  models.py  config.py  hours.py  report.py  job.py              (done)
  identity.py            directory, suggestions, validation
  calendar.py            leave and holiday providers, allocation
  http.py                shared client: timeouts, retry, 429 handling, redacted logging
  secrets.py             secret provider (AWS Secrets Manager; env for local)
  sources/
    base.py  mock.py                                              (done)
    jira.py              Jira Cloud (and Data Center if needed)
    tempo.py             only if DT3 uses Tempo
    azure_devops.py      Analytics / revisions (derived hours)
    sevenpace.py         only if DT3 uses 7pace
    excel.py             template mapper + parser
    sharepoint.py        file discovery and download through Graph
  runner.py              the generic worker
config/projects/*.yaml   one file per project
config/timesheets/*.yaml one file per timesheet layout
schema/worklog_outcome.v1.schema.json   (optional, WLK-23)
tests/worklog/  tests/worklog/fixtures/ (recorded, sanitised API responses and sample timesheets)
```

---

## 6. Research findings

Sources are linked in section 14. Items marked **verify** were not confirmed against the official page, because the page could
not be fetched or the search result was thin. Each is a task input, not a fact to rely on.

### 6.1 Jira

* **A native worklog exists** on every issue: author, `timeSpentSeconds`, `started` (a timestamp with an offset), and a comment
  (Atlassian Document Format in API v3, which must be parsed).
* **Endpoints** (Jira Cloud, REST v3):
  * `GET /rest/api/3/issue/{issue}/worklog`: that issue's worklogs; `startedAfter` / `startedBefore` in milliseconds.
  * `GET /rest/api/3/worklog/updated?since=`: IDs of worklogs created or changed since a time, paged (`lastPage`). Unit of `since`
    (seconds vs milliseconds) must be confirmed on DT3's instance. One community thread reports `since` being ignored. **verify**
  * `POST /rest/api/3/worklog/list`: details for up to **1000** worklog ids per call.
  * `GET /rest/api/3/worklog/deleted?since=`: IDs of deleted worklogs. **verify**
* **There is no author filter.** Filter by `author.accountId` ourselves.
* **Visibility:** worklogs the calling account cannot see are silently omitted. The service account needs project access and the right
  role or group for restricted worklogs, or a person's time will look missing.
* **Time tracking must be enabled** in the project, or the call errors.
* **JQL search is unreliable for completeness** (`worklogDate` problems reported past ~1000 worklogs). Do not build on JQL for the
  full set. Use the worklog endpoints, then look up issue details by id.
* **Worklog records carry an issue id, not the project or title.** To scope to a project and to describe the work, collect the
  distinct issue ids and fetch each issue's key, summary and project. **verify** the bulk way to do that on DT3's version.
* **Tempo changes everything if DT3 uses it.** With Tempo Timesheets on Jira Cloud, Jira's own API shows the author as
  "Tempo Timesheets" and the comment as "time tracking", so the Tempo API must be used for authors, and the two can disagree.
* **Auth (not researched, to confirm with DT3's admin):** Jira Cloud normally uses an API token with an account email, ideally of a
  dedicated service account; Data Center uses a personal access token. Whether OAuth 2.0 can call the worklog endpoints, and the
  exact permission names, are **verify**.

### 6.2 Azure DevOps

* **No native per-day time log.** A work item has **Completed Work** (`Microsoft.VSTS.Scheduling.CompletedWork`), a single running
  total, plus Original Estimate and Remaining Work. Nothing records "2 hours on Tuesday".
* **Three ways to get "who, how long, which day":**
  1. **Revision history** (`_apis/wit/workitems/{id}/revisions` and `/updates`): each edit has old and new values and who changed it.
     Hours added = the difference between consecutive revisions of Completed Work. Attributed to *who edited* and *the day of the edit*,
     not necessarily who worked or on which day. **Derived, lower confidence.**
  2. **Analytics OData** (`WorkItemRevisions`, `WorkItemSnapshot`): exposes `CompletedWork`, `ChangedBy`, `ChangedDate`, `AssignedTo`,
     with organisation-time-zone date keys. `WorkItemSnapshot` is one row per item per day. Daily hours would be the day-over-day
     change. This is our inference from the metadata reference, not a documented recipe: prove it on a real item first. **verify**
  3. **A time-tracking extension**, e.g. **7pace Timetracker**: real per-day worklogs. Its Reporting API is OData-based and returns
     time in **seconds**; the CRUD API lists worklogs in pages of up to 500. Documentation is versioned (Reporting API v3 current).
* **Limit:** once a work item reaches 10,000 revisions it can no longer be updated through REST. Irrelevant to reading, but worth
  knowing if anyone ever writes time through the API.
* **Auth (to confirm):** a personal access token with read scopes for Work Items and Analytics, or a Microsoft Entra service
  principal. **verify**

### 6.3 Excel timesheets

* **Getting the files:** Microsoft Graph `GET /drives/{drive}/items/{item}/content` (or the site form) downloads a file. With an
  application token the least-privileged permission listed is `Files.Read.All`. The response is a redirect to a short-lived download
  link. Narrower scoping through `Sites.Selected` is **verify**. Only items that are files can be downloaded.
* **Not the Graph workbook "range" API:** `usedRange` supports **delegated permissions only**, so a background service cannot use it.
* **Parsing:** read the downloaded bytes with `openpyxl` (`.xlsx` and `.xlsm` only; legacy `.xls` needs another library).
  `data_only=True` returns cached formula results, which exist only if Excel saved the file after calculating.
* **The real risk is layout.** Timesheet files may differ in sheet names, header rows, columns, date formats, units (decimal
  hours or hh:mm), merged cells and total rows. This is solved by a per-layout template, not by guessing.

### 6.4 What the research does not settle

Whether DT3 uses Jira Cloud or Data Center; whether Tempo or 7pace are installed; how many timesheet layouts exist and
where they live; the exact auth and permission names for Jira. These are the decisions in section 10.

---

## 7. Data model changes needed for real sources

`WorkEntry` today: `entry_id, source, identity, work_date, minutes, description, ref`. The real sources need more, added without
breaking the existing tests:

| Field | Why |
|---|---|
| `kind`: `logged` or `derived` | Azure DevOps revision-diff hours are inferred, not logged. The report must mark them. |
| `task_key` and `project_key` (optional) | Group "what they did" by issue or work item, and scope a Jira instance to a project |
| `source_version` (optional) | The Excel file's ETag or last-modified, so a report states which version of a timesheet it used |
| `identity_display` (optional) | The name the source shows, for the unmatched list and for suggesting identity mappings |
| `recorded_at` (optional) | When the entry was created or last edited, to flag **late entries** (work for a day entered after that day's report) |

A new `ProjectConfig` section per source (`jira: {base_url, project_keys, kind}`, `azure_devops: {organization, project, method}`,
`excel: {files: [{site, path, template}]}`), the `counting` rule (section 8.4) and `allocation_minutes_per_day` per person per project.

---

## 8. Design decisions, with the recommended default

### 8.1 Identity: one person across three systems
A hand-reviewed mapping per project (already in the config). Add a bootstrap command that lists users from each source and
proposes matches by email, then a person confirms. Unknown accounts are shown in the report. A renamed or departed person is handled by
editing the mapping, never by guessing.

### 8.2 Expected hours, leave and holidays
Expected day 8h by default, per person overridable (part-time). Working days and one-off holidays per project. **Leave source is
undecided (D6):** none of the three inputs holds it. Options: a maintained file per project, an iCalendar feed, or the HR/leave tool if
one exists. Recommended start: a file the lead maintains, behind an interface so a feed can replace it later.

### 8.3 When the daily report runs, and late entries
People often log time after the day ends. Recommended: the daily report for a day runs at the configured time that evening
(default 17:30 local) and is labelled "as recorded at that time"; the **weekly report refetches the whole week**, so late entries
appear there, and **flags** any entry recorded after its day's report. Optionally a next-morning pass. Decision D8.

### 8.4 Counting when the same work is recorded twice, or on two projects
* **Same hours in two sources** (a person logs in Jira and also in the Excel timesheet): `counting: sum` (default, matches today)
  or `counting: primary_source` where one source per person is authoritative and the others are shown as supporting evidence.
  Recommend asking the lead, because summing would double-count.
* **A person on two projects:** the report for a project judges a person against their **allocation on that project**, not a full 8h.
  An organisation-wide "8 hours in total" view needs entries from all of a person's projects and is a later extension. Decision D7.

### 8.5 Unreadable data
* A source that cannot be read at all: the job posts nothing and reports the failure (done).
* A source that is read but has rows that cannot be understood (an Excel row with a bad date): those rows are listed in an
  "unreadable rows" section, the report is marked incomplete, and it is **not eligible for auto-approval**. Never skipped quietly.

### 8.6 Model use
None in the first release. If the lead wants a short narrative per person, it is a separate step that is shown next to the facts,
checked by the existing grounding kernel (each phrase must come from an entry), and always labelled as drafted. Decision D12.

### 8.7 Where reports go
A separate summary channel per project, set in the config. Shadow mode: the mock publisher writes to a log instead of Teams. The
default audience is a manager or lead, not the whole channel, until the lead says otherwise. Decision D5.

---

## 9. Work plan

Size: S (a day or less), M (a few days), L (about a week or more). Sizes are rough and exist to show order and weight, not dates.
"Blocked by" lists what must exist first.

### Phase A: decisions and access (nothing can be proven on real data without these)

| Id | Task | Output | Blocked by | Size |
|---|---|---|---|---|
| WLK-09 | Get answers to D1 to D12 from the lead | A signed-off decisions table (section 10) | none | S |
| WLK-10 | Get read-only access: a Jira service account and token, an Azure DevOps PAT or service principal, a Graph app registration with access to the timesheet site; store the secrets in the secret store | Working credentials, a note of the exact permissions granted | WLK-09 | M (waiting on admins) |
| WLK-11 | Collect samples: a Jira project with worklogs, Azure DevOps work items with Completed Work (and 7pace data if used), and 3 or more real timesheets with names removed | A fixtures folder and a note of each timesheet layout | WLK-09 | M |

### Phase B: model, identity, calendar

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-12 | Extend `WorkEntry` (section 7); report marks derived entries and flags late entries | Existing 74 tests still pass; new tests for each field | none | S |
| WLK-13 | Identity: directory module, a bootstrap command that proposes mappings from source user lists, config validation | An unmatched account is listed; a duplicate mapping is refused (already); suggestion test on fixtures | WLK-11 | M |
| WLK-14 | Calendar: leave and holiday provider interface, a file provider, per-person allocation, the `counting` rule | No false shortfall for leave, holiday, part-time; double-count case behaves per rule | WLK-09 (D6, D7) | M |

### Phase C: connectors (read-only)

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-15 | Shared HTTP client: timeouts, retry with backoff, respect rate-limit responses, redact secrets in logs, record and replay fixtures in tests | A 429 is retried; a credential never appears in a log line; replay tests run offline | none | M |
| WLK-16 | **Jira connector.** Fetch worklogs updated since a lookback, list their details in batches of 1000, handle deleted ids, look up issue key, summary and project, filter to the project's keys, convert `started` to the project's time zone for `work_date`, parse comment ADF, page everything. Entry id = worklog id; link = the issue URL with the worklog focus | Totals equal a manual count of a real Jira project for a week; a worklog the account cannot see is reported, not ignored; a deleted worklog disappears; time zone edge near midnight is tested | WLK-10, 11, 15 | L |
| WLK-17 | **Tempo variant** (only if D2 says Tempo): read authors and dates from the Tempo API instead | Authors are real people, not "Tempo Timesheets"; counts match | WLK-16 | M |
| WLK-18 | **Azure DevOps connector**, by method chosen in D3. **7pace:** read the Reporting API (seconds to minutes, per user and date). **Derived:** read revisions or Analytics, compute day-over-day Completed Work change, attribute to the editor and day, mark `kind=derived`, clamp negative corrections, handle several edits in a day | A real item's hours match what the team says they logged; derived hours are labelled in the report; a correction does not produce negative time | WLK-10, 11, 15 | L |
| WLK-19 | **Excel template mapper and parser.** A per-layout template (sheet, header row, which columns hold date, person, hours, description, date format, hours format, rows to ignore). Use `openpyxl` read-only with cached values. Entry id = file, sheet and row. Row validation: unreadable rows are collected, never dropped | Each real sample timesheet parses to the totals the sheet itself shows; a bad date is reported as an unreadable row; merged cells, blank rows and total rows are handled | WLK-11 | L |
| WLK-20 | **SharePoint/OneDrive fetch** through Graph with an application token: find the configured files, download, record the file's version for the audit line, handle a file locked or moved | A moved file is a failure, not an empty timesheet; the report states the file version used | WLK-10, 19 | M |
| WLK-21 | Build the composite source from a project's config; one failure fails the read (already) | Two sources, one failing: nothing posted and the failing source is named | WLK-16, 18, 20 | S |

### Phase D: reports and outputs

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-22 | Report v2: sections for unreadable rows, derived entries and late entries; weekly trend against the previous week; a per-person detail; keep every line linked | Golden cases for each new section; still deterministic | WLK-12, 19, 18 | M |
| WLK-23 | (Optional) A versioned **worklog outcome record** with a JSON schema, so another agent can read it the way P2 reads P1's | Schema generated and validated; round trip test | WLK-22 | S |
| WLK-24 | (Optional, only if D12 says yes) A short drafted summary per person, grounded and labelled | Every phrase traces to an entry; an invented phrase is dropped | WLK-22 | M |

### Phase E: running it

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-25 | Scheduler wiring: a daily job at each project's time and a weekly job on its day, per project time zone, with catch-up after a stop using the existing catch-up | A stopped runner makes up the latest missed run; a late run is held for a person | WLK-21 | M |
| WLK-26 | **Generic worker** that reads every file in `config/projects/` and schedules each project; nothing hard-coded | Two projects run from one process; adding a project is only a new file | WLK-25 | M |
| WLK-27 | Delivery: the Teams publisher to the summary channel, an approval path (the existing dashboard and card flow), the audit trail | A report goes from proposal to post only after approval, and the audit shows who | WLK-26 | M |
| WLK-28 | Shadow mode: mock publisher to a log, a separate summary channel in config, a "dry run" flag | A whole day runs with nothing leaving the building | WLK-27 | S |
| WLK-29 | Supervision: process supervisor or service, health check, log rotation, an alert when a scheduled run is missed | A killed runner restarts; a missed run raises an alert | WLK-26 | M |

### Phase F: security and privacy

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-30 | Secret provider backed by AWS Secrets Manager (environment variables for local work); service identity everywhere | No credential in the repo, config or logs; a secret scan of history is clean | WLK-10 | M |
| WLK-31 | Least-privilege review of every scope and role; retention policy for stored reports and proposals; no raw record copy to a third party | A written list of scopes with a reason each; a retention setting | WLK-30 | S |
| WLK-32 | Lead and HR sign-off on who sees reports, the wording, and how people are told | A recorded decision | WLK-09 | S |

### Phase G: verification and rollout

| Id | Task | Acceptance | Blocked by | Size |
|---|---|---|---|---|
| WLK-33 | Golden cases for each source and for every awkward situation (below), plus a recompute check that every figure in a report equals the sum of the entries it cites | All pass; a deliberate break of each rule is caught (as done for milestone 1) | WLK-16, 18, 19 | M |
| WLK-34 | Contract tests against recorded API responses for Jira, Azure DevOps and Graph; a small live smoke test run by hand | Offline CI passes; the smoke test passes on the real tenant | WLK-15 | M |
| WLK-35 | CI and clean-clone verification: lint, the whole test suite, install from a fresh clone | Green on a fresh clone | any | S |
| WLK-36 | **Pilot in shadow mode** on one real project for two weeks: reports go to a log or a private channel and are compared with a manual check of the same days | Agreed tolerance met (to be set with the lead); every discrepancy explained | WLK-27, 28, 33 | L |
| WLK-37 | Onboarding runbook: how to add a project, its people and identities, its timesheet template, its channel | A second project onboarded by someone else using only the runbook | WLK-36 | S |
| WLK-38 | Go-live per project with approval on, then review after a month | Signed off | WLK-36, 37, 32 | S |

### Awkward cases the golden cases must include
A person with no entries; 7h 30m against 8h; 10h recorded on one day and 6h the next; time logged on a weekend, on leave, on a public holiday;
the same worklog read twice; the same hours in Jira and in a timesheet; a person on two projects; an unknown account; a renamed person;
a worklog added days after its date; a worklog deleted after a report; a worklog started at 23:30 in another time zone; a Jira user whose
worklogs the service account cannot see; a timesheet with a bad date, a merged cell, a total row, hh:mm instead of decimal hours; a timesheet
moved or locked; an Azure DevOps edit that reduces Completed Work; several edits in one day; an Azure DevOps edit by someone other than the
assignee; each source failing alone; all sources failing; an empty project; a report rerun after approval.

---

## 10. Decisions to confirm with the lead

| Id | Question | Recommended default | What it changes |
|---|---|---|---|
| D1 | Jira Cloud or Data Center? | Ask. Plan assumes Cloud | Endpoints and auth in WLK-16 |
| D2 | Does DT3 use Tempo Timesheets? | Ask | Whether WLK-17 is needed; whether authors are right |
| D3 | Azure DevOps: a time extension (7pace or other), or only the Completed Work field? | Ask. If only the field, hours are derived and labelled | WLK-18 method and confidence |
| D4 | Excel: how many timesheet layouts (one per person, per team, or one for everyone), where do the files live, what do they look like? Can we have 3 or more anonymised samples? | Per-layout template | WLK-19 and 20 |
| D5 | Who sees the reports? | A manager or lead only, behind approval | Delivery, WLK-27 and 32 |
| D6 | Where do leave and holidays come from? | A file the lead maintains, behind an interface | WLK-14 |
| D7 | Same hours in two sources, and people on several projects? | Ask; default `sum` and per-project allocation | WLK-14 and report wording |
| D8 | When do reports run, and how are late entries treated? | Daily at 17:30 local; weekly refetches the whole week and flags late entries | WLK-25, WLK-22 |
| D9 | What counts as a "full day": exactly 8h, or a tolerance such as 7h 30m? Part-time rules? | 8h, tolerance 0, per-person override | Config, no code |
| D10 | Which project is the pilot? | One with all three sources if possible | WLK-36 |
| D11 | How long are stored reports and proposals kept? | A fixed period set by the lead or HR | WLK-31 |
| D12 | Does anyone want a written narrative per person, or are the facts enough? | Facts only | Whether WLK-24 exists |

---

## 11. Risks

| Risk | Likelihood | Effect | Handling |
|---|---|---|---|
| Azure DevOps hours are derived and wrong about who or when | High if no extension | A person looks short or full wrongly | Label derived hours; get an extension decision (D3); show them separately in the report |
| Timesheet layouts vary or change | High | Parse failures | Templates; unreadable rows are shown; a layout change fails loudly |
| Service account cannot see some Jira worklogs | Medium | A person looks like they recorded nothing | Test against known worklogs; report the visibility rule; get the right role |
| The report is read as a performance judgement | Medium | Damage to trust | "Recorded, not worked" wording; manager-only default; HR sign-off (WLK-32) |
| Late entries make the daily report look wrong | High | Wrong shortfalls | Weekly refetch; flag late entries; label the daily report "as recorded at" |
| Double counting across sources | Medium | Inflated hours | `counting` rule (D7) |
| Identity mismatches | High at first | Wrong person gets the hours | Reviewed mapping; unmatched list; bootstrap suggestions |
| Time zones put a late-evening entry on the wrong day | Medium | Wrong day | Convert in the project's zone; tested at midnight |
| Jira `since` behaves unexpectedly | Medium | Missing changes | Test on the real instance; always refetch a lookback window |
| Credentials leak or one person's token is used | Low if followed | Security incident | Secret store, service identity, secret scan, least privilege |
| The other team changes the repo layout under us | Medium | Merge pain | New folder only; rebase on `main` as in the branch workflow |
| The pilot disagrees with the manual check | Medium | Delay | A shadow period, and every discrepancy is explained before go-live |

---

## 12. Order of work

1. **Now, in parallel:** send the decisions (WLK-09), ask for access and samples (WLK-10, WLK-11), and start what needs neither: WLK-12 (model), WLK-15 (HTTP client), WLK-30 (secret provider).
2. **Jira first** (WLK-16): the cleanest source and the one the lead named first. Then Excel (WLK-19, WLK-20). Azure DevOps last (WLK-18), because its method depends on D3.
3. Identity and calendar (WLK-13, WLK-14) as soon as real source user lists exist.
4. Reports v2, then the runner (WLK-25 to WLK-29).
5. Verification and the pilot (WLK-33 to WLK-36), with shadow mode on.
6. Sign-off, runbook, go-live (WLK-32, WLK-37, WLK-38).

Milestones: **M1** the mock end to end (done). **M2** Jira feeding real reports in shadow mode. **M3** all three sources and identity. **M4** scheduled and supervised. **M5** pilot complete. **M6** live on the first project.

---

## 13. Branch and handover notes

* Work stays on `v2-worklog-summary`, in `src/worklog/`, `tests/worklog/`, `config/projects/`, `config/timesheets/`, `seed/worklog/`, `docs/`.
* Edit shared files minimally (`pyproject.toml` dependencies only) to avoid conflicts with the other team's hardening.
* Open the pull request against `main` after the P1 pull request has merged, or against `channel-summarization-agent-main` before. Check the Commits tab shows only V2.
* Take `spine` from wherever the reusable-components team places it, rather than copying it a third time.

---

## 14. Sources

* Jira Cloud REST v3, issue worklogs: https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-worklogs/
* Jira Cloud REST v3, other operations (worklog list, updated): https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-other-operations/
* Jira worklogDate search problem: https://community.developer.atlassian.com/t/jira-cloud-regression-worklogdate-jql-returns-incorrect-results/102607?page=2
* Tempo and Jira, ways to log time: https://help.tempo.io/kb/latest/different-ways-to-log-time-with-tempo-and-jira
* Azure Boards Analytics metadata reference: https://learn.microsoft.com/en-us/azure/devops/report/analytics/entity-reference-boards
* Azure DevOps work item tracking REST API: https://learn.microsoft.com/en-us/rest/api/azure/devops/wit
* 7pace Timetracker APIs: https://support.7pace.com/hc/en-us/articles/14485971330578-7pace-Timetracker-API-s
* Microsoft Graph, download driveItem content: https://learn.microsoft.com/en-us/graph/api/driveitem-get-content
* Microsoft Graph, Range usedRange (delegated only): https://learn.microsoft.com/it-it/graph/api/range-usedrange?view=graph-rest-1.0
