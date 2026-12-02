import asyncio
import json
import sys
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agentop import agentclis, cli, coordinator, ops, paths, projects, registry
from agentop.agentclis.base import AgentCli, QuotaWindow
from agentop.plugins.projects import pursuit, track
from agentop.results import OpsError, StartResult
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
    here = SimpleNamespace(session=None, fail_prompt=False)
    live, launches, prompts, wakes, stops = {}, [], {}, [], []
    monkeypatch.setattr(Session, "current", lambda: here.session)
    monkeypatch.setattr(Session, "list_all", lambda: live.copy())

    class FakeCli(AgentCli):
        boot_seconds = 0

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
            prompts[name] = text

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

    def wake(target, text, project):
        assert pursuit.open_tasks(project)[0]["rounds"][0].get("reported_at") is not None
        wakes.append((target, text, project))
        if target not in live:
            raise OpsError("Fox is offline")

    def stop(name):
        assert any(t["status"] == "accepted" and t["dispatch"]["session"] == name for t in pursuit.load_tasks("pilot"))
        stops.append(name)
        del live[name]

    monkeypatch.setattr(cli, "deliver", wake)
    monkeypatch.setattr(ops, "stop", stop)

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
                           wakes=wakes, stops=stops, set_flags=set_flags, root=tmp_path)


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
    assert local.wakes[-1][0] == original_fox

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
    assert local.wakes[-1][0] == fox and report2["fox_wake_error"] is None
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
