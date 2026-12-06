"""/ui: what only the app needs, beside the core operations: the folder picker, each project's layout, and session details."""

from __future__ import annotations

from fastapi import APIRouter

from ..common.context import AUTHED
from .dirs import routes as dirs
from .layout import routes as layout
from .sessions import routes as sessions

router = APIRouter(prefix="/ui", dependencies=AUTHED)
router.include_router(dirs.router)
router.include_router(layout.router)
router.include_router(sessions.router)
