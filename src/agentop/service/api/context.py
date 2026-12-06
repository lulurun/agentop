"""What every /api/v2 handler gets: the service's Context, and the signed-in client, as FastAPI dependencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Header, HTTPException
from starlette.requests import HTTPConnection

from ..v3.common import auth
from ..v3.common.instance import Config, Identity, Instance
from ..v3.common.plugins import PluginHost
from ..store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[4]


@dataclass
class Context:
    """v2's view of v3's Instance: the same config, identity and tools, under v2's names."""

    instance: Instance
    store: SessionStore
    tickets: auth.TicketStore = field(default_factory=auth.TicketStore)
    clients: auth.ClientStore = field(default_factory=auth.ClientStore)
    background: set = field(default_factory=set)
    plugins: PluginHost | None = None

    @property
    def settings(self) -> Config:
        return self.instance.config

    @property
    def identity(self) -> Identity:
        return self.instance.identity

    def current_identity(self) -> Identity:
        return self.instance.identity

    @property
    def started_at(self) -> float:
        return self.instance.started_at

    @property
    def available(self) -> list[str] | None:
        return self.instance._tools

    @available.setter
    def available(self, tools: list[str]) -> None:
        self.instance._tools = tools

    def session_row(self, session_id: str) -> dict | None:
        """A live session's row, or else a past one's, for reading its files."""
        from agentop.core import history

        return self.store.get(session_id) or history.record(session_id)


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
