"""Fox completion checkpoints and optional context clearing under the Relay lock."""

from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import dataclass

import psutil

from agentop import agentclis, projects
from agentop.agent_instance import foreground as _foreground
from agentop.agentclis.base import TypingBusy, recent_owner_input, typing
from agentop.plugins.projects import pursuit, track, wake
from agentop.prompt import UNSAFE_CONTROL
from agentop.tmux import PasteError, PromptDeferred, PromptPane

from . import metrics, plans, relay, workers

LIMIT = 6
SIGNALS_IGNORED = {('Notification', 'idle_prompt')}
BROWSER_INPUT_SETTLE = 1.0
CLEAR_WAIT = 30.0
CLEAR_OBSERVE = 3.0


def _short(text, limit=480):
    return ' '.join(UNSAFE_CONTROL.sub('', text or '').split())[:limit]


def _listed(values):
    return {'count': len(values), 'first': values[:LIMIT]}


def scheduled(item):
    return item['kind'] == 'boundary' and item.get('clear_request') and item['clear_state'] in ('pending', 'sending')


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
        agent = agentclis.get_agent(identity['tool']) if identity else None
        pane = wake.Pane(agent, session, identity['agent_pid'], session) if agent else None
        conversation = _conversation(pane, _hooks(pane)) if pane else None
    except (OSError, ValueError, psutil.Error, subprocess.SubprocessError):
        conversation = None
    return {'session': session, 'identity': identity, 'at': time.time(),
            'configured_model': relay.selected(projects.get(project), 'fox').get('model'),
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
            'clear_state': 'skipped', 'restore_state': 'skipped', 'created_at': event['at'],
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
    metrics.action(data, item, origin['at'], 'action_completed')
    item['checkpoint_saved_at'] = time.time()
    return eid


def _action_ref(data, revision, action):
    criteria = plans.actions(data['plans'].get(revision)).get(action, {}).get('acceptance', ())
    return {'revision': revision, 'action': action, 'criteria_count': len(criteria)}


def _fox_events(data):
    return [row for row in data['deliveries'].values()
            if row['target'] == 'fox' and row['kind'] in ('report', 'decision', 'start', 'instruction')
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
              'pending_events': _listed([d['event_id'] for d in _fox_events(data)]), 'next': next_step}
    if item:
        cleanup = data['deliveries'].get(item['outcome'].get('cleanup_id'))
        result.update(reset_id=item['event_id'], completion_checkpoint_id=item['checkpoint_id'],
                      completion=_action_ref(data, item['revision'], item['action']),
                      verified_outcome=item['outcome'], worker_cleanup=workers.summary(cleanup) if cleanup else None)
    return result


def request_clear(project, data, checkpoint):
    item = latest(data)
    if (not item or item['outcome']['event_id'] not in checkpoint['events'] or item.get('clear_request')
            or item['clear_state'] != 'skipped' or item['restore_state'] != 'skipped'
            or item.get('clear_at') or item.get('restore_at')):
        return None
    origin = anchor(project, data)
    item['clear_request'] = {'checkpoint_id': checkpoint['checkpoint_id'], 'origin': origin,
                             'at': checkpoint['at'], 'revision': checkpoint['revision']}
    item['head'] = head(project, data, item)
    if origin['conversation'] and origin['identity'] and all(
        origin[key] == item['origin'][key] for key in ('session', 'identity', 'conversation')
    ):
        item.update(clear_state='pending', delivery_state='queued')
    else:
        item['error'] = 'The completed action Fox process or conversation cannot be verified'
    return item['event_id']


@dataclass
class Target:
    pane: wake.Pane
    terminal: PromptPane

    def hooks(self):
        return _hooks(self.pane)

    def conversation(self, hooks):
        return _conversation(self.pane, hooks)


def target(project, data, item):
    origin = item['clear_request']['origin']
    session = origin['session']
    identity = workers.managed_identity(project, session)
    if data['roles'].get('fox', {}).get('session') != session or not identity or identity != origin['identity']:
        return None
    agent = agentclis.get_agent(identity['tool'])
    if agent is None or agent.name not in ('claude', 'codex') or agent.prompt_mark is None:
        return None
    try:
        process = psutil.Process(identity['agent_pid'])
        if process.create_time() != identity['agent_started']:
            return None
        terminal = PromptPane.active(session, lambda: _foreground(process), detached=False)
        if terminal is None or terminal.pane_pid not in {process.pid, *(parent.pid for parent in process.parents())}:
            return None
        if not terminal.live():
            return None
    except (OSError, psutil.Error, subprocess.SubprocessError):
        return None
    return Target(wake.Pane(agent, session, process.pid, session), terminal)


def _prepare(target):
    status = wake.known(target.pane.status())
    if status is None:
        return 'Fox status cannot be verified'
    if status.state in ('working', 'input'):
        return 'Fox is generating or waiting for input'
    screen = target.terminal.screen(escapes=True)
    if target.pane.agent.draft(screen) is not False:
        return 'Fox has a draft or its empty prompt cannot be verified'
    return None


def _digest(screen):
    return hashlib.sha256(screen.encode()).hexdigest()


def _skip(item, reason):
    item.update(clear_state='skipped', delivery_state='superseded', error=reason)


def _uncertain_in_conversation(data, item):
    origin = item['clear_request']['origin']
    for row in data['deliveries'].values():
        if row is item:
            continue
        if row['kind'] in ('clear', 'resume'):
            if (row.get('attempted_session') == origin['session']
                    and row['delivery_state'] not in ('confirmed', 'superseded')):
                return True
        elif row['kind'] == 'boundary':
            clear_unverified = row.get('clear_state') in ('unknown', 'sending') or (
                row.get('clear_at') and row.get('clear_state') != 'confirmed')
            restore_unverified = row.get('restore_state') in ('unknown', 'sending') or (
                row.get('restore_at') and row.get('restore_state') != 'confirmed')
            if clear_unverified or restore_unverified:
                prior = row.get('post_conversation') or row.get('pre_conversation') or row['origin'].get('conversation')
                if prior == origin['conversation'] or (not prior and row['origin']['session'] == origin['session']):
                    return True
    return False


def _clear(project, data, item, current):
    request = item['clear_request']
    hooks = current.hooks()
    conversation = current.conversation(hooks)
    recent = [row for row in hooks if row['at'] > request['at']]
    if conversation != request['origin']['conversation'] or any(row['event'] in wake.NEWER for row in recent):
        _skip(item, 'Fox changed conversations or began a newer turn')
        return
    if current.pane.agent.draft(current.terminal.screen(escapes=True)) is not False:
        _skip(item, 'Fox has a draft or its empty prompt cannot be verified')
        return
    if not recent or recent[-1]['event'] != 'Stop' or time.time() - recent[-1]['at'] < wake.AFTER_STOP_SECONDS:
        return
    if recent[-1].get('conversation') not in (None, conversation):
        _skip(item, 'Fox Stop is for another conversation')
        return
    if reason := _prepare(current):
        _skip(item, reason)
        return
    screen = current.terminal.screen()
    if not screen or current.pane.agent.cleared(screen):
        _skip(item, 'Fox does not show a verifiable pre-clear conversation')
        return
    if recent_owner_input(current.pane.sid, BROWSER_INPUT_SETTLE):
        _skip(item, 'Recent owner terminal input is still settling')
        return
    terminal = current.terminal.for_relay(current.pane.tmux)
    stop = recent[-1]['at']
    item.update(pre_conversation=conversation, pre_screen=_digest(screen), stop_at=stop, clear_at=time.time(),
                clear_state='sending', delivery_state='sending', error=None,
                pane_identity=_terminal_identity(current))
    turn_start = next((row['at'] for row in reversed(hooks) if row['at'] < stop
                       and row['event'] == 'UserPromptSubmit' and row.get('conversation') == conversation), None)
    metrics.action(data, item, item['clear_at'], 'pre_clear', turn_start=turn_start)
    relay.save(project, data)
    if (not relay.enabled() or current.hooks() != hooks or current.conversation(hooks) != conversation
            or _prepare(current) or current.terminal.screen() != screen):
        _skip(item, 'Fox changed before clear submission')
        return
    terminal.clear_context()
    # Keep browser writes serialized while the tool consumes /clear.
    deadline = time.monotonic() + CLEAR_OBSERVE
    while True:
        if _observe_clear(item, current):
            return
        if not terminal.browser_attached or time.monotonic() >= deadline:
            break
        time.sleep(wake.POLL_SECONDS)
    item.update(clear_state='unknown', delivery_state='unknown',
                error='Fox clear is unverified; submission will not be repeated')


def _observe_clear(item, current):
    hooks = current.hooks()
    later = [row for row in hooks if row['at'] >= item['clear_at']]
    screen = current.terminal.screen()
    conversation = current.conversation(hooks)
    fresh = bool(screen and _digest(screen) != item['pre_screen'] and current.pane.agent.cleared(screen))
    rollover = bool(conversation and conversation != item['pre_conversation'])
    hook_clear = bool(later and later[-1].get('source') == 'clear')
    if later and (len(later) != 1 or later[0]['event'] != 'SessionStart' or later[0].get('source') not in (None, 'clear')):
        return False
    if not (rollover or (fresh and (hook_clear or current.pane.agent.name == 'codex'))):
        return False
    item.update(clear_state='confirmed', delivery_state='confirmed', error=None, clear_verified_at=time.time(),
                post_conversation=conversation if rollover else None,
                post_screen=_digest(screen), post_session_start=later[-1]['at'] if later else None,
                clear_proof='conversation rollover on the pinned Fox process' if rollover
                else 'SessionStart(clear) and fresh prompt screen' if hook_clear
                else 'fresh Codex banner, no prior prompts and no thread footer')
    return True


def _terminal_identity(current):
    terminal = current.terminal
    return [terminal.server_pid, terminal.id, terminal.pane_pid]


def reconcile(project, data, live):
    if live is not None:
        reconcile_metrics(project, data, live)
    items = [item for item in data['deliveries'].values() if scheduled(item)]
    for item in items:
        request = item['clear_request']
        if item['clear_state'] == 'sending':
            item.update(clear_state='unknown', delivery_state='unknown',
                        error='Fox clear was interrupted; submission will not be repeated')
        elif (time.time() > request['at'] + CLEAR_WAIT or
              data.get('checkpoint', {}).get('checkpoint_id') != request['checkpoint_id'] or
              not data['events'] or data['events'][-1]['event_id'] != request['checkpoint_id'] or
              request['revision'] != (data['executing_revision'] or data.get('track_revision')) or
              data['run_state'] not in ('running', 'complete') or _fox_events(data)):
            _skip(item, 'The opportunity for optional clearing passed')
        elif live is None:
            _skip(item, 'The tmux inventory is unavailable')
        elif _uncertain_in_conversation(data, item):
            _skip(item, 'An earlier context write on this Fox conversation is unverified')
        else:
            session = request['origin']['session']
            try:
                with typing(session, wait=False):
                    current = target(project, data, item) if session in live else None
                    if current is None:
                        _skip(item, 'The checkpoint Fox process is offline, replaced, unsupported or unverifiable')
                    else:
                        _clear(project, data, item, current)
            except TypingBusy:
                _skip(item, 'Fox terminal input is in progress')
            except PromptDeferred as exc:
                _skip(item, str(exc))
            except (OSError, ValueError, PasteError, psutil.Error, subprocess.SubprocessError) as exc:
                if item['clear_state'] == 'sending':
                    item.update(clear_state='unknown', delivery_state='unknown', error=str(exc))
                else:
                    _skip(item, str(exc))
    if items:
        relay.save(project, data)


def reconcile_metrics(project, data, live):
    changed = False
    for item in data['deliveries'].values():
        if not metrics.awaiting(data, item):
            continue
        origin = item['origin']
        identity = origin.get('identity') or {}
        session = origin['session']
        agent = agentclis.get_agent(identity.get('tool'))
        hooks = _hooks(wake.Pane(agent, session, identity.get('agent_pid'), session)) if agent else []
        live_identity = workers.managed_identity(project, session)
        if live_identity and live_identity != identity:
            hooks = [row for row in hooks if row['at'] < live_identity['agent_started']]
        pinned = (session in live and data['roles'].get('fox', {}).get('session') == session
                  and live_identity == identity)
        if metrics.recovery(data, item, hooks, current=pinned, now=time.time()):
            changed = True
    if changed:
        relay.save(project, data)
