"""/api/v3: a folder per area, common/, and the host-side modules tool_setup, service_control, self_update
and openapi_export. agentop.api mounts it and runs `agentop serve`.
"""

from .common.context import Context

__all__ = ["Context"]
