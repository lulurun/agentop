"""The record of every session agentop started, running or ended: ~/.agentop/state/sessions.json, keyed by tmux session name.

Both the CLI and the service write it, so every read-modify-write holds a lock on
a separate file: the JSON file itself is replaced on each write.
"""

from __future__ import annotations

import fcntl
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from agentop.core import project_records
from agentop.jsonfile import move_aside, write_json_atomic
from agentop.paths import projects_dir, state_dir

LOG = logging.getLogger(__name__)

DEFAULT_PROJECT = project_records.DEFAULT
VERSION = 2
# Ended sessions kept for each project, newest first: History lists them from here.
KEEP_ENDED = {DEFAULT_PROJECT: 100}
KEEP_ENDED_OTHER = 50

_lock = threading.Lock()
# The date and time agentop used to add to a resumed session's name.
_RESUMED_AT = re.compile(r"\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


class RegistryError(RuntimeError):
    """The record file can't be read, so it isn't written: a write would replace every record with nothing."""


def is_open(project: str) -> bool:
    """Whether a project is open: a closed one's records are kept but not listed."""
    return project == DEFAULT_PROJECT or project_records.exists(project)


def check_project(project: str) -> None:
    """Before a record goes into a project: the default one is made on first use, any other must exist."""
    if project == DEFAULT_PROJECT:
        project_records.ensure_default()
    elif not project_records.exists(project):
        raise RegistryError(f"No project called {project}")


def path() -> Path:
    return state_dir() / "sessions.json"


@contextmanager
def _exclusive():
    """Hold the record lock, across threads and across processes."""
    state_dir().mkdir(parents=True, exist_ok=True)
    with _lock, open(state_dir() / "sessions.lock", "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        _migrate()
        yield


def _parse(text: str) -> dict:
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.setdefault("sessions", {}), dict):
        raise TypeError("not a session record file")
    return data


def _read() -> dict:
    try:
        data = _parse(path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as exc:
        LOG.warning("%s can't be read (%s); listing no records", path(), exc)
        return {}
    return data["sessions"] if data.get("version") == VERSION else {}


def load(*, closed: bool = False) -> dict:
    """Every record, each with its `project`. Records of closed projects only with `closed`.

    An unreadable file reads as empty; only a write moves it aside.
    """
    if _needs_migration():
        with _exclusive():
            pass
    sessions = {name: {**record, "project": record.get("project") or DEFAULT_PROJECT} for name, record in _read().items()}
    if not closed:
        open_projects = {p for p in {r["project"] for r in sessions.values()} if is_open(p)}
        sessions = {name: record for name, record in sessions.items() if record["project"] in open_projects}
    return {"sessions": sessions}


def _load_for_update() -> dict:
    """The file, to change and save. Call it holding the lock. Raises RegistryError rather than return an empty one.

    A file that isn't a record file is moved aside first, so it can be recovered by
    hand and the next write starts a new one. A read that fails (a full disk, a
    permission) leaves the file where it is.
    """
    try:
        text = path().read_text()
    except FileNotFoundError:
        return {"version": VERSION, "sessions": {}}
    except OSError as exc:
        raise RegistryError(f"{path()} can't be read: {exc}") from exc
    try:
        return _parse(text)
    except (ValueError, TypeError) as exc:
        aside = move_aside(path(), f"isn't a valid session record file ({exc})")
        raise RegistryError(f"{path()} wasn't a valid session record file; it was moved to {aside}") from exc


def _save(data: dict) -> None:
    data["version"] = VERSION
    write_json_atomic(path(), data)


@contextmanager
def locked_session(name: str):
    """Hold the records stable while applying one session operation."""
    with _exclusive():
        record = _read().get(name)
        yield {**record, "project": record.get("project") or DEFAULT_PROJECT} if record is not None else {}


def upsert_session(name: str, fields: dict):
    """Merge fields into a record. A value of None removes that field.

    `project` places a new record; a record stays in the project it is in.
    """
    fields = dict(fields)
    wanted = fields.pop("project", None)
    with _exclusive():
        data = _load_for_update()
        record = data["sessions"].get(name)
        if record is None:
            project = wanted or DEFAULT_PROJECT
            check_project(project)
            record = data["sessions"][name] = {"project": project}
        record.setdefault("project", DEFAULT_PROJECT)
        for key, value in fields.items():
            if value is None:
                record.pop(key, None)
            else:
                record[key] = value
        _save(data)


def update_session(name: str, change: Callable[[dict], dict]):
    """Merge what `change(record)` answers into a record that is there, read and written under one lock."""
    with _exclusive():
        data = _load_for_update()
        record = data["sessions"].get(name)
        if record is None:
            return
        fields = change(dict(record))
        if fields:
            record.update(fields)
            _save(data)


def move_session(name: str, project: str):
    """Move a record to another project, as when a plugin's older sessions move into their project."""
    with _exclusive():
        data = _load_for_update()
        record = data["sessions"].get(name)
        if record is None or record.get("project") == project:
            return
        check_project(project)
        record["project"] = project
        _save(data)


def remove_session(name: str):
    with _exclusive():
        data = _load_for_update()
        if data["sessions"].pop(name, None) is not None:
            _save(data)


def mark_ended_and_prune(live_names: set[str], now: float | None = None) -> list[str]:
    """Stamp records whose tmux session is gone, then keep only each project's newest ended ones.

    Failed starts are kept: they are the user's to dismiss. Returns the names that were removed.
    """
    now = time.time() if now is None else now
    removed = []
    with _exclusive():
        data = _load_for_update()
        changed = False
        ended: dict[str, list[tuple[float, str]]] = {}
        for name, record in data["sessions"].items():
            if name in live_names or record.get("status") in ("starting", "failed"):
                continue
            if record.get("ended_at") is None:
                record["ended_at"] = now
                changed = True
            ended.setdefault(record.get("project") or DEFAULT_PROJECT, []).append((record["ended_at"], name))
        for project, rows in ended.items():
            rows.sort(reverse=True)
            for _, name in rows[KEEP_ENDED.get(project, KEEP_ENDED_OTHER):]:
                del data["sessions"][name]
                removed.append(name)
                changed = True
        if changed:
            _save(data)
    return removed


_STRICTNESS = {"guarded": 1, "locked": 2}


def input_policy(tool: str, agent_session_id: str, project: str, *, name: str = "") -> dict:
    """The strictest human-input policy of the new session and its conversation in this project."""
    records = load()["sessions"]
    found = [r for r in records.values()
             if r.get("tool") == tool and r.get("agent_session_id") == agent_session_id
             and r["project"] == project and r.get("human_input") in _STRICTNESS]
    target = records.get(name, {})
    if target.get("project") == project and target.get("human_input") in _STRICTNESS:
        found.insert(0, target)
    if not found:
        return {}
    strictest = max(found, key=lambda r: _STRICTNESS[r["human_input"]])
    return {"human_input": strictest["human_input"], "human_input_notice": strictest.get("human_input_notice", "")}


def remove_agent_session(tool: str, agent_session_id: str) -> list[str]:
    """Drop every record of the agent session, as when its transcript is deleted. Returns their names."""
    with _exclusive():
        data = _load_for_update()
        names = [name for name, record in data["sessions"].items()
                 if record.get("tool") == tool and record.get("agent_session_id") == agent_session_id]
        for name in names:
            del data["sessions"][name]
        if names:
            _save(data)
    return names


# ------------------------------------------------------------------ from the files before this one


def _project_files() -> list[Path]:
    root = projects_dir()
    return sorted(root.glob("*/.project/sessions.json")) if root.is_dir() else []


def _needs_migration() -> bool:
    if _project_files():
        return True
    try:
        return json.loads(path().read_text()).get("version") != VERSION
    except (OSError, ValueError, AttributeError):
        return False


def _migrate() -> None:
    """Fold the older files into this one, once. Call it holding the lock.

    Before this file there was one per project, `.project/sessions.json`, and before
    projects, this path held the default project's records without a version. A
    plugin's sessions there (`owner`) become read-only and uncounted; the date a
    resume added to a name goes. A record's `cwd` becomes `work_dir`. Each file moved in is left as
    `sessions.json.migrated`.
    """
    files = _project_files()
    try:
        current = _parse(path().read_text())
    except FileNotFoundError:
        current = None
    except (OSError, ValueError, TypeError) as exc:
        if not files:
            return
        aside = move_aside(path(), f"isn't a valid session record file ({exc})")
        LOG.warning("%s was moved to %s", path(), aside)
        current = None
    if current is not None and current.get("version") == VERSION and not files:
        return
    sessions: dict[str, dict] = {}
    if current is not None and current.get("version") != VERSION:
        for name, record in current["sessions"].items():
            if record.pop("owner", None):
                record.update(readonly=True, counted=False)
            if record.get("display_name"):
                record["display_name"] = _RESUMED_AT.sub("", record["display_name"]).strip() or record["display_name"]
            if "cwd" in record:
                record["work_dir"] = record.pop("cwd")
            sessions[name] = {**record, "project": DEFAULT_PROJECT}
        path().replace(path().with_name("sessions.json.migrated"))
        current = None
    for file in files:
        project = file.parent.parent.name
        try:
            records = _parse(file.read_text())["sessions"]
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning("%s can't be read (%s); its records are not moved", file, exc)
            continue
        for name, record in records.items():
            if "cwd" in record:
                record["work_dir"] = record.pop("cwd")
            sessions[name] = {**record, "project": project}
        file.replace(file.with_name("sessions.json.migrated"))
    data = current or {"sessions": {}}
    data["sessions"] = {**sessions, **data["sessions"]}
    _save(data)
    LOG.info("Moved %d session records into %s", len(sessions), path())
