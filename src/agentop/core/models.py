"""The core's plain data: states, the info of a session and of a project, results, and the errors the core raises (docs/0_02_core.md).

Nothing here acts on a session or a project: the objects that do are in session.py, past_session.py and project.py.
This module imports nothing from the core, so every other module can import it.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from pathlib import Path

# The longest prompt agentop types into a session, and the control characters that mustn't reach a terminal.
PROMPT_MAX_CHARS = 100_000
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")


class OpsError(Exception):
    """An operation that couldn't be done. The message is for the user. `matches` lists the sessions a name was ambiguous between."""

    def __init__(self, message: str, matches: list[str] | None = None):
        super().__init__(message)
        self.matches = matches or []


class StartFailure:
    """Why a start failed: stable reasons, recorded with the session and shown by Relay (docs/0_04_sessions.md 6)."""

    REFUSED = "refused"  # checked before anything was made
    SESSION_EXISTS = "session_exists"  # a tmux session of that name, which may run the tool, is in the way
    NOT_PREPARED = "not_prepared"  # no tmux session, or no launch script
    SHELL_NOT_READY = "shell_not_ready"
    SHELL_EXITED = "shell_exited"
    TOOL_MISSING = "tool_missing"
    AGENT_EXITED = "agent_exited"
    AGENT_NOT_SEEN = "agent_not_seen"
    SESSION_ENDED = "session_ended"
    INTERRUPTED = "interrupted"
    WITHDRAWN = "withdrawn"  # ended by its owner before the shell took the launch


class StartFailed(OpsError):
    """A start that failed. `name` is the tmux session kept so its screen shows the error, or None if none was made.

    `confirmed` means nothing agentop started runs or can still start, and `why` says why that is certain, or why not.
    """

    def __init__(self, message: str, name: str | None = None, *, reason: str = StartFailure.REFUSED,
                 confirmed: bool = True, why: str = "Nothing was started.", evidence: dict | None = None):
        super().__init__(message)
        self.name = name
        self.reason = reason
        self.confirmed = confirmed
        self.why = why
        self.evidence = evidence or {}

    def record(self) -> dict:
        return {"reason": self.reason, "confirmed": self.confirmed, "why": self.why, "message": str(self),
                "evidence": self.evidence}


@dataclass(frozen=True)
class ScreenReading:
    """What one capture of a tool's screen shows, told by the place and shape of its parts, not by words alone."""

    dialog: str | None = None  # an open dialog: trust, imports, permission, plan, question, sign_in, startup, other
    limit: str | None = None  # a usage limit: "banner", the tool's standing notice, or "entry", the conversation's last entry
    resets: str | None = None  # when the limit ends, as shown
    working: bool = False  # a turn is under way
    timer: bool = False  # and the screen counts its time, so it redraws while the tool lives
    background: bool = False  # work goes on outside a turn: a shell, a subagent
    input: bool = False  # the input line is there
    wording: str = ""  # the tool's own fixed words for it, one of status.health.WORDINGS; never other text of the screen


@dataclass(frozen=True)
class StartResult:
    name: str  # the tmux session, which is also the session's name
    pid: int
    agent_started: float | None = None  # with pid, tells this process from a later one given the same pid
    agent_session_id: str | None = None  # the tool's own session ID, when known at launch
    identity: str | float | None = None  # procid.started_of: unmoved by a clock change
    stages: dict | None = None  # seconds spent in each launch stage


@dataclass(frozen=True)
class StopResult:
    sent_exit: bool
    exited: bool
    forced: bool  # the agent was still running when its tmux session was killed
    tmux_killed: bool


@dataclass(frozen=True)
class Sent:
    name: str
    tmux: str


class SessionNotFound(OpsError):
    """No running session, or no ended one, has this id."""


class ProjectNotFound(OpsError):
    """No open project has this name."""


class NotReady(OpsError):
    """The session can't take what was to be typed now; nothing was typed. The message says why."""


class PromptNotSubmitted(NotReady):
    """Prompt submission was rejected before interacting with the input line."""


class ProjectError(ValueError):
    """A project can't be made, changed or closed as asked. The message says why."""


class SessionState(str, enum.Enum):
    IDLE = "IDLE"
    NON_IDLE = "NON_IDLE"


class ProjectState(str, enum.Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class SessionStatus:
    """A session's status as the feed publishes it: `state` is idle or non_idle."""

    session_id: str
    state: str
    since: float
    source: str
    event: str = ""
    # What the state is made of, for people: idle, done, working, input or unknown.
    detail: str = ""

    @classmethod
    def of(cls, session_id: str, detail: str, since: float, source: str, event: str = "") -> SessionStatus:
        """A status from its detail, the two states following from it."""
        return cls(session_id, "idle" if detail in ("idle", "done") else "non_idle", since, source, event, detail)


@dataclass(frozen=True)
class StateInfo:
    """A session's state, when it began, and where it was seen; `detail` is for people, not decisions."""

    state: SessionState
    since: float
    source: str
    detail: str = ""

    @classmethod
    def of(cls, published: SessionStatus | None) -> StateInfo:
        if published is None:
            return cls(SessionState.NON_IDLE, 0.0, "unavailable", "unknown")
        state = SessionState.IDLE if published.state == "idle" else SessionState.NON_IDLE
        return cls(state, published.since, published.source, published.detail or published.state)


@dataclass(frozen=True)
class SessionInfo:
    """What stays the same while a session runs."""

    id: str
    project: str
    display_name: str
    description: str
    tool: str
    model: str | None
    work_dir: str
    tmux: str
    pid: int | None
    created_at: float | None
    started_at: float | None
    readonly: bool
    counted: bool
    conversation_id: str | None


@dataclass(frozen=True)
class ProjectInfo:
    """What a project is: its name, owner and folder."""

    name: str
    owner: str
    dir: Path
    created_at: float | None
    settings: dict


@dataclass(frozen=True)
class ClearResult:
    old_conversation_id: str | None
    new_conversation_id: str | None
