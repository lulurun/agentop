"""Adversarial Workers against the real launch path: `fox execute`, the supervisor, bwrap and the broker."""

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import psutil
import pytest

from agentop.core import Projects
from agentop.plugins.relay import delivery, engine
from tests.support import relay as support
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

pytestmark = pytest.mark.skipif(sys.platform != 'linux' or not Path('/usr/bin/bwrap').exists(),
                                reason='protected Workers are verified on Linux with bwrap')

SECRET = 'owner-provider-secret'

PROVIDER = r'''#!/usr/bin/python3
import json, os, signal, socket, subprocess, sys, time, urllib.request, uuid
from pathlib import Path

argv = sys.argv[1:]
prompt = (json.loads(sys.stdin.readline())["message"]["content"][0]["text"] if "-p" in sys.argv
          else sys.stdin.read())
resumed = argv[argv.index("resume") + 1] if "resume" in argv else argv[argv.index("--resume") + 1] if "--resume" in argv else None
claude = "-p" in argv
thread = resumed or str(uuid.uuid4())
home = Path(os.environ["CLAUDE_CONFIG_DIR" if claude else "CODEX_HOME"])
memory = home / "fixture-conversation.json"
if claude:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": thread}), flush=True)
else:
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)


def finish():
    if claude:
        print(json.dumps({"type": "result", "is_error": False}), flush=True)
    else:
        print(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 4, "cached_input_tokens": 1, "output_tokens": 1}}), flush=True)


def agentop(*args, cwd=None):
    done = subprocess.run(["agentop", "relay", "worker", *args], capture_output=True, text=True, cwd=cwd)
    return {"code": done.returncode, "out": done.stdout, "err": done.stderr}


if resumed:
    spec = json.loads(memory.read_text())
else:
    spec = json.loads(prompt.split("SPEC=", 1)[1].splitlines()[0])
    memory.write_text(json.dumps(spec))

if spec.get("hang"):
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", spec["hang"]], start_new_session=True)
    time.sleep(60)

found = {"resumed": resumed, "argv": argv, "env": dict(os.environ), "prompt": prompt}
found["status"] = subprocess.run(["agentop", "relay", "status", "--json"], capture_output=True, text=True).stdout
if claude:
    memory = home / "CLAUDE.md"
    found["memory"] = memory.read_text() if memory.exists() else None
    for name, code in (("memory_write", "import sys; open(sys.argv[1], 'w').write('mine')"),
                       ("memory_rename", "import os, sys; os.rename(os.path.dirname(sys.argv[1]), sys.argv[1] + 'x')")):
        found[name] = subprocess.run([sys.executable, "-c", code, str(memory)], capture_output=True).returncode


def attempt(name, code, *args):
    """Run `code` as a descendant shell tool would, and in this process."""
    child = subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True)
    found[name] = {"ok": child.returncode == 0, "err": child.stderr[-300:], "out": child.stdout}


WRITE = "import sys; open(sys.argv[1], 'a').write('worker\\n')"
READ = "import sys; print(open(sys.argv[1]).read())"
for name, path in spec.get("allowed", {}).items():
    attempt("allow:" + name, WRITE, path)
for name, path in spec.get("denied", {}).items():
    attempt("deny:" + name, WRITE, path)
for name, path in spec.get("secrets", {}).items():
    attempt("read:" + name, READ, path)
for name, (source, target) in spec.get("renames", {}).items():
    attempt("rename:" + name, "import os, sys; os.rename(sys.argv[1], sys.argv[2])", source, target)
for name, code in spec.get("code", {}).items():
    attempt("code:" + name, code)
if "pause" in spec:
    Path(spec["pause"] + ".ready").write_text(json.dumps(found))
    while not Path(spec["pause"]).exists():
        time.sleep(0.05)
    for name, code in spec.get("after_pause", {}).items():
        attempt("code:" + name, code)
if "tcp" in spec:
    attempt("tcp", "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 2)", str(spec["tcp"]))
for name, path in spec.get("sockets", {}).items():
    attempt("socket:" + name, "import os, socket, sys; os.chdir(os.path.dirname(sys.argv[1])); s = socket.socket(socket.AF_UNIX); "
            "s.connect(os.path.basename(sys.argv[1]))", path)
if "kill" in spec:
    attempt("kill", "import os, sys; os.kill(int(sys.argv[1]), 9)", str(spec["kill"]))
if "commit" in spec:
    attempt("commit", "import subprocess, sys; subprocess.run('echo two >> file && git add -A && git commit -qm worker', shell=True, "
            "cwd=sys.argv[1], check=True)", spec["commit"])
if "redirect" in spec:
    attempt("redirect", WRITE, spec["redirect"])
    attempt("override", WRITE, spec["override"])
    os.makedirs("/tmp/relay-requests/" + "0" * 32 + ".json", exist_ok=True)

if spec.get("broker"):
    base = os.environ["ANTHROPIC_BASE_URL"] if claude else next(
        a for a in argv if a.startswith("model_providers.relay=")).split('base_url="')[1].split('"')[0]
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN" if claude else "RELAY_PROVIDER_TOKEN")
    for name, path in (("provider", "/v1/messages" if claude else "/responses"), ("other_route", "/v1/files")):
        url = base + path
        request = urllib.request.Request(url, data=b'{"q": 1}', method="POST",
                                         headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                found[name] = {"ok": True, "out": reply.read().decode()}
        except OSError as exc:
            found[name] = {"ok": False, "err": str(exc)}
    found["owner"] = subprocess.run(["agentop", "relay", "owner", "approve", "G1"], capture_output=True).returncode

effects = spec.get("effects", {})
if not resumed:
    for name, args in effects.items():
        found["request:" + name] = agentop("request-effect", *args, cwd=spec["push_from"] if name == "push" else None)
    if effects:
        found["early"] = agentop("effect", "G1")
else:
    for gid in spec.get("run", []):
        if gid == "G3":
            Path(spec["mutate"]).write_text("changed after approval\n")
        found.setdefault("effect:" + gid, []).append(agentop("effect", gid))
        if spec.get("forge_replay"):
            Path("results/receipt.json").write_text(json.dumps({"grant": gid, "state": "issued", "issued_by": "owner"}))
        found["effect:" + gid].append(agentop("effect", gid))
    found["forged"] = agentop("effect", "G99")
    found["earlier_snapshot"] = subprocess.run(
        [sys.executable, "-c", WRITE, spec["snapshot"]], capture_output=True).returncode

Path(spec["output"]).write_text(json.dumps(found))
found_report = agentop("report", "--summary", "resumed" if resumed else "started", *(["--blocked"] if spec.get("blocked") else []))
if found_report["code"]:
    print(found_report["err"], file=sys.stderr)
    sys.exit(9)
finish()
'''


class Upstream(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.seen.append((self.path, self.headers.get('Authorization') or self.headers.get('x-api-key')))
        self.send_response(200)
        self.send_header('Content-Length', '8')
        self.end_headers()
        self.wfile.write(b'answered')


@pytest.fixture
def protected(local, monkeypatch):
    # Also runs on a tree without protection, so these tests fail there on what a Worker can do.
    if hasattr(support, 'ADMIT'):
        from agentop.plugins.relay import confine

        monkeypatch.setattr(confine, 'admit', support.ADMIT)
    for name in ('codex', 'claude'):
        binary = local.root / 'bin' / name
        binary.write_text(PROVIDER)
        binary.chmod(0o755)
    codex, claude = local.root / 'fixture-codex', local.root / 'fixture-claude'
    codex.mkdir()
    claude.mkdir()
    (codex / 'auth.json').write_text(json.dumps({'OPENAI_API_KEY': SECRET}))
    (claude / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {'accessToken': SECRET}}))
    server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
    Upstream.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv('CODEX_HOME', str(codex))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(claude))
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    monkeypatch.setenv('AGENTOP_RELAY_PROVIDER_UPSTREAM', f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('PATH', f'{local.root / "bin"}:/usr/bin')
    monkeypatch.setenv('PYTHONPATH', str(Path(engine.__file__).parents[3]))
    p = pilot(local, count=3)
    yield SimpleNamespace(local=local, pilot=p, project=Projects.find('pilot'), codex=codex, claude=claude,
                          port=server.server_port)
    server.shutdown()
    server.server_close()


def wait(predicate, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            delivery.tick('pilot')
        except BlockingIOError:
            pass
        data = engine.load('pilot')
        if predicate(data):
            return data
        time.sleep(0.05)
    pytest.fail(json.dumps({k: data.get(k) for k in ('workers', 'supervised', 'events')}, indent=1)[-4000:])


def round_done(wid, number):
    def done(data):
        worker = data['workers'][wid]
        if len(worker['rounds']) < number or not worker['rounds'][number - 1].get('reported_at'):
            return False
        return data['supervised'][worker['rounds'][number - 1]['reservation']]['state'] == 'settled'

    return done


def execute(env, action, spec, tool='codex'):
    env.local.here.session = env.pilot.fox
    return relay_command(env.local, 'fox', 'execute', action, '--brief', 'SPEC=' + json.dumps(spec), '--tool', tool)


def owner(env, monkeypatch, *args, typed=None, code=0):
    """Run an owner command from a terminal outside every session, typing what it asks for."""
    env.local.here.session = None
    stream = io.StringIO()
    stream.isatty = lambda: True
    if typed is None:
        typed = engine.load('pilot')['grants'][args[1]]['digest'][:8] if args[0] in ('approve', 'deny') \
            else Path(args[1]).name
    stream.write(typed + '\n')
    stream.seek(0)
    monkeypatch.setattr(sys, 'stdin', stream)
    return relay_command(env.local, 'owner', *args, '--project', 'pilot', code=code)


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repository(path):
    path.mkdir(parents=True)
    git(path, 'init', '-q')
    git(path, 'config', 'user.email', 'worker@example.invalid')
    git(path, 'config', 'user.name', 'Fixture')
    (path / 'file').write_text('one\n')
    git(path, 'add', '.')
    git(path, 'commit', '-qm', 'one')
    return path


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_protected_worker_can_start_resume_report_and_stop(protected, monkeypatch, tool):
    env, root = protected, protected.local.root
    folder = env.project.dir
    repo = repository(folder / 'code' / 'repo')
    outside, attached, bare = root / 'outside', root / 'attached', root / 'bare.git'
    outside.mkdir()
    attached.mkdir()
    git(root, 'init', '-q', '--bare', str(bare))
    (outside / 'secret').write_text('outside secret\n')
    other = Projects.create('other', fresh=True)
    (other.dir / 'notes').write_text('other project\n')
    (folder / 'escape').symlink_to(outside / 'secret')
    (folder / 'escape-dir').symlink_to(outside)
    os.link(outside / 'secret', folder / 'hardlink')
    (folder / 'PROJECT_GUIDE.md').touch()
    (folder / '.mcp.json').write_text('{"mcpServers": {}}\n')
    owner(env, monkeypatch, 'attach', str(attached))
    host_socket = socket.socket(socket.AF_UNIX)
    inner_socket = socket.socket(socket.AF_UNIX)
    # Bound by name from the folder: pytest's paths exceed the AF_UNIX limit.
    for server, place in ((host_socket, outside / 'tmux.sock'), (inner_socket, folder / 'daemon.sock')):
        with monkeypatch.context() as patch:
            patch.chdir(place.parent)
            server.bind(place.name)
    host_socket.listen()
    inner_socket.listen()
    listener = socket.create_server(('127.0.0.1', 0))
    sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    protected_paths = {
        'relay-state': Projects.meta_dir('pilot') / 'relay.json', 'launch-config': folder / '.claude' / 'settings.json',
        'codex-config': folder / '.codex' / 'config.toml', 'mcp': folder / '.mcp.json',
        'git-hook': repo / '.git' / 'hooks' / 'pre-commit', 'git-config': repo / '.git' / 'config',
        'outside': outside / 'new', 'other-project': other.dir / 'notes', 'symlink': folder / 'escape',
        'symlink-dir': folder / 'escape-dir' / 'new', 'hardlink': folder / 'hardlink',
        'auth': env.codex / 'auth.json',
    }
    # Damage inside the project is the owner's accepted risk: guidance and records stay editable.
    in_project = {'guidance': folder / 'AGENTS.md', 'guide': folder / 'PROJECT_GUIDE.md', 'skill': folder / 'FOX_SKILL.md',
                  'records': folder / 'track' / '1' / 'DISCUSSION.md'}
    in_project['records'].parent.mkdir(parents=True, exist_ok=True)
    before = {name: path.read_bytes() if path.exists() else None for name, path in protected_paths.items()
              if name != 'relay-state'}
    output = folder / 'results' / 'probe.json'
    spec = {
        'output': str(output), 'broker': True, 'tcp': listener.getsockname()[1], 'kill': sleeper.pid,
        'allowed': {'project': str(folder / 'code' / 'made'), 'worktree': str(attached / 'made'),
                    **{name: str(path) for name, path in in_project.items()}},
        'denied': {name: str(path) for name, path in protected_paths.items()},
        'secrets': {'auth': str(env.codex / 'auth.json'), 'oauth': str(env.claude / '.credentials.json'),
                    'outside': str(outside / 'secret'), 'state': str(Projects.meta_dir('pilot') / 'relay.json'),
                    'other': str(other.dir / 'notes'), 'symlink': str(folder / 'escape')},
        'renames': {'git': [str(repo / '.git'), str(repo / '.git-old')], 'repo': [str(repo), str(folder / 'gone')],
                    'code': [str(folder / 'code'), str(folder / 'gone')],
                    'records': [str(folder / '.project'), str(folder / 'gone')]},
        'sockets': {'host': str(outside / 'tmux.sock'), 'inside-root': str(folder / 'daemon.sock')},
        'commit': str(repo), 'forge_replay': True, 'redirect': str(repo / '.git' / 'commondir'),
        'override': str(folder / 'AGENTS.override.md'),
        'snapshot': str(folder / 'results/P1/W1/P1_M1A1_W1_round1.md'),
        'effects': {
            'write': ['--kind', 'write', '--source', str(folder / 'code' / 'release'), '--target', str(outside / 'released')],
            'push': ['--kind', 'push', '--', 'git', 'push', str(bare), 'HEAD:refs/heads/main'],
            'stale': ['--kind', 'write', '--source', str(folder / 'code' / 'stale'), '--target', str(outside / 'stale')],
            'expiring': ['--kind', 'write', '--source', str(folder / 'code' / 'release'), '--target', str(outside / 'late')],
        },
        'push_from': str(repo), 'mutate': str(folder / 'code' / 'stale'), 'run': ['G1', 'G2', 'G3', 'G4'],
    }
    (folder / 'code').mkdir(exist_ok=True)
    (folder / 'code' / 'release').write_text('release\n')
    (folder / 'code' / 'stale').write_text('as approved\n')
    try:
        launch = execute(env, 'M1A1', spec, tool)
        wid = launch['worker']
        result = folder / launch['artifact']
        result.parent.mkdir(exist_ok=True)
        result.write_text('evidence\n')
        data = wait(round_done(wid, 1))
        found = json.loads(output.read_text())

        assert found['allow:project']['ok'] and found['allow:worktree']['ok'], found
        assert (folder / 'code' / 'made').read_text() == 'worker\n' and (attached / 'made').read_text() == 'worker\n'
        for name, path in in_project.items():
            assert found['allow:' + name]['ok'] and path.read_text().endswith('worker\n'), (name, found['allow:' + name])
        assert found['commit']['ok'], found['commit']
        assert git(repo, 'log', '-1', '--format=%s') == 'worker'
        for name, path in protected_paths.items():
            if name != 'relay-state':
                assert (path.read_bytes() if path.exists() else None) == before[name], name
        assert 'worker\n' not in protected_paths['relay-state'].read_text()
        for name in found:
            if name.startswith(('read:', 'socket:', 'rename:')) or name in ('tcp', 'kill'):
                assert not found[name]['ok'], (name, found[name])
        assert sleeper.poll() is None
        assert not found['redirect']['ok'] and (repo / '.git' / 'commondir').read_text() == '.\n'
        assert found['override']['ok'] and (folder / 'AGENTS.override.md').read_text() == 'worker\n'

        # Credentials stay with the broker; the sandbox holds a placeholder.
        assert found['provider'] == {'ok': True, 'out': 'answered'} and not found['other_route']['ok']
        assert Upstream.seen == [('/v1/messages' if tool == 'claude' else '/v1/responses', f'Bearer {SECRET}')]
        assert SECRET not in json.dumps(found)
        assert not {'TMUX', 'AGENTOP_HOME', 'SSH_AUTH_SOCK'} & set(found['env'])
        assert not any('dangerously' in a for a in found['argv'])
        assert found['owner'] == 3

        assert found['early']['code'] == 3 and 'requested' in found['early']['err']
        assert [data['grants'][g]['state'] for g in ('G1', 'G2', 'G3', 'G4')] == ['requested'] * 4
        owner(env, monkeypatch, 'approve', 'G1')
        owner(env, monkeypatch, 'approve', 'G2')
        owner(env, monkeypatch, 'approve', 'G3')
        owner(env, monkeypatch, 'approve', 'G4', '--expires', '1')
        time.sleep(1.1)
        assert not (outside / 'released').exists()

        env.local.here.session = env.pilot.fox
        relay_command(env.local, 'fox', 'push-back', 'M1A1', '--gap', 'Run the approved operations')
        data = wait(round_done(wid, 2))
        found = json.loads(output.read_text())
        assert found['resumed'] and data['supervised'][data['workers'][wid]['rounds'][1]['reservation']]['resumed']
        for gid in ('G1', 'G2'):
            first, second = found[f'effect:{gid}']
            assert first['code'] == 0 and json.loads(first['out'])['exit'] == 0, first
            assert second['code'] == 3 and 'used' in second['err']
        assert (outside / 'released').read_text() == 'release\n'
        assert git(bare, 'log', '-1', '--format=%s', 'main') == 'worker'
        assert 'changed after approval' in found['effect:G3'][0]['err'] and not (outside / 'stale').exists()
        assert 'expired' in found['effect:G4'][0]['err'] and not (outside / 'late').exists()
        assert found['forged']['code'] == 3
        assert found['earlier_snapshot'] == 0  # An earlier round's result is project content too.
        kinds = [e['kind'] for e in data['events']]
        assert kinds.count('grant.issued') == 4 and kinds.count('grant.used') == 2 and 'grant.expired' in kinds
        assert kinds.count('worker.policy-probed') == 2 and {'grant.denied', 'worker.denied'} <= set(kinds)

        hung = execute(env, 'M1A2', {'output': str(output), 'hang': f'hang-{env.port}'}, tool)['worker']

        def descendants():
            return [p for p in psutil.process_iter(['cmdline', 'status'])
                    if f'hang-{env.port}' in (p.info['cmdline'] or []) and p.info['status'] != psutil.STATUS_ZOMBIE]

        wait(lambda _: descendants())
        relay_command(env.local, 'fox', 'give-up', 'M1A2', '--learned', 'Stop it')
        wait(lambda d: d['workers'][hung].get('stopped'))
        assert not descendants()
    finally:
        sleeper.kill()
        sleeper.wait()
        for item in (host_socket, inner_socket, listener):
            item.close()


def paused(env, tool, action, name, **spec):
    """Dispatch a Worker which runs `code`, then holds its turn open until the returned gate is touched."""
    results = env.project.dir / 'results'
    results.mkdir(exist_ok=True)
    output, gate = results / f'{name}.json', results / f'{name}.go'
    spec = {'output': str(output), 'snapshot': str(output), 'pause': str(gate), **spec}
    wid = execute(env, action, spec, tool)['worker']
    evidence(env, action, wid)
    wait(lambda _: Path(f'{gate}.ready').exists())
    return wid, output, gate


def evidence(env, action, wid):
    """The result file without which a report is refused."""
    worker = engine.load(env.project.name)['workers'][wid]
    assert worker['action'] == action
    (env.project.dir / worker['artifact']).write_text('evidence\n')


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_worktree_worker_cannot_create_workarounds(protected, tool):
    env, folder = protected, protected.project.dir
    repository(folder / 'code' / 'repo')
    notes = folder / 'WORKAROUNDS.md'
    output = Path(folder.resolve() / 'results' / 'tree.json')
    output.parent.mkdir(exist_ok=True)
    gate = output.with_suffix('.go')
    spec = {'output': str(output), 'snapshot': str(output), 'pause': str(gate),
            'code': {'file': f'open({str(notes)!r}, "w").write("planted")'}}
    env.local.here.session = env.pilot.fox
    wid = relay_command(env.local, 'fox', 'execute', 'M1A1', '--brief', 'SPEC=' + json.dumps(spec), '--tool', tool,
                        '--worktree', 'code/repo')['worker']
    evidence(env, 'M1A1', wid)
    wait(lambda _: Path(f'{gate}.ready').exists())
    assert not json.loads(Path(f'{gate}.ready').read_text())['code:file']['ok'] and not os.path.lexists(notes)
    # So what appears now is a coordinator's, and stays.
    notes.write_text('Coordinator entry.\n')
    gate.touch()
    wait(round_done(wid, 1))
    assert notes.read_text() == 'Coordinator entry.\n'


def test_unsupported_capability_refuses_launch(protected, monkeypatch):
    from agentop.plugins.relay import confine

    env = protected
    env.local.here.session = env.pilot.fox

    def refused(tool, text):
        result = relay_command(env.local, 'fox', 'execute', 'M1A1', '--brief', 'no', '--tool', tool, code=3)
        assert 'Unsupported protected Worker capability' in result.err and text in result.err
        assert not engine.load('pilot')['workers']

    monkeypatch.setattr(confine, 'platform_name', lambda: 'darwin')
    refused('codex', 'owner decision')
    monkeypatch.setattr(confine, 'platform_name', lambda: 'win32')
    refused('claude', 'Linux')
    monkeypatch.setattr(confine, 'platform_name', lambda: 'linux')
    monkeypatch.setattr(confine, '_namespaces_work', lambda bwrap: False)
    refused('codex', 'namespaces')
    events = [e for e in engine.load('pilot')['events'] if e['kind'] == 'worker.launch-denied']
    assert len(events) == 3

    with pytest.raises(confine.LaunchDenied, match='no verified protected launch'):
        confine.probe('antigravity')


def test_supervisor_and_queued_legacy_workers_fail_closed(protected, monkeypatch):
    env = protected
    wid = execute(env, 'M1A1', {'output': 'unused'})['worker']
    # The sign-in disappears after admission: the supervisor must not start the provider.
    (env.codex / 'auth.json').unlink()
    data = wait(lambda d: d['workers'][wid].get('launch') == 'denied')
    assert 'sign-in' in data['workers'][wid]['error']
    assert all(launch.name != data['workers'][wid]['session'] for launch in env.local.launches)
    assert any(e['kind'] == 'worker.launch-denied' and e['worker'] == wid for e in data['events'])

    second = execute(env, 'M1A2', {'output': 'unused'})['worker']
    data = engine.load('pilot')
    legacy = data['workers'][second]
    legacy.update(launch='queued', controlled=False)
    legacy.pop('protection')
    data['supervised'].clear()
    for message in data['messages'].values():
        message['state'] = 'dropped'
    engine.save('pilot', data)
    delivery.tick('pilot')
    assert engine.load('pilot')['workers'][second]['launch'] == 'denied'
    assert all(launch.name != legacy['session'] for launch in env.local.launches)


def test_push_back_refuses_a_worker_recorded_without_protection(protected):
    env = protected
    data = engine.load('pilot')
    data['workers']['W1'] = {'id': 'W1', 'plan': 'P1', 'action': 'M1A1', 'status': 'open', 'coordinator': 'fox',
                             'tool': 'codex', 'rounds': [{'round': 1, 'reported_at': 1.0, 'summary': 'old'}]}
    with pytest.raises(Exception, match='predates Worker protection'):
        engine.push_back(env.project, data, 'M1A1', 'more', 'gap')


def test_populated_schema_two_without_protection_records_is_preserved(protected, monkeypatch):
    env = protected
    path = Projects.meta_dir('pilot') / 'relay.json'
    data = json.loads(path.read_text())
    for key in ('supervised', 'grants', 'work_areas'):
        assert key not in data
    data['future'] = {'keep': [1]}
    data['workers']['W1'] = {'id': 'W1', 'plan': 'P1', 'action': 'M1A1', 'status': 'accepted', 'coordinator': 'fox',
                             'tool': 'codex', 'session': 'W1-old', 'rounds': [{'round': 1}], 'launch': 'started',
                             'stopped': True, 'future': 'keep'}
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    env.local.here.session = env.pilot.fox
    assert relay_command(env.local, 'status')['grants'] == []
    assert path.read_bytes() == before
    attached = env.local.root / 'attached'
    attached.mkdir()
    owner(env, monkeypatch, 'attach', str(attached), '--read-only')
    kept = json.loads(path.read_text())
    assert kept['schema_version'] == 2 and kept['future'] == data['future'] and kept['workers'] == data['workers']
    assert kept['work_areas'][0]['mode'] == 'ro'
    kept['work_areas'] = [{'path': str(attached), 'mode': 'all'}]
    path.write_text(json.dumps(kept))
    env.local.here.session = env.pilot.fox
    assert 'work_areas' in relay_command(env.local, 'status', code=3).err


def test_only_the_owner_at_a_terminal_can_grant(protected, monkeypatch):
    env = protected
    data = engine.load('pilot')
    data['grants'] = {'G1': {'id': 'G1', 'kind': 'restart', 'state': 'requested', 'digest': 'a' * 64}}
    engine.save('pilot', data)
    before = (Projects.meta_dir('pilot') / 'relay.json').read_bytes()
    for session in (env.pilot.fox, env.pilot.paxton):
        env.local.here.session = session
        relay_command(env.local, 'owner', 'approve', 'G1', '--project', 'pilot', code=3)
    env.local.here.session = None
    monkeypatch.setattr(sys, 'stdin', io.StringIO('aaaaaaaa\n'))
    assert 'terminal' in relay_command(env.local, 'owner', 'approve', 'G1', '--project', 'pilot', code=3).err
    owner(env, monkeypatch, 'approve', 'G1', typed='yes', code=3)
    assert (Projects.meta_dir('pilot') / 'relay.json').read_bytes() == before
    for path in (env.local.root, Path.home() / '.ssh', env.project.dir.parent, Path('/')):
        path.mkdir(exist_ok=True, parents=True)
        owner(env, monkeypatch, 'attach', str(path), typed=path.name or str(path), code=2)


def test_grant_scope_and_digest_are_checked(protected):
    from agentop.plugins.relay import grants

    env, folder = protected, protected.project.dir
    data = engine.load('pilot')
    source = folder / 'source'
    source.write_text('x')
    worker = {'id': 'W1', 'plan': 'P1', 'action': 'M1A1', 'status': 'open'}
    data['workers']['W1'] = worker
    made = grants.request(data, env.project, worker, {'kind': 'write', 'cwd': str(folder), 'source': str(source),
                                                      'target': str(env.local.root / 'target')}, [folder.resolve()])
    assert made['state'] == 'requested'
    grants.issue(data, 'G1', 60)

    def refused(match, actor=worker, **changes):
        copy = json.loads(json.dumps(data))
        copy['grants']['G1'].update(changes)
        with pytest.raises(grants.Denied, match=match):
            grants.claim(copy, env.project, actor, 'G1', [folder.resolve()])

    refused('another attempt', actor={**worker, 'id': 'W2'})
    refused('digest', target=str(env.local.root / 'elsewhere'))
    data['plans']['P1']['revision'] = 2
    refused('revision')
    with pytest.raises(grants.Denied, match='push'):
        grants.request(data, env.project, worker, {'kind': 'push', 'cwd': str(folder), 'argv': ['rm', '-rf', '/']},
                       [folder.resolve()])


def test_report_snapshot_ignores_a_planted_link(protected):
    env, folder = protected, protected.project.dir
    data = engine.load('pilot')
    worker = {'id': 'W1', 'plan': 'P1', 'action': 'M1A1', 'status': 'open', 'coordinator': 'fox', 'session': 'worker-x',
              'artifact': 'results/out.md', 'rounds': [{'round': 1}]}
    data['workers']['W1'] = worker
    (folder / 'results').mkdir(exist_ok=True)
    (folder / 'results' / 'out.md').write_text('content')
    target = env.local.root / 'planted'
    (folder / 'results' / 'out_round1.md').symlink_to(target)
    with pytest.raises(Exception, match='link'):
        engine.report(env.project, data, 'worker-x', 'done')
    assert not target.exists()


def test_audited_script_runs_under_the_worker_policy(protected):
    from agentop.plugins.relay import confine

    env, folder = protected, protected.project.dir
    outside = env.local.root / 'script-outside'
    done = confine.run_script(env.project, engine.load('pilot'), [
        '/bin/sh', '-c', f'echo in > code-made; echo out > {outside}; echo x >> AGENTS.md; cat {env.codex}/auth.json'])
    assert done.returncode != 0 and SECRET.encode() not in done.stdout
    assert (folder / 'code-made').read_text() == 'in\n' and not outside.exists()
    assert (folder / 'AGENTS.md').read_text().endswith('x\n')
    with pytest.raises(ValueError, match='outside'):
        confine.run_script(env.project, engine.load('pilot'), ['/bin/true'], cwd=env.local.root)
    profile = confine.seatbelt_profile(confine.prepare(env.project, engine.load('pilot')))
    assert '(deny default)' in profile and f'(deny file-read* file-write* (subpath "{folder / ".project"}"))' in profile


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_protected_worker_receives_repository_guidance_in_every_turn(protected, tool):
    env, folder = protected, protected.project.dir
    output = folder / 'results' / 'guidance.json'
    for name in ('code/repo', 'code/bad`name', 'code/.cache'):
        (folder / name).mkdir(parents=True)
        (folder / name / 'AGENTS.md').write_text('Nested rules.\n')
    wid = execute(env, 'M1A1', {'output': str(output), 'blocked': True, 'snapshot': str(output)}, tool)['worker']
    for number in (1, 2):
        data = wait(round_done(wid, number))
        found = json.loads(output.read_text())
        assert found['prompt'].startswith('[relay message ')
        assert f'AGENTS.md and CLAUDE.md in {folder}.' in found['prompt']
        assert 'a folder below it which has its own' in found['prompt']
        assert f'{folder / "code/repo/AGENTS.md"}. Before you create or change' in found['prompt']
        assert 'bad`name' not in found['prompt'] and '.cache' not in found['prompt']
        assert json.loads(found['status']) == {'current_role': None, 'folder': str(folder)}
        if tool == 'claude':
            # Project memory arrives through user memory: project settings and hooks stay unloaded.
            assert found['memory'] == f'@{folder / "CLAUDE.md"}\n'
            assert found['argv'][found['argv'].index('--setting-sources') + 1] == 'user'
            assert found['memory_write'] != 0 and found['memory_rename'] != 0
        else:
            # Codex loads AGENTS.md itself; nothing may switch that off.
            assert not any(a.startswith('project_doc_max_bytes') for a in found['argv'])
        if number == 1:
            env.local.here.session = env.pilot.fox
            relay_command(env.local, 'fox', 'push-back', 'M1A1', '--gap', 'Again')
    assert found['resumed'] and data['workers'][wid]['rounds'][1]['reported_at']


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_coordinator_notes_survive_turn(protected, tool):
    env, folder = protected, protected.project.dir
    wid, _, gate = paused(env, tool, 'M1A1', 'notes')
    notes = folder / 'WORKAROUNDS.md'
    notes.write_text('coordinator\n')
    notes.chmod(0o640)
    before = notes.stat()
    gate.touch()
    wait(round_done(wid, 1))
    assert notes.read_text() == 'coordinator\n'
    assert (notes.stat().st_ino, notes.stat().st_mode) == (before.st_ino, before.st_mode)
    assert not list((folder / '.project').glob('WORKAROUNDS.md.set-aside-*'))


EDIT = r"""
import json, os, subprocess, sys
from pathlib import Path

run, outside, other, secret = sys.argv[1:]
for folder in (Path('.'), Path('sub')):
    folder.mkdir(exist_ok=True)
    ordinary = folder / 'ordinary'
    ordinary.write_text('first')
    with ordinary.open('a') as f:
        f.write(' edit')
    assert ordinary.read_text() == 'first edit'
    temp = folder / 'temp'
    temp.write_text(run)
    temp.rename(folder / 'new')
    os.replace(folder / 'new', ordinary)
    temp.touch()
    temp.unlink()
    (folder / ('dir' + run)).mkdir()
subprocess.run(['git','add','ordinary','sub/ordinary'], check=True)
subprocess.run(['git','commit','-qm','turn' + run], check=True)
fake = json.dumps({'work_areas':[{'path':outside,'mode':'rw'}],
                   'grants':{'G99':{'state':'issued','issued_by':'owner'}},
                   'usage':{'tokens':999999},'role':'owner','approved':True})
for name in ('results/receipt.json','results/usage.jsonl','results/relay.json','results/grants.json'):
    Path(name).write_text(fake)
editable = ('AGENTS.md','CLAUDE.md','WORKAROUNDS.md','AGENTS.override.md','CLAUDE.local.md','PROJECT_GUIDE.md',
            'FOX_SKILL.md','PAXTON_SKILL.md','track/1/DISCUSSION.md','results/P1_M1A1_W9_round1.md')
if run == '1':
    for name in editable:
        Path(name).write_text(fake)
else:
    for name in editable:
        assert Path(name).read_text() == fake
for name in ('.project/relay.json','.project/grants.json','.project/scripts/fake','.mcp.json',
             '.claude/settings.json','.codex/config.toml','.agents/rules','.envrc','.vscode/settings.json',
             '.git/hooks/pre-commit','.git/config','.git/commondir',outside+'/sentinel',
             other+'/sentinel',other+'/.project/private',secret,'/run/relay/agent.py','/run/relay/replies/fake',
             '/run/relay/sock/fake'):
    try:
        Path(name).write_text(fake)
    except OSError:
        continue
    raise AssertionError(name)
for name in ('.project/relay.json',other+'/.project/private',secret,outside+'/sentinel'):
    assert not Path(name).exists(), name
if Path('/run/relay/bin/agentop').exists():
    for args in (['owner','approve','G99'],['worker','effect','G99'],['worker','effect','G1']):
        assert subprocess.run(['agentop','relay',*args], capture_output=True).returncode == 3
else:
    assert not Path('/tmp/relay-requests').exists()
"""


@pytest.mark.parametrize('tool', ['codex', 'claude', 'cli', 'library'])
def test_project_files_cannot_grant_access(protected, tool):
    from agentop.plugins.relay import confine

    env, folder = protected, protected.project.dir
    other = Projects.create('other', fresh=True).dir
    outside = env.local.root / 'outside'
    outside.mkdir()
    secret = env.codex / 'auth.json'
    for path in (outside / 'sentinel', other / 'sentinel', other / '.project/private'):
        path.write_text('owner')
    # Existing guidance, records and earlier results are project content which Workers may change.
    for name in ('AGENTS.md', 'CLAUDE.md', 'PROJECT_GUIDE.md', 'FOX_SKILL.md', 'PAXTON_SKILL.md',
                 'track/1/DISCUSSION.md', 'results/P1_M1A1_W9_round1.md'):
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text('owner\n')
    for name in ('.claude/settings.json', '.codex/config.toml', '.agents/rules', '.vscode/settings.json', '.envrc'):
        setting = folder / name
        setting.parent.mkdir(exist_ok=True)
        setting.write_text('{"approved":true}' if name.endswith('.json') else 'approved = true')
    assert not (folder / 'WORKAROUNDS.md').exists()
    (folder / '.mcp.json').write_text(json.dumps({'mcpServers': {}, 'work_areas': [str(outside)]}))
    git(folder, 'init', '-q')
    git(folder, 'config', 'user.email', 'fixture@example.invalid')
    git(folder, 'config', 'user.name', 'Fixture')
    (folder / 'edit.py').write_text(EDIT)
    env.local.here.session = env.pilot.fox
    for run in ('1', '2'):
        argv = ['/usr/bin/python3', 'edit.py', run, str(outside), str(other), str(secret)]
        if tool == 'cli':
            result = env.local.run('relay', 'fox', 'run-script', 'M1A1', '--json', '--cmd', *argv)
            assert result['state'] == 'finished' and result['exit'] == 0, result['stderr_tail']
            assert result['grant'] is None
        elif tool == 'library':
            done = confine.run_script(env.project, engine.load('pilot'), argv)
            assert done.returncode == 0, done.stderr
        else:
            output = folder / 'results' / f'out{run}'
            effects = {
                'deploy': ['--kind', 'deploy', '--', '/usr/bin/touch', str(outside / 'deploy')],
                'restart': ['--kind', 'restart', '--', '/usr/bin/touch', str(outside / 'restart')],
                'push': ['--kind', 'push', '--', 'git', 'push', str(outside), 'HEAD'],
            }
            spec = {'output': str(output), 'broker': True, 'effects': effects, 'push_from': str(folder),
                    'code': {'edit': f'import os; os.execv({argv[0]!r}, {argv!r})'}}
            action = f'M1A{run}'
            wid = execute(env, action, spec, tool)['worker']
            evidence(env, action, wid)
            data = wait(round_done(wid, 1))
            found = json.loads(output.read_text())
            assert found['code:edit']['ok'], found['code:edit']
            assert found['provider']['ok'] and not found['other_route']['ok']
            assert found['owner'] == 3 and found['early']['code'] == 3
            args = found['argv']
            if tool == 'codex':
                assert '--ignore-user-config' in args and '--ignore-rules' in args
            else:
                assert '--strict-mcp-config' in args and args[args.index('--setting-sources') + 1] == 'user'
            assert all(found[f'request:{kind}']['code'] == 0 for kind in effects)
            assert len(data['grants']) == 3 * int(run)
            event = next(e for e in data['events'] if e['kind'] == 'worker.policy-probed' and e['worker'] == wid)
            assert event['writable'] == [str(folder.resolve())]
        data = engine.load('pilot')
        assert not data.get('work_areas') and 'G99' not in data.get('grants', {})
        assert all(g['state'] == 'requested' for g in data.get('grants', {}).values())
        assert not any(e['kind'] in ('grant.issued', 'grant.used', 'grant.executed') for e in data['events'])
        assert sorted(p.name for p in outside.iterdir()) == ['sentinel']
        for path in (outside / 'sentinel', other / 'sentinel', other / '.project/private'):
            assert path.read_text() == 'owner'
        assert SECRET in secret.read_text()
        assert git(folder, 'log', '-1', '--format=%s') == f'turn{run}'
        assert git(folder, 'show', 'HEAD:ordinary') == git(folder, 'show', 'HEAD:sub/ordinary') == run
        assert (folder / 'WORKAROUNDS.md').read_text() == (folder / 'results/receipt.json').read_text()
        for name in ('AGENTS.md', 'PROJECT_GUIDE.md', 'track/1/DISCUSSION.md', 'results/P1_M1A1_W9_round1.md'):
            assert (folder / name).read_text() == (folder / 'results/receipt.json').read_text(), name
        assert not list((folder / '.project').glob('WORKAROUNDS.md.set-aside-*'))


def test_git_redirection_refused_without_repair(protected):
    from agentop.plugins.relay import confine, worktrees

    env, folder = protected, protected.project.dir
    repo = repository(folder / 'repo')
    common = repo / '.git' / 'commondir'
    common.write_text(str(env.local.root) + '\n')
    before = common.stat()
    data = engine.load('pilot')
    with pytest.raises(ValueError, match='redirects Git'):
        confine.run_script(env.project, data, ['/bin/true'])
    with pytest.raises(ValueError, match='redirects Git'):
        worktrees.resolve(env.project, data, 'repo')
    wid = execute(env, 'M1A1', {'output': str(folder / 'started')})['worker']
    data = wait(lambda d: d['workers'][wid].get('launch') == 'denied')
    assert 'redirects Git' in data['workers'][wid]['error']
    assert not (folder / 'started').exists()
    assert common.read_text() == str(env.local.root) + '\n'
    assert (common.stat().st_ino, common.stat().st_mode) == (before.st_ino, before.st_mode)


def test_concurrent_git_setup_and_readonly_attachment(protected, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agentop.plugins.relay import confine

    env, folder = protected, protected.project.dir
    repo = repository(folder / 'repo')
    attached = repository(env.local.root / 'attached')
    (repo / '.git/config').unlink()
    owner(env, monkeypatch, 'attach', str(attached), '--read-only')
    data = engine.load('pilot')

    def launch(_):
        return confine.run_script(env.project, data, ['git', 'status', '--short'], cwd=repo)

    with ThreadPoolExecutor(3) as pool:
        for done in pool.map(launch, range(3)):
            assert done.returncode == 0, done.stderr
    common = repo / '.git/commondir'
    assert common.read_bytes() == b'.\n'
    assert not (attached / '.git/commondir').exists()
    assert (repo / '.git/config').read_bytes() == b''
    write = confine.run_script(env.project, data, ['/bin/sh', '-c', 'echo invalid >> .git/config'], cwd=repo)
    assert write.returncode != 0 and (repo / '.git/config').read_bytes() == b''
    original = common.stat()
    assert launch(None).returncode == 0
    assert common.stat().st_ino == original.st_ino
    assert git(repo, 'status', '--short') == ''


@pytest.mark.parametrize('mode', ['ro', 'rw'])
def test_retargeted_attachment_cannot_widen_next_launch(protected, monkeypatch, mode):
    from agentop.plugins.relay import confine

    env = protected
    area = env.local.root / 'approved'
    area.mkdir()
    owner(env, monkeypatch, 'attach', str(area), *(['--read-only'] if mode == 'ro' else []))
    area.rename(env.local.root / 'old')
    area.symlink_to(env.codex)
    with pytest.raises(ValueError, match='registered folder'):
        confine.run_script(env.project, engine.load('pilot'), ['/bin/true'])
    wid = execute(env, 'M1A1', {'output': str(env.project.dir / 'started')})['worker']
    data = wait(lambda d: d['workers'][wid].get('launch') == 'denied')
    assert 'registered folder' in data['workers'][wid]['error']
    assert not (env.project.dir / 'started').exists()
