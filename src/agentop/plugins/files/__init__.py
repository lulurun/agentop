"""Files: list a session's or project's folders and read a file in them, over /api/v3 (routes.py)."""

from __future__ import annotations

from . import routes


def register(api) -> None:
    routes.add_routes(api)
