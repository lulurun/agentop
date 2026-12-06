"""SessionStream: the core's session events, pushed to the events socket's clients and to plugins.

It starts the core's SessionTracker with the service and listens to its `scan`; it acts on no session itself (ops does).
"""

from __future__ import annotations

import asyncio
import copy
import logging

from agentop import ops
from agentop.core import Sessions, SessionTracker

LOG = logging.getLogger(__name__)

# About a minute, at the tracker's two-second tick.
TIDY_SECONDS = 60.0
_VOLATILE_KEYS = ("runtime_seconds", "memory_mb")


def _visible(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in _VOLATILE_KEYS}


class SessionStream:
    def __init__(self, tick_seconds: float | None = None, tracker: SessionTracker | None = None):
        self.tracker = tracker or SessionTracker(ops.get_sessions, **({"tick_seconds": tick_seconds} if tick_seconds else {}))
        # The rows as last heard from the tracker: what clients and plugins have been told.
        self._sessions: dict[str, dict] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._listeners: list = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._off = None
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
        self._off = Sessions.on("scan", lambda event: self._loop.call_soon_threadsafe(self._on_scan, event))
        await self.tracker.start()
        # Caught up before plugins listen, so they don't hear every existing session as new.
        await self._caught_up()
        self._tidy_task = asyncio.create_task(self._tidy_loop())

    async def shutdown(self) -> None:
        if self._tidy_task:
            self._tidy_task.cancel()
            await asyncio.gather(self._tidy_task, return_exceptions=True)
        await self.tracker.stop()
        if self._off:
            self._off()
            self._off = None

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
                if await asyncio.to_thread(ops.close_idle, self.list(), self.tracker.last_scan):
                    await self.refresh()
            except Exception:
                LOG.exception("Closing idle sessions failed")

    def _on_scan(self, event) -> None:
        rows = event.payload["rows"]
        self._publish_changes(rows, include_volatile=event.payload.get("include_volatile", False))
        old, self._sessions = self._sessions, rows
        self._notify_listeners(old, rows)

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
        return {"type": "snapshot", "sessions": self.list()}

    def subscribe(self) -> asyncio.Queue:
        """A queue of events, beginning with a full snapshot."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        queue.put_nowait(self.snapshot_event())
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: dict) -> None:
        """Send an event to every events socket."""
        for queue in self._subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # A client this far behind is better served by starting over.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(self.snapshot_event())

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
