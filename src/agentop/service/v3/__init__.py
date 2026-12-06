"""The v3 service, all of it: app.py (FastAPI, its lifespan, serve), api.py (/api/v3), one folder per area, and common/.

Run alone with `agentop serve --v3`; `agentop serve` mounts its API at /api/v3 beside /api/v2, sharing the stores.
"""

from .api import create_api
from .app import create_app, serve
from .common.context import Context

__all__ = ["Context", "create_api", "create_app", "serve"]
