"""v2's SessionStore: v3's SessionStream, plus the session actions /api/v2 still takes from it.

Its starts run in the background: the request returns at once, and the session moves from `starting` to `running` or `failed`.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time
from dataclasses import asdict

from agentop import coordinator, ops, projects, starting
from agentop.core import records as registry
from agentop.core.tmux import Session
from agentop.results import OpsError

from .v3.common.stream import SessionStream

LOG = logging.getLogger(__name__)

DEFAULT_MAX_ACTIVE = 20

_RESUME_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]*")
_SLUG_INVALID = re.compile(r"[^A-Za-z0-9_-]+")


class StoreError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _default_name(cwd: str) -> str:
    slug = _SLUG_INVALID.sub("-", os.path.basename(cwd.rstrip("/"))).strip("-_")
    return slug[:32].rstrip("-_") or "session"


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


class SessionStore(SessionStream):
    def __init__(self, tick_seconds: float | None = None, max_active: int = DEFAULT_MAX_ACTIVE):
        super().__init__(tick_seconds)
        self.max_active = max_active
        self._start_tasks: set[asyncio.Task] = set()

    async def shutdown(self) -> None:
        await super().shutdown()
        if self._start_tasks:
            await asyncio.gather(*self._start_tasks, return_exceptions=True)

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

    def active_count(self) -> int:
        # A session agentop started, still listed, that its plugin counts.
        return sum(1 for row in self._sessions.values() if row.get("managed") and row.get("counted", True))

    def at_limit(self) -> bool:
        return self.active_count() >= self.max_active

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
        self.tracker.begin_start(session_id, record)
        await self.refresh()

        task = asyncio.create_task(self._run_start(session_id, tool, cwd, short_name, resume_id, display_name, prompt, model))
        self._start_tasks.add(task)
        task.add_done_callback(self._start_tasks.discard)
        return self.get(session_id)

    def _set_step(self, session_id: str, step: str) -> None:
        row = self.tracker.set_step(session_id, step)
        if row is not None and session_id in self._sessions:
            self._sessions[session_id] = row
            self.publish({"type": "session.upserted", "session": copy.deepcopy(row)})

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
                    ops.start, tool, cwd, short_name, {"model": model} if model else None, session_id, on_progress, self.tracker.starting_project(session_id)
                )
            else:
                await asyncio.to_thread(
                    ops.resume_session, tool, resume_id, cwd, short_name, session_id, on_progress, self.tracker.starting_project(session_id)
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
        self.tracker.end_start(session_id)
        await self.refresh(with_meta=True)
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
