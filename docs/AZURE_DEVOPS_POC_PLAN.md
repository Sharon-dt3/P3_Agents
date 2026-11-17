# Azure DevOps proof of concept: six-week plan

Status: draft for review. Branch `v2-azure-devops-poc`.

## Why this exists

The manager asked for a proof of concept to show a client before the end of November: a free Azure DevOps organisation (up to five users) loaded with sample code and work items, a six-week sprint plan with effort estimates, and the work summarizer reading it and posting its report to Teams by Friday 20 November 2026. The Jira version of the summarizer stays a separate deliverable. This plan is the sample project: "Field Service Portal", a web app that a facilities maintenance company uses to dispatch service jobs to its technicians. The company, people and work are invented, and no client data is used.

## How it maps onto Azure DevOps

- **Process:** Agile. An Epic holds User Stories and a User Story holds Tasks.
- **User Story:** carries Story Points.
- **Task:** carries Original Estimate and, as work happens, Remaining Work and Completed Work (hours). The summarizer reads Completed Work, so the plan is built so that tasks have those fields.
- **Iteration paths:** `Sprint 1` to `Sprint 6`, one week each, Monday to Friday.
- **People:** five people with fictional names. Each maps to one real Azure DevOps account when the organisation exists; the accounts' display names can be set to these names (see the open decisions).

| Person | Role | Focus |
|---|---|---|
| Sharon Silva | Technical lead | pipeline, reviews, architecture, release |
| Esandu Obadaarachchi | Front-end developer | web screens and integrations |
| Jayanth Yogeswaran | Back-end developer | data, services and business rules |
| Chanumi Dewanga | Quality engineer | quality approach, checks and regression |
| Chamod Wanigasekara | Business analyst and designer | screens, wording and acceptance criteria |

Capacity is 40 hours per person per week, a full working week (200 h for the team). Every task hour is recorded against a task in Azure DevOps.

## The six sprints

| Sprint | Dates | Goal | Stories | Points | Hours | Load |
|---|---|---|---|---|---|---|
| 1 | 2026-11-09 to 2026-11-13 | Foundation: the app builds, people can sign in, the scope is agreed | 3 | 16 | 200 | 100% |
| 2 | 2026-11-16 to 2026-11-20 | Jobs can be created, listed and annotated; a preview build for the manager's review | 4 | 21 | 200 | 100% |
| 3 | 2026-11-23 to 2026-11-27 | Jobs are assigned and move through statuses with an audit trail; client walkthrough rehearsal | 4 | 24 | 200 | 100% |
| 4 | 2026-11-30 to 2026-12-04 | People are told: email on assignment, Teams message on status change | 4 | 21 | 200 | 100% |
| 5 | 2026-12-07 to 2026-12-11 | A manager's dashboard, CSV export, performance at realistic volume | 4 | 19 | 200 | 100% |
| 6 | 2026-12-14 to 2026-12-18 | Fixes from client feedback and the handover pack (lighter on purpose) | 2 | 13 | 100 | 50% |
| **Total** | 2026-11-09 to 2026-12-18 | | 21 | **114** | **1100** | |

Sprint 6 is lighter on purpose: it holds the fixes from the client's feedback and the handover.

Hours by person (original estimates):

| Sprint | Sharon Silva | Esandu Obadaarachchi | Jayanth Yogeswaran | Chanumi Dewanga | Chamod Wanigasekara | Team |
|---|---|---|---|---|---|---|
| 1 | 40 | 40 | 40 | 40 | 40 | 200 |
| 2 | 40 | 40 | 40 | 40 | 40 | 200 |
| 3 | 40 | 40 | 40 | 40 | 40 | 200 |
| 4 | 40 | 40 | 40 | 40 | 40 | 200 |
| 5 | 40 | 40 | 40 | 40 | 40 | 200 |
| 6 | 20 | 20 | 20 | 20 | 20 | 100 |

Every person is planned at exactly 40 h in sprints 1 to 5 and 20 h in sprint 6. That is simple to read, and it is a planning figure, not a promise.

## What the loaded history looks like

The summarizer works out time from when each edit to Completed Work happened, so a week of history needs edits dated on different days. The loader will create sprint 1 (9 to 13 November) as finished work, with Completed Work recorded in half-hour pieces across the days of the sprint. A finished task's Completed Work ends exactly equal to its estimate, and the loader checks that before it writes anything. Sprint 2 (this week, 16 to 20 November) is in progress. Back-dating needs the "bypass rules" permission on the organisation; it was tested on the real organisation and works.

## Sprint details

### Sprint 1: 2026-11-09 to 2026-11-13
Goal: Foundation: the app builds, people can sign in, the scope is agreed.

**US1. As a developer, I can build and run the app from a clean clone** (Foundation and access; 5 points; 66 h)

Acceptance criteria: A new developer clones the repository, runs one command and has the app and database running locally. Every pull request runs the build and the automated checks, and a failing check blocks the merge.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Set up the repository and branch policy | Sharon Silva | 6 |
| Create the automated build and checks pipeline | Sharon Silva | 13 |
| Scaffold the web app and the API | Esandu Obadaarachchi | 18 |
| Set up the database and its migrations | Jayanth Yogeswaran | 14 |
| Set up the staging environment | Chanumi Dewanga | 15 |

**US2. As a user, I can sign in with my work account** (Foundation and access; 8 points; 60 h)

Acceptance criteria: A user signs in with their work account and is signed out after 30 minutes of inactivity. Administrators, dispatchers and technicians each see only the screens their role allows.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the sign-in screens | Chamod Wanigasekara | 11 |
| Build sign-in and sessions | Esandu Obadaarachchi | 22 |
| Build the role model: administrator, dispatcher, technician | Jayanth Yogeswaran | 13 |
| Verify sign-in, sign-out and session expiry | Chanumi Dewanga | 14 |

**US3. As a team, we agree what the first release contains and how quality is checked** (Foundation and access; 3 points; 74 h)

Acceptance criteria: Every story for sprints 1 to 3 has written acceptance criteria that the whole team has read. The quality approach says what is checked before a story can be closed.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write acceptance criteria for sprints 1 to 3 | Chamod Wanigasekara | 18 |
| Write the glossary and data dictionary | Chamod Wanigasekara | 11 |
| Agree the plan with the lead | Sharon Silva | 5 |
| Write the quality assurance approach | Chanumi Dewanga | 11 |
| Write the security baseline checklist | Sharon Silva | 9 |
| Write the code review guidelines | Sharon Silva | 7 |
| Build the seed data tooling | Jayanth Yogeswaran | 13 |

### Sprint 2: 2026-11-16 to 2026-11-20
Goal: Jobs can be created, listed and annotated; a preview build for the manager's review.

**US4. As a dispatcher, I can create a service job** (Service jobs; 8 points; 55 h)

Acceptance criteria: A dispatcher enters customer, site address, job type, priority and a description. A job cannot be saved without customer, site and job type. Saving gives the job a reference such as JOB-1042.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the job form | Chamod Wanigasekara | 11 |
| Build the create-job API | Esandu Obadaarachchi | 18 |
| Build the job table and validation | Jayanth Yogeswaran | 15 |
| Verify job creation, including invalid and duplicate entries | Chanumi Dewanga | 11 |

**US5. As a dispatcher, I can see and filter a list of jobs** (Service jobs; 5 points; 54 h)

Acceptance criteria: Dispatchers see jobs in a table with reference, customer, site, status and priority. They can filter by status, priority and date, and search by customer or reference. Results load in under two seconds for 500 jobs.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the job list | Chamod Wanigasekara | 7 |
| Build the list and filter screen | Esandu Obadaarachchi | 22 |
| Build search and paging in the API | Jayanth Yogeswaran | 14 |
| Verify the list, filters and paging with 500 jobs | Chanumi Dewanga | 11 |

**US6. As a technician, I can attach photos and notes to a job** (Service jobs; 5 points; 33 h)

Acceptance criteria: A technician can add up to five photos (10 MB each) and free-text notes to a job. Each attachment shows who added it and when, and can be removed by that person or an administrator.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the rules for notes and photos | Chamod Wanigasekara | 11 |
| Build attachment storage | Jayanth Yogeswaran | 11 |
| Verify photo and note uploads, size limits and removal | Chanumi Dewanga | 11 |

**US7. As the manager, I can review a working preview build** (Service jobs; 3 points; 58 h)

Acceptance criteria: The manager can use a working build with sign-in, job creation, the job list and attachments. A written walkthrough lists what to click and what to expect.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Prepare the client preview build | Sharon Silva | 18 |
| Review and merge the sprint's work | Sharon Silva | 15 |
| Record the storage decision | Sharon Silva | 7 |
| Check existing features still work before the preview | Chanumi Dewanga | 7 |
| Write the preview walkthrough script | Chamod Wanigasekara | 11 |

### Sprint 3: 2026-11-23 to 2026-11-27
Goal: Jobs are assigned and move through statuses with an audit trail; client walkthrough rehearsal.

**US8. As a dispatcher, I can assign a job to a technician** (Assignment and workflow; 8 points; 66 h)

Acceptance criteria: A dispatcher assigns an open job to one technician and can reassign it. The technician sees the job in their own list, and unassigned jobs are clearly marked.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the assignment rules | Chamod Wanigasekara | 11 |
| Build the assignment screen | Esandu Obadaarachchi | 22 |
| Build the assignment API and rules | Jayanth Yogeswaran | 18 |
| Verify assignment, reassignment and unassigned jobs | Chanumi Dewanga | 15 |

**US9. As a technician, I can update a job's status** (Assignment and workflow; 8 points; 65 h)

Acceptance criteria: A technician moves a job through New, Assigned, In progress, On hold and Completed. A move that skips a status is refused with a clear message, and On hold needs a reason.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Define the statuses and their meaning | Chamod Wanigasekara | 11 |
| Build the status screen | Esandu Obadaarachchi | 18 |
| Build the status state machine | Jayanth Yogeswaran | 22 |
| Verify every allowed and refused status change | Chanumi Dewanga | 14 |

**US10. As a manager, I can see who changed a job and when** (Assignment and workflow; 5 points; 43 h)

Acceptance criteria: Every change to a job (created, assigned, status, notes) is recorded with who made it, what changed and when. A manager can read the history of any job, and records cannot be edited.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build the audit log | Sharon Silva | 25 |
| Write the audit report wording | Chamod Wanigasekara | 7 |
| Verify the audit log records who, what and when | Chanumi Dewanga | 11 |

**US11. As the team, we rehearse the client walkthrough and review the sprint** (Assignment and workflow; 3 points; 26 h)

Acceptance criteria: The team walks through the client scenario from start to finish, lists what must change and updates the user guide.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Run the sprint review and rehearsal | Sharon Silva | 15 |
| Update the user guide | Chamod Wanigasekara | 11 |

### Sprint 4: 2026-11-30 to 2026-12-04
Goal: People are told: email on assignment, Teams message on status change.

**US12. As a technician, I get an email when a job is assigned to me** (Notifications; 5 points; 62 h)

Acceptance criteria: A technician receives an email within a minute of a job being assigned to them, with the job reference, site and priority. They can switch these emails off in their settings.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the email wording | Chamod Wanigasekara | 11 |
| Build the email service | Jayanth Yogeswaran | 22 |
| Build the notification preferences screen | Esandu Obadaarachchi | 18 |
| Verify email delivery, wording and opt-out | Chanumi Dewanga | 11 |

**US13. As a dispatcher, I get a Teams message when a job's status changes** (Notifications; 8 points; 77 h)

Acceptance criteria: When a job's status changes, the dispatcher's Teams channel receives one message with the job reference, the old and new status and who changed it. If Teams is unavailable the message is retried and the failure is recorded.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the Teams integration | Sharon Silva | 11 |
| Build the Teams message sender | Esandu Obadaarachchi | 22 |
| Build retries and failure handling | Jayanth Yogeswaran | 18 |
| Verify Teams messages, retries and failures | Chanumi Dewanga | 15 |
| Write the message templates | Chamod Wanigasekara | 11 |

**US14. As a user, I can set which notifications I get and when** (Notifications; 5 points; 33 h)

Acceptance criteria: Each user chooses which notifications they receive and sets quiet hours, for example 20:00 to 07:00. Messages held during quiet hours are sent when they end.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build notification settings and quiet hours | Sharon Silva | 15 |
| Write the settings wording | Chamod Wanigasekara | 11 |
| Verify notification settings and quiet hours | Chanumi Dewanga | 7 |

**US15. As the team, we harden the notifications sprint** (Notifications; 3 points; 28 h)

Acceptance criteria: Everything from sprint 4 is reviewed and merged, the user guide matches the notifications, and the features from earlier sprints are checked again.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Review and merge the sprint's work | Sharon Silva | 14 |
| Update the user guide | Chamod Wanigasekara | 7 |
| Check the earlier sprints' features still work | Chanumi Dewanga | 7 |

### Sprint 5: 2026-12-07 to 2026-12-11
Goal: A manager's dashboard, CSV export, performance at realistic volume.

**US16. As a manager, I can see jobs by status on a dashboard** (Reporting and quality; 8 points; 70 h)

Acceptance criteria: A manager sees open jobs by status and priority, and jobs completed per week for the last eight weeks. Every figure matches the job list.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the dashboard | Chamod Wanigasekara | 15 |
| Build the dashboard charts | Esandu Obadaarachchi | 22 |
| Build the summary queries | Jayanth Yogeswaran | 18 |
| Verify dashboard figures against the job list | Chanumi Dewanga | 15 |

**US17. As a manager, I can export jobs to CSV** (Reporting and quality; 3 points; 43 h)

Acceptance criteria: A manager exports the filtered job list to CSV with reference, customer, site, status, priority, assignee and dates. Names with commas or accents open correctly in Excel.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build the export screen | Esandu Obadaarachchi | 11 |
| Build empty states and error messages | Esandu Obadaarachchi | 7 |
| Build the export API | Jayanth Yogeswaran | 11 |
| Verify the CSV export columns and special characters | Chanumi Dewanga | 7 |
| Write the export field list | Chamod Wanigasekara | 7 |

**US18. As the team, we check performance at a realistic number of jobs** (Reporting and quality; 5 points; 40 h)

Acceptance criteria: With 5,000 jobs the list opens in under three seconds and the dashboard in under five. The slow queries are found and fixed.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Find and fix the slow queries | Jayanth Yogeswaran | 11 |
| Set up the load measurement | Sharon Silva | 18 |
| Measure response times at 5,000 jobs | Chanumi Dewanga | 11 |

**US19. As the team, we prepare a release candidate** (Reporting and quality; 3 points; 47 h)

Acceptance criteria: The release candidate meets every acceptance criterion from sprints 1 to 5, and a user guide explains each screen.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Review and merge the sprint's work | Sharon Silva | 22 |
| Check the release candidate against the acceptance criteria | Chanumi Dewanga | 7 |
| Write the user guide | Chamod Wanigasekara | 18 |

### Sprint 6: 2026-12-14 to 2026-12-18
Goal: Fixes from client feedback and the handover pack (lighter on purpose).

**US20. As the client, my feedback from the walkthrough is fixed** (Handover; 8 points; 41 h)

Acceptance criteria: Each point of client feedback from the walkthrough is fixed, or has a written reason why it is not.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Fix the feedback items: screens | Esandu Obadaarachchi | 15 |
| Fix the feedback items: services | Jayanth Yogeswaran | 15 |
| Verify the fixes with the client's own examples | Chanumi Dewanga | 11 |

**US21. As the client, I get a handover pack** (Handover; 5 points; 59 h)

Acceptance criteria: The client receives a runbook (how to deploy, back up and restore), the user guide, training notes and the quality report.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the runbook | Sharon Silva | 11 |
| Final review | Sharon Silva | 9 |
| Write the handover and training notes | Chamod Wanigasekara | 20 |
| Write the quality report | Chanumi Dewanga | 9 |
| Tidy up the code: screens | Esandu Obadaarachchi | 5 |
| Tidy up the code: services | Jayanth Yogeswaran | 5 |


## Open decisions

1. **Accounts.** Free Azure DevOps allows five users, each a Microsoft account. Only one personal Outlook account is planned so far. The other four people need accounts, or the plan uses fewer people. Each account's display name should be set to the name above so that "Assigned To" reads properly.
2. **Dates.** The plan runs 9 November to 18 December so that sprint 1 is history and the review week is live. If the manager wants it to start on 16 November, every date moves a week and there is less history to show.
3. **Product.** "Field Service Portal" is invented. If the client works in a particular field, the titles can be reworded without changing the numbers.
4. **Estimates.** They are whole hours, set so each person is at full planned capacity. They are not drawn from any real project.

## Totals

21 user stories, 114 story points, 1100 hours of original estimate across 84 tasks.
