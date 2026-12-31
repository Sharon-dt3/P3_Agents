# V2 problem statement: what people did and what they recorded, from Jira

Status date: 2026-10-23. Scope decided with the CEO on 2026-10-22: **Jira only.** Excel timesheets are not needed, and DT3 does not appear to use Azure DevOps.

## Context

DT3 needs to know what people did each day and each week, and whether they recorded their work, for managers and project channels. Version 1 (P1) answers this by reading Teams channels. Version 2 (V2) answers it from Jira, where the work is actually tracked.

## The problem

Channel summarisation only knows what people choose to write in a channel. It cannot say who did not update, how much time anyone recorded, or whether a post is true. DT3's real work is tracked in Jira: issues are created, edited, moved and assigned there, and people can log time against them. Nobody could see across all of it at once, so "who is working on what, and who recorded their time today?" could not be answered reliably.

## Why channel summarisation is not enough

| | Channel summarisation (V1) | Jira work-record reporting (V2) |
|---|---|---|
| Source | Free-text posts in a channel | Jira issues, their change history, comments and work logs |
| Depends on | People writing updates, and a model sorting signal from noise | Records people already make while they work |
| Who is missing? | Hard to say: silence could mean no update or no work | Clear: people active in Jira and people who logged time, against an 8-hour day |
| Effort | None | Time logged per person, per project, per day |
| Accuracy | A model interprets informal text | Counts come from code; no model writes a figure |
| Evidence | Quotes from the chat | Every project, issue and count links to Jira |
| Wording | "Updates posted" | "Recorded" and "changed", never "worked" |

## What V2 delivers

- A daily report (17:30, working days) and a weekly report (Friday 17:45) in Teams, for every project the Jira account can see.
- Who changed what, how work moved between statuses, who has what assigned, and the effort logged by each person against the working day.
- Links from every project, issue and count back to Jira.
- Nothing is posted that cannot be checked: anything it could not read stops the report, and a run that is incomplete waits for a person (changed 31 December 2026: where a project needs no approval it is posted, saying what is missing).

## What it cannot do

- **It cannot measure effort that was never logged.** DT3 logs almost no time in Jira: the most recent work log on a visible project was on 2026-10-23 (RSA-136), and before that on 2026-08-11. Until people log time in Jira ("Log work" on an issue), the effort lines read "0m logged". That is how DT3 uses Jira today, not a defect; if hours are wanted, someone has to ask people to log them.
- **It sees only what the Jira account can see.** A project the account cannot browse does not appear.
- **It does not measure how finished anything is.** Progress is the status each issue is in and what moved.
- **Counts of changes are not effort.** One person's 200 edits can be a bulk edit.

## Out of scope (decided 2026-10-22)

- Excel timesheets, and reading them from OneDrive through Microsoft Graph.
- Azure DevOps.

The Excel reader, the OneDrive reader and the older Azure DevOps time source exist and are tested against simulated systems, but were never run on DT3 data and are not loaded by the live worker. They are kept in case the decision changes. The Azure DevOps activity report was removed on 2026-10-23.

## Open questions

1. Does DT3 log time in Jira at all, or in an add-on such as Tempo? (With Tempo, Jira's own work log would be empty.)
2. Is there any Jira project the reporting account cannot see that should be included?
3. Will the CEO or the lead ask people to log time in Jira, so the effort section has hours to show?
