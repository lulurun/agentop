"""Own-service CLI access to an exact attached client."""
from __future__ import annotations

import ipaddress
import json

from fastapi import APIRouter, HTTPException, Request

from agentop import paths
from ..client_calls import MAX_FRAME, METHOD, valid_id
from .context import AUTHED, Ctx

router = APIRouter(dependencies=AUTHED)


@router.post("/client-calls", include_in_schema=False)
async def call(request: Request, ctx: Ctx):
    try:
        loopback = request.client and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise HTTPException(403, "Client calls require own-service loopback access")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_FRAME:
            raise HTTPException(413, "Client call too large")
    try:
        body = json.loads(raw)
        if not isinstance(body, dict) or set(body) != {"version", "id", "source", "method", "arguments"} or type(body["version"]) is not int or body["version"] != 1:
            raise ValueError
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        source, method, request_id, arguments = (body[key] for key in ("source", "method", "id", "arguments"))
        if (not all(isinstance(value, str) for value in (source, method, request_id))
                or len(source) > 256 or not valid_id(request_id) or not METHOD.fullmatch(method)
                or not isinstance(arguments, list) or len(arguments) > 8):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(422, "Invalid client method envelope") from None
    row = ctx.store.get(source)
    if not row or not row.get("managed") or row.get("readonly") or row.get("status") != "running":
        raise HTTPException(409, "Source session is unavailable")
    return await ctx.client_calls.request(source, request_id, method, arguments,
                                          paths.state_dir() / "client-calls.sqlite3", ctx.clients.is_active, (row.get("pid"), row.get("created_at")))
