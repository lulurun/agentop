"""The status of each running session, from its tool's lifecycle hooks or, without them, its screen."""

from __future__ import annotations

import hashlib
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from agentop.core import harness as harnesses
from agentop.core import tmux
from agentop.core.models import SessionStatus
from agentop.core.status import hooks as signals

QUIET_SECONDS = 4.0
# Ticks after a resize whose changes are taken as the agent redrawing.
SETTLE_TICKS = 1
PANE_FORMAT = "#{window_index}\t#{pane_index}\t#{pane_id}\t#{window_activity}\t#{pane_width}x#{pane_height}\t#{session_name}"


def list_panes() -> dict[str, tuple[int, str, str]] | None:
    """{tmux session: (last output, epoch seconds; size; pane ID)} for each session's first pane, or None if tmux failed.

    agentop starts an agent in the first pane of a session's first window, so
    that pane is the one watched, whichever pane or window is active.
    """
    try:
        r = tmux.run("list-panes", "-a", "-F", PANE_FORMAT, timeout=3, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return {} if "no server" in r.stderr or "No such file" in r.stderr else None
    first: dict[str, tuple[tuple[int, int], int, str, str]] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t", 5)
        if len(parts) != 6 or not all(p.isdigit() for p in (parts[0], parts[1], parts[3])):
            continue
        window, pane, pane_id, activity, size, name = parts
        order = (int(window), int(pane))
        if name not in first or order < first[name][0]:
            first[name] = (order, int(activity), size, pane_id)
    return {name: (activity, size, pane_id) for name, (_, activity, size, pane_id) in first.items()}


def capture(pane_id: str) -> str:
    """The visible text of one pane, by its ID (`%12`), which tmux never matches by prefix."""
    try:
        r = tmux.run("capture-pane", "-p", "-t", pane_id, text=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def shows_work(tool: str, text: str) -> bool:
    agent = harnesses.get(tool)
    return agent is not None and agent.busy(text)


def digest(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=16).hexdigest()


@dataclass
class Screen:
    digest: str
    size: str
    captured_at: float
    busy: bool = False
    # The tool says work is under way, so a still screen isn't a finished turn.
    marked: bool = False
    changed_at: float = 0.0
    waiting_since: float | None = None
    state: str | None = None
    source: str = "screen"
    event: str = ""
    state_since: float = 0.0
    settle: int = 0
    fallback: signals.ScreenFallback = field(default_factory=signals.ScreenFallback)


class Watcher:
    """The busy and waiting state of each session, updated once a tick."""

    def __init__(
        self,
        list_panes: Callable[[], dict | None] = list_panes,
        capture: Callable[[str], str] = capture,
        quiet_seconds: float = QUIET_SECONDS,
        shows_work: Callable[[str, str], bool] = shows_work,
    ):
        self._shows_work = shows_work
        self._list_panes = list_panes
        self._capture = capture
        self.quiet_seconds = quiet_seconds
        self.screens: dict[str, Screen] = {}
        self.readers: dict[str, tuple[str, signals.EventReader]] = {}
        self.stats = {"at": None, "sessions": 0, "captured": 0, "ms": 0.0, "skipped": 0}
        self._lock = threading.Lock()

    def waiting(self) -> dict[str, float]:
        """{session ID: when it started waiting}."""
        return {sid: s.waiting_since for sid, s in self.screens.items() if s.waiting_since is not None}

    def reset(self) -> None:
        with self._lock:
            self.screens = {}
            self.readers = {}

    def tick(self, sessions: list[dict], now: float | None = None) -> bool:
        """Look at the sessions once. Returns whether the set of waiting sessions changed.

        Ticks don't wait for each other, so one that finds the last still running is skipped.
        """
        if not self._lock.acquire(blocking=False):
            self.stats["skipped"] += 1
            return False
        try:
            return self._tick(sessions, time.time() if now is None else now)
        finally:
            self._lock.release()

    def _tick(self, sessions: list[dict], now: float) -> bool:
        started = time.perf_counter()
        before = set(self.waiting())
        hooked = {row["id"] for row in sessions if row.get("managed")}
        targets = {
            row["id"]: row["tmux"]["session"]
            for row in sessions
            if row.get("status") == "running" and (row.get("tmux") or {}).get("session")
        }
        for sid in self.screens.keys() - targets.keys():
            del self.screens[sid]
        for sid in self.readers.keys() - targets.keys():
            del self.readers[sid]

        tools = {row["id"]: row.get("tool") or "" for row in sessions}
        panes = self._list_panes()
        captured = 0
        if panes is not None:
            for sid, name in targets.items():
                pane = panes.get(name)
                if pane is None:
                    continue
                activity, size, pane_id = pane
                screen = self.screens.get(sid)
                if screen is None:
                    # The first look is only a baseline, so a restart marks nothing.
                    text = self._capture(pane_id)
                    marked = self._shows_work(tools[sid], text)
                    self.screens[sid] = Screen(digest(text), size, now, busy=marked, marked=marked, changed_at=now)
                    captured += 1
                    continue
                if size != screen.size:
                    screen.size = size
                    screen.settle = SETTLE_TICKS + 1
                # tmux keeps the last output to the second, so output in the second
                # of the last capture may have come after it: look once more then.
                if activity >= int(screen.captured_at) or screen.settle:
                    text = self._capture(pane_id)
                    text_digest = digest(text)
                    screen.marked = self._shows_work(tools[sid], text)
                    captured += 1
                    screen.captured_at = now
                    if screen.settle:
                        screen.settle -= 1
                        screen.digest = text_digest
                    elif text_digest != screen.digest:
                        screen.digest = text_digest
                        screen.busy = True
                        screen.changed_at = now
                        screen.waiting_since = None
                if screen.marked:
                    screen.busy = True
                    screen.waiting_since = None
                elif screen.busy and now - screen.changed_at >= self.quiet_seconds:
                    screen.busy = False
                    screen.waiting_since = now
                status = None
                if sid in hooked:
                    reader = self.readers.get(sid)
                    if reader is None or reader[0] != name:
                        reader = (name, signals.EventReader(name))
                        self.readers[sid] = reader
                    status = reader[1].read()
                if status is not None:
                    source = "hook"
                    if status.state == "working":
                        inferred = screen.fallback.apply(status, self._capture(pane_id), now)
                        source = "screen" if inferred is not status else "hook"
                        status = inferred
                        captured += 1
                    screen.state = status.state
                    screen.source = source
                    screen.event = status.event
                    screen.state_since = status.at
                    screen.busy = status.state == "working"
                    screen.waiting_since = status.at if status.state in ("done", "input") else None
                else:
                    state = "done" if screen.waiting_since is not None else "working" if screen.busy else "unknown"
                    if screen.state != state or screen.source != "screen":
                        screen.state_since = now
                    screen.state = state
                    screen.source = "screen"
                    screen.event = ""

        self.stats = {
            "at": now,
            "sessions": len(targets),
            "captured": captured,
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "skipped": self.stats["skipped"],
        }
        return set(self.waiting()) != before


IDLE = "idle"
NON_IDLE = "non_idle"


def state_of(detail: str) -> str:
    """Whether a session can take a prompt now: only after its turn ends, or before its first."""
    return IDLE if detail in ("idle", "done") else NON_IDLE


class Monitor:
    """Ticks the Watcher over the running sessions and publishes each one's status on the feed."""

    def __init__(self, feed, watcher: Watcher | None = None, on_change: Callable | None = None):
        self.feed = feed
        self.watcher = watcher or Watcher()
        self.on_change = on_change
        self._published: dict[str, object] = {}

    def tick(self, sessions: list[dict]) -> None:
        self.watcher.tick(sessions)
        current = {}
        for sid, screen in tuple(self.watcher.screens.items()):
            detail = screen.state or "unknown"
            current[sid] = SessionStatus(sid, state_of(detail), screen.state_since, screen.source, screen.event, detail)
        for sid in self._published.keys() - current.keys():
            current[sid] = None
            self.feed.publish(SessionStatus(sid, NON_IDLE, time.time(), "unavailable", detail="unknown"))
        for sid, status in current.items():
            old = self._published.get(sid)
            if status is not None:
                self.feed.publish(status)
            if self.on_change and status is not None and (old is None or old.state != status.state):
                self.on_change(sid, old, status)
        self._published = {sid: s for sid, s in current.items() if s is not None}

    def status(self, sid: str):
        return self._published.get(sid)

    def waiting(self) -> dict[str, float]:
        return self.watcher.waiting()

    def reset(self) -> None:
        self.watcher.reset()
        self._published = {}
        self.feed.clear()
