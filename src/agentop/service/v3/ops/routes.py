"""/ops: update, restart, stop the service, and sign this client out."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from ..common.context import AUTHED, Ctx, Me
from ..common.models import Accepted, UpdateInfo, VersionInfo
from . import lifecycle, start_update, update_state

router = APIRouter(prefix="/ops", dependencies=AUTHED)


class UpdateState(UpdateInfo):
    version: VersionInfo


class SignedOut(BaseModel):
    client_id: str


@router.get("/update", response_model=UpdateState)
async def get_update(ctx: Ctx):
    """Whether an update is available or running, and the versions it is between."""
    return await update_state(ctx)


@router.post("/update", response_model=Accepted, status_code=202)
async def update(ctx: Ctx):
    return await start_update(ctx)


@router.post("/restart", response_model=Accepted, status_code=202)
async def restart(ctx: Ctx):
    return await lifecycle(ctx, "restart")


@router.post("/stop", response_model=Accepted, status_code=202)
async def stop(ctx: Ctx):
    return await lifecycle(ctx, "stop")


@router.post("/signout", response_model=SignedOut)
async def sign_out(ctx: Ctx, me: Me):
    """Revoke this client's token; its open sockets close within seconds."""
    ctx.clients.revoke(me.id)
    return {"client_id": me.id}
