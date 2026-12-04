import asyncio
import hashlib
import json
import os
import sys
import time
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from threading import Barrier, Event, local as thread_local
from types import SimpleNamespace

import pytest

from agentop import agentclis, cli, coordinator, ops, paths, projects, registry, signals
from agentop.agentclis.base import AgentCli, QuotaWindow, typing
from agentop.plugins.projects import progress, pursuit, track
from agentop.results import OpsError, StartResult, StopResult
from agentop.status_feed import SessionStatus
from agentop.tmux import PromptPane, Session, StopPane
from test_request_usage import claude_message, codex_count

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
    here = SimpleNamespace(session=None, fail_prompt=False, drop_brief=False, drop_wake=False, transcript=False, clear_mode='confirm', restore_receipt=True)
    live, launches, prompts, wakes, stops = {}, [], {}, [], []
    drafts, status, messages, cleared = {}, {}, {}, {}
    conversations, clears, restores = {}, [], []
    monkeypatch.setattr(Session, "current", lambda: here.session)
    monkeypatch.setattr(Session, "list_all", lambda: live.copy())

    class FakeCli(AgentCli):
        boot_seconds = 0
        prompt_mark = ">"

        def draft(self, screen):
            return False if screen in ("old", "fresh") else bool(screen)

        def cleared(self, screen):
            return screen == "fresh"

        def conversation_reader(self, path):
            from agentop.conversation import Message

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
            if role in ("proof", "cross-check"):
                task = next(t for t in pursuit.open_tasks("pilot") if t["session"] == role)
                assert task["model"] == params.get("model") and task["dispatch"]["session"] == name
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
    usage_readers = {name: agentclis.get_agent(name) for name in ('codex', 'claude')}

    class UsageCli(FakeCli):
        def request_usage(self, path):
            return usage_readers[self.name].request_usage(path)

    for name in ("codex", "claude", "antigravity"):
        fake = UsageCli() if name in usage_readers else FakeCli()
        fake.name = name
        fake.models = agentclis.get_agent(name).models if name != "antigravity" else ()
        agents.append(fake)
        if name != "antigravity":
            binary = bin_dir / name
            binary.write_text("#!/bin/sh\nexit 99\n")
            binary.chmod(0o755)
    monkeypatch.setattr(agentclis, "AGENTS", agents)

    def signal(name, event, **fields):
        path = signals.event_path(name)
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open('a') as stream:
            stream.write(json.dumps({'event': event, 'at': time.time(), 'conversation': conversations[name],
                                     'tool': registry.load()['sessions'][name]['tool'], **fields}) + '\n')
        if event == 'Stop':
            status[name] = SessionStatus(name, 'done', time.time(), 'hook')

    class Terminal:
        id = '%1'
        server_pid = 'fixture'
        browser_attached = False

        def __init__(self, name, live):
            self.name = name
            self.live = live
            self.pane_pid = registry.load()['sessions'][name]['agent_pid']
            self.text = None

        def screen(self, escapes=False):
            return drafts.get(self.name, cleared.get(self.name, 'old'))

        def for_relay(self, session):
            assert session == self.name
            return self

        def clear_context(self):
            clears.append(self.name)
            saved = json.loads((projects.meta_dir('pilot') / 'relay.json').read_text())
            assert any(row['clear_state'] == 'sending' and row['head']['checkpoint_id'] == row['checkpoint_id']
                       for row in saved['deliveries'].values() if row['kind'] == 'boundary')
            if here.clear_mode == 'confirm':
                confirm_clear(self.name)
            elif here.clear_mode == 'interrupt':
                from agentop.tmux import PasteError
                raise PasteError('simulated unavailable clear acknowledgement')

        def paste(self, text):
            self.text = text

        def enter(self):
            saved = snapshot_state()['deliveries']
            reset_id = self.text.splitlines()[0].split()[-1][:-1]
            reset = saved[reset_id]
            assert reset['restore_state'] == 'sending' and reset['clear_state'] == 'confirmed'
            restores.append(self.text)
            record(self.name, self.text)
            if here.restore_receipt:
                acknowledge(self.name, self.text)

    def confirm_clear(name):
        conversations[name] = f'{name}-reset-{len(clears)}'
        cleared[name] = 'fresh'
        signal(name, 'SessionStart', source='clear')

    def acknowledge(name, text):
        cleared.pop(name, None)
        signal(name, 'UserPromptSubmit', relay_restore=text.splitlines()[0].split()[-1][:-1])

    boundary = import_module('agentop.plugins.project-relay.boundary')
    workers = boundary.workers
    wake = boundary.wake
    monkeypatch.setattr(boundary, 'psutil', SimpleNamespace(
        Process=lambda pid: SimpleNamespace(pid=pid, create_time=lambda: 1.0, parents=list),
        Error=RuntimeError))
    monkeypatch.setattr(boundary, '_foreground', lambda process: True)
    monkeypatch.setattr(PromptPane, 'active', lambda name, live, *, detached: Terminal(name, live))
    monkeypatch.setattr(StopPane, 'active', lambda name: StopPane(name, '$1', '%1', 1, 1, 1) if name in live else None)
    monkeypatch.setattr(StopPane, 'present', lambda pane: pane.session in live)

    def worker_process(identity):
        pid = identity['agent_pid']
        if launches[pid - 1].name in live:
            return SimpleNamespace(pid=pid, parents=lambda: [SimpleNamespace(pid=1)])
        return None

    monkeypatch.setattr(workers, '_process', worker_process)
    monkeypatch.setattr(workers, 'foreground', lambda process: True)
    monkeypatch.setattr(wake, 'AFTER_STOP_SECONDS', 0)

    def record(name, text):
        messages.setdefault(name, []).append(text)
        if not text.startswith('[Project Relay restoration '):
            cleared.pop(name, None)
            signal(name, 'UserPromptSubmit')
        if not here.transcript:
            return
        sid = registry.load()['sessions'][name]['agent_session_id']
        with (tmp_path / f'{sid}.jsonl').open('a') as handle:
            handle.write(json.dumps({'id': str(len(messages[name])), 'text': text}) + '\n')

    def send(target, text, project):
        assert project == 'pilot' and target in live
        wakes.append((target, text, project))
        if not here.drop_wake:
            record(target, text)

    def stop(name, sessions=None, *, pane=None, agent_alive=None, guard=None):
        records = pursuit.load_tasks('pilot')
        role = registry.load()['sessions'][name]['display_name']
        if role not in ('Paxton', 'Fox'):
            assert any(t['status'] in ('accepted', 'failed') and t['dispatch']['session'] == name for t in records)
            saved = next(row for row in snapshot_state()['deliveries'].values()
                         if row['kind'] == 'stop' and row['target'] == name)
            assert saved['delivery_state'] == 'sending'
            assert saved['identity']['pane']['session'] == pane.session == name
            with guard():
                assert agent_alive()
        stops.append(name)
        del live[name]
        return StopResult(True, True, False, True)

    monkeypatch.setattr(cli, 'deliver', send)
    monkeypatch.setattr(ops, 'stop', stop)
    monkeypatch.setattr(wake.Pane, 'screen', lambda pane, escapes=False: drafts.get(pane.sid, cleared.get(pane.sid, '')))
    monkeypatch.setattr(wake, 'fetch', lambda _state, sid: status.get(sid, SessionStatus(sid, 'idle', 1, 'hook')))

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
                           restores=restores, acknowledge=acknowledge, confirm_clear=confirm_clear, boundary=boundary,
                           conversations=conversations)


PAIR_ARGS = ("--paxton-tool", "codex", "--paxton-model", "GPT-6.2-Sol",
             "--fox-tool", "claude", "--fox-model", "Sonnet 5.5")


def snapshot(path):
    return {p.relative_to(path): p.read_bytes() if p.is_file() else None for p in path.rglob("*")}


def snapshot_state():
    return json.loads((projects.meta_dir('pilot') / 'relay.json').read_text())


def test_default_off_and_legacy_isolation(local):
    from agentop.service.store import SessionStore, StoreError

    legacy = projects.create("legacy", "projects")
    coordinator.write_instructions(legacy)
    before = snapshot(projects.folder("legacy"))
    result = local.run("project-relay", "agents", code="plugin is disabled")
    assert not result.out and not local.launches
    off = local.run("coordinator", "status", "--project", "legacy")

    local.set_flags(**{"project-relay": True})
    on = local.run("coordinator", "status", "--project", "legacy")
    assert on.out == off.out
    failed = local.run("project-relay", "status", "--project", "legacy", code=3)
    assert "not a Project Relay project" in failed.err
    local.run("project-relay", "create", "legacy", *PAIR_ARGS, code=3)
    assert snapshot(projects.folder("legacy")) == before

    relay = local.run("project-relay", "create", "pilot", *PAIR_ARGS, "--json")
    assert list(p["name"] for p in projects.list_projects("projects")) == ["legacy"]
    assert not projects.has_coordinator("pilot") and projects.has_coordinator("legacy")
    local.run("coordinator", "status", "--project", "pilot", code=1)
    with pytest.raises(StoreError, match="has no Coordinator"):
        asyncio.run(SessionStore().ensure_coordinator("pilot", ["codex"], creating=True))
    assert "Coordinator is the session" not in local.prompts[relay["paxton_session"]]

    local.set_flags(**{"project-relay": False})
    local.run("project-relay", "status", "--project", "pilot", code="plugin is disabled")
    assert local.run("coordinator", "status", "--project", "legacy").out == off.out
    assert relay["paxton_session"] in local.live


def test_service_discovers_and_enables_the_cli_only_plugin(local, monkeypatch):
    from fastapi import FastAPI

    from agentop import transcripts
    from agentop.plugin_manifest import DEFAULT_ROOT
    from agentop.service.plugins import PluginHost
    from agentop.service.store import SessionStore

    monkeypatch.setattr(transcripts, "archive_roots", transcripts.archive_roots)

    async def check():
        host = PluginHost(SessionStore())
        monkeypatch.setattr(host, "_folders", lambda: [DEFAULT_ROOT / "project-relay"])
        host.attach(FastAPI(), [])
        await host.startup()
        try:
            assert host.get("project-relay")["state"] == "disabled"
            await host.set_enabled("project-relay", True)
            assert host.is_enabled("project-relay")
            assert local.run("project-relay", "agents", "--json")
        finally:
            await host.shutdown()

    asyncio.run(check())


def test_legacy_cannot_claim_a_relay_project_while_its_record_is_being_written(local, monkeypatch):
    write = projects.write_json_atomic
    ready, finish, legacy_started = Event(), Event(), Event()

    def write_when_released(path, record):
        if record["owner"] == projects.RELAY:
            ready.set()
            assert finish.wait(5)
        write(path, record)

    def create_legacy():
        legacy_started.set()
        return projects.create("pilot", "projects")

    monkeypatch.setattr(projects, "write_json_atomic", write_when_released)
    with ThreadPoolExecutor(max_workers=2) as pool:
        relay = pool.submit(projects.create, "pilot", projects.RELAY, fresh=True)
        try:
            assert ready.wait(5)
            legacy = pool.submit(create_legacy)
            assert legacy_started.wait(5)
            with pytest.raises(TimeoutError):
                legacy.result(timeout=0.1)
        finally:
            finish.set()
        assert relay.result()["owner"] == projects.RELAY
        with pytest.raises(projects.ProjectError, match="already"):
            legacy.result()
    assert projects.get("pilot")["owner"] == projects.RELAY


def test_catalog_and_invalid_role_pairs_write_nothing(local):
    local.set_flags(**{"project-relay": True})
    rows = local.run("project-relay", "agents", "--json")
    assert {row["tool"] for row in rows} == {"codex", "claude"}
    assert {m["id"] for row in rows if row["tool"] == "codex" for m in row["models"]} >= {"gpt-6-luna", "gpt-6.2-sol"}
    rows = local.run("project-relay", "agents", "--all", "--json")
    absent = next(row for row in rows if row["tool"] == "antigravity")
    assert absent.pop("discovery")["source"] is None
    assert absent == {"tool": "antigravity", "installed": False, "quota": None,
                      "models": [{"id": None, "label": "Configured default", "tier": None}]}
    before = snapshot(paths.data_dir())
    invalid = (
        ("--fox-tool", "antigravity"),
        ("--fox-model", "gpt-6-luna"),
        ("--paxton-tool", "imaginary"),
    )
    for override in invalid:
        local.run("project-relay", "create", "invalid", *PAIR_ARGS, *override, code=2)
        assert snapshot(paths.data_dir()) == before and not local.launches


@pytest.mark.parametrize(("model_args", "model"), [
    (("--paxton-model", "GPT-6.2-Sol", "--fox-model", "gpt-6.2-sol"), "gpt-6.2-sol"),
    ((), None),
])
def test_matching_role_pairs_launch_separate_sessions(local, model_args, model):
    local.set_flags(**{"project-relay": True})
    run = local.run
    created = run("project-relay", "create", "pilot", "--paxton-tool", "codex", "--fox-tool", "codex",
                  *model_args, "--json")
    assert created["selections"] == {role: {"tool": "codex", "model": model} for role in ("paxton", "fox")}
    assert projects.get("pilot")["settings"] == created["selections"]
    paxton = local.here.session = created["paxton_session"]
    plan = local.root / "plan.json"
    plan.write_text(json.dumps({
        "schema_version": 1, "direction": "Check matching selections",
        "milestones": [{"title": "Pilot", "actions": [
            {"title": "Check roles", "goal": "Launch both roles", "acceptance": ["Two managed sessions"]},
        ]}],
    }))
    run("project-relay", "plan", "publish", "--file", str(plan), "--approval", "Owner approved")
    fox = run("project-relay", "run", "start", "--revision", "P1R1", "--json")["fox_session"]
    assert paxton != fox
    assert local.launches == [
        Launch("codex", "Paxton", model, paxton, None),
        Launch("codex", "Fox", model, fox, None),
    ]
    sessions = registry.load()["sessions"]
    assert sessions[paxton]["managed"] and sessions[fox]["managed"]
    assert sessions[paxton].get("human_input", "normal") == "normal"
    assert sessions[fox]["human_input"] == "guarded"
    assert "Paxton" in sessions[fox]["human_input_notice"]
    assert sessions[paxton]["agent_session_id"] != sessions[fox]["agent_session_id"]


def served_after_startup(names):
    """The sessions the real service serves first after starting with Relay, its background task held back."""
    from fastapi.testclient import TestClient

    from agentop.plugin_manifest import DEFAULT_ROOT
    from agentop.service import plugins as plugin_mod
    from agentop.service import store as store_mod
    from agentop.service.app import create_app
    from agentop.service.config import Settings
    from agentop.service.identity import Identity
    from tests.conftest import signed_in

    # No process scan: a scan would write agent fields into the records and change the Workers' pinned identity.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store_mod.SessionStore, '_collect', staticmethod(
            lambda with_meta: (dict.fromkeys(names, 0), registry.load()['sessions'], [])))
        patch.setattr(plugin_mod.PluginAPI, 'task', lambda self, factory: None)
        store = store_mod.SessionStore(tick_seconds=3600)
        host = plugin_mod.PluginHost(store, roots=[DEFAULT_ROOT], data_dir=paths.data_dir())
        patch.setattr(host, '_folders', lambda: [DEFAULT_ROOT / 'project-relay'])
        app = create_app(Settings(), Identity('service-token', 'iid', 'test'), store, host, clients=signed_in('test-token'))
        # The loader imports Relay afresh; the rest of the test keeps the modules this fixture patched.
        modules = {name: module for name, module in sys.modules.items() if name.startswith('agentop.plugins.project-relay')}
        try:
            with TestClient(app) as client:
                rows = client.get('/api/v2/sessions', headers={'Authorization': 'Bearer test-token'}).json()
        finally:
            for name in [name for name in sys.modules if name.startswith('agentop.plugins.project-relay')]:
                del sys.modules[name]
            sys.modules.update(modules)
    return {row['id']: row for row in rows}


def test_relay_worker_lifecycle_with_role_recovery_and_two_selections(local):
    local.set_flags(**{"project-relay": True, "projects": False})
    run = local.run
    create = ("project-relay", "create", "pilot", *PAIR_ARGS)
    created = run(*create, "--json")
    project = Path(created["folder"])
    settings = created["selections"]
    assert settings == projects.get("pilot")["settings"]
    assert local.launches[-1][:3] == ("codex", "Paxton", "gpt-6.2-sol")
    assert run(*create, "--json")["paxton_session"] == created["paxton_session"]
    assert len(local.launches) == 1
    original_paxton = registry.load()["sessions"][created["paxton_session"]]["agent_session_id"]
    del local.live[created["paxton_session"]]
    local.here.session = run(*create, "--json")["paxton_session"]
    assert local.launches[-1][:3] == ("codex", "Paxton", "gpt-6.2-sol")
    assert local.launches[-1].resumed == original_paxton
    assert "PAXTON_SKILL.md" in local.prompts[local.here.session]
    assert '<project-relay-skill role="paxton">' in local.prompts[local.here.session]
    paxton = local.here.session

    plan = local.root / "plan.json"
    plan.write_text(json.dumps({"schema_version": 1, "direction": "Verify the local pilot", "milestones": [
        {"title": "Pilot", "actions": [
            {"title": "Record proof", "goal": "Produce reproducible evidence", "acceptance": ["Evidence includes PASS"]},
            {"title": "Cross-check", "goal": "Independently check the result", "acceptance": ["Evidence includes CHECKED"]},
        ]},
    ]}))
    assert run("project-relay", "plan", "publish", "--file", str(plan), "--approval", "Owner approved", "--json")["approved_revision"] == "P1R1"
    run("project-relay", "run", "start", "--revision", "P1R2", code=3)
    start = ("project-relay", "run", "start", "--revision", "P1R1")
    original_fox = run(*start, "--json")["fox_session"]
    assert local.launches[-1][:3] == ("claude", "Fox", settings["fox"]["model"])
    assert run(*start, "--json")["fox_session"] == original_fox
    original_fox_thread = registry.load()["sessions"][original_fox]["agent_session_id"]
    local.here.session = original_fox
    chosen = run("project-relay", "task", "recommend", "--tier", "light", "--json")
    assert chosen["tool"] == "claude" and "95%" in chosen["why"]

    worker = ("project-relay", "task", "start", "proof", "--revision", "P1R1", "--action", "M1A1", "--cwd", str(project),
              "--artifact", "results/proof.md", "--selection-reason", "Use a light Codex model for routine verification")
    before = snapshot(paths.data_dir())
    for invalid in (("--tool", "codex", "--model", "Sonnet 5.5"), ("--tool", "antigravity")):
        run(*worker, *invalid, code=2)
        assert snapshot(paths.data_dir()) == before
    task = run(*worker, "--tool", "codex", "--model", "GPT-6-Luna", "--json")
    assert task["id"] == "P1_M1A1-1" and task["delivery_state"] == "unknown"
    assert task["dispatch"]["revision"] == "P1R1"
    assert local.launches[-1][:3] == ("codex", "proof", "gpt-6-luna")
    worker_session = local.launches[-1].name
    assert registry.load()["sessions"][worker_session]["human_input"] == "locked"
    for target in (original_fox, worker_session):
        registry.upsert_session(target, {"human_input": None, "human_input_notice": None})
    registry.upsert_session('unrelated-fox', {'project': 'pilot', 'managed': True, 'display_name': 'Fox'})
    served = served_after_startup([original_fox, worker_session, 'unrelated-fox', paxton])
    assert served[original_fox]['human_input'] == 'guarded' and 'Paxton' in served[original_fox]['human_input_notice']
    assert served[worker_session]['human_input'] == 'locked'
    assert served['unrelated-fox']['human_input'] == 'normal' and served[paxton]['human_input'] == 'normal'
    guarded = registry.load()['sessions']
    assert guarded[original_fox]['human_input'] == 'guarded'
    assert guarded[worker_session]['human_input'] == 'locked'
    assert 'human_input' not in guarded['unrelated-fox']
    assert task["dispatch"]["selection_reason"] in local.prompts[worker_session]
    assert task["artifact"] in local.prompts[worker_session]
    run(*worker, "--tool", "codex", "--model", "GPT-6-Luna", code=3)

    report = ("project-relay", "task", "report", "--task", task["id"], "--round", "1", "--summary", "Recorded PASS")
    run(*report, code=3)
    local.here.session = worker_session
    run(*report, code=3)
    artifact = project / task["artifact"]
    artifact.parent.mkdir()
    artifact.write_text("PASS\n")
    del local.live[original_fox]
    report_result = run(*report, "--json")
    assert report_result["fox_wake_error"] == "Fox is offline"
    assert not local.wakes

    local.here.session = paxton
    fox = run(*start, "--json")["fox_session"]
    assert local.launches[-1][:3] == ("claude", "Fox", settings["fox"]["model"])
    assert local.launches[-1].resumed == original_fox_thread
    local.here.session = fox
    report_id = run("project-relay", "task", "show", task["id"], "--json")["pending_report_id"]
    assert report_id == report_result["report_id"]
    accept = ("project-relay", "task", "accept", task["id"], "--checked", "Read the artifact and verified PASS")
    run(*accept, "--report", "stale", code=3)
    decided = run(*accept, "--report", report_id, "--json")
    assert decided["status"] == "accepted" and decided["checked"] == "Read the artifact and verified PASS"
    assert local.stops == [worker_session]
    assert track.find_action(track.load_plan("pilot"), 1, 1)["status"] == "done"
    execution = track.execution_path("pilot", 1, 1).read_text()
    assert task["artifact"] in execution and "verified PASS" in execution and task["dispatch"]["selection_reason"] in execution

    assert finish_boundary(local, fox)['restore_state'] == 'confirmed'
    second = run("project-relay", "task", "start", "cross-check", "--revision", "P1R1", "--action", "M1A2",
                 "--cwd", str(project), "--artifact", "results/cross.md", "--tool", chosen["tool"], "--model", chosen["model"],
                 "--selection-reason", chosen["why"], "--json")
    assert (second["tool"], second["model"]) != (decided["tool"], decided["model"])
    assert local.launches[-1][:3] == (chosen["tool"], "cross-check", chosen["model"])
    assert second["dispatch"]["selection_reason"] == chosen["why"]
    (project / second["artifact"]).write_text("CHECKED\n")
    local.here.session = second["dispatch"]["session"]
    report2 = run("project-relay", "task", "report", "--task", second["id"], "--round", "1", "--summary", "Recorded CHECKED", "--json")
    assert local.wakes[-1][0] == fox and report2["delivery_state"] == "unknown"
    local.here.session = fox
    run("project-relay", "task", "accept", second["id"], "--report", report2["report_id"], "--checked", "Verified CHECKED")
    status = run("project-relay", "status", "--json")
    assert status["roles"]["fox"]["effective_model"] == settings["fox"]["model"]
    assert all(task["status"] == "accepted" for task in status["tasks"])


def test_uncertain_paxton_startup_leaves_error_and_can_recover_with_configured_default(local):
    local.set_flags(**{"project-relay": True})
    create = ("project-relay", "create", "pilot", "--paxton-tool", "codex", "--fox-tool", "claude")
    local.here.fail_prompt = True
    local.run(*create, code=1)
    first = local.launches[-1]
    assert first.model is None
    status = local.run("project-relay", "status", "--project", "pilot", "--json")
    assert status["roles"]["paxton"]["startup_error"] == "simulated missing prompt"
    assert status["roles"]["paxton"]["effective_model"] == "Configured default"
    local.run(*create, code=3)
    assert len(local.launches) == 1
    del local.live[first.name]
    local.here.fail_prompt = False
    local.run(*create, "--json")
    assert local.launches[-1].model is None
    assert local.launches[-1].resumed == "conversation-1"
    assert "You are Paxton" in local.prompts[local.launches[-1].name]


def relay_command(local, *args, code=0):
    return local.run('project-relay', *args, '--json', code=code)


def publish(local, document, base, change, replace=None, extra=()):
    source = local.root / 'plan.json'
    source.write_text(json.dumps(document))
    draft = relay_command(local, 'plan', 'draft', 'save', '--base', base, '--file', str(source),
                          *(('--replace', replace) if replace else ()))
    args = ('plan', 'publish', '--draft', draft['draft_id'], '--expect', base, '--change', change,
            '--approval', 'Owner approved the direction and criteria', '--request-id', f'publish-{base}', *extra)
    return draft, args, relay_command(local, *args)


def pilot(local, *, count=2, fox_args=PAIR_ARGS[4:]):
    local.set_flags(**{'project-relay': True})
    local.here.transcript = True
    created = relay_command(local, 'create', 'pilot', *PAIR_ARGS[:4], *fox_args)
    local.here.session = created['paxton_session']
    document = {'schema_version': 1, 'direction': 'Verify the local Relay lifecycle', 'milestones': [
        {'title': 'Pilot', 'actions': [{'title': f'Check {n}', 'goal': f'Verify result {n}', 'acceptance': [f'Evidence {n}']}
                                      for n in range(1, count + 1)]},
    ]}
    draft, args, initial = publish(local, document, 'none', 'initial')
    assert relay_command(local, *args)['published_revision'] == initial['published_revision'] == 'P1R1'
    start = ('run', 'start', '--revision', 'P1R1', '--request-id', 'start')
    started = relay_command(local, *start)
    fox = started['fox_session']
    assert started['delivery_state'] == 'confirmed'
    assert relay_command(local, *start)['instruction_id'] == started['instruction_id']
    assert len(local.messages[fox]) == 1
    assert f"[Project Relay delivery {started['instruction_id']}]" in local.messages[fox][0]
    return SimpleNamespace(folder=Path(created['folder']), paxton=created['paxton_session'], fox=fox,
                           draft=draft, start=start)


def dispatch(local, p, action='M1A1', revision='P1R1', request='dispatch', name='worker', code=0):
    return relay_command(local, 'task', 'start', name, '--action', action, '--revision', revision,
                         '--cwd', str(p.folder), '--artifact', 'results/evidence.md', '--tool', 'codex',
                         '--model', 'GPT-6-Luna', '--selection-reason', 'Local proof', '--request-id', request, code=code)



def finish_boundary(local, fox, *, stop=True):
    if stop:
        local.signal(fox, 'Stop')
    item = relay_command(local, 'recovery')['reset']
    for _ in range(4):
        relay_command(local, 'reconcile')
    return relay_command(local, 'recovery', '--reset', item['event_id'])['reset']


def report(local, p, task, round_n=1, *, blocked=False):
    artifact = p.folder / task['artifact']
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(f'Evidence {round_n}\n')
    local.here.session = task['dispatch']['session']
    args = ('task', 'report', '--task', task['id'], '--round', str(round_n), '--summary', 'Recorded local evidence',
            '--request-id', f"report-{task['id']}-{round_n}", *(('--blocked',) if blocked else ()))
    return args, relay_command(local, *args)


def test_drafts_append_revise_and_direction_preserve_pinned_worker_criteria(local, monkeypatch):
    track = local.boundary.track
    p = pilot(local, count=3)
    local.here.session = p.fox
    relay_command(local, 'plan', 'show', '--draft', code=3)
    task = dispatch(local, p)
    assert task['delivery_state'] == 'confirmed'
    assert dispatch(local, p)['id'] == task['id']
    dispatch(local, p, action='M1A2', code=3)
    assert len(local.launches) == 3
    _, submitted = report(local, p, task)
    local.here.session = p.paxton
    doc = relay_command(local, 'plan', 'show')['document']
    doc['milestones'][0]['actions'].append({'key': 'extra', 'title': 'Append', 'goal': 'Extra check',
                                            'acceptance': ['Extra proof'], 'depends_on': ['M1A2']})
    draft, _, appended = publish(local, doc, 'P1R1', 'append', p.draft['draft_id'])
    assert appended['executing_revision'] == 'P1R2' and appended['keys'] == {'extra': 'M1A4'}
    assert track.find_action(track.load_plan('pilot'), 1, 1)['status'] == 'in progress'
    doc = relay_command(local, 'plan', 'show')['document']
    doc['milestones'][0]['actions'][0]['acceptance'] = ['New requirement']
    revised, revise_args, result = publish(local, doc, 'P1R2', 'revise', draft['draft_id'], ('--stop-affected',))
    assert result['queued_revision'] == 'P1R3' and result['executing_revision'] == 'P1R2'
    assert result['affected_actions'] == ['M1A1']
    relay_command(local, *revise_args[:-3], '--request-id', 'stale', code=3)
    local.here.session = p.fox
    dispatch(local, p, 'M1A1', 'P1R2', 'held', code=3)
    dispatch(local, p, 'M1A4', 'P1R2', 'dependency', code=3)
    other = dispatch(local, p, 'M1A3', 'P1R2', 'other', 'second-worker')
    reject = ('task', 'reject', task['id'], '--report', submitted['report_id'], '--feedback', 'Redo', '--request-id', 'reject')
    relay_command(local, *reject, code=3)
    decided = relay_command(local, 'task', 'accept', task['id'], '--report', submitted['report_id'],
                            '--checked', 'Verified Evidence 1', '--request-id', 'accept')
    assert decided['executing_revision'] == 'P1R3' and decided['accept'] == ['Evidence 1']
    assert decided['dispatch']['revision'] == 'P1R1'
    assert track.find_action(track.load_plan('pilot'), 1, 1)['status'] == 'planned'
    local.here.session = p.paxton
    new_doc = relay_command(local, 'plan', 'show')['document']
    new_doc['direction'] = 'Second direction with revised goals'
    new_doc['milestones'][0]['actions'] = new_doc['milestones'][0]['actions'][:1]
    _, _, next_direction = publish(local, new_doc, 'P1R3', 'direction', revised['draft_id'])
    assert next_direction['queued_revision'] == 'P2R1' and track.generation('pilot') == 1
    local.here.session = p.fox
    dispatch(local, p, 'M1A2', 'P1R3', 'held-direction', code=3)
    original_save = track.save_plan

    def fail_new_projection(project, plan, n=None):
        if n == 2:
            raise OSError('interrupted writing the new direction')
        return original_save(project, plan, n)

    monkeypatch.setattr(track, 'save_plan', fail_new_projection)
    fail = ('task', 'fail', other['id'], '--note', 'Stopped after inspecting partial effects', '--request-id', 'fail-other')
    relay_command(local, *fail, code=1)
    monkeypatch.setattr(track, 'save_plan', original_save)
    assert relay_command(local, *fail)['executing_revision'] == 'P2R1'
    assert track.generation('pilot') == 2
    assert 'partial effects' in track.execution_path('pilot', 1, 1).read_text()
    assert 'direction changed to 2' in track.plan_path('pilot', 1).read_text()
    assert relay_command(local, 'plan', 'show', '--revision', 'P1R1')['document']['milestones'][0]['actions'][0]['acceptance'] == ['Evidence 1']


def test_missing_delivery_retries_and_correction_rounds(local):
    p = pilot(local)
    local.here.session = p.fox
    local.here.drop_brief = True
    task = dispatch(local, p)
    assert task['delivery_state'] == 'unknown' and 'unverified' in task['delivery_error']
    assert dispatch(local, p)['delivery_id'] == task['delivery_id']
    assert len(local.launches) == 3 and not local.wakes
    local.here.drop_brief = False
    retry = relay_command(local, 'reconcile', '--retry', task['delivery_id'], '--reason', 'Pane is idle and has no brief')
    assert retry['deliveries'][0]['delivery_state'] == 'confirmed' and len(local.launches) == 3
    local.here.drop_wake = True
    args, result = report(local, p, task)
    assert result['report_id'] == f"{task['id']}:1" and result['delivery_state'] == 'unknown'
    assert relay_command(local, *args)['report_id'] == result['report_id']
    assert len(local.wakes) == 2
    local.here.drop_wake = False
    local.here.session = p.fox
    relay_command(local, 'reconcile', '--retry', result['report_id'], '--reason', 'Fox transcript has no wake')
    assert local.wakes[-2][1] == local.wakes[-1][1]
    reject = ('task', 'reject', task['id'], '--report', result['report_id'], '--feedback', 'Produce a second sample',
              '--request-id', 'revision-round-2')
    corrected = relay_command(local, *reject)
    assert corrected['delivery_state'] == 'confirmed' and corrected['task_round'] == 2
    assert relay_command(local, *reject)['delivery_id'] == corrected['delivery_id']
    assert 'Produce a second sample' in local.wakes[-1][1] and '--round 2' in local.wakes[-1][1]
    assert not local.stops and task['dispatch']['session'] in local.live
    assert corrected['worker_cleanup'] is None
    local.here.session = task['dispatch']['session']
    relay_command(local, 'task', 'report', '--task', task['id'], '--round', '1', '--summary', 'Too late', code=3)
    _, result2 = report(local, p, task, 2)
    local.here.session = p.fox
    accept = ('task', 'accept', task['id'], '--report', result2['report_id'], '--checked', 'Verified second sample',
              '--request-id', 'accept-2')
    (p.folder / task['artifact']).write_text('Changed after report')
    relay_command(local, *accept, code=3)
    (p.folder / task['artifact']).write_text('Evidence 2\n')
    assert relay_command(local, *accept)['status'] == 'accepted'
    assert local.stops == [task['dispatch']['session']]


def test_exhausted_correction_rounds_offer_working_relay_failure_command(local):
    import shlex

    p = pilot(local, count=1)
    local.here.session = p.fox
    task = dispatch(local, p)
    for round_n in range(1, 4):
        _, submitted = report(local, p, task, round_n)
        local.here.session = p.fox
        args = ('task', 'reject', task['id'], '--report', submitted['report_id'],
                '--feedback', 'Criterion 1 still needs evidence', '--request-id', f'reject-{round_n}')
        if round_n < 3:
            assert relay_command(local, *args)['task_round'] == round_n + 1
        else:
            failed = relay_command(local, *args, code=3)
    assert 'all 3 rounds' in failed.err and 'agentop coordinator' not in failed.err
    assert 'ask Paxton to replan' in failed.err
    command = failed.err.split('Close it with ', 1)[1].split(', then ', 1)[0]
    fields = shlex.split(command)
    assert fields[:5] == ['agentop', 'project-relay', 'task', 'fail', task['id']]
    assert '--note' in fields and '--request-id' in fields
    before = relay_command(local, 'task', 'show', task['id'])
    assert before['status'] == 'open' and len(before['rounds']) == 3
    assert not local.stops and not local.clears
    fields[fields.index('--note') + 1] = 'Three rounds exhausted; ask Paxton to replan'
    fields[fields.index('--request-id') + 1] = 'fail-exhausted'
    terminal = relay_command(local, *fields[2:])
    assert terminal['status'] == 'failed' and terminal['worker_cleanup']['cleanup_outcome'] == 'stopped'
    assert local.stops == [task['dispatch']['session']] and not local.clears

def test_accept_rejects_legacy_keep_before_committing(local):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    args = ('task', 'accept', task['id'], '--report', submitted['report_id'], '--checked', 'Verified proof',
            '--request-id', 'accept')
    rejected = relay_command(local, *args, '--keep', code=3)
    assert 'no longer supported' in rejected.err and 'yield' in rejected.err
    assert not local.stops and pursuit.load_tasks('pilot')[0]['status'] == 'open'
    result = relay_command(local, *args)
    assert 'End the turn' in result['next_step']
    assert result['worker_cleanup']['cleanup_outcome'] == 'stopped'
    assert result['worker_cleanup']['process_exited'] and result['worker_cleanup']['tmux_absent']
    assert relay_command(local, *args) == result
    assert local.stops == [task['dispatch']['session']]


def test_worker_cleanup_unknown_does_not_prevent_reset_and_can_retry(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    original_stop = ops.stop

    def stop_without_exit(*args, **kwargs):
        # The stop wrapper can claim tmux was killed while the original remains visible.
        return StopResult(True, False, True, True)

    monkeypatch.setattr(ops, 'stop', stop_without_exit)
    result = relay_command(local, 'task', 'accept', task['id'], '--report', submitted['report_id'],
                           '--checked', 'Verified proof', '--request-id', 'accept')
    cleanup = result['worker_cleanup']
    assert result['status'] == 'accepted' and cleanup['delivery_state'] == 'unknown'
    assert cleanup['cleanup_outcome'] == 'failed' and not cleanup['process_exited'] and not cleanup['tmux_absent']
    assert snapshot_state()['deliveries'][cleanup['event_id']]['attempt_count'] == 1
    dispatch(local, p, 'M1A2', request='before-reset', code=3)
    relay_command(local, 'yield', 'waiting', '--revision', 'P1R1', '--next', 'Check M1A2 after restoration',
                  '--clear', '--request-id', 'checkpoint')
    reset = finish_boundary(local, p.fox)
    assert reset['restore_state'] == 'confirmed'
    assert json.loads(local.restores[-1].splitlines()[-1])['worker_cleanup']['cleanup_outcome'] == 'failed'
    assert snapshot_state()['deliveries'][cleanup['event_id']]['attempt_count'] == 1
    monkeypatch.setattr(ops, 'stop', original_stop)
    relay_command(local, 'reconcile', '--retry', cleanup['event_id'], '--reason', 'Original session still present')
    after = relay_command(local, 'recovery')['recovery']
    assert after['worker_cleanup']['cleanup_outcome'] == 'stopped'
    assert after['next'] == 'Check M1A2 after restoration'
    assert len(local.clears) == 1 and local.stops == [task['dispatch']['session']]
    dispatch(local, p, 'M1A2', request='after-reset')


@pytest.mark.parametrize('change', ['registry', 'pane', 'role', 'assignment', 'foreign', 'renamed'])
def test_terminal_cleanup_never_targets_reassigned_workers(local, monkeypatch, change):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    target = task['dispatch']['session']
    inv = Session.list_all
    monkeypatch.setattr(Session, 'list_all', lambda: None)
    result = relay_command(local, 'task', 'accept', task['id'], '--report', submitted['report_id'],
                           '--checked', 'Verified proof', '--request-id', 'accept')
    assert result['worker_cleanup']['cleanup_outcome'] == 'offline'
    monkeypatch.setattr(Session, 'list_all', inv)
    if change == 'registry':
        registry.upsert_session(target, {'agent_started': 10.0})
    elif change == 'foreign':
        projects.create('foreign', projects.RELAY)
        registry.move_session(target, 'foreign')
    elif change == 'pane':
        monkeypatch.setattr(StopPane, 'active', lambda name: StopPane(name, '$2', '%2', 1, 1, 2))
    elif change == 'role':
        saved = snapshot_state()
        saved['roles']['paxton']['session'] = target
        import_module('agentop.plugins.project-relay.relay').save('pilot', saved)
    elif change == 'renamed':
        local.live['moved'] = local.live.pop(target)
        monkeypatch.setattr(StopPane, 'present', lambda pane: True)
    else:
        opened = dispatch(local, p, 'M1A2', request='before-reset', code=3)
        assert 'pending' in opened.err
        # Plugin loading can replace the Projects module between tests.
        task_store = import_module('agentop.plugins.project-relay.recovery').pursuit
        load = task_store.load_tasks

        def reassigned(project, **kwargs):
            return [*load(project, **kwargs), {**task, 'id': 'reassigned', 'status': 'open'}]

        monkeypatch.setattr(task_store, 'load_tasks', reassigned)
    relay_command(local, 'reconcile', '--retry', result['delivery_id'], '--reason', 'Check the original launch')
    cleanup = snapshot_state()['deliveries'][result['delivery_id']]
    assert cleanup['cleanup_outcome'] == 'unknown' and not cleanup.get('attempt_count')
    assert ('moved' if change == 'renamed' else target) in local.live and not local.stops


def test_cleanup_replays_after_stop_with_a_lost_result(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    original_stop = ops.stop

    def interrupted(*args, **kwargs):
        original_stop(*args, **kwargs)
        raise RuntimeError('Simulated service interruption after stopping')

    monkeypatch.setattr(ops, 'stop', interrupted)
    args = ('task', 'fail', task['id'], '--note', 'Closed terminal failure', '--request-id', 'fail')
    with pytest.raises(RuntimeError, match='interruption'):
        relay_command(local, *args)
    saved = snapshot_state()['deliveries'][f"{task['id']}:stop"]
    assert saved['delivery_state'] == 'sending' and saved['attempt_count'] == 1
    monkeypatch.setattr(ops, 'stop', original_stop)
    result = relay_command(local, *args)
    assert result['status'] == 'failed'
    assert result['worker_cleanup']['cleanup_outcome'] == 'stopped'
    assert local.stops == [task['dispatch']['session']] and not local.clears


def test_checkpoint_recovery_after_acceptance_and_before_passive_ping(local, monkeypatch):
    track, pursuit = local.boundary.track, local.boundary.pursuit
    p = pilot(local, count=1)
    local.drafts[p.paxton] = 'The owner is still writing this prompt'
    local.status[p.paxton] = SessionStatus(p.paxton, 'working', time.time(), 'hook')
    paxton_prompts = list(local.messages[p.paxton])
    paxton_thread = registry.load()['sessions'][p.paxton]['agent_session_id']
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    accept = ('task', 'accept', task['id'], '--report', submitted['report_id'],
              '--checked', 'Reproduced and verified Evidence 1', '--request-id', 'accept')
    project_write = track.write_task_entry

    def interrupt_task(project, saved):
        if saved['status'] == 'accepted':
            raise OSError('interrupted after committing the task and journal')
        return project_write(project, saved)

    monkeypatch.setattr(track, 'write_task_entry', interrupt_task)
    relay_command(local, *accept, code=1)
    assert pursuit.load_tasks('pilot')[0]['status'] == 'accepted' and not local.stops
    saved = snapshot_state()
    saved['pending_task']['keep'] = True
    import_module('agentop.plugins.project-relay.relay').save('pilot', saved)
    assert relay_command(local, 'inbox', 'list', '--project', 'pilot', code=3).err
    monkeypatch.setattr(track, 'write_task_entry', project_write)
    relay_command(local, 'reconcile')
    assert relay_command(local, *accept)['status'] == 'accepted'
    assert local.stops == [task['dispatch']['session']]
    assert len([event for event in track.task_log('pilot') if event['event'] == 'accept']) == 1
    assert len([event for event in pursuit.events('pilot') if event['kind'] == 'task.accept']) == 1
    assert 'Reproduced and verified' in track.execution_path('pilot', 1, 1).read_text()
    relay_command(local, 'milestone', 'close', 'M1', '--revision', 'P1R1', '--summary', 'Checked the evidence',
                  '--request-id', 'milestone')
    done = ('yield', 'done', '--revision', 'P1R1', '--evidence', task['artifact'], '--next',
            'Await the next approved plan.', '--request-id', 'done', '--keep')
    relay_command(local, *done, code=3)
    review = relay_command(local, 'review', '--revision', 'P1R1', '--reflection', 'Reproduced the result locally.',
                           '--request-id', 'review')
    assert 'Reproduced the result locally.' in (p.folder / review['path']).read_text()
    save_next = pursuit.write_next

    def interrupt_ping(project, kind, next_text):
        save_next(project, kind, next_text)
        raise OSError('interrupted after writing NEXT.md and before committing the ping')

    monkeypatch.setattr(pursuit, 'write_next', interrupt_ping)
    relay_command(local, *done, code=1)
    local.here.session = p.paxton
    assert not relay_command(local, 'inbox', 'list')['entries']
    local.set_flags(**{'project-relay': False})
    local.run('project-relay', 'reconcile', '--project', 'pilot', code='plugin is disabled')
    local.set_flags(**{'project-relay': True})
    monkeypatch.setattr(pursuit, 'write_next', save_next)
    local.here.session = None
    relay_command(local, 'reconcile', '--project', 'pilot')
    local.here.session = p.fox
    cp = relay_command(local, *done)['checkpoint_id']
    local.here.session = p.paxton
    inbox = relay_command(local, 'inbox', 'list')['entries']
    assert len(inbox) == 1 and inbox[0]['checkpoint_id'] == cp
    assert inbox[0]['kind'] == 'done' and 'evidence' not in inbox[0]
    assert 'Await the next approved plan' in pursuit.read_next('pilot')
    assert relay_command(local, 'plan', 'show', '--draft')['draft_id'] == p.draft['draft_id']
    assert local.drafts[p.paxton] == 'The owner is still writing this prompt'
    assert local.messages[p.paxton] == paxton_prompts
    assert registry.load()['sessions'][p.paxton]['agent_session_id'] == paxton_thread
    assert all(target != p.paxton for target, *_ in local.wakes)


def test_waiting_owner_blocked_clear_and_run_controls(local):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    local.status[p.fox] = SessionStatus(p.fox, 'working', time.time(), 'hook')
    args = ('yield', 'waiting', '--revision', 'P1R1', '--next', 'Check the Worker report when it arrives.',
            '--request-id', 'waiting', '--clear')
    relay_command(local, *args)
    assert 'Check the Worker report' in pursuit.read_next('pilot')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    assert not local.clears and not local.restores
    local.status[p.fox] = SessionStatus(p.fox, 'done', time.time(), 'hook')

    ask = ('yield', 'owner', '--revision', 'P1R1', '--action', 'M1A2', '--question', 'Do we need a second sample?',
           '--recommend', 'Run it', '--default', 'Wait', '--next', 'Check pending reports while the owner decides.',
           '--request-id', 'ask', '--keep')
    asked = relay_command(local, *ask)
    assert relay_command(local, *ask)['question_id'] == asked['question_id']
    local.here.session = p.paxton
    inbox = relay_command(local, 'inbox', 'list')
    assert [entry['kind'] for entry in inbox['entries']] == ['owner']
    qid = asked['question_id']
    relay_command(local, 'inbox', 'ack', inbox['entries'][0]['event_id'], '--request-id', 'read-ask')
    assert relay_command(local, 'inbox', 'list')['pending_decisions'] == [qid]
    answer = ('decision', 'answer', qid, '--answer', 'Yes, collect another sample', '--request-id', 'answer')
    response = relay_command(local, *answer)
    assert response['delivery_state'] == 'confirmed'
    assert relay_command(local, *answer)['answer_id'] == response['answer_id']
    relay_command(local, 'decision', 'answer', qid, '--answer', 'Changed answer', '--request-id', 'different', code=3)
    assert relay_command(local, 'decision', 'show', qid)['answer'] == 'Yes, collect another sample'
    assert not relay_command(local, 'inbox', 'list')['pending_decisions']

    pause = ('run', 'pause', '--revision', 'P1R1', '--reason', 'Owner paused scheduling', '--request-id', 'pause')
    assert relay_command(local, *pause)['run_state'] == 'paused'
    local.here.session = p.fox
    dispatch(local, p, 'M1A2', request='paused', code=3)
    _, submitted = report(local, p, task, blocked=True)
    local.here.session = p.paxton
    assert relay_command(local, 'run', 'resume', '--revision', 'P1R1', '--request-id', 'resume')['run_state'] == 'running'
    local.here.session = p.fox
    blocked = relay_command(local, 'yield', 'blocked', '--revision', 'P1R1', '--need', 'The sample service', '--tried',
                            'Read the blocked report and inspected the partial result.', '--next',
                            'Check the sample service before deciding the report.', '--request-id', 'blocked', '--keep')
    status = relay_command(local, 'status')
    assert status['checkpoint']['pending_reports'] == [submitted['report_id']] and status['run_state'] == 'blocked'
    local.here.session = p.paxton
    assert relay_command(local, 'inbox', 'list')['entries'][0]['checkpoint_id'] == blocked['checkpoint_id']
    close = ('run', 'close', '--revision', 'P1R1', '--reason', 'Owner closed the pilot', '--request-id', 'close')
    assert relay_command(local, *close)['run_state'] == 'closing'
    local.here.session = p.fox
    done = ('yield', 'done', '--revision', 'P1R1', '--evidence', 'The accepted closure record', '--next',
            'The owner may inspect the preserved track.', '--request-id', 'closed', '--keep')
    relay_command(local, *done, code=3)
    relay_command(local, 'task', 'fail', task['id'], '--note', 'Recorded partial sample and stopped', '--request-id', 'fail')
    relay_command(local, *done)
    local.here.session = None
    assert relay_command(local, 'status', '--project', 'pilot')['run_state'] == 'closed'
    assert 'closed by Fox' in track.closed_state('pilot')
    relay_command(local, 'create', 'pilot', *PAIR_ARGS, code=3)
    assert p.paxton in local.stops and p.fox in local.stops
    assert (p.folder / task['artifact']).is_file()
    relay = import_module('agentop.plugins.project-relay.relay')
    tasks_before = pursuit.load_tasks('pilot')
    reopened = relay.reopen_project('pilot')
    assert relay.state('pilot')['run_state'] == 'idle'
    assert reopened['paxton_session'] in local.live
    assert local.launches[-1].role == 'Paxton' and local.launches[-1].resumed
    assert p.fox not in local.live
    assert pursuit.load_tasks('pilot') == tasks_before
    assert 'reopened by the owner, in the app' in track.closed_state('pilot')
    recovery = import_module('agentop.plugins.project-relay.recovery')
    with relay.locked('pilot'):
        recovery.reconcile('pilot', relay.state('pilot'))
    assert reopened['paxton_session'] in local.live


def test_superseded_ids_are_not_reused_and_invalid_drafts_leave_current_one(local):
    p = pilot(local, count=2)
    local.here.session = p.paxton
    shown = relay_command(local, 'plan', 'show')['document']
    shown['milestones'][0]['actions'].pop()
    draft, _, revised = publish(local, shown, 'P1R1', 'revise', p.draft['draft_id'])
    assert revised['affected_actions'] == ['M1A2']
    assert track.find_action(track.load_plan('pilot'), 1, 2)['status'] == 'dropped'
    shown['milestones'][0]['actions'].append({'key': 'new-check', 'title': 'New check', 'goal': 'Collect new evidence',
                                            'acceptance': ['New evidence'], 'depends_on': ['M1A1']})
    shown['milestones'][0]['actions'][0]['depends_on'] = ['new-check']
    plan_file = local.root / 'invalid.json'
    plan_file.write_text(json.dumps(shown))
    invalid = relay_command(local, 'plan', 'draft', 'save', '--base', 'P1R2', '--file', str(plan_file),
                            '--replace', draft['draft_id'], code=2)
    assert 'Dependency cycle' in invalid.err
    assert relay_command(local, 'plan', 'show', '--draft')['draft_id'] == draft['draft_id']
    shown['milestones'][0]['actions'][0].pop('depends_on')
    plan_file.write_text(json.dumps(shown))
    assert 'Current draft' in relay_command(local, 'plan', 'draft', 'save', '--base', 'P1R2',
                                           '--file', str(plan_file), '--replace', p.draft['draft_id'], code=3).err
    draft, _, appended = publish(local, shown, 'P1R2', 'append', draft['draft_id'])
    assert appended['keys'] == {'new-check': 'M1A3'}
    assert (projects.meta_dir('pilot') / 'relay.json').stat().st_mode & 0o777 == 0o600
    replay = relay_command(local, 'plan', 'draft', 'save', '--base', 'P1R2', '--file', str(plan_file))
    assert replay['draft_id'] == draft['draft_id']


def test_recovery_service_rechecks_a_queued_report_after_restart(local, monkeypatch):
    from fastapi import FastAPI

    from agentop.plugin_manifest import DEFAULT_ROOT
    from agentop.service.plugins import PluginHost
    from agentop.service.store import SessionStore

    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    local.drafts[p.fox] = 'Fox has a draft'
    args, pending = report(local, p, task)
    assert pending['delivery_state'] == 'queued'
    assert not local.wakes
    local.here.session = None
    local.set_flags(**{'project-relay': False})

    async def check():
        host = PluginHost(SessionStore())
        monkeypatch.setattr(host, '_folders', lambda: [DEFAULT_ROOT / 'project-relay'])
        host.attach(FastAPI(), [])
        await host.startup()
        try:
            await asyncio.sleep(0)
            assert not local.wakes
            local.drafts.pop(p.fox)
            await host.set_enabled('project-relay', True)
            async with asyncio.timeout(3):
                while not local.wakes:
                    await asyncio.sleep(0.02)
            assert local.wakes[-1][0] == p.fox and pending['report_id'] in local.wakes[-1][1]
        finally:
            await host.shutdown()

    asyncio.run(check())
    local.here.session = task['dispatch']['session']
    assert relay_command(local, *args)['delivery_state'] == 'confirmed'
    assert len(local.wakes) == 1


@pytest.mark.parametrize('relay_enabled', [False, True])
def test_legacy_cli_dispatch_report_and_accept_alongside_relay(local, monkeypatch, relay_enabled):
    p = pilot(local)
    local.set_flags(**{'projects': True, 'project-relay': relay_enabled})
    legacy = projects.create('legacy', 'projects')
    coordinator.write_instructions(legacy)
    track.new_direction('legacy', 'Verify the legacy flow locally')
    track.add_action('legacy', 'M1', 'Check the legacy result')
    co = ops.start('codex', legacy['folder'], 'Coordinator', project='legacy').name
    local.here.session = co
    monkeypatch.setattr(ops, 'get_sessions', lambda **kwargs: [])
    notifications = []

    def service(_config, method, path, body, **kwargs):
        assert (method, path) == ('POST', '/plugins/projects/projects/legacy/wake')
        notifications.append(body)
        return 200, {}

    monkeypatch.setattr(cli, '_service_api', service)
    local.run('coordinator', 'task', 'start', 'legacy-worker', '--action', 'M1A1', '--tool', 'claude',
              '--goal', 'Verify legacy behavior', '--accept', 'Proof in its own artifact', '--cwd', legacy['folder'],
              '--artifact', 'results/proof.md')
    task = pursuit.open_tasks('legacy')[0]
    artifact = Path(legacy['folder']) / task['artifact']
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text('Legacy proof\n')
    local.here.session = local.launches[-1].name
    assert 'The Coordinator has been told' in local.run('coordinator', 'task', 'report', 'Recorded legacy proof').out
    assert len(notifications) == 1
    assert notifications[0]['source'] == 'task.report'
    assert notifications[0]['text'].startswith(f"[task {task['id']}]")
    local.here.session = co
    local.run('coordinator', 'task', 'accept', task['id'], '--checked', 'Reproduced legacy proof', '--keep')
    assert pursuit.load_tasks('legacy')[0]['status'] == 'accepted'
    assert track.find_action(track.load_plan('legacy'), 1, 1)['status'] == 'done'
    assert not pursuit.open_tasks('pilot') and p.paxton in local.live and p.fox in local.live
    assert not local.wakes


@pytest.mark.parametrize('interrupted', [False, True])
def test_direct_note_completes_action_and_replays_once(local, monkeypatch, interrupted):
    track = local.boundary.track
    p = pilot(local, count=1)
    (p.folder / 'proof.md').write_text('Proof\n')
    local.here.session = p.fox
    args = ('note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified the proof', '--evidence', 'proof.md',
            '--done', '--request-id', 'note-1')
    path = track.execution_path('pilot', 1, 1)
    if interrupted:
        def interrupt(*args):
            raise OSError('interrupted after recording the note')

        with monkeypatch.context() as patch:
            patch.setattr(track, 'set_action', interrupt)
            assert 'interrupted after recording the note' in relay_command(local, *args, code=1).err
        original = path.read_text()
        # The earlier parser appended another copy on every retry of an outstanding note.
        path.write_text(original + '\n' + original[original.index('<!-- agentop entry'):])
        assert track.find_action(track.load_plan('pilot'), 1, 1)['status'] == 'planned'
        local.signal(p.fox, 'Stop')

    result = relay_command(local, *args)
    assert not local.clears
    assert relay_command(local, *args)['event_id'] == result['event_id']
    assert track.find_action(track.load_plan('pilot'), 1, 1)['status'] == 'done'
    assert track.has_entry('pilot', 'M1A1')
    assert path.read_text().count('Verified the proof') == 1
    notes = progress.read('pilot')['notes']
    assert [note['id'] for note in notes] == [f"P1_M1A1 note relay-{result['event_id']}"]
    assert 'proof.md' in notes[0]['body']
    relay_command(local, 'milestone', 'close', 'M1', '--revision', 'P1R1', '--summary', 'Checked the proof',
                  '--request-id', 'milestone')


@pytest.mark.parametrize('defer_delivery', [False, True])
def test_next_run_wakes_existing_fox_once(local, defer_delivery):
    p = pilot(local, count=1)
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    relay_command(local, 'task', 'accept', task['id'], '--report', submitted['report_id'],
                  '--checked', 'Verified the evidence', '--request-id', 'accept-1')
    relay_command(local, 'milestone', 'close', 'M1', '--revision', 'P1R1', '--summary', 'Verified',
                  '--request-id', 'milestone-1')
    relay_command(local, 'review', '--revision', 'P1R1', '--reflection', 'Verified the proof', '--request-id', 'review-1')
    relay_command(local, 'yield', 'done', '--revision', 'P1R1', '--evidence', task['artifact'], '--next',
                  'Wait for another approved plan', '--request-id', 'done-1', '--keep')
    local.signal(p.fox, 'UserPromptSubmit')
    assert finish_boundary(local, p.fox)['clear_state'] == 'pending'
    local.here.session = p.paxton
    doc = relay_command(local, 'plan', 'show', '--revision', 'P1R1')['document']
    doc['milestones'][0]['actions'].append({'title': 'Check again', 'goal': 'Verify new work', 'acceptance': ['Evidence']})
    publish(local, doc, 'P1R1', 'append', replace=p.draft['draft_id'])
    args = ('run', 'start', '--revision', 'P1R2', '--request-id', 'start-2')
    assert 'Fox action boundary' in relay_command(local, *args, code=3).err
    local.here.session = p.fox
    relay_command(local, 'yield', 'done', '--revision', 'P1R1', '--evidence', task['artifact'], '--next',
                  'Final checkpoint after the owner turn', '--request-id', 'done-2')
    reset = finish_boundary(local, p.fox)
    assert reset['clear_state'] == 'confirmed' and reset['restore_state'] == 'skipped'
    assert len(local.clears) == 1 and not local.restores
    local.here.session = p.paxton
    before = len(local.messages[p.fox])
    if defer_delivery:
        local.drafts[p.fox] = 'Fox has an unsent prompt'
    result = relay_command(local, *args)
    assert result['fox_session'] == p.fox and result['executing_revision'] == 'P1R2'
    if defer_delivery:
        assert result['delivery_state'] == 'queued' and len(local.messages[p.fox]) == before
        local.drafts.pop(p.fox)
        local.here.session = None
        relay_command(local, 'reconcile', '--project', 'pilot')
        local.here.session = p.paxton
    else:
        assert result['delivery_state'] == 'confirmed'
    retried = relay_command(local, *args)
    assert retried['instruction_id'] == result['instruction_id'] and retried['delivery_state'] == 'confirmed'
    assert len(local.messages[p.fox]) == before + 1
    assert f"[Project Relay delivery {result['instruction_id']}]" in local.messages[p.fox][-1]
    assert 'Paxton started revision P1R2' in local.messages[p.fox][-1]
    assert 'agentop project-relay status' in local.messages[p.fox][-1]
    assert [launch.name for launch in local.launches if launch.role == 'Fox'] == [p.fox]


def test_owner_http_routes_share_creation_and_keep_reads_passive(local, monkeypatch):
    from fastapi.testclient import TestClient

    from agentop.plugin_manifest import DEFAULT_ROOT
    from agentop.service.app import create_app
    from agentop.service.config import Settings
    from agentop.service.identity import Identity
    from agentop.service.plugins import PluginHost
    from tests.conftest import signed_in
    from tests.test_plugins import QuietStore

    store = QuietStore()
    host = PluginHost(store, roots=[DEFAULT_ROOT], data_dir=paths.data_dir())
    monkeypatch.setattr(host, '_folders', lambda: [DEFAULT_ROOT / 'project-relay', DEFAULT_ROOT / 'projects'])
    app = create_app(Settings(), Identity('service-token', 'iid', 'test'), store, host,
                     clients=signed_in('test-token'))
    auth = {'Authorization': 'Bearer test-token'}
    base = '/api/v2/plugins/project-relay'
    body = {'name': 'pilot', 'paxton': {'tool': 'codex', 'model': 'GPT-6.2-Sol'},
            'fox': {'tool': 'claude', 'model': None}}
    with TestClient(app) as client:
        assert client.get(f'{base}/agents', headers=auth).status_code == 404
        enabled = client.patch('/api/v2/plugins/project-relay', json={'enabled': True}, headers=auth)
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()['ui'] == ['feature']
        assert client.get(f'{base}/agents').status_code == 401
        agents = client.get(f'{base}/agents', headers=auth).json()
        assert {row['tool'] for row in agents} == {'codex', 'claude'}
        for change in ({'name': 'default'}, {'fox': {'tool': 'antigravity'}},
                       {'fox': {'tool': 'claude', 'model': 'no-such-model'}}):
            bad = client.post(f'{base}/projects', json={**body, **change}, headers=auth)
            assert bad.status_code == 400, bad.text
        assert not projects.exists('pilot')
        assert client.post(f'{base}/projects', json={**body, 'command': 'run start'}, headers=auth).status_code == 422
        # A service inherited from a managed shell still represents its authenticated owner.
        projects.create('legacy', 'projects')
        registry.upsert_session('owner-session', {'managed': True, 'project': 'legacy', 'display_name': 'Worker'})
        local.here.session = 'owner-session'
        before = ops.current_session()
        created = client.post(f'{base}/projects', json=body, headers=auth)
        assert created.status_code == 201, created.text
        assert ops.current_session() == before
        assert [launch.role for launch in local.launches] == ['Paxton']
        assert created.json()['selections']['fox']['model'] is None
        assert client.post(f'{base}/projects', json=body, headers=auth).json()['paxton_session'] == created.json()['paxton_session']
        assert client.post(f'{base}/projects', json={**body, 'fox': {'tool': 'codex'}}, headers=auth).status_code == 409
        assert [p['name'] for p in client.get(f'{base}/projects', headers=auth).json()] == ['pilot']
        assert [p['name'] for p in client.get('/api/v2/plugins/projects/projects', headers=auth).json()] == ['legacy']
        for suffix in ('status', 'progress'):
            assert client.get(f'{base}/projects/pilot/{suffix}', headers=auth).status_code == 200
            assert client.get(f'{base}/projects/legacy/{suffix}', headers=auth).status_code == 404
            assert client.get(f'{base}/projects/missing/{suffix}', headers=auth).status_code == 404
        assert client.get('/api/v2/plugins/projects/projects/pilot/progress', headers=auth).status_code == 404
        assert client.get(f'{base}/projects/pilot/progress?generation=0', headers=auth).status_code == 422
        local.here.session = None
        local.run('project-relay', 'status', '--project', 'pilot', '--json')
        assert [launch.role for launch in local.launches] == ['Paxton']
        local.here.fail_prompt = True
        failed = client.post(f'{base}/projects', json={**body, 'name': 'launch-error'}, headers=auth)
        assert failed.status_code == 502 and 'simulated missing prompt' in failed.json()['detail']
        local.here.fail_prompt = False
        relay = import_module('agentop.plugins.project-relay.relay')
        with relay.locked('pilot'):
            data = relay.state('pilot')
            data.update(run_state='closed', closed_by='Paxton', close_reason='Owner finished')
            relay.save('pilot', data)
        before = len(local.launches)
        assert 'pilot' not in [p['name'] for p in client.get(f'{base}/projects', headers=auth).json()]
        assert [p['name'] for p in client.get(f'{base}/projects/closed', headers=auth).json()] == ['pilot']
        assert len(local.launches) == before
        assert client.post(f'{base}/projects/legacy/reopen', headers=auth).status_code == 404
        reopened = client.post(f'{base}/projects/pilot/reopen', headers=auth)
        assert reopened.status_code == 200, reopened.text
        assert relay.state('pilot')['run_state'] == 'idle'
        assert projects.get('pilot')['settings']['fox']['tool'] == 'claude'
        assert 'reopened by the owner, in the app' in track.closed_state('pilot')
        assert client.get(f'{base}/projects/closed', headers=auth).json() == []
        assert client.post(f'{base}/projects/pilot/reopen', headers=auth).status_code == 409
        assert [launch.role for launch in local.launches].count('Fox') == 0
        projects.close('legacy')
        assert client.patch('/api/v2/plugins/projects', json={'enabled': False}, headers=auth).status_code == 200
        assert [p['name'] for p in client.get(f'{base}/projects/closed', headers=auth).json()] == ['legacy']
        selections = {role: body[role] for role in ('paxton', 'fox')}
        assert client.post(f'{base}/projects/legacy/migrate', json=selections).status_code == 401
        invalid = client.post(f'{base}/projects/legacy/migrate', headers=auth,
                              json={**selections, 'fox': {'tool': 'antigravity'}})
        assert invalid.status_code == 400, invalid.text
        assert not projects.exists('legacy')
        converted = client.post(f'{base}/projects/legacy/migrate', headers=auth, json=selections)
        assert converted.status_code == 200, converted.text
        assert projects.get('legacy')['owner'] == projects.RELAY
        assert client.get(f'{base}/projects/closed', headers=auth).json() == []
        assert client.get(f'{base}/projects/legacy/status', headers=auth).json()['run_state'] == 'idle'
        assert client.post(f'{base}/projects/legacy/migrate', headers=auth, json=selections).json() == converted.json()
        assert client.patch('/api/v2/plugins/project-relay', json={'enabled': False}, headers=auth).status_code == 200
        assert client.get(f'{base}/projects/pilot/status', headers=auth).status_code == 404


class UsageFixture:
    def __init__(self, local, fox, tool):
        self.local, self.fox, self.tool = local, fox, tool
        self.totals = {}

    def request(self, sample, tokens, output):
        local = self.local
        conversation = local.conversations[self.fox]
        at = time.time()
        read, write = tokens // 5, 5
        if self.tool == 'codex':
            last = {'input_tokens': tokens, 'cached_input_tokens': read, 'cache_write_input_tokens': write,
                    'output_tokens': output}
            total = self.totals.setdefault(conversation, Counter())
            total.update(last)
            rows = [{'type': 'turn_context', 'payload': {'model': 'gpt-fixture'}}, codex_count(at, dict(total), last)]
            rows.append(rows[-1])
        else:
            counts = {'input_tokens': tokens - read - write, 'cache_read_input_tokens': read,
                      'cache_creation_input_tokens': write, 'output_tokens': output}
            rows = [claude_message(at, sample, {**counts, 'output_tokens': 0}),
                    claude_message(at, f'{sample}-side', counts, isSidechain=True),
                    claude_message(at, sample, counts)]
        with (local.root / f'{conversation}.jsonl').open('a') as stream:
            stream.writelines(json.dumps(row) + '\n' for row in rows)


def export_boundary_evidence(local, tool, evidence, metrics):
    if destination := os.environ.get('RELAY_VALIDATION_OUTPUT'):
        folder = Path(destination)
        folder.mkdir(parents=True, exist_ok=True)
        args = ('metrics', '--project', 'pilot', '--revision', 'P1R1', '--action', 'M1A2')
        example = relay_command(local, *args)
        text = local.run('project-relay', *args).out
        (folder / f'{tool}.json').write_text(json.dumps({
            'boundaries': evidence, 'summary': {key: value for key, value in metrics.items() if key != 'cycles'},
            'filtered_cli_json': example, 'filtered_cli_text': text,
        }, indent=2) + '\n')


@pytest.mark.parametrize('tool', ['codex', 'claude', 'antigravity'])
def test_twenty_compact_action_boundaries(local, monkeypatch, tool):
    models = {'codex': 'GPT-6.2-Sol', 'claude': 'Sonnet 5.5'}
    if tool == 'antigravity':
        fake_binary = local.root / 'bin' / 'missing-antigravity-relay-test'
        fake_binary.write_text('#!/bin/sh\nexit 99\n')
        fake_binary.chmod(0o755)
    fox_args = ('--fox-tool', tool, *(('--fox-model', models[tool]) if tool in models else ()))
    count = 20 if tool in models else 2
    p = pilot(local, count=count, fox_args=fox_args)
    monkeypatch.setattr(local.boundary.metrics, 'RECOVERY_SETTLE', 0)
    usage = UsageFixture(local, p.fox, tool)
    evidence = []
    early_task = early_report = None
    (p.folder / 'direct.md').write_text('Commit and test evidence\n')
    local.here.session = p.fox
    for i in range(1, count + 1):
        action = f'M1A{i}'
        reset_id = f'B-P1R1-{action}'
        rationale = f'verification-{i:02d} ' + 'test output ' * 160
        if i == 3:
            early_task = dispatch(local, p, 'M1A4', request='dispatch-4')
        if i % 2:
            args = ('note', action, '--revision', 'P1R1', '--done', '--evidence', 'direct.md',
                    '--text', rationale, '--request-id', f'note-{i}')
        else:
            if i == 4:
                task, submitted = early_task, early_report
            else:
                task = dispatch(local, p, action, request=f'dispatch-{i}')
                _, submitted = report(local, p, task)
            local.here.session = p.fox
            if i == 2:
                relay_command(local, 'task', 'reject', task['id'], '--report', submitted['report_id'],
                              '--feedback', 'Add the missing test proof.', '--request-id', 'correction')
                assert local.clears == [p.fox]
                assert relay_command(local, 'recovery')['reset']['action'] == 'M1A1'
                _, submitted = report(local, p, task, round_n=2)
                local.here.session = p.fox
            args = ('task', 'accept', task['id'], '--report', submitted['report_id'],
                    '--checked', rationale, '--request-id', f'accept-{i}')
        local.signal(p.fox, 'UserPromptSubmit')
        if tool in models:
            usage.request(f'{i}-before', 1000 + 100 * i, 20 + i)
        committed = relay_command(local, *args)
        assert committed['reset_id'] == reset_id
        assert relay_command(local, *args) == committed
        assert len(local.clears) == i - 1
        if i == 3:
            _, early_report = report(local, p, early_task)
            local.here.session = p.fox
            assert early_report['delivery_state'] == 'queued'
            relay_command(local, 'task', 'accept', early_task['id'], '--report', early_report['report_id'],
                          '--checked', 'Verified early', '--request-id', 'early-accept', code=3)
        case = {1: 'attached viewer', 2: 'owner draft', 3: 'overlapping report', 5: 'replacement process',
                6: 'unverified clear and replay'}.get(i)
        if i < count:
            dispatch(local, p, f'M1A{i + 1}', request=f'premature-{i}', code=3)
            checkpoint = relay_command(local, 'yield', 'waiting', '--revision', 'P1R1',
                                       '--next', f'Check the next action after {action}.',
                                       '--concerns', f'Only concern for {action}', '--keep', '--request-id', f'yield-{i}')
        else:
            case = f'{case} at final completion' if case else 'final completion'
            relay_command(local, 'milestone', 'close', 'M1', '--revision', 'P1R1', '--summary', 'Verified every action',
                          '--request-id', 'close-milestone')
            relay_command(local, 'review', '--revision', 'P1R1', '--reflection', 'Verified the reset and evidence',
                          '--request-id', 'final-review')
            checkpoint = relay_command(local, 'yield', 'done', '--revision', 'P1R1', '--evidence', 'Recorded proof',
                                       '--next', 'Wait for the owner to approve new work.',
                                       '--keep', '--request-id', f'yield-{i}')
        if i == 1:
            local.live[p.fox] = 1
        if i == 2 or i == count:
            local.drafts[p.fox] = 'Unread owner draft'
            assert finish_boundary(local, p.fox)['clear_state'] == 'pending'
            assert local.drafts.pop(p.fox) == 'Unread owner draft'
        if i == 5:
            original = registry.load()['sessions'][p.fox]
            registry.upsert_session(p.fox, {**original, 'agent_started': original['agent_started'] + 1})
            blocked = finish_boundary(local, p.fox)
            assert blocked['clear_state'] == 'pending' and 'replaced' in blocked['error']
            registry.upsert_session(p.fox, original)
        if i == 6:
            local.here.clear_mode = 'manual'
            assert finish_boundary(local, p.fox)['clear_state'] == 'unknown'
            assert relay_command(local, 'reconcile')['deliveries']
            assert len(local.clears) == i
            local.confirm_clear(p.fox)
            local.here.clear_mode = 'confirm'
        result = finish_boundary(local, p.fox, stop=i != 6)
        assert result['event_id'] == reset_id
        assert result['clear_state'] == 'confirmed'
        assert result['pre_conversation'] != result['post_conversation']
        assert result['origin']['at'] <= result['stop_at'] <= result['clear_at'] <= result['post_session_start']
        assert result['post_session_start'] <= result['clear_verified_at']
        assert len(local.clears) == i
        assert len(local.restores) == (i if i < count else i - 1)
        head = relay_command(local, 'recovery', '--reset', reset_id)['recovery']
        if i == count:
            assert result['restore_state'] == 'skipped'
            assert relay_command(local, 'status')['run_state'] == 'complete'
        else:
            assert result['restore_state'] == 'confirmed'
            assert result['clear_verified_at'] <= result['restore_at'] <= result['restored_at']
            marker, _, payload = local.restores[-1].splitlines()
            assert reset_id in marker and len(local.restores[-1].encode()) < 3_000
            assert "Read FOX_SKILL.md completely" in local.restores[-1]
            for previous in range(1, i):
                assert f'verification-{previous:02d} ' not in payload
            assert json.loads(payload) == head
        if i == 3:
            assert early_report['report_id'] in head['pending_reports']['first']
        assert head['completion'] == {'revision': 'P1R1', 'action': action, 'criteria_count': 1}
        assert head['checkpoint_id'] == result['checkpoint_id'] and head['reset_id'] == reset_id
        assert head['verified_outcome']['rationale'].startswith(f'verification-{i:02d} ')
        assert (head['worker_cleanup'] or {}).get('cleanup_outcome') == ('stopped' if i % 2 == 0 else None)
        assert head['approved_revision'] == 'P1R1'
        assert head['executing_revision'] == ('P1R1' if i < count else None)
        assert head['concerns'] == (f'Only concern for {action}' if i < count else '')
        assert head['fox_checkpoint'] == checkpoint['checkpoint_id']
        expected_action = f'M1A{i + 2}' if i == 3 else f'M1A{i + 1}' if i < count else None
        assert (head['next_action'] or {}).get('action') == expected_action
        artifact, = head['verified_outcome']['artifacts']['first']
        assert artifact['sha256'] == hashlib.sha256((p.folder / artifact['path']).read_bytes()).hexdigest()
        if tool in models and i not in (3, count):
            usage.request(f'{i}-recovery-first', 100 + 10 * i, 7)
            usage.request(f'{i}-recovery-last', 200 + 10 * i, 11)
        local.signal(p.fox, 'Stop')
        relay_command(local, 'reconcile')
        evidence.append({'action': action, 'checkpoint': result['checkpoint_id'], 'reset': reset_id,
                         'case': case, 'worker_cleanup': head['worker_cleanup'],
                         'completion_event': head['verified_outcome']['event_id'], 'yield_checkpoint': head['fox_checkpoint'],
                         'old_conversation': result['pre_conversation'], 'new_conversation': result['post_conversation'],
                         'packet_bytes': len(local.restores[-1].encode()) if i < count else None, 'artifact': artifact})

    stored = relay_command(local, 'reconcile')['deliveries']
    assert len([row for row in stored if row['kind'] == 'boundary']) == count
    assert local.clears == [p.fox] * count
    assert len(local.restores) == count - 1
    for key in ('checkpoint', 'reset', 'completion_event', 'yield_checkpoint', 'old_conversation', 'new_conversation'):
        assert len({row[key] for row in evidence}) == count
    assert [row['new_conversation'] for row in evidence[:-1]] == [row['old_conversation'] for row in evidence[1:]]

    metrics = relay_command(local, 'metrics', '--project', 'pilot', '--revision', 'P1R1')
    assert metrics['schema_version'] == 1
    assert metrics['resets']['clear_success'] == count
    assert metrics['resets']['restoration_success'] == count - 1
    deltas = []
    for i, (cycle, row) in enumerate(zip(metrics['cycles'], evidence, strict=True), 1):
        assert cycle['old_conversation_id'] == row['old_conversation']
        assert cycle['new_conversation_id'] == row['new_conversation']
        measured = cycle['action_usage']['tokens']
        if tool == 'antigravity':
            assert cycle['action_window']['telemetry'] == 'unsupported_tool'
            assert (cycle['recovery_window'] or {}).get('telemetry') == ('unsupported_tool' if i < count else None)
            assert all(value is None for value in measured.values())
        else:
            before = 1000 + 100 * i
            assert measured['total_input_tokens'] == before and measured['output_tokens'] == 20 + i
            assert measured['uncached_input_tokens'] == before - before // 5 - 5
            assert cycle['pre_clear_context']['input_tokens'] == before
        estimate = cycle['potential_no_clear_estimate']
        if tool == 'antigravity' or i in (3, count):
            assert estimate is None and cycle['estimate_unavailable_reason'] == 'missing_context_pair'
            assert cycle['recovery_usage']['tokens']['total_input_tokens'] is None
        else:
            recovery = 300 + 20 * i
            assert cycle['first_post_restore_context']['input_tokens'] == 100 + 10 * i
            assert cycle['observed_request_input_reduction'] == before - (100 + 10 * i)
            assert cycle['recovery_usage']['tokens']['total_input_tokens'] == recovery
            assert cycle['recovery_usage']['tokens']['output_tokens'] == 18
            assert estimate['measured_recovery_requests'] == 2 and estimate['hypothetical_requests'] == 1
            assert estimate['potential_input_token_reduction'] == before - recovery
            deltas.append(before - recovery)
        row.update(timestamps=cycle['timestamps'], clear_proof=cycle['clear_proof'],
                   restoration_proof=cycle['restoration_proof'], action_usage=measured,
                   recovery_usage=cycle['recovery_usage']['tokens'],
                   pre_clear_input=(cycle['pre_clear_context'] or {}).get('input_tokens'),
                   first_post_restore_input=(cycle['first_post_restore_context'] or {}).get('input_tokens'),
                   recovery_telemetry=(cycle['recovery_window'] or {}).get('telemetry'),
                   observed_input_difference=cycle['observed_request_input_reduction'], estimate=estimate,
                   estimate_unavailable_reason=cycle['estimate_unavailable_reason'])
    summary = metrics['potential_no_clear_estimate']
    assert summary['eligible_cycles'] == len(deltas)
    assert summary['potential_input_token_reduction'] == (sum(deltas) if deltas else None)
    if tool in models:
        assert metrics['context_coverage'] == {'pre_clear_samples': 20, 'post_restore_samples': 18, 'paired_samples': 18}
        assert metrics['measured_usage']['coverage']['request_samples'] == 56
        assert metrics['measured_usage']['tokens']['total_input_tokens'] == 50_140
        assert metrics['recovery_usage']['tokens']['total_input_tokens'] == 9_140
    else:
        assert metrics['context_coverage'] == {'pre_clear_samples': 0, 'post_restore_samples': 0, 'paired_samples': 0}
    relay_command(local, 'reconcile')
    assert relay_command(local, 'metrics', '--project', 'pilot', '--revision', 'P1R1') == metrics
    export_boundary_evidence(local, tool, evidence, metrics)


def test_reset_defers_for_busy_input_and_draft_but_allows_a_passive_viewer(local, monkeypatch):
    p = pilot(local)
    (p.folder / 'proof.md').write_text('evidence')
    local.here.session = p.fox
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    local.signal(p.fox, 'PreToolUse', kind='request_user_input')
    relay_command(local, 'reconcile')
    assert not local.clears
    local.signal(p.fox, 'Stop')
    local.drafts[p.fox] = 'Owner draft'
    relay_command(local, 'reconcile')
    assert not local.clears and local.drafts[p.fox] == 'Owner draft'
    local.drafts.pop(p.fox)
    local.signal(p.fox, 'UserPromptSubmit')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    assert not local.clears
    relay_command(local, 'yield', 'waiting', '--revision', 'P1R1', '--next', 'Start the next approved action.',
                  '--request-id', 'new-safe-turn')
    local.live[p.fox] = 1
    with typing(p.fox, owner_input=True):
        assert 'input is in progress' in finish_boundary(local, p.fox)['error']
    reset = finish_boundary(local, p.fox)
    assert reset['clear_state'] == 'pending' and 'owner terminal input' in reset['error']
    monkeypatch.setattr(local.boundary, 'BROWSER_INPUT_SETTLE', 0)
    assert finish_boundary(local, p.fox)['restore_state'] == 'confirmed'


@pytest.mark.parametrize('replace_fox', [False, True])
def test_fox_metrics_survive_clear_and_receipt_replay_with_recovery_attribution(local, monkeypatch, replace_fox):
    p = pilot(local)
    local.here.session = p.fox
    local.here.restore_receipt = False
    metrics = import_module('agentop.plugins.project-relay.metrics')
    monkeypatch.setattr(metrics, 'RECOVERY_SETTLE', 0)
    (p.folder / 'proof.md').write_text('evidence')

    def sample(key, total, output):
        path = local.root / f'{local.conversations[p.fox]}.jsonl'
        message = {'id': key, 'model': 'claude-test', 'content': 'private fixture prompt content',
                   'usage': {'input_tokens': total - 10, 'cache_read_input_tokens': 10,
                             'cache_creation_input_tokens': 0, 'output_tokens': output}}
        with path.open('a') as stream:
            stream.write(json.dumps({'type': 'assistant', 'timestamp': datetime.now(UTC).isoformat(),
                                     'message': message}) + '\n')
        return path

    def complete(action):
        return relay_command(local, 'note', action, '--revision', 'P1R1', '--text', 'Verified',
                             '--evidence', 'proof.md', '--done', '--request-id', f'complete-{action}')

    old = local.conversations[p.fox]
    transcript = sample('pre', 100, 5)
    complete('M1A1')
    completed = relay_command(local, 'metrics')['cycles'][0]
    assert completed['action_usage']['tokens']['total_input_tokens'] == 100
    assert completed['pre_clear_context'] is None
    sample('pre-final', 120, 8)
    reset = finish_boundary(local, p.fox)
    assert reset['restore_state'] == 'unknown'
    assert len(local.restores) == 1
    transcript.unlink()
    local.acknowledge(p.fox, local.restores[0])
    sample('recover-1', 20, 3)
    relay_command(local, 'reconcile')
    relay_command(local, 'reconcile')
    ongoing = relay_command(local, 'metrics')['cycles'][0]
    assert ongoing['first_post_restore_context']['input_tokens'] == 20
    assert ongoing['potential_no_clear_estimate'] is None
    sample('recover-2', 30, 7)
    sample('recover-2', 30, 9)
    local.signal(p.fox, 'Stop')
    local.signal(p.fox, 'UserPromptSubmit')
    sample('ordinary', 80, 12)
    relay_command(local, 'reconcile')
    summary = relay_command(local, 'metrics')
    first, = summary['cycles']
    assert first['old_conversation_id'] == old and first['new_conversation_id'] == local.conversations[p.fox]
    assert first['recovery_usage']['tokens']['output_tokens'] == 12
    assert first['observed_request_input_reduction'] == 100
    assert first['potential_no_clear_estimate'] == {
        'method': 'one_request_retained_history', 'hypothetical_requests': 1, 'measured_recovery_requests': 2,
        'hypothetical_no_clear_input_tokens': 120, 'measured_recovery_input_tokens': 50,
        'potential_input_token_reduction': 70,
    }
    assert summary['context_coverage'] == {'pre_clear_samples': 1, 'post_restore_samples': 1, 'paired_samples': 1}
    assert summary['measured_usage']['tokens']['total_input_tokens'] == 270
    assert summary['resets']['clear_success'] == summary['resets']['restoration_success'] == 1
    complete('M1A2')
    all_cycles = relay_command(local, 'metrics')
    assert all_cycles['measured_usage']['tokens']['total_input_tokens'] == 350
    filtered = relay_command(local, 'metrics', '--revision', 'P1R1', '--action', 'M1A2')
    assert filtered['measured_usage']['tokens']['total_input_tokens'] == 80
    assert filtered['recovery_usage']['tokens']['total_input_tokens'] is None
    assert filtered['potential_no_clear_estimate']['potential_input_token_reduction'] is None
    for _ in range(3):
        relay_command(local, 'reconcile')
    assert relay_command(local, 'metrics') == all_cycles
    assert 'Potential no-clear input-token reduction (estimate): 70' in local.run('project-relay', 'metrics').out
    assert '"fox_metrics":' not in local.restores[0]
    saved = (projects.meta_dir('pilot') / 'relay.json').read_text()
    assert 'private fixture prompt content' not in saved
    local.here.restore_receipt = True
    assert finish_boundary(local, p.fox)['restore_state'] == 'confirmed'
    sample('second-restore-start', 100, 9)
    relay_command(local, 'reconcile')
    if replace_fox:
        registry.upsert_session(p.fox, {'agent_pid': 999, 'agent_started': time.time()})
    sample('second-restore-late', 40, 4)
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    filtered = relay_command(local, 'metrics', '--action', 'M1A2')
    second, = filtered['cycles']
    if replace_fox:
        assert second['recovery_window']['phase'] == 'interrupted'
        assert second['recovery_usage']['tokens']['total_input_tokens'] == 100
        assert second['estimate_unavailable_reason'] == 'incomplete_recovery_input'
    else:
        assert second['recovery_usage']['tokens']['total_input_tokens'] == 140
        assert second['observed_request_input_reduction'] == -20
        assert filtered['potential_no_clear_estimate']['potential_input_token_reduction'] == -60


def test_unknown_attempts_are_observed_without_repeating(local):
    p = pilot(local)
    (p.folder / 'proof.md').write_text('evidence')
    local.here.session = p.fox
    local.here.clear_mode = 'interrupt'
    local.here.restore_receipt = False
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    result = finish_boundary(local, p.fox)
    assert result['clear_state'] == result['delivery_state'] == 'unknown'
    assert local.clears == [p.fox] and not local.restores
    relay_command(local, 'reconcile', '--retry', result['event_id'], '--reason', 'Retry', code=3)
    dispatch(local, p, 'M1A2', code=3)
    local.confirm_clear(p.fox)
    for _ in range(4):
        relay_command(local, 'reconcile')
    result = relay_command(local, 'recovery')['reset']
    assert result['clear_state'] == 'confirmed' and result['restore_state'] == 'unknown'
    assert local.clears == [p.fox] and len(local.restores) == 1
    dispatch(local, p, 'M1A2', code=3)
    local.acknowledge(p.fox, local.restores[0])
    assert dispatch(local, p, 'M1A2')['action'] == 'M1A2'
    assert local.clears == [p.fox] and len(local.restores) == 1


def test_interrupted_restore_keeps_the_saved_send_reservation(local, monkeypatch):
    p = pilot(local)
    (p.folder / 'proof.md').write_text('Evidence')
    local.here.session = p.fox
    local.here.restore_receipt = False
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    relay_command(local, 'reconcile')
    assert snapshot_state()['deliveries']['B-P1R1-M1A1']['clear_state'] == 'confirmed'
    terminal = PromptPane.active(p.fox, None, detached=True)
    enter = type(terminal).enter

    class ProcessLost(BaseException):
        pass

    def interrupted_submission(pane):
        enter(pane)
        raise ProcessLost

    with monkeypatch.context() as patch:
        patch.setattr(type(terminal), 'enter', interrupted_submission)
        with pytest.raises(ProcessLost):
            relay_command(local, 'reconcile')

    assert snapshot_state()['deliveries']['B-P1R1-M1A1']['restore_state'] == 'sending'
    for _ in range(2):
        relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['restore_state'] == 'unknown'
    assert local.clears == [p.fox] and len(local.restores) == 1
    local.acknowledge(p.fox, local.restores[0])
    relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['restore_state'] == 'confirmed'
    assert local.clears == [p.fox] and len(local.restores) == 1


def test_codex_conversation_can_first_be_identified_at_the_restore_receipt(local):
    p = pilot(local, fox_args=('--fox-tool', 'codex', '--fox-model', 'GPT-6.2-Sol'))
    (p.folder / 'proof.md').write_text('Evidence')
    local.here.session = p.fox
    local.here.clear_mode = 'manual'
    local.here.restore_receipt = False
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    assert finish_boundary(local, p.fox)['clear_state'] == 'unknown'
    local.cleared[p.fox] = 'fresh'
    local.signal(p.fox, 'SessionStart', source='clear', conversation=None)
    relay_command(local, 'reconcile')
    reset = relay_command(local, 'recovery')['reset']
    assert reset['clear_state'] == 'confirmed' and reset['post_conversation'] is None
    relay_command(local, 'reconcile')
    assert len(local.restores) == 1
    local.conversations[p.fox] = 'codex-allocated-on-first-prompt'
    local.acknowledge(p.fox, local.restores[0])
    relay_command(local, 'reconcile')
    reset = relay_command(local, 'recovery')['reset']
    assert reset['restore_state'] == 'confirmed' and reset['post_conversation'] == local.conversations[p.fox]
    assert local.clears == [p.fox] and len(local.restores) == 1


def test_clipped_recovery_interval_can_be_counted_once_as_action_usage(local, monkeypatch):
    p = pilot(local, fox_args=('--fox-tool', 'codex', '--fox-model', 'GPT-6.2-Sol'))
    (p.folder / 'proof.md').write_text('Evidence')
    local.here.session = p.fox
    local.here.restore_receipt = False
    monkeypatch.setattr(local.boundary.metrics, 'RECOVERY_SETTLE', 0)

    def complete(action):
        relay_command(local, 'note', action, '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                      '--done', '--request-id', f'complete-{action}')

    complete('M1A1')
    assert finish_boundary(local, p.fox)['restore_state'] == 'unknown'
    transcript = local.root / f'{local.conversations[p.fox]}.jsonl'
    # The first cumulative counter predates the receipt and contributes no new usage.
    transcript.write_text(json.dumps(codex_count(time.time(), {'input_tokens': 500}, None)) + '\n')
    local.acknowledge(p.fox, local.restores[0])
    with transcript.open('a') as stream:
        stream.write(json.dumps(codex_count(time.time(), {'input_tokens': 540}, None)) + '\n')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    complete('M1A2')

    result = relay_command(local, 'metrics')
    first, second = result['cycles']
    assert first['recovery_usage']['tokens']['total_input_tokens'] is None
    assert second['action_usage']['coverage']['cumulative_intervals'] == 1
    assert result['measured_usage']['tokens']['total_input_tokens'] == 40
    assert relay_command(local, 'metrics', '--action', 'M1A2')['measured_usage'] == second['action_usage']


def test_replaced_process_and_disabled_plugin_do_not_clear(local):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    _, submitted = report(local, p, task)
    local.here.session = p.fox
    relay_command(local, 'task', 'accept', task['id'], '--report', submitted['report_id'],
                  '--checked', 'Verified', '--request-id', 'accepted')
    local.signal(p.fox, 'Stop')
    local.set_flags(**{'project-relay': False})
    local.run('project-relay', 'reconcile', '--project', 'pilot', code='plugin is disabled')
    assert not local.clears
    local.set_flags(**{'project-relay': True})
    registry.upsert_session(p.fox, {'agent_pid': 999, 'agent_started': 2.0})
    relay_command(local, 'reconcile')
    detail = relay_command(local, 'recovery')['reset']
    assert detail['clear_state'] == 'pending' and 'replaced' in detail['error']
    assert not local.clears and not local.restores
    local.here.session = p.paxton
    assert relay_command(local, 'run', 'close', '--revision', 'P1R1', '--reason', 'Owner closed',
                         '--request-id', 'close')['run_state'] == 'closed'
    assert relay_command(local, 'recovery')['reset']['clear_state'] == 'skipped'
    assert p.fox not in local.stops and not local.clears and not local.restores
    assert 'closed by Paxton' in track.closed_state('pilot')


def test_open_correction_and_failed_attempt_preserve_fox_context(local):
    p = pilot(local, count=3)
    local.here.session = p.fox
    first = dispatch(local, p)
    second = dispatch(local, p, 'M1A2', request='second', name='second')
    _, submitted = report(local, p, first)
    local.here.session = p.fox
    relay_command(local, 'task', 'fail', first['id'], '--note', 'Incomplete attempt', '--request-id', 'fail-first')
    assert relay_command(local, 'recovery')['recovery'] is None
    first = dispatch(local, p, request='retry-first')
    _, submitted = report(local, p, first)
    local.here.session = p.fox
    relay_command(local, 'task', 'accept', first['id'], '--report', submitted['report_id'],
                  '--checked', 'Verified', '--request-id', 'accept-first')
    assert not local.clears
    _, submitted = report(local, p, second)
    local.here.session = p.fox
    assert submitted['delivery_state'] == 'queued'
    relay_command(local, 'task', 'accept', second['id'], '--report', submitted['report_id'],
                  '--checked', 'Verified again', '--request-id', 'accept-second', code=3)
    relay_command(local, 'yield', 'waiting', '--revision', 'P1R1', '--next', 'Inspect the other report after reset.',
                  '--request-id', 'first-stop')
    assert finish_boundary(local, p.fox)['event_id'] == 'B-P1R1-M1A1'
    recovered = relay_command(local, 'recovery')
    assert recovered['recovery']['pending_reports'] == {'count': 1, 'first': [submitted['report_id']]}
    assert submitted['report_id'] in {row['event_id'] for row in relay_command(local, 'recovery', '--events')['entries']}
    relay_command(local, 'task', 'reject', second['id'], '--report', submitted['report_id'],
                  '--feedback', 'Complete the checks', '--request-id', 'reject-second')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    assert local.clears == [p.fox]
    _, submitted = report(local, p, second, round_n=2)
    local.here.session = p.fox
    relay_command(local, 'task', 'accept', second['id'], '--report', submitted['report_id'],
                  '--checked', 'Verified again', '--request-id', 'accept-second')
    relay_command(local, 'yield', 'waiting', '--revision', 'P1R1', '--next', 'Proceed with the pending reset.',
                  '--request-id', 'new-stop')
    reset = finish_boundary(local, p.fox)
    assert reset['event_id'] == 'B-P1R1-M1A2'
    assert reset['pre_conversation'] == recovered['reset']['post_conversation']
    assert len(local.clears) == len(local.restores) == 2


def test_concurrent_reports_stay_individually_reviewable_across_one_boundary(local, monkeypatch):
    p = pilot(local, count=3)
    local.here.session = p.fox
    tasks = [dispatch(local, p, f'M1A{i}', request=f'open-{i}', name=f'worker-{i}') for i in (2, 3)]
    (p.folder / 'direct.md').write_text('Direct action evidence\n')
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--done', '--evidence', 'direct.md',
                  '--text', 'Verified the direct action', '--request-id', 'complete')

    context = thread_local()
    barrier = Barrier(len(tasks))
    relay_cli = import_module('agentop.plugins.project-relay.cli')
    current = ops.current_session
    monkeypatch.setattr(ops, 'current_session', lambda: getattr(context, 'here', None) or current())

    def submit(task):
        artifact = p.folder / task['artifact']
        artifact.parent.mkdir(exist_ok=True, parents=True)
        artifact.write_text(f"Evidence for {task['id']}\n")
        context.here = (task['dispatch']['session'], 'pilot')
        barrier.wait(timeout=10)
        return relay_cli.task_report(SimpleNamespace(project='pilot', task=task['id'], round=1,
                                                     summary='Worker evidence', blocked=False, request_id='report'))

    with ThreadPoolExecutor(len(tasks)) as pool:
        reports = list(pool.map(submit, tasks))
    assert {report['delivery_state'] for report in reports} == {'queued'}
    assert not local.clears
    relay_command(local, 'yield', 'waiting', '--revision', 'P1R1', '--next', 'Review the Worker evidence after reset.',
                  '--request-id', 'checkpoint')
    assert finish_boundary(local, p.fox)['restore_state'] == 'confirmed'
    assert {row['event_id'] for row in relay_command(local, 'recovery', '--events')['entries']} == {
        report['report_id'] for report in reports}
    for i, (task, report) in enumerate(zip(tasks, reports, strict=True), 2):
        assert relay_command(local, 'task', 'show', task['id'])['pending_report_id'] == report['report_id']
        decision = ('task', 'accept', task['id'], '--report', report['report_id'],
                    '--checked', 'Independently checked artifact and criteria', '--request-id', f'accept-{i}')
        if i == 2:
            relay_command(local, *decision)
        else:
            assert 'Fox action boundary' in relay_command(local, *decision, code=3).err
    assert len(local.clears) == 1


def test_paused_clear_restores_latest_revision_and_queued_events_once(local):
    p = pilot(local)
    (p.folder / 'proof.md').write_text('Evidence')
    local.here.session = p.fox
    asked = relay_command(local, 'yield', 'owner', '--revision', 'P1R1', '--action', 'M1A2',
                          '--question', 'Run the second check?', '--recommend', 'Run it', '--default', 'Wait',
                          '--next', 'Verify the first action.', '--request-id', 'owner')
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['clear_state'] == 'confirmed'
    assert local.clears == [p.fox] and not local.restores

    local.here.session = p.paxton
    pause = relay_command(local, 'run', 'pause', '--revision', 'P1R1', '--reason', 'Owner pause',
                          '--request-id', 'pause')
    answer = relay_command(local, 'decision', 'answer', asked['question_id'], '--answer', 'Proceed',
                           '--request-id', 'answer')
    assert not local.restores
    doc = relay_command(local, 'plan', 'show', '--revision', 'P1R1')['document']
    doc['milestones'][0]['actions'].append({'title': 'Additional check', 'goal': 'Check extra work',
                                            'acceptance': ['Additional evidence']})
    publish(local, doc, 'P1R1', 'append', replace=p.draft['draft_id'])
    resume = relay_command(local, 'run', 'resume', '--revision', 'P1R2', '--request-id', 'resume')
    assert resume['run_state'] == 'running'

    recovery = import_module('agentop.plugins.project-relay.recovery')
    relay = local.boundary.relay

    def reconcile_once(_):
        with relay.locked('pilot'):
            recovery.reconcile('pilot', relay.state('pilot'))

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(reconcile_once, range(8)))
    assert local.clears == [p.fox] and len(local.restores) == 1
    head = relay_command(local, 'recovery')['recovery']
    assert head['completion']['revision'] == 'P1R1'
    assert head['approved_revision'] == head['executing_revision'] == 'P1R2'
    included = relay_command(local, 'recovery', '--events')['entries']
    assert answer['answer_id'] in {row['event_id'] for row in included}
    assert resume['instruction_id'] in {row['event_id'] for row in included}
    assert pause['instruction_id'] not in {row['event_id'] for row in included}
    assert relay_command(local, 'execution', 'show', '--event', answer['answer_id'])['event']['question_id'] == asked['question_id']
    assert relay_command(local, 'plan', 'show', '--revision', 'P1R1', '--action', 'M1A1')['action']['acceptance'] == ['Evidence 1']


def test_owner_prompt_after_clear_blocks_restoration_and_close_remains_available(local):
    p = pilot(local)
    (p.folder / 'proof.md').write_text('Evidence')
    local.here.session = p.fox
    relay_command(local, 'note', 'M1A1', '--revision', 'P1R1', '--text', 'Verified', '--evidence', 'proof.md',
                  '--done', '--request-id', 'complete')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['clear_state'] == 'confirmed'
    local.drafts[p.fox] = 'Owner draft after clear'
    relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['restore_state'] == 'pending'
    assert not local.restores and local.drafts.pop(p.fox) == 'Owner draft after clear'
    local.signal(p.fox, 'UserPromptSubmit')
    local.signal(p.fox, 'Stop')
    relay_command(local, 'reconcile')
    assert relay_command(local, 'recovery')['reset']['restore_state'] == 'unknown'
    dispatch(local, p, 'M1A2', code=3)

    local.here.session = p.paxton
    close = relay_command(local, 'run', 'close', '--revision', 'P1R1', '--reason', 'Owner close',
                          '--request-id', 'close')
    assert close['run_state'] == 'closed'
    assert local.clears == [p.fox] and not local.restores
