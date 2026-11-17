# How Azure DevOps records effort, and how the summarizer reads it

A short note for the client conversation. It answers: where does Azure DevOps keep effort, what can and cannot be reported from it, and what our report does about the gaps.

## The effort fields

| Field | Where it lives | What it means | Who fills it in |
|---|---|---|---|
| **Story Points** (Agile process) | User Story | A relative size of the story. Not hours. Used for velocity. | The team, when planning |
| **Original Estimate** | Task (and Bug) | Hours the task was expected to take when it was planned. | Set once, at planning |
| **Remaining Work** | Task (and Bug) | Hours still to do. Falls towards zero as work is done. This is what the sprint burndown chart uses. | The person doing the work, as they go |
| **Completed Work** | Task (and Bug) | Hours already spent. A running total, not a daily figure. | The person doing the work, as they go |
| **Activity** | Task | The kind of work (development, testing, design and so on). | The person doing the work |
| **Capacity** | The sprint, not a work item | Each person's available hours per day, with days off. Used to compare the plan with what people can do. | The team, at the start of a sprint |

The three hour fields are decimal numbers. Azure DevOps does not say "hours" in the field itself; hours is the convention.

Other processes use different names for the size field: Scrum uses **Effort** on a product backlog item, Basic uses **Effort**, and CMMI uses **Size**. The three hour fields are the same names in all of them.

## What Azure DevOps does not have

- **No time log.** There is no list of "who worked how many hours on which day". There is only the running total in Completed Work, on each task.
- **No per-person split.** One task has one total, whoever worked on it.
- **No timesheet.** Azure DevOps does not produce one. Teams that need timesheets use a separate extension or another tool.

## How our summarizer works around this

Every edit to a work item is kept in its history, with who made the edit and when. So when someone raises Completed Work from 4 to 7 on Tuesday, the history says that on Tuesday, that person added 3 hours. The summarizer reads that history and builds the per-day effort from the increases.

What that means in practice:

- **The person is whoever made the edit, and the day is the day of the edit.** If a colleague updates the field for someone else, or catches up on Friday for the whole week, the hours land on that person and that day.
- **It only sees time that was logged.** Work that was never recorded in Completed Work does not appear, and the report shows it as a shortfall against the expected day.
- **A single edit that adds more than 16 hours is not counted.** That is almost always a catch-up or a typing slip, so it is listed as "not counted" instead of inflating one day.
- **A reduction is not counted either.** If someone lowers Completed Work to correct a mistake, the report says so and does not subtract time from an earlier day.
- **Creating the item does not count as activity.** The first revision is ignored.

## What a client should do for the best report

1. Update **Completed Work** when you work on a task, ideally each day, and set **Remaining Work** at the same time.
2. Do it yourself, so the hours are credited to the right person.
3. Use one consistent working day for the expected figure. The report defaults to 8 hours a day and can be set per project.
