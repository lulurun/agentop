"""Collect managed Relay provider files while preserving old conversation bindings."""

import re
import time

from agentop import harnesses
from agentop.harnesses.transcript_index import SETTLE_NS

from . import discovery, meter

THREAD = re.compile(r'[A-Za-z0-9_-]{1,128}')
# How long after a session was last seen its transcript still counts as being written.
RECENT_SECONDS = 120


def account_scope(tool, root):
    return meter.identity(tool, str(root.resolve()) if root is not None else 'unknown-local-profile')


def refresh_bindings(project, data, sweep):
    sessions = sweep.sessions
    pid = data.get('current_plan')
    activated = next((e['at'] for e in reversed(data['events']) if e['kind'] == 'plan.start' and e.get('plan') == pid),
                     data['plans'].get(pid, {}).get('created_at', 0))
    for name, role in data['roles'].items():
        sid = role.get('session')
        record = sessions.get(sid, {})
        if sid and record.get('project') == project.name:
            when = max(record.get('created_at', 0), activated)
            meter.anchor(data, sid, record['tool'], name, pid, at=when, thread=role.get('resume_from'))
    for w in data['workers'].values():
        meter.anchor(data, w['session'], w['tool'], 'worker' if w['coordinator'] == 'fox' else 'consult',
                     w['plan'], at=w['opened_at'], action=w.get('action'), attempt=w['id'])
    for e in meter.state(data)['epochs'].values():
        sid, tool = e['session'], e['tool']
        record = sessions.get(sid, {})
        if record.get('project') != project.name or record.get('tool') != tool:
            continue
        thread = record.get('agent_session_id')
        if sweep.live is not None and sid in sweep.live and not e.get('ended_at'):
            session = sweep.session(sid)
            if session and session.project == project.name and session.tool == tool:
                thread = sweep.conversation(sid) or thread
        if isinstance(thread, str) and THREAD.fullmatch(thread) and thread not in e['threads']:
            e['threads'].append(thread)


def bindings(data):
    return [(sid, len(e['plans']), len(e['threads']), len(e.get('thread_scopes', ())), e.get('ended_at'))
            for sid, e in meter.state(data)['epochs'].items()]


def writing_sessions(data, sweep, progress):
    """Sessions whose transcripts can still be written, with those seen a moment ago."""
    now = time.time()
    epochs = meter.state(data)['epochs']
    found = {role.get('session') for role in data['roles'].values()}
    found |= {w['session'] for w in data['workers'].values() if w['status'] == 'open' or not w.get('stopped')}
    found |= epochs.keys() & (sweep.live or {}).keys()
    for sid in found:
        progress.last_live[sid] = now
    progress.last_live = {sid: at for sid, at in progress.last_live.items() if now - at < RECENT_SECONDS}
    return found | progress.last_live.keys()


def collect(project, data, sweep, revision=None):
    """Bring the usage ledger up to date with the sources this sweep checks.

    `revision` names the stored state `data` was loaded from: attribution isn't worked out again for an unchanged one.
    """
    # budget needs relay, which imports this module.
    from . import budget

    if not data['roles'] and not data['workers']:
        return
    sweep.fresh()
    progress = sweep.discovery.progress(project.name)
    before = bindings(data)
    refresh_bindings(project, data, sweep)
    deciding = budget.deciding_sessions(data)
    current = writing_sessions(data, sweep, progress) | deciding
    coverage = meter.state(data)['coverage']
    profiles, units = {}, {}
    for e in meter.state(data)['epochs'].values():
        tool, sid = e['tool'], e['session']
        problem = 'unsupported_tool' if tool not in ('codex', 'claude') else None if e['threads'] else 'missing_conversation'
        if not problem:
            if tool not in profiles:
                root = harnesses.get_agent(tool).transcripts_root()
                profiles[tool] = root, account_scope(tool, root)
            scope = profiles[tool][1]
            scopes = e.setdefault('thread_scopes', {})
            for thread in e['threads']:
                if scopes.setdefault(thread, scope) == scope:
                    units[tool, thread] = units.get((tool, thread), False) or sweep.complete or sid in current
                else:
                    problem = 'local_profile_changed'
        if problem:
            coverage[sid] = {'status': problem, 'role': e['role'], 'session': sid}
        else:
            coverage.pop(sid, None)
    collection = Collection(data, sweep, progress, profiles)
    collection.run(units, every_header=sweep.complete or bool(deciding))
    changed = collection.changed or bindings(data) != before
    if changed or revision is None or progress.settled != revision:
        meter.reconcile(data)
    progress.settled = None if changed else revision


class Collection:
    """One project's reading of its sources. A unit is a bound (tool, thread) with the threads spawned under it."""

    def __init__(self, data, sweep, progress, profiles):
        self.data = data
        self.sweep = sweep
        self.progress = progress
        self.profiles = profiles
        self.ledger = meter.state(data)
        self.headers = None
        self.done = set()
        self.changed = False
        self.bytes = None

    def run(self, units, *, every_header):
        progress, files = self.progress, self.sweep.discovery.files
        root = self.profiles.get('codex', (None,))[0]
        if root is not None:
            self.headers = self.sweep.discovery.headers(root)
            self.headers.refresh(every_header)
        now = sorted(unit for unit, current in units.items() if current)
        history = sorted(unit for unit, current in units.items() if not current)
        self._find_due(history)
        due, turns = list(progress.due), progress.after(history, 'cursor')
        allowance = self.sweep.sources
        chosen = {*now, *due[:allowance], *turns[:allowance]}
        self.located = {tool: files.find(tool, [thread for t, thread in chosen if t == tool]) for tool in self.profiles}
        for unit in now:
            self._unit(unit)
        self.bytes = self.sweep.bytes
        checked = 0
        for unit in due[:allowance]:
            # Half stays for the rotation, however much moved.
            if checked >= allowance // 2:
                break
            checked += self._unit(unit)
        for unit in turns[:allowance]:
            if checked >= allowance:
                break
            checked += self._unit(unit)
            progress.cursor = unit
        for kept, wanted in ((progress.signatures, units), (progress.read, self.ledger['threads'])):
            for gone in kept.keys() - wanted.keys() if len(kept) > len(wanted) else ():
                del kept[gone]

    def _find_due(self, history):
        """Queue the historical units whose files appeared, moved or gained descendants since their last check."""
        progress = self.progress
        versions = {tool: self._version(tool) for tool in self.profiles}
        moved = {tool for tool, version in versions.items() if progress.versions.get(tool) != version}
        for unit in history:
            if unit in progress.signatures and unit[0] not in moved:
                continue
            signature = self._signature(unit)
            if unit in progress.signatures:
                if signature != progress.signatures[unit]:
                    progress.due.setdefault(unit)
            elif signature and self._unmetered(unit, signature):
                progress.due.setdefault(unit)
            progress.signatures[unit] = signature
        progress.versions = versions
        if progress.due:
            known = set(history)
            progress.due = {unit: None for unit in progress.due if unit in known}

    def _version(self, tool):
        index = self.sweep.discovery.files.index(tool)
        return (index.version() if index else None, self.headers.version if tool == 'codex' and self.headers else None)

    def _signature(self, unit):
        tool, thread = unit
        index = self.sweep.discovery.files.index(tool)
        found = index.candidates(thread) if index else ()
        spawned = tuple((t, str(path)) for t, path, _ in self.headers.descendants([thread])) if (
            tool == 'codex' and self.headers) else ()
        return (found, spawned) if found or spawned else ()

    def _unmetered(self, unit, signature):
        tool, thread = unit
        scope = self.profiles[tool][1]
        coverage = self.ledger['coverage']
        threads = [thread] if signature[0] else []
        return any(coverage.get(meter.identity(tool, scope, t), {}).get('status') != 'observed'
                   for t in (*threads, *(t for t, _ in signature[1])))

    def _unit(self, unit):
        """Read a unit's sources, parents first as attribution needs. Returns how many there were."""
        tool, thread = unit
        self.progress.due.pop(unit, None)
        if unit in self.done:
            return 0
        sources = 0
        for source, path, meta in self._sources(tool, thread):
            if (tool, source) in self.done:
                continue
            sources += 1
            if not self._source(tool, source, path, meta):
                self.progress.due[unit] = None
                break
            self.done.add((tool, source))
        return max(sources, 1)

    def _sources(self, tool, thread):
        agent = harnesses.get_agent(tool)
        paths = self.located[tool].get(thread, [])
        main = [p for p in paths if not agent.side_conversation(p)]
        if tool == 'claude':
            # Claude keeps long tool outputs beside the log, in the same folder as its subagents' logs.
            main = [p for p in main if p.name == f'{thread}.jsonl']
        yield thread, main[0] if len(main) == 1 else None, {}
        if tool == 'claude':
            children = {f'{thread}/{p.stem}': p for p in paths
                        if agent.side_conversation(p) and p.name.startswith('agent-') and p.suffix == '.jsonl'}
            for child, path in children.items():
                yield child, path, {'parent': thread, 'born': None}
        elif self.headers:
            yield from self.headers.descendants([thread])

    def _source(self, tool, thread, path, meta):
        """Meter one source. False when this pass's share of reading ended before the file did."""
        scope = self.profiles[tool][1]
        key = meter.identity(tool, scope, thread)
        existing = self.ledger['threads'].setdefault(key, {})
        for field, value in meta.items():
            if value is not None:
                existing.setdefault(field, value)
        finished = True
        if path is None:
            status = 'missing_or_ambiguous_transcript'
        else:
            status, finished = self._read(tool, scope, thread, key, path, existing)
        self.ledger['coverage'][key] = {'status': status, 'tool': tool, 'thread': thread,
                                        'parent': existing.get('parent'), 'account_scope': scope}
        return finished

    def _read(self, tool, scope, thread, key, path, existing):
        stamp = file_stamp(path)
        if stamp is None:
            return 'unreadable_transcript', True
        before = position(self.ledger, key)
        # The position tells a ledger that was rolled back, or restored, from the one this file was read into.
        if (known := self.progress.read.get(key)) and known[:2] == (stamp, before):
            return known[2], True
        if self.bytes is not None and self.bytes <= 0:
            return 'partial_transcript', False
        if tool == 'codex' and not existing.get('initialized'):
            parsed = self.headers.get(path) if self.headers else discovery.read_header(path)[0]
            if parsed and parsed[0] == thread:
                existing.update({k: v for k, v in parsed[1].items() if v is not None}, initialized=True)
                self.changed = True
        status = meter.read_file(self.data, tool, scope, thread, path, limit=self.bytes)
        after = position(self.ledger, key)
        self.changed |= after != before
        finished = True
        if self.bytes is not None:
            offset = after[0] or 0
            compressed = after[3] is not None and after[3] != before[3]
            self.bytes -= stamp[2] if compressed else offset - (before[0] or 0)
            finished = not (status == 'partial_transcript' and self.bytes <= 0)
        if finished and settled(stamp) and status != 'unreadable_transcript':
            self.progress.read[key] = stamp, after, status
        else:
            self.progress.read.pop(key, None)
        return status, finished


def file_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def settled(stamp):
    """Whether a file changed long enough ago for its next change to get another timestamp."""
    return time.time() * 1e9 - max(stamp[3:]) > SETTLE_NS


def position(ledger, key):
    cursor = ledger['streams'].get(key, {})
    compressed = cursor.get('compressed')
    return cursor.get('offset'), cursor.get('ordinal'), cursor.get('tail'), tuple(compressed) if compressed else None


def bind_message(data, message):
    e = data.get('usage_v1', {}).get('epochs', {}).get(message['session'])
    thread = message.get('conversation')
    if e and thread:
        if thread not in e['threads']:
            e['threads'].append(thread)
        root = harnesses.get_agent(e['tool']).transcripts_root()
        e.setdefault('thread_scopes', {}).setdefault(thread, account_scope(e['tool'], root))


def replace_role(data, old_session, at=None):
    e = data.get('usage_v1', {}).get('epochs', {}).get(old_session)
    if e:
        e.setdefault('ended_at', time.time() if at is None else at)
