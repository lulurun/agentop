"""Fox action completion, context reset and restoration under the Relay lock."""

from __future__ import annotations

import hashlib
import json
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
BROWSER_CLEAR_WAIT = 3.0


def _short(text, limit=480):
    return ' '.join(UNSAFE_CONTROL.sub('', text or '').split())[:limit]


def _listed(values):
    return {'count': len(values), 'first': values[:LIMIT]}


def pending(data):
    return next((row for row in data['deliveries'].values()
                 if row['kind'] == 'boundary' and row['delivery_state'] not in ('confirmed', 'superseded')), None)


def legacy_uncertain(data):
    return any(row['kind'] == 'clear' and row.get('attempted_session')
               and row['delivery_state'] not in ('confirmed', 'superseded') for row in data['deliveries'].values())


def require_restored(data):
    if legacy_uncertain(data):
        raise relay.Conflict('An earlier Fox clear is unverified. Inspect its delivery in status')
    if item := pending(data):
        raise relay.Conflict(f"Fox action boundary {item['event_id']} is pending. Read `agentop project-relay recovery` "
                             "and end the turn with a checkpoint when ready")


def _hooks(pane):
    return [row for row in wake.hook_events(pane) or ()
            if row.get('tool') == pane.agent.name and isinstance(row.get('at'), (float, int))
            and (row.get('event'), row.get('kind')) not in SIGNALS_IGNORED]


def _conversation(pane, hooks):
    return next((row['conversation'] for row in reversed(hooks) if row.get('conversation')), None) or pane.conversation()


def anchor(project, data):
    session = data['roles']['fox']['session']
    identity = workers.managed_identity(project, session)
    agent = agentclis.get_agent(identity['tool']) if identity else None
    pane = wake.Pane(agent, session, identity['agent_pid'], session) if agent else None
    hooks = _hooks(pane) if pane else []
    return {'session': session, 'identity': identity, 'at': time.time(),
            'configured_model': relay.selected(projects.get(project), 'fox').get('model'),
            'conversation': _conversation(pane, hooks) if pane else None}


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
    item = {'event_id': eid, 'kind': 'boundary', 'target': 'fox', 'delivery_state': 'queued',
            'clear_state': 'pending', 'restore_state': 'pending', 'created_at': event['at'],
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


def head(project, data, item):
    from . import workflow

    revision = data['executing_revision'] or data['track_revision']
    active = plans.actions(data['plans'].get(revision))
    track_actions = {track.action_ref(a): a for m in track.load_plan(project)['milestones'] for a in m['actions']}
    ready = [aid for aid, a in active.items() if track_actions.get(aid, {}).get('status') == 'planned'
             and all(track_actions.get(dep, {}).get('status') == 'done' for dep in a.get('depends_on', ()))]
    checkpoint = data.get('checkpoints', {}).get(item.get('fox_checkpoint_id'), data.get('checkpoint', {}))
    use_yield = checkpoint.get('at', 0) >= item['created_at']
    tasks = pursuit.open_tasks(project)
    questions = [q['question_id'] for q in data['decisions'].values() if not (q.get('answer') or q.get('superseded'))]
    candidate = ready[0] if ready else None
    if tasks:
        next_step = 'Inspect open tasks and resolve pending reports before dispatch.'
    elif questions:
        next_step = 'Inspect open owner decisions and follow the recorded answers.'
    elif candidate:
        next_step = f'Check the current approved criteria and dependencies for {candidate}, then dispatch it if eligible.'
    else:
        next_step = 'Check milestone closure, record the run review and yield done if the run is complete.'
    cleanup = data['deliveries'].get(item['outcome'].get('cleanup_id'))
    cleanup_head = workers.summary(cleanup) if cleanup else None
    if cleanup_head and cleanup_head.get('error'):
        cleanup_head['error'] = _short(cleanup_head['error'])
    return {**workflow.revisions(project, data), 'run_state': data['run_state'], 'checkpoint_id': item['checkpoint_id'],
            'reset_id': item['event_id'], 'completion': _action_ref(data, item['revision'], item['action']),
            'next_action': _action_ref(data, revision, candidate) if candidate else None, 'verified_outcome': item['outcome'],
            'concerns': _short(checkpoint.get('concerns') or checkpoint.get('need') or checkpoint.get('question')) if use_yield else '',
            'fox_checkpoint': checkpoint.get('checkpoint_id') if use_yield else None,
            'open_tasks': _listed([task['id'] for task in tasks]),
            'pending_reports': _listed([rid for task in tasks if (rid := workflow.report_id(task))]),
            'open_decisions': _listed(questions), 'pending_events': _listed([d['event_id'] for d in _fox_events(data)]),
            'worker_cleanup': cleanup_head,
            'next': _short(checkpoint['next']) if use_yield else next_step}


def rearm(project, data, checkpoint):
    if not (item := pending(data)) or item['clear_state'] != 'pending':
        return
    origin = item['origin']
    current = anchor(project, data)
    if (current['session'] == origin['session'] and current['identity'] == origin['identity']
            and current['conversation'] and origin['conversation'] in (None, current['conversation'])):
        item['origin'] = {**current, 'at': checkpoint['at']}
        item['fox_checkpoint_id'] = checkpoint['checkpoint_id']
        item['head'] = head(project, data, item)


@dataclass
class Target:
    pane: wake.Pane
    terminal: PromptPane

    def hooks(self):
        return _hooks(self.pane)

    def conversation(self, hooks):
        return _conversation(self.pane, hooks)


def target(project, data, item):
    origin = item['origin']
    session = origin['session']
    identity = workers.managed_identity(project, session)
    if data['roles'].get('fox', {}).get('session') != session or not identity or identity != origin['identity']:
        return None
    agent = agentclis.get_agent(identity['tool'])
    if agent is None or agent.prompt_mark is None:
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
    if status and status.state in ('working', 'input'):
        return 'Fox is generating or waiting for input'
    screen = target.terminal.screen(escapes=True)
    if target.pane.agent.draft(screen) is not False:
        return 'Fox has a draft or its empty prompt cannot be verified'
    return None


def _digest(screen):
    return hashlib.sha256(screen.encode()).hexdigest()


def _stop(item, hooks, conversation):
    origin = item['origin']
    if not origin['conversation'] or conversation != origin['conversation']:
        return None
    checkpoint_at = max(origin['at'], item.get('checkpoint_saved_at', item['created_at']))
    recent = [row for row in hooks if row['at'] > checkpoint_at]
    if not recent or any(row['event'] in wake.NEWER for row in recent):
        return None
    last = recent[-1]
    if (last['event'] == 'Stop' and last.get('conversation') in (None, conversation)
            and time.time() - last['at'] >= wake.AFTER_STOP_SECONDS):
        return last['at']
    return None


def _writable(current):
    if recent_owner_input(current.pane.sid, BROWSER_INPUT_SETTLE):
        raise PromptDeferred('Recent owner terminal input is still settling')
    return current.terminal.for_relay(current.pane.tmux)


def _clear(project, data, item, current):
    hooks = current.hooks()
    conversation = current.pane.conversation() or current.conversation(hooks)
    if not (stop := _stop(item, hooks, conversation)):
        item['error'] = 'Awaiting a verified Stop after the Fox checkpoint on the same conversation'
        return
    if reason := _prepare(current):
        item['error'] = reason
        return
    screen = current.terminal.screen()
    if not screen or current.pane.agent.cleared(screen):
        item['error'] = 'Fox does not show a verifiable pre-clear conversation'
        return
    terminal = _writable(current)
    item['head'] = head(project, data, item)
    item.update(pre_conversation=conversation, pre_screen=_digest(screen), stop_at=stop,
                clear_at=time.time(), clear_state='sending', delivery_state='sending', error=None,
                pane_identity=_terminal_identity(current))
    turn_start = next((row['at'] for row in reversed(hooks) if row['at'] < stop
                       and row['event'] == 'UserPromptSubmit' and row.get('conversation') == conversation), None)
    metrics.action(data, item, item['clear_at'], 'pre_clear', turn_start=turn_start)
    relay.save(project, data)
    if not relay.enabled() or current.hooks() != hooks or _prepare(current) or current.terminal.screen() != screen:
        item.update(clear_state='pending', delivery_state='queued', error='Fox changed before clear submission')
        return
    try:
        terminal.clear_context()
    except PromptDeferred as exc:
        item.update(clear_state='pending', delivery_state='queued', error=str(exc))
        return
    if terminal.browser_attached:
        # Browser input waits on the typing lock while the tool consumes /clear.
        deadline = time.monotonic() + BROWSER_CLEAR_WAIT
        while time.monotonic() < deadline:
            _observe_clear(item, current)
            if item['clear_state'] == 'confirmed':
                break
            time.sleep(wake.POLL_SECONDS)


def _observe_clear(item, current):
    hooks = current.hooks()
    later = [row for row in hooks if row['at'] >= item['clear_at']]
    screen = current.terminal.screen()
    conversation = current.pane.conversation() or current.conversation(hooks)
    fresh = bool(screen and _digest(screen) != item['pre_screen'] and current.pane.agent.cleared(screen))
    rollover = bool(conversation and conversation != item['pre_conversation'])
    hook_clear = bool(later and later[-1].get('source') == 'clear')
    screen_proof = fresh and (hook_clear or current.pane.agent.name == 'codex')
    if not _clear_hooks(later) or not (rollover or screen_proof):
        item.update(clear_state='unknown', delivery_state='unknown', error='Fox clear is unverified; submission will not be repeated')
        return
    item.update(clear_state='confirmed', delivery_state='queued', error=None, clear_verified_at=time.time(),
                post_conversation=conversation if conversation != item['pre_conversation'] else None,
                post_screen=_digest(screen), post_session_start=later[-1]['at'] if later else None,
                clear_proof='conversation rollover on the pinned Fox process' if rollover
                else 'SessionStart(clear) and fresh prompt screen' if hook_clear
                else 'fresh Codex banner, no prior prompts and no thread footer')


def _clear_hooks(later):
    return (not later or (len(later) == 1 and later[0]['event'] == 'SessionStart'
                          and later[0].get('source') in (None, 'clear')))


def _restoration_text(item):
    head = item['restore_head']
    return (f"[Project Relay restoration {item['event_id']}]\n"
            "Your Fox context was reset after a verified action. Read FOX_SKILL.md completely, "
            "then use this saved recovery head. "
            "Read only the needed records with `agentop project-relay plan show --revision <revision> --action <id>`, "
            "`execution show --event <id>`, `task show <id>`, "
            "`task list`, or `decision show <id>` under `agentop project-relay`. "
            "Use `recovery` for the current head or `recovery --reset <id> --events` for all included event references. "
            "Follow the recorded next step and run controls.\n"
            + json.dumps(head, ensure_ascii=False, separators=(',', ':')))


def _restore(project, data, item, current):
    hooks = current.hooks()
    later = [row for row in hooks if row['at'] >= item['clear_at']]
    conversation = current.pane.conversation() or current.conversation(hooks)
    screen = current.terminal.screen()
    if not screen:
        item['error'] = 'The fresh Fox prompt is unavailable'
        return
    if reason := _prepare(current):
        item['error'] = reason
        return
    if (not _clear_hooks(later)
            or (item['post_conversation'] and conversation != item['post_conversation'])):
        item.update(delivery_state='unknown', restore_state='unknown', restore_at=None,
                    error='Fox changed after the clear and before restoration')
        return
    if not current.pane.agent.cleared(screen):
        item['error'] = 'Awaiting a verifiable fresh Fox prompt after the clear'
        return
    terminal = _writable(current)
    item['restore_head'] = head(project, data, item)
    item['restore_events'] = [{key: row[key] for key in ('event_id', 'kind', 'task_id', 'round') if key in row}
                              for row in _fox_events(data)]
    item.update(restore_state='sending', delivery_state='sending', restore_at=time.time(), error=None)
    relay.save(project, data)
    if not relay.enabled() or current.hooks() != hooks or _prepare(current) or current.terminal.screen() != screen:
        item.update(restore_state='pending', delivery_state='queued', error='Fox changed before restoration submission')
        return
    text = _restoration_text(item)
    try:
        terminal.paste(text)
    except PromptDeferred as exc:
        item.update(restore_state='pending', delivery_state='queued', error=str(exc))
        return
    current.pane.agent.settle_paste(text)
    terminal.enter()


def _receipt(data, item, current):
    hooks = current.hooks()
    receipt = next((row for row in hooks
                    if row['event'] == 'UserPromptSubmit' and row['at'] >= item['clear_at']), None)
    if receipt and receipt.get('relay_restore') == item['event_id'] and receipt['at'] >= item['restore_at']:
        conversation = receipt.get('conversation') or current.conversation(hooks)
        if (conversation and conversation != item['pre_conversation']
                and item['post_conversation'] in (None, conversation)):
            item.update(delivery_state='confirmed', restore_state='confirmed', restored_at=receipt['at'],
                        post_conversation=conversation, restore_proof='Fox UserPromptSubmit hook', error=None)
            for row in item['restore_events']:
                delivery = data['deliveries'][row['event_id']]
                if delivery['delivery_state'] not in ('confirmed', 'superseded'):
                    delivery.update(delivery_state='confirmed', proof=item['event_id'], error=None)
            successor = pending(data)
            if (successor and successor['clear_state'] == 'pending' and successor['origin']['at'] < item['clear_at']
                    and all(successor['origin'][key] == item['origin'][key] for key in ('session', 'identity'))
                    and successor['origin']['conversation'] == item['pre_conversation']):
                successor['origin'].update(at=receipt['at'], conversation=conversation)
                successor['previous_reset'] = item['event_id']
            return
    item.update(delivery_state='unknown', restore_state='unknown',
                error='Fox restoration receipt is unverified; submission will not be repeated')


def _terminal_identity(current):
    terminal = current.terminal
    return [terminal.server_pid, terminal.id, terminal.pane_pid]


def _retire_unsubmitted(data, reason):
    for item in data['deliveries'].values():
        if (item['kind'] != 'boundary' or item['delivery_state'] in ('confirmed', 'superseded')
                or item['clear_state'] in ('sending', 'unknown') or item['restore_state'] in ('sending', 'unknown')):
            continue
        if item['clear_state'] == 'pending':
            item['clear_state'] = 'skipped'
        item.update(delivery_state='superseded', restore_state='skipped', retired_at=time.time(), error=reason)


def reconcile(project, data, live, *, receipt_only=False):
    if not relay.enabled():
        return
    reconcile_metrics(project, data, live)
    state = data['run_state']
    if state == 'closed' and data.get('closed_by') == 'Paxton' and not receipt_only:
        _retire_unsubmitted(data, 'Owner closed the run')
    item = pending(data)
    if item is None or legacy_uncertain(data):
        return
    verifying_restore = item['restore_state'] in ('sending', 'unknown') and item.get('restore_at')
    verifying_clear = item['clear_state'] in ('sending', 'unknown')
    if receipt_only and not verifying_restore:
        return
    if item['restore_state'] in ('unknown', 'blocked') and not verifying_restore:
        return
    session = item['origin']['session']
    try:
        with typing(session, wait=False):
            current = target(project, data, item) if session in live else None
            if current is None or (item.get('pane_identity') and _terminal_identity(current) != item['pane_identity']):
                if verifying_clear:
                    item['clear_state'] = 'unknown'
                    item['delivery_state'] = 'unknown'
                if verifying_restore:
                    item['restore_state'] = 'unknown'
                    item['delivery_state'] = 'unknown'
                item['error'] = 'The checkpoint Fox process is offline, replaced, or unverifiable'
            elif verifying_restore:
                _receipt(data, item, current)
            elif verifying_clear:
                _observe_clear(item, current)
            elif item['clear_state'] == 'confirmed' and state in ('complete', 'closed'):
                item.update(delivery_state='confirmed', restore_state='skipped', error=None)
            elif state not in ('running', 'closing', 'complete', 'closed'):
                item['error'] = f'Fox reset is deferred while the run is {state}'
            elif item['clear_state'] == 'confirmed':
                _restore(project, data, item, current)
            else:
                _clear(project, data, item, current)
    except TypingBusy:
        item['error'] = 'Fox terminal input is in progress'
    except PromptDeferred as exc:
        if item['restore_state'] == 'sending':
            item.update(restore_state='unknown', delivery_state='unknown')
        item['error'] = str(exc)
    except (OSError, PasteError, psutil.Error, subprocess.SubprocessError) as exc:
        for phase in ('clear_state', 'restore_state'):
            if item[phase] == 'sending':
                item[phase] = 'unknown'
        item.update(delivery_state='unknown', error=str(exc))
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


def holds_fox(data):
    return data['run_state'] == 'complete' or pending(data) is not None


def holds_stop(project, data, session):
    if pending(data) or legacy_uncertain(data):
        return True
    item = data['deliveries'].get(data.get('close_boundary'))
    return bool(item and (session != item['origin']['session']
                          or workers.managed_identity(project, session) != item['origin']['identity']))
