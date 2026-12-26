"""Relay projects with long histories over real provider folders, and counts of what the service loop does to them."""

import asyncio
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import zstandard

import agentop.plugins.relay as plugin
from agentop import paths
from agentop.core import Projects, Sessions
from agentop.core import records as registry
from agentop.core.tmux import Session
from agentop.plugins.relay import delivery, meter, plans, schema, store
from agentop.plugins.relay import records as relay_records

_counting = None


def _audit(event, args):
    if _counting is not None and event in ('os.scandir', 'os.listdir', 'open', 'sqlite3.connect'):
        _counting(event, args[0])


sys.addaudithook(_audit)


class Stop(Exception):
    pass


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def write(path, *rows, mode='a'):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as stream:
        stream.writelines(json.dumps(row) + '\n' for row in rows)
    return path


def meta(thread, at, parent=None):
    source = {'subagent': {'thread_spawn': {'parent_thread_id': parent}}} if parent else 'cli'
    return {'type': 'session_meta', 'timestamp': stamp(at), 'payload': {'id': thread, 'source': source}}


def used(at, total, step):
    """A Codex usage record: `step` noncached tokens on top, to `total`."""
    def counts(n):
        return {'input_tokens': n, 'cached_input_tokens': 0, 'output_tokens': 0}
    return {'type': 'event_msg', 'timestamp': stamp(at), 'payload': {
        'type': 'token_count', 'info': {'total_token_usage': counts(total), 'last_token_usage': counts(step)}}}


def said(at, request, tokens):
    """A Claude reply that used `tokens` noncached tokens."""
    return {'type': 'assistant', 'timestamp': stamp(at), 'message': {'id': request, 'usage': {
        'input_tokens': tokens, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 0}}}


def compress(path):
    packed = path.with_name(path.name + '.zst')
    packed.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    path.unlink()
    return packed


class World:
    """Provider homes and Relay projects in a temporary folder, with a clock the test moves."""

    def __init__(self, root, patch):
        self.root, self.patch = root, patch
        self.codex, self.claude = root / 'codex', root / 'claude'
        patch.setenv('HOME', str(root))
        patch.setenv('AGENTOP_HOME', str(root / 'state'))
        patch.setenv('AGENTOP_PLUGIN_DIRS', '')
        patch.setenv('AGENTOP_TMUX_SOCKET', f'relay-history-{os.getpid()}')
        patch.setenv('CODEX_HOME', str(self.codex))
        patch.setenv('CLAUDE_CONFIG_DIR', str(self.claude))
        paths.state_dir().mkdir(parents=True)
        (paths.state_dir() / 'plugins.json').write_text(json.dumps({'relay': {'enabled': True}}))
        for folder in ('sessions', 'archived_sessions'):
            (self.codex / folder).mkdir(parents=True)
        (self.claude / 'projects').mkdir(parents=True)
        with self.database() as db:
            db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, title, first_user_message, tokens_used, '
                       'rollout_path, created_at_ms, name, cwd, archived)')
        self.live = {}
        self.stops = []
        real, self.offset = time.time, 0.0
        patch.setattr(time, 'time', lambda: real() + self.offset)
        patch.setattr(Session, 'list_all', lambda: dict.fromkeys(self.live, 0))
        patch.setattr(Sessions, 'list', self._list)
        patch.setattr(Sessions, 'get', self._get)
        patch.setattr(delivery.ops, 'start', self._refuse)
        self.calls = Counter()
        self.restart()

    @staticmethod
    def _refuse(*_args, **_kwargs):
        raise AssertionError('A test tried to start an agent CLI')

    def _list(self, **_):
        self.calls['session scans'] += 1
        return list(self.live.values())

    def _get(self, sid):
        from agentop.core import SessionNotFound

        self.calls['session scans'] += 1
        if sid not in self.live:
            raise SessionNotFound(sid)
        return self.live[sid]

    @contextmanager
    def database(self):
        db = sqlite3.connect(self.codex / 'state_5.sqlite')
        with db:
            yield db
        db.close()

    # ------------------------------------------------------------------ provider files

    def rollout(self, thread, *rows, day='2026/01/01', parent=None, recorded=True, at=None):
        path = self.codex / 'sessions' / day / f'rollout-{day.replace("/", "-")}T00-00-00-{thread}.jsonl'
        write(path, meta(thread, at or time.time() - 60, parent), *rows)
        if recorded:
            self.record(thread, path if recorded is True else recorded)
        return path

    def record(self, thread, path):
        with self.database() as db:
            db.execute('INSERT OR REPLACE INTO threads(id, rollout_path) VALUES (?, ?)', (thread, str(path)))

    def unrelated(self, count):
        """Rollouts of threads no project knows."""
        for n in range(count):
            self.rollout(f'other-{n:06d}', day=f'2025/{n // 28 % 12 + 1:02d}/{n % 28 + 1:02d}', recorded=False)

    def claude_log(self, thread, *rows, folder='-work'):
        return write(self.claude / 'projects' / folder / f'{thread}.jsonl', *rows)

    def subagent(self, thread, child, *rows, folder='-work'):
        return write(self.claude / 'projects' / folder / thread / 'subagents' / f'agent-{child}.jsonl', *rows)

    # ------------------------------------------------------------------ projects

    def project(self, name, *, actions=1, budget=None):
        project = Projects.create(name, owner='relay', fresh=True, settings={
            'paxton': {'tool': 'codex', 'model': None}, 'fox': {'tool': 'claude', 'model': None}})
        plan = plans.normalize({'direction': 'Test', 'milestones': [{'title': 'One', 'actions': [
            {'title': f'Action {n}', 'goal': 'Do', 'acceptance': ['Done']} for n in range(1, actions + 1)]}],
            **({'budget': budget} if budget else {})})
        data = schema.fresh()
        self.start = time.time()
        plan.update(id='P1', approval='yes', created_at=self.start)
        data.update(plans={'P1': plan}, current_plan='P1', run_state='running')
        for role, tool in (('paxton', 'codex'), ('fox', 'claude')):
            sid = f'{name}-{role}'
            data['roles'][role] = {'session': sid, 'generation': sid, 'ready': True, 'oriented': True}
            self.run(name, sid, tool, f'{sid}-thread')
        self.save(name, data)
        return project

    def run(self, project, sid, tool, thread):
        """A live session on a conversation."""
        session = SimpleNamespace(id=sid, project=project, tool=tool, conversation_id=thread, pid=1, started_at=1.0,
                                  display_name=sid, messages=list, input_problem=lambda: 'draft')
        self.live[sid] = session
        self.register({sid: self.saved(project, tool, thread, 'running')})
        return session

    @staticmethod
    def saved(project, tool, thread, status):
        return {'project': project, 'tool': tool, 'managed': True, 'status': status, 'agent_session_id': thread,
                'human_input': 'locked', 'created_at': time.time()}

    def register(self, records):
        with registry._exclusive():
            data = registry._load_for_update()
            data['sessions'].update(records)
            registry._save(data)

    def workers(self, project, tools, *, status='accepted', first=1, action='M1A1', unacknowledged=False):
        """Workers on `tools`, one each, whose sessions have ended unless `status` is open. Returns their threads."""
        data, records, threads = store.load(project), {}, []
        for n, tool in enumerate(tools, first):
            sid, thread, now = f'{project}-W{n}', f'{project}-w{n:04d}', time.time()
            data['workers'][f'W{n}'] = {
                'id': f'W{n}', 'session': sid, 'tool': tool, 'model': None, 'coordinator': 'fox', 'plan': 'P1',
                'action': action, 'opened_at': now, 'status': status, 'launch': 'started', 'brief': 'Do',
                'launch_identity': {'pid': 1, 'started_at': 1.0}, 'result': f'results/W{n}.md', 'artifacts': [],
                'stopped': status != 'open',
                'rounds': [{'round': 1, 'sent_at': now, **({'reported_at': now} if status != 'open' else {})}]}
            if status == 'open':
                self.run(project, sid, tool, thread)
            else:
                records[sid] = self.saved(project, tool, thread, 'ended')
            if unacknowledged:
                mid = relay_records.queue(data, sid, 'Do', worker=f'W{n}', round=1, plan='P1')
                data['messages'][mid].update(state='sent', submission='submitted', session=sid, conversation=thread,
                                             tool=tool, sent_at=now, sending_at=now)
            threads.append(thread)
        self.register(records)
        self.save(project, data)
        return threads

    def end(self, project, worker):
        """End a Worker's session, as an accepted one."""
        data = store.load(project)
        w = data['workers'][worker]
        w.update(status='accepted', stopped=True)
        self.live.pop(w['session'], None)
        self.save(project, data)

    @staticmethod
    def save(project, data):
        with store.locked(project):
            if isinstance(current := store.load(project), dict) and type(data) is dict and type(current) is not dict:
                current.clear()
                current.update(data)
                data = current
            store.save(project, data)

    # ------------------------------------------------------------------ the service loop

    def restart(self):
        """The plugin's own background loop, as the service starts it, with nothing kept from the last one."""
        tasks = []
        log = SimpleNamespace(warning=lambda message, *args: self.warnings.append(message % args))
        self.warnings = []
        with self.patch.context() as patch:
            patch.setattr(plugin.http, 'register_routes', lambda api: None)
            plugin.register(SimpleNamespace(task=tasks.append, log=log))
        self.loop, = tasks

    def sweep(self, times=1, *, later=5):
        """Run the loop's next rounds, `later` seconds apart."""
        for _ in range(times):
            self.offset += later

            async def once(_seconds):
                raise Stop

            with self.patch.context() as patch:
                patch.setattr(asyncio, 'sleep', once)
                try:
                    asyncio.run(self.loop())
                except Stop:
                    pass

    @contextmanager
    def counted(self):
        """Count what happens under the provider folders."""
        global _counting
        counts, homes = Counter(), (str(self.codex), str(self.claude))
        names = {'os.scandir': 'folder listings', 'os.listdir': 'folder listings', 'open': 'file opens',
                 'sqlite3.connect': 'database lookups'}

        def note(event, path):
            path = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ''
            if path.startswith(homes) or (event == 'sqlite3.connect' and str(self.codex) in path):
                counts[names[event]] += 1

        real = os.stat

        def stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(homes):
                counts['stats'] += 1
            return real(path, *args, **kwargs)

        before = self.calls.copy()
        self.patch.setattr(os, 'stat', stat)
        _counting = note
        try:
            yield counts
        finally:
            _counting = None
            self.patch.setattr(os, 'stat', real)
            counts.update(self.calls - before)

    # ------------------------------------------------------------------ results

    @staticmethod
    def ledger(project):
        return meter.state(store.load(project))

    def tokens(self, project):
        """Noncached tokens by thread."""
        totals = Counter()
        for row in self.ledger(project)['rows'].values():
            totals[row['thread']] += row['tokens']['noncached'] or 0
        return dict(totals)

    def status(self, project, thread):
        return next((c['status'] for c in self.ledger(project)['coverage'].values() if c.get('thread') == thread), None)
