"""One side of a dialogue: types a turn into its session, and reads the screen once the turn has ended."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from agentop.core import Sessions, SessionState
from agentop.core.tmux import CapturePane

LOG = logging.getLogger(__name__)

_POLL_INTERVAL = 2.0
_STATUS_POLL = 0.5
_TIMEOUT = 1800.0


class Actor:
    def __init__(
        self,
        session: str,
        name: str,
        idle_seconds: float = 5.0,
        *,
        send_text: Callable[[str, str], None],
    ):
        """`send_text(session, text)` types into the tool: its Harness.deliver, since each tool takes a paste its own way."""
        self.session = session
        self.name = name
        self.idle_seconds = idle_seconds
        self._send_text = send_text
        self._stop: threading.Event | None = None
        self._before_send = 0.0
        self._sent = False

    def attach(self, stop_event: threading.Event) -> Actor:
        self._stop = stop_event
        return self

    def send(self, text: str) -> None:
        self._before_send = time.time()
        self._sent = True
        self._send_text(self.session, text)

    def receive(self) -> str | None:
        """The scrollback once the turn sent last has ended; before any, once the screen has been still for idle_seconds."""
        if self._sent:
            return self._receive_status()
        deadline = time.monotonic() + _TIMEOUT
        last_screen: str | None = None
        last_change = time.monotonic()
        while not self._stop.is_set() and time.monotonic() < deadline:
            time.sleep(_POLL_INTERVAL)
            if self._stop.is_set():
                return None
            screen = CapturePane.screen(self.session)
            if screen != last_screen:
                last_screen = screen
                last_change = time.monotonic()
            elif last_screen is not None and time.monotonic() - last_change >= self.idle_seconds:
                return CapturePane.scrollback(self.session)
        return None

    def _receive_status(self) -> str | None:
        deadline = time.monotonic() + _TIMEOUT
        while not self._stop.is_set() and time.monotonic() < deadline:
            state = Sessions.state_info(self.session)
            if state.state == SessionState.IDLE and state.since >= self._before_send:
                return CapturePane.scrollback(self.session)
            self._stop.wait(_STATUS_POLL)
        return None
