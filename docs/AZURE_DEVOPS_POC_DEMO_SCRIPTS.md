# Demo video scripts (two videos, two minutes each)

Both videos are screen recordings with a voice-over. The narration is about 190 words for video 1 and 175 for video 2, which is 1.3 to 1.5 minutes of speech at a calm 130 words a minute. The rest of the two minutes is pauses while the screen changes. Read it aloud once with a timer before recording, and trim a sentence if you run over.

## Before you record (both videos)

1. **Use data you are allowed to show.** The live agents read DT3's real Jira, so their reports name real people and real issues. For a client video, record from the fictional sample project, or from a channel the manager has cleared, or blur the names. Ask the manager which.
2. **Check the services are up.** Cards reach Teams only while the P2 tunnel is running (`services.sh` starts it), and the V2 worker posts from the `P3_Agents` checkout on `v2-worklog-summary`.
3. **Pick the report in advance** and have it open in Teams in a second tab, so you do not hunt for it on camera.
4. **Close notifications** (Do Not Disturb), hide the bookmarks bar, and zoom the browser to 125% so the text reads on a small screen.
5. **Record with macOS Screen Recording** (Shift+Command+5, choose "Record Selected Portion", microphone on). Record the voice-over in the same take, or add it afterwards.

---

## Video 1: V2 work-record summary (Jira version), about 2 minutes

**Goal of the video:** a manager sees that every working day the team gets a plain, checkable summary of what happened in Jira, without anyone writing it.

| Time | On screen | Say |
|---|---|---|
| 0:00 | Title card, then the Teams channel | "Every team has the same question at the end of a day: what actually happened in our tracker? This is the work-record summary. It answers that, automatically, every working day." |
| 0:15 | The daily report post in the channel, at the top | "At 5:30 each working day it posts here, in the team's own channel. On Fridays at 5:45 it posts the whole week. Nobody writes it and nobody has to ask for it." |
| 0:35 | Scroll to the changes by person, then the status changes | "It shows what changed, and who changed it: issues by status, status changes with the person and the time, what was created and resolved, and who has what assigned." |
| 1:00 | Scroll to the effort section | "It also shows effort. Each person's logged time is compared with the working day, so you see at a glance who is on target and who is short." |
| 1:20 | Click an issue key or a count, show it opening in Jira | "Everything is a link. Click an issue, or a count, and you land on exactly those issues in Jira. Nothing here can change Jira. It only reads." |
| 1:40 | Back to the report, point at a figure | "Every figure is a count or a sum over the records. No AI writes any number. If something could not be read, the report says it is incomplete, and it never guesses." |
| 1:55 | Closing card | "A daily record of the work, in the place the team already looks. Thank you." |

**If you show approval:** add five seconds at 1:40: "A report can wait for a person to approve it. The approver sees the exact text first, and the decision is recorded."

---

## Video 2: PM Delivery Steward ("PM1"), about 2 minutes

**Goal of the video:** a manager sees that the agent reads the tracker and the team's chat, tells the team what is at risk, and proposes changes, while a person stays in control.

| Time | On screen | Say |
|---|---|---|
| 0:00 | Title card, then the Teams channel | "Delivery work lives in the tracker and in chat. Nobody can read all of it every day. The PM Delivery Steward reads it for the team and says what needs attention." |
| 0:15 | The morning brief in the channel | "At eight each morning it posts a brief: what is blocked, who owns it, what is due, what moved. At the end of the day it posts a summary and what changed in the tracker." |
| 0:40 | Point at a line and its cited fact | "Every line points to a fact it came from. The numbers are worked out in code, and the model only writes the wording. A line it cannot back with a source is dropped." |
| 1:05 | The approval card in Teams, or the dashboard | "When an item has been blocked for days with no risk logged, it does not decide anything. It proposes a risk entry and shows it as a card." |
| 1:25 | Click Approve on the card, then show the audit record | "A person approves, edits or rejects. The record keeps who decided, when, and what the original proposal said." |
| 1:45 | Show the weekly report draft, marked for reading | "On Fridays it drafts a weekly status report. It is only offered for reading. It is never sent on its own." |
| 1:55 | Closing card | "It reads. It proposes. A person decides. Thank you." |

---

## Notes and open questions

- **The Azure DevOps version.** If the client wants to see Azure DevOps in video 1, record the same flow against the Field Service Portal organisation once the full load is in and the report has posted. The narration is the same, except "issues" becomes "work items" and "logged time" becomes "Completed Work".
- **Which channel.** The V2 report posts to `teams-agent-test` today. Confirm that is the channel to film.
- **Voice-over.** Reading aloud against a timer is the quickest check. If a line feels rushed, cut it, because a calm two minutes is better than a full one.
