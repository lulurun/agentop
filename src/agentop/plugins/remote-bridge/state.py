"""Exclusive client leases and one-shot dispatch, owned by the service event loop."""
from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException

from .protocol import LEASE_SECONDS, MAX_CLIENTS, REQUEST_SECONDS


@dataclass
class Request:
    id: str
    payload: dict
    expires: float
    result: asyncio.Future
    discovery: bool = False
    phase: str = "queued"
    target: dict | None = None


@dataclass
class Lease:
    session: str
    terminal: str
    client: str
    capability: str
    expires: float
    active: Callable[[str], bool]
    request: Request | None = None


class Bridge:
    def __init__(self, terminal, source_session, clock=time.monotonic):
        self.terminal = terminal
        self.source_session = source_session
        self.clock = clock
        self.leases: dict[str, Lease] = {}
        self.running = False

    def sweep(self) -> None:
        now = self.clock()
        for lease in list(self.leases.values()):
            if lease.expires <= now or not lease.active(lease.client):
                self.drop(lease, "client_disconnected")
            elif self.terminal(lease.session) != lease.terminal:
                self.drop(lease, "source_session_closed")
            elif lease.request and lease.request.expires <= now:
                self.finish(lease, "request_timed_out")

    def attach(self, session: str, client: str, active) -> Lease:
        self.sweep()
        terminal = self.terminal(session)
        if not self.running or terminal is None or self.source_session(terminal) != session or not active(client):
            raise HTTPException(410, "Source attachment unavailable")
        if session in self.leases:
            raise HTTPException(409, "Source session already bound to a client instance")
        if len(self.leases) >= MAX_CLIENTS:
            raise HTTPException(503, "Too many bridge leases")
        lease = Lease(session, terminal, client, secrets.token_urlsafe(32), self.clock() + LEASE_SECONDS, active)
        self.leases[session] = lease
        return lease

    def bound(self, session: str) -> Lease | None:
        self.sweep()
        return self.leases.get(session)

    def authorize(self, session: str, client: str, capability: str) -> Lease:
        self.sweep()
        lease = self.leases.get(session)
        if (not self.running or lease is None or lease.client != client
                or not secrets.compare_digest(lease.capability.encode(), capability.encode())):
            raise HTTPException(403, "No matching bridge lease")
        return lease

    def submit(self, lease: Lease, request_id: str, payload: dict) -> Request:
        self.sweep()
        if self.leases.get(lease.session) is not lease:
            raise HTTPException(410, "client_disconnected")
        if lease.request:
            raise HTTPException(409, "source_session_busy")
        request = Request(request_id, payload, self.clock() + REQUEST_SECONDS, asyncio.get_running_loop().create_future(),
                          discovery=payload.get("operation") == "list")
        lease.request = request
        return request

    def renew(self, lease: Lease) -> None:
        lease.expires = self.clock() + LEASE_SECONDS

    def claim(self, lease: Lease) -> dict | None:
        self.renew(lease)
        request = lease.request
        if request and request.phase == "queued":
            request.phase = "claimed"
            payload, request.payload = request.payload, {}
            return {"request_id": request.id, "payload": payload}
        return None

    def advance(self, lease: Lease, request_id: str, phase: str) -> Request:
        request = lease.request
        if request is None or request.id != request_id or request.phase != phase:
            raise HTTPException(409, "Bridge request is no longer in the required state")
        return request

    def finish(self, lease: Lease, reason: str, status: str | None = None, details: dict | None = None) -> None:
        request = lease.request
        if request is None:
            return
        lease.request = None
        request.payload = {}
        request.result.set_result({
            **({"target": request.target} if request.target else {}),
            **(details or {}),
            "request_id": request.id,
            "status": status or ("unknown" if request.phase == "dispatching" else "failed"),
            "reason": reason,
        })

    def drop(self, lease: Lease, reason: str) -> None:
        self.finish(lease, reason)
        del self.leases[lease.session]

    def stop(self) -> None:
        self.running = False
        for lease in list(self.leases.values()):
            self.drop(lease, "bridge_disabled_or_stopped")
