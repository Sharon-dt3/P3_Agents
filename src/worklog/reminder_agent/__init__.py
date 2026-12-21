"""The Worklog reminder agent (step 9 of the plan to make the fleet agentic): for a person who was active in Jira on a day but recorded less time than expected,
a model judges whether they really need a reminder, how urgent it is and in what words. Observe-only: it writes judgements down and cannot message anyone.
See situation.py (what it is shown), judgement.py (the checks in code), agent.py (one pass) and job.py (when it runs)."""
