"""What GET /conn/diagnostics answers, read when asked: the process, tmux and MEASURES.

What can't be read is None and named in `unavailable` with a fixed reason, never 0 and never an error's own text.
"""

from __future__ import annotations

import asyncio
import platform
import sys
import time

import psutil

from agentop.core import Sessions
from agentop.measure import BOUNDS_MS, MAX_ROUTES, MEASURES, SLOW_KEPT, SLOW_MS, SLOW_PER_NAME, Histogram

FORMAT = 1
# While someone is looking, the loop's delay is sampled this often, and this long after they last asked.
PROBE_SECONDS = 0.1
WATCH_SECONDS = 15.0
TMUX_WAIT_SECONDS = 2.0

NOT_GIVEN = "This platform does not give it"
_UNREADABLE = (psutil.Error, OSError, AttributeError, NotImplementedError)


def _timing(found: Histogram) -> dict:
    samples = found.samples
    return {
        "samples": samples,
        "mean_ms": found.total_ms / samples if samples else None,
        "p50_ms": found.percentile(50),
        "p95_ms": found.percentile(95),
        "p99_ms": found.percentile(99),
        "max_ms": found.max_ms if samples else None,
        "total_ms": found.total_ms,
        "buckets": list(found.counts),
    }


class _Reader:
    """Reads one number at a time, noting why one is missing."""

    def __init__(self) -> None:
        self.unavailable: list[dict[str, str]] = []

    def missing(self, metric: str, reason: str) -> None:
        self.unavailable.append({"metric": metric, "reason": reason})

    def read(self, metric: str, get):
        try:
            return get()
        except _UNREADABLE:
            self.missing(metric, NOT_GIVEN)
            return None


def _open_files_limit() -> int | None:
    import resource

    limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    return None if limit == resource.RLIM_INFINITY else limit


def _process(reader: _Reader) -> dict:
    me = psutil.Process()
    try:
        limit = _open_files_limit()
        if limit is None:
            reader.missing("process.open_files_limit", "No limit is set")
    except (ImportError, *_UNREADABLE):
        limit = None
        reader.missing("process.open_files_limit", NOT_GIVEN)
    return {
        "cpu_seconds": MEASURES.cpu_seconds(),
        "memory_bytes": reader.read("process.memory_bytes", lambda: me.memory_info().rss),
        "threads": reader.read("process.threads", me.num_threads),
        "open_files": reader.read("process.open_files", lambda: me.num_fds()),
        "open_files_limit": limit,
    }


def _read_tmux(pids: list[int]) -> tuple[dict, list[dict]]:
    reader = _Reader()
    found = {"server_memory_bytes": None, "server_cpu_seconds": None}
    pid = Sessions.tmux_server_pid()
    if pid is None:
        for name in found:
            reader.missing(f"tmux.{name}", "No tmux server is running, or it did not say")
    else:
        found["server_memory_bytes"] = reader.read("tmux.server_memory_bytes", lambda: psutil.Process(pid).memory_info().rss)
        found["server_cpu_seconds"] = reader.read(
            "tmux.server_cpu_seconds", lambda: sum(psutil.Process(pid).cpu_times()[:2]))
    memory = 0
    for client in pids:
        try:
            memory += psutil.Process(client).memory_info().rss
        except psutil.NoSuchProcess:
            pass  # Detached meanwhile.
        except _UNREADABLE:
            memory = None
            reader.missing("tmux.clients_memory_bytes", NOT_GIVEN)
            break
    return {**found, "clients": len(pids), "clients_memory_bytes": memory}, reader.unavailable


class Diagnostics:
    def __init__(self) -> None:
        self._reading: asyncio.Future | None = None
        self._asked = 0.0
        self._began: float | None = None
        self._watch_until = 0.0
        self._probing = False

    async def answer(self, commit: str | None, version: str, api_version: int, events: dict, listings: dict) -> dict:
        self._watch()
        reader = _Reader()
        tmux, wait = await self._tmux(reader)
        now, terminals = time.time(), MEASURES.terminals
        process = {**_process(reader), "shared_thread_wait_ms": wait}
        return {
            "format": FORMAT,
            "taken_at": now,
            "started_at": MEASURES.started_at,
            "uptime_seconds": max(0.0, now - MEASURES.started_at),
            "service": {"version": version, "commit": commit, "api_version": api_version,
                        "python": platform.python_version(), "platform": sys.platform},
            "process": process,
            "tmux": tmux,
            "requests": {
                "in_flight": MEASURES.in_flight,
                "routes": [
                    {"method": method, "route": route, "refused": r.refused, "failed": r.failed,
                     "unanswered": r.unanswered, **_timing(r)}
                    for (method, route), r in sorted(MEASURES.routes.items(), key=lambda item: -item[1].total_ms)
                ],
            },
            "loop_delay": _timing(MEASURES.loop_delay),
            "terminals": {
                "open": len(terminals.open),
                "paused": sum(f.paused for f in terminals.open),
                "read_only": sum(f.read_only for f in terminals.open),
                "opened": terminals.opened,
                "sent_bytes": terminals.sent,
                "received_bytes": terminals.received,
            },
            "events": events,
            "listings": listings,
            "passes": [
                {"name": name, "failed": p.failed, "running": p.running,
                 "last_ms": p.last_ms if p.last_at else None, "last_at": p.last_at, **_timing(p)}
                for name, p in MEASURES.passes.items()
            ],
            "slow": MEASURES.slow(),
            "limits": {"bucket_bounds_ms": list(BOUNDS_MS), "routes": MAX_ROUTES, "slow": SLOW_KEPT,
                       "slow_per_name": SLOW_PER_NAME, "slow_ms": SLOW_MS},
            "unavailable": reader.unavailable,
        }

    async def _tmux(self, reader: _Reader) -> tuple[dict, float | None]:
        """tmux's numbers, and how long the read waited for one of the threads that blocking work shares."""
        if self._reading is None or self._reading.done():
            pids = [f.pid for f in MEASURES.terminals.open if f.pid]
            self._asked, self._began = time.perf_counter(), None

            def read():
                self._began = time.perf_counter()
                return _read_tmux(pids)

            self._reading = asyncio.ensure_future(asyncio.to_thread(read))
        # Not cancelled when it is late: the next to ask waits for the same read, so a stuck one never piles up.
        reading = self._reading
        await asyncio.wait({reading}, timeout=TMUX_WAIT_SECONDS)
        wait = (self._began - self._asked) * 1000 if self._began is not None else None
        if wait is None:
            reader.missing("process.shared_thread_wait_ms", f"No shared thread was free within {TMUX_WAIT_SECONDS:g} s")
        if reading.done() and reading.exception() is None:
            found, unavailable = reading.result()
            reader.unavailable += unavailable
            return found, wait
        late = "tmux did not answer in time" if wait is not None else "No shared thread was free to ask"
        clients = [f.pid for f in MEASURES.terminals.open if f.pid]
        names = ("server_memory_bytes", "server_cpu_seconds", "clients_memory_bytes")
        for name in names:
            reader.missing(f"tmux.{name}", late)
        return {**dict.fromkeys(names), "clients": len(clients)}, wait

    def _watch(self) -> None:
        self._watch_until = time.perf_counter() + WATCH_SECONDS
        if not self._probing:
            self._probing = True
            self._arm()

    def _arm(self) -> None:
        due = time.perf_counter() + PROBE_SECONDS
        asyncio.get_running_loop().call_later(PROBE_SECONDS, self._probe, due)

    def _probe(self, due: float) -> None:
        now = time.perf_counter()
        MEASURES.loop_late(now - due)
        if now < self._watch_until:
            self._arm()
        else:
            self._probing = False
