"""Times every HTTP request by its route's template. Sockets pass through untouched."""

from __future__ import annotations

import time

from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentop.measure import MEASURES, PREFLIGHT, UNMATCHED, WEB_APP


def _route(scope: Scope) -> tuple[str | None, str]:
    """The method and template of the route that answered. What the client sent never becomes a name."""
    route = scope.get("route")
    # A newer FastAPI leaves the included route without its prefix, and keeps the whole template beside it.
    whole = scope.get("fastapi", {}).get("effective_route_context")
    template = getattr(whole, "path", None) or getattr(route, "path", None)
    if template is None:
        if isinstance(scope.get("endpoint"), StaticFiles):
            return None, WEB_APP
        return None, PREFLIGHT if scope["method"] == "OPTIONS" else UNMATCHED
    if scope["method"] not in (getattr(route, "methods", None) or ()):
        return None, UNMATCHED
    return scope["method"], template


class RequestTimes:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status, ended = 0, None

        async def noted(message: Message) -> None:
            nonlocal status, ended
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                # Before it is sent, so neither a slow client nor work after the answer counts.
                ended = time.perf_counter()
            await send(message)

        MEASURES.in_flight += 1
        started = time.perf_counter()
        try:
            await self.app(scope, receive, noted)
        except Exception:
            status = status or 500
            raise
        finally:
            MEASURES.in_flight -= 1
            MEASURES.request(*_route(scope), ((ended or time.perf_counter()) - started) * 1000, status)
