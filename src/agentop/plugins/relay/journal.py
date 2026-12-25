"""Versioned Relay records with a schema-3 JSON commit pointer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from agentop import jsonfile, ops

from . import archive, artifacts, engine, relay, storage

SCHEMA = 3
ROOT = 'relay-storage'
DB = 'records.sqlite3'
# Longer than any clock tick a filesystem stamps with, and shorter than the pause between two passes.
SETTLE_NS = 1_500_000_000
GENERATION = re.compile(r'[0-9a-f]{32}')
MAPS = frozenset({
    'plans', 'workers', 'questions', 'messages', 'fox_usage', 'usage_v1', 'budget_revisions',
    'worktrees', 'scripts',
})
USAGE = frozenset({'epochs', 'threads', 'streams', 'rows', 'coverage'})
FILTERS = {
    'current': "AND section NOT IN ('events', 'fox_usage') AND (section != 'messages' OR kind = 'instruction')",
    'progress': "AND (section = '' OR section IN ('plans', 'workers') OR section LIKE 'rounds/%')",
    # Of the rounds, only the open Workers', which the pointer is checked against.
    'overview': "AND (section IN ('', 'plans', 'workers', 'questions', 'budget_revisions', 'usage_v1', 'usage/rows', "
                "'usage/epochs', 'usage/coverage') OR section IN (SELECT 'rounds/' || key FROM records "
                "WHERE section = 'workers' AND json_valid(payload) AND json_extract(payload, '$.status') = 'open'))",
}
POINTER_ROOT = ('roles', 'run_state', 'current_plan', 'queued_plan', 'next_direction_track', 'clear_requested')


class State(relay.Loaded):
    """Full schema-2 API data tied to the exact on-disk generation and revision."""

    def __init__(self, data, pointer, baseline, storage=None):
        """`baseline` is None for reused state: the records are then read when it is saved, from the same `storage`."""
        super().__init__(data)
        self.pointer = pointer
        self.baseline = baseline
        self.storage = storage


def _records(data):
    """Each logical record as section, key, position, value and kind."""
    for order, (key, value) in enumerate(data.items()):
        is_map = key in MAPS and isinstance(value, dict)
        is_list = key == 'events' and isinstance(value, list)
        yield '', str(key), order, {} if is_map else [] if is_list else value, None
        if is_map or is_list:
            for position, (item_key, item) in enumerate(value.items() if is_map else enumerate(value)):
                if key == 'workers' and isinstance(item.get('rounds'), list):
                    yield key, str(item_key), position, {**item, 'rounds': []}, None
                    for i, entry in enumerate(item['rounds']):
                        yield 'rounds/' + item_key, str(i), i, entry, None
                elif key == 'usage_v1' and item_key in USAGE and isinstance(item, dict):
                    yield key, str(item_key), position, {}, None
                    for i, (subkey, entry) in enumerate(item.items()):
                        yield 'usage/' + item_key, str(subkey), i, entry, None
                else:
                    kind = item.get('kind') if key in ('events', 'messages') and isinstance(item, dict) else None
                    yield key, str(item_key), position, item, kind if isinstance(kind, str) else None


def flatten(data, stored=None, rows=None):
    """Encode every record, but one still equal to its value in `stored` keeps the payload it has in `rows`."""
    before = {(section, key): value for section, key, _, value, _ in _records(stored)} if stored else {}
    result = {}
    for section, key, order, value, kind in _records(data):
        at = section, key
        old = before.get(at)
        unchanged = (at in before and type(old) is type(value) and old == value
                     and (not isinstance(value, dict) or list(old) == list(value)))
        result[at] = (order, rows[at][1] if unchanged else storage.encode(value), kind)
    return result


def expand(rows):
    data = {}
    for (section, key), (_, payload, _) in rows.items():
        if not section:
            data[key] = json.loads(payload)
        elif section.startswith('rounds/'):
            data['workers'][section.removeprefix('rounds/')]['rounds'].append(json.loads(payload))
        elif section.startswith('usage/'):
            data['usage_v1'][section.removeprefix('usage/')][key] = json.loads(payload)
        elif isinstance(data[section], list):
            data[section].append(json.loads(payload))
        else:
            data[section][key] = json.loads(payload)
    return data


def projection(data, generation, revision):
    plans = {data.get('current_plan'), data.get('queued_plan')}
    result = {key: data[key] for key in POINTER_ROOT if key in data}
    return {**result, 'schema_version': SCHEMA, 'storage_generation': generation, 'storage_revision': revision,
            'plans': {key: data['plans'][key] for key in sorted(plans - {None})},
            'workers': {key: {**worker, 'rounds': worker['rounds'][-1:]}
                        for key, worker in data['workers'].items() if worker['status'] == 'open'},
            'questions': {key: q for key, q in data['questions'].items()
                          if not q.get('answer') and not engine.cancelled(q)},
            'messages': {key: msg for key, msg in data['messages'].items()
                         if msg['state'] not in ('sent', 'dropped') or msg.get('submission') == 'submitted'}}


def _generation(pointer):
    generation, revision = pointer.get('storage_generation'), pointer.get('storage_revision')
    if (not isinstance(generation, str) or not GENERATION.fullmatch(generation)
            or type(revision) is not int or revision < 1 or not isinstance(pointer.get('workers'), dict)):
        raise relay.UnsupportedState('Invalid Relay storage generation or current-state projection')
    return generation, revision


def _directory(path, generation):
    return path.parent / ROOT / generation


def database(path, raw):
    """Where the records are which a schema-3 pointer names, or None for any other state."""
    if isinstance(raw, dict) and raw.get('schema_version') == SCHEMA and 'storage_generation' in raw:
        return _directory(path, _generation(raw)[0]) / DB
    return None


def storage_stamp(path):
    """The database file's identity, or None when an interrupted write may have to be rolled back first."""
    try:
        if path.with_name(path.name + '-journal').exists():
            return None
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def settled(stamp):
    """Whether the next change must get another ctime, which no copy or tool can set."""
    return time.time_ns() - stamp[-1] > SETTLE_NS


def _connect(path, *, readonly=False):
    address = path.absolute().as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    return closing(sqlite3.connect(address, uri=True, timeout=30))


def _visible(db, generation, revision):
    if db.execute('SELECT generation FROM commits WHERE revision = ?', (revision,)).fetchone() != (generation,):
        raise relay.UnsupportedState('Relay storage lacks the committed generation and revision')
    latest, = db.execute('SELECT max(revision) FROM commits').fetchone()
    if latest == revision:
        return 'last IS NULL', ()
    return 'first <= ? AND (last IS NULL OR last > ?)', (revision, revision)


def _rows(db, generation, revision, view=None):
    visible, arguments = _visible(db, generation, revision)
    return {(s, k): (o, value, kind) for s, k, o, value, kind in db.execute(
        f'SELECT section, key, position, payload, kind FROM records WHERE {visible} '
        + FILTERS.get(view, '') +
        " ORDER BY (section != ''), (section LIKE 'rounds/%' OR section LIKE 'usage/%'), section, position",
        arguments)}


def check_pointer(path, pointer):
    """Check that a pointer is committed and agrees with its scalar records, without reading any history."""
    generation, revision = _generation(pointer)
    try:
        with _connect(_directory(path, generation) / DB, readonly=True) as db:
            db.execute('BEGIN')
            visible, arguments = _visible(db, generation, revision)
            keys = ('schema_version', *POINTER_ROOT)
            stored = {key: json.loads(payload) for key, payload in db.execute(
                f"SELECT key, payload FROM records WHERE {visible} AND section = '' "
                f"AND key IN ({','.join('?' * len(keys))})", (*arguments, *keys))}
        relay.check_schema(stored)
        agrees = ({**stored, 'schema_version': SCHEMA} == {key: pointer[key] for key in keys if key in pointer}
                  and not any(q.get('answer') or engine.cancelled(q) for q in pointer['questions'].values()))
    except relay.UnsupportedState:
        raise
    except (sqlite3.Error, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise relay.UnsupportedState(f'Cannot read committed Relay history: {exc}') from exc
    if not agrees:
        raise relay.UnsupportedState('Relay current-state projection does not match the committed history')


def read_progress(path, pointer, folders, wanted):
    """The state for one direction's progress: its Workers with every round, and what checking the pointer needs."""
    generation, revision = _generation(pointer)
    try:
        with _connect(_directory(path, generation) / DB, readonly=True) as db:
            db.execute('BEGIN')
            visible, arguments = _visible(db, generation, revision)

            def select(columns, where, *values, order='position'):
                return db.execute(f'SELECT {columns} FROM records WHERE {visible} AND {where} ORDER BY {order}',
                                  (*arguments, *values))

            data = {key: json.loads(payload) for key, payload in select('key, payload', "section = ''")}
            plans = [key for key, in select('key', "section = 'plans'")]
            found, current, n = directions(plans, data.get('current_plan'), folders, wanted)
            shown = f'P{n}'
            needed = {data.get('current_plan'), data.get('queued_plan'), shown} & set(plans)
            for key in (key for key in plans if key in needed):
                data['plans'][key] = json.loads(*select('payload', "section = 'plans' AND key = ?", key).fetchone())
            # No index covers these fields, so this parses every Worker record, but none of the others' rounds.
            for key, payload in select(
                    'key, payload', "section = 'workers' AND (json_extract(payload, '$.plan') = ? "
                                    "OR json_extract(payload, '$.status') = 'open')", shown):
                data['workers'][key] = json.loads(payload)
            for key, worker in data['workers'].items():
                if not isinstance(worker.get('rounds'), list):
                    continue
                rounds = select('payload', 'section = ?', 'rounds/' + key, order='position DESC')
                worker['rounds'] = [json.loads(payload) for payload, in (
                    rounds if worker['plan'] == shown else rounds.fetchmany(1))][::-1]
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, relay.UnsupportedState):
            raise
        raise relay.UnsupportedState(f'Cannot read committed Relay history: {exc}') from exc
    expected = projection(data, generation, revision)
    if expected != {**pointer, 'messages': expected['messages'], 'questions': expected['questions']}:
        raise relay.UnsupportedState('Relay current-state projection does not match the committed history')
    return data, found, current, n


def directions(plans, current_plan, folders, wanted):
    """Every direction newest first, the current one, and the one to show."""
    if not plans:
        return [], None, None
    found = sorted({*folders, *(int(key[1:]) for key in plans)}, reverse=True)
    current = int(current_plan[1:]) if current_plan in plans else found[0]
    return found, current, wanted if wanted in found else current


def read(path, pointer, view=None, *, recover=False):
    generation, revision = _generation(pointer)
    try:
        with _connect(_directory(path, generation) / DB, readonly=not recover) as db:
            db.execute('BEGIN')
            rows = _rows(db, generation, revision, view)
            data = expand(rows)
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, relay.UnsupportedState):
            raise
        raise relay.UnsupportedState(f'Cannot read committed Relay history: {exc}') from exc
    expected = projection(data, generation, revision)
    omit = {'current': ('messages',), 'overview': ('messages',), 'progress': ('messages', 'questions')}.get(view, ())
    if expected != {**pointer, **{key: expected[key] for key in omit}}:
        raise relay.UnsupportedState('Relay current-state projection does not match the committed history')
    if view:
        return data
    return State(data, (generation, revision), rows)


def _changes(db, generation, revision, previous, rows):
    with db:
        # An interrupted writer can stage one later revision. Only the JSON pointer commits it.
        db.execute('DELETE FROM records WHERE first >= ?', (revision,))
        db.execute('UPDATE records SET last = NULL WHERE last >= ?', (revision,))
        db.execute('DELETE FROM commits WHERE revision >= ?', (revision,))
        touched = [key for key in previous if key not in rows or previous[key] != rows[key]]
        db.executemany('UPDATE records SET last = ? WHERE section = ? AND key = ? AND last IS NULL',
                       ((revision, *key) for key in touched))
        db.executemany('INSERT INTO records(section, key, position, payload, kind, first) VALUES (?, ?, ?, ?, ?, ?)',
                       ((*key, *record, revision) for key, record in rows.items() if previous.get(key) != record))
        db.execute('INSERT INTO commits VALUES (?, ?)', (revision, generation))


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, data):
    jsonfile.write_json_atomic(path, data)
    _sync_dir(path.parent)


def save(path, pointer, data):
    """Commit `data` over the `pointer` now on disk."""
    if not isinstance(data, State) or data.pointer != _generation(pointer):
        raise relay.Conflict('Relay storage changed during this operation. Reload and retry.')
    commit(path, data)


def _reread(path, data):
    """The records of reused state, which is only as good as the database it was decoded from."""
    file = _directory(path, data.pointer[0]) / DB
    try:
        with _connect(file, readonly=True) as db:
            db.execute('BEGIN')
            rows = _rows(db, *data.pointer)
    except sqlite3.Error as exc:
        raise relay.UnsupportedState(f'Cannot read committed Relay history: {exc}') from exc
    if data.storage is None or storage_stamp(file) != data.storage:
        raise relay.Conflict('Relay storage changed during this operation. Reload and retry.')
    return rows


def commit(path, data):
    """Stage the records which changed and publish their revision. The caller knows `data.pointer` is on disk."""
    generation, revision = data.pointer
    if data.baseline is None:
        data.baseline = _reread(path, data)
    rows = flatten(data, data.stored and data.stored[1], data.baseline)
    if rows == data.baseline:
        return
    revision += 1
    result = projection(data, generation, revision)
    try:
        with _connect(_directory(path, generation) / DB) as db:
            db.execute('PRAGMA synchronous = EXTRA')
            _changes(db, generation, revision, data.baseline, rows)
    except sqlite3.Error as exc:
        raise OSError(f'Cannot stage Relay history: {exc}') from exc
    publish(path, result)
    data.pointer, data.baseline = (generation, revision), rows


def _create_db(path, data, generation):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with _connect(path) as db:
        db.executescript("""
            PRAGMA synchronous = EXTRA;
            CREATE TABLE records (
                section TEXT NOT NULL, key TEXT NOT NULL, position INTEGER NOT NULL, payload TEXT NOT NULL,
                kind TEXT, first INTEGER NOT NULL, last INTEGER,
                PRIMARY KEY (section, key, first)
            );
            CREATE INDEX staging ON records(first);
            CREATE INDEX ended ON records(last) WHERE last IS NOT NULL;
            CREATE INDEX active_record ON records(section, key) WHERE last IS NULL;
            CREATE TABLE commits (revision INTEGER PRIMARY KEY, generation TEXT NOT NULL);
        """)
        _changes(db, generation, 1, {}, flatten(data))
        if storage.encode(expand(_rows(db, generation, 1))) != storage.encode(data):
            raise relay.Conflict('Relay migration failed the lossless reverse-export check')


def _source_archive(folder, generation, payload):
    with (folder / 'original.json').open('xb') as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(payload)
        file.flush()
        os.fsync(file.fileno())
    manifest = archive.envelope({'format': 1, 'scope': 'relay-storage-original',
                                 'generation': generation, 'path': 'relay.json', 'bytes': len(payload),
                                 'sha256': hashlib.sha256(payload).hexdigest()})
    publish(folder / 'manifest.json', manifest)
    return manifest['sha256']


def blockers(path, data):
    found = []
    if data.get('clear_requested'):
        found.append('Relay deferred clear is outstanding')
    ids = {role.get('session') for role in data['roles'].values()} - {None}
    for job in ops._after_turn_job('relay-probe').parent.glob('*.json'):
        if job.stem in ids:
            found.append(f'Deferred helper job {job.stem} is still registered')
            continue
        try:
            recorded = json.loads(job.read_text())
            guard = (recorded.get('guard_args') or {}).get('file') or recorded.get('guard_file')
            if isinstance(guard, str) and Path(guard).resolve() == path.resolve():
                found.append(f'Deferred helper job {job.stem} is still registered')
        except (OSError, ValueError, AttributeError, RuntimeError):
            continue
    for worker in data['workers'].values():
        stop = worker.get('operator_stop', {})
        if (stop.get('target') and stop.get('outcome') is None) or 'stopping' in (
                stop.get('outcome'), worker.get('budget_stop', {}).get('outcome')):
            found.append(f'Worker {worker["id"]} stop is still outstanding')
    for item in data.get('scripts', {}).values():
        if item['state'] == 'running':
            found.append(f'Script {item["id"]} is still running')
    for item in data.get('worktrees', {}).values():
        worker = data['workers'].get(item['worker'])
        if item['state'] in ('reserved', 'ready') and (not worker or worker['status'] != 'open'):
            found.append(f'Closed Worker worktree {item["id"]} still needs reconciliation')
    return found


def require_no_missing_pointer(path):
    if _directory(path, '').exists():
        raise relay.UnsupportedState('Relay has a storage generation but relay.json is missing. Recover its commit pointer.')


def migrate(project, *, apply=False, rollback=False, here=None):
    path = project.meta_dir / 'relay.json'
    if not (apply or rollback):
        payload = path.read_bytes()
        raw = json.loads(payload)
        data = relay._read_state(path, raw)
        return {'dry_run': True, 'schema': raw['schema_version'], 'source_bytes': len(payload),
                'blockers': blockers(path, data)}
    with relay.locked(project.name):
        payload = path.read_bytes()
        raw = json.loads(payload)
        data = relay._read_state(path, raw, recover=True)
        modern = raw['schema_version'] == SCHEMA
        if modern != rollback:
            return {'schema': raw['schema_version'], 'already': True}
        if found := blockers(path, data):
            raise relay.Conflict('; '.join(found))
        if rollback:
            # The full committed revision includes all post-cutover records.
            publish(path, data)
            return {'schema': relay.STATE_SCHEMA, 'retained_generation': raw['storage_generation']}
        generation = uuid4().hex
        folder = _directory(path, generation)
        with artifacts.directory(path.parent, (ROOT, generation), create=True):
            pass
        checksum = _source_archive(folder, generation, payload)
        try:
            _create_db(folder / DB, data, generation)
        except sqlite3.Error as exc:
            raise OSError(f'Cannot prepare Relay storage: {exc}') from exc
        _sync_dir(folder)
        publish(path, projection(data, generation, 1))
        return {'schema': SCHEMA, 'generation': generation, 'original_manifest_sha256': checksum}
