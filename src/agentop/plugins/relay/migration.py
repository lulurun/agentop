"""Move a project's state between the storage schemas, and back."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from uuid import uuid4

from agentop import ops

from . import archive, artifacts, errors, journal, schema, store


def _source_archive(folder, generation, payload):
    with (folder / 'original.json').open('xb') as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(payload)
        file.flush()
        os.fsync(file.fileno())
    manifest = archive.envelope({'format': 1, 'scope': 'relay-storage-original',
                                 'generation': generation, 'path': 'relay.json', 'bytes': len(payload),
                                 'sha256': hashlib.sha256(payload).hexdigest()})
    journal.publish(folder / 'manifest.json', manifest)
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


def migrate(project, *, apply=False, rollback=False, here=None):
    path = project.meta_dir / 'relay.json'
    if not (apply or rollback):
        payload = path.read_bytes()
        raw = json.loads(payload)
        data = store.read_state(path, raw)
        return {'dry_run': True, 'schema': raw['schema_version'], 'source_bytes': len(payload),
                'blockers': blockers(path, data)}
    with store.locked(project.name):
        payload = path.read_bytes()
        raw = json.loads(payload)
        data = store.read_state(path, raw, recover=True)
        modern = raw['schema_version'] == journal.SCHEMA
        if modern != rollback:
            return {'schema': raw['schema_version'], 'already': True}
        if found := blockers(path, data):
            raise errors.Conflict('; '.join(found))
        if rollback:
            # The full committed revision includes all post-cutover records.
            journal.publish(path, data)
            return {'schema': schema.STATE_SCHEMA, 'retained_generation': raw['storage_generation']}
        generation = uuid4().hex
        folder = journal._directory(path, generation)
        with artifacts.directory(path.parent, (journal.ROOT, generation), create=True):
            pass
        checksum = _source_archive(folder, generation, payload)
        try:
            journal._create_db(folder / journal.DB, data, generation)
        except sqlite3.Error as exc:
            raise OSError(f'Cannot prepare Relay storage: {exc}') from exc
        journal._sync_dir(folder)
        journal.publish(path, journal.projection(data, generation, 1))
        return {'schema': journal.SCHEMA, 'generation': generation, 'original_manifest_sha256': checksum}
