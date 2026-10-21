"""V2 of P1: report what each person recorded, from work records instead of channel chat.

Inputs are time and work records from Jira, Azure DevOps and employees' Excel timesheets. A daily and a weekly report say who
recorded time, who did not, what the recorded time was spent on, and how each person's recorded hours compare with a full day.

Everything a report states is computed in code from the records, and every line points back to its record. No model writes any
of it. A report is only ever proposed: a person approves it before it is posted (see worklog.job).
"""
