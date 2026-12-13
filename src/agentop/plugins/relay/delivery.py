"""Deliver recorded Relay messages and reconcile deferred effects."""

from __future__ import annotations

import json
import sys
import time

from agentop import ops
from agentop.core import OpsError, Projects, SessionNotFound, Sessions
from agentop.core.status import hooks

from . import engine, relay

CONTINUE = 'Read FOX_SKILL.md completely, read PROJECT_GUIDE.md, run agentop relay status --json, read the current track DISCUSSION.md, and pursue the next eligible action. Do not wait for acknowledgement of clearing.'

# Longer than the helper can take: a job file it left behind, such as at a reboot, must not hold Fox's messages.
CLEAR_TIMEOUT = 180


def kick(project):
    ops.run_module_detached('agentop.plugins.relay.delivery', [project], 'relay-delivery.log')


def stale(data, m):
    if m.get('continuation_since'):
        sid = data['roles'].get('fox', {}).get('session')
        if sid and hooks.prompted_since(sid, m['continuation_since']):
            return True
    w = data['workers'].get(m.get('worker'))
    if w:
        if m['target'] == w['session']:
            return w['status'] != 'open' or m.get('round') != len(w['rounds']) or bool(w['rounds'][-1].get('reported_at'))
        return m.get('round') != len(w['rounds']) or (w['status'] != 'open' and w['coordinator'] == 'fox')
    q = data['questions'].get(m.get('question'))
    if q and (q.get('superseded') or (m.get('question_open') and q.get('answer'))
              or (m.get('answer_at') and m['answer_at'] != q.get('answered_at'))):
        return True
    return bool(m.get('plan') and m['plan'] != data['current_plan'])


def clear_pending(data):
    clear = data.get('clear_requested', {})
    session = clear.get('session')
    return bool(session and time.time() < clear.get('scheduled', 0) + CLEAR_TIMEOUT and ops._after_turn_job(session).exists())


def tick(name, *, timed=True):
    project = Projects.find(name)
    if project is None:
        return
    with relay.locked(name, wait=False):
        data = engine.load(name)
        relay.sync_input_policies(name, data)
        cfg = engine.settings(project)
        for q in list(data['questions'].values()) if timed and data['run_state'] not in ('closing', 'closed') else ():
            if (not q.get('answer') and not q.get('superseded') and not q['owner_only']
                    and q['score'] is not None and q['score'] > cfg['decision_score']
                    and time.time() >= q['created_at'] + cfg['decision_timeout']):
                engine.answer(project, data, q['id'], q['recommend'], 'paxton', timeout=True)
        engine.save(name, data)
        for w in data['workers'].values():
            if w['status'] == 'open' and w.get('launch') == 'starting':
                try:
                    session = Sessions.get(w['session'])
                    if session.project != name or session.tool != w['tool']:
                        raise OpsError('The recovered Worker identity differs')
                    w.update(launch='started', launch_identity={'pid': session.pid, 'started_at': session.started_at})
                except OpsError as exc:
                    w.update(launch='uncertain', error=str(exc))
                    engine.queue(data, w['coordinator'], f'{w["id"]} launch was interrupted. Inspect its session and give up if it cannot continue.')
                engine.save(name, data)
            if w['status'] == 'open' and w.get('launch') == 'queued':
                w['launch'] = 'starting'
                engine.save(name, data)
                try:
                    started = ops.start(w['tool'], str(project.dir), w['id'], relay.start_params(w), name=w['session'], project=name)
                    w['launch_identity'] = {'pid': started.pid, 'started_at': started.agent_started}
                    relay.protect_input(name, w['session'], 'locked')
                    w['launch'] = 'started'
                except (OpsError, OSError) as exc:
                    w.update(launch='uncertain', error=str(exc))
                    engine.queue(data, w['coordinator'], f'{w["id"]} startup is uncertain: {exc}. Inspect it, then give up if needed.')
                engine.save(name, data)
            if w['status'] != 'open' and not w.get('stopped'):
                try:
                    identity = w.get('launch_identity')
                    session = Sessions.get(w['session'])
                    if not identity or (session.pid, session.started_at, session.project, session.tool) != (
                            identity['pid'], identity['started_at'], name, w['tool']):
                        raise OpsError('Worker identity changed; cleanup withheld')
                    ops.stop_session(w['session'], project=name)
                    w['stopped'] = True
                except SessionNotFound:
                    live = relay.Session.list_all()
                    if live is not None and w['session'] not in live:
                        w['stopped'] = True
                except (OpsError, OSError) as exc:
                    w['stop_error'] = str(exc)
                engine.save(name, data)
        clear = data.get('clear_requested')
        if clear and not clear.get('scheduled'):
            if clear['session'] and not engine.open_workers(data, 'fox'):
                # Messages must stay held from before the helper is launched until its job is removed.
                try:
                    job = ops.clear_after_turn(clear['session'], project=name, then=CONTINUE,
                                               guard_file=str(Projects.meta_dir(name) / 'relay.json'), guard_role='fox')
                    clear['scheduled'] = time.time()
                    clear['job_id'] = (job or {}).get('job_id')
                    engine.event(data, 'fox.clear-requested')
                except (OpsError, OSError):
                    engine.queue(data, 'fox', CONTINUE, continuation_since=clear['at'])
                    data.pop('clear_requested')
            else:
                data.pop('clear_requested', None)
            engine.save(name, data)
        elif clear and not clear_pending(data):
            try:
                outcome = json.loads(ops.after_turn_result_path(clear['session']).read_text())
                if outcome['id'] == clear.get('job_id'):
                    counts = data.setdefault('clear_counts', {'done': 0, 'skipped': 0})
                    counts['done' if outcome['cleared'] else 'skipped'] += 1
            except (OSError, ValueError, KeyError):
                pass
            if not engine.open_workers(data, 'fox'):
                engine.queue(data, 'fox', CONTINUE, continuation_since=clear['at'])
            data.pop('clear_requested', None)
            engine.save(name, data)
        if data['run_state'] == 'closed':
            for entry in data['roles'].values():
                if not entry.get('stopped'):
                    try:
                        ops.stop_session(entry['session'], project=name)
                        entry['stopped'] = True
                    except SessionNotFound:
                        entry['stopped'] = True
                    except (OpsError, OSError):
                        pass
            engine.save(name, data)
            return
        for m in list(data['messages'].values()):
            if m['state'] in ('sent', 'dropped'):
                continue
            if stale(data, m):
                m['state'] = 'dropped'
                engine.save(name, data)
                continue
            if m.get('continuation_since') and time.time() < m['created_at'] + 2:
                continue
            target = m['target']
            if target == 'fox' and data.get('clear_requested'):
                continue
            try:
                if target in relay.ROLE_NAMES:
                    entry = relay.ensure_role(project, data, target, defer_prompt=True)
                    sid = entry['session']
                else:
                    sid = target
                    entry = None
                session = Sessions.get(sid)
                marker = f'[relay message {m["id"]}]'
                if m['state'] == 'sending':
                    if m.get('session') and m['session'] != sid:
                        m['state'] = 'dropped'
                        engine.queue(data, target, 'The role session was recovered. Read your skill and current status and pursue the durable work.')
                        engine.save(name, data)
                        continue
                    messages = session.messages() or []
                    if any(msg.role == 'user' and marker in msg.text for msg in messages):
                        m['state'] = 'sent'
                        engine.save(name, data)
                    # Not in the current conversation: never submitted, or cleared away since. Both need it again.
                    elif time.time() - m['sending_at'] > 15:
                        m['state'] = 'queued'
                    continue
                status = hooks.read_status(sid)
                if status and (status.state == 'working' or time.time() < status.at + session.harness.turn_end_settle):
                    continue
                if session.input_problem():
                    continue
                text = m['text']
                if entry and not entry.get('oriented'):
                    text = relay.orientation(project, target) + '\n\n' + text
                m.update(state='sending', sending_at=time.time(), session=sid, conversation=session.conversation_id)
                engine.save(name, data)
                session.send(f'{marker}\n{text}', when_idle=True)
                m.update(state='sent', sent_at=time.time())
                if entry:
                    entry['oriented'] = True
                engine.save(name, data)
            except (OpsError, OSError, relay.Conflict) as exc:
                m['error'] = str(exc)
                engine.save(name, data)
        for w in engine.open_workers(data) if timed else ():
            if w['launch'] != 'started' or w['rounds'][-1].get('reported_at'):
                continue
            try:
                session = Sessions.get(w['session'])
                status = hooks.read_status(w['session'])
                if status and status.state in ('idle', 'done') and time.time() - status.at >= 300:
                    r = w['rounds'][-1]
                    if not r.get('reminded_at'):
                        engine.queue(data, w['session'], 'You are idle without reporting. Finish and run agentop relay worker report --summary TEXT, or report --blocked.', worker=w['id'], round=len(w['rounds']))
                        r['reminded_at'] = time.time()
                    elif time.time() - r['reminded_at'] >= 300 and not r.get('escalated_at'):
                        engine.queue(data, w['coordinator'], f'{w["id"]} is idle without reporting after a reminder. Inspect its screen; it may need input or be out of quota.')
                        r['escalated_at'] = time.time()
            except (OpsError, OSError):
                pass
        engine.save(name, data)
        engine.render(project, data)


def main():
    name = sys.argv[1]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            tick(name, timed=False)
            data = engine.load(name)
            pending = any(m['state'] not in ('sent', 'dropped') for m in data['messages'].values())
            effects = data.get('clear_requested') or any(w.get('launch') in ('queued', 'starting')
                or (w['status'] != 'open' and not w.get('stopped')) for w in data['workers'].values())
            if not pending and not effects:
                return
        except BlockingIOError:
            pass
        except relay.UnsupportedState as exc:
            print(f'{name}: {exc}', file=sys.stderr)
            return
        except (OpsError, OSError, ValueError) as exc:
            print(f'{name}: {exc}', file=sys.stderr)
        time.sleep(1)


if __name__ == '__main__':
    main()
