"""Replay committed task projections and reconcile runtime delivery."""

from __future__ import annotations

import hashlib

from agentop import agentclis, conversation, ops, projects, registry
from agentop.plugins.projects import pursuit, track, wake
from agentop.results import OpsError
from agentop.tmux import PasteError, Session

from . import plans, relay


def project_task(project, data, task):
    event = task['relay_event']
    eid, kind = event['id'], event['kind']
    if not any(row.get('relay_event') == eid for row in track.task_log(project)):
        track.log_task(project, task, kind, relay_event=eid)
    track.write_task_entry(project, task)
    track.refresh_action(project, task, pursuit.open_tasks(project), kind)
    if not any(row.get('relay_event') == eid for row in pursuit.events(project)):
        pursuit.log(project, f'task.{kind}', task=task['id'], session=task['session'], tool=task['tool'],
                    round=len(task['rounds']) - (kind == 'reject'), rounds=len(task['rounds']),
                    blocked=task['rounds'][-1].get('blocked', False), relay_event=eid)
    data['projected_tasks'][task['id']] = eid


def queue(data, event_id, kind, target, text=None, **fields):
    data['deliveries'].setdefault(event_id, {'event_id': event_id, 'kind': kind, 'target': target,
                                            'text': text, 'delivery_state': 'queued', **fields})


def prompt_seen(session, marker):
    row = registry.load()['sessions'].get(session, {})
    agent = agentclis.get_agent(row.get('tool') or '')
    if agent is None:
        return False
    current = agent.conversation_id(row.get('pid'))
    for sid in dict.fromkeys((current, row.get('agent_session_id'))):
        if not sid:
            continue
        _, files = agent.transcript_files(sid)
        for path in files:
            if any(m.role == 'user' and marker in m.text.splitlines()
                   for m in (conversation.read(agent, path) or ())):
                return True
    return False


def pane_for(session):
    row = registry.load()['sessions'].get(session, {})
    return wake.pane_of({**row, 'id': session, 'tmux': {'session': session}})


def safe_to_type(session):
    pane = pane_for(session)
    return wake.session_blocker(pane) if pane else 'Session status is unavailable'


def _deliver(project, data, item, target, live):
    from agentop.cli import deliver

    eid = item['event_id']
    marker = f'[Project Relay delivery {eid}]'
    state = item['delivery_state']
    prior = item.get('attempted_session')
    fox_start = item['kind'] == 'start'
    role_signal = item['kind'] in ('report', 'decision', 'start', 'instruction', 'resume')
    fox = data['roles'].get('fox', {})
    if fox_start and not fox.get('ready'):
        item['error'] = 'Fox startup is pending or uncertain'
        return
    if target in live and prompt_seen(target, marker):
        item.update(delivery_state='confirmed', error=None)
        if fox_start:
            fox['oriented'] = True
        return
    if prior and prior != target and role_signal:
        state = 'queued'
        item.update(delivery_state=state, attempted_session=None)
    if state in ('unknown', 'sending'):
        item['delivery_state'] = 'unknown'
        item.setdefault('error', 'Prompt submission is unverified; inspect the session before retrying')
        return
    first_brief = item['kind'] == 'brief' and item['round'] == 1
    first_fox = fox_start and not fox.get('oriented')
    if first_brief and not item.get('launched'):
        if target not in live:
            if item.get('launch_started'):
                item.update(delivery_state='unknown', error='Worker launch was interrupted; inspect it before retrying')
                return
            task = next(t for t in pursuit.load_tasks(project) if t['id'] == item['task_id'])
            params = relay.start_params(task)
            if task['dispatch']['no_remote_control']:
                params['remote_control'] = False
            if not relay.enabled():
                return
            item['launch_started'] = True
            relay.save(project, data)
            ops.start(task['tool'], task['cwd'], task['session'], params, name=target, project=project)
        elif registry.load()['sessions'].get(target, {}).get('status') != 'running':
            item.update(delivery_state='unknown', error='Worker session exists with uncertain launch state')
            return
        item['launched'] = True
    elif target not in live:
        item['error'] = 'Fox is offline' if role_signal else 'Worker is offline'
        return
    elif not first_fox or item.get('retried'):
        reason = safe_to_type(target)
        if reason:
            item['error'] = reason
            return
    if not relay.enabled():
        return
    item.update(delivery_state='sending', attempted_session=target, error=None)
    relay.save(project, data)
    prompt = f"{marker}\n{item['text']}"
    if (first_brief or first_fox) and not item.get('retried'):
        ops.first_prompt(target, prompt, project)
    else:
        deliver(target, prompt, project)
    if fox_start:
        fox['oriented'] = True
    confirmed = prompt_seen(target, marker)
    item.update(delivery_state='confirmed' if confirmed else 'unknown',
                error=None if confirmed else 'Prompt submission is unverified; inspect the session before retrying')


def _clear(project, data, item, target, live):
    if target not in live:
        item['error'] = 'Fox is offline'
        if item.get('attempted_session'):
            item['delivery_state'] = 'unknown'
        return
    pane = pane_for(target)
    if pane is None:
        return
    prior = item.get('attempted_session')
    if prior and prior != target and data['roles']['fox'].get('ready'):
        item.update(delivery_state='superseded', error=None)
        return
    if prior:
        now = pane.conversation()
        changed = prior == target and now and item.get('conversation') and now != item['conversation']
        screen = pane.screen()
        screen_cleared = (prior == target and wake.known(pane.status()) and pane.agent.cleared(screen)
                          and hashlib.sha256(screen.encode()).hexdigest() != item.get('screen_hash'))
        if not (changed or screen_cleared):
            item.update(delivery_state='unknown', error='Fox clear could not be verified; inspect the saved checkpoint')
            return
        proof = 'observed cleared context'
    else:
        status = wake.known(pane.status())
        checkpoint = data['checkpoint']
        if not status or status.state != 'done' or status.since < checkpoint['at']:
            item['error'] = 'Awaiting a verified Fox turn end after the checkpoint'
            return
        reason = wake.session_blocker(pane)
        if reason:
            item['error'] = reason
            return
        if not relay.enabled():
            return
        item.update(delivery_state='sending', attempted_session=target, conversation=pane.conversation(),
                    screen_hash=hashlib.sha256(pane.screen().encode()).hexdigest())
        relay.save(project, data)
        proof = wake.clear(pane)
        if not proof:
            item.update(delivery_state='unknown', error='Fox clear could not be verified; inspect the saved checkpoint')
            return
    item.update(delivery_state='confirmed', proof=proof, error=None)
    if data['run_state'] not in ('complete', 'closed') and data['checkpoint']['kind'] == 'waiting':
        queue(data, f"{item['event_id']}:resume", 'resume', 'fox',
              'Run `agentop project-relay status --json` and resume from the saved checkpoint and pending work.')


def _checkpoint(project, data):
    cp = data.get('checkpoint')
    if not cp or cp.get('projected'):
        return
    pursuit.write_next(project, cp['kind'], cp['next'])
    if not any(row.get('relay_event') == cp['checkpoint_id'] for row in pursuit.events(project)):
        pursuit.log(project, 'yield', type=cp['kind'], relay_event=cp['checkpoint_id'],
                    **{key: cp[key] for key in ('action', 'question', 'recommend', 'default') if key in cp})
    cp['projected'] = True
    data['checkpoints'][cp['checkpoint_id']] = cp
    if cp['kind'] != 'waiting' and cp.get('ping', True):
        eid = f"{cp['checkpoint_id']}:ping"
        data['inbox'][eid] = {'event_id': eid, 'kind': cp['kind'], 'revision': cp['revision'],
                              'checkpoint_id': cp['checkpoint_id'], 'question_id': cp.get('question_id'),
                              'at': cp['at'], 'read': False}
    if cp['clear']:
        queue(data, f"{cp['checkpoint_id']}:clear", 'clear', 'fox')
    relay.save(project, data)


def _record(project, data):
    record = data.get('pending_record')
    if not record:
        return
    kind = record['kind']
    if kind == 'milestone.close':
        mid, _ = track.parse_ref(project, record['ref'], False)
        if track.find_milestone(track.load_plan(project), mid)['status'] != 'done':
            track.close_milestone(project, record['ref'], record['text'])
    elif kind == 'note':
        track.add_note(project, record['ref'], record['text'], entry_id=f"relay-{record['id']}")
        if record['done']:
            track.set_action(project, record['ref'], 'done')
    elif kind == 'review':
        path = projects.folder(project) / record['path']
        path.parent.mkdir(exist_ok=True)
        track._sole_write(path, record['text'])
        if not any(row.get('relay_event') == record['id'] for row in pursuit.events(project)):
            pursuit.log(project, 'review', path=str(path), relay_event=record['id'])
    data.pop('pending_record')
    relay.save(project, data)


def records(project, data):
    _record(project, data)
    tasks = pursuit.load_tasks(project, strict=True)
    for task in tasks:
        event = task.get('relay_event')
        if event and data['projected_tasks'].get(task['id']) != event['id']:
            project_task(project, data, task)
    if data['run_state'] == 'closed' and ' closed by Fox' not in (track.closed_state(project) or ''):
        track.mark(project, 'closed', 'Fox', data.get('close_reason', ''))
    _checkpoint(project, data)
    if not data.get('pending_task'):
        plans.adopt(project, data)


def reconcile(project, data):
    records(project, data)
    live = Session.list_all()
    if live is None:
        return
    tasks = {task['id']: task for task in pursuit.load_tasks(project)}
    deliveries = sorted(data['deliveries'].values(), key=lambda row: row['kind'] != 'clear')
    for item in deliveries:
        if not relay.enabled():
            break
        if item['delivery_state'] in ('confirmed', 'superseded'):
            continue
        kind = item['kind']
        target = item['target']
        if target in relay.ROLE_NAMES:
            target = data['roles'].get(target, {}).get('session')
        task = tasks.get(item.get('task_id'))
        if task and kind == 'brief' and (task['status'] != 'open' or len(task['rounds']) != item['round']):
            item.update(delivery_state='superseded', error=None)
            continue
        if task and kind == 'brief' and task['rounds'][item['round'] - 1].get('reported_at'):
            item.update(delivery_state='confirmed', error=None)
            continue
        if task and kind == 'report' and (task['status'] != 'open' or len(task['rounds']) != item['round']):
            item.update(delivery_state='confirmed', proof='Fox recorded a decision', error=None)
            continue
        try:
            if kind == 'stop':
                if target in live:
                    ops.stop(target)
                item.update(delivery_state='confirmed', error=None)
            elif kind == 'clear':
                _clear(project, data, item, target, live)
            elif data['run_state'] != 'closed' and not _brief_held(data, item, task):
                clearing = any(d['kind'] == 'clear' and d['delivery_state'] in ('queued', 'sending', 'unknown')
                               for d in data['deliveries'].values())
                if item['target'] != 'fox' or not clearing:
                    _deliver(project, data, item, target, live)
        except (OSError, OpsError, PasteError) as exc:
            item.update(delivery_state='unknown', error=str(exc))
    if data['run_state'] == 'closed' and relay.enabled():
        for role in relay.ROLE_NAMES:
            session = data['roles'].get(role, {}).get('session')
            if session in live:
                try:
                    if not safe_to_type(session):
                        ops.stop(session)
                except (OSError, OpsError, PasteError):
                    continue
    relay.save(project, data)
    plans.adopt(project, data)


def _brief_held(data, item, task):
    if item['kind'] != 'brief':
        return False
    queued = data['plans'].get(data.get('queued_revision'), {})
    held = (data['run_state'] == 'closing' or
            (item['round'] == 1 and not item.get('launch_started') and data['run_state'] != 'running') or
            (task['action'] in queued.get('affected_actions', ()) and
             (queued.get('stop_affected') or not item.get('launch_started'))))
    if held and item['delivery_state'] == 'queued':
        item['error'] = 'Dispatch held by a run instruction or plan revision; Fox can resolve the task'
    return held
