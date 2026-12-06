"""/ui/sessions/{id}: set a session's description, and take an exited or failed one off the list. A session is named by its id."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from agentop import ops
from agentop.core import SessionNotFound
from agentop.results import OpsError

from ...common.context import Ctx

router = APIRouter(prefix="/sessions")


class Description(BaseModel):
    description: str = Field(max_length=2000)


async def _run(op, *args) -> None:
    try:
        await asyncio.to_thread(op, *args)
    except SessionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except OpsError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{session_id}/description")
async def set_description(session_id: str, body: Description, ctx: Ctx):
    """The session's row with its new description; an empty one clears it."""
    await _run(ops.describe_session, session_id, body.description)
    await ctx.stream.refresh()
    return ctx.stream.get(session_id) or {"id": session_id}


@router.delete("/{session_id}", status_code=204)
async def dismiss(session_id: str, ctx: Ctx):
    """Only one whose agent isn't running (409 otherwise); its conversation stays, as a past session."""
    await _run(ops.dismiss_session, session_id)
    await ctx.stream.refresh()
    return Response(status_code=204)
