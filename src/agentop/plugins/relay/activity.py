"""A project's activity: Relay's own events, newest first, in pages, each with its reason and the records it names.

Reads only, one page at a time: nothing is written, kept or watched (docs/0_13_01_relay.md 11.2).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from agentop.core import Projects

from . import activity_words as say
from . import errors, journal, overview, records, results, schema
from .names import ROLE_NAMES
from .wording import clock

SCHEMA = 1
LIMIT, MOST = 50, 200
# One answer looks through at most this many events; what it did not reach, the next one goes on with.
SCAN, CHUNK = 5000, 250
SHOW = ('main', 'decisions', 'trouble', 'all')
CURSOR = re.compile(r'(\d{1,12})-([0-9a-f]{12})')
# A step written this much before the one it follows says so: the clock was set back between them.
CLOCK_BACK = 1.0
UNREADABLE = (AttributeError, IndexError, KeyError, TypeError, ValueError)
GONE = 'its record is gone'

SECTIONS = {'worker': 'workers', 'question': 'questions', 'plan': 'plans', 'script': 'scripts', 'worktree': 'worktrees',
            'effect': 'messages'}
NAMES = ('plan', 'action', 'worker', 'question', 'attempt')
# Stands for an event of a kind not wanted, which was not decoded.
LEFT_OUT = object()


# ---------------------------------------------------------------------- the stored events and records


class Whole:
    """Schema 2 keeps everything in one file, so every read has decoded all of it."""

    def __init__(self, data):
        self.data = data
        self.events = data.get('events')
        if not isinstance(self.events, list):
            raise errors.UnsupportedState('Invalid events in Relay state')
        self.count = len(self.events)

    def root(self, key):
        return self.data.get(key)

    def rows(self, low, high, wanted):
        """(position, kind, event) from `high` down to `low`, both within the list; LEFT_OUT for a kind not wanted."""
        for at in range(high - 1, low - 1, -1):
            event = self.events[at]
            kind = event.get('kind') if isinstance(event, dict) else None
            kind = kind if isinstance(kind, str) else None
            yield at, kind, event if wanted(kind) else LEFT_OUT

    def many(self, section, keys):
        found = self.data.get('usage_v1', {}).get('epochs', {}) if section == 'usage/epochs' else self.data.get(section, {})
        return {k: found[k] for k in keys if k in found}

    def names(self, section, keys):
        return {k: {n: v.get(n) for n in NAMES} for k, v in self.many(section, keys).items() if isinstance(v, dict)}

    def every(self, section):
        return self.data.get(section, {})

    def rounds(self, worker, numbers):
        """The rounds of a Worker by number; -1 is its last."""
        kept = (self.data['workers'].get(worker) or {}).get('rounds') or []
        return {n: kept[n - 1 if n > 0 else n] for n in numbers if 0 < n <= len(kept) or n == -1 and kept}


class Rows:
    """Schema 3 has a row per record, so only what a page names is decoded. One transaction reads one revision."""

    def __init__(self, db, pointer):
        self.db = db
        self.visible, self.arguments = journal._visible(db, *journal._generation(pointer))
        # The keys are the positions, 0 to the last, with no gap: an event is never changed or removed.
        self.count, = next(self._select('count(*)', "section = 'events'"))
        if any(self._select('1', "section = 'events' AND key = ?", str(self.count))) or (
                self.count and not any(self._select('1', "section = 'events' AND key = ?", str(self.count - 1)))):
            raise errors.UnsupportedState('Relay storage lacks some of the committed events')

    def _select(self, columns, where, *values):
        return self.db.execute(f'SELECT {columns} FROM records WHERE {self.visible} AND {where}', (*self.arguments, *values))

    def root(self, key):
        return next((json.loads(p) for p, in self._select('payload', "section = '' AND key = ?", key)), None)

    def rows(self, low, high, wanted):
        found = {}
        keys = json.dumps([str(at) for at in range(low, high)])
        left_out = json.dumps([k for k in say.KINDS if not wanted(k)])
        for key, kind, payload in self.db.execute(
                'SELECT key, kind, CASE WHEN kind IS NULL OR kind NOT IN (SELECT value FROM json_each(?)) THEN payload END '
                f"FROM records WHERE {self.visible} AND section = 'events' AND key IN (SELECT value FROM json_each(?))",
                (left_out, *self.arguments, keys)):
            found[int(key)] = kind, payload
        if len(found) != high - low:
            raise errors.UnsupportedState('Relay storage lacks some of the committed events')
        for at in range(high - 1, low - 1, -1):
            kind, payload = found[at]
            yield at, kind, json.loads(payload) if payload is not None and wanted(kind) else LEFT_OUT

    def many(self, section, keys):
        return {k: json.loads(p) for k, p in self._select(
            'key, payload', 'section = ? AND key IN (SELECT value FROM json_each(?))', section, json.dumps(list(keys)))}

    def names(self, section, keys):
        columns = ', '.join(f"json_extract(payload, '$.{n}')" for n in NAMES)
        return {k: dict(zip(NAMES, rest)) for k, *rest in self._select(
            f'key, {columns}', 'section = ? AND key IN (SELECT value FROM json_each(?))', section, json.dumps(list(keys)))}

    def every(self, section):
        return {k: json.loads(p) for k, p in self._select('key, payload', 'section = ?', section)}

    def rounds(self, worker, numbers):
        section, found = f'rounds/{worker}', {}
        if -1 in numbers:
            last = next(self._select('payload', 'section = ? ORDER BY position DESC LIMIT 1', section), None)
            found = {-1: json.loads(last[0])} if last else {}
        kept = self.many(section, [str(n - 1) for n in numbers if n > 0])
        return found | {int(k) + 1: v for k, v in kept.items()}


def opened(project, use):
    """`use` on the project's stored state as one revision. Takes no lock: a published revision never changes."""
    path = project.meta_dir / 'relay.json'
    try:
        pointer = json.loads(path.read_text())
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return use(Whole(schema.fresh()))
    except ValueError as exc:
        raise errors.UnsupportedState(f'Cannot read .project/relay.json: {exc}') from exc
    if not (isinstance(pointer, dict) and pointer.get('schema_version') == journal.SCHEMA and 'storage_generation' in pointer):
        schema.check_schema(pointer)
        return use(Whole(pointer))
    generation, _ = journal._generation(pointer)
    try:
        with journal._connect(journal._directory(path, generation) / journal.DB, readonly=True) as db:
            db.execute('BEGIN')
            return use(Rows(db, pointer))
    except sqlite3.Error as exc:
        raise errors.UnsupportedState(f'Cannot read committed Relay history: {exc}') from exc


# ---------------------------------------------------------------------- what each event is about


class Records:
    """The records a page names, read together and once."""

    def __init__(self, source):
        self.source = source
        self.kept: dict[tuple, dict] = {}
        self.named: dict[str, dict] = {section: {} for section in SECTIONS.values()}
        self.of_round: dict[tuple, dict] = {}
        self.owners = {e.get('session'): role for role, e in (source.root('roles') or {}).items() if isinstance(e, dict)}
        self.asked = set()
        self.by_action: dict[str, list] | None = None

    def load(self, kind, ids):
        section = SECTIONS[kind]
        new = {i for i in ids if i and (kind, i) not in self.asked}
        self.asked |= {(kind, i) for i in new}
        if new:
            self.kept.update({(kind, i): v for i, v in self.source.many(section, new).items()})

    def get(self, kind, key):
        if key is None or kind not in SECTIONS:
            return None
        self.load(kind, [key])
        return self.kept.get((kind, key))

    def round(self, worker, number):
        if not worker or not number:
            return None
        if (worker, number) not in self.of_round:
            self.of_round[worker, number] = self.source.rounds(worker, [number]).get(number)
        return self.of_round[worker, number]

    def actor(self, session):
        """The role or Worker whose session this is, or was; the session's own name when nothing says."""
        if not isinstance(session, str) or not session:
            return None
        if session not in self.owners:
            epoch = self.source.many('usage/epochs', [session]).get(session)
            epoch = epoch if isinstance(epoch, dict) else {}
            self.owners[session] = epoch.get('attempt') or epoch.get('role')
        owner = self.owners[session]
        if owner in ROLE_NAMES:
            return ROLE_NAMES[owner]
        return say.identity('worker', owner) or f'the session {say.clean(session, say.NAME)}'

    def subjects(self, events):
        """For each event the plan, action, Worker and question it is about, from itself and the records it names."""
        wanted = {section: set() for section in SECTIONS.values()}
        found = []
        for e in events:
            e = e if isinstance(e, dict) else {}
            own = {k: say.identity(k, e.get(k)) for k in ('plan', 'action', 'worker', 'question', 'script', 'worktree', 'effect')}
            own['worker'] = own['worker'] or say.identity('worker', e.get('subject')) or say.identity('worker', e.get('attempt'))
            found.append(own)
        # A script and a message name their Worker, and a worktree the one which has it: so these are asked first.
        for kinds in (('script', 'effect', 'worktree'), ('worker',), ('question',)):
            for own in found:
                if own['plan'] and own['action'] and (own['worker'] or own['question']):
                    continue
                for kind in kinds:
                    if own[kind]:
                        wanted[SECTIONS[kind]].add(own[kind])
            for kind in kinds:
                section = SECTIONS[kind]
                if new := wanted[section] - self.named[section].keys():
                    self.named[section].update({k: {} for k in new} | self.source.names(section, new))
            for own in found:
                for kind in kinds:
                    self._fill(own, self.named[SECTIONS[kind]].get(own[kind]) or {})
        return found

    @staticmethod
    def _fill(own, named):
        for kind in ('worker', 'question'):
            own[kind] = own[kind] or say.identity(kind, named.get(kind)) or (
                say.identity('worker', named.get('attempt')) if kind == 'worker' else None)
        plan, action = say.identity('plan', named.get('plan')), say.identity('action', named.get('action'))
        # An action's ID says nothing without the plan it is in, so a record of another one adds neither.
        if own['plan'] in (None, plan) and own['action'] in (None, action):
            own['plan'], own['action'] = plan, action

    def plans_with(self, action):
        """Every plan which has this action, for an event that names no plan."""
        if self.by_action is None:
            self.by_action = {}
            for pid, plan in self.source.every('plans').items():
                for aid in records.actions(plan):
                    self.by_action.setdefault(aid, []).append(pid)
        return self.by_action.get(action, [])


# ---------------------------------------------------------------------- filters and pages


@dataclass(frozen=True)
class Wanted:
    show: str = 'main'
    plan: str | None = None
    action: str | None = None
    worker: str | None = None
    question: str | None = None

    def kind(self, kind) -> bool:
        """Whether an event of this kind can be wanted. One without words here is shown unless a choice needs to know it."""
        if self.show == 'all':
            return True
        if self.show == 'main':
            return kind not in say.ROUTINE_KINDS
        return kind in (say.DECISION_KINDS if self.show == 'decisions' else say.TROUBLE_KINDS)

    def about(self, event, own, records) -> bool:
        if self.worker and self.worker not in (own['worker'], own['worktree'], *(event.get(k) for k in (
                'replacement', 'replaces', 'replaced_by'))):
            return False
        if self.question and self.question not in (own['question'], event.get('supersedes'), event.get('replaced_by'),
                                                   event.get('authorization')):
            return False
        if self.action and own['action'] != self.action:
            return False
        if self.action and own['plan'] is None:
            return self.plan in records.plans_with(self.action)
        return not self.action or own['plan'] == self.plan

    @property
    def narrow(self) -> bool:
        return bool(self.action or self.worker or self.question)


def tag(event) -> str:
    """Names one event whatever the storage: the same record gives the same tag in both schemas."""
    own = event.get('id') if isinstance(event, dict) else None
    return hashlib.sha256((own if isinstance(own, str) and own else journal.encode(event)).encode()).hexdigest()[:12]


def _place(source, cursor):
    """The position a cursor names, if the same event is still there."""
    at = int(cursor.partition('-')[0])
    if at >= source.count or tag(_event(source, at)) != cursor.partition('-')[2]:
        raise errors.Conflict('That place in the activity is not there any more: the records of the project were restored or '
                             'replaced since. Start again from the newest')
    return at


def _event(source, at):
    return next(source.rows(at, at + 1, lambda _: True))[2]


def _look(source, records, wanted, high, limit):
    """Up to `limit` + 1 wanted events before `high`, how far down was looked, and what was left out as routine."""
    found, floor, skipped, step = [], max(0, high - SCAN), 0, CHUNK
    while high > floor and len(found) <= limit:
        low = max(floor, high - step)
        rows = list(source.rows(low, high, wanted.kind))
        subjects = iter(records.subjects([e for *_, e in rows if e is not LEFT_OUT])) if wanted.narrow else None
        for at, kind, event in rows:
            if event is LEFT_OUT:
                # Those after the last step shown count for the next page.
                skipped += wanted.show == 'main' and not wanted.narrow and len(found) < limit
            elif (not wanted.narrow or wanted.about(event if isinstance(event, dict) else {}, next(subjects), records)) and (
                    wanted.show != 'trouble' or _trouble(event, records)):
                found.append((at, event))
            if len(found) > limit:
                break
        high = low
    return found, high, skipped


def _trouble(event, records):
    kind = say.KINDS.get(event['kind'])
    if not kind.trouble:
        return True
    try:
        return kind.trouble(say.Step(event, {}, records))
    except UNREADABLE:
        return True


def read(project, *, show='main', action=None, worker=None, question=None, before=None, limit=LIMIT) -> dict:
    """One page, newest first. `before` is the `older` of the page before it, or the `id` of any item."""
    if show not in SHOW:
        raise ValueError(f'Choose what to show from {", ".join(SHOW)}')
    if type(limit) is not int or not 1 <= limit <= MOST:
        raise ValueError(f'A page has 1 to {MOST} steps')
    if before and not CURSOR.fullmatch(before):
        raise ValueError('That is no place in an activity list: give back the `older` of an earlier answer, or an `id` in it')
    plan, _, aid = (action or '').rpartition('/')
    for kind, value in (('action', aid), ('plan', plan), ('worker', worker), ('question', question)):
        if value and say.identity(kind, value) is None:
            raise ValueError(f'{say.clean(value, say.NAME)} is no {kind} ID. Actions are given as M1A1, or P1/M1A1 for a certain plan')

    def use(source):
        records = Records(source)
        current = source.root('current_plan')
        if aid and not (plan or current):
            raise errors.Conflict('There is no current plan: name the plan too, as in P1/M1A1')
        wanted = Wanted(show, (plan or current) if aid else None, aid or None, worker or None, question or None)
        high = _place(source, before) if before else source.count
        found, reached, skipped = _look(source, records, wanted, high, limit)
        more = found[limit:]
        page = Page(project, source, records)
        items = page.items(found[:limit], more)
        older, looked = items[-1]['id'] if more else None, None
        if not more and reached > 0:
            # Everything from `reached` on was looked through, so the next answer goes on below that event.
            last = _event(source, reached)
            older, looked = f'{reached}-{tag(last)}', _time(last)
        about = [f'action/{wanted.plan}/{wanted.action}'] if aid else []
        about += [f'worker/{worker}'] if worker else []
        about += [f'question/{question}'] if question else []
        return {'schema': SCHEMA, 'project': project.name, 'now': time.time(), 'total': source.count, 'show': show,
                'about': about, 'items': items, 'older': older,
                # Set when the page ends because it had looked far enough, not because it is full.
                'looked_back_to': looked, 'routine_left_out': skipped,
                'records': page.named(about)}

    try:
        return opened(project, use)
    except errors.Conflict:
        raise
    except UNREADABLE as exc:
        raise errors.UnsupportedState(f'Unreadable records in .project/relay.json: {exc!r}') from exc


def _time(event):
    at = event.get('at') if isinstance(event, dict) else None
    return at if type(at) in (int, float) and 0 < at < 1e11 else None


# ---------------------------------------------------------------------- one page


class Page:
    def __init__(self, project, source, records):
        self.project, self.source, self.records = project, source, records
        self.base = Projects.folder(project.name).resolve()
        self.refs: dict[str, None] = {}

    def items(self, found, more):
        subjects = self.records.subjects([e for _, e in found])
        self._gather([e for _, e in found if isinstance(e, dict)], subjects)
        items = [self._item(at, e, own) for (at, e), own in zip(found, subjects)]
        following = [i['at'] for i in items[1:]] + [_time(e) for _, e in more[:1]]
        for item, earlier in zip(items, following):
            item['clock_back'] = bool(item['at'] and earlier and item['at'] < earlier - CLOCK_BACK)
        return items

    def _gather(self, events, subjects):
        """Read what the page names in one go per kind of record."""
        ids = {kind: {own[kind] for own in subjects if own[kind]} for kind in SECTIONS if kind != 'effect'}
        for e in events:
            ids['worker'] |= {w for k in ('replacement', 'replaces', 'replaced_by') if (w := say.identity('worker', e.get(k)))}
            ids['question'] |= {q for k in ('supersedes', 'authorization', 'replaced_by') if (q := say.identity('question', e.get(k)))}
        for kind, wanted in ids.items():
            self.records.load(kind, wanted)

    def _item(self, at, event, own):
        base = {'id': f'{at}-{tag(event)}', 'at': _time(event), 'clock_back': False}
        try:
            step = say.Step(event, own, self.records)
            told = say.tell(step)
            return {**base, **told, 'story': self._story(event, own), 'links': self._links(step, own)}
        except UNREADABLE:
            return {**base, 'kind': say.clean(event.get('kind'), say.NAME) or None if isinstance(event, dict) else None,
                    'known': False, 'text': 'A step whose record cannot be read', 'by': None, 'decision': False, 'trouble': False,
                    'routine': False, 'about': None, 'why': None, 'why_missing': None, 'result': None, 'story': None, 'links': []}

    def _link(self, kind, key):
        self.refs[f'{kind}/{key}'] = None
        return f'{kind}/{key}'

    def _action(self, own):
        """The action's key, when its plan is known: recorded, or the only one which has it."""
        plan = own['plan']
        if own['action'] and not plan and len(plans := self.records.plans_with(own['action'])) == 1:
            plan, = plans
        return f'{plan}/{own["action"]}' if plan and own['action'] else None

    def _story(self, event, own):
        """What the steps of one matter share, so that they read together."""
        if key := self._action(own):
            return self._link('action', key)
        if own['question']:
            return self._link('question', own['question'])
        return self._link('worker', own['worker']) if own['worker'] else None

    def _links(self, step, own):
        e, found = step.event, []
        if key := self._action(own):
            found.append(self._link('action', key))
        elif own['action']:
            found.append(self._link('action', f'?/{own["action"]}'))
        elif own['plan']:
            found.append(self._link('plan', own['plan']))
        workers = [own['worker'], *(say.identity('worker', e.get(k)) for k in ('replacement', 'replaces', 'replaced_by'))]
        questions = [own['question'], *(say.identity('question', e.get(k)) for k in ('supersedes', 'authorization', 'replaced_by'))]
        found += [self._link('worker', w) for w in dict.fromkeys(workers) if w]
        found += [self._link('question', q) for q in dict.fromkeys(questions) if q]
        if own['script']:
            found.append(self._link('script', own['script']))
        if e.get('kind') in ('worker.report', 'worker.late-report'):
            path = e.get('artifact') if e['kind'] == 'worker.late-report' else step.round().get('artifact')
            if isinstance(path, str) and path:
                found.append(self._link('report', path if _plain_path(path) else '?'))
        if commit := say.identity('commit', e.get('commit') or e.get('base')):
            found.append(self._link('commit', commit))
        return found

    # ------------------------------------------------------------------ the records it links to

    def named(self, about):
        for key in about:
            self.refs[key] = None
        found = {}
        for ref in self.refs:
            kind, _, key = ref.partition('/')
            try:
                found[ref] = getattr(self, f'_{kind}_record')(key)
            except UNREADABLE:
                found[ref] = {'label': key.rpartition('/')[2], 'state': 'its record cannot be read', 'gone': True}
        return found

    def _missing(self, label):
        return {'label': label, 'state': GONE, 'gone': True}

    def _action_record(self, key):
        pid, _, aid = key.partition('/')
        if pid == '?':
            return {'label': aid, 'state': 'which plan it was in is not recorded', 'gone': True}
        action = records.actions(self.records.get('plan', pid)).get(aid)
        if action is None:
            return {**self._missing(aid), 'plan': pid}
        return {'label': aid, 'plan': pid, 'title': say.clean(action.get('title'), 160),
                'state': {'done': 'done', 'skipped': 'skipped', 'working': 'being worked on', 'pending': 'not done yet'}.get(
                    action.get('status')) or say.words(action.get('status'))}

    def _plan_record(self, pid):
        if self.records.get('plan', pid) is None:
            return self._missing(pid)
        state = ('the current plan' if pid == self.source.root('current_plan') else
                 'the next plan' if pid == self.source.root('queued_plan') else 'an earlier plan')
        return {'label': pid, 'state': state, **self._file(f'track/{pid[1:]}/PLAN.md')}

    def _worker_record(self, wid):
        w = self.records.get('worker', wid)
        if w is None:
            return self._missing(wid)
        status, expert = w['status'], w.get('coordinator') == 'paxton'
        if status == 'open':
            state = _OPEN[overview.worker_state({**w, 'rounds': [self.records.round(wid, -1) or {}]})]
        elif status == 'replaced':
            state = f'replaced by {say.identity("worker", w.get("replaced_by")) or say.UNRECORDED["worker"]}'
        else:
            state = {'accepted': 'gave its judgement' if expert else 'accepted',
                     'failed': 'ended without a judgement' if expert else 'given up'}.get(status) or say.words(status)
        return {'label': wid, 'state': state, 'tool': _join(w.get('tool'), w.get('model'))}

    def _question_record(self, qid):
        q = self.records.get('question', qid)
        if q is None:
            return self._missing(qid)
        by = {'owner': 'the owner', 'paxton': 'Paxton', 'timeout': 'its recommendation, after the time to answer'}
        state = (f'replaced by {say.identity("question", q.get("replaced_by"))}' if say.identity('question', q.get('replaced_by')) else
                 'withdrawn' if records.cancelled(q) else
                 f'answered by {by.get(q.get("answered_by")) or "someone not recorded"}' if q.get('answer') else 'waiting for an answer')
        return {'label': qid, 'title': say.clean(q.get('question'), 160), 'state': state}

    def _script_record(self, sid):
        script = self.records.get('script', sid)
        return self._missing(sid) if script is None else {'label': sid, 'state': say.words(script.get('state'))}

    def _commit_record(self, commit):
        return {'label': f'commit {commit[:10]}', 'commit': commit, 'state': 'recorded with this step'}

    def _report_record(self, path):
        if path == '?':
            return {'label': 'report', 'state': 'its path is not shown', 'gone': True}
        return {'label': Path(path).name, 'state': 'can be opened', **self._file(path)}

    def _file(self, path):
        target = results._artifact_path(self.base, path)
        entry = target and results._entry(self.base, target, None, 'artifact')
        problem = entry['problem'] if entry else 'missing'
        if problem in (None, 'empty'):
            return {'path': entry['path']}
        return {'gone': True, 'state': 'its file is gone' if problem == 'missing' else 'its file cannot be opened'}


_OPEN = {'review': 'reported, waits for review', 'blocked': 'reported as blocked', 'queued': 'waits to start',
         'starting': 'starting', 'launch-failed': 'did not start', 'launch-uncertain': 'may not have started',
         'stopped': 'stopped', 'working': 'working'}


def _join(*names):
    return ' '.join(n for n in (say.clean(v, say.NAME) for v in names) if n) or None


def _plain_path(path):
    """Whether a path can be sent as it is: nothing in it looks like a secret."""
    return len(path) <= 1024 and path.isprintable() and all(say.hide(part) == part for part in path.split('/'))


def worker_session(project, wid):
    """Where a Worker of any plan can be looked at now: its session, past session, or report."""
    if say.identity('worker', wid) is None:
        raise ValueError('That is no Worker ID')
    w = opened(project, lambda source: source.many('workers', [wid]).get(wid))
    if not isinstance(w, dict) or not isinstance(w.get('session'), str):
        raise errors.Conflict(f'The record of {wid} is gone')
    return overview.place(project, wid, w['session'], w.get('artifact'))


# ---------------------------------------------------------------------- as text


def text(answer) -> str:
    """The list for the command line, newest first."""
    records, lines = answer['records'], []
    for ref in answer['about']:
        r = records[ref]
        lines.append(f'{r["label"]}{": " + r["title"] if r.get("title") else ""} ({r["state"]})')
    for item in answer['items']:
        marks = ''.join(f' [{m}]' for m in ('decision', 'trouble') if item[m])
        lines.append(f'{clock(item["at"]) if item["at"] else "Time not recorded  "}  {item["text"]}{marks}')
        lines += [f'    {label}{value}' for label, value in (
            ('', item['about']), ('By: ', item['by']), ('Why: ', item['why'] or item['why_missing']), ('', item['result'])) if value]
        if item['links']:
            lines.append('    Now: ' + '; '.join(_state(records[ref]) for ref in item['links']))
        if item['clock_back']:
            lines.append('    The clock was set back before this step: it was recorded after the one below')
    if not answer['items']:
        lines.append('Nothing found' + (f' back to {clock(answer["looked_back_to"])}' if answer['looked_back_to'] else ''))
    if answer['routine_left_out']:
        lines.append(f'{answer["routine_left_out"]} routine steps (messages, usage and quota readings) are left out; --show all lists them')
    if answer['older']:
        lines.append(f'Older: --before {answer["older"]}')
    return '\n'.join(lines)


def _state(r):
    plan = f'{r["plan"]}/' if r.get('plan') else ''
    return f'{plan}{r["label"]} {r["path"] if r.get("path") else r["state"]}'
