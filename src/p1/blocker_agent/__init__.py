"""An observe-only agent that follows up on blockers (step 6 of the plan to make the fleet agentic).

It looks at each open blocker in a channel, reads what was said after it and how the channel has behaved
before, and writes down what it WOULD do: nothing, wait, nudge or escalate, to whom, how urgently, in which
words and on what evidence. It never sends anything: nothing in this package imports a publisher, so a
change of settings cannot make it post. The fixed nudge and escalation jobs are untouched; DEB sets the two
side by side.
"""
