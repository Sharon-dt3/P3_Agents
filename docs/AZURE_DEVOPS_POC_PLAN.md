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
| Priya Nair | Technical lead | pipeline, reviews, architecture, release |
| Daniel Okafor | Front-end developer | web screens and integrations |
| Mei Lin Chen | Back-end developer | data, services and business rules |
| Sofia Almeida | Quality engineer | quality approach, checks and regression |
| Arjun Mehta | Business analyst and designer | screens, wording and acceptance criteria |

Capacity is 22 productive hours per person per week (110 h for the team), which leaves room for meetings and interruptions.

## The six sprints

| Sprint | Dates | Goal | Stories | Points | Hours | Load |
|---|---|---|---|---|---|---|
| 1 | 2026-11-09 to 2026-11-13 | Foundation: the app builds, people can sign in, the scope is agreed | 3 | 16 | 110 | 100% |
| 2 | 2026-11-16 to 2026-11-20 | Jobs can be created, listed and annotated; a preview build for the manager's review | 4 | 21 | 110 | 100% |
| 3 | 2026-11-23 to 2026-11-27 | Jobs are assigned and move through statuses with an audit trail; client walkthrough rehearsal | 4 | 24 | 110 | 100% |
| 4 | 2026-11-30 to 2026-12-04 | People are told: email on assignment, Teams message on status change | 4 | 21 | 110 | 100% |
| 5 | 2026-12-07 to 2026-12-11 | A manager's dashboard, CSV export, performance at realistic volume | 4 | 19 | 110 | 100% |
| 6 | 2026-12-14 to 2026-12-18 | Fixes from client feedback and the handover pack (lighter on purpose) | 2 | 13 | 55 | 50% |
| **Total** | 2026-11-09 to 2026-12-18 | | 21 | **114** | **605** | |

Sprint 6 is lighter on purpose: it holds the fixes from the client's feedback and the handover.

Hours by person (original estimates):

| Sprint | Priya Nair | Daniel Okafor | Mei Lin Chen | Sofia Almeida | Arjun Mehta | Team |
|---|---|---|---|---|---|---|
| 1 | 22 | 22 | 22 | 22 | 22 | 110 |
| 2 | 22 | 22 | 22 | 22 | 22 | 110 |
| 3 | 22 | 22 | 22 | 22 | 22 | 110 |
| 4 | 22 | 22 | 22 | 22 | 22 | 110 |
| 5 | 22 | 22 | 22 | 22 | 22 | 110 |
| 6 | 11 | 11 | 11 | 11 | 11 | 55 |

Every person is planned at exactly 22 h in sprints 1 to 5 and 11 h in sprint 6. That is simple to read, and it is a planning figure, not a promise.

## What the loaded history looks like

The summarizer works out time from when each edit to Completed Work happened, so a week of history needs edits dated on different days. The loader will create sprint 1 (9 to 13 November) as finished work, with Completed Work recorded on each day and totals close to, but not exactly, the estimates. Sprint 2 (this week, 16 to 20 November) is in progress. Back-dating needs the "bypass rules" permission on the organisation; that is untested until the organisation exists. If it is refused, the fallback is to record real edits each day this week and demonstrate on Friday.

## Sprint details

### Sprint 1: 2026-11-09 to 2026-11-13
Goal: Foundation: the app builds, people can sign in, the scope is agreed.

**US1. As a developer, I can build and run the app from a clean clone** (Foundation and access; 5 points; 36 h)

Acceptance criteria: A new developer clones the repository, runs one command and has the app and database running locally. Every pull request runs the build and the automated checks, and a failing check blocks the merge.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Set up the repository and branch policy | Priya Nair | 3 |
| Create the automated build and checks pipeline | Priya Nair | 7 |
| Scaffold the web app and the API | Daniel Okafor | 10 |
| Set up the database and its migrations | Mei Lin Chen | 8 |
| Set up the staging environment | Sofia Almeida | 8 |

**US2. As a user, I can sign in with my work account** (Foundation and access; 8 points; 33 h)

Acceptance criteria: A user signs in with their work account and is signed out after 30 minutes of inactivity. Administrators, dispatchers and technicians each see only the screens their role allows.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the sign-in screens | Arjun Mehta | 6 |
| Build sign-in and sessions | Daniel Okafor | 12 |
| Build the role model: administrator, dispatcher, technician | Mei Lin Chen | 7 |
| Verify sign-in, sign-out and session expiry | Sofia Almeida | 8 |

**US3. As a team, we agree what the first release contains and how quality is checked** (Foundation and access; 3 points; 41 h)

Acceptance criteria: Every story for sprints 1 to 3 has written acceptance criteria that the whole team has read. The quality approach says what is checked before a story can be closed.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write acceptance criteria for sprints 1 to 3 | Arjun Mehta | 10 |
| Write the glossary and data dictionary | Arjun Mehta | 6 |
| Agree the plan with the lead | Priya Nair | 3 |
| Write the quality assurance approach | Sofia Almeida | 6 |
| Write the security baseline checklist | Priya Nair | 5 |
| Write the code review guidelines | Priya Nair | 4 |
| Build the seed data tooling | Mei Lin Chen | 7 |

### Sprint 2: 2026-11-16 to 2026-11-20
Goal: Jobs can be created, listed and annotated; a preview build for the manager's review.

**US4. As a dispatcher, I can create a service job** (Service jobs; 8 points; 30 h)

Acceptance criteria: A dispatcher enters customer, site address, job type, priority and a description. A job cannot be saved without customer, site and job type. Saving gives the job a reference such as JOB-1042.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the job form | Arjun Mehta | 6 |
| Build the create-job API | Daniel Okafor | 10 |
| Build the job table and validation | Mei Lin Chen | 8 |
| Verify job creation, including invalid and duplicate entries | Sofia Almeida | 6 |

**US5. As a dispatcher, I can see and filter a list of jobs** (Service jobs; 5 points; 30 h)

Acceptance criteria: Dispatchers see jobs in a table with reference, customer, site, status and priority. They can filter by status, priority and date, and search by customer or reference. Results load in under two seconds for 500 jobs.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the job list | Arjun Mehta | 4 |
| Build the list and filter screen | Daniel Okafor | 12 |
| Build search and paging in the API | Mei Lin Chen | 8 |
| Verify the list, filters and paging with 500 jobs | Sofia Almeida | 6 |

**US6. As a technician, I can attach photos and notes to a job** (Service jobs; 5 points; 18 h)

Acceptance criteria: A technician can add up to five photos (10 MB each) and free-text notes to a job. Each attachment shows who added it and when, and can be removed by that person or an administrator.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the rules for notes and photos | Arjun Mehta | 6 |
| Build attachment storage | Mei Lin Chen | 6 |
| Verify photo and note uploads, size limits and removal | Sofia Almeida | 6 |

**US7. As the manager, I can review a working preview build** (Service jobs; 3 points; 32 h)

Acceptance criteria: The manager can use a working build with sign-in, job creation, the job list and attachments. A written walkthrough lists what to click and what to expect.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Prepare the client preview build | Priya Nair | 10 |
| Review and merge the sprint's work | Priya Nair | 8 |
| Record the storage decision | Priya Nair | 4 |
| Check existing features still work before the preview | Sofia Almeida | 4 |
| Write the preview walkthrough script | Arjun Mehta | 6 |

### Sprint 3: 2026-11-23 to 2026-11-27
Goal: Jobs are assigned and move through statuses with an audit trail; client walkthrough rehearsal.

**US8. As a dispatcher, I can assign a job to a technician** (Assignment and workflow; 8 points; 36 h)

Acceptance criteria: A dispatcher assigns an open job to one technician and can reassign it. The technician sees the job in their own list, and unassigned jobs are clearly marked.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the assignment rules | Arjun Mehta | 6 |
| Build the assignment screen | Daniel Okafor | 12 |
| Build the assignment API and rules | Mei Lin Chen | 10 |
| Verify assignment, reassignment and unassigned jobs | Sofia Almeida | 8 |

**US9. As a technician, I can update a job's status** (Assignment and workflow; 8 points; 36 h)

Acceptance criteria: A technician moves a job through New, Assigned, In progress, On hold and Completed. A move that skips a status is refused with a clear message, and On hold needs a reason.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Define the statuses and their meaning | Arjun Mehta | 6 |
| Build the status screen | Daniel Okafor | 10 |
| Build the status state machine | Mei Lin Chen | 12 |
| Verify every allowed and refused status change | Sofia Almeida | 8 |

**US10. As a manager, I can see who changed a job and when** (Assignment and workflow; 5 points; 24 h)

Acceptance criteria: Every change to a job (created, assigned, status, notes) is recorded with who made it, what changed and when. A manager can read the history of any job, and records cannot be edited.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build the audit log | Priya Nair | 14 |
| Write the audit report wording | Arjun Mehta | 4 |
| Verify the audit log records who, what and when | Sofia Almeida | 6 |

**US11. As the team, we rehearse the client walkthrough and review the sprint** (Assignment and workflow; 3 points; 14 h)

Acceptance criteria: The team walks through the client scenario from start to finish, lists what must change and updates the user guide.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Run the sprint review and rehearsal | Priya Nair | 8 |
| Update the user guide | Arjun Mehta | 6 |

### Sprint 4: 2026-11-30 to 2026-12-04
Goal: People are told: email on assignment, Teams message on status change.

**US12. As a technician, I get an email when a job is assigned to me** (Notifications; 5 points; 34 h)

Acceptance criteria: A technician receives an email within a minute of a job being assigned to them, with the job reference, site and priority. They can switch these emails off in their settings.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the email wording | Arjun Mehta | 6 |
| Build the email service | Mei Lin Chen | 12 |
| Build the notification preferences screen | Daniel Okafor | 10 |
| Verify email delivery, wording and opt-out | Sofia Almeida | 6 |

**US13. As a dispatcher, I get a Teams message when a job's status changes** (Notifications; 8 points; 42 h)

Acceptance criteria: When a job's status changes, the dispatcher's Teams channel receives one message with the job reference, the old and new status and who changed it. If Teams is unavailable the message is retried and the failure is recorded.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the Teams integration | Priya Nair | 6 |
| Build the Teams message sender | Daniel Okafor | 12 |
| Build retries and failure handling | Mei Lin Chen | 10 |
| Verify Teams messages, retries and failures | Sofia Almeida | 8 |
| Write the message templates | Arjun Mehta | 6 |

**US14. As a user, I can set which notifications I get and when** (Notifications; 5 points; 18 h)

Acceptance criteria: Each user chooses which notifications they receive and sets quiet hours, for example 20:00 to 07:00. Messages held during quiet hours are sent when they end.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build notification settings and quiet hours | Priya Nair | 8 |
| Write the settings wording | Arjun Mehta | 6 |
| Verify notification settings and quiet hours | Sofia Almeida | 4 |

**US15. As the team, we harden the notifications sprint** (Notifications; 3 points; 16 h)

Acceptance criteria: Everything from sprint 4 is reviewed and merged, the user guide matches the notifications, and the features from earlier sprints are checked again.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Review and merge the sprint's work | Priya Nair | 8 |
| Update the user guide | Arjun Mehta | 4 |
| Check the earlier sprints' features still work | Sofia Almeida | 4 |

### Sprint 5: 2026-12-07 to 2026-12-11
Goal: A manager's dashboard, CSV export, performance at realistic volume.

**US16. As a manager, I can see jobs by status on a dashboard** (Reporting and quality; 8 points; 38 h)

Acceptance criteria: A manager sees open jobs by status and priority, and jobs completed per week for the last eight weeks. Every figure matches the job list.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Design the dashboard | Arjun Mehta | 8 |
| Build the dashboard charts | Daniel Okafor | 12 |
| Build the summary queries | Mei Lin Chen | 10 |
| Verify dashboard figures against the job list | Sofia Almeida | 8 |

**US17. As a manager, I can export jobs to CSV** (Reporting and quality; 3 points; 24 h)

Acceptance criteria: A manager exports the filtered job list to CSV with reference, customer, site, status, priority, assignee and dates. Names with commas or accents open correctly in Excel.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Build the export screen | Daniel Okafor | 6 |
| Build empty states and error messages | Daniel Okafor | 4 |
| Build the export API | Mei Lin Chen | 6 |
| Verify the CSV export columns and special characters | Sofia Almeida | 4 |
| Write the export field list | Arjun Mehta | 4 |

**US18. As the team, we check performance at a realistic number of jobs** (Reporting and quality; 5 points; 22 h)

Acceptance criteria: With 5,000 jobs the list opens in under three seconds and the dashboard in under five. The slow queries are found and fixed.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Find and fix the slow queries | Mei Lin Chen | 6 |
| Set up the load measurement | Priya Nair | 10 |
| Measure response times at 5,000 jobs | Sofia Almeida | 6 |

**US19. As the team, we prepare a release candidate** (Reporting and quality; 3 points; 26 h)

Acceptance criteria: The release candidate meets every acceptance criterion from sprints 1 to 5, and a user guide explains each screen.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Review and merge the sprint's work | Priya Nair | 12 |
| Check the release candidate against the acceptance criteria | Sofia Almeida | 4 |
| Write the user guide | Arjun Mehta | 10 |

### Sprint 6: 2026-12-14 to 2026-12-18
Goal: Fixes from client feedback and the handover pack (lighter on purpose).

**US20. As the client, my feedback from the walkthrough is fixed** (Handover; 8 points; 22 h)

Acceptance criteria: Each point of client feedback from the walkthrough is fixed, or has a written reason why it is not.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Fix the feedback items: screens | Daniel Okafor | 8 |
| Fix the feedback items: services | Mei Lin Chen | 8 |
| Verify the fixes with the client's own examples | Sofia Almeida | 6 |

**US21. As the client, I get a handover pack** (Handover; 5 points; 33 h)

Acceptance criteria: The client receives a runbook (how to deploy, back up and restore), the user guide, training notes and the quality report.

| Task | Owner | Original estimate (h) |
|---|---|---|
| Write the runbook | Priya Nair | 6 |
| Final review | Priya Nair | 5 |
| Write the handover and training notes | Arjun Mehta | 11 |
| Write the quality report | Sofia Almeida | 5 |
| Tidy up the code: screens | Daniel Okafor | 3 |
| Tidy up the code: services | Mei Lin Chen | 3 |


## Open decisions

1. **Accounts.** Free Azure DevOps allows five users, each a Microsoft account. Only one personal Outlook account is planned so far. The other four people need accounts, or the plan uses fewer people. Each account's display name should be set to the name above so that "Assigned To" reads properly.
2. **Dates.** The plan runs 9 November to 18 December so that sprint 1 is history and the review week is live. If the manager wants it to start on 16 November, every date moves a week and there is less history to show.
3. **Product.** "Field Service Portal" is invented. If the client works in a particular field, the titles can be reworded without changing the numbers.
4. **Estimates.** They are round numbers, set so each person is at full planned capacity. They are not drawn from any real project.

## Totals

21 user stories, 114 story points, 605 hours of original estimate across 84 tasks.
