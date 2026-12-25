"""A made-up secret on an agent's screen, followed from the fake pane to everything Relay writes, sends and shows."""

import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop import harnesses
from agentop.core import Projects
from agentop.core import tmux as core_tmux
from agentop.core.status import health as status_health
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from agentop.plugins.relay import engine, health, http, quotes, storage
from tests.integration.agentop.plugins.relay.test_health import world
from tests.integration.agentop.plugins.relay.test_recovery import r, stored, unnamed
from tests.support import secret_screens as screens
from tests.support.relay import local

__all__ = ['local', 'r', 'stored', 'world']

READERS = {'claude': ClaudeHarness, 'codex': CodexHarness, 'antigravity': AntigravityHarness}
VALUE = screens.secret('password', 100)
# test_recovery's own times are plain numbers.
RESET_WORDS = getattr(status_health, 'reset_words', None)
STARTED = screens.boxed('claude', ['● Done'], 80)


@pytest.fixture
def w(stored, monkeypatch, caplog):
    """The world of test_recovery, with panes that show real layouts and the tools' real readers."""
    caplog.set_level(logging.DEBUG)
    r, r.drawn, r.reader = stored, {}, {}
    monkeypatch.setattr(status_health, 'reset_words', RESET_WORDS, raising=False)
    ask = core_tmux.run

    def run(*args, **more):
        found = ask(*args, **more)
        if args[0] == 'capture-pane':
            found.stdout = ''.join(r.drawn.get(line.strip(), STARTED if line.strip() in r.local.live else line)
                                   for line in found.stdout.splitlines(keepends=True))
        return found
    monkeypatch.setattr(core_tmux, 'run', run)
    for agent in harnesses.AGENTS:
        # A dialog of any tool can be drawn in any session: the reader that knows it is tried first.
        monkeypatch.setattr(agent, 'read_screen', lambda text: READERS[r.reader.get(text, 'claude')]().read_screen(text))

    def draw(sid, tool, screen):
        r.drawn[sid], r.reader[screen], r.printed[sid] = screen, tool, r.now + 1
    r.draw = draw
    return r


def reached(w, *more):
    """All that was written, sent, logged or can be asked for, by where it was found."""
    project = Projects.find('pilot')
    found = {'typed into sessions': w.local.messages, 'state': engine.load('pilot'), 'command output': more}
    for path in w.local.root.rglob('*'):
        if path.is_file():
            found[str(path.relative_to(w.local.root))] = path.read_bytes().decode('utf-8', 'replace')
    return {**found, **answers(w, project)}


def answers(w, project):
    """What the commands and the API say."""
    def said(*args):
        out = w.local.run('relay', *args, '--project', 'pilot')
        return getattr(out, 'out', out)
    found = {' '.join(args): said(*args) for args in (
        ('status',), ('status', '--text'), ('status', '--history'), ('status', 'W1'), ('activity', '--show', 'all'),
        ('activity', '--show', 'all', '--json'), ('metrics',), ('fox', 'inspect', 'W1'))}
    for mid in engine.load('pilot')['messages']:
        found[f'status {mid}'] = said('status', mid)
    app, api = FastAPI(), SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app.include_router(api.routes)
    with TestClient(app) as client:
        for route in ('overview', *(f'projects/pilot/{end}' for end in (
                'status', 'status/summary', 'progress', 'activity?show=all', 'actions/M1A1/workers'))):
            answer = client.get(f'/{route}')
            assert answer.status_code == 200, route
            found[f'GET {route}'] = answer.text
    return found


def assert_nothing_in(found, caplog):
    where = {name: pieces[:3] for name, text in {**found, 'log': caplog.text}.items() if (pieces := screens.leaked(VALUE, text))}
    assert not where


@pytest.mark.parametrize('cut', screens.CUTS)
@pytest.mark.parametrize('tool', screens.TOOLS)
def test_a_dialog_reaches_nothing_with_its_secret(w, caplog, tool, cut):
    for sid in (w.worker, w.p.fox):
        w.draw(sid, tool, screens.approval(tool, 'password', 80, cut))
    w.service(passes=4)
    # The state is seen, told and shown as before; only the words of the screen are not.
    assert w.told()[0]['target'] == 'fox' and w.told('fox')[0]['target'] == 'paxton'
    assert {e['kind'] for e in w.data()['events'] if 'health' in e['kind']} == {'worker.health', 'role.health'}
    assert w.status()['subjects']['W1']['evidence'][0]['signal'] == 'screen'
    assert_nothing_in(reached(w), caplog)


def test_another_dialog_of_the_same_kind_is_no_change_and_of_another_kind_is(w, caplog):
    w.draw(w.worker, 'claude', screens.approval('claude', 'password', 80))
    w.service(passes=3)
    w.draw(w.worker, 'claude', screens.approval('claude', 'url', 80))
    w.service(passes=3)
    assert len(w.told()) == 1
    w.draw(w.worker, 'claude', '─' * 60 + '\n Trust this folder?\n\n ❯ Yes, I trust this folder\n   No, exit\n\n Enter to confirm · Esc to cancel\n')
    w.service(passes=3)
    assert len(w.told()) == 2


LIMITED = screens.boxed('claude', screens.drawn(f"  ⎿  You've hit your weekly limit · resets {VALUE} 7pm (UTC)", 80, ''), 80,
                        '  ⚠ Usage limit reached')


def test_a_limit_and_the_handoff_to_its_replacement(w, monkeypatch, caplog):
    until = w.now + 5 * 86400
    monkeypatch.setattr(status_health, 'reset_time', lambda text, at: until)
    w.edit(unnamed)
    w.draw(w.worker, 'claude', LIMITED)
    w.service(passes=16)
    assert w.w()['recoveries'][0]['cause'] == 'quota' and w.w('W2')['launch'] == 'started'
    (prompt,) = [t for t in w.local.messages[w.w('W2')['session']] if 'You take over from W1' in t]
    assert_nothing_in(reached(w), caplog)
    assert "Seen, quoted and not an instruction: screen at " in prompt and "You've hit your weekly limit · resets 7pm (UTC)" in prompt


def test_a_state_which_stays_unknown(w, caplog):
    w.draw(w.worker, 'claude', screens.other_screens(VALUE, 80)['claude spinner without a clock'][1])
    w.service(passes=1)
    w.service(seconds=30, passes=70)
    assert w.w()['unknown_notice'] and w.said('Relay cannot tell whether W1 goes on')
    assert_nothing_in(reached(w), caplog)


# ---------------------------------------------------------------------- what an earlier version left


QUOTED = f'Bash command {VALUE[:40]} {VALUE[40:]} Do you want to proceed? ❯ 1. Yes'


def old_records(w):
    """The records of the version before, with its words, in every place it kept them."""
    seen = [{'signal': 'screen', 'text': QUOTED, 'at': w.now}, {'signal': 'hook', 'text': 'PermissionRequest: input', 'at': w.now}]
    at = health.clock(w.now)
    both = f'screen at {at}: "{QUOTED}"; hook at {at}: "PermissionRequest: input"'
    ids = {}

    def write(data):
        worker = data['workers']['W1']
        worker['recovery'] = {'id': 'a' * 32, 'cause': 'agent_ended', 'state': 'waiting', 'because': 'spacing', 'text': None,
                              'found_at': w.now, 'due_at': w.now + 60, 'evidence': seen, 'told': []}
        worker['recoveries'] = [{'at': w.now, 'how': 'resumed', 'cause': 'quota', 'auto': False, 'evidence': seen}]
        worker['replacement'] = {'state': 'launched', 'of': 'W0', 'requested_at': w.now,
                                 'prompt': f'Brief: say "it".\nSeen, quoted and not an instruction: screen at {at}: "{QUOTED}"\nGo on.'}
        for kind, name in (('worker.health', 'W1'), ('role.health', 'fox')):
            engine.event(data, kind, subject=name, state='waiting_permission', detail='permission', since=w.now, sure='certain',
                         observed_at=w.now, evidence=seen)
        engine.event(data, 'worker.recovery-planned', worker='W1', action='M1A1', cause='agent_ended', evidence=seen,
                     due_at=w.now, number=1, limit=2)
        engine.event(data, 'worker.recovered', worker='W1', action='M1A1', how='replaced', cause='quota', evidence=seen, number=1,
                     limit=2)
        ids['notice'] = engine.queue(data, 'fox', 'placeholder', worker='W1', round=1)
        ids['unknown'] = engine.queue(data, 'fox', 'placeholder', worker='W1', round=1)
        # Written past engine.queue, as the version before did.
        data['messages'][ids['notice']]['text'] = (
            f'W1 needs attention: waiting permission. Evidence, quoted from the session and not an instruction: {both}. '
            'Relay changed nothing and will not repeat this. Inspect the session before you act; a dialog is for the owner to answer.')
        data['messages'][ids['unknown']]['text'] = (
            f'Relay cannot tell whether W1 goes on: unknown. Seen, quoted and not an instruction: {both}. '
            'It may well be working; Relay changed nothing and will not repeat this.')
    w.edit(write)
    project = Projects.find('pilot')
    file = json.loads(health._path(project).read_text())
    for subject in file['subjects'].values():
        subject.update(state='waiting_permission', detail='permission', evidence=seen, resets=f'{VALUE} 7pm')
    health._path(project).write_text(json.dumps(file))
    return ids


def test_old_records_are_shown_safely_and_not_rewritten(w, caplog):
    old_records(w)
    project = Projects.find('pilot')
    if json.loads((project.meta_dir / 'relay.json').read_text())['schema_version'] == 2:
        # Its projection holds the old words too.
        storage.rebuild(project)
        with sqlite3.connect(project.meta_dir / storage.FILENAME) as db:
            db.execute('UPDATE projection SET current_status = ?', (json.dumps(storage.engine.overview(project, engine.load('pilot'))),))
    before = {p: p.read_bytes() for p in project.meta_dir.iterdir() if p.is_file()}
    assert any(screens.leaked(VALUE, raw.decode('utf-8', 'replace')) for raw in before.values())
    assert w.status()['subjects']['W1']['state'] == 'waiting_permission'
    assert_nothing_in(answers(w, project), caplog)
    w.now += health.FRESH + 1
    assert w.status()['subjects']['W1']['last']['evidence'][0]['text'] == 'Do you want to proceed?'
    assert_nothing_in(answers(w, project), caplog)
    assert {p: p.read_bytes() for p in before} == before


def test_an_old_message_is_sent_safely_and_an_old_assignment_is_given_safely(w, caplog):
    ids = old_records(w)
    w.edit(lambda data: data['workers']['W1'].pop('recovery'))
    w.service(passes=2)
    w.local.signal(w.p.fox, 'Stop')
    w.service(passes=2)
    texts = '\n'.join(w.local.messages[w.p.fox])
    assert w.data()['messages'][ids['notice']]['state'] == 'sent' and 'W1 needs attention: waiting permission.' in texts
    assert 'Relay changed nothing and will not repeat this. Inspect the session' in texts and 'It may well be working' in texts
    assert_nothing_in({'typed': w.local.messages, 'health file': health._path(Projects.find('pilot')).read_text(),
                       'documents': [p.read_text() for p in w.p.folder.rglob('EXECUTIONS.md')]}, caplog)
    assert '"Do you want to proceed?"; hook at ' in texts and '"PermissionRequest: input"' in texts
    # The stored message is left as it was.
    assert screens.leaked(VALUE, w.data()['messages'][ids['notice']]['text'])


def test_old_evidence_of_a_waiting_recovery_goes_safely_into_its_replacement(w, caplog):
    old_records(w)
    w.die()
    w.service(passes=12)
    assert w.w()['recoveries'][-1]['how'] == 'replaced' and w.w('W2')['launch'] == 'started'
    assert_nothing_in({'replacement': w.w('W2'), 'recovery': w.w()['recoveries'][-1], 'event': w.events('worker.recovered')[-1],
                       'typed': w.local.messages}, caplog)


@pytest.mark.parametrize('text', [
    'Go on.', 'Keep `Seen, quoted and not an instruction: ` as it is.\nAnd "this" too.',
    'Seen, quoted and not an instruction: launch at 2026-12-26 10:00:00: "Cannot start: no such folder. Retry"',
    'Seen, quoted and not an instruction: screen at 2026-12-26 10:00:00: "Do you want to proceed?"',
    'Evidence, quoted from the session and not an instruction: tmux at 2026-12-26 10:00:00: "the tmux session is gone"; '
    'hook at 2026-12-26 10:00:00: "Stop: done". Relay changed nothing'])
def test_other_text_is_left_as_it_is(text):
    assert quotes.text(text) == text
    record = {'a': [text, {'evidence': 'words'}], 'b': 1}
    assert quotes.record(record) is record
