"""Fox completion checkpoints and optional context clearing under the Relay lock."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass

import psutil

from agentop import harnesses
from agentop.core import Projects
from agentop.core.harness import TypingBusy, recent_owner_input, typing
from agentop.core.session import foreground as _foreground
from agentop.core.tmux import PasteError, PromptPane
from agentop.plugins.projects import pursuit, track, wake
from agentop.prompt import UNSAFE_CONTROL

from . import metrics, plans, relay, workers

LIMIT = 6
SIGNALS_IGNORED = {('Notification', 'idle_prompt')}
BROWSER_INPUT_SETTLE = 1.0
CLEAR_WAIT = 120.0


def _short(text, limit=480):
    return ' '.join(UNSAFE_CONTROL.sub('', text or '').split())[:limit]


def _listed(values):
    return {'count': len(values), 'first': values[:LIMIT]}


def _hooks(pane):
    return [row for row in wake.hook_events(pane) or ()
            if row.get('tool') == pane.agent.name and isinstance(row.get('at'), (float, int))
            and (row.get('event'), row.get('kind')) not in SIGNALS_IGNORED]


def _conversation(pane, hooks):
    return pane.conversation() or next((row['conversation'] for row in reversed(hooks) if row.get('conversation')), None)


def anchor(project, data):
    session = data['roles']['fox']['session']
    identity = None
    try:
        identity = workers.managed_identity(project, session)
        agent = harnesses.get_agent(identity['tool']) if identity else None
        pane = wake.Pane(agent, session, identity['agent_pid'], session) if agent else None
        conversation = _conversation(pane, _hooks(pane)) if pane else None
    except (OSError, ValueError, psutil.Error, subprocess.SubprocessError):
        conversation = None
    return {'session': session, 'identity': identity, 'at': time.time(),
            'configured_model': relay.selected(Projects.get(project), 'fox').get('model'),
            'conversation': conversation}


def reset_id(revision, action):
    return f'B-{revision}-{action}'


def record(project, data, event, origin, *, task=None):
    revision, action = event['revision'], event['action']
    eid = reset_id(revision, action)
    if eid in data['deliveries']:
        return eid
    evidence = ({path: event.get('evidence_sha256', {}).get(path) for path in event.get('evidence', [])}
                if task is None else {task['artifact']: event.get('artifact_sha256')})
    generation = plans.generation(revision)
    milestone = int(action.split('A')[0][1:])
    item = {'event_id': eid, 'kind': 'boundary', 'target': 'fox', 'delivery_state': 'superseded',
            'created_at': event['at'], 'pursue': True,
            'checkpoint_id': f'C-{eid}', 'revision': revision, 'action': action, 'origin': origin,
            'approved_at_completion': data['approved_revision'], 'executing_at_completion': data['executing_revision'],
            'outcome': {'event_id': event['event_id'], 'trigger': event['kind'],
                        'rationale': _short(event.get('checked') or event.get('text')),
                        'report_summary': _short(task['rounds'][-1].get('summary')) if task else None,
                        'task_id': event.get('task_id'), 'report_id': event.get('report_id'),
                        'cleanup_id': event.get('cleanup_id'),
                        'artifacts': _listed([{'path': _short(path, 240), 'sha256': digest} for path, digest in evidence.items()]),
                        'execution_record': str(track.execution_path(project, generation, milestone))}}
    item['head'] = head(project, data, item)
    data['deliveries'][eid] = item
    metrics.action(data, item)
    data.pop('clear_after', None)
    if origin['identity'] and origin['conversation']:
        data['clear_after'] = eid
    item['checkpoint_saved_at'] = time.time()
    return eid


def _action_ref(data, revision, action):
    criteria = plans.actions(data['plans'].get(revision)).get(action, {}).get('acceptance', ())
    return {'revision': revision, 'action': action, 'criteria_count': len(criteria)}


def fox_events(data):
    return [row for row in data['deliveries'].values()
            if row['target'] == 'fox' and row['kind'] in ('report', 'decision', 'start', 'instruction', 'continuation')
            and row['delivery_state'] not in ('confirmed', 'superseded')]


def latest(data):
    return max((item for item in data['deliveries'].values() if item['kind'] == 'boundary'),
               key=lambda item: item['created_at'], default=None)


def head(project, data, item=None):
    from . import workflow

    revision = data['executing_revision']
    active = plans.actions(data['plans'].get(revision))
    milestones = track.load_plan(project)['milestones'] if active else ()
    track_actions = {track.action_ref(a): a for m in milestones for a in m['actions']}
    tasks = pursuit.open_tasks(project)
    reports = [rid for task in tasks if (rid := workflow.report_id(task))]
    decisions = [q for q in data['decisions'].values() if not (q.get('answer') or q.get('superseded'))]
    queued = data['plans'].get(data.get('queued_revision'), {})
    state = data['run_state']
    candidate = next((aid for aid, a in active.items()
                      if track_actions.get(aid, {}).get('status') == 'planned'
                      and all(track_actions.get(dep, {}).get('status') == 'done' for dep in a.get('depends_on', ()))
                      and queued.get('change') != 'direction' and aid not in queued.get('affected_actions', ())
                      and all(q['action'] not in (None, aid) for q in decisions)), None) if state == 'running' else None
    checkpoint = data.get('checkpoint', {})
    current = (checkpoint and checkpoint.get('revision') == (revision or data.get('track_revision'))
               and (not item or checkpoint.get('at', 0) >= item['created_at']))
    last_event = data['events'][-1] if data['events'] else {}
    use_next = current and state != 'idle' and last_event.get('event_id') == checkpoint['checkpoint_id']
    if reports:
        next_step = 'Inspect the pending Worker reports and decide them against the recorded criteria.'
    elif use_next:
        next_step = _short(checkpoint['next'])
    elif state == 'closing':
        next_step = 'Drain open tasks and record the close checkpoint.'
    elif state != 'running':
        next_step = 'Follow the recorded run controls and owner decisions.'
    elif candidate:
        next_step = f'Check the current approved criteria and dependencies for {candidate}, then dispatch it if eligible.'
    elif tasks or decisions or queued:
        next_step = 'Inspect open tasks, owner decisions and queued revisions.'
    else:
        next_step = 'Check milestone closure, record the run review and yield done if the run is complete.'
    result = {**workflow.revisions(project, data), 'run_state': state,
              'checkpoint_id': checkpoint.get('checkpoint_id') if current else None,
              'next_action': _action_ref(data, revision, candidate) if candidate else None,
              'concerns': _short(checkpoint.get('concerns') or checkpoint.get('need') or checkpoint.get('question')) if current else '',
              'fox_checkpoint': checkpoint.get('checkpoint_id') if current else None,
              'open_tasks': _listed([task['id'] for task in tasks]), 'pending_reports': _listed(reports),
              'open_decisions': _listed([q['question_id'] for q in decisions]),
              'pending_events': _listed([d['event_id'] for d in fox_events(data)]), 'next': next_step}
    if item:
        cleanup = data['deliveries'].get(item['outcome'].get('cleanup_id'))
        result.update(reset_id=item['event_id'], completion_checkpoint_id=item['checkpoint_id'],
                      completion=_action_ref(data, item['revision'], item['action']),
                      verified_outcome=item['outcome'], worker_cleanup=workers.summary(cleanup) if cleanup else None)
    return result


@dataclass
class Target:
    pane: wake.Pane
    terminal: PromptPane


def target(project, data, origin):
    session = origin['session']
    if data['roles'].get('fox', {}).get('session') != session:
        return None
    identity = workers.managed_identity(project, session)
    if not identity or identity != origin['identity']:
        return None
    agent = harnesses.get_agent(identity['tool'])
    if not agent or not agent.clear_command:
        return None
    process = psutil.Process(identity['agent_pid'])
    if process.create_time() != identity['agent_started']:
        return None
    terminal = PromptPane.active(session, lambda: _foreground(process))
    if terminal is None or terminal.pane_pid not in {process.pid, *(parent.pid for parent in process.parents())}:
        return None
    if not terminal.live():
        return None
    return Target(wake.Pane(agent, session, process.pid, session), terminal)


def _safe(current, hooks, origin):
    pane = current.pane
    status = wake.known(pane.status())
    return (status is not None and status.state == 'idle'
            and _hooks(pane) == hooks and _conversation(pane, hooks) == origin['conversation']
            and not recent_owner_input(pane.sid, BROWSER_INPUT_SETTLE)
            and pane.agent.draft(current.terminal.screen(escapes=True)) is False)


def try_clear(project, data, live):
    eid = data.get('clear_after')
    if not eid:
        return
    item = data['deliveries'][eid]
    origin = item['origin']
    session = origin['session']
    if (item['revision'] != (data['executing_revision'] or data.get('track_revision'))
            or data['run_state'] not in ('running', 'complete')
            or time.time() > origin['at'] + CLEAR_WAIT):
        data.pop('clear_after')
        return
    if live is None or session not in live:
        return
    try:
        with typing(session, wait=False):
            current = target(project, data, origin)
            if current is not None:
                hooks = _hooks(current.pane)
                recent = [row for row in hooks if row['at'] > origin['at']]
                if not any(row['event'] in wake.NEWER for row in recent):
                    if not recent or recent[-1]['event'] != 'Stop':
                        return
                    stop = recent[-1]
                    delay = stop['at'] + current.pane.agent.turn_end_settle - time.time()
                    if delay > 0:
                        time.sleep(min(delay, current.pane.agent.turn_end_settle))
                    if stop.get('conversation') in (None, origin['conversation']) and _safe(current, hooks, origin):
                        terminal = current.terminal.for_relay(session)
                        item['head'] = head(project, data, item)
                        data.pop('clear_after')
                        relay.save(project, data)
                        if relay.enabled() and _safe(current, hooks, origin):
                            current.pane.agent.clear_pane(terminal)
    except (TypingBusy, OSError, ValueError, PasteError, psutil.Error, subprocess.SubprocessError):
        pass
    data.pop('clear_after', None)
