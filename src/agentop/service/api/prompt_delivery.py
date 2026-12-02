"""Exact prompt targets and guarded terminal submission for the client bridge."""
from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import time
from contextlib import closing
from importlib import import_module
from typing import Annotated, Literal

import psutil
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field, ValidationError

from agentop import ops, paths, projects
from agentop.agentclis import get_agent
from agentop.prompt import MAX_BYTES, MAX_CHARS, UNSAFE_CONTROL
from agentop.tmux import PasteError, PromptPane

from .context import AUTHED, Ctx, Me
from .transport import read_bounded_body, require_transport

router = APIRouter(dependencies=[*AUTHED, Depends(require_transport)], include_in_schema=False)
REPLAY_SECONDS = 300
MAX_RESERVATIONS = 4096
RequestID = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{43}$")]


class Rejected(Exception):
    def __init__(self, reason: str):
        self.reason = reason


class Submission(BaseModel):
    project: str = Field(min_length=1, max_length=96)
    pid: int = Field(gt=0)
    created_at: float
    name: str = Field(min_length=1, max_length=256)
    route: Literal["session", "project"]
    text: str = Field(min_length=1, max_length=MAX_CHARS)


def project_target(name: str, rows: list[dict]) -> dict:
    if name == projects.DEFAULT:
        raise Rejected("default_has_no_coordinator")
    record = projects.get(name)
    if record is None:
        raise Rejected("project_not_found")
    running = [row for row in rows if row.get("project") == name and row.get("status") == "running"]
    if record.get("owner") == projects.RELAY:
        relay = import_module("agentop.plugins.project-relay.relay")
        role = relay.state(name)["roles"].get("paxton", {})
        matches = [row for row in running if row["id"] == role.get("session")
                   and role.get("ready") and not role.get("startup_error")]
    else:
        matches = [row for row in running if row["display_name"] == projects.COORDINATOR]
    if len(matches) != 1:
        raise Rejected("ambiguous_target" if matches else "no_coordinator")
    return matches[0]


@router.get("/projects/{name}/prompt-target")
async def get_project_target(name: str, ctx: Ctx):
    try:
        row = await asyncio.to_thread(project_target, name, ctx.store.list())
    except Rejected as error:
        return {"status": "rejected", "reason": error.reason}
    return {"status": "resolved", "session": row["id"]}


async def read_submission(request: Request) -> Submission:
    raw = await read_bounded_body(request, MAX_BYTES)
    try:
        body = Submission.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid prompt submission") from None
    if not body.text.strip() or UNSAFE_CONTROL.search(body.text):
        raise HTTPException(422, "Invalid prompt text")
    return body


def foreground(process: psutil.Process) -> bool:
    if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
        return False
    result = subprocess.run(["ps", "-o", "pgid=", "-o", "tpgid=", "-p", str(process.pid)],
                            capture_output=True, text=True, timeout=3, check=False)
    groups = result.stdout.split()
    return result.returncode == 0 and len(groups) == 2 and groups[0].isdigit() and groups[0] == groups[1]


def reserve_submission(client: str, request_id: str) -> None:
    # Chromium can replay the POST after losing the response headers. Commit before touching tmux.
    path = paths.state_dir() / "remote-submissions.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("PRAGMA synchronous = FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS submissions (
            client TEXT, request_id TEXT, expires REAL, PRIMARY KEY (client, request_id)
        ) WITHOUT ROWID""")
        now = time.time()
        db.execute("DELETE FROM submissions WHERE expires <= ?", (now,))
        if db.execute("SELECT 1 FROM submissions WHERE client = ? AND request_id = ?", (client, request_id)).fetchone():
            raise HTTPException(409, "Prompt submission already reserved")
        if db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] >= MAX_RESERVATIONS:
            raise HTTPException(503, "Prompt submission capacity reached")
        db.execute("INSERT INTO submissions VALUES (?, ?, ?)", (client, request_id, now + REPLAY_SECONDS))


@router.post("/sessions/{session_id}/submit-prompt/{request_id}")
async def submit_prompt(session_id: str, request_id: RequestID, request: Request, ctx: Ctx, me: Me):
    body = await read_submission(request)
    try:
        await asyncio.to_thread(reserve_submission, me.id, request_id)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Prompt reservation unavailable") from None
    original = ctx.store.get(session_id)
    terminal = ctx.store.managed_terminal(session_id)
    agent = get_agent((original or {}).get("tool") or "")
    if terminal is None or agent is None:
        return {"status": "rejected", "reason": "stale_target"}

    def prepare() -> PromptPane:
        # This runs inside AgentCli's typing lock, after any earlier prompts have finished.
        current = ctx.store.get(session_id)
        if (current is None or current.get("pid") != body.pid or current.get("created_at") != body.created_at
                or (current.get("project") or projects.DEFAULT) != body.project or current.get("tool") != agent.name
                or current.get("display_name") != body.name
                or ctx.store.managed_terminal(session_id) != terminal):
            raise Rejected("stale_target")
        if body.route == "project" and project_target(body.project, ctx.store.list())["id"] != session_id:
            raise Rejected("stale_target")
        try:
            process = psutil.Process(body.pid)
            live = next((row for row in ops.get_sessions(with_meta=False) if row["name"] == session_id), {})
            pane = PromptPane.active(terminal, lambda: foreground(process))
            if (live.get("pid") != body.pid or live.get("tool") != agent.name or not ops.accepts_prompts(live)
                    or live.get("project") != body.project
                    or (live.get("tmux") or {}).get("session") != terminal
                    or pane is None or pane.pane_pid not in {process.pid, *(p.pid for p in process.parents())}
                    or not pane.live()):
                raise Rejected("stale_target")
        except (OSError, psutil.Error, subprocess.SubprocessError):
            raise Rejected("stale_target") from None
        if not ctx.clients.is_active(me.id):
            raise Rejected("destination_signed_out")
        return pane

    try:
        await asyncio.to_thread(agent.deliver, terminal, body.text, prepare=prepare)
    except Rejected as error:
        reason = "destination_signed_out" if error.reason == "destination_signed_out" else "stale_target"
        return {"status": "rejected", "reason": reason}
    except (OSError, PasteError, psutil.Error, subprocess.SubprocessError):
        return {"status": "unknown"}
    return {"status": "submitted"}
