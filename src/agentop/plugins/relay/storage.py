"""Disposable SQLite index of a complete, validated schema-2 revision."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from . import account, budget, errors, journal, schema, status, store
from .role_instructions import DISCUSSION
from .track import track_reference

FILENAME = 'relay-index.sqlite3'
VERSION = 3
SECTIONS = ('events', 'messages', 'fox_usage', 'usage_v1')


def stamp(info):
    return journal.encode([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def records(data):
    for section, value in data.items():
        if section in SECTIONS and isinstance(value, (dict, list)):
            yield 'root', section, journal.encode([] if isinstance(value, list) else {}), None
            for key, item in (value.items() if isinstance(value, dict) else enumerate(value)):
                if section == 'usage_v1' and key == 'rows':
                    yield section, key, journal.encode({}), None
                    for row_id, row in item.items():
                        yield 'usage_v1.rows', row_id, journal.encode(row), None
                else:
                    event_id = item.get('id') if section == 'events' and isinstance(item, dict) else None
                    yield section, str(key), journal.encode(item), event_id if isinstance(event_id, str) else None
        else:
            yield 'root', section, journal.encode(value), None


def export(db):
    data = {}
    containers = {'root': data}
    for section, key, payload in db.execute('SELECT section, key, payload FROM records ORDER BY seq'):
        container = containers[section]
        value = json.loads(payload)
        if isinstance(container, list):
            container.append(value)
        else:
            container[key] = value
            if section == 'root' and key in SECTIONS:
                containers[key] = value
            elif section == 'usage_v1' and key == 'rows':
                containers['usage_v1.rows'] = value
    return data


def _fill(db, project, data, source_stamp, digest):
    db.executescript("""
        CREATE TABLE records (
            seq INTEGER PRIMARY KEY, section TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, event_id TEXT,
            UNIQUE(section, key)
        );
        CREATE INDEX event_id ON records(event_id) WHERE event_id IS NOT NULL;
        CREATE TABLE projection (source TEXT NOT NULL, digest TEXT NOT NULL, settings TEXT NOT NULL,
                                 current_status TEXT NOT NULL, track TEXT NOT NULL, sessions TEXT NOT NULL);
    """)
    with db:
        db.executemany('INSERT INTO records(section, key, payload, event_id) VALUES (?, ?, ?, ?)', records(data))
        if journal.encode(export(db)) != journal.encode(data):
            raise errors.Conflict('Relay index failed its lossless export check')
        overview = status.with_recovery(account.overview(project, data), data)
        highest_plan = max(data['plans'], key=lambda pid: int(pid[1:]), default=None)
        track = {'plans': {highest_plan: None} if highest_plan else {},
                 'next_direction_track': data.get('next_direction_track')}
        sessions = {role: record.get('session') for role, record in data['roles'].items()}
        db.execute('INSERT INTO projection VALUES (?, ?, ?, ?, ?, ?)',
                   (source_stamp, digest, journal.encode(project.settings), journal.encode(overview), journal.encode(track), journal.encode(sessions)))
        db.execute(f'PRAGMA user_version = {VERSION}')


def rebuild(project):
    with store.locked(project.name):
        authority = project.meta_dir / 'relay.json'
        with authority.open('rb') as file:
            before = stamp(os.fstat(file.fileno()))
            payload = file.read()
            if stamp(os.fstat(file.fileno())) != before or stamp(authority.stat()) != before:
                raise errors.Conflict('Relay state changed while building its index. Retry.')
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise errors.UnsupportedState('Expected an object in authoritative Relay JSON')
        schema.check_schema(data)
        schema.check_optional_fields(data)
        digest = hashlib.sha256(payload).hexdigest()
        index = project.meta_dir / FILENAME
        # Each build uses a private inode. A killed build may leave staging files, never a half-published index.
        fd, name = tempfile.mkstemp(dir=project.meta_dir, prefix='.relay-index-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'rb') as file, closing(sqlite3.connect(name)) as db:
                db.execute('PRAGMA synchronous = FULL')
                _fill(db, project, data, before, digest)
                os.fsync(file.fileno())
            if stamp(authority.stat()) != before:
                raise errors.Conflict('Relay state changed while building its index. Retry.')
            os.replace(name, index)
            folder = os.open(project.meta_dir, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except sqlite3.Error as exc:
            raise OSError(f'Cannot build Relay index: {exc}') from exc
        finally:
            Path(name).unlink(missing_ok=True)
        return {'source_sha256': digest, 'source_bytes': len(payload), 'index_bytes': index.stat().st_size}


def current(project, here):
    authority, index = (project.meta_dir / name for name in ('relay.json', FILENAME))
    try:
        source = stamp(authority.stat())
        if not stat.S_ISREG(index.lstat().st_mode):
            return None
        uri = index.absolute().as_uri() + '?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if db.execute('PRAGMA user_version').fetchone() != (VERSION,):
                return None
            row = db.execute('SELECT current_status, track, sessions FROM projection WHERE source = ? AND settings = ?',
                             (source, journal.encode(project.settings))).fetchone()
        if row is None:
            return None
        status, track_data, sessions = map(json.loads, row)
        if stamp(authority.stat()) != source:
            return None
        status['current_role'] = next((role for role, session in sessions.items()
                                       if here and here[:2] == (session, project.name)), None)
        track = track_reference(project, track_data)
        status['next_direction_track'] = track
        status['discussion']['next_direction'] = f'{track}/{DISCUSSION}'
        status['budgets']['capabilities'] = budget.capabilities()
        return status
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return None
