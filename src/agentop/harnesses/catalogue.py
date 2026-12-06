"""The harness catalogue, ~/.agentop/harness_catalogue.json: which tools this host has, where, and the models each lists.

`agentop serve` makes it when there is none; `agentop harness-catalogue refresh` asks again. docs/0_04_sessions.md section 2.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from agentop import harnesses, jsonfile, paths
from agentop.harnesses.models import TIERS, Model
from agentop.core import OpsError

if TYPE_CHECKING:
    from agentop.harnesses.base import Harness

LOG = logging.getLogger(__name__)

VERSION = 1
QUERY_TIMEOUT = 25.0
VERSION_TIMEOUT = 10.0
SHELL_TIMEOUT = 15.0
OK, ERROR, MISSING, UNSUPPORTED = "ok", "error", "missing", "unsupported"

_cache: tuple[Optional[tuple[str, int, int]], dict] = (None, {})
_cache_lock = threading.Lock()
_refreshing = threading.Lock()
_settings_lock = threading.Lock()
# Prefixes each found program in the shell's output, which also holds whatever the user's rc files print.
_FOUND = "__agentop_found__ "

# What an error message may carry from a tool's output that is nobody else's business.
_SECRET = re.compile(r"(?i)(bearer\s+\S+|sk-[a-z0-9_-]{8,}|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}|[a-z0-9_\-]{32,})")


class NotSetUp(OpsError):
    def __init__(self):
        super().__init__(f"agentop is not set up on this host: there is no {path().name}. "
                         "Run `agentop serve` first, or `agentop harness-catalogue refresh`.")


def path() -> Path:
    return paths.data_dir() / "harness_catalogue.json"


def settings_path() -> Path:
    return paths.state_dir() / "start.json"


def settings() -> dict:
    """This host's start settings: `default_models`, and `idle_hours` for tidying."""
    try:
        saved = json.loads(settings_path().read_text())
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def default_models() -> dict[str, Optional[str]]:
    saved = settings().get("default_models")
    return dict(saved) if isinstance(saved, dict) else {}


def save_default_models(chosen: dict) -> dict[str, Optional[str]]:
    """Merged per tool; None leaves a tool on its own default. Raises ValueError for an unknown tool or model."""
    if not isinstance(chosen, dict):
        raise ValueError("default_models maps a tool to a model, or to null for the tool's own default")
    # Saves run in threads: without the lock two of them merge into the same old file and one is lost.
    with _settings_lock:
        saved = settings()
        found = default_models()
        for tool, model in chosen.items():
            agent = harnesses.get_agent(tool)
            if agent is None:
                raise ValueError(f"Unknown tool: {tool}")
            found[tool] = agent.model_id(str(model), agent.listed_models()) if model else None
        jsonfile.write_json_atomic(settings_path(), {**saved, "default_models": found})
        return found


def redact(text: str, limit: int = 300) -> str:
    return _SECRET.sub("[redacted]", " ".join(text.split()))[:limit]


# ------------------------------------------------------------------ reading


def load() -> dict:
    """The saved catalogue, {} when there is none; re-read only when the file changes, so reads are cheap."""
    global _cache
    target = path()
    try:
        stat = target.stat()
        key: Optional[tuple[str, int, int]] = (str(target.absolute()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    with _cache_lock:
        if _cache[0] == key:
            return _cache[1]
    try:
        data = json.loads(target.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("tools"), dict):
        data = {}
    with _cache_lock:
        _cache = (key, data)
    return data


def entry(name: str) -> dict:
    found = load().get("tools", {}).get(name)
    return found if isinstance(found, dict) else {}


def _model(raw: dict) -> Optional[Model]:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    tier = raw.get("tier") if raw.get("tier") in TIERS else "standard"
    return Model(str(raw.get("label") or raw["id"]), str(raw["id"]), tier,
                 tuple(str(a) for a in raw.get("aliases") or ()), str(raw.get("description") or ""))


def models_for(name: str) -> tuple[Model, ...]:
    """The models the tool last listed, kept through a failed refresh; () for a missing tool or one never asked."""
    found = entry(name)
    if found.get("status") == MISSING:
        return ()
    return tuple(m for m in (_model(raw) for raw in found.get("models") or ()) if m)


def describe(agent: Harness) -> dict:
    """Where the tool's models in use come from, for the API and `agentop harness-catalogue list`."""
    found = entry(agent.name)
    listed = bool(models_for(agent.name))
    return {
        "status": found.get("status"),
        "source": found.get("source") if listed else None,
        "installed": found.get("installed"),
        "version": found.get("version"),
        "queried_at": found.get("queried_at"),
        "ok_at": found.get("ok_at"),
        "stale": bool(found.get("stale")),
        "error": found.get("error"),
        "default_model": found.get("default_model"),
    }


# ------------------------------------------------------------------ asking the tools


def locate(agents: Iterable[Harness]) -> dict[str, str]:
    """Where each tool's program is, by name, for the ones found.

    Sessions are typed into the user's own shell, so that is where to look: the
    service's PATH is often shorter (a systemd unit's is). A program found by either counts.
    """
    agents = list(agents)
    binaries = {agent.binary for agent in agents}
    found = {b: where for b in binaries if (where := shutil.which(b))}
    # The shell's answer wins: it is the program a session would run.
    found.update(_found_by_shell(binaries))
    return {agent.name: found[agent.binary] for agent in agents if agent.binary in found}


def _found_by_shell(binaries: Iterable[str]) -> dict[str, str]:
    """The programs a login, interactive shell of the user's finds on its PATH, and where."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    script = "; ".join(
        f"p=$(command -v {shlex.quote(b)} 2>/dev/null) && echo {shlex.quote(_FOUND + b)} \"$p\""
        for b in sorted(binaries)
    )
    try:
        result = subprocess.run([shell, "-lic", script], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors="replace", timeout=SHELL_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in result.stdout.splitlines():
        if line.startswith(_FOUND):
            binary, _, where = line[len(_FOUND):].strip().partition(" ")
            # An alias or a function prints its name, not a path: run it by name then.
            found[binary] = where if where.startswith("/") else binary
    return found


def _shell_command(argv: list[str]) -> list[str]:
    shell = os.environ.get("SHELL") or "/bin/sh"
    return [shell, "-lic", shlex.join(argv)]


def _command(agent: Harness, args: list[str]) -> list[str]:
    program = agent.executable or agent.binary
    if os.path.isabs(program):
        return [program, *args]
    found = shutil.which(program)
    # A name the user's shell found as an alias or function runs only in that shell.
    return [found, *args] if found else _shell_command([program, *args])


def run(cmd: list[str], stdin: Optional[str], timeout: float, cwd: Path) -> str:
    """stdout of cmd. Raises RuntimeError on failure, a non-zero exit, or timeout; its whole process group is killed then."""
    cwd.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, text=True, errors="replace", start_new_session=True,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run {Path(cmd[0]).name}: {exc.strerror or exc}") from None
    try:
        stdout, stderr = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        raise RuntimeError(f"took over {timeout:g}s") from None
    if proc.returncode != 0:
        lines = (stderr or stdout).strip().splitlines()
        raise RuntimeError(f"exited with {proc.returncode}: {lines[-1] if lines else 'no output'}")
    return stdout


def _discover(agent: Harness, now: float, timeout: float) -> dict:
    work = paths.state_dir() / "harness-catalogue"
    found = {"installed": True, "executable": agent.executable, "queried_at": now}
    try:
        version = run(_command(agent, ["--version"]), None, min(timeout, VERSION_TIMEOUT), work).strip().splitlines()
        found["version"] = redact(version[-1], 80) if version else None
    except RuntimeError:
        found["version"] = None
    try:
        listed = agent.list_models(lambda args, stdin: run(_command(agent, args), stdin, timeout, work))
    except Exception as exc:  # noqa: BLE001 - a tool printing something new must not stop the others' refresh
        return {**found, "status": ERROR, "source": None, "error": redact(str(exc)), "models": []}
    if listed is None:
        return {**found, "status": UNSUPPORTED, "source": None, "error": "the tool has no way to list its models", "models": []}
    return {**found, "status": OK, "source": listed.source, "error": None, "ok_at": now, "stale": False,
            "default_model": listed.default, "models": [{**asdict(m), "aliases": list(m.aliases)} for m in listed.models]}


def _keep_listed(new: dict, old: dict) -> dict:
    """A failed ask keeps the models the last good one found, marked stale."""
    if new["status"] != ERROR or not old.get("models"):
        return new
    return {**new, "models": old["models"], "source": old.get("source"), "ok_at": old.get("ok_at"),
            "default_model": old.get("default_model"), "stale": True}


def refresh(agents: Optional[list[Harness]] = None, timeout: float = QUERY_TIMEOUT) -> dict:
    """Ask every tool again, now, and save the catalogue. Returns it. Never raises for a tool's failure."""
    agents = list(harnesses.AGENTS if agents is None else agents)
    with _refreshing:
        present = locate(agents)
        for agent in agents:
            if agent.name in present:
                agent.executable = present[agent.name]
        now = time.time()
        results: dict[str, dict] = {}
        asked = [a for a in agents if a.name in present]
        if asked:
            with ThreadPoolExecutor(max_workers=len(asked)) as pool:
                for agent, result in zip(asked, pool.map(lambda a: _discover(a, now, timeout), asked)):
                    results[agent.name] = result
        for agent in agents:
            if agent.name not in present:
                results[agent.name] = {"installed": False, "executable": None, "version": None, "queried_at": now,
                                       "status": MISSING, "source": None, "error": f"{agent.binary} is not on PATH",
                                       "models": []}
        lock_path = path().with_name(".harness_catalogue.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = load().get("tools", {})
            tools = {name: entry for name, entry in old.items() if isinstance(entry, dict)}
            for name, result in results.items():
                tools[name] = {"tool": name, **_keep_listed(result, tools.get(name) or {})}
            data = {"version": VERSION, "refreshed_at": now, "tools": tools}
            jsonfile.write_json_atomic(path(), data)
    for name, result in results.items():
        if result["status"] == ERROR:
            LOG.warning("Could not list %s's models: %s", name, result["error"])
    return data
