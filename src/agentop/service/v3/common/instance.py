"""This service instance: its Config (config.toml), its Identity (service.json), and what it knows about itself."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import time
import tomllib
import uuid
from dataclasses import asdict, dataclass, fields, replace
from importlib import metadata
from pathlib import Path

from agentop import harnesses
from agentop.core import Sessions
from agentop.jsonfile import write_json_atomic
from agentop.paths import data_dir

from ... import API_VERSION
from .. import service_control

REPO_ROOT = Path(__file__).resolve().parents[5]
WEB_INDEX = REPO_ROOT / "webdist" / "index.html"
_ENTRY = re.compile(r'src="[^"]*assets/([^"/]+\.js)"')

DEFAULT_PORT = 9775
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MIN_CLIENT_TTL_SECONDS = 60
UPDATE_SOURCES = ("main", "release")


def parse_duration(value: str | int | float | None) -> float | None:
    """`90`, `"90s"`, `"30m"`, `"12h"` or `"30d"`, in seconds. `0`, `""` or `"none"` mean no limit (None)."""
    if value is None or value == 0:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < 0:
            raise ValueError(f"Not a duration: {value!r}")
        return float(value)
    text = str(value).strip().lower()
    if text in ("", "0", "none", "never"):
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if not match:
        raise ValueError(f"Not a duration: {value!r}. Use a number of seconds, or 30m, 12h, 30d.")
    return float(match[1]) * _UNITS[match[2] or "s"]


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    name: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    # How long a client stays signed in without renewing, and how long at most.
    client_ttl: str | int = "12h"
    client_max_age: str | int = "30d"
    # Past sessions agentop started are listed while they were used this recently.
    history_window: str | int = "30d"
    # How many sessions agentop runs at once, not counting a plugin's own.
    max_active_sessions: int = 20
    # What Update follows: "main", the branch (the default, for development), or
    # "release", the newest vX.Y.Z tag (the desktop app's own copy).
    update_from: str = "main"

    def __post_init__(self) -> None:
        if self.update_from not in UPDATE_SOURCES:
            raise ValueError(f"update_from must be one of {', '.join(UPDATE_SOURCES)}, not {self.update_from!r}")

    @staticmethod
    def path() -> Path:
        return data_dir() / "config.toml"

    @classmethod
    def load(cls, **overrides) -> Config:
        """Read config.toml, then apply overrides that are not None. Unknown keys are ignored."""
        known = {f.name for f in fields(cls)}
        values = {}
        if cls.path().exists():
            with open(cls.path(), "rb") as f:
                values = {k: v for k, v in tomllib.load(f).items() if k in known}
        return replace(cls(**values), **{k: v for k, v in overrides.items() if v is not None})

    @property
    def is_loopback(self) -> bool:
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    @property
    def client_ttl_seconds(self) -> float:
        seconds = parse_duration(self.client_ttl)
        if seconds is None or seconds < MIN_CLIENT_TTL_SECONDS:
            raise ValueError(f"client_ttl must be at least {MIN_CLIENT_TTL_SECONDS} seconds, not {self.client_ttl!r}")
        return seconds

    @property
    def client_max_age_seconds(self) -> float | None:
        return parse_duration(self.client_max_age)

    @property
    def history_window_seconds(self) -> float:
        seconds = parse_duration(self.history_window)
        if seconds is None:
            raise ValueError(f"history_window must be a duration, such as 30d, not {self.history_window!r}")
        return seconds

    @property
    def tls(self) -> bool:
        return bool(self.tls_cert and self.tls_key)


@dataclass(frozen=True)
class Identity:
    token: str
    instance_id: str
    name: str

    @staticmethod
    def path() -> Path:
        return data_dir() / "service.json"

    @classmethod
    def read(cls) -> Identity:
        """service.json as it is; OSError, ValueError or KeyError when it can't be read."""
        data = json.loads(cls.path().read_text())
        return cls(data["token"], data["instance_id"], data["name"])

    def save(self) -> None:
        # 0600, so the token is never readable by others.
        write_json_atomic(self.path(), asdict(self))

    @classmethod
    def load_or_create(cls, name: str | None = None) -> Identity:
        """The identity, created on first run. A given name replaces the stored one."""
        if cls.path().exists():
            cls.path().chmod(0o600)
            identity = cls.read()
            if name and name != identity.name:
                identity = replace(identity, name=name)
                identity.save()
            return identity
        identity = cls(secrets.token_urlsafe(32), str(uuid.uuid4()), name or socket.gethostname())
        identity.save()
        return identity

    @classmethod
    def rotate_token(cls) -> Identity:
        """Replace the token. Every saved connection stops working until it is given the new one."""
        identity = replace(cls.load_or_create(), token=secrets.token_urlsafe(32))
        identity.save()
        return identity


class Instance:
    """The running service: its config and identity, when and from what it started, and the tools on its host."""

    def __init__(self, config: Config, identity: Identity, *, identity_file: Path | None = None, tools: list[str] | None = None):
        self.config = config
        self._identity = identity
        # Set when the identity came from service.json: a token rotated by the CLI then works at once, and the old one stops.
        self._identity_file = identity_file
        self._identity_mtime: int | None = None
        # The tools found on this host at start (host.prepare); None in tests, then found on first ask.
        self._tools = tools
        self.started_at = time.time()
        self._started: dict[str, str | None] = {}

    @classmethod
    def load(cls, config: Config | None = None, tools: list[str] | None = None) -> Instance:
        """This host's service, from config.toml and service.json (created on first run)."""
        config = config or Config.load()
        return cls(config, Identity.load_or_create(config.name), identity_file=Identity.path(), tools=tools)

    @property
    def identity(self) -> Identity:
        if self._identity_file is None:
            return self._identity
        try:
            mtime = self._identity_file.stat().st_mtime_ns
        except OSError:
            return self._identity  # keep the last good one rather than locking everyone out
        if mtime != self._identity_mtime:
            try:
                self._identity = Identity.read()
            except (OSError, ValueError, KeyError):
                return self._identity
            self._identity_mtime = mtime
        return self._identity

    @staticmethod
    def version() -> str:
        try:
            return metadata.version("agentop")
        except metadata.PackageNotFoundError:
            return "0.0.0"

    @staticmethod
    def install_kind() -> str:
        return "git" if (REPO_ROOT / ".git").exists() else "unknown"

    @staticmethod
    def ui_build() -> str | None:
        """Read on every call: an update or build-ui.sh replaces the app without a restart."""
        try:
            found = _ENTRY.search(WEB_INDEX.read_text())
        except OSError:
            return None
        return found.group(1) if found else None

    @staticmethod
    def _git(*args: str) -> str | None:
        if not (REPO_ROOT / ".git").exists():
            return None
        try:
            r = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() or None

    @classmethod
    def checkout_commit(cls) -> str | None:
        return cls._git("rev-parse", "--short", "HEAD")

    def note_start(self) -> None:
        """Note the commit and ref now, at startup, as the checkout can move under the running process."""
        self._started.setdefault("commit", self.checkout_commit())
        # The tag HEAD is exactly at, else its branch.
        self._started.setdefault("ref", self._git("describe", "--tags", "--exact-match", "HEAD") or self._git("symbolic-ref", "--short", "-q", "HEAD"))

    def started_commit(self) -> str | None:
        self.note_start()
        return self._started["commit"]

    def started_ref(self) -> str | None:
        self.note_start()
        return self._started["ref"]

    def capabilities(self) -> tuple[service_control.ServiceManager, dict[str, bool]]:
        current = service_control.for_process(os.getpid())
        updatable = current.can_control and self.install_kind() == "git"
        return current, {"stop": current.can_control, "restart": current.can_control, "update": updatable}

    async def installed_tools(self) -> list[str]:
        """The tools found on this host, looked for once."""
        if self._tools is None:
            found = await asyncio.to_thread(harnesses.installed, harnesses.AGENTS)
            self._tools = [agent.name for agent in found]
        return self._tools

    async def tools(self) -> list[dict]:
        installed = await self.installed_tools()
        return [
            {"name": agent.name, "installed": agent.name in installed, "supports_resume": agent.get_resume_cmd("x") is not None}
            for agent in harnesses.AGENTS
        ]

    async def info(self, plugins: int = 0) -> dict:
        current, allowed = await asyncio.to_thread(self.capabilities)
        return {
            "version": self.version(),
            "api_version": API_VERSION,
            "name": self.identity.name,
            "commit": await asyncio.to_thread(self.started_commit),
            "ref": await asyncio.to_thread(self.started_ref),
            "checkout_commit": await asyncio.to_thread(self.checkout_commit),
            "uptime_seconds": int(time.time() - self.started_at),
            "started_at": self.started_at,
            "pid": os.getpid(),
            "tmux_version": await asyncio.to_thread(Sessions.tmux_version),
            "manager": current.name,
            "capabilities": allowed,
            "install_kind": self.install_kind(),
            "tls": self.config.tls,
            "plugins": plugins,
            "ui_build": await asyncio.to_thread(self.ui_build),
        }
