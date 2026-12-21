# Azure DevOps Summary: how it works

It tells a team what happened in Azure DevOps: a report each working day, and one for the week. It only reads Azure DevOps and changes nothing there.

## What it reads

The organisation named in `config/projects/azure-devops-activity.yaml`, with a read-only token from this folder's `.env`. With no `projects:` list in that
file it reads every project the token can see, as the Jira summary does, so a new project is included from the next run after the agent restarts. To limit
it to some projects, list them under `azure_devops: projects:`. Today that is the **Field Service Portal** project, where the team records real work: the
hours are the Completed Work people enter on their tasks each day. (`scripts/azure_devops_load_daily.sh` is an older loader that wrote practice entries
before the team worked there; it is not needed now.)

## When it runs

| Report | When (Asia/Colombo) | Covers |
|---|---|---|
| Daily | 17:30, Monday to Friday | that day |
| Weekly | 17:45 on Friday | Monday to Friday |

## What a report says

- **Today:** who changed or commented on which work items.
- **Projects with activity:** how many items are to do, in progress and done, what changed state, what was resolved, and who has open items assigned.
- **Effort logged against the day:** each person's logged time beside the 8 hours expected.
- **Time logged:** by person, project and work item.
- **Not counted:** present only when something could not be read or counted. Such a report is marked incomplete.

No AI model writes it. The text is built from the records by fixed rules.

## How hours are worked out

Azure DevOps keeps one running total of Completed Work for each work item. The agent reads each edit to that total: the time belongs to whoever made the edit,
on the day they made it. A correction that lowers the total, or a single edit adding more than 16 hours, is not turned into time and is listed as not counted.

## What it cannot say

- Only what its token can see appears.
- A work item's state is not an estimate of how finished it is.
- It reads only time recorded in the period, so it cannot say when someone last logged time before it.

## Approval and posting

- Reports go to the **Teams-agent-test** channel.
- The first daily and the first weekly report wait for a person. After that the agent posts by itself.
- A report that is incomplete, or made more than 6 hours late, always waits.
- There is no approval page. In the `P3_Agents` folder: `bash data/live/services.sh ado-list`, then `ado-show ID`, then `ado-approve ID`.
- When you approve, it reads Azure DevOps again. If the report would now say something different, it is updated and has to be approved again.

## When something goes wrong

- If Azure DevOps cannot be read, nothing is posted. A running worker tries again every 10 minutes.
- At start it makes up reports missed in the last 72 hours.
- A failed run, a run more than 2 hours overdue, and a report waiting more than 24 hours raise an alert, written to `data/logs/worklog_alerts.log`.
  No alerts channel is set for this project, so alerts are not posted to Teams.

## Log-only mode

With `--mode log-only` nothing reaches Teams: reports are written to `data/logs/worklog_shadow.log`. The report still counts as done in the agent's database,
so a later live run does not post it.

## Where things are

| What | Where |
|---|---|
| Settings | `config/projects/azure-devops-activity.yaml` |
| Proposals and the record of runs | `data/worklog.db` |
| Program | `scripts/run_worklog_worker.py --only azure-devops-activity` |

This folder's `README.md` describes the Teams and Jira agents that share this code. Its statement that the Azure DevOps report was removed is out of date.
