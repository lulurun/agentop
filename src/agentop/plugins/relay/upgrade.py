"""In-place Relay upgrades and a reversible archive of retired legacy records."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from importlib import metadata
from pathlib import Path

from agentop import ops

from . import archive, artifacts, engine, relay, role_instructions

SCOPE = 'legacy-records'
ROOT = (*archive.ROOT, 'legacy')
SUPPORTED = (relay.STATE_SCHEMA, 3)
LEGACY = {
    '.project/tasks.json': 'Task list of the retired Projects coordinator; no reader since 2e40acf',
    '.project/events.jsonl': 'Event log of the retired Projects coordinator; no reader since 2e40acf',
    '.project/pursuit.lock': 'Lock of the retired Projects pursuit loop; no locker since 2e40acf',
    '.project/sessions.json.migrated': 'Per-project session records already folded into the global session registry',
    'track/tasks.jsonl': 'Task mirror of the retired Projects coordinator; no reader since 2e40acf',
}
REQUIRED = {
    'project.json', 'layout.json', 'closed.json', 'relay.json', 'relay.lock', role_instructions.MANIFEST,
    'sessions.json', 'relay-index.sqlite3', 'relay-storage', 'relay-archive', 'scripts', 'relay',
}
ENTRY = {'path', 'purpose', 'sha256', 'size', 'mtime_ns', 'ctime_ns', 'mode', 'device', 'inode', 'uid', 'gid'}


def _holders(path: Path) -> list[int]:
    """Processes holding a lock on or an open descriptor for `path`."""
    pids = set()
    try:
        inode = str(path.stat().st_ino)
        for line in Path('/proc/locks').read_text().splitlines():
            fields = line.split()
            if len(fields) > 5 and fields[5].rsplit(':', 1)[-1] == inode:
                pids.add(int(fields[4]))
    except (OSError, ValueError):
        pass
    target = str(path)
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            for fd in os.listdir(f'/proc/{pid}/fd'):
                if os.readlink(f'/proc/{pid}/fd/{fd}') == target:
                    pids.add(int(pid))
                    break
        except OSError:
            continue
    return sorted(pids)


def inventory(project, data) -> dict:
    """A checksummed manifest of legacy files safe to archive, and every file left in place with why."""
    entries, kept = [], []
    try:
        names = sorted(os.listdir(project.dir / '.project'))
    except FileNotFoundError:
        names = []
    for name in names:
        path = f'.project/{name}'
        if path not in LEGACY:
            kept.append({'path': path, 'reason': 'required' if name in REQUIRED else 'unknown'})
    refs = list(archive.references(data))
    for path, purpose in LEGACY.items():
        source = Path(path)
        try:
            os.lstat(project.dir / source)
        except FileNotFoundError:
            continue
        reason = None
        if holders := _holders(project.dir / source):
            reason = f'held by live process {", ".join(map(str, holders))}'
        elif archive.referenced(project, path, refs):
            reason = 'referenced by Relay records'
        else:
            try:
                with artifacts.directory(project.dir, source.parent.parts) as folder:
                    found = archive.fingerprint(folder, source.name)
            except (OSError, ValueError, relay.Conflict) as exc:
                reason = f'symlink, hard link or unreadable: {exc}'
            else:
                entries.append({'path': path, 'purpose': purpose, **found})
                continue
        kept.append({'path': path, 'purpose': purpose, 'reason': reason})
    body = {'format': archive.FORMAT, 'scope': SCOPE, 'project': archive.project_id(project), 'entries': entries}
    return {**archive.envelope(body), 'kept': kept}


def _validate(project, document, archive_id):
    body = document.get('manifest') if isinstance(document, dict) else None
    if (not isinstance(body, dict) or document.get('sha256') != archive.envelope(body)['sha256']
            or document['sha256'] != archive_id or body.get('format') != archive.FORMAT
            or body.get('scope') != SCOPE or body.get('project') != archive.project_id(project)
            or not isinstance(body.get('entries'), list)):
        raise relay.Conflict('Legacy archive manifest has the wrong checksum, format, scope or project')
    seen = set()
    for entry in body['entries']:
        if (not isinstance(entry, dict) or set(entry) != ENTRY or entry['path'] not in LEGACY or entry['path'] in seen
                or not archive.DIGEST.fullmatch(str(entry['sha256']))
                or any(type(entry[k]) is not int for k in ENTRY - {'path', 'purpose', 'sha256'})):
            raise relay.Conflict('Invalid legacy archive manifest entry')
        seen.add(entry['path'])
    return body['entries']


def _intent(folder, value=None):
    if value is None:
        try:
            with artifacts.regular(folder, 'intent') as (file, _):
                return file.read().decode()
        except FileNotFoundError:
            return None
    fd = os.open('intent.tmp', os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=folder)
    with os.fdopen(fd, 'wb') as file:
        file.write(value.encode())
        file.flush()
        os.fsync(file.fileno())
    os.replace('intent.tmp', 'intent', src_dir_fd=folder, dst_dir_fd=folder)
    os.fsync(folder)


def _placement(project, archive_fd, index, entry):
    """'archived', 'original' or raise on a collision, a missing file or changed bytes."""
    path = Path(entry['path'])
    with artifacts.directory(project.dir, path.parent.parts) as folder:
        stored = archive._match(archive_fd, f'{index}.file', entry)
        try:
            os.lstat(path.name, dir_fd=folder)
            present = True
        except FileNotFoundError:
            present = False
        if stored and present:
            raise relay.Conflict(f'Destination collision: {path} exists and is also archived; both were left alone')
        if stored:
            return 'archived'
        if present and archive._match(folder, path.name, entry):
            return 'original'
        raise relay.Conflict(f'Missing legacy file: {path} is neither archived nor in place')


def _move(project, archive_fd, index, entry, *, restore):
    path = Path(entry['path'])
    with artifacts.directory(project.dir, path.parent.parts) as folder:
        if os.fstat(archive_fd).st_dev != os.fstat(folder).st_dev:
            raise relay.Conflict(f'Cannot archive across filesystems: {path}')
        archive._transfer(folder, path, archive_fd, f'{index}.file', entry, restore=restore)


def _last(data, archive_id):
    kinds = [e['kind'] for e in data['events']
             if e.get('archive') == archive_id and e['kind'] in ('archive.created', 'archive.restored')]
    return kinds[-1] if kinds else None


def _record(data, archive_id, entries, kind, **fields):
    if _last(data, archive_id) != kind:
        engine.event(data, kind, archive=archive_id, scope=SCOPE,
                     paths=[e['path'] for e in entries], bytes=sum(e['size'] for e in entries), **fields)
        return True
    return False


def _archives(project):
    folder = project.dir.joinpath(*ROOT)
    try:
        return sorted(n for n in os.listdir(folder) if archive.DIGEST.fullmatch(n))
    except FileNotFoundError:
        return []


def _resume(project, data):
    """Finish interrupted archives and record any outcome whose event a crash lost."""
    resumed = []
    for archive_id in _archives(project):
        with artifacts.directory(project.dir, (*ROOT, archive_id)) as folder:
            try:
                entries = _validate(project, archive._read_manifest(folder), archive_id)
            except FileNotFoundError:
                continue
            intent = _intent(folder)
            if intent not in ('archive', 'restore'):
                continue
            places = [_placement(project, folder, i, e) for i, e in enumerate(entries)]
            if intent == 'restore' and 'archived' in places:
                raise relay.Conflict(f'Restore of {archive_id} was interrupted; rerun archive-legacy --restore {archive_id}')
            moved = False
            if intent == 'archive':
                for index, entry in enumerate(entries):
                    if places[index] == 'original':
                        _move(project, folder, index, entry, restore=False)
                        moved = True
            kind = 'archive.created' if intent == 'archive' else 'archive.restored'
            if _record(data, archive_id, entries, kind, recovered=True) or moved:
                resumed.append(archive_id)
    return resumed


def archive_legacy(project, *, apply=False):
    """Dry-run by default; with apply, move the listed files into a checksummed archive."""
    data = engine.load(project.name)
    found = inventory(project, data)
    if not apply:
        return {**found, 'apply': False}
    with relay.locked(project.name):
        data = engine.load(project.name)
        resumed = _resume(project, data)
        found = inventory(project, data)
        entries, archive_id = found['manifest']['entries'], found['sha256']
        if entries:
            with artifacts.directory(project.dir, (*ROOT, archive_id), create=True) as folder:
                try:
                    prior = archive._read_manifest(folder)
                except FileNotFoundError:
                    prior = None
                if prior is not None and prior != archive.envelope(found['manifest']):
                    raise relay.Conflict('Archive folder has a different manifest')
                if prior is None:
                    archive._save_manifest(folder, found)
                _intent(folder, 'archive')
                for index, entry in enumerate(entries):
                    _move(project, folder, index, entry, restore=False)
            _record(data, archive_id, entries, 'archive.created')
        engine.save(project.name, data)
    return {'archive': archive_id if entries else None, 'archived': len(entries), 'resumed': resumed,
            'kept': found['kept'], 'apply': True}


def restore_legacy(project, archive_id):
    """Move archived files back; refuse collisions and changed bytes, and converge on retry."""
    if not archive.DIGEST.fullmatch(archive_id or ''):
        raise relay.Conflict('Restore needs the archive SHA-256 printed by archive-legacy --apply')
    if not project.dir.joinpath(*ROOT, archive_id).is_dir():
        raise relay.Conflict(f'No legacy archive {archive_id}')
    with relay.locked(project.name):
        data = engine.load(project.name)
        with artifacts.directory(project.dir, (*ROOT, archive_id)) as folder:
            entries = _validate(project, archive._read_manifest(folder), archive_id)
            places = [_placement(project, folder, i, e) for i, e in enumerate(entries)]
            _intent(folder, 'restore')
            moved = 0
            for index, entry in enumerate(entries):
                if places[index] == 'archived':
                    _move(project, folder, index, entry, restore=True)
                    moved += 1
        recorded = _record(data, archive_id, entries, 'archive.restored')
        engine.save(project.name, data)
    return {'archive': archive_id, 'restored': moved, 'already_restored': not moved and not recorded}


# --- In-place upgrade ---

def _version():
    try:
        return metadata.version('agentop')
    except metadata.PackageNotFoundError:
        return '0.0.0'


def shipped_instructions():
    return hashlib.sha256(json.dumps(role_instructions.bundle(), sort_keys=True).encode()).hexdigest()


def installed_instructions(project):
    try:
        return json.loads((project.meta_dir / role_instructions.MANIFEST).read_text()).get('template_sha256')
    except (FileNotFoundError, ValueError, AttributeError):
        return None


def check_compatible(project):
    """Refuse newer schemas, keep the pre-schema-2 retirement message, and return the supported schema."""
    path = project.meta_dir / 'relay.json'
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return relay.STATE_SCHEMA
    except ValueError as exc:
        raise relay.UnsupportedState(f'Cannot read .project/relay.json ({exc}); it was left unchanged') from None
    found = raw.get('schema_version') if isinstance(raw, dict) else None
    if type(found) is int and found > max(SUPPORTED):
        raise relay.UnsupportedState(
            f'Relay state schema {found} was written by a newer agentop (this one supports '
            f'{min(SUPPORTED)}–{max(SUPPORTED)}). Upgrade agentop; nothing was changed.')
    if found not in SUPPORTED:
        relay.check_schema(raw)
    return found


def _live(data, role):
    session = data['roles'].get(role, {}).get('session')
    live = relay.Session.list_all()
    return session, bool(session and live is not None and session in live)


def plan(project, data):
    target, installed = shipped_instructions(), installed_instructions(project)
    record = data.get('upgrade') or {}
    # The service refreshes files at startup without telling live roles; the record says what they were asked to read.
    current = installed == target and record.get('to') == target
    roles = {}
    for role in relay.ROLE_NAMES:
        session, live = _live(data, role)
        pending = record.get('roles', {}).get(role, {}).get('state') in ('requested', 'restarting')
        if current and not pending:
            action = 'current'
        elif live:
            action = 'picks up at its next request or reset (restart only with --restart-roles)'
        else:
            action = 'reads the new instructions when it next starts'
        roles[role] = {'session': session, 'live': live, 'action': action}
    schema = check_compatible(project)
    return {
        'agentop_version': _version(),
        'state_schema': schema,
        'storage': ('schema-3 journal' if schema == 3 else
                    'schema-2 JSON (supported; the schema-3 cutover stays explicit: relay migrate-storage)'),
        'instructions': {'installed': installed, 'shipped': target, 'announced': record.get('to'), 'current': current},
        'interrupted': record.get('state') == 'running',
        'roles': roles,
        'legacy': [e['path'] for e in inventory(project, data)['manifest']['entries']],
    }


def mark_refreshed(data, role, via):
    """Record that a role started a new session or ran a command after an upgrade asked it to reread."""
    record = data.get('upgrade')
    entry = record and record.get('roles', {}).get(role)
    if not entry or entry.get('state') not in ('requested', 'restarting'):
        return
    session = data['roles'].get(role, {}).get('session')
    entry.update(state='completed', via=via, session=session, at=time.time())
    engine.event(data, 'role.upgrade-completed', role=role, session=session, via=via, upgrade=record['id'])


def _restart(project, data, role, entry):
    session, live = _live(data, role)
    entry.update(state='restarting', session=session)
    engine.save(project.name, data)
    if live:
        ops.stop_session(session, project=project.name)
    relay.ensure_role(project, data, role)


def upgrade(project, *, apply=False, restart=False):
    """Refresh shipped instructions and ask live roles to reread them, keeping every record and session."""
    check_compatible(project)
    if not apply:
        return {**plan(project, engine.load(project.name)), 'apply': False}
    with relay.locked(project.name):
        return apply_locked(project, engine.load(project.name), restart=restart)


def apply_locked(project, data, *, restart=False):
    """The upgrade itself, under the project lock; every step is safe to repeat after a crash."""
    before = plan(project, data)
    record = data.get('upgrade')
    recovered = bool(record and record.get('state') == 'running')
    pending = [r for r, e in (record or {}).get('roles', {}).items() if e.get('state') in ('requested', 'restarting')]
    if before['instructions']['current'] and not recovered and not (restart and pending):
        return {**before, 'apply': True, 'changed': False}
    if recovered:
        record['to'] = before['instructions']['shipped']
        engine.event(data, 'role.upgrade-recovered', upgrade=record['id'], roles=sorted(record['roles']))
    elif not before['instructions']['current']:
        record = data['upgrade'] = {
            'id': uuid.uuid4().hex, 'state': 'running', 'agentop_version': before['agentop_version'],
            'from': before['instructions']['installed'], 'to': before['instructions']['shipped'],
            'started': time.time(), 'roles': {}}
        engine.save(project.name, data)
    role_instructions.write(project)
    for role in relay.ROLE_NAMES:
        entry = record['roles'].get(role)
        if entry is None:
            if record['state'] != 'running':
                continue
            session, live = _live(data, role)
            entry = record['roles'][role] = {'state': 'requested', 'session': session}
            if not live:
                mark_refreshed(data, role, 'not running')
                continue
            engine.event(data, 'role.upgrade-requested', role=role, session=session, upgrade=record['id'],
                         to=record['to'])
        if entry['state'] == 'restarting' or restart and entry['state'] == 'requested':
            _restart(project, data, role, entry)
    record.setdefault('completed', time.time())
    record['state'] = 'completed'
    engine.save(project.name, data)
    return {**plan(project, data), 'apply': True, 'changed': True, 'recovered': recovered, 'upgrade': record['id']}


def check_caller(project, data, here):
    """Workers and other projects' sessions may not upgrade or archive a project."""
    if here and (here[1] != project.name or not any(
            data['roles'].get(r, {}).get('session') == here[0] for r in relay.ROLE_NAMES)):
        raise relay.Conflict("Run this from a terminal, or from this project's Paxton or Fox session")
