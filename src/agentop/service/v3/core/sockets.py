"""/core/events and /core/sessions/{id}/terminal. Each takes a one-use ticket from POST /auth/ticket, and closes when its client is signed out."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from agentop.core import Sessions

from .. import auth
from ..common import auth as stores
from ..common.context import Ctx
from ..common.sockets import WS_INVALID_TICKET, WS_NO_SESSION, reject, while_signed_in
from . import terminal

router = APIRouter(prefix="/core")



@router.websocket("/events")
async def events(ws: WebSocket, ctx: Ctx, ticket: str | None = None, topics: str | None = None):
    """The events of `topics` (comma-separated; default every topic), the session topic's beginning with a `snapshot`.

    `{"type": "subscribe", "topics": [...]}` from the client changes them.
    """
    client_id = auth.use_ticket(ctx, ticket, stores.EVENTS_SCOPE)
    if client_id is None:
        await reject(ws, WS_INVALID_TICKET)
        return
    await ws.accept()
    queue = ctx.stream.subscribe(set(topics.split(",")) if topics else None)

    async def send_events():
        while True:
            await ws.send_text(json.dumps(await queue.get()))

    async def receive():
        while (message := await ws.receive())["type"] != "websocket.disconnect":
            try:
                asked = json.loads(message.get("text") or "")
            except ValueError:
                continue
            if isinstance(asked, dict) and asked.get("type") == "subscribe" and isinstance(asked.get("topics"), list):
                ctx.stream.resubscribe(queue, {t for t in asked["topics"] if isinstance(t, str)})

    async def serve_events():
        tasks = [asyncio.ensure_future(send_events()), asyncio.ensure_future(receive())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        await while_signed_in(ctx, ws, client_id, serve_events())
    finally:
        ctx.stream.unsubscribe(queue)


@router.websocket("/sessions/{session_id}/terminal")
async def session_terminal(
    ws: WebSocket,
    session_id: str,
    ctx: Ctx,
    ticket: str | None = None,
    cols: int = 80,
    rows: int = 24,
    readonly: bool = False,
):
    client_id = auth.use_ticket(ctx, ticket, stores.terminal_scope(session_id))
    if client_id is None:
        await reject(ws, WS_INVALID_TICKET)
        return
    # Ask tmux, not the stream: a session can be attached before the next tick sees it.
    tmux_session = ctx.stream.tmux_session(session_id)
    if not await asyncio.to_thread(Sessions.in_tmux, tmux_session):
        await reject(ws, WS_NO_SESSION)
        return
    await ws.accept()
    row = ctx.stream.get(session_id) or {}
    # A plugin's session, such as a dialogue's agent, is only ever watched: typing would break what drives it.
    read_only = readonly or bool(row.get("readonly"))

    async def bridge():
        try:
            await terminal.bridge(ws, tmux_session, cols, rows, read_only)
        except WebSocketDisconnect:
            pass

    await while_signed_in(ctx, ws, client_id, bridge())
