"""A project's state on disk: its lock, and reading and saving it whole in either storage schema."""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agentop import jsonfile
from agentop.core import Projects
from agentop.measure import MEASURES

from . import errors, journal, reuse, schema, snapshot

LOCK_WAIT_SECONDS = 60
_HELD_LOCK = ContextVar('relay_held_lock', default=None)


def _flock(lock, wait: bool, bounded: bool) -> None:
    if not wait or not bounded:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise errors.Conflict(f'The Relay lock stayed busy for {LOCK_WAIT_SECONDS:g}s. Retry shortly.') from None
            time.sleep(0.01)


@contextmanager
def locked(project: str, *, wait: bool = True, bounded: bool = True):
    """Hold the project's state lock."""
    meta = Projects.meta_dir(project)
    path = meta / "relay.lock"
    if not path.exists():
        # Check before creating a lock file in an unsupported project.
        try:
            read_state(meta / "relay.json")
        except errors.UnsupportedState:
            raise
        except (OSError, ValueError):
            pass
    with path.open("a") as lock:
        _flock(lock, wait, bounded)
        token = _HELD_LOCK.set((project, os.getpid()))
        try:
            yield
        finally:
            _HELD_LOCK.reset(token)


def _held(project: str) -> bool:
    return _HELD_LOCK.get() == (project, os.getpid())


def read_state(path: Path, data=None, *, view=None, recover=False) -> dict:
    if data is None:
        data = json.loads(path.read_text())
    if isinstance(data, dict) and data.get('schema_version') == journal.SCHEMA and 'storage_generation' in data:
        data = journal.read(path, data, view, recover=recover)
    schema.check_schema(data)
    try:
        schema.check_optional_fields(data)
    except (AttributeError, TypeError) as exc:
        raise errors.UnsupportedState(f'Unreadable records in .project/relay.json: {exc!r}') from exc
    return data


@MEASURES.timed('relay_state_load')
def load(project: str, *, view=None) -> dict:
    path = Projects.meta_dir(project) / 'relay.json'
    held, copy = _held(project), None
    try:
        with path.open('rb') as file:
            stamp = stamp_of(os.fstat(file.fileno()))
            if view is None:
                data, copy = reuse.CACHE.read(path, file, lambda raw: read_state(path, raw, recover=held), locked=held)
            else:
                data = read_state(path, json.loads(file.read().decode()), view=view, recover=held)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return schema.fresh()
    if held and view is None and stamp == stamp_at(path):
        if not isinstance(data, snapshot.Loaded):
            data = snapshot.Loaded(data)
        data.stored = stamp, snapshot.copy(data) if copy is None else copy
    return data


def state(project: str) -> dict:
    try:
        return load(project)
    except errors.UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f"Cannot read {project} Relay state: {exc}") from exc


def save(project: str, data: dict) -> None:
    """Replace relay.json unless it already holds `data`."""
    path = Projects.meta_dir(project) / 'relay.json'
    schema.check_schema(data)
    held, stamp = _held(project), stamp_at(path)
    stored = data.stored if held and isinstance(data, snapshot.Loaded) else None
    # With another stamp the copy says nothing: the file was replaced, restored or removed.
    if stored and stored[0] == stamp:
        if snapshot.same(data, stored[1]):
            return
        schema.check_optional_fields(data)
        reuse.CACHE.forget(path)
        if isinstance(data, journal.State):
            journal.commit(path, data)
        else:
            jsonfile.write_json_atomic(path, data)
        stamp = stamp_at(path)
    elif _replace(project, path, data):
        stamp = stamp_at(path)
    if held and isinstance(data, snapshot.Loaded):
        data.stored = stamp, snapshot.update(stored[1] if stored else {}, data)


def _replace(project: str, path: Path, data: dict) -> bool:
    """Save after reading what is stored now. Returns whether it may have been written."""
    schema.check_optional_fields(data)
    try:
        previous = json.loads(path.read_text())
        if not isinstance(previous, dict):
            schema.check_schema(previous)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        previous = None
    if isinstance(previous, dict) and previous.get('schema_version') == journal.SCHEMA and 'storage_generation' in previous:
        if not _held(project):
            raise errors.Conflict('Relay schema-3 writes require the project lock')
        journal.save(path, previous, data)
        return True
    if isinstance(data, journal.State):
        raise errors.Conflict('Relay storage changed during this operation. Reload and retry.')
    if previous is not None:
        schema.check_schema(previous)
        schema.check_optional_fields(previous)
        if snapshot.same(data, previous):
            return False
    jsonfile.write_json_atomic(path, data)
    return True


def stamp_of(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stamp_at(path: Path) -> tuple | None:
    try:
        return stamp_of(path.stat())
    except FileNotFoundError:
        return None


def revision(project: str) -> tuple | None:
    """What names the stored state now: every write replaces the file."""
    try:
        stat = (Projects.meta_dir(project) / 'relay.json').stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
