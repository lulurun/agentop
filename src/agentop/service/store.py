"""SessionStore: the service's live view of sessions.

tmux says what exists, agentop.core.live what runs in it, and the registry says
what agentop knows about it. The store merges those on a tick and publishes the
differences. It also runs starts: the request returns at once, and the session
moves from `starting` to `running` or `failed` in the background.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time
from dataclasses import asdict

import psutil

from agentop import coordinator, ops, projects, starting
from agentop import paths
from agentop.core import feed as status_feed, records as registry
from agentop.core import Sessions, StateInfo
from agentop.core import events as core_events
from agentop.core.monitor import Monitor
from agentop.results import OpsError
from agentop.core.tmux import Session

LOG = logging.getLogger(__name__)

TICK_SECONDS = 2.0
DEFAULT_MAX_ACTIVE = 20
META_EVERY_TICKS = 5
# About a minute.
TIDY_EVERY_TICKS = 30
PRUNE_EVERY_TICKS = 300

META_KEYS = ("session_id", "ai_title", "token_usage", "bridge_url", "bridge_session_id", "remote_name", "claude_status")
# Change on nearly every tick, so they are only published with metadata.
_VOLATILE_KEYS = ("runtime_seconds", "memory_mb")

_RESUME_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]*")
_SLUG_INVALID = re.compile(r"[^A-Za-z0-9_-]+")
_PID_SUFFIX = re.compile(r"-\d+$")


class StoreError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _default_name(cwd: str) -> str:
    slug = _SLUG_INVALID.sub("-", os.path.basename(cwd.rstrip("/"))).strip("-_")
    return slug[:32].rstrip("-_") or "session"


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


def _visible(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in _VOLATILE_KEYS}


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


_STRICTNESS = {"guarded": 1, "locked": 2}


def _resumed_input_policy(tool: str, agent_session_id: str, project: str) -> dict:
    """The strictest human-input policy any record of this conversation in this project had, such as a Relay Worker's."""
    found = [r for r in registry.load()["sessions"].values()
             if r.get("tool") == tool and r.get("agent_session_id") == agent_session_id
             and (r.get("project") or projects.DEFAULT) == project and r.get("human_input") in _STRICTNESS]
    if not found:
        return {}
    strictest = max(found, key=lambda r: _STRICTNESS[r["human_input"]])
    return {"human_input": strictest["human_input"], "human_input_notice": strictest.get("human_input_notice", "")}


def _status_changed(session_id: str, old, new) -> None:
    core_events.emit("change", session_id, old=StateInfo.of(old) if old else None, new=StateInfo.of(new))


class SessionStore:
    def __init__(
        self, tick_seconds: float = TICK_SECONDS, max_active: int = DEFAULT_MAX_ACTIVE
    ):
        self.tick_seconds = tick_seconds
        self.max_active = max_active
        self.last_scan: list[dict] = []
        self.last_updated = 0.0
        self._sessions: dict[str, dict] = {}
        self._starting: dict[str, dict] = {}
        self._meta: dict[str, dict] = {}
        self._subscribers: set[asyncio.Queue] = set()
        # Held for a whole refresh, so a finished start can never be overwritten
        # by a merge of data collected before it finished.
        self._lock = asyncio.Lock()
        self._tick_task: asyncio.Task | None = None
        self._start_tasks: set[asyncio.Task] = set()
        self._ticks = 0
        self._listeners: list = []
        self.feed = status_feed.StatusFeed()
        self.monitor = Monitor(self.feed, on_change=_status_changed)
        self._feed_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle

    async def startup(self) -> None:
        Sessions.use_feed(self.feed)
        await self.refresh(with_meta=True)
        await self._reconcile_interrupted_starts()
        self._tick_task = asyncio.create_task(self._tick_loop())
        self._feed_task = asyncio.create_task(self._serve_feed())

    async def _serve_feed(self) -> None:
        """Status for processes outside the service: the CLI's waits, dialogue runners."""
        try:
            await status_feed.serve(self.feed, status_feed.socket_path(paths.state_dir()))
        except Exception:
            LOG.exception("The status feed socket stopped")
        finally:
            self.feed.clear()

    async def shutdown(self) -> None:
        if Sessions.uses_feed(self.feed):
            Sessions.use_feed(None)
        for task in (self._tick_task, self._feed_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self._start_tasks:
            await asyncio.gather(*self._start_tasks, return_exceptions=True)

    async def _reconcile_interrupted_starts(self) -> None:
        """A start cannot survive a restart: its record says `starting`, with nothing running it."""
        records = (await asyncio.to_thread(registry.load))["sessions"]
        interrupted = [k for k, v in records.items() if v.get("status") == "starting" and k not in self._starting]
        for session_id in interrupted:
            if self._sessions.get(session_id, {}).get("pid"):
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
            if self._ticks % TIDY_EVERY_TICKS == 0:
                try:
                    await self.close_idle()
                except Exception:
                    LOG.exception("Closing idle sessions failed")

    async def close_idle(self) -> list[str]:
        """Stop the default project's sessions idle for the start settings' idle_hours (docs/0_04_start.md 5)."""
        hours = (await asyncio.to_thread(starting.settings))["idle_hours"]
        if not hours:
            return []
        activity = await asyncio.to_thread(starting.last_activity)
        closed = []
        for row in starting.idle_to_close(self.list(), activity, hours):
            if await self._tidy_away(row, f"idle for {hours:g}h"):
                closed.append(row["id"])
        return closed

    async def make_room(self) -> dict | None:
        """At the limit, stop the default session idle longest. Raises StoreError when none has been idle long enough."""
        if not self.at_limit():
            return None
        activity = await asyncio.to_thread(starting.last_activity)
        row = starting.room_to_make(self.list(), activity)
        if row is None or not await self._tidy_away(row, "closed to make room for a new session"):
            raise StoreError(409, f"{self.max_active} sessions are active, and every Sessions session was used in the last 10 minutes. Close one to start another")
        return row

    async def _tidy_away(self, row: dict, why: str) -> bool:
        try:
            await self.stop(row["id"])
        except StoreError as exc:
            LOG.warning("Could not close %s (%s): %s", row["id"], why, exc.message)
            return False
        LOG.info("Closed %s: %s", row["id"], why)
        await asyncio.to_thread(starting.record, {"event": "closed", "session": row["id"], "name": row.get("display_name"), "why": why})
        return True

    # ------------------------------------------------------------------ reading

    def list(self) -> list[dict]:
        return list(copy.deepcopy(self._sessions).values())

    def get(self, session_id: str) -> dict | None:
        return copy.deepcopy(self._sessions.get(session_id))

    def active_count(self) -> int:
        return sum(1 for row in self._sessions.values() if counts_as_active(row))

    def at_limit(self) -> bool:
        return self.active_count() >= self.max_active

    def tmux_session(self, session_id: str) -> str:
        """Return the tmux session to attach to. A session not seen yet is assumed to be its own ID."""
        row = self._sessions.get(session_id) or {}
        return (row.get("tmux") or {}).get("session") or session_id

    @staticmethod
    def _collect(with_meta: bool):
        tmux_sessions = Session.list_all()
        records = registry.load()["sessions"]
        scan = ops.get_sessions(with_meta=with_meta)
        return tmux_sessions, records, scan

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
        self._publish_changes(rows, include_volatile=with_meta)
        old, self._sessions = self._sessions, rows
        await asyncio.to_thread(self.monitor.tick, self.list())
        self._notify_listeners(old, rows)

        if self._ticks % PRUNE_EVERY_TICKS == 0:
            await asyncio.to_thread(registry.mark_ended_and_prune, set(tmux_sessions))

    # ------------------------------------------------------------------ events

    def snapshot_event(self) -> dict:
        return {"type": "snapshot", "sessions": self.list()}

    def subscribe(self) -> asyncio.Queue:
        """Return a queue of events, beginning with a full snapshot."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        queue.put_nowait(self.snapshot_event())
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: dict) -> None:
        """Send an event to every events socket."""
        self._publish(event)

    # Plugins hear about sessions through these, never through the events socket.

    def add_listener(self, listener) -> None:
        """Call `listener(event, payload)` on the event loop after each refresh. It must not block."""
        self._listeners.append(listener)

    def remove_listener(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify_listeners(self, old: dict[str, dict], rows: dict[str, dict]) -> None:
        if not self._listeners:
            return
        events = []
        for session_id in old.keys() - rows.keys():
            events.append(("session.closed", copy.deepcopy(old[session_id])))
            if old[session_id].get("status") == "running":
                core_events.emit("stop", session_id, row=copy.deepcopy(old[session_id]))
        for session_id, row in rows.items():
            was = (old.get(session_id) or {}).get("status")
            if row["status"] == "running" and was != "running":
                events.append(("session.started", copy.deepcopy(row)))
            elif row["status"] == "exited" and was == "running":
                events.append(("session.exited", copy.deepcopy(row)))
        events.append(("scan", self.list()))
        for listener in list(self._listeners):
            for event, payload in events:
                try:
                    listener(event, payload)
                except Exception:
                    LOG.exception("Session listener failed")

    def _publish(self, event: dict) -> None:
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
            self._publish({"type": "session.removed", "id": session_id})
        for session_id, row in rows.items():
            old = self._sessions.get(session_id)
            compare = (lambda r: r) if include_volatile else _visible
            if old is None or compare(old) != compare(row):
                self._publish({"type": "session.upserted", "session": copy.deepcopy(row)})

    # ------------------------------------------------------------------ actions

    def _name_taken(self, project: str, name: str) -> bool:
        wanted = name.lower()
        return any(
            row.get("project") == project and (row.get("display_name") or "").lower() == wanted
            for row in self._sessions.values()
        )

    def free_name(self, project: str, base: str) -> str:
        name, n = base, 2
        while self._name_taken(project, name):
            suffix = f"-{n}"
            name, n = f"{base[: 32 - len(suffix)]}{suffix}", n + 1
        return name

    async def create(
        self,
        tool: str,
        cwd: str,
        name: str | None = None,
        resume_id: str | None = None,
        display_name: str | None = None,
        project: str = projects.DEFAULT,
        prompt: str | None = None,
        model: str | None = None,
        description: str | None = None,
    ) -> dict:
        """Validate, record the session as `starting`, and begin starting it in the background.

        A name is unique among the project's sessions: a given one that is taken is
        refused, a made-up one gets a number. `display_name`, shown instead when
        given, can be any text, such as a resumed session's own name. `prompt`
        is typed in once the agent is up (ops.first_prompt).
        """
        if project != projects.DEFAULT and not await asyncio.to_thread(projects.exists, project):
            raise StoreError(404, f"No project called {project}")
        if self.at_limit():
            raise StoreError(409, f"{self.max_active} sessions are active, the most allowed. Close one to start another")
        agent = ops.get_agent(tool)
        if not agent:
            raise StoreError(400, f"Unknown tool: {tool}")
        if model:
            try:
                model = agent.model_id(model)
            except ValueError as exc:
                raise StoreError(400, str(exc)) from None
        cwd = os.path.abspath(os.path.expanduser(cwd))
        if not os.path.isdir(cwd):
            raise StoreError(400, f"Not a directory: {cwd}")
        short_name = name or self.free_name(project, _default_name(cwd))
        if not ops.is_valid_short_name(short_name):
            raise StoreError(400, "Name must be 1-32 letters, digits, '-' or '_', starting with a letter or digit")
        shown = display_name or short_name
        if self._name_taken(project, shown):
            raise StoreError(409, f"A session called {shown} is already in {project}. Pick another name")
        if resume_id is not None:
            # The ID is typed into a shell.
            if not _RESUME_ID.fullmatch(resume_id):
                raise StoreError(400, "Invalid session_id")
            if not agent.get_resume_cmd(resume_id):
                raise StoreError(400, f"{tool} does not support resume")

        session_id = agent.new_session_name(short_name)
        record = {
            "project": project,
            "managed": True,
            "tool": tool,
            "work_dir": cwd,
            "display_name": shown,
            "created_at": time.time(),
            "status": "starting",
            "step": "creating",
        }
        if model:
            record["model"] = model
        if description:
            record["description"] = description
        if resume_id is not None:
            # Known before the agent says so, so History drops it at once.
            record["agent_session_id"] = resume_id
            # In the first record, so no row of a resumed protected conversation is ever published unlocked.
            record.update(await asyncio.to_thread(_resumed_input_policy, tool, resume_id, project))
        await asyncio.to_thread(registry.upsert_session, session_id, record)
        async with self._lock:
            self._starting[session_id] = record
            await self._refresh_locked(with_meta=False)

        task = asyncio.create_task(self._run_start(session_id, tool, cwd, short_name, resume_id, display_name, prompt, model))
        self._start_tasks.add(task)
        task.add_done_callback(self._start_tasks.discard)
        return self.get(session_id)

    def _set_step(self, session_id: str, step: str) -> None:
        record = self._starting.get(session_id)
        row = self._sessions.get(session_id)
        if record is None or row is None:
            return
        record["step"] = step
        row["step"] = step
        self._publish({"type": "session.upserted", "session": copy.deepcopy(row)})

    async def _run_start(
        self,
        session_id: str,
        tool: str,
        cwd: str,
        short_name: str,
        resume_id: str | None,
        display_name: str | None,
        prompt: str | None = None,
        model: str | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()

        def on_progress(step: str) -> None:
            loop.call_soon_threadsafe(self._set_step, session_id, step)

        try:
            if resume_id is None:
                await asyncio.to_thread(
                    ops.start, tool, cwd, short_name, {"model": model} if model else None, session_id, on_progress, self._starting[session_id]["project"]
                )
            else:
                await asyncio.to_thread(
                    ops.resume_session, tool, resume_id, cwd, short_name, session_id, on_progress, self._starting[session_id]["project"]
                )
            error = None
        except OpsError as exc:
            error = str(exc) or "Failed to start"
        except Exception as exc:
            LOG.exception("Start of %s failed", session_id)
            error = str(exc) or "Failed to start"

        if display_name:
            # ops records the short name as the display name.
            await asyncio.to_thread(registry.upsert_session, session_id, {"display_name": display_name})
        if error:
            await asyncio.to_thread(
                registry.upsert_session, session_id, {"status": "failed", "step": None, "error": error}
            )
        async with self._lock:
            self._starting.pop(session_id, None)
            await self._refresh_locked(with_meta=True)
        if prompt and not error:
            try:
                await asyncio.to_thread(ops.first_prompt, session_id, prompt)
            except OpsError as exc:
                LOG.warning("%s", exc)
            except Exception:
                LOG.exception("The first prompt of %s failed", session_id)

    def running_coordinator(self, project: str) -> dict | None:
        name = projects.COORDINATOR
        return next(
            (
                r
                for r in self._sessions.values()
                if r.get("project") == project and r.get("display_name") == name and r["status"] in ("starting", "running")
            ),
            None,
        )

    def check_coordinator_tool(self, project: str, tool: str, available: list[str]) -> None:
        """Refuse a chosen tool that isn't installed, or that differs from the project's Coordinator still running."""
        if tool not in available:
            raise StoreError(400, f"{tool} is not an installed agent tool")
        running = self.running_coordinator(project)
        if running and running.get("tool") != tool:
            raise StoreError(409, f"The {project} Coordinator is still running with {running.get('tool')}")

    async def ensure_coordinator(
        self, project: str, available: list[str], *, creating: bool = False, tool: str | None = None
    ) -> dict | None:
        """Return its Coordinator; only explicit creation starts one for Projects.

        A chosen `tool` must be installed; it resumes the last Coordinator only when that one used the same tool.
        """
        if tool is not None:
            self.check_coordinator_tool(project, tool, available)
        if project == projects.DEFAULT:
            raise StoreError(400, f"The {project} project has no Coordinator")
        found = await asyncio.to_thread(projects.get, project)
        if found is None:
            raise StoreError(404, f"No project called {project}")
        if not projects.has_coordinator(project, found):
            raise StoreError(400, f"The {project} project has no Coordinator")
        name = projects.COORDINATOR
        running = self.running_coordinator(project)
        if running:
            return copy.deepcopy(running)
        if found.get("owner") == "projects" and not creating:
            raise StoreError(409, f"{project} has no running Coordinator; browsing never starts one")
        await asyncio.to_thread(coordinator.write_instructions, found)
        for row in [r for r in self._sessions.values() if r.get("project") == project and r.get("display_name") == name]:
            await self.close(row["id"])
        records = (await asyncio.to_thread(registry.load))["sessions"]
        before = [
            r for r in records.values()
            if r.get("project") == project and r.get("display_name") == name and r.get("agent_session_id") and r.get("tool")
        ]
        if before:
            last = max(before, key=lambda r: r.get("created_at") or 0)
            agent = ops.get_agent(last["tool"])
            if (tool is None or last["tool"] == tool) and agent and agent.get_resume_cmd(last["agent_session_id"]):
                return await self.create(
                    last["tool"],
                    found["folder"],
                    name,
                    last["agent_session_id"],
                    display_name=name,
                    project=project,
                    prompt=coordinator.resume_prompt(found),
                )
        tool = tool or coordinator.pick_tool(available)
        if tool is None:
            return None
        return await self.create(tool, found["folder"], name, project=project, prompt=coordinator.first_prompt(found))

    def _require(self, session_id: str) -> dict:
        row = self._sessions.get(session_id)
        if row is None:
            raise StoreError(404, "Session not found")
        if not row["managed"]:
            raise StoreError(403, "Not a managed session")
        return row

    async def stop(self, session_id: str) -> dict:
        """Stop the agent gracefully and close its tmux session."""
        row = self._require(session_id)
        if row["status"] == "starting":
            raise StoreError(409, "Session is still starting")
        if row["status"] != "running":
            return await self.close(session_id)
        try:
            result = await asyncio.to_thread(ops.stop, session_id, self.last_scan)
        except OpsError as exc:
            raise StoreError(500, str(exc)) from exc
        await self.refresh()
        return {"ok": True, **asdict(result)}

    async def close(self, session_id: str) -> dict:
        """Dismiss a session whose agent is not running, closing its tmux session if any."""
        row = self._require(session_id)
        if row["status"] not in ("exited", "failed"):
            raise StoreError(409, f"Session is {row['status']}")
        if row["attachable"]:
            await asyncio.to_thread(Session.kill, session_id)
        fields = {"status": None, "step": None, "error": None, "ended_at": time.time()}
        await asyncio.to_thread(registry.upsert_session, session_id, fields)
        await self.refresh()
        return {"ok": True}

    async def update(self, session_id: str, display_name: str | None, description: str | None) -> dict:
        self._require(session_id)
        fields = {}
        if display_name is not None:
            fields["display_name"] = display_name.strip() or None
        if description is not None:
            fields["description"] = description.strip() or None
        await asyncio.to_thread(registry.upsert_session, session_id, fields)
        await self.refresh()
        return self.get(session_id)


