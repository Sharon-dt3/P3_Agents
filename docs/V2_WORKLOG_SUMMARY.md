# V2: report what each person recorded, from work records

V1 of P1 reads a Teams channel. V2 does the same job (say what people did) from **work records**: Jira worklogs, Azure DevOps
time, and the customer Excel timesheets DT3 keeps. Once attached to a project it runs a scan **every day and at the end of the
week** and says who recorded time, who did not, what the recorded time was spent on, and how each person's recorded hours
compare with a full day (8 hours by default).

Code is in `src/worklog/`, tests in `tests/worklog/`, project settings in `config/projects/`.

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

* **The real connectors.** Jira worklogs, Azure DevOps time and Excel timesheets. Research is done; the open questions are in
  the list below.
* **Where leave and public holidays come from.** Today they are listed by hand in the project file. None of the three inputs holds them.
* **Scheduling.** The jobs are functions; the scheduler wiring (daily, and Friday for the week) is not added.
* **A live runner.** Built generically from the start: it must read every project in `config/projects/`, not one hard-coded project.

## Decisions to confirm with the lead

1. Is DT3's Jira Cloud or Data Center, and is Tempo used? (With Tempo, Jira's own API shows the wrong author.)
2. Does Azure DevOps use a time-tracking extension such as 7pace, or only the Completed Work field?
3. Where do the Excel timesheets live, and what do they look like? Sample files with names removed are needed.
4. Who sees the report: a manager only, or the project channel?
5. Where does leave and holiday information come from?
6. How is time counted when a person records the same work in two sources?

## Lessons from the P1 review applied from the start

Application or service-account sign-in rather than one person's token; names taken from the sources rather than hand-kept ID lists;
one generic worker rather than one script per project; no temporary test settings left in the config; a separate summary channel
(`publish.target_channel_id`) and a mock publisher for shadow mode; no copy of raw records to a third-party service.
