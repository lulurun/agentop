"""What every /api/v3 handler gets: the service's Context, and the signed-in client, as FastAPI dependencies.

Mounted beside /api/v2, app.py gives it the same Instance, stores and stream (v2's SessionStore is one), so clients, tickets and sessions are shared.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Header, HTTPException
from starlette.requests import HTTPConnection

from . import auth
from .instance import Instance
from .plugins import PluginHost
from .stream import SessionStream


@dataclass
class Context:
    instance: Instance
    stream: SessionStream
    tickets: auth.TicketStore = field(default_factory=auth.TicketStore)
    clients: auth.ClientStore = field(default_factory=auth.ClientStore)
    background: set = field(default_factory=set)
    plugins: PluginHost | None = None


def get_ctx(conn: HTTPConnection) -> Context:
    return conn.app.state.ctx


Ctx = Annotated[Context, Depends(get_ctx)]


def require_client(ctx: Ctx, authorization: Annotated[str | None, Header()] = None) -> auth.Client:
    client = ctx.clients.authenticate(auth.bearer_value(authorization))
    if client is None:
        raise HTTPException(401, "Missing, expired or revoked token", {"WWW-Authenticate": "Bearer"})
    return client


Me = Annotated[auth.Client, Depends(require_client)]
AUTHED = [Depends(require_client)]
