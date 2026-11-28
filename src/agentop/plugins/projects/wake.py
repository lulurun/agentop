"""Clearing a Coordinator's context once, after the turn that yielded `done` has ended; task events never clear.

A clear is sent only when the hook log proves that turn ended with nothing after it. See docs/0_13_projects.md, section 4.3.
"""

from __future__ import annotations

import fcntl
import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from agentop import projects
from agentop.agentclis import get_agent
from agentop.agentclis.base import AgentCli
from agentop.paths import state_dir
from agentop.signals import event_path
from agentop.status_feed import SessionStatus, fetch
from agentop.tmux import CapturePane

from . import pursuit, track

CLEAR_TIMEOUT = 20.0
# The feed is refreshed on the service's 2 s scan, so a turn that is just ending gets this long to show its Stop.
TURN_END_WAIT = 5.0
# Codex can still refuse /clear for a moment after its Stop hook.
AFTER_STOP_SECONDS = 1.0
POLL_SECONDS = 0.5
# Right after a clear the tool is still redrawing, and a prompt typed into that can be lost.
SETTLE_SECONDS = 1.0
SETTLE_TIMEOUT = 5.0

CLEARED = "[agentop] Your context was cleared. Run agentop coordinator status (it starts with your Next), then handle this:"

_sleep = time.sleep
_clock = time.monotonic
_now = time.time

UNKNOWN = "status unknown"
# Hook events that start a new turn or conversation: after the yield, its turn is no longer the last.
NEWER = ("UserPromptSubmit", "SessionStart")


@dataclass
class Pane:
    agent: AgentCli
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


@contextmanager
def _one_at_a_time(project: str):
    # A done clear and a report at once: the report's wake, logged under the lock, supersedes the clear.
    folder = projects.meta_dir(project)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "wake.lock", "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def known(status: SessionStatus | None) -> SessionStatus | None:
    """The status if it comes from the tool's own lifecycle events; a screen guess or no status is unknown."""
    if status is None or status.source != "hook" or status.state == "unknown":
        return None
    return status


def turn_blocker(pane: Pane, wait: float = TURN_END_WAIT) -> str | None:
    """Why the feed says clearing isn't safe now: no status from hooks, a turn running, or a question waiting."""
    deadline = _clock() + wait
    while True:
        status = known(pane.status())
        if status is None:
            return UNKNOWN
        if status.state == "input":
            return "the Coordinator is waiting for input"
        if status.state != "working":
            settled = status.since + AFTER_STOP_SECONDS - _now()
            if settled > 0:
                _sleep(settled)
            return None
        if _clock() >= deadline:
            return "the Coordinator is busy"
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


def _settle(pane: Pane) -> None:
    deadline = _clock() + SETTLE_TIMEOUT
    last, since = pane.screen(), _clock()
    while _clock() < deadline:
        _sleep(POLL_SECONDS)
        screen = pane.screen()
        if screen != last:
            last, since = screen, _clock()
        elif _clock() - since >= SETTLE_SECONDS:
            return


def clear(pane: Pane, timeout: float = CLEAR_TIMEOUT) -> str | None:
    """Type /clear and wait for a sign it landed. Returns the sign, or None if none came within `timeout`."""
    before_id, before = pane.conversation(), pane.screen()
    pane.type("/clear")
    deadline = _clock() + timeout
    how = None
    while how is None and _clock() < deadline:
        _sleep(POLL_SECONDS)
        now_id = pane.conversation()
        if before_id and now_id and now_id != before_id:
            how = "a new session id"
            continue
        screen = pane.screen()
        if screen != before and pane.agent.cleared(screen):
            how = "the cleared screen"
    if how is not None:
        _settle(pane)
    return how


def compose(project: str, head: str, text: str = "") -> str:
    """The prompt after a clear: its first line, a due direction change, the Next verbatim, open owner asks, then the event."""
    parts = [head]
    due = pursuit.change_notice(project).strip()
    if due:
        parts.append(due)
    found = pursuit.read_next(project)
    if found:
        parts.append(found)
    asks = track.open_asks(project)
    if asks:
        parts.append(asks)
    if text.strip():
        parts.append(text.strip())
    return "\n\n".join(parts)


def _clear_logged(project: str, pane: Pane, **fields) -> str | None:
    pursuit.log(project, "clear.sent", **fields)
    started = _clock()
    how = clear(pane)
    if how is None:
        pursuit.log(project, "clear.skipped", reason=f"not verified within {CLEAR_TIMEOUT:.0f}s", **fields)
    else:
        pursuit.log(project, "clear.verified", how=how, seconds=round(_clock() - started, 1), **fields)
    return how


def deliver_event(project: str, pane: Pane, text: str, source: str) -> str:
    """Type a task event into the Coordinator as it is; it never clears. Returns whether a clear came before it."""
    with _one_at_a_time(project):
        if pursuit.cleared(project):
            outcome, prompt = "already cleared", compose(project, CLEARED, text)
        else:
            outcome, prompt = "not cleared", pursuit.change_notice(project) + text
        pane.type(prompt)
        pursuit.log(project, pursuit.WAKE, source=source, cleared=outcome)
        return outcome


def reservation(project: str) -> dict | None:
    """The last yield, when it is a `done` without --keep that no wake, other yield or clear attempt has followed."""
    found = pursuit.events(project)
    last = next((e for e in reversed(found) if e["kind"] == "yield"), None)
    if last is None or last.get("type") != "done" or last.get("keep"):
        return None
    after = (pursuit.WAKE, "clear.sent", "clear.skipped", "clear.verified")
    if any(e["kind"] in after and e["at"] >= last["at"] for e in found):
        return None
    return last


def record_blocker(project: str) -> str | None:
    """Why the record says the done clear isn't safe: work started after the yield, or an owner ask still open."""
    tasks = pursuit.open_tasks(project)
    if tasks:
        return f"{', '.join(t['session'] for t in tasks)} has an open task"
    if track.open_asks(project):
        return "an owner ask is open"
    problems = pursuit.problems(project)
    if problems:
        return f"the track checks fail: {problems[0]}"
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


def hook_blocker(pane: Pane, since: float) -> str | None:
    """Why the hook log doesn't prove the turn that ran the yield ended on its own, with nothing after it."""
    found = hook_events(pane)
    if found is None:
        return UNKNOWN
    # Claude's idle notification comes on its own a minute after a Stop; it is not activity.
    after = [e for e in found if e.get("at", 0) >= since
             and not (e.get("event") == "Notification" and e.get("kind") == "idle_prompt")]
    if any(e.get("event") in NEWER for e in after):
        return "a newer prompt or session start came after the yield"
    if not after:
        return "no turn end after the yield in the hook log"
    last = after[-1].get("event")
    if last != "Stop":
        return f"the turn after the yield ended with {last or 'no event'}, not a Stop"
    return None


def done_clear(project: str, pane: Pane, reserved: dict) -> str:
    """Clear once the turn that yielded `done` has ended; types nothing after it. Returns what happened."""
    with _one_at_a_time(project):
        if reservation(project) != reserved:
            return "superseded"
        fields = {"why": "yield done", "yield_at": reserved["at"]}
        reason = record_blocker(project) or session_blocker(pane) or hook_blocker(pane, reserved["at"])
        if reason is not None:
            pursuit.log(project, "clear.skipped", reason=reason, **fields)
            return "not cleared"
        return "cleared" if _clear_logged(project, pane, **fields) else "unverified"
