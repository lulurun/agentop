"""/auth: the ways to sign in, signing in with the service token, renewing a token, the signed-in clients, and a socket's ticket.

Other logins are enabled plugins' public routes, such as /plugin/email_code/send and /plugin/email_code/auth.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, Response

from ..common.context import Ctx, Me
from ..common.models import (
    AddClient,
    ClientInfo,
    ClientToken,
    LoginMethod,
    Ticket,
    TicketRequest,
)
from . import issue_ticket, list_clients, login_methods, renew, revoke, sign_in

router = APIRouter(prefix="/auth")


@router.post("", response_model=ClientToken, status_code=201)
async def sign_in_with_token(body: AddClient, ctx: Ctx, authorization: Annotated[str | None, Header()] = None):
    """`Authorization: Bearer <service token>`; answers a client token."""
    return sign_in(ctx, body.name, body.ttl_seconds, authorization)


@router.get("/methods", response_model=list[LoginMethod])
async def methods(ctx: Ctx):
    """For the sign-in screen, so no token needed: `token`, then each enabled login plugin by its id."""
    return login_methods(ctx)


@router.post("/renew", response_model=ClientToken)
async def renew_token(ctx: Ctx, me: Me, authorization: Annotated[str | None, Header()] = None):
    return renew(ctx, me.id, authorization)


@router.get("/clients", response_model=list[ClientInfo])
async def clients(ctx: Ctx, me: Me):
    return list_clients(ctx, me)


@router.delete("/clients/{client_id}", status_code=204)
async def revoke_client(client_id: str, ctx: Ctx, _me: Me):
    revoke(ctx, client_id)
    return Response(status_code=204)


@router.post("/ticket", response_model=Ticket)
async def ticket(body: TicketRequest, ctx: Ctx, me: Me):
    """A one-use ticket for /core/events or a session's /core/sessions/{id}/terminal, which browsers can't send a header to."""
    return issue_ticket(ctx, me.id, body.purpose, body.session_id)
