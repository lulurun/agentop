"""One bounded summary of a service's open Relay projects, for the app's overview (docs/0_13_01_relay.md 11.1).

It reads Relay's records only: never a transcript, a closed project's history, or a project unchanged since the last answer.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from agentop.core import OpsError, Projects, SessionNotFound, Sessions

from . import (
    attempts,
    budget,
    decisions,
    errors,
    health,
    meter,
    provider_policy,
    records,
    relay,
    results,
    store,
)
from .names import OWNER, ROLE_NAMES
from .wording import clip

LOG = logging.getLogger(__name__)
SCHEMA = 1
# Reading changed projects stops after this; the rest are named as pending and read by the next request.
READ_SECONDS = 1.0
# However many apps ask, a project that keeps changing is read at most this often.
REREAD_SECONDS = 2.0
# A state that could not be read is tried again after this, or once its file changes.
RETRY_SECONDS = 10.0
TITLE = 160
ACTIONS, WORKERS, ATTENTION, ISSUES, ATTEMPTS = 200, 100, 50, 10, 50
# What the attempts that belong to no action are listed under.
CONSULTATIONS = 'consultations'
UNREADABLE = (AttributeError, IndexError, KeyError, TypeError, ValueError)

QUEUED = ('queued', 'replacement-pending')
HEALTH_WORDS = {'waiting_permission': 'is waiting', 'quota_exhausted': 'is out of quota',
                'possibly_stalled': 'may be stalled', 'disconnected': 'has gone'}


def item(kind, needs, text, *, since=None, **fields):
    """One thing that holds work up: whom it needs, why in words, and since when."""
    return {'kind': kind, 'needs': needs, 'text': clip(text), 'since': since, **fields}


def worker_state(w):
    launch = w.get('launch', 'started')
    last = w['rounds'][-1]
    if last.get('reported_at'):
        return 'blocked' if last.get('blocked') else 'review'
    if launch in QUEUED or launch == 'starting':
        return 'queued' if launch in QUEUED else 'starting'
    if launch in records.RETRYABLE_LAUNCHES:
        return 'launch-uncertain' if launch == 'uncertain' else 'launch-failed'
    return 'stopped' if w.get('stopped') or launch != 'started' else 'working'


def attempt(w):
    """What the lists say of any Worker, open or ended."""
    return {'id': w['id'], 'action': w.get('action'), 'question': w.get('question'), 'coordinator': w['coordinator'],
            'tool': w['tool'], 'model': w.get('model'), 'status': w['status'], 'opened_at': w.get('opened_at'),
            'closed_at': w.get('closed_at')}


def started(w):
    return bool(w.get('launch', 'started') == 'started' or w.get('launch_identity')
                or any(r.get('reported_at') for r in w['rounds']))


class Usage:
    """One pass over the ledger: what was measured for a plan, its actions and each Worker, and what was not."""

    def __init__(self, data, pid):
        ledger = data.get('usage_v1', {})
        self.total, self.actions, self.workers = [None, 0], defaultdict(lambda: [None, 0]), defaultdict(lambda: [None, 0])
        self.unassigned = 0
        for row in meter.rows(data):
            assigned = row.get('assignment')
            if not assigned or assigned.get('plan') is None:
                self.unassigned += 1
                continue
            counts = [self.workers[assigned['attempt']]] if assigned.get('attempt') else []
            if assigned['plan'] == pid:
                counts += [self.total, self.actions[assigned.get('action')]]
            tokens = row['tokens'].get('noncached')
            for count in counts:
                if tokens is None:
                    count[1] += 1
                else:
                    count[0] = (count[0] or 0) + tokens
        self.epochs = ledger.get('epochs', {})
        self.sources, self.children = defaultdict(list), defaultdict(set)
        for source in ledger.get('coverage', {}).values():
            self.sources[source.get('thread')].append(source['status'])
            if source.get('parent'):
                self.children[source['parent']].add(source['thread'])

    def worker(self, w):
        """(noncached tokens or None, 'measured', 'partial' or 'unmeasured')."""
        known, unknown = self.workers.get(w['id'], (None, 0))
        if known is None:
            return None, 'unmeasured'
        threads = list(self.epochs.get(w['session'], {}).get('threads', ()))
        seen = set(threads)
        for thread in threads:
            new = self.children.get(thread, set()) - seen
            seen |= new
            threads += new
        complete = threads and all(self.sources.get(t) and set(self.sources[t]) == {'observed'} for t in threads)
        return known, 'partial' if unknown or not complete else 'measured'


def action_row(a, refs, data, workers, held):
    """An action with its state and, unless it is settled or moving, what it waits for."""
    status, reason, worker = a['status'], None, workers.get(a['id'])
    missing = [d for d in a.get('depends_on') or [] if refs[d]['status'] != 'done']
    skipped = [d for d in missing if refs[d]['status'] == 'skipped']
    if status in records.TERMINAL_ACTIONS:
        state = 'accepted' if status == 'done' else 'skipped'
    elif worker:
        state = worker['state']
    elif status != 'pending':
        state, reason = 'waiting', 'No open Worker is on it'
    elif skipped:
        state, reason = 'held', f'Depends on {", ".join(skipped)}, which was skipped'
    elif missing:
        state, reason = 'waiting', f'Waits for {", ".join(missing)}'
    elif a['id'] in held:
        state, reason = 'held', f'Waits for the answer to {held[a["id"]]}'
    elif data.get('queued_plan'):
        state, reason = 'waiting', f'{data["queued_plan"]} is about to replace this plan'
    elif data['run_state'] != 'running':
        state, reason = 'waiting', f'The project is {data["run_state"]}'
    else:
        state = 'ready'
    return {'id': a['id'], 'title': clip(a.get('title'), TITLE), 'state': state, 'reason': reason,
            'worker': worker and worker['id']}


def worker_waits(w, state):
    """What holds this open Worker up, by its records."""
    about = {'worker': w['id'], 'action': w.get('action')}
    coordinator, last = w['coordinator'], w['rounds'][-1]
    name = ROLE_NAMES.get(coordinator, coordinator)
    if state in ('review', 'blocked'):
        said = 'says it is blocked' if state == 'blocked' else f'reported and waits for {name} to review it'
        return item('report', coordinator, f'{w["id"]} {said}', since=last['reported_at'],
                    detail=clip(last.get('summary')), **about)
    if state in ('launch-failed', 'launch-uncertain'):
        view = attempts.launch_view(w)
        said = 'did not start' if state == 'launch-failed' else 'may not have started'
        failure = w.get('launch_failure')
        return item('launch', coordinator, f'{w["id"]} {said}: {view["message"] or view["why"] or "no reason was recorded"}',
                    since=failure.get('at') if isinstance(failure, dict) else None, detail=clip(view['why']), **about)
    if state == 'stopped':
        stop, by_budget = w.get('budget_stop') or w.get('operator_stop') or {}, bool(w.get('budget_stop'))
        why = f'at the budget of {stop.get("scope")}' if by_budget else clip(stop.get('reason'), TITLE) or 'no reason was recorded'
        return item('stopped', coordinator, f'{w["id"]} was stopped without a report: {why}',
                    since=stop.get('requested_at'), **about)
    return None


def budgets(data, pid, refs, usage):
    """Each budget set over the current plan or one of its actions, and whether it stops work now."""
    found = []
    for aid in (None, *refs):
        key = budget.scope_key(pid, aid)
        policy = dict(budget.scopes(data, pid, aid)).get(key)
        if policy:
            known, unknown = usage.actions[aid] if aid else usage.total
            found.append({'scope': key, 'action': aid, **policy, 'measured': known, 'unknown': unknown,
                          'reached': policy['mode'] == budget.CONTROL and (known or 0) >= policy['limit']})
    return found


def digest(data):
    """What one state says, whatever the time is: the part kept until the state changes."""
    current = records.plan(data)
    pid, refs = (current or {}).get('id'), records.actions(current)
    usage = Usage(data, pid)
    workers, ended, issues, waits = [], defaultdict(list), [], []
    measured = dict.fromkeys(('measured', 'partial', 'unmeasured'), 0)
    where, watched = {}, {}
    for wid, w in data['workers'].items():
        try:
            row = attempt(w)
            tokens, coverage = usage.worker(w)
            is_open = w['status'] == 'open'
            if w['plan'] == pid and started(w):
                measured[coverage] += 1
            if is_open:
                state = worker_state(w)
                wait = worker_waits(w, state)
                workers.append({**row, 'state': state, 'round': len(w['rounds']), 'tokens': tokens, 'coverage': coverage,
                                'reported_at': w['rounds'][-1].get('reported_at')})
                if wait:
                    waits.append(wait)
                if w.get('launch') == 'started' and not w.get('stopped'):
                    watched[wid] = w['session']
            elif w['plan'] == pid:
                ended[row['action'] or CONSULTATIONS].append({**row, 'tokens': tokens, 'coverage': coverage})
            if is_open or w['plan'] == pid:
                where[wid] = {'session': w['session'], 'artifact': w.get('artifact')}
        except UNREADABLE:
            issues.append(f'{wid}: unreadable record; not counted')
    questions = [q for q in data['questions'].values() if not q.get('answer') and not records.cancelled(q)]
    settled = [q for q in data['questions'].values() if decisions.state(q) != 'waiting']
    held = {q.get('action'): q['id'] for q in questions if q.get('plan') == pid}
    by_action = {w['action']: w for w in workers if w['action'] and data['workers'][w['id']]['plan'] == pid}
    rows = [{**action_row(a, refs, data, by_action, held), 'ended': len(ended[aid])} for aid, a in refs.items()]
    scopes = budgets(data, pid, refs, usage) if current else []
    waits += [item('budget', 'owner', f'The budget of {b["scope"]} is reached: {b["measured"]} of {b["limit"]} noncached '
                   'tokens measured. New rounds in it are refused', action=b['action']) for b in scopes if b['reached']]
    waits += [item('dependency', 'paxton', f'{r["id"]} cannot start: it depends on a skipped action',
                   detail=r['reason'], action=r['id'])
              for r in rows if r['state'] == 'held' and (r['reason'] or '').startswith('Depends')]
    if data['run_state'] == 'paused':
        waits.append(item('paused', 'owner', 'The project is paused: nothing new starts until it is resumed'))
    if data['run_state'] == 'closing':
        waits.append(item('closing', 'none', f'The project closes once its {len(workers)} open Workers are finished'))
    if data.get('queued_plan'):
        waits.append(item('plan', 'none', f'{data["queued_plan"]} starts once Fox\'s open Workers are finished'))
    for role, entry in data['roles'].items():
        failure = entry.get('startup_failure')
        if entry.get('startup_error') and not entry.get('ready'):
            sure = isinstance(failure, dict) and failure.get('confirmed')
            waits.append(item('role', 'owner', f'{ROLE_NAMES.get(role, role)} did not start: {entry["startup_error"]}',
                              since=failure.get('at') if isinstance(failure, dict) else None, role=role,
                              detail='Relay tries again by itself.' if sure else
                              f'It may still be starting. Close the tmux session {entry.get("session")} to let Relay try again.'))
    states = [r['state'] for r in rows]
    return {
        'closed': data['run_state'] == 'closed', 'where': where, 'ended': dict(ended), 'waits': waits,
        'policy_record': data.get(provider_policy.RECORD),
        'questions': [{'q': q, 'check': decisions.checker(decisions.checks(data, q), q)} for q in questions],
        'roles': {role: {'tool': e.get('tool'), 'session': e.get('session'),
                         'watched': bool(e.get('session') and e.get('ready') and not e.get('stopped'))}
                  for role, e in data['roles'].items()},
        'watched': watched,
        'body': {
            'run_state': data['run_state'], 'queued_plan': data.get('queued_plan'),
            'plan': current and {'id': pid, 'direction': clip(current.get('direction'), TITLE), 'created_at': current.get('created_at')},
            'actions': rows[:ACTIONS], 'actions_more': max(0, len(rows) - ACTIONS),
            'workers': workers[:WORKERS], 'workers_more': max(0, len(workers) - WORKERS),
            'consultations_ended': len(ended[CONSULTATIONS]),
            'usage': {'noncached': usage.total[0], 'unknown': usage.total[1], 'unassigned': usage.unassigned, 'budgets': scopes},
            'coverage': {'actions': current and {'accepted': states.count('accepted'), 'skipped': states.count('skipped'),
                                                 'total': len(states)}, 'workers': measured},
            # Absent without any, so a project that never asked says nothing of it.
            **({'settled': {'count': len(settled), 'at': max(map(decisions.settled_at, settled))}} if settled else {}),
            'issues': issues[:ISSUES] + ([f'and {len(issues) - ISSUES} more unreadable records'] if len(issues) > ISSUES else []),
        },
    }


WITHOUT_YOU = {
    'closing': 'The project is closing: no answer is taken any more.',
    'replaced': 'It belongs to an earlier plan: no answer is taken any more.',
    'owner': 'Only you can decide this.',
    'stale': 'What it was asked about has changed: Fox should ask again. You can still answer it.',
    'taken': 'An expert agreed with the recommendation; it is taken then unless you answer.',
    'check': 'You can decide; Paxton goes on checking its recommendation meanwhile.',
}


def question_wait(asked, body, cfg, service):
    q, check = asked['q'], asked['check']
    rule, at = decisions.rule(q, body['run_state'], (body['plan'] or {}).get('id'), cfg)
    return item('question', 'owner', f'{q["id"]}: {clip(q["question"]) or "a question without text"}', since=q['created_at'],
                question=q['id'], action=q.get('action'),
                detail=f'{WITHOUT_YOU[rule]} Recommended: {clip(q["recommend"], TITLE) or "nothing yet"}',
                until=at if rule == 'taken' else None, owner_only=bool(q['owner_only']),
                ask={'service': service, 'seen': decisions.seen(q), 'rule': rule, 'at': at, 'recommend': clip(q['recommend']),
                     'close_as': q.get('close_as'), 'needed': cfg['decision_score'],
                     'check': check and {k: check[k] for k in ('worker', 'tool', 'model', 'score')}})


def health_wait(sid, seen, action):
    role = sid in ROLE_NAMES
    needs = 'owner' if sid == 'paxton' or seen['state'] == 'waiting_permission' else 'paxton' if role else 'fox'
    why = health.DETAILS.get(seen['detail'], seen['detail'].replace('_', ' '))
    evidence = clip((seen['evidence'] or [{}])[0].get('text'), TITLE)
    return item('health', needs, f'{ROLE_NAMES.get(sid, sid)} {HEALTH_WORDS.get(seen["state"], seen["state"].replace("_", " "))}: {why}',
                since=seen['since'], seen_at=seen['observed_at'], resets_at=seen.get('resets_at'), detail=evidence,
                **({'role': sid} if role else {'worker': sid, 'action': action}))


def health_view(seen):
    last = seen.get('last')
    return {'state': seen['state'], 'detail': seen['detail'], 'sure': seen['sure'], 'since': seen['since'],
            'observed_at': seen['observed_at'], 'last': last and {'state': last['state'], 'detail': last['detail']}}


ORDER = ('owner', 'paxton', 'fox', 'none')


def compose(project, found):
    """The digest with what changes without the state: the health last seen, the settings and the provider policy."""
    cfg = records.settings(project)
    watched = {**found['watched'], **{r: e['session'] for r, e in found['roles'].items() if e['watched']}}
    seen = health.view(project, watched) if watched else {}
    body = found['body']
    actions = {w['id']: w['action'] for w in body['workers']}
    service = decisions.service_id() if found['questions'] else None
    waits = [question_wait(q, body, cfg, service) for q in found['questions']] + found['waits']
    waits += [health_wait(sid, h, actions.get(sid)) for sid, h in seen.items() if h['state'] in health.ATTENTION]
    policy = provider_policy.read(project.settings, {provider_policy.RECORD: found['policy_record']})
    if policy.problem:
        waits.append(item('providers', 'owner', 'The provider preferences cannot be read, so nothing new starts', detail=clip(policy.problem)))
    waits.sort(key=lambda w: (ORDER.index(w['needs']) if w['needs'] in ORDER else len(ORDER), w['since'] or float('inf')))
    roles = {}
    for role in ROLE_NAMES:
        entry, chosen = found['roles'].get(role, {}), project.settings.get(role) or {}
        roles[role] = {'tool': entry.get('tool') or chosen.get('tool'), 'model': chosen.get('model'),
                       'started': bool(entry.get('session')), 'health': health_view(seen[role]) if role in seen else None}
    yours = sum(w['needs'] == 'owner' for w in waits[ATTENTION:])
    return {**body, 'roles': roles, 'attention': waits[:ATTENTION], 'attention_more': max(0, len(waits) - ATTENTION),
            **({'owner_more': yours} if yours else {}),
            'workers': [{**w, 'health': health_view(seen[w['id']]) if w['id'] in seen else None} for w in body['workers']]}


@dataclass
class Entry:
    born: float | None
    stamp: tuple | None = None
    tried: float = float('-inf')
    # When the records shown were last known to be the current ones.
    as_of: float | None = None
    digest: dict | None = None
    problem: dict | None = None
    pending: bool = False
    body: dict = field(default_factory=dict)
    seq: int = 0


class Board:
    """What a service process keeps between answers. One request works at a time; the others then find its work done."""

    def __init__(self):
        self.epoch = uuid.uuid4().hex[:12]
        self.seq = 0
        self.entries: dict[str, Entry] = {}
        self.lock = threading.Lock()

    def answer(self, since=None):
        """Every open project's name, and in full those which changed after the `since` cursor of an earlier answer."""
        with self.lock:
            now = time.time()
            projects = Projects.list(owner=OWNER)
            names = {p.name for p in projects}
            self.entries = {name: e for name, e in self.entries.items() if name in names}
            self._refresh(projects)
            after = self._after(since)
            shown = [p for p in projects if not self._closed(p.name)]
            for project in shown:
                self._publish(project)
            return {'schema': SCHEMA, 'cursor': f'{self.epoch}.{self.seq}', 'now': now, 'full': after is None,
                    'projects': [p.name for p in shown], 'closed': len(projects) - len(shown),
                    'pending': [p.name for p in shown if self.entries[p.name].pending],
                    'changed': [self.entries[p.name].body for p in shown if after is None or self.entries[p.name].seq > after]}

    def _after(self, since):
        epoch, _, seq = (since or '').partition('.')
        return int(seq) if epoch == self.epoch and seq.isascii() and seq.isdigit() and int(seq) <= self.seq else None

    def _closed(self, name):
        found = self.entries[name].digest
        return bool(found and found['closed'])

    def _refresh(self, projects):
        due, now = [], time.time()
        for project in projects:
            entry = self.entries.get(project.name)
            if entry is None or entry.born != project.created_at:
                entry = self.entries[project.name] = Entry(project.created_at)
            stamp = relay.state_stamp(project)
            if entry.stamp is not None and stamp == entry.stamp[0]:
                entry.as_of, entry.pending = now, False
            else:
                due.append((project, entry, stamp))
        # The one waiting longest first, so projects that keep changing never hold the others back.
        due.sort(key=lambda row: row[1].tried)
        start, read = time.monotonic(), 0
        for project, entry, stamp in due:
            wait = RETRY_SECONDS if entry.problem and entry.problem['stamp'] == stamp else REREAD_SECONDS
            if time.monotonic() - entry.tried < wait:
                continue
            if read and time.monotonic() - start >= READ_SECONDS:
                entry.pending = True
                continue
            read += 1
            self._read(project, entry, stamp)

    def _read(self, project, entry, stamp):
        entry.pending = False
        try:
            # Stamped before it is read: a write meanwhile only means reading it again.
            if relay.closed_by_head(project):
                entry.digest = {'closed': True}
            else:
                entry.digest = digest(store.load(project.name, view='overview'))
            entry.stamp, entry.problem, entry.as_of = (stamp,), None, time.time()
        except (*UNREADABLE, OSError) as exc:
            older = isinstance(exc, errors.UnsupportedState) and str(exc).startswith('Unsupported Relay state schema')
            known = isinstance(exc, (errors.UnsupportedState, OSError))
            text = str(exc) if known else f'Unreadable records in .project/relay.json: {exc!r}'
            if entry.digest and entry.digest['closed']:
                entry.digest = None
            if not entry.problem or entry.problem['stamp'] != stamp:
                LOG.warning('Cannot summarize Relay %s: %s', project.name, text)
            entry.stamp, entry.problem = None, {'kind': 'older' if older else 'damaged', 'text': clip(text), 'stamp': stamp}
        entry.tried = time.monotonic()

    def _publish(self, project):
        entry = self.entries[project.name]
        problem = entry.problem
        found = {}
        if entry.digest and not entry.digest['closed']:
            try:
                found = compose(project, entry.digest)
            except (*UNREADABLE, OSError) as exc:
                problem = {'kind': 'damaged', 'text': clip(f'Unreadable project settings or records: {exc!r}')}
        body = {'name': project.name, 'created_at': project.created_at, **found, 'loaded': bool(found),
                'problem': problem and {k: problem[k] for k in ('kind', 'text')},
                # Only when the records shown may no longer be the current ones.
                'as_of': entry.as_of if entry.problem or entry.pending else None}
        if {k: v for k, v in entry.body.items() if k != 'revision'} != body:
            self.seq += 1
            entry.seq, entry.body = self.seq, {**body, 'revision': self.seq}

    def changed(self, name):
        """Read this project again with the next answer: its owner just changed it."""
        with self.lock:
            if name in self.entries:
                self.entries[name].tried = float('-inf')

    def _current(self, project):
        """One project's digest, as fresh as an answer's."""
        with self.lock:
            self._refresh([project])
            entry = self.entries[project.name]
            if entry.digest is None or entry.digest['closed']:
                raise errors.Conflict(entry.problem['text'] if entry.problem else f'{project.name} is closed')
            return entry.digest

    def attempts(self, project, action):
        """The ended Workers of one of the current plan's actions, newest first."""
        rows = self._current(project)['ended'].get(action, [])
        newest = sorted(rows, key=lambda w: w['closed_at'] or 0, reverse=True)
        return {'project': project.name, 'action': action, 'workers': newest[:ATTEMPTS], 'more': max(0, len(rows) - ATTEMPTS)}

    def session(self, project, wid):
        """Where a Worker's session is now: running, a past session, or missing; and its report, if that is there."""
        row = self._current(project)['where'].get(wid)
        if row is None:
            raise errors.Conflict(f'No {wid} in the current plan of {project.name}')
        return place(project, wid, row['session'], row['artifact'])


def place(project, wid, sid, artifact):
    """Where a Worker's session is now, and its report if that can be opened."""
    live = relay.Session.list_all()
    if live is None:
        raise OpsError('Could not check the tmux sessions. Try again shortly')
    state = 'running' if sid in live else 'missing'
    if state == 'missing':
        try:
            Sessions.get_past(sid)
            state = 'past'
        except SessionNotFound:
            pass
    base = Projects.folder(project.name).resolve()
    path = results._artifact_path(base, artifact)
    report = path and results._entry(base, path, wid, 'artifact')
    return {'project': project.name, 'worker': wid, 'state': state, 'session': sid,
            'report': report['path'] if report and report['problem'] is None else None}
