"""Looks at running sessions for health.py: tmux, the agent process, the screen and the hook events. It only reads."""

from __future__ import annotations

import subprocess
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from agentop.core import harness as harnesses
from agentop.core import tmux
from agentop.core.launch import redact
from agentop.core.models import ScreenReading
from agentop.core.status import hooks
from agentop.core.status.health import Health, Hook, Observation, classify
from agentop.procid import Claim, standing

EXCERPT_CHARS = 160
# What is read of a session's hook events when first seen; later looks read only what was added.
EVENT_TAIL = 64 * 1024
_FIELDS = "#{pane_dead} #{window_activity} #{pane_id} #{pane_width}x#{pane_height}"


@dataclass(frozen=True)
class HealthTarget:
    """A started session to look at, with the identity of the agent process it was started with."""

    session: str
    tool: str
    pid: int | None = None
    started: str | float | None = None


@dataclass
class _Seen:
    size: str
    captured_at: float
    reading: ScreenReading | None


class HealthObserver:
    """Looks at sessions, remembering each screen so that only one which printed something is captured again."""

    def __init__(self):
        self._screens: dict[str, _Seen] = {}
        self._events: dict[str, hooks.EventReader] = {}

    def look(self, targets: Iterable[HealthTarget], before: Mapping[str, Health] | None = None,
             now: float | None = None, live: Iterable[str] | None = None) -> dict[str, Health]:
        """Each session's health. `live` is another listing of tmux sessions: a session is gone only if both lack it."""
        targets = list(targets)
        for known in (self._screens, self._events):
            for name in known.keys() - {t.session for t in targets}:
                del known[name]
        if not targets:
            return {}
        now = time.time() if now is None else now
        panes = tmux.first_panes(_FIELDS)
        rows = {t.session: panes[t.session].split() for t in targets if panes and t.session in panes}
        self._capture(targets, rows, now)
        return {t.session: classify(self._observation(t, rows.get(t.session), panes is not None, live, now),
                                    (before or {}).get(t.session)) for t in targets}

    def _observation(self, target: HealthTarget, row: list[str] | None, answered: bool, live, now: float) -> Observation:
        name = target.session
        agent = harnesses.get(target.tool)
        seen = self._screens.get(name)
        status = self._events.setdefault(name, hooks.EventReader(name, EVENT_TAIL)).read()
        if row:
            state = "dead" if row[0] == "1" else "present"
        else:
            state = "absent" if answered and (live is None or name not in live) else "no_answer"
        return Observation(
            at=now, tmux=state,
            process=standing(Claim(target.pid, target.started)).value if target.pid else None,
            screen=seen.reading if row and seen else None, screen_at=now,
            output_at=float(row[1]) if row else None, ticks=bool(agent and agent.ticks),
            hook=Hook(status.state, status.at, status.cause) if status else None)

    def _capture(self, targets: list[HealthTarget], rows: dict[str, list[str]], now: float) -> None:
        due = []
        for target in targets:
            row, seen = rows.get(target.session), self._screens.get(target.session)
            # tmux keeps the last output to the second, so output in the second of a capture may have come after it.
            if row and row[0] == "0" and (seen is None or seen.reading is None or seen.size != row[3]
                                          or int(row[1]) >= int(seen.captured_at)):
                due.append(target)
        for target, text in zip(due, captures([rows[t.session][2] for t in due])):
            agent = harnesses.get(target.tool)
            reading = agent.read_screen(text) if agent and text is not None else None
            self._screens[target.session] = _Seen(rows[target.session][3], now, reading and replace(
                reading, excerpt=short(redact(reading.excerpt))))


def short(text: str) -> str:
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS - 1] + "…"


def captures(panes: list[str]) -> list[str | None]:
    """The visible text of each pane, from one tmux command; None for the panes it did not get to."""
    if not panes:
        return []
    # Made new each time, so nothing an agent printed can pass for it.
    mark = f"agentop-{uuid.uuid4().hex}"
    args: list[str] = []
    # A pane's id cannot be in it: tmux reads "%3" there as a time format.
    for at, pane in enumerate(panes):
        args += [*([";"] if args else []), "capture-pane", "-p", "-t", pane, ";", "display-message", "-p", f"{mark}-{at}"]
    try:
        shown = tmux.run(*args, text=True, errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return [None] * len(panes)
    found: list[str | None] = []
    for at in range(len(panes)):
        # Each screen ends at its own mark, so a pane that went away meanwhile leaves the later ones unread.
        text, ended, rest = shown.partition(f"{mark}-{at}\n")
        if not ended:
            break
        found.append(text)
        shown = rest
    return found + [None] * (len(panes) - len(found))
