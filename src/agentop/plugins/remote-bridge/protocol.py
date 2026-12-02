"""Wire limits and local socket location shared by the service and CLI."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from agentop.paths import state_dir
from agentop.prompt import MAX_BYTES

LEASE_SECONDS = 15
REQUEST_SECONDS = 30
IO_SECONDS = 5
MAX_FRAME = MAX_BYTES
MAX_CLIENTS = 64


def socket_path() -> Path:
    state = state_dir().resolve()
    path = state / "remote-bridge" / "ingress.sock"
    if len(os.fsencode(path)) < 100:
        return path
    key = hashlib.sha256(os.fsencode(state)).hexdigest()[:20]
    return Path("/tmp") / f"agentop-remote-{os.getuid()}-{key}" / "ingress.sock"


def frame(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def read_frame(raw: bytes) -> dict:
    if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
        raise ValueError("Invalid bridge frame length")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError("Expected a bridge object")
    return value
