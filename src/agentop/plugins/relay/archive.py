"""Recoverably collect explicitly disposable Worker scratch files."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
from pathlib import Path

from . import artifacts, budget, controlled, relay

ROOT = ('.project', 'relay-archive')
FORMAT = 1
CLOSED = ('accepted', 'failed', 'replaced')
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*')
DIGEST = re.compile(r'[0-9a-f]{64}')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def envelope(body):
    return {'manifest': body, 'sha256': hashlib.sha256(encoded(body)).hexdigest()}


def project_id(project):
    info = project.dir.stat()
    return {'name': project.name, 'device': info.st_dev, 'inode': info.st_ino}


def scratch_dirs(data):
    return {(artifacts.worker_dir(w.get('plan'), w['id']) / 'scratch').as_posix(): w
            for w in data['workers'].values() if w.get('artifact_layout') == 1}


def active(data, worker):
    if worker['status'] not in CLOSED:
        return True
    if not worker.get('controlled'):
        sessions = relay.Session.list_all()
        return sessions is None or worker.get('session') in sessions
    return any(r.get('worker') == worker['id']
               and (r['state'] not in ('rejected', 'settled', 'ambiguous')
                    or r.get('termination_unknown')
                    or (r.get('identity') and controlled.group_alive(r['identity'])))
               for r in budget.rounds(data).values())


def references(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


def referenced(project, path, refs):
    for ref in refs:
        if path in ref:
            return True
        if ref.startswith(('results/', '/', './', 'file://')) and '\0' not in ref:
            try:
                target = (project.dir / ref.removeprefix('file://')).resolve()
                candidate = project.dir / path
                if target == candidate or (target.is_relative_to(project.dir / 'results') and target in candidate.parents):
                    return True
            except (OSError, RuntimeError):
                continue
    return False


def fields(info):
    return {'size': info.st_size, 'mtime_ns': info.st_mtime_ns, 'mode': info.st_mode,
            'device': info.st_dev, 'inode': info.st_ino, 'uid': info.st_uid, 'gid': info.st_gid}


def fingerprint(folder, name, *, durable=False):
    with artifacts.regular(folder, name) as (file, before):
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
        if durable:
            os.fsync(file.fileno())
        after = os.fstat(file.fileno())
        if fields(before) != fields(after) or before.st_ctime_ns != after.st_ctime_ns:
            raise relay.Conflict(f'{name} changed while it was being read')
    return {**fields(after), 'ctime_ns': after.st_ctime_ns, 'sha256': digest}


def dry_run(project, data):
    entries, kept = [], []
    refs = list(references(data))
    for parent, worker in scratch_dirs(data).items():
        try:
            with artifacts.directory(project.dir, Path(parent).parts) as folder:
                is_active = active(data, worker)
                for name in sorted(os.listdir(folder)):
                    path = f'{parent}/{name}'
                    reason = 'active Worker' if is_active else 'unknown' if not NAME.fullmatch(name) else None
                    if not reason and referenced(project, path, refs):
                        reason = 'referenced'
                    if not reason:
                        try:
                            found = fingerprint(folder, name)
                        except (ValueError, OSError, relay.Conflict):
                            reason = 'unsafe or changed'
                        else:
                            entries.append({'path': path, **found})
                            continue
                    kept.append({'path': path, 'reason': reason})
        except FileNotFoundError:
            continue
        except OSError:
            kept.append({'path': parent, 'reason': 'unsafe directory'})
    return {**envelope({'format': FORMAT, 'scope': 'worker-scratch', 'project': project_id(project),
                       'entries': entries}), 'kept': kept}


def validate(project, document):
    if not isinstance(document, dict) or not isinstance(document.get('manifest'), dict):
        raise relay.Conflict('Invalid archive manifest')
    body = document['manifest']
    if (document.get('sha256') != envelope(body)['sha256'] or body.get('format') != FORMAT
            or body.get('scope') != 'worker-scratch' or body.get('project') != project_id(project)
            or not isinstance(body.get('entries'), list)):
        raise relay.Conflict('Manifest has the wrong checksum, format, scope or project')
    paths = set()
    for entry in body['entries']:
        if not isinstance(entry, dict):
            raise relay.Conflict('Invalid manifest entry')
        path, digest = entry.get('path'), entry.get('sha256')
        if (not isinstance(path, str) or path != Path(path).as_posix() or path in paths
                or not re.fullmatch(r'results/(?:P[1-9][0-9]*|unplanned)/W[1-9][0-9]*/scratch/[a-zA-Z0-9][a-zA-Z0-9._-]*', path)
                or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
                or set(entry) != {'path', 'sha256', 'size', 'mtime_ns', 'ctime_ns', 'mode', 'device', 'inode', 'uid', 'gid'}
                or any(type(entry[key]) is not int for key in set(entry) - {'path', 'sha256'})):
            raise relay.Conflict('Invalid manifest entry')
        paths.add(path)
    return body['entries']


def _read_manifest(folder):
    with artifacts.regular(folder, 'manifest.json') as (file, _):
        return json.load(file)


def _save_manifest(folder, document):
    # An interrupted save leaves only a private temporary file, before any moves.
    name = 'manifest.tmp'
    try:
        os.unlink(name, dir_fd=folder)
    except FileNotFoundError:
        pass
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=folder)
    with os.fdopen(fd, 'wb') as file:
        file.write(encoded(envelope(document['manifest'])))
        file.flush()
        os.fsync(file.fileno())
    move(folder, name, folder, 'manifest.json')
    os.fsync(folder)


def move(source, name, target, destination):
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        raise relay.Conflict('Relay archive requires renameat2 with RENAME_NOREPLACE')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(source, os.fsencode(name), target, os.fsencode(destination), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _match(folder, name, entry, *, strict=False, durable=False):
    try:
        found = fingerprint(folder, name, durable=durable)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise relay.Conflict(f'Unsafe artifact {entry["path"]}: {exc}') from None
    if any(value != entry[key] for key, value in found.items() if strict or key != 'ctime_ns'):
        raise relay.Conflict(f'Artifact changed since manifest: {entry["path"]}')
    return found


def _check(folder, path, archive, stored, entry, *, restore):
    # If both names exist, never overwrite either, even if the bytes match.
    archived = _match(archive, stored, entry)
    original = _match(folder, path.name, entry, strict=not restore, durable=not restore)
    if bool(archived) == bool(original):
        raise relay.Conflict(f'Missing artifact or destination collision: {path}')
    if archived and entry['device'] != os.fstat(folder).st_dev:
        raise relay.Conflict(f'Artifact directory has moved to another filesystem: {path}')
    return bool(archived)


def _transfer(folder, path, archive, stored, entry, *, restore):
    if _check(folder, path, archive, stored, entry, restore=restore) != restore:
        return
    source, name, target, destination = ((archive, stored, folder, path.name) if restore
                                         else (folder, path.name, archive, stored))
    move(source, name, target, destination)
    try:
        if not _match(target, destination, entry, durable=True):
            raise relay.Conflict(f'Artifact moved while being archived: {path}')
    except (OSError, ValueError):
        move(target, destination, source, name)
        raise
    finally:
        os.fsync(target)
        os.fsync(source)


def collect(project, data, document, *, restore_id=None):
    if restore_id is not None and not DIGEST.fullmatch(restore_id):
        raise relay.Conflict('Restore needs the archive SHA-256 printed by dry-run/apply')
    restore = restore_id is not None
    entries = None if restore else validate(project, document)
    archive_id = restore_id if restore else document['sha256']
    if entries == []:
        return {'archive': None, 'archived': 0}
    with artifacts.directory(project.dir, (*ROOT, archive_id), create=not restore) as archive:
        if restore:
            document = _read_manifest(archive)
            entries = validate(project, document)
            if archive_id != document['sha256']:
                raise relay.Conflict('Archive ID does not match the saved manifest')
        else:
            try:
                prior = _read_manifest(archive)
            except FileNotFoundError:
                prior = None
            if prior is not None and prior != envelope(document['manifest']):
                raise relay.Conflict('Archive folder has a different manifest')
        dirs, refs = scratch_dirs(data), list(references(data))
        for index, entry in enumerate(entries):
            path = Path(entry['path'])
            worker = dirs.get(path.parent.as_posix())
            if not worker or active(data, worker) or (not restore and referenced(project, entry['path'], refs)):
                raise relay.Conflict(f'Unknown, active or referenced artifact: {path}')
            with artifacts.directory(project.dir, path.parent.parts) as folder:
                if os.fstat(archive).st_dev != os.fstat(folder).st_dev:
                    raise relay.Conflict(f'Cannot archive across filesystems: {path}')
                _check(folder, path, archive, f'{index}.file', entry, restore=restore)
        if not restore and prior is None:
            _save_manifest(archive, document)
        for index, entry in enumerate(entries):
            path = Path(entry['path'])
            with artifacts.directory(project.dir, path.parent.parts) as folder:
                _transfer(folder, path, archive, f'{index}.file', entry, restore=restore)
    return {'archive': archive_id, 'restored' if restore else 'archived': len(entries)}
