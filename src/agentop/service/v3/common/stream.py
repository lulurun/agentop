"""SessionStream: the core's session events, published to the events socket's subscribers and to plugins.

It starts the core's SessionTracker with the service and listens to its `scan` and `change`; it acts on no session itself (ops does).
"""

from __future__ import annotations

import asyncio
import copy
import logging

from agentop import ops
from agentop.core import Sessions, SessionTracker, StateInfo
from agentop.measure import MEASURES

from .events import Events, parse_topics

LOG = logging.getLogger(__name__)

# About a minute, at the tracker's two-second tick.
TIDY_SECONDS = 60.0
_VOLATILE_KEYS = ("runtime_seconds", "memory_mb")


def _visible(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in _VOLATILE_KEYS}


class SessionStream:
    def __init__(self, tick_seconds: float | None = None, tracker: SessionTracker | None = None):
        self.tracker = tracker or SessionTracker(
            ops.get_sessions, timed=MEASURES.timed, late=MEASURES.loop_late,
            **({"tick_seconds": tick_seconds} if tick_seconds else {}))
        # The rows as last heard from the tracker: what clients and plugins have been told.
        self._sessions: dict[str, dict] = {}
        self.events = Events(lambda: [self.snapshot_event()])
        self._listeners: list = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._offs: list = []
        self._tidy_task: asyncio.Task | None = None

    @property
    def feed(self):
        return self.tracker.feed

    @property
    def monitor(self):
        return self.tracker.monitor

    @property
    def last_scan(self) -> list[dict]:
        return self.tracker.last_scan

    # ------------------------------------------------------------------ lifecycle

    async def startup(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._offs = [Sessions.on(name, lambda event, handle=handle: self._loop.call_soon_threadsafe(handle, event))
                      for name, handle in (("scan", self._on_scan), ("change", self._on_change))]
        await self.tracker.start()
        # Caught up before plugins listen, so they don't hear every existing session as new.
        await self._caught_up()
        self._tidy_task = asyncio.create_task(self._tidy_loop())

    async def shutdown(self) -> None:
        if self._tidy_task:
            self._tidy_task.cancel()
            await asyncio.gather(self._tidy_task, return_exceptions=True)
        await self.tracker.stop()
        for off in self._offs:
            off()
        self._offs = []

    async def refresh(self, with_meta: bool = False) -> None:
        """Have the tracker look now, and return once its changes have been pushed."""
        await self.tracker.refresh(with_meta)
        await self._caught_up()

    async def _caught_up(self) -> None:
        await asyncio.to_thread(Sessions.drain_events)
        # The scan handlers it ran were queued on this loop before this resumes.
        await asyncio.sleep(0)

    async def _tidy_loop(self) -> None:
        while True:
            await asyncio.sleep(TIDY_SECONDS)
            try:
                with MEASURES.timed("close_idle"):
                    if await asyncio.to_thread(ops.close_idle, self.list(), self.tracker.last_scan):
                        await self.refresh()
            except Exception:
                LOG.exception("Closing idle sessions failed")

    def _on_scan(self, event) -> None:
        rows = event.payload["rows"]
        self._publish_changes(rows, include_volatile=event.payload.get("include_volatile", False))
        old, self._sessions = self._sessions, rows
        self._notify_listeners(old, rows)

    def _on_change(self, event) -> None:
        """A session's state became IDLE or NON_IDLE, as GET /core/sessions/{id}/state answers it."""
        if event.session_id in self._sessions:
            self.publish({"type": "session.state", **ops.state_info(event.session_id, event.payload["new"])})

    # ------------------------------------------------------------------ reading

    def list(self) -> list[dict]:
        return list(copy.deepcopy(self._sessions).values())

    def get(self, session_id: str) -> dict | None:
        return copy.deepcopy(self._sessions.get(session_id))

    def tmux_session(self, session_id: str) -> str:
        """The tmux session to attach to. A session not seen yet is assumed to be its own ID."""
        row = self._sessions.get(session_id) or {}
        return (row.get("tmux") or {}).get("session") or session_id

    # ------------------------------------------------------------------ the events socket

    def snapshot_event(self) -> dict:
        """Every row, and each one's state as `session.state` gives it, from the tracker's own feed."""
        states = {sid: ops.state_info(sid, StateInfo.of(self.feed.latest(sid))) for sid in self._sessions}
        return {"type": "snapshot", "sessions": self.list(), "states": states}

    def subscribe(self, topics: set[str] | None = None) -> asyncio.Queue:
        """A queue of the events of `topics` (every topic by default), beginning with a snapshot when `session` is one."""
        topics = parse_topics(topics)
        return self.events.subscribe(topics, [self.snapshot_event()] if "session" in topics else [])

    def resubscribe(self, queue: asyncio.Queue, topics: set[str] | None) -> None:
        """Change a subscriber's topics; one that newly takes `session` gets a snapshot first."""
        topics = parse_topics(topics)
        if "session" in topics and "session" not in self.events.topics(queue):
            queue.put_nowait(self.snapshot_event())
        self.events.set_topics(queue, topics)

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.events.unsubscribe(queue)

    def publish(self, event: dict) -> None:
        """Send an event to the subscribers of its topic."""
        self.events.publish(event)

    def _publish_changes(self, rows: dict[str, dict], include_volatile: bool) -> None:
        for session_id in self._sessions.keys() - rows.keys():
            self.publish({"type": "session.removed", "id": session_id})
        compare = (lambda r: r) if include_volatile else _visible
        for session_id, row in rows.items():
            old = self._sessions.get(session_id)
            if old is None or compare(old) != compare(row):
                self.publish({"type": "session.upserted", "session": copy.deepcopy(row)})

    # ------------------------------------------------------------------ plugins

    def add_listener(self, listener) -> None:
        """Call `listener(event, payload)` on the event loop after each scan. It must not block."""
        self._listeners.append(listener)

    def remove_listener(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify_listeners(self, old: dict[str, dict], rows: dict[str, dict]) -> None:
        if not self._listeners:
            return
        found = [("session.closed", copy.deepcopy(old[session_id])) for session_id in old.keys() - rows.keys()]
        for session_id, row in rows.items():
            was = (old.get(session_id) or {}).get("status")
            if row["status"] == "running" and was != "running":
                found.append(("session.started", copy.deepcopy(row)))
            elif row["status"] == "exited" and was == "running":
                found.append(("session.exited", copy.deepcopy(row)))
        found.append(("scan", self.list()))
        for listener in list(self._listeners):
            for name, payload in found:
                try:
                    listener(name, payload)
                except Exception:
                    LOG.exception("Session listener failed")
