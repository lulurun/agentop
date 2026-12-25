"""SessionTracker: the service's watch over every session, published as core events (docs/0_02_core.md 8.5).

Core events are heard only in the process that emits them, so the service runs one tracker. On a tick it merges tmux,
the live processes and the records into rows, runs the status monitor and its feed socket, and emits what changed:
update, remove and scan for every row, start for a session this process didn't start itself, stop, and change (idle).
What the tools' transcripts say (metadata) is read apart from the ticks, so a slow read holds nothing else up.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from functools import partial
from typing import NamedTuple

import psutil

from agentop.paths import state_dir

from . import events
from . import records as registry
from .models import StateInfo
from .session import Session, agent_gone, settle_interrupted
from .sessions import Sessions
from .status import feed as status_feed
from .status.monitor import Monitor
from .tmux import Session as TmuxSession

LOG = logging.getLogger(__name__)

TICK_SECONDS = 2.0
META_EVERY_TICKS = 5
PRUNE_EVERY_TICKS = 300
# How long a due tick waits for the metadata read to publish, before it publishes without it.
META_GRACE_SECONDS = 0.5

META_KEYS = ("session_id", "ai_title", "token_usage", "bridge_url", "bridge_session_id", "remote_name", "claude_status")
# Change on nearly every tick, so they are only published with metadata.
VOLATILE_KEYS = ("runtime_seconds", "memory_mb")

_PID_SUFFIX = re.compile(r"-\d+$")

Scan = Callable[[bool], list[dict]]
# A context manager timing the named pass, and what hears how late, in seconds, the loop woke the tick.
Timed = Callable[[str], AbstractContextManager]
Late = Callable[[float], None]


def _base_row(session_id: str, record: dict, tmux_sessions: dict[str, int]) -> dict:
    attached = tmux_sessions.get(session_id)
    return {
        "id": session_id,
        "display_name": record.get("display_name") or _PID_SUFFIX.sub("", session_id),
        "description": record.get("description") or "",
        "tool": record.get("tool"),
        "status": "exited",
        "step": None,
        "error": None,
        "managed": bool(record.get("managed") or record.get("status")),
        "project": record.get("project"),
        "readonly": bool(record.get("readonly")),
        "human_input": record.get("human_input", "normal"),
        "human_input_notice": record.get("human_input_notice", ""),
        "counted": record.get("counted", True) is not False,
        "attachable": attached is not None,
        "cwd": record.get("work_dir") or "",
        "created_at": record.get("created_at"),
        "pid": None,
        "runtime_seconds": None,
        "memory_mb": None,
        "tmux": {"session": session_id, "clients": attached} if attached is not None else None,
    }


def merge_sessions(
    scan: list[dict],
    tmux_sessions: dict[str, int],
    records: dict[str, dict],
    meta: dict[str, dict],
    now: float,
) -> dict[str, dict]:
    """Combine the three sources into rows keyed by session ID."""
    rows: dict[str, dict] = {}

    for s in scan:
        session_id = s["name"]
        record = records.get(session_id, {})
        row = _base_row(session_id, record, tmux_sessions)
        tmux_name = (s.get("tmux") or {}).get("session")
        attached = tmux_sessions.get(tmux_name) if tmux_name else None
        row.update(
            {
                "tool": s.get("tool") or row["tool"],
                "status": "running",
                "display_name": row["display_name"] if s.get("managed") else session_id,
                "managed": bool(s.get("managed")),
                "attachable": attached is not None,
                "cwd": s.get("cwd") or row["cwd"],
                "created_at": row["created_at"] or now - (s.get("runtime_seconds") or 0),
                "pid": s.get("pid"),
                "runtime_seconds": s.get("runtime_seconds"),
                "memory_mb": s.get("memory_mb"),
                "tmux": {"session": tmux_name, "clients": attached} if attached is not None else None,
            }
        )
        rows[session_id] = row

    for session_id, record in records.items():
        if session_id in rows:
            continue
        alive = session_id in tmux_sessions
        failed = record.get("status") == "failed"
        if failed or (alive and (record.get("managed") or record.get("status"))):
            row = _base_row(session_id, record, tmux_sessions)
            if failed:
                row.update(status="failed", error=record.get("error"), failure=record.get("failure"))
            elif record.get("status") == "starting":
                row.update(status="starting", step=record.get("step"))
            rows[session_id] = row

    for session_id, row in rows.items():
        row.update(meta.get(session_id, {}))

    return rows


def visible(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in VOLATILE_KEYS}


def counts_as_active(row: dict) -> bool:
    """Whether a row takes one of the max_active places: a session agentop started, still listed, that its plugin counts."""
    return bool(row.get("managed")) and row.get("counted", True)


def _process_started(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def agent_fields(rows: dict[str, dict], records: dict[str, dict]) -> dict[str, dict]:
    """What to add to each managed session's record so History can list and resume it once it ends.

    The tool's own session ID when the listing has it; else the agent's pid and
    start time, from which the tool's records give it later (history.resolve_agent_ids).
    A record from before agentop kept the directory gets it from the running session.
    """
    updates = {}
    for name, row in rows.items():
        record = records.get(name)
        if not record or not row.get("managed"):
            continue
        fields = {}
        if row.get("session_id"):
            fields["agent_session_id"] = row["session_id"]
        if row.get("ai_title"):
            fields["ai_title"] = row["ai_title"]
        if row.get("tool") and not record.get("tool"):
            fields["tool"] = row["tool"]
        if row.get("cwd") and not record.get("work_dir"):
            fields["work_dir"] = row["cwd"]
        if row.get("pid") and row["pid"] != record.get("agent_pid"):
            started = _process_started(row["pid"])
            if started:
                fields.update(agent_pid=row["pid"], agent_started=started)
        changed = {k: v for k, v in fields.items() if record.get(k) != v}
        if changed:
            updates[name] = changed
    return updates


class _MetaRead(NamedTuple):
    began: float
    records: dict[str, dict]
    scan: list[dict]


def _still_wanted(fields: dict, before: dict | None, record: dict) -> dict:
    """The fields of a metadata read that nothing newer replaced since it began; `before` is the record then."""
    if before is not None and before.get("created_at") != record.get("created_at"):
        return {}
    return {k: v for k, v in fields.items() if record.get(k) == (before or {}).get(k) and record.get(k) != v}


def _status_changed(session_id: str, old, new) -> None:
    events.emit("change", session_id, old=StateInfo.of(old) if old else None, new=StateInfo.of(new))


class SessionTracker:
    """Watches sessions for the service and emits core events. `scan(with_meta)` lists the running agents (ops.get_sessions)."""

    def __init__(self, scan: Scan, tick_seconds: float = TICK_SECONDS, timed: Timed = nullcontext, late: Late = lambda _: None):
        self._scan = scan
        self._timed = timed
        self._late = late
        self.tick_seconds = tick_seconds
        self.last_scan: list[dict] = []
        self.last_updated = 0.0
        self._rows: dict[str, dict] = {}
        self._meta: dict[str, dict] = {}
        self._meta_pids: dict[str, int] = {}
        # Held for a whole publication, so a finished start can never be overwritten
        # by a merge of data collected before it finished.
        self._lock = asyncio.Lock()
        # One metadata pass at a time, published in the order read.
        self._meta_lock = asyncio.Lock()
        self._meta_reading: asyncio.Future | None = None
        self._meta_task: asyncio.Task | None = None
        self._ticks = 0
        self._tick_task: asyncio.Task | None = None
        self._feed_task: asyncio.Task | None = None
        self.feed = status_feed.StatusFeed()
        self.monitor = Monitor(self.feed, on_change=_status_changed)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        Sessions.use_feed(self.feed)
        await self.refresh(with_meta=True)
        await self._reconcile_interrupted_starts()
        self._tick_task = asyncio.create_task(self._tick_loop())
        self._feed_task = asyncio.create_task(self._serve_feed())

    async def stop(self) -> None:
        if Sessions.uses_feed(self.feed):
            Sessions.use_feed(None)
        for task in (self._tick_task, self._meta_task, self._feed_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _serve_feed(self) -> None:
        """Status for processes outside the service: the CLI's waits, dialogue runners."""
        try:
            await status_feed.serve(self.feed, status_feed.socket_path(state_dir()))
        except Exception:
            LOG.exception("The status feed socket stopped")
        finally:
            self.feed.clear()

    async def _reconcile_interrupted_starts(self) -> None:
        """Settle each start whose record says `starting` and whose starter has gone, as a service restart leaves it."""
        records = (await asyncio.to_thread(registry.load))["sessions"]
        settled = False
        for session_id, record in records.items():
            fields = await asyncio.to_thread(settle_interrupted, session_id, record)
            if fields:
                await asyncio.to_thread(registry.upsert_session, session_id, fields)
                settled = True
        if settled:
            await self.refresh()

    async def _tick_loop(self) -> None:
        while True:
            asked = time.perf_counter()
            await asyncio.sleep(self.tick_seconds)
            self._late(time.perf_counter() - asked - self.tick_seconds)
            self._ticks += 1
            try:
                with self._timed("session_tick"):
                    await self._tick()
            except Exception:
                LOG.exception("Session refresh failed")

    async def _tick(self) -> None:
        due = self._ticks % META_EVERY_TICKS == 0
        if due and (self._meta_task is None or self._meta_task.done()):
            self._meta_task = asyncio.create_task(self._meta_pass())
            done, _ = await asyncio.wait({self._meta_task}, timeout=META_GRACE_SECONDS)
            if done and self._meta_task.result():
                return
        async with self._lock:
            await self._refresh_locked(volatile=due)

    async def _meta_pass(self) -> bool:
        try:
            with self._timed("session_metadata"):
                await self.refresh(with_meta=True)
        except Exception:
            LOG.exception("Reading what the sessions are doing failed")
            return False
        return True

    # ------------------------------------------------------------------ reading

    def list(self) -> list[dict]:
        return list(copy.deepcopy(self._rows).values())

    def get(self, session_id: str) -> dict | None:
        return copy.deepcopy(self._rows.get(session_id))

    def _collect(self, with_meta: bool):
        tmux_sessions = TmuxSession.list_all()
        records = registry.load()["sessions"]
        scan = self._scan(with_meta)
        running = {s["name"] for s in scan}
        # A tmux session ends with its agent, whoever ended that. Not judged after a metadata
        # read: it can take so long that the records it began with are out of date.
        gone = [] if with_meta else [n for n in tmux_sessions or {} if n not in running and agent_gone(records.get(n, {}))]
        for name in gone:
            TmuxSession.kill(name)
            del tmux_sessions[name]
        return tmux_sessions, records, scan

    # ------------------------------------------------------------------ refreshing

    async def refresh(self, with_meta: bool = False) -> None:
        """Look now and publish. `with_meta` first reads what the tools say, which can be slow, without the publication lock."""
        if not with_meta:
            async with self._lock:
                await self._refresh_locked()
            return
        async with self._meta_lock:
            read = await self._read_meta()
            if read is None:
                LOG.warning("Could not list tmux sessions; keeping the last known state")
                return
            async with self._lock:
                await self._refresh_locked(volatile=True, read=read)

    async def _read_meta(self) -> _MetaRead | None:
        # A cancelled caller leaves its thread reading: wait for it rather than start another.
        while self._meta_reading is not None and not self._meta_reading.done():
            await asyncio.wait([self._meta_reading])
        loop = asyncio.get_running_loop()
        reading = self._meta_reading = loop.create_future()

        def settle(result, error) -> None:
            if not reading.done():
                if error is None:
                    reading.set_result(result)
                else:
                    reading.set_exception(error)
                    reading.exception()

        def run() -> None:
            result = error = None
            try:
                began = time.time()
                tmux_sessions, records, scan = self._collect(True)
                if tmux_sessions is not None:
                    result = _MetaRead(began, records, scan)
            except BaseException as exc:  # noqa: BLE001  # handed to the awaiting task
                error = exc
            try:
                loop.call_soon_threadsafe(settle, result, error)
            except RuntimeError:
                pass  # The loop has closed.

        # A daemon, unlike the loop's own threads: a shutdown doesn't wait for a long read.
        threading.Thread(target=run, name="agentop-session-meta", daemon=True).start()
        return await asyncio.shield(reading)

    def _apply_meta(self, read: _MetaRead, scan: list[dict], records: dict[str, dict]) -> None:
        """Keep what a read found for the sessions that are still the processes it read."""
        now = {s["name"]: s for s in scan}
        for found in read.scan:
            name, pid = found["name"], found.get("pid")
            if found.get("meta_failed"):
                continue
            current = now.get(name)
            if current is None:
                # Exited, and not replaced.
                if records.get(name, {}).get("agent_pid") != pid:
                    continue
            elif current.get("pid") != pid or (_process_started(pid) or 0) > read.began:
                continue
            # An exited session keeps the ID it can be resumed with.
            self._meta[name] = {k: found[k] for k in META_KEYS if k in found}
            self._meta_pids[name] = pid

    def _record_meta(self, read: _MetaRead, rows: dict[str, dict], records: dict[str, dict]) -> None:
        # A session that ended during the read still gets its ID on its own record, for History.
        ended = {s["name"]: {**s, "managed": True} for s in read.scan
                 if s["name"] not in rows and records.get(s["name"], {}).get("agent_pid") == s.get("pid")}
        for name, fields in agent_fields({**ended, **rows}, records).items():
            registry.update_session(name, partial(_still_wanted, fields, read.records.get(name)))

    async def _refresh_locked(self, volatile: bool = False, read: _MetaRead | None = None) -> None:
        tmux_sessions, records, scan = await asyncio.to_thread(self._collect, False)
        if tmux_sessions is None:
            LOG.warning("Could not list tmux sessions; keeping the last known state")
            return

        # Another process under the same name: what was read about the last one isn't its.
        for found in scan:
            if self._meta_pids.get(found["name"], found.get("pid")) != found.get("pid"):
                del self._meta[found["name"]], self._meta_pids[found["name"]]
        if read is not None:
            self._apply_meta(read, scan, records)
        self.last_scan = scan
        self.last_updated = time.time()

        rows = merge_sessions(scan, tmux_sessions, records, self._meta, time.time())
        self._meta = {k: v for k, v in self._meta.items() if k in rows}
        self._meta_pids = {k: v for k, v in self._meta_pids.items() if k in self._meta}
        if read is not None:
            await asyncio.to_thread(self._record_meta, read, rows, records)
        old, self._rows = self._rows, rows
        await asyncio.to_thread(self.monitor.tick, self.list())
        self._emit_changes(old, rows, volatile, scan)

        if self._ticks % PRUNE_EVERY_TICKS == 0:
            await asyncio.to_thread(registry.mark_ended_and_prune, set(tmux_sessions))

    def _emit_changes(self, old: dict[str, dict], rows: dict[str, dict], volatile: bool, scan: list[dict]) -> None:
        for session_id in old.keys() - rows.keys():
            events.emit("remove", session_id, row=copy.deepcopy(old[session_id]))
            if old[session_id].get("status") == "running":
                events.forget_start(session_id)
                events.emit("stop", session_id, row=copy.deepcopy(old[session_id]))
        compare = (lambda r: r) if volatile else visible
        for session_id, row in rows.items():
            was = old.get(session_id)
            if was is None or compare(was) != compare(row):
                events.emit("update", session_id, row=copy.deepcopy(row))
            if row["status"] == "running" and (was or {}).get("status") != "running" and events.first_start(session_id):
                found = next((s for s in scan if s["name"] == session_id), None)
                record = registry.load(closed=True)["sessions"].get(session_id)
                if found and record:
                    events.emit("start", session_id, session=Session(record, found), row=copy.deepcopy(row))
        events.emit("scan", "", rows=copy.deepcopy(rows), include_volatile=volatile)
