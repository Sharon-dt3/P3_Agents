"""Who made a report and where it was posted, said on the report itself.

A report in a Teams channel should say which agent made it, for which project, and which channel it belongs to, so a reader never has
to guess. The words are added to the top and the bottom of the text the report was already made in; nothing in the report is changed.

Only an agent DEB made says it: its settings carry `agent_name`. An agent without one (the original all-projects agent) posts exactly the
text it always did. A part that is not known (no channel chosen yet) is left out, never written as a blank.
"""

from __future__ import annotations

from worklog.config import ProjectConfig


def identify(config: ProjectConfig, text: str) -> str:
    """`text` with a line naming the agent, project and channel above it and a sentence saying the same below it."""
    if not config.agent_name:
        return text
    facts = [("Agent", config.agent_name), ("Project", config.display_name), ("Channel", config.channel_name)]
    heading = " · ".join(f"{label}: {value}" for label, value in facts if value)
    made = f"Made by {config.agent_name}"
    made += f" for {config.display_name}" if config.display_name else ""
    made += f", posted to {config.channel_name}" if config.channel_name else ""
    return f"*{heading}*\n\n{text.rstrip(chr(10))}\n\n*{made}.*\n"
