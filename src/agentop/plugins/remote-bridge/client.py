"""Local submit interface for CLI operations."""
from __future__ import annotations

import socket

from agentop.service.local_peer import PeerCredentialsUnavailable, credentials, require_peer_credentials

from .protocol import (
    IO_SECONDS,
    MAX_FRAME,
    REQUEST_SECONDS,
    frame,
    read_frame,
    socket_path,
)


def submit(payload: dict) -> dict:
    """Submit once from a verified source pane and return the bridge outcome."""
    submitted = False
    try:
        require_peer_credentials()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(IO_SECONDS + 1)
            conn.connect(str(socket_path()))
            credentials(conn)
            with conn.makefile("rb") as incoming:
                offer = read_frame(incoming.readline(MAX_FRAME + 1))
                if offer.get("status") != "ready":
                    return offer
                try:
                    message = frame({"request_id": offer["request_id"], "payload": payload})
                except (TypeError, ValueError, RecursionError):
                    return {"status": "failed", "reason": "invalid_payload"}
                if len(message) > MAX_FRAME:
                    return {"status": "failed", "reason": "payload_too_large"}
                submitted = True
                conn.sendall(message)
                conn.settimeout(REQUEST_SECONDS + IO_SECONDS + 2)
                return read_frame(incoming.readline(MAX_FRAME + 1))
    except PeerCredentialsUnavailable:
        return {"status": "failed", "reason": "source_peer_credentials_unavailable"}
    except (OSError, TypeError, ValueError, KeyError, RecursionError):
        if submitted:
            return {"status": "unknown", "reason": "source_transport_lost"}
        return {"status": "failed", "reason": "source_bridge_unavailable"}
