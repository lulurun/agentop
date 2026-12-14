"""Collect managed Relay provider files while preserving old conversation bindings."""

import json
import re
import time
from functools import lru_cache
from pathlib import Path

from zstandard import ZstdError

from agentop import harnesses
from agentop.core import OpsError, Sessions
from agentop.harnesses import session_files

from . import meter

THREAD = re.compile(r'[A-Za-z0-9_-]{1,128}')


def account_scope(tool, root):
    return meter.identity(tool, str(root.resolve()) if root is not None else 'unknown-local-profile')


def refresh_bindings(project, data, sessions, live):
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
        if not w.get('controlled'):
            meter.anchor(data, w['session'], w['tool'], 'worker' if w['coordinator'] == 'fox' else 'consult',
                         w['plan'], at=w['opened_at'], action=w.get('action'), attempt=w['id'])
    for e in meter.state(data)['epochs'].values():
        sid, tool = e['session'], e['tool']
        record = sessions.get(sid, {})
        if record.get('project') != project.name or record.get('tool') != tool:
            continue
        thread = record.get('agent_session_id')
        if live is not None and sid in live and not e.get('ended_at'):
            try:
                session = Sessions.get(sid)
                if session.project == project.name and session.tool == tool:
                    thread = session.conversation_id or thread
            except (OpsError, OSError):
                pass
        if isinstance(thread, str) and THREAD.fullmatch(thread) and thread not in e['threads']:
            e['threads'].append(thread)


def header(path):
    try:
        if session_files.transcript_compressed(path):
            first = next(session_files.transcript_records(path), {})
        else:
            with path.open('rb') as f:
                first = json.loads(f.readline(1024 * 1024))
        return meter.codex_meta(first) if isinstance(first, dict) else None
    except (OSError, ValueError, ZstdError):
        return None


@lru_cache(maxsize=4096)
def cached_header(path, _device, _inode, _prefix_size):
    return header(path)


def codex_children(root, known):
    if root is None:
        return {}
    paths = {}
    for directory in ('sessions', 'archived_sessions'):
        for path in (root / directory).rglob('rollout-*.jsonl*'):
            if not path.name.endswith(('.jsonl', '.jsonl.zst')) or not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            parsed = cached_header(path, stat.st_dev, stat.st_ino, min(stat.st_size, 4096))
            if parsed and isinstance(parsed[0], str) and parsed[1].get('parent'):
                thread, meta = parsed
                paths.setdefault(thread, []).append((path, meta))
    found = {}
    pending = paths.copy()
    while True:
        next_children = {t: records for t, records in pending.items()
                         if any(record.get('parent') in known for _, record in records)}
        if not next_children:
            return found
        for thread, records in next_children.items():
            del pending[thread]
            if len(records) == 1:
                path, meta = records[0]
                found[thread] = (path, meta)
                known.add(thread)
            else:
                found[thread] = (None, records[0][1])


def collect(project, data, sessions, live):
    if not data['roles'] and not data['workers']:
        return
    refresh_bindings(project, data, sessions, live)
    ledger = meter.state(data)
    primary = {}
    for e in ledger['epochs'].values():
        tool, sid = e['tool'], e['session']
        if e.get('controlled') and not e['threads']:
            continue
        supported = tool in ('codex', 'claude')
        if not supported or not e['threads']:
            ledger['coverage'][sid] = {'status': 'unsupported_tool' if not supported else 'missing_conversation',
                                       'role': e['role'], 'session': sid}
            continue
        ledger['coverage'].pop(sid, None)
        profile = e.get('profile')
        scope = account_scope(tool, Path(profile) if profile else harnesses.get_agent(tool).transcripts_root())
        bindings = e.setdefault('thread_scopes', {})
        for thread in e['threads']:
            if bindings.setdefault(thread, scope) == scope:
                primary.setdefault((tool, profile), set()).add(thread)
            else:
                ledger['coverage'][sid] = {'status': 'local_profile_changed', 'role': e['role'], 'session': sid}
    for (tool, profile), roots in primary.items():
        collect_provider(data, tool, roots, Path(profile) if profile else None)
    meter.reconcile(data)


def private_files(agent, thread, root):
    """Files in a Worker's own provider folder, never following one of its links out of it."""
    base = root.resolve()
    return [p for p in agent.transcript_files(thread, root)[1] if p.is_file() and p.resolve().is_relative_to(base)]


def collect_provider(data, tool, roots, private=None):
    ledger = meter.state(data)
    agent = harnesses.get_agent(tool)
    root = private or agent.transcripts_root()
    scope = account_scope(tool, root)
    sources = {}
    for thread in sorted(roots):
        paths = (private_files(agent, thread, private) if private
                 else session_files.transcript_files(tool, thread)[1])
        main = [p for p in paths if not agent.side_conversation(p)]
        sources[thread] = (main[0] if len(main) == 1 else None, {})
        if tool == 'claude':
            for p in paths:
                if agent.side_conversation(p) and p.name.startswith('agent-') and p.suffix == '.jsonl':
                    child = f'{thread}/{p.stem}'
                    sources[child] = (p, {'parent': thread, 'born': None})
    if tool == 'codex':
        found = codex_children(root, set(roots))
        if private:
            found = {k: v for k, v in found.items() if v[0] is None or v[0].resolve().is_relative_to(root.resolve())}
        sources.update(found)
    for thread, (path, meta) in sources.items():
        key = meter.identity(tool, scope, thread)
        existing = ledger['threads'].setdefault(key, {})
        for field, value in meta.items():
            if value is not None:
                existing.setdefault(field, value)
        if tool == 'codex' and path is not None and not existing.get('initialized'):
            parsed = header(path)
            if parsed and parsed[0] == thread:
                existing.update({k: v for k, v in parsed[1].items() if v is not None}, initialized=True)
        status = meter.read_file(data, tool, scope, thread, path) if path else 'missing_or_ambiguous_transcript'
        ledger['coverage'][key] = {'status': status, 'tool': tool, 'thread': thread,
                                   'parent': existing.get('parent'), 'account_scope': scope}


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
