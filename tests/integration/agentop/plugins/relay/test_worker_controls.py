"""Managed execution: worktrees, launch policy, audited scripts and process controls, through the real launch path."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from agentop.plugins.relay import delivery, engine, inside
from tests.integration.agentop.plugins.relay.test_worker_protection import (
    SECRET,
    Upstream,
    git,
    protected,
    repository,
    round_done,
    wait,
)
from tests.support.relay import document, local, relay_command

__all__ = ['local', 'protected']

pytestmark = pytest.mark.skipif(sys.platform != 'linux' or not Path('/usr/bin/bwrap').exists(),
                                reason='protected Workers are verified on Linux with bwrap')

AGENT = r'''#!/usr/bin/python3
import json, os, re, signal, subprocess, sys, time, urllib.request, uuid
from pathlib import Path

argv = sys.argv[1:]
prompt = (json.loads(sys.stdin.readline())["message"]["content"][0]["text"] if "-p" in sys.argv
          else sys.stdin.read())
claude = "-p" in argv
flag = "--resume" if claude else "resume"
resumed = argv[argv.index(flag) + 1] if flag in argv else None
thread = resumed or str(uuid.uuid4())
home = Path(os.environ["CLAUDE_CONFIG_DIR" if claude else "CODEX_HOME"])
memory = home / "fixture.json"
print(json.dumps({"type": "system", "subtype": "init", "session_id": thread} if claude
                 else {"type": "thread.started", "thread_id": thread}), flush=True)
if resumed:
    spec, result = json.loads(memory.read_text())
else:
    spec = json.loads(prompt.split("SPEC=", 1)[1].splitlines()[0])
    result = re.search(r"Write the result to (\S+?)\. Preserve", prompt).group(1)
    memory.write_text(json.dumps([spec, result]))

if "linger" in spec:
    marker = Path(spec["linger"]["marker"])

    def on_stop(number, _):
        marker.write_text(signal.Signals(number).name + "\n")
        sys.exit(0)

    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.SIG_IGN if spec["linger"].get("ignore") else on_stop)
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                                                        "text": "working \u001b[31mred\u0007"}}), flush=True)
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", spec["linger"]["tag"]],
                     start_new_session=True)
    time.sleep(120)

found = {"argv": argv, "cwd": os.getcwd(), "prompt": prompt, "resumed": resumed}


def shell(command, cwd=None):
    done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, cwd=cwd)
    return {"code": done.returncode, "out": done.stdout, "err": done.stderr[-400:]}


for name, path in spec.get("write", {}).items():
    found[name] = shell(f"echo worker >> '{path}'")
for name, command in spec.get("shell", {}).items():
    found[name] = shell(command)
for name, request in spec.get("requests", {}).items():
    base = os.environ["ANTHROPIC_BASE_URL"] if claude else next(
        a for a in argv if a.startswith("model_providers.relay=")).split('base_url="')[1].split('"')[0]
    header = "X-Claude-Code-Session-Id" if claude else "thread-id"
    sent = {"Authorization": "Bearer x"}
    who = request.get("thread", "own")
    if who:
        sent[header] = thread if who == "own" else who
    body = json.dumps({"tools": [{"name": t} for t in request.get("tools", [])],
                       "input": [{"type": "additional_tools", "tools": [
                           {"name": "space", "tools": [{"name": t} for t in request.get("nested", [])]}]}]})
    path = "/v1/messages" if claude else "/responses"
    try:
        with urllib.request.urlopen(urllib.request.Request(base + path, data=body.encode(), headers=sent,
                                                           method="POST"), timeout=10) as reply:
            found[name] = reply.status
    except urllib.error.HTTPError as exc:
        found[name] = exc.code

Path(result).write_text("evidence\n")
Path(spec["output"]).write_text(json.dumps(found))
done = subprocess.run(["agentop", "relay", "worker", "report", "--summary", "done"], capture_output=True, text=True)
if done.returncode:
    print(done.stderr, file=sys.stderr)
    sys.exit(9)
print(json.dumps({"type": "result", "is_error": False} if claude else
                 {"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1}}), flush=True)
'''

COMMIT = 'echo {0} > {0}.txt && git add {0}.txt && git commit -qm {0}'


@pytest.fixture
def managed(protected):
    local = protected.local
    for name in ('codex', 'claude'):
        (local.root / 'bin' / name).write_text(AGENT)
    local.here.session = protected.pilot.fox
    folder = protected.project.dir
    protected.folder = folder
    protected.repo = repository(folder / 'code' / 'repo')
    return protected


def fox(env, *args, code=0):
    env.local.here.session = env.pilot.fox
    return relay_command(env.local, 'fox', *args, code=code)


def start(env, action, spec, *args, tool='codex', code=0):
    return fox(env, 'execute', action, '--brief', 'SPEC=' + json.dumps(spec), '--tool', tool, *args, code=code)


def run_script(env, action, *argv, options=()):
    # Everything after --cmd belongs to the script, so --json comes first.
    env.local.here.session = env.pilot.fox
    return env.local.run('relay', 'fox', 'run-script', action, '--json', *options, '--cmd', *argv)


def tagged(tag):
    return [p for p in psutil.process_iter(['cmdline', 'status'])
            if tag in (p.info['cmdline'] or []) and p.info['status'] != psutil.STATUS_ZOMBIE]


def read(path):
    return json.loads(Path(path).read_text())


def settled_tree(wid):
    return lambda data: data['worktrees'][wid]['state'] in ('removed', 'retained')


def lingering(env, action, *, ignore=False, args=()):
    tag = f'linger-{env.port}-{action}-{ignore}'
    marker = env.folder / 'results' / f'{action}.term'
    marker.unlink(missing_ok=True)
    wid = start(env, action, {'linger': {'tag': tag, 'marker': str(marker), 'ignore': ignore}}, *args)['worker']
    wait(lambda _: tagged(tag))
    return wid, tag, marker


def test_worktree_and_script_controls_are_bounded(managed, monkeypatch):
    from agentop.plugins.relay import control, controlled, gitops, worktrees

    env, folder, repo, root = managed, managed.folder, managed.repo, managed.local.root
    head = git(repo, 'rev-parse', 'HEAD')

    # Outside-path denial and unusable repositories are refused before anything is recorded.
    outside = repository(root / 'elsewhere')
    (folder / 'escape').symlink_to(outside)
    filtered = repository(folder / 'code' / 'filtered')
    git(filtered, 'config', 'filter.x.smudge', 'false')
    for args, text in ((['--worktree', str(outside)], 'outside the registered work areas'),
                       (['--worktree', 'escape'], 'outside the registered work areas'),
                       (['--worktree', 'code'], 'not the top of a Git repository'),
                       (['--worktree', 'code/filtered'], 'runs or includes programs'),
                       (['--worktree', 'code/repo', '--base', 'no-such'], 'is not a commit')):
        assert text in start(env, 'M1A1', {}, *args, code=3).err
    assert not engine.load('pilot')['workers'] and not engine.load('pilot').get('worktrees')

    # A sibling which leaves uncommitted work.
    output = folder / 'results' / 'sibling.json'
    sibling = start(env, 'M1A2', {'output': str(output), 'shell': {'leave': 'echo keep > uncommitted.txt'}},
                    '--worktree', 'code/repo')
    one = sibling['worker']
    wait(round_done(one, 1))
    other = Path(sibling['worktree']['path'])
    assert other == folder / 'relay-worktrees' / one and read(output)['cwd'] == str(other)

    output = folder / 'results' / 'own.json'
    spec = {
        'output': str(output),
        'write': {'sibling': str(other / 'uncommitted.txt'), 'main': str(repo / 'file'),
                  'config': str(repo / '.git' / 'config'), 'ref': str(repo / '.git' / 'refs' / 'heads' / 'main'),
                  'project': str(folder / 'code' / 'new'), 'own': 'scratch.log'},
        'shell': {'commit': COMMIT.format('mine') + ' && rm scratch.log', 'log': 'git log --format=%s'},
        'requests': {'plain': {'tools': ['exec']}, 'spawn': {'tools': ['spawn_agent']},
                     'nested': {'nested': ['followup_task']}, 'child': {'thread': 'another-conversation'},
                     'anonymous': {'thread': None}},
    }
    started = start(env, 'M1A1', spec, '--worktree', 'code/repo', '--base', head, '--no-subagents')
    two, tree = started['worker'], started['worktree']
    wait(round_done(two, 1))
    found = read(output)

    # Only the Worker's own checkout is writable: not its sibling, the main checkout or shared metadata.
    for name in ('sibling', 'main', 'config', 'ref', 'project'):
        assert found[name]['code'] != 0, (name, found[name])
    assert found['own']['code'] == 0 and found['commit']['code'] == 0, found['commit']
    assert found['log']['out'].splitlines() == ['mine', 'one']
    assert (repo / 'file').read_text() == 'one\n' and git(repo, 'rev-parse', 'HEAD') == head
    assert git(repo, 'log', '-1', '--format=%s', tree['branch']) == 'mine'
    record = engine.load('pilot')['worktrees'][two]
    assert (record['repo'], record['base'], record['path'], record['branch']) == (
        str(repo), head, str(folder / 'relay-worktrees' / two), f'relay/pilot/P1-M1A1-{two}')
    assert record['exported'] == git(repo, 'rev-parse', tree['branch'])

    # Subagent guard: provider tools and other conversations never reach the provider.
    assert (found['plain'], found['spawn'], found['nested'], found['child'], found['anonymous']) == (
        200, 403, 403, 403, 403)
    assert len(Upstream.seen) == 1
    assert 'agents.enabled=false' in found['argv'] and '--skip-git-repo-check' not in found['argv']
    assert 'Subagents are disabled' in found['prompt']
    denied = [e for e in engine.load('pilot')['events'] if e['kind'] == 'worker.denied' and e['denied'] == 'subagent']
    assert len(denied) == 4

    # Cleanup: the clean worktree goes, the branch stays; uncommitted work is kept.
    fox(env, 'signoff', 'M1A1', '--checked', 'Commit inspected')
    fox(env, 'give-up', 'M1A2', '--learned', 'Left work behind')
    data = wait(settled_tree(two))
    data = wait(settled_tree(one))
    assert data['worktrees'][two]['state'] == 'removed' and not Path(tree['path']).exists()
    assert git(repo, 'log', '-1', '--format=%s', tree['branch']) == 'mine'
    assert data['worktrees'][one]['state'] == 'retained'
    assert 'uncommitted' in data['worktrees'][one]['retained_reason']
    assert (other / 'uncommitted.txt').read_text() == 'keep\n'

    # Scripts: arguments are passed as they are, without a shell or ambient variables.
    monkeypatch.setenv('OWNER_TOKEN', SECRET)
    done = run_script(env, 'M1A2', 'printf', '%s\\n', '$HOME', '*', '; rm -rf x', '$(id)')
    assert done['exit'] == 0 and done['stdout_tail'].splitlines() == ['$HOME', '*', '; rm -rf x', '$(id)']
    done = run_script(env, 'M1A2', 'env', options=['--env', 'GIVEN=yes'])
    assert 'GIVEN=yes' in done['stdout_tail'] and SECRET not in done['stdout_tail']
    assert done['executable'] == str(Path('/usr/bin/env').resolve())
    assert done['hashes']['/usr/bin/env'] == hashlib.sha256(Path('/usr/bin/env').read_bytes()).hexdigest()

    target = root / 'script-outside'
    done = run_script(env, 'M1A2', '/bin/sh', '-c', f'echo x > {target}')
    # The sandbox has a private /tmp, so the write may succeed there; nothing reaches the host.
    assert not target.exists()
    done = run_script(env, 'M1A2', '/bin/sh', '-c', 'echo x >> code/repo/.git/config')
    assert done['exit'] != 0 and 'x\n' not in (folder / 'code/repo/.git/config').read_text()
    done = run_script(env, 'M1A2', '/bin/sh', '-c', 'echo x >> AGENTS.md')
    assert done['exit'] == 0 and (folder / 'AGENTS.md').read_text().endswith('x\n')
    assert 'not a folder in the work areas' in fox(env, 'run-script', 'M1A2', '--cwd', str(root), '--cmd', 'true',
                                                   code=3).err

    script = folder / 'code' / 'check.sh'
    script.write_text('#!/bin/sh\necho out\necho err >&2\nexit 7\n')
    script.chmod(0o755)
    done = run_script(env, 'M1A2', './check.sh', options=['--cwd', 'code'])
    assert done['exit'] == 7 and done['state'] == 'finished' and not done['timed_out']
    assert done['hashes'][str(script)] == hashlib.sha256(script.read_bytes()).hexdigest()
    assert done['stdout']['sha256'] == hashlib.sha256(b'out\n').hexdigest()
    assert done['stderr']['sha256'] == hashlib.sha256(b'err\n').hexdigest()
    assert Path(done['stdout']['path']).read_bytes() == b'out\n' and '.project' in done['stdout']['path']
    assert done['started_at'] <= done['ended_at'] and done['launch_id'] and done['grant'] is None

    tag = f'script-{env.port}'
    began = time.monotonic()
    done = run_script(env, 'M1A2', '/bin/sh', '-c',
                      f'setsid sleep 60 & python3 -c "import time; time.sleep(60)" {tag} & sleep 60',
                      options=['--timeout', '1'])
    assert done['timed_out'] and done['exit'] is None and time.monotonic() - began < 20
    assert not tagged(tag)
    kinds = [e['kind'] for e in engine.load('pilot')['events']]
    assert kinds.count('script.started') == kinds.count('script.finished') == 7

    # A recorded pid which now names another process is never signalled.
    sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
    try:
        identity = controlled.protected_identity(sleeper.pid)
        stale = {**identity, 'started': identity['started'] - 100}
        data = engine.load('pilot')
        data['workers']['W9'] = {'id': 'W9', 'plan': 'P1', 'action': 'M1A2', 'coordinator': 'fox', 'status': 'open',
                                 'controlled': True, 'tool': 'codex', 'session': 'gone',
                                 'rounds': [{'round': 1, 'reservation': 'a' * 32}]}
        data.setdefault('supervised', {})['a' * 32] = {
            'id': 'a' * 32, 'worker': 'W9', 'plan': 'P1', 'action': 'M1A2', 'round': 1, 'state': 'running',
            'amounts': {}, 'identity': stale, 'stale_seconds': 60}
        engine.save('pilot', data)
        assert fox(env, 'stop-worker', 'W9', '--reason', 'Old record')['outcome'] == 'identity-mismatch'
        assert control.stop_process({**identity, 'boot': 'another-boot'}) == 'identity-mismatch'
        assert sleeper.poll() is None
        data = engine.load('pilot')
        del data['workers']['W9'], data['supervised']['a' * 32]
        engine.save('pilot', data)

        # A real stop: the Codex interrupt reaches the provider, the tree goes, the unrelated process stays.
        wid, tag, marker = lingering(env, 'M1A2')
        result = fox(env, 'stop-worker', wid, '--reason', 'Looping')
        assert result['outcome'] == 'terminated' and result['status'] == 'open'
        assert marker.read_text() == 'SIGINT\n' and not tagged(tag) and sleeper.poll() is None
        data = wait(lambda d: d['workers'][wid].get('launch') == 'operator-stopped')
        assert data['workers'][wid]['operator_stop']['reason'] == 'Looping'
        assert any(e['kind'] == 'worker.operator-stopped' and e['outcome'] == 'terminated' for e in data['events'])
        fox(env, 'give-up', 'M1A2', '--learned', 'Stopped')
    finally:
        sleeper.kill()
        sleeper.wait()

    # An unknown Git lock is reported with what is known, and left alone.
    monkeypatch.setattr(gitops, 'LOCK_WAIT_SECONDS', 0.3)
    data = engine.load('pilot')
    lock = repo / '.git' / 'config.lock'
    lock.write_text('unknown\n')
    tree = {'id': 'T', 'repo': str(repo), 'path': str(folder / 'relay-worktrees' / 'T'), 'branch': 'relay/pilot/t',
            'base': head, 'exported': head}
    with pytest.raises(gitops.Locked, match='no process found holding it') as caught:
        worktrees.create('pilot', tree)
    assert 'left in place' in str(caught.value) and lock.read_text() == 'unknown\n'
    with lock.open() as _held, pytest.raises(gitops.Locked, match=f'held by pid {os.getpid()}'):
        worktrees.create('pilot', tree)
    lock.unlink()

    # A launch interrupted before any supervisor claimed it starts nothing later.
    with monkeypatch.context() as patch:
        patch.setattr(controlled, 'launch', lambda project, rid: None)
        wid = start(env, 'M1A2', {}, '--worktree', 'code/repo')['worker']
        delivery.tick('pilot')
    data = engine.load('pilot')
    rid = data['workers'][wid]['rounds'][0]['reservation']
    assert data['supervised'][rid]['state'] == 'launching'
    data['supervised'][rid]['launching_at'] -= 3600
    engine.save('pilot', data)
    delivery.tick('pilot')
    data = engine.load('pilot')
    assert data['workers'][wid]['launch'] == 'denied' and 'interrupted' in data['workers'][wid]['error']
    assert any('was not started' in m['text'] for m in data['messages'].values())
    subprocess.run([sys.executable, '-m', controlled.__name__, 'pilot', rid], start_new_session=True, timeout=30,
                   check=True)
    assert not controlled.stream_path(rid).exists() and not (folder / 'relay-worktrees' / wid).exists()
    fox(env, 'give-up', 'M1A2', '--learned', 'Dispatch again')
    wait(settled_tree(wid))

    # A launch interrupted after the worktree was added adopts it.
    with monkeypatch.context() as patch:
        patch.setattr(controlled, 'launch', lambda project, rid: None)
        wid = start(env, 'M1A2', {'output': str(output)}, '--worktree', 'code/repo')['worker']
    record = engine.load('pilot')['worktrees'][wid]
    worktrees.create('pilot', record)
    worktrees.create('pilot', record)
    (Path(record['path']) / 'from-before').write_text('kept\n')
    wait(round_done(wid, 1))
    assert (Path(record['path']) / 'from-before').read_text() == 'kept\n'


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_rounds_and_fresh_replacements_keep_the_checkout_and_launch_policy(managed, tool):
    env, repo = managed, managed.repo
    output = env.folder / 'results' / 'rounds.json'
    spec = {'output': str(output), 'shell': {'commit': 'date +%s%N >> log && git add log && git commit -qm round'},
            'requests': {'spawn': {'tools': ['Task' if tool == 'claude' else 'spawn_agent']}, 'plain': {}}}
    first = start(env, 'M1A1', spec, '--worktree', 'code/repo', '--no-subagents', tool=tool)
    wid, branch = first['worker'], first['worktree']['branch']
    wait(round_done(wid, 1))
    fox(env, 'push-back', 'M1A1', '--gap', 'Again')
    wait(round_done(wid, 2))
    found = read(output)
    assert found['resumed'] and (found['spawn'], found['plain']) == (403, 200)
    assert git(repo, 'rev-list', '--count', branch) == '3'
    if tool == 'claude':
        assert found['argv'][found['argv'].index('--tools') + 1] == 'Bash,Read,Edit,Write,Glob,Grep'

    fresh = fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'Start over')['worker']
    data = wait(round_done(fresh, 1))
    found = read(output)
    assert found['resumed'] is None and found['cwd'] == first['worktree']['path'] and found['spawn'] == 403
    assert data['workers'][fresh]['worktree'] == wid and data['workers'][fresh]['no_subagents']
    assert data['worktrees'][wid]['worker'] == fresh and data['worktrees'][wid]['state'] == 'ready'
    assert git(repo, 'rev-list', '--count', branch) == '4'


def test_commits_survive_a_branch_moved_outside_the_worker(managed):
    env, repo = managed, managed.repo
    output = env.folder / 'results' / 'moved.json'
    spec = {'output': str(output), 'shell': {'commit': 'date +%s%N >> log && git add log && git commit -qm round',
                                             'log': 'git log --format=%s'}}
    first = start(env, 'M1A1', spec, '--worktree', 'code/repo')
    wid, path, branch = first['worker'], Path(first['worktree']['path']), first['worktree']['branch']
    wait(round_done(wid, 1))
    (path / 'host').write_text('host\n')
    git(path, 'add', 'host')
    git(path, 'commit', '-qm', 'host fix')
    fox(env, 'push-back', 'M1A1', '--gap', 'Again')
    wait(round_done(wid, 2))
    assert read(output)['log']['out'].splitlines() == ['round', 'host fix', 'round', 'one']
    assert git(repo, 'log', '--format=%s', branch).splitlines() == ['round', 'host fix', 'round', 'one']
    # The first round's Git directory is set aside, not deleted.
    from agentop.plugins.relay import worktrees

    folder = worktrees.private_folder('pilot', engine.load('pilot')['worktrees'][wid])
    assert list(folder.glob('git.kept-*'))


def test_ignored_files_and_unimported_commits_keep_the_worktree(managed, monkeypatch):
    env, repo = managed, managed.repo
    (repo / '.gitignore').write_text('*.cache\n')
    git(repo, 'add', '.gitignore')
    git(repo, 'commit', '-qm', 'ignore')
    output = env.folder / 'results' / 'kept.json'
    first = start(env, 'M1A1', {'output': str(output), 'shell': {'make': 'echo x > build.cache'}},
                  '--worktree', 'code/repo')
    wait(round_done(first['worker'], 1))
    fox(env, 'signoff', 'M1A1', '--checked', 'Looked')
    data = wait(settled_tree(first['worker']))
    assert data['worktrees'][first['worker']]['state'] == 'retained'
    assert (Path(first['worktree']['path']) / 'build.cache').read_text() == 'x\n'
    # Another Worker must not write into a retained checkout.
    output = env.folder / 'results' / 'after.json'
    second = start(env, 'M1A2', {'output': str(output), 'write': {
        'retained': str(Path(first['worktree']['path']) / 'build.cache'), 'project': str(env.folder / 'code' / 'ok')}})
    wait(round_done(second['worker'], 1))
    assert read(output)['retained']['code'] != 0 and read(output)['project']['code'] == 0


def test_non_git_folder_launch_and_plan_launch_defaults(managed):
    env, folder = managed, managed.folder
    for tool, action in (('codex', 'M1A1'), ('claude', 'M1A2')):
        output = folder / 'results' / f'{tool}.json'
        wid = start(env, action, {'output': str(output)}, tool=tool)['worker']
        wait(round_done(wid, 1))
        found = read(output)
        assert found['cwd'] == str(folder)
        assert ('--skip-git-repo-check' in found['argv']) == (tool == 'codex')
        assert '--tools' not in found['argv'] and not engine.load('pilot')['workers'][wid].get('no_subagents')
        fox(env, 'signoff', action, '--checked', 'Ran outside Git')

    plan = document(3)
    plan['launch'] = {'no_subagents': True, 'worktree': 'code/repo'}
    plan['milestones'][0]['actions'][1]['launch'] = {'no_subagents': False, 'worktree': 'code/other'}
    repository(folder / 'code' / 'other')
    env.local.here.session = env.pilot.paxton
    source = env.local.root / 'defaults.json'
    for bad in ({'unknown': 1}, {'no_subagents': 'yes'}, {'worktree': ''}):
        source.write_text(json.dumps({**plan, 'launch': bad}))
        relay_command(env.local, 'paxton', 'new-plan', str(source), '--approval', 'ok', code=2)
    source.write_text(json.dumps(plan))
    relay_command(env.local, 'paxton', 'new-plan', str(source), '--approval', 'Owner approved')
    data = engine.load('pilot')
    assert engine.launch_policy(data, 'M1A1') == {'no_subagents': True, 'worktree': 'code/repo', 'base': None}
    # An action or command may choose another repository, never loosen the no-subagents default.
    assert engine.launch_policy(data, 'M1A2') == {'no_subagents': True, 'worktree': 'code/other', 'base': None}
    assert engine.launch_policy(data, 'M1A2', {'no_subagents': False})['no_subagents']
    started = start(env, 'M1A2', {'output': str(folder / 'results' / 'default.json')})
    assert started['worktree']['repo'] == str(folder / 'code' / 'other')
    assert engine.load('pilot')['workers'][started['worker']]['no_subagents']
    wait(round_done(started['worker'], 1))


def test_stop_escalates_when_term_is_not_enough(managed, monkeypatch):
    from agentop.plugins.relay import control

    env = managed
    wid, tag, marker = lingering(env, 'M1A1', ignore=True)
    began = time.monotonic()
    assert fox(env, 'stop-worker', wid, '--reason', 'Ignores TERM')['outcome'] == 'terminated'
    assert time.monotonic() - began < 20 and not tagged(tag) and not marker.exists()

    wid, tag, _ = lingering(env, 'M1A2', ignore=True)
    data = engine.load('pilot')
    identity = data['supervised'][data['workers'][wid]['rounds'][0]['reservation']]['identity']
    supervisor = psutil.Process(identity['pid'])
    # A supervisor which cannot act: the whole verified group is killed instead.
    supervisor.suspend()
    monkeypatch.setattr(control, 'ESCALATE_SECONDS', 1)
    assert fox(env, 'stop-worker', wid, '--reason', 'Wedged')['outcome'] == 'killed'
    assert not tagged(tag)
    assert fox(env, 'stop-worker', wid, '--reason', 'Again')['outcome'] in ('not-running', 'terminated')


def test_stop_before_launch_and_wrong_callers_change_nothing(managed, monkeypatch):
    from agentop.plugins.relay import controlled

    env = managed
    monkeypatch.setattr(controlled, 'launch', lambda project, rid: None)
    wid = start(env, 'M1A1', {})['worker']
    env.local.here.session = env.pilot.paxton
    relay_command(env.local, 'fox', 'stop-worker', wid, '--reason', 'Not mine', code=3)
    env.local.run('relay', 'fox', 'run-script', 'M1A1', '--cmd', 'true', code=3)
    assert not engine.load('pilot').get('scripts') and 'operator_stop' not in engine.load('pilot')['workers'][wid]
    def refused(action, *args, code):
        env.local.here.session = env.pilot.fox
        env.local.run('relay', 'fox', 'run-script', action, *args, code=code)

    refused('M9A9', '--cmd', 'true', code=3)
    refused('M1A1', '--cmd', 'no-such-program', code=3)
    refused('M1A1', '--timeout', '100000', '--cmd', 'true', code=2)
    refused('M1A1', '--env', 'HOME=/root', '--cmd', 'true', code=2)
    refused('M1A1', '--cmd', code=2)
    fox(env, 'stop-worker', 'W7', '--reason', 'Unknown', code=3)
    assert fox(env, 'stop-worker', wid, '--reason', 'Before launch')['outcome'] == 'not-started'
    delivery.tick('pilot')
    assert engine.load('pilot')['workers'][wid]['launch'] == 'operator-stopped'


def test_tail_is_read_only_and_strips_control_characters(managed):
    env = managed
    wid, tag, _ = lingering(env, 'M1A1')
    before = (engine.load('pilot')['workers'], engine.load('pilot')['messages'])
    status = env.local.run('relay', 'status', '--json')
    assert f'worker tail {wid}' in status['live_output'][wid]
    env.local.here.session = env.pilot.paxton
    shown = relay_command(env.local, 'worker', 'tail', wid)
    assert shown['read_only'] and shown['state'] == 'running'
    assert any(line.startswith('item.completed agent_message: working') for line in shown['lines'])
    assert all(line.isprintable() for line in shown['lines'])
    raw = relay_command(env.local, 'worker', 'tail', wid, '--raw', '--lines', '1')
    assert len(raw['lines']) == 1 and raw['lines'][0].startswith('{') and raw['lines'][0].isprintable()
    assert (engine.load('pilot')['workers'], engine.load('pilot')['messages']) == before and tagged(tag)
    # A protected Worker's shim has no tail: the view is for coordinators and the owner.
    assert inside.parse(['relay', 'worker', 'tail', wid]) is None

    followed = []
    env.local.here.session = None
    stopper = threading.Timer(1, lambda: fox_stop(env, wid))
    from agentop.plugins.relay import control

    _, offset = control.tail(engine.load('pilot'), wid)
    stopper.start()
    control.follow('pilot', wid, 0, followed.append)
    stopper.join()
    assert any('agent_message' in line for line in followed) and offset


def fox_stop(env, wid):
    """Stop outside the CLI: the follower owns the captured streams."""
    from agentop.plugins.relay import control, relay

    with relay.locked('pilot'):
        data = engine.load('pilot')
        record = control.request_stop(data, wid, 'Done watching', None)
        engine.save('pilot', data)
    control.stop_process(record['target'])
    delivery.tick('pilot')


def test_state_lock_wait_is_bounded_and_names_the_holder(managed, monkeypatch):
    from agentop.plugins.relay import relay

    path = managed.folder / '.project' / 'relay.lock'
    holder = subprocess.Popen([sys.executable, '-c',
                               ('import fcntl, sys, time\nf = open(sys.argv[1], "a")\nfcntl.flock(f, fcntl.LOCK_EX)\n'
                                'print(flush=True)\ntime.sleep(60)'), str(path)], stdout=subprocess.PIPE)
    try:
        holder.stdout.readline()
        monkeypatch.setattr(relay, 'LOCK_WAIT_SECONDS', 0.3)
        began = time.monotonic()
        with pytest.raises(relay.Conflict, match=f'held by pid {holder.pid}'), relay.locked('pilot'):
            pass
        assert time.monotonic() - began < 5 and path.exists() and holder.poll() is None
    finally:
        holder.kill()
        holder.wait()


def test_host_commands_are_bounded_with_their_descendants(managed, monkeypatch):
    from agentop.plugins.relay import gitops, grants

    tag = f'bounded-{managed.port}'
    monkeypatch.setattr(grants, 'EXECUTION_SECONDS', 1)
    began = time.monotonic()
    command = f'{sys.executable} -c "import time; time.sleep(60)" {tag} & sleep 60'
    assert grants.run(['/bin/sh', '-c', command], str(managed.folder), dict(os.environ))['output'] == 'Timed out'
    assert time.monotonic() - began < 15 and not tagged(tag)
    git(managed.repo, 'config', 'alias.wait', '!sleep 60')
    with pytest.raises(gitops.GitError, match='did not finish within 1s'):
        gitops.git(managed.repo, 'wait', timeout=1)


def test_a_script_whose_launcher_vanished_is_recorded_interrupted(managed):
    env = managed
    data = engine.load('pilot')
    data['scripts'] = {'S1': {'id': 'S1', 'launch_id': 'x', 'plan': 'P1', 'action': 'M1A1', 'state': 'running',
                              'runner': {'pid': os.getpid(), 'started': 1.0}}}
    engine.save('pilot', data)
    delivery.tick('pilot')
    data = engine.load('pilot')
    assert data['scripts']['S1']['state'] == 'interrupted'
    assert env.local.run('relay', 'status', 'S1', '--json')['record']['state'] == 'interrupted'


def test_schema_two_records_without_execution_controls_load_unchanged(managed):
    from agentop.core import Projects

    path = Projects.meta_dir('pilot') / 'relay.json'
    data = json.loads(path.read_text())
    assert not {'worktrees', 'scripts'} & set(data)
    data['workers']['W1'] = {'id': 'W1', 'plan': 'P1', 'action': 'M1A1', 'status': 'accepted', 'coordinator': 'fox',
                             'tool': 'codex', 'session': 'old', 'rounds': [{'round': 1}], 'stopped': True,
                             'opened_at': time.time()}
    path.write_text(json.dumps(data))
    delivery.tick('pilot')
    after = json.loads(path.read_text())
    assert after['workers'] == data['workers'] and after['plans'] == data['plans']
    assert not {'worktrees', 'scripts'} & set(after)
    status = managed.local.run('relay', 'status', '--json')
    assert status['worktrees'] == [] and status['scripts'] == []
    path.write_text(json.dumps({**after, 'worktrees': []}))
    with pytest.raises(Exception, match='Invalid worktrees'):
        engine.load('pilot')


def test_a_running_worker_cannot_write_into_a_later_worktree(managed):
    env = managed
    assert not (env.folder / 'relay-worktrees').exists()
    later = env.folder / 'relay-worktrees' / 'W2'
    ready, go = env.folder / 'results' / 'ready', env.folder / 'results' / 'go'
    output = env.folder / 'results' / 'early.json'
    wait_then_write = (f'touch {ready}; i=0; while [ ! -e {go} ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done; '
                       f'test -d {later} && echo x >> {later}/file')
    first = start(env, 'M1A1', {'output': str(output), 'shell': {'late': wait_then_write}})
    wait(lambda _: ready.exists())
    second = start(env, 'M1A2', {'output': str(env.folder / 'results' / 'late.json')}, '--worktree', 'code/repo')
    wait(round_done(second['worker'], 1))
    assert second['worktree']['path'] == str(later)
    go.touch()
    wait(round_done(first['worker'], 1))
    found = read(output)['late']
    assert found['code'] != 0 and 'Read-only' in found['err'] and (later / 'file').read_text() == 'one\n'


def test_commits_which_cannot_be_imported_are_reported_and_kept(managed, monkeypatch):
    from agentop.plugins.relay import gitops, worktrees

    env, repo = managed, managed.repo
    first = start(env, 'M1A1', {'output': str(env.folder / 'results' / 'locked.json')}, '--worktree', 'code/repo')
    wid, branch = first['worker'], first['worktree']['branch']
    wait(round_done(wid, 1))
    record = engine.load('pilot')['worktrees'][wid]
    private = worktrees.private_folder('pilot', record) / 'git'
    subprocess.run(['git', f'--git-dir={private}', f'--work-tree={record["path"]}', '-c', 'user.name=t',
                    '-c', 'user.email=t@example.invalid', 'commit', '--allow-empty', '-qm', 'unimported'], check=True)
    lock = repo / '.git' / f'refs/heads/{branch}.lock'
    lock.write_text('unknown\n')
    monkeypatch.setattr(gitops, 'LOCK_WAIT_SECONDS', 0.3)
    fox(env, 'signoff', 'M1A1', '--checked', 'Looked')
    data = wait(settled_tree(wid))
    tree = data['worktrees'][wid]
    assert tree['state'] == 'retained' and '.lock' in tree['retained_reason'] and lock.read_text() == 'unknown\n'
    assert Path(record['path']).is_dir() and private.is_dir() and git(repo, 'log', '-1', '--format=%s', branch) == 'one'
    # Once the lock is gone the commit can still be imported: nothing was discarded.
    lock.unlink()
    worktrees.export('pilot', tree)
    assert git(repo, 'log', '-1', '--format=%s', branch) == 'unimported'


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_subagents_follow_the_no_subagents_policy(tool, tmp_path):
    from agentop.plugins.relay import confine, controlled

    policy = confine.Policy([tmp_path])
    allowed = controlled.argv({'tool': tool, 'model': None}, policy)
    alone = controlled.argv({'tool': tool, 'model': None, 'no_subagents': True}, policy)
    if tool == 'codex':
        assert 'agents.enabled=false' not in allowed and 'features.multi_agent=false' not in allowed
        assert 'agents.enabled=false' in alone and 'features.multi_agent=false' in alone
    else:
        assert '--tools' not in allowed
        assert alone[alone.index('--tools') + 1] == controlled.CLAUDE_TOOLS


class Rounds:
    """Synthetic Worker rounds and their provider output, for the tail view alone."""

    def __init__(self, tmp_path, monkeypatch, states):
        from agentop.plugins.relay import control, controlled, relay

        self.folder = tmp_path
        self.data = {'workers': {'W1': {'id': 'W1', 'status': 'open', 'rounds': []}}, 'supervised': {}}
        for number, state in enumerate(states, 1):
            rid = f'r{number}'
            self.data['workers']['W1']['rounds'].append({'reservation': rid})
            self.data['supervised'][rid] = {'id': rid, 'state': state}
        monkeypatch.setattr(controlled, 'stream_path', lambda rid: tmp_path / rid / 'provider.jsonl')
        monkeypatch.setattr(relay, 'load', lambda _name: json.loads(json.dumps(self.data)))
        monkeypatch.setattr(control.time, 'sleep', lambda _s: self.step())
        self.steps = []
        self.control = control

    def write(self, number, *texts, mode='a'):
        path = self.folder / f'r{number}' / 'provider.jsonl'
        path.parent.mkdir(exist_ok=True)
        with path.open(mode) as stream:
            for text in texts:
                stream.write(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}})
                             + '\n')
        return path

    def step(self):
        if not self.steps:
            pytest.fail('follow did not finish')
        self.steps.pop(0)()

    def follow(self, view, offset):
        out = []
        self.control.follow('pilot', 'W1', offset, out.append, number=view['round'])
        return out


def test_tail_labels_a_previous_round_and_follow_switches_to_the_current_one(tmp_path, monkeypatch):
    env = Rounds(tmp_path, monkeypatch, ['settled', 'launching'])
    env.write(1, 'old answer')
    view, offset = env.control.tail(env.data, 'W1')
    assert (view['round'], view['current_round'], view['source']) == (1, 2, 'recorded snapshot')
    assert view['state'] == 'settled' and view['worker_status'] == 'open'
    assert any('round 2 has no provider output yet' in w and 'earlier round 1' in w for w in view['warnings'])
    assert env.control.header(view) == '== W1 round 1 of 2 [recorded snapshot; round settled; Worker open] =='

    def start():
        env.data['supervised']['r2']['state'] = 'running'
        env.write(2, 'new work')

    def finish():
        env.data['supervised']['r2']['state'] = 'settled'

    env.steps = [lambda: None, start, lambda: None, finish]
    out = env.follow(view, offset)
    assert out == ['== round 1 is over (settled) ==',
                   '== W1 round 2 of 2 [live stream; round running; Worker open] ==',
                   'item.completed agent_message: new work',
                   '== round 2 is over (settled); Worker open ==']
    assert not any('old answer' in line for line in out)


def test_tail_and_follow_warn_when_output_is_truncated(tmp_path, monkeypatch):
    env = Rounds(tmp_path, monkeypatch, ['running'])
    path = env.write(1, *(f'line {i}' for i in range(50)))
    view, offset = env.control.tail(env.data, 'W1', 5)
    assert len(view['lines']) == 5 and view['source'] == 'live stream'
    assert view['warnings'] == ['truncated: only the last 5 lines of round 1 are shown']
    monkeypatch.setattr(env.control, 'TAIL_BYTES', 200)
    window, _ = env.control.tail(env.data, 'W1', 0)
    assert window['warnings'] == [f'truncated: only the last {len(window["lines"])} lines of round 1 are shown']

    def replace():
        env.write(1, 'after rotation', mode='w')

    def finish():
        env.data['supervised']['r1']['state'] = 'ambiguous'

    warned = []
    env.steps = [replace, finish, lambda: None]
    out = []
    env.control.follow('pilot', 'W1', offset, out.append, number=1, warn=warned.append)
    assert len(warned) == 1 and warned[0].startswith('round 1 output shrank or was replaced')
    assert out[-1] == '== round 1 is over (ambiguous); Worker open ==' and path.exists()


def test_follow_reports_a_lost_stream_instead_of_waiting(tmp_path, monkeypatch):
    env = Rounds(tmp_path, monkeypatch, ['running'])
    path = env.write(1, 'working')
    view, offset = env.control.tail(env.data, 'W1')
    assert view['warnings'] == []
    env.steps = [path.unlink]
    out = env.follow(view, offset)
    assert len(out) == 1 and out[0].startswith('WARNING: lost the output stream of round 1')
    assert 'Round state: running' in out[0]


def test_follow_cli_prints_label_and_warnings(tmp_path, monkeypatch, capsys):
    from agentop.plugins.relay import cli

    env = Rounds(tmp_path, monkeypatch, ['settled', 'reserved'])
    env.write(1, 'old answer')
    monkeypatch.setattr(engine, 'load', lambda _name: env.data)
    env.steps = [lambda: env.data['supervised']['r2'].update(state='rejected')]
    args = type('A', (), {'worker': 'W1', 'lines': 40, 'follow': True, 'raw': False})()
    assert cli.tail_command(type('P', (), {'name': 'pilot'})(), None, args) is None
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == '== W1 round 1 of 2 [recorded snapshot; round settled; Worker open] =='
    assert 'WARNING: round 2 has no provider output yet; this is the output of earlier round 1' in err
    assert out.splitlines()[-1] == '== round 1 is over (settled); Worker open =='
