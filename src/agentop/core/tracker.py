"""SessionTracker: the service's watch over every session, published as core events (docs/0_02_core.md 8.5).

Core events are heard only in the process that emits them, so the service runs one tracker. On a tick it merges tmux,
the live processes and the records into rows, runs the status monitor and its feed socket, and emits what changed:
update, remove and scan for every row, start for a session this process didn't start itself, stop, and change (idle).
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from collections.abc import Callable

import psutil

from agentop.paths import state_dir

from . import events
from . import feed as status_feed
from . import records as registry
from .models import Session, StateInfo
from .monitor import Monitor
from .tmux import Session as TmuxSession

LOG = logging.getLogger(__name__)

TICK_SECONDS = 2.0
META_EVERY_TICKS = 5
PRUNE_EVERY_TICKS = 300

META_KEYS = ("session_id", "ai_title", "token_usage", "bridge_url", "bridge_session_id", "remote_name", "claude_status")
# Change on nearly every tick, so they are only published with metadata.
VOLATILE_KEYS = ("runtime_seconds", "memory_mb")

_PID_SUFFIX = re.compile(r"-\d+$")

Scan = Callable[[bool], list[dict]]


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
    starting: dict[str, dict],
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
                row.update(status="failed", error=record.get("error"))
            rows[session_id] = row

    for session_id, row in rows.items():
        row.update(meta.get(session_id, {}))

    for session_id, record in starting.items():
        row = rows.get(session_id) or _base_row(session_id, record, tmux_sessions)
        row.update(status="starting", step=record.get("step"), error=None)
        rows[session_id] = row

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


def _status_changed(session_id: str, old, new) -> None:
    events.emit("change", session_id, old=StateInfo.of(old) if old else None, new=StateInfo.of(new))


class SessionTracker:
    """Watches sessions for the service and emits core events. `scan(with_meta)` lists the running agents (ops.get_sessions)."""

    def __init__(self, scan: Scan, tick_seconds: float = TICK_SECONDS):
        self._scan = scan
        self.tick_seconds = tick_seconds
        self.last_scan: list[dict] = []
        self.last_updated = 0.0
        self._rows: dict[str, dict] = {}
        # Starts this process runs in the background itself; merged in as `starting` rows.
        self._starting: dict[str, dict] = {}
        self._meta: dict[str, dict] = {}
        # Held for a whole refresh, so a finished start can never be overwritten
        # by a merge of data collected before it finished.
        self._lock = asyncio.Lock()
        self._ticks = 0
        self._tick_task: asyncio.Task | None = None
        self._feed_task: asyncio.Task | None = None
        self.feed = status_feed.StatusFeed()
        self.monitor = Monitor(self.feed, on_change=_status_changed)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        from .sessions import Sessions

        Sessions.use_feed(self.feed)
        await self.refresh(with_meta=True)
        await self._reconcile_interrupted_starts()
        self._tick_task = asyncio.create_task(self._tick_loop())
        self._feed_task = asyncio.create_task(self._serve_feed())

    async def stop(self) -> None:
        from .sessions import Sessions

        if Sessions.uses_feed(self.feed):
            Sessions.use_feed(None)
        for task in (self._tick_task, self._feed_task):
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
        """A start cannot survive a restart: its record says `starting`, with nothing running it."""
        records = (await asyncio.to_thread(registry.load))["sessions"]
        interrupted = [k for k, v in records.items() if v.get("status") == "starting" and k not in self._starting]
        for session_id in interrupted:
            if self._rows.get(session_id, {}).get("pid"):
                fields = {"status": "running", "step": None}
            else:
                fields = {"status": "failed", "step": None, "error": "Interrupted by a service restart"}
            await asyncio.to_thread(registry.upsert_session, session_id, fields)
        if interrupted:
            await self.refresh()

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick_seconds)
            self._ticks += 1
            try:
                await self.refresh(with_meta=self._ticks % META_EVERY_TICKS == 0)
            except Exception:
                LOG.exception("Session refresh failed")

    # ------------------------------------------------------------------ starts run here

    def begin_start(self, session_id: str, record: dict) -> None:
        """Show a start this process is running as a `starting` row from the next refresh on."""
        self._starting[session_id] = record

    def set_step(self, session_id: str, step: str) -> dict | None:
        """Note a running start's step; answers its row, now showing it, or None."""
        record, row = self._starting.get(session_id), self._rows.get(session_id)
        if record is None or row is None:
            return None
        record["step"] = row["step"] = step
        events.emit("update", session_id, row=copy.deepcopy(row))
        return copy.deepcopy(row)

    def end_start(self, session_id: str) -> None:
        self._starting.pop(session_id, None)

    def starting_project(self, session_id: str) -> str | None:
        return (self._starting.get(session_id) or {}).get("project")

    # ------------------------------------------------------------------ reading

    def list(self) -> list[dict]:
        return list(copy.deepcopy(self._rows).values())

    def get(self, session_id: str) -> dict | None:
        return copy.deepcopy(self._rows.get(session_id))

    def _collect(self, with_meta: bool):
        tmux_sessions = TmuxSession.list_all()
        records = registry.load()["sessions"]
        return tmux_sessions, records, self._scan(with_meta)

    # ------------------------------------------------------------------ refreshing

    async def refresh(self, with_meta: bool = False) -> None:
        async with self._lock:
            await self._refresh_locked(with_meta)

    async def _refresh_locked(self, with_meta: bool) -> None:
        tmux_sessions, records, scan = await asyncio.to_thread(self._collect, with_meta)
        if tmux_sessions is None:
            LOG.warning("Could not list tmux sessions; keeping the last known state")
            return

        if with_meta:
            # Merged, not replaced: an exited session keeps the ID it can be resumed with.
            self._meta.update({s["name"]: {k: s[k] for k in META_KEYS if k in s} for s in scan})
        self.last_scan = scan
        self.last_updated = time.time()

        rows = merge_sessions(scan, tmux_sessions, records, self._starting, self._meta, time.time())
        self._meta = {k: v for k, v in self._meta.items() if k in rows}
        if with_meta:
            for name, fields in agent_fields(rows, records).items():
                await asyncio.to_thread(registry.upsert_session, name, fields)
        old, self._rows = self._rows, rows
        await asyncio.to_thread(self.monitor.tick, self.list())
        self._emit_changes(old, rows, with_meta, scan)

        if self._ticks % PRUNE_EVERY_TICKS == 0:
            await asyncio.to_thread(registry.mark_ended_and_prune, set(tmux_sessions))

    def _emit_changes(self, old: dict[str, dict], rows: dict[str, dict], with_meta: bool, scan: list[dict]) -> None:
        for session_id in old.keys() - rows.keys():
            events.emit("remove", session_id, row=copy.deepcopy(old[session_id]))
            if old[session_id].get("status") == "running":
                events.forget_start(session_id)
                events.emit("stop", session_id, row=copy.deepcopy(old[session_id]))
        compare = (lambda r: r) if with_meta else visible
        for session_id, row in rows.items():
            was = old.get(session_id)
            if was is None or compare(was) != compare(row):
                events.emit("update", session_id, row=copy.deepcopy(row))
            if row["status"] == "running" and (was or {}).get("status") != "running" and events.first_start(session_id):
                found = next((s for s in scan if s["name"] == session_id), None)
                record = registry.load(closed=True)["sessions"].get(session_id)
                if found and record:
                    events.emit("start", session_id, session=Session(record, found), row=copy.deepcopy(row))
        events.emit("scan", "", rows=copy.deepcopy(rows), include_volatile=with_meta)
