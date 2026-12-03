"""Which agent CLIs are installed and the models each says it supports, kept in ~/.agentop/cli_models.json.

docs/0_04_start.md section 4 says how each tool is asked; nothing here sends a prompt to a model.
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
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from agentop import agentclis, jsonfile, paths
from agentop.agentclis.base import TIERS, AgentCli, Model

LOG = logging.getLogger(__name__)

VERSION = 1
QUERY_TIMEOUT = 25.0
VERSION_TIMEOUT = 10.0
# How long a first read with no catalogue yet waits for the refresh it joins; the shell lookup alone may take 15s.
FIRST_READ_WAIT = 45.0
OK, ERROR, MISSING, UNSUPPORTED = "ok", "error", "missing", "unsupported"

_cache: tuple[Optional[tuple[str, int, int]], dict] = (None, {})
_cache_lock = threading.Lock()
_refreshing = threading.Lock()
_shared: Optional[Future] = None
_shared_lock = threading.Lock()

# What an error message may carry from a tool's output that is nobody else's business.
_SECRET = re.compile(r"(?i)(bearer\s+\S+|sk-[a-z0-9_-]{8,}|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}|[a-z0-9_\-]{32,})")


def path() -> Path:
    return paths.data_dir() / "cli_models.json"


def redact(text: str, limit: int = 300) -> str:
    return _SECRET.sub("[redacted]", " ".join(text.split()))[:limit]


# ------------------------------------------------------------------ reading


def load() -> dict:
    """The saved catalogue, {} when there is none; re-read only when the file changes."""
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


def describe(agent: AgentCli) -> dict:
    """Where the tool's models in use come from, for the API and `agentop cli-models list`."""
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


def _shell_command(argv: list[str]) -> list[str]:
    shell = os.environ.get("SHELL") or "/bin/sh"
    return [shell, "-lic", shlex.join(argv)]


def _command(agent: AgentCli, args: list[str]) -> list[str]:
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


def _discover(agent: AgentCli, now: float, timeout: float) -> dict:
    work = paths.state_dir() / "cli-models"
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


def refresh(agents: Optional[list[AgentCli]] = None, timeout: float = QUERY_TIMEOUT) -> dict:
    """Ask every tool again, now, and save the catalogue. Returns it. Never raises for a tool's failure."""
    agents = list(agentclis.AGENTS if agents is None else agents)
    with _refreshing:
        present = {a.name for a in agentclis.installed(agents)}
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
        lock_path = path().with_name(".cli_models.lock")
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


def shared_refresh() -> Future:
    """A refresh to wait on: the one in flight in this process, joined, or a new one in the background.

    The service's start and each client's bootstrap ask this way, so they share one round of asking the tools.
    `agentop cli-models refresh` calls refresh() and always asks anew.
    """
    global _shared
    with _shared_lock:
        if _shared is not None and not _shared.done():
            return _shared
        future: Future = Future()
        _shared = future

    def work():
        try:
            future.set_result(refresh())
        except Exception as exc:
            LOG.exception("Refreshing the CLI model catalogue failed")
            future.set_exception(exc)

    threading.Thread(target=work, name="cli-models-refresh", daemon=True).start()
    return future


def refresh_in_background() -> Future:
    """Refresh without holding up the caller, as the service starts."""
    return shared_refresh()


def wait_shared(timeout: float) -> dict:
    """Join or start the shared refresh and wait up to timeout; the saved catalogue either way."""
    try:
        return shared_refresh().result(timeout)
    except (FutureTimeout, Exception):  # noqa: BLE001 - a slow or failed refresh leaves the last catalogue
        return load()


def ready(timeout: float = FIRST_READ_WAIT) -> dict:
    """The catalogue for a read: at once when one is saved, else after the refresh it joins (bounded)."""
    found = load()
    return found if found else wait_shared(timeout)
