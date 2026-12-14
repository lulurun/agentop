"""start, send, read and stop on real tmux sessions of the codex and claude harnesses, run against disposable fake CLIs."""

import json
import shutil
import sys
import time

import pytest

from agentop import harnesses, ops
from agentop.core import Sessions, read_conversation
from agentop.core.tmux import Session
from tests.support.fixtures import catalogue_from_path, tmux_server

__all__ = ['tmux_server']

pytestmark = pytest.mark.skipif(shutil.which('tmux') is None, reason='needs tmux')

# A stand-in for each CLI: it prints the screen markers its harness waits for, records its argv, environment and
# folder, and writes every typed line and a reply into a transcript in the tool's own format.
FAKE = r'''#!{python}
import json, os, pathlib, sys, uuid, datetime
tool = {tool!r}
home = pathlib.Path(os.environ['HOME'])
argv = sys.argv[1:]
sid = argv[argv.index('--session-id') + 1] if '--session-id' in argv else str(uuid.uuid4())
(home / f'{{tool}}-{{os.getpid()}}.json').write_text(json.dumps({{
    'argv': argv, 'cwd': os.getcwd(), 'home': os.environ.get('HOME'), 'id': sid,
    'token': (home / ('.claude/.credentials.json' if tool == 'claude' else '.codex/auth.json')).read_text()}}))
now = lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
if tool == 'claude':
    log = home / '.claude' / 'projects' / 'fake' / f'{{sid}}.jsonl'
    def entry(role, text, n):
        content = text if role == 'user' else [{{'type': 'text', 'text': text}}]
        return {{'type': role, 'uuid': f'{{role}}-{{n}}', 'sessionId': sid, 'timestamp': now(), 'cwd': os.getcwd(),
                'message': {{'role': role, 'content': content}}}}
    print('Claude Code v9 fake')
    ready = 'shift+tab to cycle'
else:
    log = home / '.codex' / 'sessions' / '2026' / '12' / '14' / f'rollout-2026-12-14T00-00-00-{{sid}}.jsonl'
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({{'type': 'session_meta', 'timestamp': now(), 'payload': {{'id': sid, 'cwd': os.getcwd()}}}}) + '\n')
    def entry(role, text, n):
        kind = 'input_text' if role == 'user' else 'output_text'
        return {{'type': 'response_item', 'timestamp': now(), 'payload': {{
            'type': 'message', 'role': role, 'id': f'{{role}}-{{n}}', 'content': [{{'type': kind, 'text': text}}]}}}}
    print('>_ OpenAI Codex fake')
    ready = 'gpt · ' + os.getcwd() + ' · fake'
log.parent.mkdir(parents=True, exist_ok=True)
n = 0
while True:
    print(ready, flush=True)
    line = sys.stdin.readline()
    if not line or line.strip() == '/exit':
        break
    n += 1
    with log.open('a') as out:
        out.write(json.dumps(entry('user', line.strip(), n)) + '\n')
        out.write(json.dumps(entry('assistant', 'done: ' + line.strip(), n)) + '\n')
    print('done:', line.strip())
'''


@pytest.fixture
def cli(tmux_server, tmp_path, monkeypatch):
    bin_dir = tmp_path / 'bin'
    for tool in ('claude', 'codex'):
        path = bin_dir / tool
        path.write_text(FAKE.format(python=sys.executable, tool=tool))
        path.chmod(0o755)
    for credential in ('.claude/.credentials.json', '.codex/auth.json'):
        (tmp_path / credential).parent.mkdir(exist_ok=True)
        (tmp_path / credential).write_text('owner-native-credential')
    monkeypatch.delenv('CLAUDE_CONFIG_DIR', raising=False)
    monkeypatch.delenv('CODEX_HOME', raising=False)
    agents = [harnesses.get_agent('claude').__class__(), harnesses.get_agent('codex').__class__()]
    monkeypatch.setattr(harnesses, 'AGENTS', agents)
    catalogue_from_path(agents)
    # The fake has no thread log or exact footer for codex's thread lookup: it names its thread in the file it wrote.
    codex = agents[1]
    monkeypatch.setattr(codex, 'conversation_id', lambda pid: recorded(tmp_path, 'codex', pid).get('id') if pid else None)
    return tmp_path


def recorded(home, tool, pid):
    path = home / f'{tool}-{pid}.json'
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() > deadline:
            return {}
        time.sleep(0.05)
    return json.loads(path.read_text())


def wait(predicate, seconds=15):
    deadline = time.monotonic() + seconds
    while not (found := predicate()):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return found


@pytest.mark.parametrize('tool', ['codex', 'claude'])
@pytest.mark.parametrize('no_subagents', [False, True])
def test_start_send_read_stop_on_an_interactive_session(cli, tool, no_subagents):
    work = cli / 'work'
    work.mkdir()
    params = {'model': 'test-model', **({'no_subagents': True} if no_subagents else {})}
    started = ops.start(tool, str(work), 'W1', params, name=f'{tool}-worker')
    assert Session.has(started.name)
    session = Sessions.get(started.name)
    launch = recorded(cli, tool, session.pid)
    agent = harnesses.get_agent(tool)
    expected = agent._build_cmd(agent.launch_cmd, params).split()[1:]
    if tool == 'claude':
        at = launch['argv'].index('--session-id')
        assert launch['argv'][at + 1] == launch['id']
        del launch['argv'][at:at + 2]
    # agentop's own status hooks follow the tool's command, as for every managed session.
    assert launch['argv'][:len(expected)] == expected, launch['argv']
    assert 'sandbox' not in ' '.join(launch['argv'][len(expected):])
    assert (agent.no_subagents_flags in ' '.join(launch['argv'])) == no_subagents
    # The owner's own home, sign-in files and folder: nothing private, copied or hidden.
    assert launch['cwd'] == str(work) and launch['home'] == str(cli) and launch['token'] == 'owner-native-credential'

    session.send('first instruction')
    messages = wait(lambda: (m := session.messages()) and len(m) >= 2 and m)
    assert [(m.role, m.text) for m in messages] == [('user', 'first instruction'), ('assistant', 'done: first instruction')]
    session.send('second')
    wait(lambda: len(session.messages() or []) >= 4)
    saved = read_conversation(tool, session.conversation_id)
    assert [m.text for m in saved][-1] == 'done: second'

    ops.stop_session(started.name)
    wait(lambda: not Session.has(started.name))
    assert [m.text for m in read_conversation(tool, launch['id'])][-1] == 'done: second'
