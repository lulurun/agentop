"""/auth: sign a client in with the service token, the default login, and get a socket's ticket. Other logins are plugins' (/plugin/{name}/auth)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header

from ..common.context import Ctx, Me
from ..common.models import AddClient, ClientToken, Ticket, TicketRequest
from . import issue_ticket, sign_in

router = APIRouter(prefix="/auth")


@router.post("", response_model=ClientToken, status_code=201)
async def sign_in_with_token(body: AddClient, ctx: Ctx, authorization: Annotated[str | None, Header()] = None):
    """`Authorization: Bearer <service token>`; answers a client token."""
    return sign_in(ctx, body.name, body.ttl_seconds, authorization)


@router.post("/ticket", response_model=Ticket)
async def ticket(body: TicketRequest, ctx: Ctx, me: Me):
    """A one-use ticket for /core/events or a session's /core/sessions/{id}/terminal, which browsers can't send a header to."""
    return issue_ticket(ctx, me.id, body.purpose, body.session_id)
