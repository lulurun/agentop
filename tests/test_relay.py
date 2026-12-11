import json
import sys
import time
from collections import namedtuple
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop import cli, harnesses, ops, paths
from agentop.api import create_app
from agentop.core import (
    Message,
    OpsError,
    Projects,
    Sessions,
    SessionTracker,
    StartResult,
)
from agentop.core import records as registry
from agentop.core.status import hooks as signals
from agentop.core.status.feed import SessionStatus
from agentop.core.tmux import Session
from agentop.harnesses.base import Harness, QuotaWindow
from agentop.harnesses.usage import FIELDS
from agentop.plugin import DEFAULT_ROOT
from agentop.plugins.relay import delivery, engine, metrics, progress, relay
from agentop.plugins.relay import role_instructions as instructions
from agentop.service.v3.common import plugins as plugin_mod
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.stream import SessionStream
from tests.conftest import catalogue_from_path, signed_in

Launch = namedtuple("Launch", "tool role model name resumed")


@pytest.fixture
def local(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENTOP_PLUGIN_DIRS", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("SHELL", "/bin/sh")
    here = SimpleNamespace(session=None, fail_prompt=False, drop_brief=False, drop_wake=False, transcript=False, clear_mode='confirm')
    live, launches, prompts, wakes, stops = {}, [], {}, [], []
    drafts, status, messages, cleared = {}, {}, {}, {}
    conversations, clears, restores = {}, [], []
    monkeypatch.setattr(Session, "current", lambda: here.session)
    monkeypatch.setattr(Session, "list_all", lambda: live.copy())

    class FakeCli(Harness):
        boot_seconds = 0
        turn_end_settle = 0
        prompt_mark = ">"

        def draft(self, screen):
            return False if screen in ("old", "fresh") else bool(screen)

        def cleared(self, screen):
            pytest.fail("Relay must never inspect clear effectiveness")

        def conversation_reader(self, path):

            def read(row, context):
                if "id" in row and "text" in row:
                    yield Message(row["id"], "user", row["text"])

            return read, {}

        def transcript_files(self, session_id, root=None):
            path = tmp_path / f"{session_id}.jsonl"
            return tmp_path, [path] if path.exists() else []

        @property
        def binary(self):
            return "missing-antigravity-relay-test" if self.name == "antigravity" else super().binary

        def get_resume_cmd(self, session_id):
            return f"{self.name} resume {session_id}"

        def start_session(self, cwd, short_name, params, *, name, on_progress=None):
            return self._launch(short_name, params, name, None)

        def resume_session(self, session_id, cwd, short_name, *, name, on_progress=None, params=None):
            return self._launch(short_name, params, name, session_id)

        def _launch(self, role, params, name, resumed):
            launches.append(Launch(self.name, role, params.get("model"), name, resumed))
            live[name] = 0
            conversations[name] = resumed or f"conversation-{len(launches)}"
            return StartResult(name, len(launches), 1.0, agent_session_id=conversations[name])

        def deliver(self, name, text):
            if here.fail_prompt:
                raise OpsError("simulated missing prompt")
            if here.drop_brief and ":brief:" in text.splitlines()[0]:
                return
            prompts[name] = text
            record(name, text)

        def quota(self):
            return [QuotaWindow("5h", 95 if self.name == "codex" else 15)]

    agents = []
    usage_readers = {name: harnesses.get_agent(name) for name in ('codex', 'claude')}

    class UsageCli(FakeCli):
        def request_usage(self, path):
            return usage_readers[self.name].request_usage(path)

    for name in ("codex", "claude", "antigravity"):
        fake = UsageCli() if name in usage_readers else FakeCli()
        fake.name = name
        fake.clear_command = '/clear' if name in usage_readers else None
        fake.models = harnesses.get_agent(name).models if name != "antigravity" else ()
        agents.append(fake)
        if name != "antigravity":
            binary = bin_dir / name
            binary.write_text("#!/bin/sh\nexit 99\n")
            binary.chmod(0o755)
    monkeypatch.setattr(harnesses, "AGENTS", agents)
    catalogue_from_path(agents)

    def signal(name, event, **fields):
        path = signals.event_path(name)
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open('a') as stream:
            stream.write(json.dumps({'event': event, 'at': time.time(), 'conversation': conversations[name],
                                     'tool': registry.load()['sessions'][name]['tool'], **fields}) + '\n')
        if event == 'Stop':
            status[name] = SessionStatus.of(name, 'done', time.time(), 'hook')

    def confirm_clear(name):
        conversations[name] = f'{name}-reset-{len(clears)}'
        cleared[name] = 'fresh'
        signal(name, 'SessionStart', source='clear')

    def record(name, text):
        messages.setdefault(name, []).append(text)
        signal(name, 'UserPromptSubmit')

    class FakeSession:
        def __init__(self, sid):
            self.id = sid
            record = registry.load()['sessions'][sid]
            self.pid = record['agent_pid']
            self.started_at = record['agent_started']
            self.project = record['project']
            self.tool = record['tool']
            self.conversation_id = conversations[sid]
            self.harness = harnesses.get_agent(self.tool)
        def input_problem(self):
            return 'draft' if drafts.get(self.id) else None
        def send(self, text, **kwargs):
            prompts[self.id] = text
            record(self.id, text)
        def messages(self):
            return [Message(str(i), 'user', text) for i, text in enumerate(messages.get(self.id, []))]

    def stop(sid, project=None):
        stops.append(sid)
        live.pop(sid, None)
        return {'id': sid}

    monkeypatch.setattr(Sessions, 'get', lambda sid: FakeSession(sid))
    monkeypatch.setattr(delivery, 'kick', lambda name: None)
    monkeypatch.setattr(ops, 'stop_session', stop)
    monkeypatch.setattr(ops, 'clear_after_turn', lambda sid, project=None, **kwargs: clears.append(sid))

    def run(*args, code=0):
        monkeypatch.setattr(sys, "argv", ["agentop", *args])
        if code:
            with pytest.raises(SystemExit) as exc:
                cli.main()
            assert exc.value.code == code or (isinstance(code, str) and code in str(exc.value.code))
        else:
            cli.main()
        captured = capsys.readouterr()
        return json.loads(captured.out) if "--json" in args and not code else captured

    def set_flags(**flags):
        state = paths.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        (state / "plugins.json").write_text(json.dumps({name: {"enabled": flag} for name, flag in flags.items()}))

    return SimpleNamespace(run=run, here=here, live=live, launches=launches, prompts=prompts,
                           wakes=wakes, stops=stops, set_flags=set_flags, root=tmp_path, drafts=drafts, status=status,
                           messages=messages, record=record, cleared=cleared, signal=signal, clears=clears,
                           restores=restores, confirm_clear=confirm_clear,
                           conversations=conversations)


PAIR_ARGS = ("--paxton-tool", "codex", "--paxton-model", "GPT-6.2-Sol",
             "--fox-tool", "claude", "--fox-model", "Sonnet 5.5")


def snapshot(path):
    return {p.relative_to(path): p.read_bytes() if p.is_file() else None for p in path.rglob("*")}


def snapshot_state():
    return json.loads((Projects.meta_dir('pilot') / 'relay.json').read_text())


def served_after_startup(names):
    """The sessions the real service serves first after starting with Relay, its background task held back."""
    # No process scan: a scan would write agent fields into the records and change the Workers' pinned identity.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SessionTracker, '_collect', staticmethod(
            lambda with_meta: (dict.fromkeys(names, 0), registry.load()['sessions'], [])))
        patch.setattr(plugin_mod.PluginAPI, 'task', lambda self, factory: None)
        store = SessionStream(tick_seconds=3600)
        host = plugin_mod.PluginHost(store, roots=[DEFAULT_ROOT], data_dir=paths.data_dir())
        patch.setattr(host, '_folders', lambda: [DEFAULT_ROOT / 'relay'])
        app = create_app(Config(), Identity('service-token', 'iid', 'test'), store, host, clients=signed_in('test-token'))
        # The loader imports Relay afresh; the rest of the test keeps the modules this fixture patched.
        modules = {name: module for name, module in sys.modules.items() if name.startswith('agentop.plugins.relay')}
        try:
            with TestClient(app):
                rows = store.list()
        finally:
            for name in [name for name in sys.modules if name.startswith('agentop.plugins.relay')]:
                del sys.modules[name]
            sys.modules.update(modules)
    return {row['id']: row for row in rows}



def relay_command(local, *args, code=0):
    return local.run('relay', *args, '--json', code=code)


def document(count=2, dependent=False):
    actions = [{'title': f'Check {n}', 'goal': f'Verify {n}', 'acceptance': [f'Evidence {n}']}
               for n in range(1, count + 1)]
    if dependent:
        actions[1]['depends_on'] = ['M1A1']
    return {'schema_version': 1, 'direction': 'Verify Relay', 'milestones': [{'title': 'Pilot', 'actions': actions}]}


def pilot(local, *, count=2, dependent=False):
    local.set_flags(relay=True)
    created = relay_command(local, 'create', 'pilot', *PAIR_ARGS)
    local.here.session = created['paxton_session']
    source = local.root / 'plan.json'
    source.write_text(json.dumps(document(count, dependent)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Owner approved')
    delivery.tick('pilot')
    data = engine.load('pilot')
    return SimpleNamespace(folder=Path(created['folder']), paxton=created['paxton_session'],
                           fox=data['roles']['fox']['session'])


def execute(local, p, action='M1A1'):
    local.here.session = p.fox
    result = relay_command(local, 'fox', 'execute', action, '--brief', 'Write and demonstrate the result', '--tool', 'codex')
    delivery.tick('pilot')
    return result


def report_worker(local, p, wid, *, blocked=False):
    w = engine.load('pilot')['workers'][wid]
    path = p.folder / w['artifact']
    path.parent.mkdir(exist_ok=True)
    if not blocked:
        path.write_text(f'Result round {len(w["rounds"])}')
    local.here.session = w['session']
    result = relay_command(local, 'worker', 'report', '--summary', 'Evidence ready', *(('--blocked',) if blocked else ()))
    local.here.session = p.fox
    return result


def test_dependencies_round_snapshots_and_signoff(local):
    p = pilot(local, dependent=True)
    assert engine.eligible(engine.load('pilot')) == ['M1A1']
    result = execute(local, p)
    execute_wrong = relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'No', '--tool', 'codex', code=3)
    assert 'cannot start' in execute_wrong.err
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Premature', code=3)
    report_worker(local, p, result['worker'])
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Show the test output')
    data = engine.load('pilot')
    assert not data.get('clear_requested')
    assert data['workers'][result['worker']]['session'] == result['session']
    report_worker(local, p, result['worker'])
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Read both rounds and verified criterion')
    data = engine.load('pilot')
    assert engine.eligible(data) == ['M1A2']
    assert data.get('clear_requested')
    w = data['workers'][result['worker']]
    assert [Path(p.folder / r['artifact']).read_text() for r in w['rounds']] == ['Result round 1', 'Result round 2']
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Twice', code=3)


def test_parallel_count_and_give_up_reexecution(local):
    p = pilot(local)
    a = execute(local, p)
    b = execute(local, p, 'M1A2')
    reported = report_worker(local, p, a['worker'])['status']
    assert reported['waiting_reports'] == [a['worker']]
    assert reported['current_role'] is None
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Criteria verified')
    data = engine.load('pilot')
    assert len(engine.open_workers(data)) == 1 and not data.get('clear_requested')
    status = relay_command(local, 'fox', 'give-up', 'M1A2', '--learned', 'Wrong approach')['status']
    assert status['current_role'] == 'fox' and status['eligible'] == ['M1A2']
    assert status['history_omitted']['tasks'] == 1
    brief, = status['tasks']
    assert brief['id'] == b['worker'] and brief['note'] == 'Wrong approach'
    assert brief['last_summary'] is None and brief['rounds_count'] == 1
    assert 'brief' not in brief and 'rounds' not in brief
    data = engine.load('pilot')
    assert len(engine.open_workers(data)) == 0 and data.get('clear_requested')
    retry = execute(local, p, 'M1A2')
    assert retry['artifact'] != b['artifact'] and retry['session'] != b['session']


def test_push_back_budget_spans_workers_and_confirmation_grants_five_more(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    for n in range(5):
        if n == 2:
            relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'A different approach is needed')
            w = execute(local, p)['worker']
        report_worker(local, p, w)
        relay_command(local, 'fox', 'push-back', 'M1A1', '--better', f'Concrete improvement {n}')
    report_worker(local, p, w)
    refusal = relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'One more', code=3)
    assert 'confirm' in refusal.err
    q = relay_command(local, 'fox', 'confirm', '--question', 'Continue?', '--recommend', 'Yes, bounded improvement', '--action', 'M1A1')
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', q['id'], 'Yes', '--by', 'owner')
    local.here.session = p.fox
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'One more')
    assert engine.actions(engine.plan(engine.load('pilot')))['M1A1']['push_backs'] == 6


@pytest.mark.parametrize('score,owner_only,allowed', [(70,False,False),(71,False,True),(100,True,False)])
def test_decision_timeout_boundaries_and_late_owner(local, monkeypatch, score, owner_only, allowed):
    p = pilot(local)
    project = Projects.find('pilot')
    data = engine.load('pilot')
    q = engine.confirm(project, data, 'Choose?', 'Use A', 'M1A1', owner_only)
    q['score'] = score
    now = q['created_at']
    monkeypatch.setattr(engine.time, 'time', lambda: now + 3599)
    engine.save('pilot', data)
    delivery.tick('pilot')
    assert engine.load('pilot')['questions'][q['id']]['answer'] is None
    monkeypatch.setattr(engine.time, 'time', lambda: now + 3600)
    delivery.tick('pilot')
    q = engine.load('pilot')['questions'][q['id']]
    assert bool(q['answer']) == allowed
    data = engine.load('pilot')
    engine.answer(project, data, q['id'], 'Use B', 'owner')
    assert data['questions'][q['id']]['answer'] == 'Use B'
    with pytest.raises(ValueError):
        engine.answer(project, data, q['id'], 'Use A', 'paxton')


def test_expert_recommendation_replacement_invalidates_score(local):
    p = pilot(local)
    project = Projects.find('pilot')
    data = engine.load('pilot')
    q = engine.confirm(project, data, 'Choice', 'A')
    q['score'] = 99
    hired = engine.consult(project, data, q['id'], 'B', {'tool':'codex','model':None,'why':'test'})
    assert q['recommend'] == 'B' and q['score'] is None
    w = data['workers'][hired['worker']]
    with pytest.raises(ValueError):
        engine.report(project, data, w['session'], 'No result')
    result = p.folder / w['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('Independent evidence')
    engine.report(project, data, w['session'], 'Likely correct', likely=71)
    assert q['score'] == 71 and w['status'] == 'accepted'


def test_pause_switch_close_and_append(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'pause')
    assert not engine.eligible(engine.load('pilot'))
    relay_command(local, 'paxton', 'resume')
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'New direction approved')
    data = engine.load('pilot')
    assert data['queued_plan'] == 'P2' and data['current_plan'] == 'P1'
    assert not engine.eligible(data)
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Evidence verified')
    assert engine.load('pilot')['current_plan'] == 'P2'
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'Additional', '--goal', 'More', '--accept', 'Evidence')
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'Additional', '--goal', 'More', '--accept', 'Evidence', code=3)
    relay_command(local, 'paxton', 'close', '--reason', 'Owner asked')
    assert engine.load('pilot')['run_state'] == 'closed'


@pytest.mark.parametrize('role,operation,args', [
    ('paxton','append',('M1','--title','x','--goal','y','--accept','z')),
    ('fox','execute',('M1A1','--brief','x','--tool','codex')),
    ('worker','report',('--summary','x')),
])
def test_role_refusals(local, role, operation, args):
    p = pilot(local)
    local.here.session = p.fox if role != 'fox' else p.paxton
    relay_command(local, role, operation, *args, code=3)


@pytest.mark.parametrize('command', ['plan','run','task','yield','decision','inbox','recovery','note','milestone','execution','reconcile'])
def test_old_commands_are_removed(local, command):
    local.set_flags(relay=True)
    relay_command(local, command, code=2)


def test_old_history_is_read_only_and_new_generation_follows_it(local):
    local.set_flags(relay=True)
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    folder = project.dir / 'track/1'
    folder.mkdir(parents=True)
    (folder / 'DIRECTION.md').write_text('# P1\n\n## Direction\n\nOld direction\n')
    (folder / 'PLAN.md').write_text('# Old plan\n')
    old = {'roles':{},'approved_revision':'P1R1','executing_revision':None,'plans':{},'run_state':'idle'}
    relay.save('pilot', old)
    before = snapshot(project.dir)
    old_view = progress.read('pilot')
    assert old_view['generation'] == 1
    # The read must preserve every existing byte.
    assert all(snapshot(project.dir)[k] == v for k,v in before.items())
    local.here.session = None
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'x', '--goal', 'y', '--accept', 'z', '--project', 'pilot', code=3)
    source = local.root / 'new.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Owner approved', '--project', 'pilot')
    assert engine.load('pilot')['current_plan'] == 'P2'
    assert json.loads((project.dir / '.project/relay-legacy.json').read_text()) == old
    assert progress.read('pilot')['generation'] == 2
    assert progress.read('pilot', 1)['direction'] == old_view['direction']


def test_progress_new_records_and_safe_results(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Read and tested')
    view = progress.read('pilot')
    assert view['generation'] == 1 and len(view['completed']) == 1
    assert view['completed'][0]['checked'] == 'Read and tested'
    assert len(view['actions'][0]['results']) == 2
    assert 'Verify Relay' in view['direction'] and 'Check 1' in view['plan']


def test_fox_messages_held_while_clear_job_exists(local):
    p = pilot(local, count=1)
    data = engine.load('pilot')
    data['clear_requested'] = {'session':p.fox,'at':time.time(),'scheduled':time.time()}
    job = ops._after_turn_job(p.fox)
    job.parent.mkdir(parents=True, exist_ok=True)
    job.write_text('{}')
    engine.queue(data, 'fox', 'Wait for the helper')
    engine.save('pilot', data)
    before = list(local.messages[p.fox])
    delivery.tick('pilot')
    assert local.messages[p.fox] == before
    job.unlink()
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert 'Wait for the helper' in local.messages[p.fox][-1]


def test_report_refusals_blocked_reports_and_repeat_execution(local):
    p = pilot(local, count=1)
    result = execute(local, p)
    local.here.session = result['session']
    assert 'result file' in relay_command(local, 'worker', 'report', '--summary', 'Missing', code=3).err
    relay_command(local, 'worker', 'report', '--summary', 'Blocked by missing input', '--blocked')
    relay_command(local, 'worker', 'report', '--summary', 'Duplicate', '--blocked', code=3)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Duplicate', '--tool', 'codex', code=3)
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Missing input; try another approach')
    assert engine.actions(engine.plan(engine.load('pilot')))['M1A1']['status'] == 'pending'


def test_plan_validation_refuses_cycles_unknown_dependencies_and_empty_fields(local):
    for invalid in ('cycle', 'unknown', 'empty', 'duplicate'):
        source = document()
        actions = source['milestones'][0]['actions']
        if invalid == 'cycle':
            actions[0]['depends_on'] = ['M1A2']
            actions[1]['depends_on'] = ['M1A1']
        elif invalid == 'unknown':
            actions[0]['depends_on'] = ['M9A9']
        elif invalid == 'empty':
            actions[0]['acceptance'] = []
        else:
            actions[1]['title'] = actions[0]['title']
        with pytest.raises(ValueError):
            engine.normalize(source)


def test_closing_drains_workers_without_feedback_or_new_dispatch(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Owner asked now')
    assert engine.load('pilot')['run_state'] == 'closing'
    report_worker(local, p, w)
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Polish', code=3)
    relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'No', '--tool', 'codex', code=3)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Partial work meets its criteria')
    assert engine.load('pilot')['run_state'] == 'closed'


def test_ambiguous_delivery_uses_conversation_receipt_and_stale_reports_drop(local):
    p = pilot(local)
    data = engine.load('pilot')
    local.signal(p.fox, 'Stop')
    mid = engine.queue(data, 'fox', 'A durable instruction')
    marker = f'[relay message {mid}]'
    data['messages'][mid].update(state='sending', sending_at=time.time()-20)
    engine.save('pilot', data)
    local.messages[p.fox].append(marker + '\nA durable instruction')
    before = len(local.messages[p.fox])
    delivery.tick('pilot')
    assert len(local.messages[p.fox]) == before
    assert engine.load('pilot')['messages'][mid]['state'] == 'sent'
    w = execute(local, p)['worker']
    report_worker(local, p, w)
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Evidence')
    delivery.tick('pilot')
    reports = [m for m in engine.load('pilot')['messages'].values() if m.get('worker') == w and m['target'] == 'fox']
    assert all(m['state'] == 'dropped' for m in reports)


def test_new_progress_cannot_follow_records_or_result_links_outside_project(local):
    p = pilot(local, count=1)
    outside = local.root / 'secret.txt'
    outside.write_text('DO NOT DISPLAY')
    results = p.folder / 'results'
    results.mkdir(exist_ok=True)
    (results / 'P1_M1A1_link.md').symlink_to(outside)
    view = progress.read('pilot')
    assert view['actions'][0]['results'][0]['problem'] == 'outside'
    record = p.folder / '.project/relay.json'
    record.unlink()
    record.symlink_to(outside)
    view = progress.read('pilot')
    assert 'DO NOT DISPLAY' not in json.dumps(view)


def test_pause_survives_queued_plan_adoption(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = engine.load('pilot')
    engine.new_plan(project, data, document(1), 'Owner approved replacement')
    engine.control(project, data, 'pause')
    engine.save('pilot', data)
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified')
    data = engine.load('pilot')
    assert data['current_plan'] == 'P2' and data['run_state'] == 'paused'
    assert not engine.eligible(data)


def test_detached_message_helper_does_not_take_over_service_timers(local, monkeypatch):
    p = pilot(local)
    project = Projects.find('pilot')
    data = engine.load('pilot')
    q = engine.confirm(project, data, 'Choice', 'Green')
    q.update(score=71, created_at=time.time()-3601)
    engine.save('pilot', data)
    delivery.tick('pilot', timed=False)
    assert engine.load('pilot')['questions'][q['id']]['answer'] is None
    delivery.tick('pilot')
    assert engine.load('pilot')['questions'][q['id']]['answered_by'] == 'timeout'


def test_blocked_expert_cannot_check_a_recommendation(local):
    p = pilot(local)
    project = Projects.find('pilot')
    data = engine.load('pilot')
    q = engine.confirm(project, data, 'Choose?', 'Green')
    hire = engine.consult(project, data, q['id'], 'Green', {'tool':'codex','model':None,'why':'test'})
    w = data['workers'][hire['worker']]
    engine.report(project, data, w['session'], 'No access to evidence', blocked=True, likely=99)
    assert q['score'] is None and w['status'] == 'failed'


def test_metrics_deduplicate_primary_fox_usage_and_preserve_measured_zero(local, monkeypatch):
    p = pilot(local)
    data = engine.load('pilot')
    row = {'id':'provider-request','at':time.time(),'kind':'request', **dict.fromkeys(FIELDS)}
    row[FIELDS[0]] = 0
    seen = []
    def usage(tool, conversation):
        seen.append((tool, conversation))
        return 'observed', [row]
    monkeypatch.setattr(metrics.session_files, 'request_usage', usage)
    metrics.capture_new(data, 'M1A1')
    metrics.capture_new(data, 'M1A2')
    report = metrics.new_report(Projects.find('pilot'), data)
    assert report['measured_usage']['coverage']['samples'] == 1
    assert report['measured_usage']['tokens'][FIELDS[0]] == 0
    assert report['measured_usage']['tokens'][FIELDS[1]] is None
    assert seen == [('claude',local.conversations[p.fox])] * 2
    assert 'unavailable' in metrics.format_text(report)


def test_http_history_reads_and_closed_project_rows_use_the_new_records(local):
    p = pilot(local, count=1)
    data = engine.load('pilot')
    data['run_state'] = 'closed'
    engine.save('pilot', data)
    http = import_module('agentop.plugins.relay.http')
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app = FastAPI()
    app.include_router(api.routes, prefix='/relay')
    before = snapshot(p.folder)
    with TestClient(app) as client:
        rows = client.get('/relay/projects/closed').json()
        assert rows[0]['name'] == 'pilot' and rows[0]['folder'] == str(p.folder)
        assert client.get('/relay/projects/pilot/status').json()['run_state'] == 'closed'
        assert client.get('/relay/projects/pilot/progress').json()['generation'] == 1
        assert snapshot(p.folder) == before
        assert client.post('/relay/projects/pilot/reopen').status_code == 200
    assert engine.load('pilot')['run_state'] == 'idle'


def test_new_plan_follows_legacy_generation_even_when_track_is_missing(local):
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    relay.save('pilot', {'roles':{}, 'plans':{}, 'approved_revision':'P7R3', 'executing_revision':None})
    data = engine.load('pilot')
    assert engine.new_plan(project, data, document(1), 'Owner approved')['plan'] == 'P8'


def test_fox_continues_after_helper_skips_clear_without_checking_clear_effectiveness(local, monkeypatch):
    p = pilot(local)
    data = engine.load('pilot')
    now = time.time()
    data['clear_requested'] = {'session':p.fox,'at':now,'scheduled':now,'job_id':'finished'}
    engine.save('pilot', data)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert not engine.load('pilot').get('clear_requested')
    monkeypatch.setattr(delivery.time, 'time', lambda: now + 3)
    delivery.tick('pilot')
    assert delivery.CONTINUE in local.messages[p.fox][-1]


def test_reconcile_restores_existing_role_and_worker_input_guards(local):
    p = pilot(local)
    w = execute(local, p)
    registry.upsert_session(p.fox, {'human_input': None})
    registry.upsert_session(w['session'], {'human_input': None})
    relay.sync_input_policies('pilot', engine.load('pilot'))
    saved = registry.load()['sessions']
    assert saved[p.fox]['human_input'] == 'guarded'
    assert saved[w['session']]['human_input'] == 'locked'
    assert saved[p.paxton].get('human_input') is None


def test_progress_documents_cannot_expose_project_metadata(local):
    p = pilot(local, count=1)
    secret = p.folder / '.project/private.txt'
    secret.write_text('PRIVATE METADATA')
    direction = p.folder / 'track/1/DIRECTION.md'
    direction.unlink()
    direction.symlink_to(secret)
    view = progress.read('pilot')
    assert view['direction'] is None and view['missing']['direction']
    assert 'PRIVATE METADATA' not in json.dumps(view)
    assert any('.project' in issue for issue in view['issues'])


def test_paxton_consultation_does_not_hold_fox_context_after_last_action(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    data = engine.load('pilot')
    engine.consult(Projects.find('pilot'), data, None, 'Check a planning idea', {'tool':'codex','model':None,'why':'test'})
    engine.save('pilot', data)
    report_worker(local, p, w)
    result = relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Criteria verified')
    data = engine.load('pilot')
    assert result['open_workers'] == 0 and data.get('clear_requested')
    assert len(engine.open_workers(data, 'paxton')) == 1
    delivery.tick('pilot')
    assert p.fox in local.clears


def test_progress_follows_execution_until_a_queued_plan_is_adopted(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = engine.load('pilot')
    engine.new_plan(project, data, document(1), 'Owner approved replacement')
    engine.save('pilot', data)
    engine.render(project, data)
    current = progress.read('pilot')
    assert current['current'] == current['generation'] == 1
    queued = progress.read('pilot', 2)
    assert queued['current'] == 1 and queued['generation'] == 2
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified old action')
    assert progress.read('pilot')['generation'] == 2


def test_metrics_refresh_streamed_fields_without_counting_a_request_twice(local, monkeypatch):
    pilot(local)
    data = engine.load('pilot')
    first = {'id':'streamed-message','at':time.time(),'kind':'request', **dict.fromkeys(FIELDS)}
    first[FIELDS[0]] = 0
    last = {**first, FIELDS[3]: 12}
    responses = iter([first, last])
    monkeypatch.setattr(metrics.session_files, 'request_usage', lambda *args: ('observed', [next(responses)]))
    metrics.capture_new(data, 'M1A1')
    metrics.capture_new(data, 'M1A2')
    report = metrics.new_report(Projects.find('pilot'), data)
    assert report['measured_usage']['coverage']['samples'] == 1
    assert report['measured_usage']['tokens'][FIELDS[3]] == 12
    assert next(iter(data['fox_usage'].values()))['action'] == 'M1A1'


EXPERT = {'tool': 'codex', 'model': None, 'why': 'test'}


def test_a_clear_that_cannot_start_does_not_hold_fox_messages(local, monkeypatch):
    p = pilot(local)

    def gone(*args, **kwargs):
        raise OpsError('No such session')

    monkeypatch.setattr(ops, 'clear_after_turn', gone)
    data = engine.load('pilot')
    data['clear_requested'] = {'session': p.fox, 'at': time.time()}
    engine.queue(data, 'fox', 'Go on')
    engine.save('pilot', data)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert not engine.load('pilot').get('clear_requested')
    assert 'Go on' in local.messages[p.fox][-1]


def test_a_job_left_by_a_dead_helper_stops_holding_messages(local):
    p = pilot(local)
    data = engine.load('pilot')
    job = ops._after_turn_job(p.fox)
    job.parent.mkdir(parents=True, exist_ok=True)
    job.write_text('{}')
    data['clear_requested'] = {'session': p.fox, 'at': time.time(), 'scheduled': time.time()}
    assert delivery.clear_pending(data)
    data['clear_requested']['scheduled'] -= delivery.CLEAR_TIMEOUT
    assert not delivery.clear_pending(data)


def test_a_checked_question_does_not_go_out_or_block_the_loop_while_closing(local):
    p = pilot(local)
    execute(local, p)
    project, data = Projects.find('pilot'), engine.load('pilot')
    q = engine.confirm(project, data, 'Choose?', 'A')
    q.update(score=99, created_at=0)
    engine.control(project, data, 'close', 'Owner asked')
    engine.save('pilot', data)
    delivery.tick('pilot')
    data = engine.load('pilot')
    assert data['run_state'] == 'closing' and data['questions'][q['id']]['answer'] is None


@pytest.mark.parametrize('change', ['switch', 'close', 'consult', 'answer'])
def test_a_hanging_expert_holds_nothing_up(local, change):
    pilot(local)
    project, data = Projects.find('pilot'), engine.load('pilot')
    q = engine.confirm(project, data, 'Choose?', 'A')
    expert = data['workers'][engine.consult(project, data, q['id'], 'A', EXPERT)['worker']]
    if change == 'switch':
        engine.new_plan(project, data, document(1), 'Approved')
        assert data['current_plan'] == 'P2'
    elif change == 'close':
        engine.control(project, data, 'close', 'Owner asked')
        assert data['run_state'] == 'closed'
    elif change == 'consult':
        engine.consult(project, data, q['id'], 'B', EXPERT)
        assert len(engine.open_workers(data, 'paxton')) == 1
    else:
        other = engine.consult(project, data, None, 'An unrelated idea', EXPERT)['worker']
        engine.answer(project, data, q['id'], 'B', 'owner')
        assert engine.open_workers(data, 'paxton') == [data['workers'][other]]
    assert expert['status'] == 'failed'


def test_an_answer_before_the_limit_does_not_raise_it(local):
    pilot(local)
    project, data = Projects.find('pilot'), engine.load('pilot')
    action = engine.actions(engine.plan(data))['M1A1']
    action['push_backs'] = 2
    q = engine.confirm(project, data, 'Choose?', 'A', 'M1A1')
    engine.answer(project, data, q['id'], 'A', 'owner')
    assert action['allowance'] == 0


def test_an_unsubmitted_message_is_sent_again_after_the_conversation_changed(local):
    p = pilot(local)
    data = engine.load('pilot')
    mid = engine.queue(data, 'paxton', 'A report')
    data['messages'][mid].update(state='sending', sending_at=time.time() - 20, session=p.paxton, conversation='before-clear')
    engine.save('pilot', data)
    local.signal(p.paxton, 'Stop')
    delivery.tick('pilot')
    delivery.tick('pilot')
    assert engine.load('pilot')['messages'][mid]['state'] == 'sent'
    assert 'A report' in local.messages[p.paxton][-1]


def test_a_role_that_cannot_start_does_not_hold_up_worker_messages(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)['worker']
    data = engine.load('pilot')
    w = data['workers'][wid]
    engine.queue(data, 'paxton', 'Held')
    engine.queue(data, w['session'], 'For the Worker')
    engine.save('pilot', data)

    def uncertain(*args, **kwargs):
        raise relay.Conflict('startup is uncertain')

    monkeypatch.setattr(relay, 'ensure_role', uncertain)
    local.signal(w['session'], 'Stop')
    delivery.tick('pilot')
    assert 'For the Worker' in local.messages[w['session']][-1]


def test_worker_report_succeeds_when_the_project_folder_is_reached_through_a_symlink(local, monkeypatch):
    real = local.root / 'real'
    real.mkdir()
    link = local.root / 'link'
    link.symlink_to(real, target_is_directory=True)
    # The default ~/.agentop through a symlinked HOME; the CLI resolves only an explicit AGENTOP_HOME.
    monkeypatch.setenv('HOME', str(link))
    monkeypatch.delenv('AGENTOP_HOME')
    p = pilot(local)
    assert Projects.find('pilot').dir == link / '.agentop' / 'projects' / 'pilot'
    result = execute(local, p)
    report_worker(local, p, result['worker'])
    w = engine.load('pilot')['workers'][result['worker']]
    artifact = w['rounds'][-1]['artifact']
    assert not Path(artifact).is_absolute()
    assert (p.folder / artifact).read_text() == 'Result round 1'


def test_discussion_starts_in_track_one_and_names_the_next_direction(local):
    local.set_flags(relay=True)
    created = relay_command(local, 'create', 'pilot', *PAIR_ARGS)
    folder = Path(created['folder'])
    first = folder / 'track' / '1' / 'DISCUSSION.md'
    assert first.read_text().startswith('# Track 1 discussion')
    local.here.session = created['paxton_session']
    status = relay_command(local, 'status')
    assert status['current_role'] == 'paxton' and status['plan'] is None
    assert status['discussion'] == {'current': None, 'next_direction': 'track/1/DISCUSSION.md'}
    assert status['tasks'] == status['decisions'] == []
    assert status['history_omitted']['tasks'] == status['history_omitted']['decisions'] == 0
    assert 'No current action' in relay_command(local, 'status', 'M1A1', code=3).err
    first.write_text(first.read_text() + '\n- Owner wants X; options A or B.\n')
    source = local.root / 'plan.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Owner approved')
    delivery.tick('pilot')
    assert 'options A or B' in first.read_text()
    status = relay_command(local, 'status')
    assert status['plan']['id'] == 'P1'
    assert status['discussion'] == {'current': 'track/1/DISCUSSION.md', 'next_direction': 'track/2/DISCUSSION.md'}


def test_track_holding_only_a_discussion_is_the_next_plan(local):
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    instructions.discussion(project.dir / 'track' / '1')
    data = engine.load('pilot')
    assert engine.new_plan(project, data, document(1), 'Owner approved')['plan'] == 'P1'


def test_new_direction_discussion_follows_historical_tracks_and_survives_render(local):
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    historical = project.dir / 'track' / '12'
    historical.mkdir(parents=True)
    (historical / 'PLAN.md').write_text('Historical plan')
    discussion = instructions.discussion(project.dir / 'track' / '13')
    discussion.write_text('Owner chose option B after consultation.\n')
    data = engine.load('pilot')
    assert engine.overview(project, data)['discussion']['next_direction'] == 'track/13/DISCUSSION.md'
    assert engine.new_plan(project, data, document(1), 'Owner approved')['plan'] == 'P13'
    engine.render(project, data)
    assert discussion.read_text() == 'Owner chose option B after consultation.\n'
    assert engine.overview(project, data)['discussion'] == {
        'current': 'track/13/DISCUSSION.md', 'next_direction': 'track/14/DISCUSSION.md'}


def test_status_shows_open_work_and_history_only_on_request(local):
    p = pilot(local)
    first = execute(local, p)['worker']
    report_worker(local, p, first)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Evidence verified')
    second = execute(local, p, 'M1A2')['worker']
    status = relay_command(local, 'status')
    assert [t['id'] for t in status['tasks']] == [second]
    assert status['tasks'][0]['brief'] and status['history_omitted']['tasks'] == 1
    whole = relay_command(local, 'status', '--history')
    assert {t['id'] for t in whole['tasks']} == {first, second} and all('brief' in t for t in whole['tasks'])
    assert 'history_omitted' not in whole
    one = relay_command(local, 'status', 'M1A1')
    assert [w['id'] for w in one['workers']] == [first] and one['workers'][0]['rounds']
    report_worker(local, p, second)
    relay_command(local, 'fox', 'signoff', 'M1A2', '--checked', 'Evidence verified')
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction approved')
    delivery.tick('pilot')
    third = execute(local, p)['worker']
    status = relay_command(local, 'status', 'M1A1')
    assert [w['id'] for w in status['workers']] == [third]
    assert [t['id'] for t in status['tasks']] == [third] and status['history_omitted']['tasks'] == 2


def test_status_keeps_open_decisions_and_expert_evidence_actionable(local):
    p = pilot(local)
    local.here.session = p.fox
    first = relay_command(local, 'fox', 'confirm', '--question', 'Which option?', '--recommend', 'A',
                          '--action', 'M1A1')
    qid = first['id']
    status = first['status']
    assert status['current_role'] == 'fox' and status['eligible'] == ['M1A2']
    assert status['decisions'][0]['question'] == 'Which option?'

    local.here.session = p.paxton
    first_expert = relay_command(local, 'paxton', 'consult', qid, '--recommend', 'A', '--tool', 'codex')['worker']
    replaced = relay_command(local, 'paxton', 'consult', qid, '--recommend', 'B', '--tool', 'codex')
    second_expert = replaced['worker']
    status = replaced['status']
    assert status['open_consultations'] == 1
    old, active = status['tasks']
    assert old['id'] == first_expert and 'brief' not in old and old['rounds_count'] == 1
    assert active['id'] == second_expert and 'brief' in active
    question = relay_command(local, 'status', qid)
    assert question['record']['recommend'] == 'B'
    assert [w['id'] for w in question['workers']] == [first_expert, second_expert]
    assert all('rounds' in w for w in question['workers'])

    answered = relay_command(local, 'paxton', 'answer', qid, 'Use B', '--by', 'owner')['status']
    answer, = answered['decisions']
    assert answer['answer'] == 'Use B' and answer['answered_by'] == 'owner'
    assert 'answers' not in answer and 'question' not in answer
    assert answered['tasks'] == [] and answered['history_omitted']['tasks'] == 2
    assert answered['eligible'] == ['M1A1', 'M1A2']
    worker = relay_command(local, 'status', first_expert)
    assert worker['record']['brief'] and worker['workers'] == [worker['record']]

    local.here.session = p.fox
    pending = relay_command(local, 'fox', 'confirm', '--question', 'Still needed?', '--recommend', 'Yes')['id']
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction approved')
    status = relay_command(local, 'status')
    assert status['decisions'] == [] and status['history_omitted']['decisions'] == 2
    assert status['discussion'] == {'current': 'track/2/DISCUSSION.md', 'next_direction': 'track/3/DISCUSSION.md'}
    whole = relay_command(local, 'status', '--history')
    recorded_answer, superseded = whole['decisions']
    assert recorded_answer['answers'][0]['text'] == 'Use B'
    assert superseded['id'] == pending and superseded['superseded']
    assert relay_command(local, 'status', pending)['record'] == superseded
