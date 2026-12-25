"""/core: the core operations, the same as the CLI's, each answering what `agentop … --json` prints (docs/0_02_core.md, 8.3).

A session is named by its id or, with ?project=, its name in that project.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Query, Request

from agentop import ops
from agentop.core import NotReady, OpsError, ProjectNotFound, SessionNotFound, StartFailed

from ..common.context import AUTHED
from ..common.models import (
    CoreCleared,
    CoreClosedProject,
    CoreCreateProject,
    CoreDeletedPastSession,
    CorePastConversation,
    CorePastPage,
    CorePastSession,
    CorePastName,
    CorePastSessionDetail,
    CoreProject,
    CoreRenameSession,
    CoreResumePastSession,
    CoreSendPrompt,
    CoreSent,
    CoreSession,
    CoreSessionState,
    CoreStartSession,
    CoreStopped,
)
from .listing import gate

router = APIRouter(prefix="/core", dependencies=AUTHED)

# The most a limited listing of past sessions answers with.
PAST_SESSIONS_LIMIT = 20
PAST_QUERY_LIMIT = 100
PAST_QUERY_WORDS = 8


def _http(exc: Exception) -> HTTPException | None:
    """404 not found, 409 not now or ambiguous, 400 otherwise; None for an error that isn't the op's to explain."""
    if isinstance(exc, SessionNotFound | ProjectNotFound):
        return HTTPException(404, {"message": str(exc)})
    if isinstance(exc, StartFailed):
        return HTTPException(409, {"message": str(exc), "tmux": exc.name})
    if isinstance(exc, NotReady):
        return HTTPException(409, {"message": str(exc)})
    if isinstance(exc, OpsError):
        return HTTPException(409 if exc.matches else 400, {"message": str(exc), "matches": exc.matches})
    return None


async def _run(op: Callable, *args, **kwargs):
    """The op in a thread, its errors as HTTP."""
    try:
        return await asyncio.to_thread(op, *args, **kwargs)
    except Exception as exc:
        raise (_http(exc) or exc) from exc


@router.get("/projects", response_model=list[CoreProject])
async def list_projects():
    return await _run(ops.list_projects)


@router.post("/projects", response_model=CoreProject, status_code=201)
async def create_project(body: CoreCreateProject):
    return await _run(ops.create_project, body.name)


@router.get("/projects/{name}", response_model=CoreProject)
async def get_project(name: str):
    return await _run(ops.get_project, name)


@router.post("/projects/{name}/close", response_model=CoreClosedProject)
async def close_project(name: str):
    return await _run(ops.close_project, name)


@router.get("/projects/{name}/sessions", response_model=list[CoreSession])
async def project_sessions(name: str):
    return await _run(ops.project_sessions, name)


@router.post("/projects/{name}/sessions", response_model=CoreSession, status_code=201)
async def start_session(name: str, body: CoreStartSession):
    """Start a session in the project; answers once the tool's process is up (and its first prompt typed, if given)."""
    return await _run(ops.start_session, name, body.tool, body.name, work_dir=body.work_dir, model=body.model,
                      prompt=body.prompt, remote_control=body.remote_control)


@router.get("/sessions/{session}", response_model=CoreSession)
async def get_session(session: str, project: str | None = None):
    return await _run(ops.get_session, session, project)


@router.get("/sessions/{session}/state", response_model=CoreSessionState)
async def session_state(session: str, project: str | None = None):
    return await _run(ops.session_state, session, project)


@router.post("/sessions/{session}/clear", response_model=CoreCleared)
async def clear_session(session: str, project: str | None = None):
    return await _run(ops.clear_session, session, project)


@router.post("/sessions/{session}/stop", response_model=CoreStopped)
async def stop_session(session: str, project: str | None = None):
    return await _run(ops.stop_session, session, project)


@router.post("/sessions/{session}/send", response_model=CoreSent)
async def send_prompt(session: str, body: CoreSendPrompt, project: str | None = None):
    return await _run(ops.send_prompt, session, body.prompt, project, sender=body.sender)


@router.post("/sessions/{session}/rename", response_model=CoreSession)
async def rename_session(session: str, body: CoreRenameSession, project: str | None = None):
    """Another display name, unique in its project; the id and tmux session stay."""
    return await _run(ops.rename_session, session, body.name, project)


async def _listed(request: Request, project: str, key: tuple, op: Callable, *args):
    """A listing through the gate: its errors as `_run`'s, and 503 when listings can't be taken now (docs/0_09_api.md)."""
    try:
        return await gate(request).run(request, project, key, lambda: op(*args))
    except HTTPException:
        raise
    except Exception as exc:
        raise (_http(exc) or exc) from exc


@router.get("/projects/{name}/past_sessions", response_model=list[CorePastSession])
async def past_sessions(name: str, request: Request, limit: int | None = Query(None, ge=1)):
    """The project's ended sessions agentop started, newest first, whose conversation can still be resumed.

    All of them, or the newest `limit`, at most 20. Older ones: `past_sessions/page`.
    """
    limit = None if limit is None else min(limit, PAST_SESSIONS_LIMIT)
    return await _listed(request, name, ("list", limit), ops.list_past_sessions, name, limit)


@router.get("/projects/{name}/past_sessions/page", response_model=CorePastPage)
async def past_sessions_page(
    name: str,
    request: Request,
    limit: int = Query(PAST_SESSIONS_LIMIT, ge=1, le=PAST_SESSIONS_LIMIT),
    cursor: str | None = Query(None, max_length=1024),
    q: str = Query("", max_length=PAST_QUERY_LIMIT),
):
    """A page of the project's ended sessions, newest first: after `cursor`, matching `q` in their records only."""
    query = " ".join(q.split()[:PAST_QUERY_WORDS])
    return await _listed(request, name, ("page", limit, cursor, query), ops.past_session_page, name, limit, cursor, query)


def _turn(request: Request, name: str) -> asyncio.Lock:
    state = request.app.state
    if not hasattr(state, name):
        setattr(state, name, asyncio.Lock())
    return getattr(state, name)


async def _read_transcript(request: Request, op: Callable, *args, **kwargs):
    """`_run`, one transcript at a time: parsing holds the GIL, so many at once would stall the terminals."""
    async with _turn(request, "transcript_turn"):
        if await request.is_disconnected():
            raise HTTPException(408, {"message": "Given up on"})
        return await _run(op, *args, **kwargs)


@router.get("/past_names", response_model=list[CorePastName])
async def past_names(id: list[str] = Query(max_length=500)):  # noqa: A002
    """What to call these ended sessions, from their records alone; an id that isn't one is left out."""
    return await _run(ops.past_session_names, id)


@router.get("/past_sessions/{session}", response_model=CorePastSessionDetail)
async def get_past_session(session: str, request: Request, project: str | None = None):
    return await _read_transcript(request, ops.get_past_session, session, project)


@router.get("/past_sessions/{session}/conversation", response_model=CorePastConversation)
async def past_session_conversation(session: str, request: Request, project: str | None = None, last: int = 5000):
    """Its main conversation, the last `last` messages of it."""
    return await _read_transcript(request, ops.past_session_conversation, session, project, last=max(1, min(last, 5000)))


@router.post("/past_sessions/{session}/resume", response_model=CoreSession, status_code=201)
async def resume_past_session(session: str, body: CoreResumePastSession, project: str | None = None):
    """A new running session holding its conversation; answers once the tool's process is up."""
    return await _run(ops.resume_past_session, session, project, name=body.name)


@router.delete("/past_sessions/{session}", response_model=CoreDeletedPastSession)
async def delete_past_session(session: str, project: str | None = None):
    """Its conversation, from its tool's own store, and agentop's records of it."""
    return await _run(ops.delete_past_session, session, project)
