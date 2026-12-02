import asyncio
import json
import sys
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agentop import agentclis, cli, coordinator, ops, paths, projects, registry
from agentop.agentclis.base import AgentCli, QuotaWindow
from agentop.plugins.projects import progress, pursuit, track, wake
from agentop.results import OpsError, StartResult
from agentop.status_feed import SessionStatus
from agentop.tmux import Session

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
    here = SimpleNamespace(session=None, fail_prompt=False, drop_brief=False, drop_wake=False, transcript=False)
    live, launches, prompts, wakes, stops = {}, [], {}, [], []
    drafts, status, messages, cleared = {}, {}, {}, {}
    monkeypatch.setattr(Session, "current", lambda: here.session)
    monkeypatch.setattr(Session, "list_all", lambda: live.copy())

    class FakeCli(AgentCli):
        boot_seconds = 0
        prompt_mark = ">"

        def draft(self, screen):
            return "" if screen == "fresh" else screen

        def cleared(self, screen):
            return screen == "fresh"

        def conversation_reader(self, path):
            from agentop.conversation import Message

            def read(row, context):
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
            return StartResult(name, len(launches), agent_session_id=resumed or f"conversation-{len(launches)}")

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
    for name in ("codex", "claude", "antigravity"):
        fake = FakeCli()
        fake.name = name
        fake.models = agentclis.get_agent(name).models if name != "antigravity" else ()
        agents.append(fake)
        if name != "antigravity":
            binary = bin_dir / name
            binary.write_text("#!/bin/sh\nexit 99\n")
            binary.chmod(0o755)
    monkeypatch.setattr(agentclis, "AGENTS", agents)

    def record(name, text):
        messages.setdefault(name, []).append(text)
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

    def stop(name):
        records = pursuit.load_tasks('pilot')
        role = registry.load()['sessions'][name]['display_name']
        if role not in ('Paxton', 'Fox'):
            assert any(t['status'] in ('accepted', 'failed') and t['dispatch']['session'] == name for t in records)
        stops.append(name)
        del live[name]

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
                           messages=messages, record=record, cleared=cleared)


PAIR_ARGS = ("--paxton-tool", "codex", "--paxton-model", "GPT-6.2-Sol",
             "--fox-tool", "claude", "--fox-model", "Sonnet 5.5")


def snapshot(path):
    return {p.relative_to(path): p.read_bytes() if p.is_file() else None for p in path.rglob("*")}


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
    assert sessions[paxton]["agent_session_id"] != sessions[fox]["agent_session_id"]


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
    assert local.launches[-1].resumed == original_paxton and local.here.session not in local.prompts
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


def pilot(local, *, count=2):
    local.set_flags(**{'project-relay': True})
    local.here.transcript = True
    created = relay_command(local, 'create', 'pilot', *PAIR_ARGS)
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


def report(local, p, task, round_n=1, *, blocked=False):
    artifact = p.folder / task['artifact']
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(f'Evidence {round_n}\n')
    local.here.session = task['dispatch']['session']
    args = ('task', 'report', '--task', task['id'], '--round', str(round_n), '--summary', 'Recorded local evidence',
            '--request-id', f"report-{task['id']}-{round_n}", *(('--blocked',) if blocked else ()))
    return args, relay_command(local, *args)


def test_drafts_append_revise_and_direction_preserve_pinned_worker_criteria(local, monkeypatch):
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


def test_checkpoint_recovery_after_acceptance_and_before_passive_ping(local, monkeypatch):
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


def test_waiting_owner_blocked_clear_and_run_controls(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    task = dispatch(local, p)
    local.status[p.fox] = SessionStatus(p.fox, 'working', time.time(), 'hook')
    args = ('yield', 'waiting', '--revision', 'P1R1', '--next', 'Check the Worker report when it arrives.',
            '--request-id', 'waiting', '--clear')
    waiting = relay_command(local, *args)['checkpoint_id']
    assert 'Check the Worker report' in pursuit.read_next('pilot')
    called = []

    def interrupted_clear(pane):
        assert pane.sid == p.fox
        assert 'Check the Worker report' in pursuit.read_next('pilot')
        called.append(pane.sid)
        local.cleared[pane.sid] = 'fresh'
        return None

    monkeypatch.setattr(wake, 'clear', interrupted_clear)
    local.status[p.fox] = SessionStatus(p.fox, 'done', time.time(), 'hook')
    local.drafts[p.fox] = 'Fox draft'
    relay_command(local, 'reconcile')
    assert not called
    local.drafts.pop(p.fox)
    attempt = relay_command(local, 'reconcile')['deliveries']
    assert next(d for d in attempt if d['event_id'] == f'{waiting}:clear')['delivery_state'] == 'unknown'
    next_delivery = relay_command(local, 'reconcile')['deliveries']
    assert next(d for d in next_delivery if d['event_id'] == f'{waiting}:clear')['delivery_state'] == 'confirmed'
    assert called == [p.fox]
    local.cleared.pop(p.fox)
    relay_command(local, 'reconcile')
    assert 'resume from the saved checkpoint' in local.wakes[-1][1]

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

    result = relay_command(local, *args)
    assert relay_command(local, *args)['event_id'] == result['event_id']
    assert track.find_action(track.load_plan('pilot'), 1, 1)['status'] == 'done'
    assert track.has_entry('pilot', 'M1A1')
    assert path.read_text().count('Verified the proof') == 1
    notes = progress.read('pilot')['notes']
    assert [note['id'] for note in notes] == [f"P1_M1A1 note relay-{result['event_id']}"]
    assert 'proof.md' in notes[0]['body']
    relay_command(local, 'milestone', 'close', 'M1', '--revision', 'P1R1', '--summary', 'Checked the proof',
                  '--request-id', 'milestone')


@pytest.mark.parametrize(('clear', 'defer_delivery'), [(False, False), (True, False), (True, True)])
def test_next_run_wakes_existing_fox_once(local, monkeypatch, clear, defer_delivery):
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
    done = relay_command(local, 'yield', 'done', '--revision', 'P1R1', '--evidence', task['artifact'], '--next',
                         'Wait for another approved plan', '--request-id', 'done-1', *(('--clear',) if clear else ()))
    if clear:
        def clear_fox(pane):
            assert pane.sid == p.fox
            local.cleared[pane.sid] = 'fresh'
            return 'cleared screen'

        monkeypatch.setattr(wake, 'clear', clear_fox)
        monkeypatch.setattr(wake, 'AFTER_STOP_SECONDS', 0)
        local.status[p.fox] = SessionStatus(p.fox, 'done', time.time(), 'hook')
        deliveries = relay_command(local, 'reconcile')['deliveries']
        assert next(d for d in deliveries if d['event_id'] == f"{done['checkpoint_id']}:clear")['delivery_state'] == 'confirmed'

    local.here.session = p.paxton
    doc = relay_command(local, 'plan', 'show', '--revision', 'P1R1')['document']
    doc['milestones'][0]['actions'].append({'title': 'Check again', 'goal': 'Verify new work', 'acceptance': ['Evidence']})
    publish(local, doc, 'P1R1', 'append', replace=p.draft['draft_id'])
    before = len(local.messages[p.fox])
    args = ('run', 'start', '--revision', 'P1R2', '--request-id', 'start-2')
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
        assert client.patch('/api/v2/plugins/project-relay', json={'enabled': False}, headers=auth).status_code == 200
        assert client.get(f'{base}/projects/pilot/status', headers=auth).status_code == 404
