import json
import os
import sys
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agentop import cli, harnesses, ops, paths
from agentop.api import create_app
from agentop.core import (
    Message,
    OpsError,
    SessionNotFound,
    Sessions,
    SessionTracker,
    StartResult,
)
from agentop.core import records as registry
from agentop.core.status import hooks as signals
from agentop.core.status.feed import SessionStatus
from agentop.core.tmux import Session
from agentop.harnesses.base import Harness, QuotaWindow
from agentop.plugin import DEFAULT_ROOT
from agentop.plugins.relay import delivery, engine, launching
from agentop.service.v3.common import plugins as plugin_mod
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.stream import SessionStream
from tests.support.fixtures import catalogue_from_path, signed_in

Launch = namedtuple("Launch", "tool role model name resumed params cwd", defaults=(None, None))


@pytest.fixture
def local(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENTOP_PLUGIN_DIRS", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("SHELL", "/bin/sh")
    # A supervisor starts its delivery helper through tmux: a socket with no server keeps it off the real one.
    monkeypatch.setenv("AGENTOP_TMUX_SOCKET", f"relay-test-{os.getpid()}")
    # This process outlives a test which claims a launch and never settles it.
    monkeypatch.setattr(launching, "_LAUNCHING", set())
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
            return self._launch(short_name, params, name, None, cwd)

        def resume_session(self, session_id, cwd, short_name, *, name, on_progress=None, params=None):
            return self._launch(short_name, params, name, session_id, cwd)

        def _launch(self, role, params, name, resumed, cwd=None):
            launches.append(Launch(self.name, role, params.get("model"), name, resumed, dict(params), cwd))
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
        fake.no_subagents_flags = getattr(harnesses.get_agent(name), "no_subagents_flags", "")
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
            self.display_name = record.get('display_name') or sid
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

    def get(sid):
        # As the real one: a session with no running agent recorded is not found.
        if not registry.load()['sessions'].get(sid, {}).get('agent_pid'):
            raise SessionNotFound(f"No running session called {sid}")
        return FakeSession(sid)

    def listed(**_):
        saved = registry.load()['sessions']
        return [FakeSession(sid) for sid in list(live) if saved.get(sid, {}).get('agent_pid')]

    monkeypatch.setattr(Sessions, 'get', get)
    monkeypatch.setattr(Sessions, 'list', listed)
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
