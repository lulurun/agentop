"""The core's hooks, heard in this process: start, stop, clear, send_message and change, and the service tracker's update, remove and scan."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

LOG = logging.getLogger(__name__)

EVENTS = ("start", "stop", "clear", "send_message", "change", "update", "remove", "scan")


@dataclass(frozen=True)
class Event:
    name: str
    session_id: str
    payload: dict = field(default_factory=dict)


Handler = Callable[[Event], None]

_handlers: dict[str, list[tuple[str | None, Handler]]] = {name: [] for name in EVENTS}
_lock = threading.Lock()
_queue: queue.Queue[Event] = queue.Queue()
_worker: threading.Thread | None = None


def on(name: str, handler: Handler, session_id: str | None = None) -> Callable[[], None]:
    """Call `handler` for each `name` event, of one session or all. Returns the call that stops it."""
    if name not in EVENTS:
        raise ValueError(f"No core event called {name}")
    entry = (session_id, handler)
    with _lock:
        _handlers[name].append(entry)

    def off() -> None:
        with _lock:
            if entry in _handlers[name]:
                _handlers[name].remove(entry)

    return off


_started: set[str] = set()


def first_start(session_id: str) -> bool:
    """True once per session: Sessions.start in this process and the service's tracker both see a start, and only one announces it."""
    with _lock:
        if session_id in _started:
            return False
        _started.add(session_id)
        return True


def forget_start(session_id: str) -> None:
    with _lock:
        _started.discard(session_id)


def emit(name: str, session_id: str, **payload) -> None:
    """Hand an event to the handlers, on the event thread: whoever emits it never waits on them."""
    global _worker
    with _lock:
        if not any(sid in (None, session_id) for sid, _ in _handlers[name]):
            return
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="agentop-core-events", daemon=True)
            _worker.start()
    _queue.put(Event(name, session_id, payload))


def _run() -> None:
    while True:
        event = _queue.get()
        with _lock:
            handlers = [h for sid, h in _handlers[event.name] if sid in (None, event.session_id)]
        for handler in handlers:
            try:
                handler(event)
            except Exception:
                LOG.exception("A %s handler failed", event.name)
        _queue.task_done()


def drain(timeout: float = 5.0) -> None:
    """Wait until every event emitted so far has been handled, as a test does before it looks."""
    done = threading.Event()
    threading.Thread(target=lambda: (_queue.join(), done.set()), daemon=True).start()
    done.wait(timeout)
