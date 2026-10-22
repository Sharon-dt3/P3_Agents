"""The V2 work-record approvals, as a page of the P1 dashboard.

Start the P1 dashboard as usual (`streamlit run app/approval_dashboard.py`) and Streamlit lists every script in this folder in the sidebar, so
V2's approvals appear next to P1's with no change to P1's own file. The page itself is app/worklog_approvals.py, run as it is: it also still works
alone (`streamlit run app/worklog_approvals.py --server.port 8503`), and it keeps its own database and its own settings (WORKLOG_DB_PATH,
WORKLOG_PROJECTS_DIR, WORKLOG_SHADOW_FILE, WORKLOG_APPROVER_ID), separate from P1's.
"""

import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parent.parent / "worklog_approvals.py"), run_name="__main__")
