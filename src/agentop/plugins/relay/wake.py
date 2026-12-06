"""Whether a role session's turn has ended with nothing after it, read from the status feed, hook log and pane."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from agentop.core.status.feed import SessionStatus, fetch
from agentop.core.status.hooks import event_path
from agentop.core.status.monitor import IDLE
from agentop.core.tmux import CapturePane
from agentop.harnesses import get_agent
from agentop.harnesses.base import Harness
from agentop.paths import state_dir

# The feed is refreshed on the service's 2 s scan, so a turn that is just ending gets this long to show its Stop.
TURN_END_WAIT = 5.0
POLL_SECONDS = 0.5
# Right after a clear the tool is still redrawing, and a prompt typed into that can be lost.


_sleep = time.sleep
_clock = time.monotonic
_now = time.time

UNKNOWN = "status unknown"
# Hook events that start a new turn or conversation: after the yield, its turn is no longer the last.
NEWER = ("UserPromptSubmit", "SessionStart")


@dataclass
class Pane:
    agent: Harness
    tmux: str
    pid: int | None = None
    sid: str = ""
    status_of: Callable[[str], SessionStatus | None] | None = None

    def status(self) -> SessionStatus | None:
        """The session's latest status from the attention plugin's feed: in the service directly, else over its socket."""
        if self.status_of is not None:
            return self.status_of(self.sid)
        return fetch(state_dir(), self.sid)

    def screen(self, escapes: bool = False) -> str:
        return CapturePane.screen(self.tmux, escapes)

    def type(self, text: str) -> None:
        self.agent.deliver(self.tmux, text)

    def conversation(self) -> str | None:
        return self.agent.conversation_id(self.pid)


def pane_of(row: dict, status_of: Callable[[str], SessionStatus | None] | None = None) -> Pane | None:
    agent = get_agent(row.get("tool") or "")
    name = (row.get("tmux") or {}).get("session")
    if agent is None or not name:
        return None
    return Pane(agent, name, row.get("pid"), row.get("id") or name, status_of)



def known(status: SessionStatus | None) -> SessionStatus | None:
    """The status if it comes from the tool's own lifecycle events; a screen guess or no status is unknown."""
    if status is None or status.source != "hook" or status.detail == "unknown":
        return None
    return status


def turn_blocker(pane: Pane, wait: float = TURN_END_WAIT) -> str | None:
    """Why the feed says clearing isn't safe now: no status from hooks, a turn running, or a question waiting."""
    deadline = _clock() + wait
    while True:
        status = known(pane.status())
        if status is None:
            return UNKNOWN
        if status.detail == "input":
            return "the session is waiting for input"
        if status.state == IDLE:
            settled = status.since + pane.agent.turn_end_settle - _now()
            if settled > 0:
                _sleep(settled)
            return None
        if _clock() >= deadline:
            return "the session is busy"
        _sleep(POLL_SECONDS)


def session_blocker(pane: Pane) -> str | None:
    """Why clearing isn't safe now: the feed's turn state, then a draft in the input line."""
    reason = turn_blocker(pane)
    if reason is not None:
        return reason
    if pane.agent.prompt_mark is None:
        return f"{pane.agent.name}'s screen isn't read, so it isn't cleared"
    draft = pane.agent.draft(pane.screen(escapes=True))
    if draft is None:
        return "the input line wasn't found on the screen"
    if draft:
        return "a draft is in the prompt"
    return None


def hook_events(pane: Pane) -> list[dict] | None:
    try:
        lines = event_path(pane.tmux).read_text().splitlines()
    except OSError:
        return None
    found = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append(item)
    return found


