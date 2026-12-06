"""What every /api/v3 socket shares: its close codes, refusing one, and closing it once its client is signed out."""

from __future__ import annotations

import asyncio

from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect

from .context import Context

WS_INVALID_TICKET = 4401
WS_NO_SESSION = 4404
WS_SIGNED_OUT = 4403
CLIENT_CHECK_SECONDS = 5.0


async def reject(ws: WebSocket, code: int) -> None:
    # Accept first: a browser cannot see a close code from a refused handshake.
    await ws.accept()
    await ws.close(code)


async def while_signed_in(ctx: Context, ws: WebSocket, client_id: str, work) -> None:
    """Run a socket's work until it ends, or until its client is revoked or expires, which closes it."""

    async def watch():
        while ctx.clients.is_active(client_id):
            await asyncio.sleep(CLIENT_CHECK_SECONDS)

    tasks = [asyncio.ensure_future(work), asyncio.ensure_future(watch())]
    signed_out = False
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        signed_out = tasks[1] in done
    finally:
        for task in tasks:
            task.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
    if signed_out:
        try:
            await ws.close(WS_SIGNED_OUT)
        except (RuntimeError, WebSocketDisconnect):
            pass  # already closed
