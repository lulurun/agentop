"""Relay's command transitions and durable records."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import uuid
from graphlib import CycleError, TopologicalSorter

from agentop import harnesses, jsonfile
from agentop.core import Projects

from . import chooser, metrics, relay, role_instructions
from .role_instructions import DISCUSSION

DEFAULTS = {'decision_timeout': 3600, 'decision_score': 70, 'push_backs': 5}


def fresh(roles=None):
    return {'schema_version': 2, 'roles': roles or {}, 'plans': {}, 'current_plan': None,
            'queued_plan': None, 'run_state': 'idle', 'workers': {}, 'questions': {},
            'messages': {}, 'events': [], 'fox_usage': {}}


def load(name):
    path = Projects.meta_dir(name) / 'relay.json'
    if not path.exists():
        return fresh()
    data = json.loads(path.read_text())
    if data.get('schema_version') == 2:
        return data
    revisions = [*data.get('plans', {}), data.get('approved_revision'), data.get('executing_revision')]
    numbers = [int(found[1]) for revision in revisions if isinstance(revision, str)
               and (found := re.fullmatch(r'P(\d+)R\d+', revision))]
    return {**fresh(data.get('roles')), 'legacy': True, 'legacy_generation': max(numbers, default=0),
            'run_state': 'closed' if data.get('run_state') == 'closed' else 'idle'}


def save(name, data):
    if data.get('legacy'):
        raise relay.Conflict('Old plans are read-only history; publish a new plan')
    path = Projects.meta_dir(name) / 'relay.json'
    try:
        if json.loads(path.read_text()) == data:
            return
    except FileNotFoundError:
        pass
    jsonfile.write_json_atomic(path, data)


def event(data, kind, **fields):
    item = {'id': uuid.uuid4().hex, 'at': time.time(), 'kind': kind, **fields}
    data['events'].append(item)
    return item


def queue(data, target, text, **scope):
    mid = uuid.uuid4().hex
    data['messages'][mid] = {'id': mid, 'target': target, 'text': text, 'state': 'queued',
                            'created_at': time.time(), **scope}
    return mid


def open_workers(data, coordinator=None):
    return [w for w in data['workers'].values() if w['status'] == 'open'
            and (coordinator is None or w['coordinator'] == coordinator)]


def end_consults(data, why, wanted=lambda worker: True):
    """End experts nobody will judge any more, so one that hangs can't hold anything up."""
    for w in open_workers(data, 'paxton'):
        if wanted(w):
            w.update(status='failed', closed_at=time.time(), note=why)


def actions(plan):
    return {a['id']: a for m in (plan or {}).get('milestones', []) for a in m['actions']}


def plan(data):
    return data['plans'].get(data['current_plan'])


def settings(project):
    return {**DEFAULTS, **{k: v for k, v in project.settings.items() if k in DEFAULTS}}


def normalize(document):
    if not isinstance(document, dict) or not isinstance(document.get('milestones'), list) or not document['milestones']:
        raise ValueError('A plan needs direction and nonempty milestones')
    direction = relay.text(document.get('direction'), 'direction')
    milestones, refs, keys = [], {}, {}
    titles = set()
    for i, raw in enumerate(document['milestones'], 1):
        mid = f'M{i}'
        milestone = {'id': mid, 'title': relay.text(raw.get('title'), 'milestone title'), 'actions': []}
        for j, item in enumerate(relay._items(raw.get('actions'), 'actions'), 1):
            aid = f'{mid}A{j}'
            title = relay.text(item.get('title'), 'title')
            if title in titles:
                raise ValueError(f'Duplicate action title: {title}')
            titles.add(title)
            acceptance = [relay.text(v, 'criterion') for v in relay._items(item.get('acceptance'), 'acceptance')]
            deps = item.get('depends_on', [])
            if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
                raise ValueError('depends_on must be action references')
            action = {'id': aid, 'title': title, 'goal': relay.text(item.get('goal'), 'goal'),
                      'acceptance': acceptance, 'depends_on': deps, 'status': 'pending', 'push_backs': 0, 'allowance': 0}
            key = item.get('key', aid)
            if key in keys:
                raise ValueError(f'Duplicate action key {key}')
            keys[key] = aid
            refs[aid] = action
            milestone['actions'].append(action)
        milestones.append(milestone)
    for action in refs.values():
        action['depends_on'] = [keys.get(d, d) for d in action['depends_on']]
        if any(d not in refs for d in action['depends_on']):
            raise ValueError('Unknown dependency')
    try:
        tuple(TopologicalSorter({k: a['depends_on'] for k, a in refs.items()}).static_order())
    except CycleError:
        raise ValueError('Cyclic dependencies') from None
    return {'direction': direction, 'milestones': milestones}


def next_generation(project, data):
    """The number the next plan takes; a track folder holding only its discussion is still that next one."""
    generations = [int(k[1:]) for k in data['plans']] + [data.get('legacy_generation', 0)]
    track = project.dir / 'track'
    if track.is_dir():
        generations += [int(p.name) for p in track.iterdir()
                        if p.name.isdigit() and p.is_dir() and any(f.name != DISCUSSION for f in p.iterdir())]
    return max(generations, default=0) + 1


def new_plan(project, data, document, approval):
    normalized = normalize(document)
    approval = relay.text(approval, 'owner approval')
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    if data.get('queued_plan'):
        raise relay.Conflict('A plan change is already waiting for Workers to finish')
    previous = data['current_plan']
    pid = f'P{next_generation(project, data)}'
    if data.pop('legacy', False):
        source = Projects.meta_dir(project.name) / 'relay.json'
        archive = source.with_name('relay-legacy.json')
        if archive.exists():
            raise relay.Conflict('Legacy archive already exists; inspect it before publishing')
        shutil.copy2(source, archive)
    normalized.update(id=pid, approval=approval, created_at=time.time())
    data['plans'][pid] = normalized
    data['queued_plan'] = pid
    event(data, 'paxton.new-plan', plan=pid, approval=approval)
    settle(project, data)
    if previous and not open_workers(data, 'fox') and data['roles'].get('fox', {}).get('session'):
        data['clear_requested'] = {'at': time.time(), 'session': data['roles']['fox']['session']}
    return {'plan': pid}


def settle(project, data):
    if open_workers(data, 'fox'):
        return
    if data['run_state'] == 'closing':
        data['run_state'] = 'closed'
        data.pop('clear_requested', None)
        end_consults(data, 'The project closed')
        for message in data['messages'].values():
            if message['state'] != 'sent':
                message['state'] = 'dropped'
        event(data, 'closed')
        return
    if data.get('queued_plan'):
        pid = data.pop('queued_plan')
        data['queued_plan'] = None
        paused = data['run_state'] == 'paused'
        data.update(current_plan=pid, run_state='paused' if paused else 'running')
        for q in data['questions'].values():
            if not q.get('answer'):
                q['superseded'] = True
        end_consults(data, f'{pid} replaced the plan', lambda w: data['questions'].get(w['question'], {}).get('superseded'))
        queue(data, 'fox', f'Paxton approved {pid}. Read FOX_SKILL.md completely, run agentop relay status --json, and execute eligible actions.', plan=pid)
        event(data, 'plan.start', plan=pid)
    current = plan(data)
    if current and all(a['status'] == 'done' for a in actions(current).values()) and data['run_state'] == 'running':
        data['run_state'] = 'complete'
        queue(data, 'paxton', f'{current["id"]} is complete. Read status, judge the whole against the direction, append missing work or tell the owner it is done.', plan=current['id'])
        event(data, 'plan.complete', plan=current['id'])


def append(project, data, milestone, title, goal, acceptance):
    current = plan(data)
    if not current or data.get('queued_plan') or data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('There is no current plan that can be appended')
    if any(a['title'] == title for a in actions(current).values()):
        raise relay.Conflict('An action with that title already exists')
    target = next((m for m in current['milestones'] if m['id'] == milestone), None)
    if not target:
        raise relay.Conflict(f'No milestone {milestone}')
    aid = f'{milestone}A{len(target["actions"]) + 1}'
    target['actions'].append({'id': aid, 'title': relay.text(title, 'title'), 'goal': relay.text(goal, 'goal'),
                              'acceptance': [relay.text(v, 'criterion') for v in acceptance], 'depends_on': [],
                              'status': 'pending', 'push_backs': 0, 'allowance': 0})
    if data['run_state'] == 'complete':
        data['run_state'] = 'running'
    queue(data, 'fox', f'Paxton appended {aid}. Run agentop relay status and pursue eligible work.', plan=current['id'])
    event(data, 'paxton.append', plan=current['id'], action=aid)
    return {'action': aid}


def eligible(data):
    current = plan(data)
    if data['run_state'] != 'running' or data.get('queued_plan') or not current:
        return []
    refs = actions(current)
    held = {q.get('action') for q in data['questions'].values()
            if q.get('plan') == current['id'] and not q.get('answer') and not q.get('superseded')}
    return [aid for aid, a in refs.items() if a['status'] == 'pending' and aid not in held
            and all(refs[d]['status'] == 'done' for d in a['depends_on'])]


def worker_for(data, action):
    found = [w for w in open_workers(data) if w.get('action') == action and w['plan'] == data['current_plan']]
    if not found:
        raise relay.Conflict(f'No open Worker for {action}')
    return found[0]


def choose(tool=None, model=None, tier='standard'):
    installed = [h.name for h in harnesses.installed()]
    if not installed:
        raise relay.Conflict('No agent CLI installed')
    selection = chooser.choose(tier, installed, harnesses.quotas(installed), named_tool=tool, named_model=model)
    relay.pair(selection['tool'], selection['model'])
    return selection


def hire(project, data, coordinator, brief, selection, *, action=None, question=None):
    wid = f'W{len(data["workers"]) + 1}'
    pid = data['current_plan']
    prefix = f'{pid}_{action}' if action else f'consult_{question or wid}'
    artifact = f'results/{prefix}_{wid}.md'
    worker = {'id': wid, 'plan': pid, 'action': action, 'question': question, 'coordinator': coordinator,
              'session': harnesses.get_agent(selection['tool']).new_session_name(wid),
              'tool': selection['tool'], 'model': selection['model'], 'selection': selection['why'],
              'brief': relay.text(brief, 'brief'), 'artifact': artifact, 'status': 'open',
              'opened_at': time.time(), 'rounds': [{'round': 1, 'sent_at': time.time()}], 'launch': 'queued'}
    data['workers'][wid] = worker
    if action:
        a = actions(plan(data))[action]
        a['status'] = 'working'
        worker.update(goal=a['goal'], acceptance=list(a['acceptance']))
    else:
        worker.update(goal='Try to prove the recommendation wrong; judge its likelihood and explain why.',
                      acceptance=['Independent evidence and a likelihood score from 0 to 100'])
    prompt = (f'You are Worker {wid}, hired by {coordinator}, in {project.dir}. Do the assigned work; do not act as a coordinator.\n'
              f'Goal: {worker["goal"]}\nCriteria: {json.dumps(worker["acceptance"])}\nBrief:\n{brief}\n'
              f'Write the result to {artifact}. Preserve previous rounds. For code, name the commit in the report.\n'
              'Then run agentop relay worker report --summary TEXT' + (' --likely 0-100' if not action else '') +
              '. Use --blocked if you cannot proceed. Wait for feedback after reporting; do not stop yourself.')
    queue(data, worker['session'], prompt, worker=wid, round=1)
    event(data, f'{coordinator}.hire', worker=wid, action=action, plan=pid)
    return {'worker': wid, 'session': worker['session'], 'artifact': artifact}


def execute(project, data, action, brief, selection):
    if action not in eligible(data):
        raise relay.Conflict(f'{action} cannot start: inspect status, dependencies, questions and run controls')
    return hire(project, data, 'fox', brief, selection, action=action)


def confirm(project, data, question, recommend, action=None, owner_only=False):
    if not plan(data) or data['run_state'] in ('closed', 'closing'):
        raise relay.Conflict('No active plan for a question')
    if action and action not in actions(plan(data)):
        raise relay.Conflict(f'No action {action}')
    qid = f'Q{len(data["questions"]) + 1}'
    q = {'id': qid, 'plan': data['current_plan'], 'action': action,
         'question': relay.text(question, 'question'), 'recommend': relay.text(recommend, 'recommendation'),
         'owner_only': owner_only, 'created_at': time.time(), 'score': None, 'answer': None, 'answers': []}
    data['questions'][qid] = q
    queue(data, 'paxton', f'Fox asks {qid}: {question}\nRecommendation: {recommend}\nAsk the owner right away with a recommendation, then run paxton consult {qid} to check it.', question=qid, question_open=True)
    event(data, 'fox.confirm', question=qid, action=action, plan=data['current_plan'])
    return q


def question_for(data, qid):
    q = data['questions'].get(qid)
    if not q or q.get('superseded'):
        raise relay.Conflict(f'No current question {qid}')
    return q


def consult(project, data, qid, recommend, selection, owner_only=False):
    if qid:
        q = question_for(data, qid)
        recommend = relay.text(recommend, 'recommendation')
        end_consults(data, 'A new consult replaced this one', lambda w: w['question'] == qid)
        q.update(recommend=recommend, score=None,
                 owner_only=q['owner_only'] or owner_only)
    return hire(project, data, 'paxton', f'Check this recommendation independently: {recommend}', selection, question=qid)


def answer(project, data, qid, text, by, *, timeout=False):
    q = question_for(data, qid)
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    if by != 'owner':
        cfg = settings(project)
        if q['owner_only'] or q['score'] is None or q['score'] <= cfg['decision_score']:
            raise relay.Conflict('This recommendation must wait for the owner or a passing expert score')
        if time.time() < q['created_at'] + cfg['decision_timeout']:
            raise relay.Conflict('The owner still has time to answer')
        if text != q['recommend']:
            raise relay.Conflict('Only the checked recommendation may go ahead without the owner')
        if q.get('answered_by') == 'owner':
            raise relay.Conflict('The owner answer wins')
    q.update(answer=relay.text(text, 'answer'), answered_by='timeout' if timeout else by, answered_at=time.time())
    q['answers'].append({'text': text, 'by': q['answered_by'], 'at': q['answered_at']})
    end_consults(data, f'{qid} was answered', lambda w: w['question'] == qid)
    if q.get('action'):
        a = actions(data['plans'].get(q['plan'])).get(q['action'])
        limit = settings(project)['push_backs']
        if a and a['push_backs'] >= max(limit, a['allowance']):
            a['allowance'] = a['push_backs'] + limit
    queue(data, 'fox', f'{qid} answered by {q["answered_by"]}: {text}\nRun status and correct course, including any running Worker affected.', question=qid, answer_at=q['answered_at'])
    event(data, 'paxton.answer', question=qid, by=q['answered_by'])
    return q


def report(project, data, session, summary, blocked=False, likely=None):
    worker = next((w for w in open_workers(data) if w['session'] == session), None)
    if worker is None:
        raise relay.Conflict('Only an assigned open Worker may report')
    current = worker['rounds'][-1]
    if current.get('reported_at'):
        raise relay.Conflict('This round already has a report; wait for feedback')
    if worker['coordinator'] == 'paxton' and not blocked and (type(likely) is not int or not 0 <= likely <= 100):
        raise ValueError('An expert report needs --likely 0-100')
    source = result_path(project, worker['artifact'])
    if not blocked and not source.is_file():
        raise relay.Conflict(f'Write the result file first: {worker["artifact"]}')
    current.update(summary=relay.text(summary, 'summary'), blocked=blocked, likely=likely, reported_at=time.time())
    if source.is_file():
        target = source.with_name(f'{source.stem}_round{len(worker["rounds"])}{source.suffix}')
        if target.exists() and target.read_bytes() != source.read_bytes():
            raise relay.Conflict('This round snapshot already exists with different content')
        if not target.exists():
            shutil.copyfile(source, target)
        current.update(artifact=str(target.relative_to(project.dir.resolve())), sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    queue(data, worker['coordinator'], f'{worker["id"]} reported for {worker.get("action") or worker.get("question") or "consultation"}. Run agentop relay status {worker.get("action") or worker.get("question") or worker["id"]} --json and judge the evidence.', worker=worker['id'], round=len(worker['rounds']))
    event(data, 'worker.report', worker=worker['id'], round=len(worker['rounds']), likely=likely)
    if worker['coordinator'] == 'paxton':
        worker.update(status='failed' if blocked else 'accepted', closed_at=time.time(),
                      **({'note': summary} if blocked else {'checked': 'Expert recommendation received'}))
        if worker.get('question'):
            question_for(data, worker['question'])['score'] = None if blocked else likely
        settle(project, data)
    return {'worker': worker['id'], 'round': len(worker['rounds'])}


def result_path(project, path):
    base = project.dir.resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or '.project' in target.relative_to(base).parts:
        raise relay.Conflict('Results must stay inside the project and outside .project')
    return target


def push_back(project, data, action, text, kind):
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('During close, sign off or give up; do not push back')
    w = worker_for(data, action)
    r = w['rounds'][-1]
    if not r.get('reported_at'):
        raise relay.Conflict('No report is waiting for review')
    a = actions(plan(data))[action]
    limit = settings(project)['push_backs']
    if a['push_backs'] >= max(limit, a['allowance']):
        raise relay.Conflict(f'{action} reached {limit} push-backs. Ask Paxton with fox confirm --action {action} whether continuing is worth it')
    text = relay.text(text, kind)
    r.update(feedback=text, feedback_kind=kind)
    a['push_backs'] += 1
    if a['push_backs'] == max(limit, a['allowance']):
        event(data, 'fox.push-back-limit', action=action)
    w['rounds'].append({'round': len(w['rounds']) + 1, 'sent_at': time.time()})
    queue(data, w['session'], f'Fox pushes back ({kind}): {text}\nImprove the same assignment, update {w["artifact"]}, and report again.', worker=w['id'], round=len(w['rounds']))
    event(data, 'fox.push-back', action=action, worker=w['id'], feedback_kind=kind)
    return {'worker': w['id'], 'round': len(w['rounds'])}


def finish(project, data, action, text, signoff):
    w = worker_for(data, action)
    if signoff and not w['rounds'][-1].get('reported_at'):
        raise relay.Conflict('Signoff needs a report and your checks against every criterion')
    text = relay.text(text, 'checked' if signoff else 'learned')
    w.update(status='accepted' if signoff else 'failed', closed_at=time.time(),
             **({'checked': text} if signoff else {'note': text}))
    actions(plan(data))[action]['status'] = 'done' if signoff else 'pending'
    metrics.capture_new(data, action)
    event(data, 'fox.signoff' if signoff else 'fox.give-up', action=action, worker=w['id'], evidence=text)
    settle(project, data)
    if not open_workers(data, 'fox') and data['run_state'] != 'closed':
        data['clear_requested'] = {'at': time.time(), 'session': data['roles'].get('fox', {}).get('session')}
    return {'action': action, 'open_workers': len(open_workers(data, 'fox')),
            'next': 'End your turn now; the after-turn helper will continue from durable records.' if data.get('clear_requested') else 'Judge reports and execute eligible actions.'}


def control(project, data, kind, reason=None):
    if data['run_state'] == 'closed':
        raise relay.Conflict('This project is closed')
    if kind == 'pause':
        if data['run_state'] != 'running':
            raise relay.Conflict('Only a running plan can pause')
        data['run_state'] = 'paused'
    elif kind == 'resume':
        if data['run_state'] not in ('paused', 'idle') or not plan(data):
            raise relay.Conflict('There is no paused plan to resume')
        data['run_state'] = 'running'
    else:
        data['close_reason'] = relay.text(reason, 'reason')
        data['run_state'] = 'closing'
        data['queued_plan'] = None
    event(data, f'paxton.{kind}', reason=reason)
    if kind != 'pause':
        queue(data, 'fox', f'Paxton requested {kind}. Read status; respect the run controls.')
    settle(project, data)
    return {'run_state': data['run_state']}


_BRIEF_DROPS = ('brief', 'rounds', 'launch_identity', 'goal', 'acceptance', 'checked', 'selection')
_ANSWERED_KEEPS = ('id', 'plan', 'action', 'owner_only', 'score', 'answer', 'answered_by', 'answered_at')


def _brief_worker(worker):
    """Summarize a finished Worker while retaining retry notes and the latest report."""
    rounds = worker.get('rounds') or []
    last = rounds[-1] if rounds else {}
    return {**{k: v for k, v in worker.items() if k not in _BRIEF_DROPS}, 'rounds_count': len(rounds),
            'last_summary': last.get('summary'), 'last_artifact': last.get('artifact')}


def overview(project, data, here=None, identity=None, history=False):
    """Summarize current work or include all Workers and decisions for history."""
    role = next((r for r, entry in data['roles'].items()
                 if here and here[:2] == (entry.get('session'), project.name)), None)
    current = data.get('current_plan')
    unfinished = {i for i, a in actions(plan(data)).items() if a.get('status') != 'done'}
    all_workers = list(data['workers'].values())
    all_questions = list(data['questions'].values())
    if history:
        workers, questions = all_workers, all_questions
    else:
        active_questions = [q for q in all_questions if not q.get('superseded')]
        open_questions = {q['id'] for q in active_questions if not q.get('answer')}
        workers = [w if w['status'] == 'open' else _brief_worker(w) for w in all_workers
                   if w['status'] == 'open' or (current and w.get('plan') == current and w.get('action') in unfinished)
                   or w.get('question') in open_questions]
        questions = [q if not q.get('answer') else {k: q.get(k) for k in _ANSWERED_KEEPS}
                     for q in active_questions if not q.get('answer') or (current and q.get('plan') == current)]
    result = {'project': project.name, 'folder': str(project.dir), 'current_role': role,
              'roles': {r: {**project.settings[r], **data['roles'].get(r, {}), 'effective_model': project.settings[r].get('model') or 'Configured default'} for r in relay.ROLE_NAMES},
              'run_state': data['run_state'], 'settings': settings(project), 'plan': plan(data), 'queued_plan': data.get('queued_plan'),
              'open_workers': len(open_workers(data, 'fox')), 'open_consultations': len(open_workers(data, 'paxton')), 'tasks': workers, 'decisions': questions,
              'waiting_reports': [w['id'] for w in open_workers(data) if w['rounds'][-1].get('reported_at')],
              'eligible': eligible(data), 'history_only': bool(data.get('legacy'))}
    if not history:
        result['history_omitted'] = {'tasks': len(all_workers) - len(workers), 'decisions': len(all_questions) - len(questions),
                                     'see': 'status ID for one record in full; status --history for every plan'}
    if identity:
        found = actions(plan(data)).get(identity) or data['questions'].get(identity) or data['workers'].get(identity)
        if not found:
            raise relay.Conflict(f'No current action, question or Worker {identity}')
        result['record'] = found
        # Action IDs repeat across plans.
        result['workers'] = [w for w in all_workers
                             if (w.get('action') == identity and w.get('plan') == current)
                             or w.get('question') == identity or w['id'] == identity]
    result['discussion'] = {
        'current': f'track/{current[1:]}/{DISCUSSION}' if current else None,
        'next_direction': f'track/{next_generation(project, data)}/{DISCUSSION}'}
    result['next'] = ('End this turn; the helper will continue Fox.' if data.get('clear_requested') else
                      f'Review {result["waiting_reports"]}; execute eligible actions {result["eligible"]}; pursue unresolved questions.')
    return result


def render(project, data):
    for pid, p in data['plans'].items():
        folder = project.dir / 'track' / pid[1:]
        folder.mkdir(parents=True, exist_ok=True)
        role_instructions.discussion(folder)
        write_text(folder / 'DIRECTION.md', f'# {pid}\n\n## Direction\n\n{p["direction"]}\n')
        lines = [f'# {pid} plan\n']
        for m in p['milestones']:
            lines.append(f'\n## {m["id"]}: {m["title"]}\n')
            for a in m['actions']:
                lines.append(f'\n### {a["id"]}: {a["title"]} [{a["status"]}]\n\n{a["goal"]}\n')
                lines.extend(f'- {c}\n' for c in a['acceptance'])
        write_text(folder / 'PLAN.md', ''.join(lines))
        write_text(folder / 'EXECUTIONS.md', '\n\n'.join(
            f'## {w["id"]} {w["action"]}\n\n```json\n{json.dumps(w, indent=2)}\n```'
            for w in data['workers'].values() if w['plan'] == pid))


def write_text(path, text):
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
