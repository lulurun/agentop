"""Signing a client in with the service token, and the one-use tickets the /api/v3 sockets take.

Clients, tokens and tickets are the service's stores (common/auth.py), shared with /api/v2.
"""

from __future__ import annotations

import time

from fastapi import HTTPException

from ..common import auth
from ..common.context import Context


def token_body(ctx: Context, client: auth.Client, token: str) -> dict:
    return {
        "client_id": client.id,
        "token": token,
        "expires_in": max(0, int(client.expires_at - time.time())),
        "ttl": int(ctx.instance.config.client_ttl_seconds),
    }


def sign_in(ctx: Context, name: str, ttl_seconds: int | None, authorization: str | None) -> dict:
    """A new client, given the service token. Nothing else accepts the service token."""
    if ctx.clients.add_blocked():
        raise HTTPException(429, "Too many wrong tokens. Wait a minute and try again.")
    if not auth.bearer_matches(authorization, ctx.instance.identity.token):
        ctx.clients.add_failed()
        raise HTTPException(401, "Missing or invalid service token", {"WWW-Authenticate": "Bearer"})
    ttl = ctx.instance.config.client_ttl_seconds
    if ttl_seconds is not None:
        ttl = min(ttl, ttl_seconds)
    client, token = ctx.clients.add(name, ttl, ctx.instance.config.client_max_age_seconds)
    return token_body(ctx, client, token)


def issue_ticket(ctx: Context, client_id: str, purpose: str, session_id: str | None) -> dict:
    if purpose == "terminal":
        if not session_id:
            raise HTTPException(400, "session_id is required")
        scope = auth.terminal_scope(session_id)
    else:
        scope = auth.EVENTS_SCOPE
    return {"ticket": ctx.tickets.issue(scope, client_id), "expires_in": int(auth.TICKET_TTL_SECONDS)}


def use_ticket(ctx: Context, ticket: str | None, scope: str) -> str | None:
    """The client a ticket was issued to, once; None for a missing, used, expired or wrongly scoped one."""
    return ctx.tickets.consume(ticket, scope)


def sign_in_for(ctx: Context):
    """How a login plugin signs a client in: as with the service token, once the plugin has checked who it is."""

    def sign_in(name: str) -> dict:
        client, token = ctx.clients.add(name[:80] or "Client", ctx.instance.config.client_ttl_seconds, ctx.instance.config.client_max_age_seconds)
        return token_body(ctx, client, token)

    return sign_in
