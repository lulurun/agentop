"""What this process measures of itself: fixed histograms and rings in memory, never written or sent anywhere.

It is told only names the code defines and numbers. Keep it so: never a path, id, query, text or exception message.
"""

from __future__ import annotations

import threading
import time
from bisect import bisect_left
from collections import deque
from contextlib import contextmanager
from math import ceil

# Upper bounds, in ms; one more bucket holds everything longer.
BOUNDS_MS = (0.25, 0.5, 1, 2, 3, 5, 7.5, 10, 15, 20, 30, 50, 75, 100, 150, 200, 300, 500, 750,
             1000, 2000, 5000, 10000, 30000)
MAX_ROUTES = 256
UNMATCHED, PREFLIGHT, WEB_APP, OTHER = "(unmatched)", "(preflight)", "(web app)", "(other routes)"

PASSES = ("session_tick", "session_metadata", "close_idle", "plugin_handler", "relay_sweep", "relay_project",
          "relay_health", "relay_state_load")

SLOW_KEPT = 50
# So one slow kind can't push every other out of the list.
SLOW_PER_NAME = 5
SLOW_MS = {"request": 1000.0, "pass": 2000.0, "loop_delay": 250.0}


class Histogram:
    __slots__ = ("counts", "total_ms", "max_ms", "last_ms", "last_at")

    def __init__(self) -> None:
        self.counts = [0] * (len(BOUNDS_MS) + 1)
        self.total_ms = self.max_ms = self.last_ms = 0.0
        self.last_at: float | None = None

    def add(self, ms: float) -> None:
        self.counts[bisect_left(BOUNDS_MS, ms)] += 1
        self.total_ms += ms
        self.last_ms = ms
        self.last_at = time.time()
        if ms > self.max_ms:
            self.max_ms = ms

    @property
    def samples(self) -> int:
        return sum(self.counts)

    def percentile(self, percent: float) -> float | None:
        """The upper bound of the bucket it falls in, and at most the longest seen; None without samples."""
        samples = self.samples
        if not samples:
            return None
        rank = ceil(samples * percent / 100)
        seen = 0
        for bound, count in zip(BOUNDS_MS, self.counts, strict=False):
            seen += count
            if seen >= rank:
                return min(bound, self.max_ms)
        return self.max_ms


class Requests(Histogram):
    """One route's requests. Refused is a 4xx, failed a 5xx, unanswered one whose client left first."""

    __slots__ = ("refused", "failed", "unanswered")

    def __init__(self) -> None:
        super().__init__()
        self.refused = self.failed = self.unanswered = 0


class Pass(Histogram):
    __slots__ = ("failed", "running")

    def __init__(self) -> None:
        super().__init__()
        self.failed = self.running = 0


class Terminals:
    """The open terminal sockets' own counters (terminal._Flow), and the sums of those that closed."""

    def __init__(self) -> None:
        self.open: set = set()
        self.opened = self._sent = self._received = 0

    def add(self, flow) -> None:
        self.open.add(flow)
        self.opened += 1

    def remove(self, flow) -> None:
        if flow in self.open:
            self.open.remove(flow)
            self._sent += flow.sent
            self._received += flow.received

    @property
    def sent(self) -> int:
        return self._sent + sum(f.sent for f in self.open)

    @property
    def received(self) -> int:
        return self._received + sum(f.received for f in self.open)


class Measures:
    """Requests, the loop's delay and terminals are kept on the event loop's thread; passes and slow ones on any."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Begin again, as a service does when it starts: a restart in place keeps the process and its CPU time."""
        self.started_at = time.time()
        self._cpu_before = time.process_time()
        self.routes: dict[tuple[str | None, str], Requests] = {}
        self.in_flight = 0
        self.loop_delay = Histogram()
        self.terminals = Terminals()
        self.passes = {name: Pass() for name in PASSES}
        self._slow: deque[dict] = deque(maxlen=SLOW_KEPT)

    def cpu_seconds(self) -> float:
        return time.process_time() - self._cpu_before

    def request(self, method: str | None, route: str, ms: float, status: int) -> None:
        """`route` is a template or one of the names above, never the path asked for. Status 0: no answer."""
        key = (method, route)
        found = self.routes.get(key)
        if found is None:
            # One place is left for the routes that no longer fit.
            if len(self.routes) >= MAX_ROUTES - 1:
                key = (None, OTHER)
            found = self.routes.setdefault(key, Requests())
        found.add(ms)
        if status >= 500:
            found.failed += 1
        elif status >= 400:
            found.refused += 1
        elif not status:
            found.unanswered += 1
        if ms >= SLOW_MS["request"]:
            self._add_slow("request", f"{key[0]} {key[1]}" if key[0] else key[1], ms)

    def loop_late(self, seconds: float) -> None:
        """How much later than asked the event loop woke a timer."""
        ms = max(0.0, seconds * 1000)
        self.loop_delay.add(ms)
        if ms >= SLOW_MS["loop_delay"]:
            self._add_slow("loop_delay", "event loop", ms)

    @contextmanager
    def timed(self, name: str, expected: tuple[type[BaseException], ...] = ()):
        """Time a pass of PASSES, as a `with` or a decorator. An `expected` error, such as a lock held, isn't a failure."""
        found = self.passes[name]
        with self._lock:
            found.running += 1
        started = time.perf_counter()
        failed = False
        try:
            yield
        except Exception as exc:
            failed = not isinstance(exc, expected)
            raise
        finally:
            ms = (time.perf_counter() - started) * 1000
            with self._lock:
                found.add(ms)
                found.running -= 1
                found.failed += failed
            if ms >= SLOW_MS["pass"]:
                self._add_slow("pass", name, ms)

    def _add_slow(self, kind: str, name: str, ms: float) -> None:
        with self._lock:
            same = [entry for entry in self._slow if entry["kind"] == kind and entry["name"] == name]
            if len(same) >= SLOW_PER_NAME:
                self._slow.remove(same[0])
            self._slow.append({"kind": kind, "name": name, "ended_at": time.time(), "ms": ms})

    def slow(self) -> list[dict]:
        """Newest first."""
        with self._lock:
            return [dict(entry) for entry in reversed(self._slow)]


MEASURES = Measures()
