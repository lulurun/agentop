"""Bound client method envelopes and conservative replay protection."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException, WebSocket

MAX_FRAME = 512 * 1024
MAX_AGE_MS = 60_000
REQUEST_ID = re.compile(r"^(\d{13})-[A-Za-z0-9_-]{22}$")
METHOD = re.compile(r"^(?:getHosts|getSessions|getSession|plugin\.[a-z][a-z0-9_]*)$")


def valid_id(value: str) -> bool:
    match = REQUEST_ID.fullmatch(value)
    return bool(match and abs(time.time() * 1000 - int(match[1])) <= MAX_AGE_MS)


@dataclass(eq=False)
class Route:
    session: str
    client_id: str
    instance: str
    socket: WebSocket
    generation: tuple
    pending: dict[str, asyncio.Future] = field(default_factory=dict)


class ClientCalls:
    def __init__(self):
        self.routes: dict[str, set[Route]] = {}

    def attach(self, session: str, client_id: str, instance: str, socket: WebSocket, generation: tuple = (None, None)) -> Route:
        route = Route(session, client_id, instance, socket, generation)
        self.routes.setdefault(session, set()).add(route)
        return route

    def detach(self, route: Route) -> None:
        routes = self.routes.get(route.session, set())
        routes.discard(route)
        if not routes:
            self.routes.pop(route.session, None)
        for future in route.pending.values():
            if not future.done():
                future.set_result({"status": "unknown", "reason": "bound_client_disconnected"})
        route.pending.clear()

    @staticmethod
    def reserve(path: Path, request_id: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=3)) as db, db:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, reserved REAL NOT NULL)")
            db.execute("DELETE FROM calls WHERE reserved < ?", (time.time() - 180,))
            if db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] >= 4096:
                raise HTTPException(503, "Client call capacity reached")
            try:
                db.execute("INSERT INTO calls VALUES (?, ?)", (request_id, time.time()))
            except sqlite3.IntegrityError:
                raise HTTPException(409, "Request already reserved; do not retry uncertain input") from None

    async def request(self, source: str, request_id: str, method: str, arguments: list, path: Path, active, generation: tuple = (None, None)) -> dict:
        candidates = [route for route in self.routes.get(source, ()) if active(route.client_id) and route.generation == generation]
        if len(candidates) != 1:
            raise HTTPException(409, "No bound client" if not candidates else "Multiple clients are attached to the source session")
        route = candidates[0]
        if len(route.pending) >= 8:
            raise HTTPException(429, "Too many pending client calls")
        try:
            await asyncio.to_thread(self.reserve, path, request_id)
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Client call replay protection unavailable") from None
        if route not in self.routes.get(source, ()) or not active(route.client_id):
            raise HTTPException(409, "Bound client disconnected")
        future = asyncio.get_running_loop().create_future()
        route.pending[request_id] = future
        try:
            await route.socket.send_json({"type": "client-call", "id": request_id, "method": method,
                                          "arguments": arguments, "source": source, "instance": route.instance})
            result = await asyncio.wait_for(future, 45)
            if not active(route.client_id):
                return {"status": "unknown", "reason": "bound_client_revoked"}
            return result
        except (TimeoutError, OSError, RuntimeError):
            return {"status": "unknown", "reason": "client_result_unconfirmed"}
        finally:
            route.pending.pop(request_id, None)

    def complete(self, route: Route, frame: dict) -> None:
        future = route.pending.get(frame.get("id"))
        result = frame.get("result")
        if future is None or future.done() or not isinstance(result, dict):
            return
        if len(json.dumps(result, ensure_ascii=True).encode()) > MAX_FRAME:
            result = {"status": "unknown", "reason": "result_too_large"}
        future.set_result(result)
