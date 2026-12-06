"""Changes: the repositories in a folder, and two levels below it, with uncommitted changes."""

from __future__ import annotations

from . import routes


def register(api):
    routes.add_routes(api)
