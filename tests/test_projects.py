"""Projects and their Coordinator (docs/0_13_projects.md)."""

import time

import pytest

from agentop import coordinator, ops
from agentop.coordinator_skill import PATH as COORDINATOR_SKILL_SOURCE
from agentop.core import Project, ProjectError, Projects, ProjectState
from agentop.core import records as registry
from agentop.core.tmux import CapturePane
from tests.test_service_live import run_service


@pytest.fixture
def quick_boot(fake_agents):
    for agent in fake_agents.values():
        agent.boot_seconds = 0.2


def wait_for_screen(name, text, timeout=5.0):
    deadline = time.monotonic() + timeout
    while text not in CapturePane.scrollback(name):
        assert time.monotonic() < deadline, CapturePane.scrollback(name)
        time.sleep(0.1)


def test_the_coordinator_is_codex_then_claude_then_any():
    assert coordinator.pick_tool(["antigravity", "claude", "codex"]) == "codex"
    assert coordinator.pick_tool(["antigravity", "claude"]) == "claude"
    assert coordinator.pick_tool(["antigravity"]) == "antigravity"
    assert coordinator.pick_tool([]) is None


def test_the_project_skill_is_only_for_projects_plugin_coordinators():
    phrase = "You own the project's objective. Your job is pursuit"
    project = Project("alpha", {"owner": "projects"})
    dialogue = Project("debate", {"owner": "dialogue"})

    assert phrase not in coordinator.instructions(project)
    assert "COORDINATOR_SKILL.md" in coordinator.instructions(project)
    assert "COORDINATOR_SKILL.md" not in coordinator.instructions(dialogue)
    assert "## Coordinator rules" in coordinator.instructions(project)
    assert "## Coordinator rules" not in coordinator.instructions(dialogue)
    assert "agentop coordinator task start --action" in coordinator.instructions(project)
    assert "agentop coordinator" not in coordinator.instructions(dialogue)
    prompt = coordinator.welcome_prompt(project)
    normalized = " ".join(prompt.split())
    assert phrase in normalized
    for command in ("agentop project show", "agentop coordinator task start", "agentop coordinator task accept",
                    "agentop coordinator yield", "agentop coordinator review", "agentop coordinator status"):
        assert command in normalized
    assert "agentop coordinator yield owner --question" in normalized.split("<project-coordinator-skill>")[0]
    assert "Your context is cleared only after `done`" in normalized
    assert phrase in coordinator.resume_prompt(project)
    assert "agentop coordinator status" in coordinator.resume_prompt(project)
    assert "STATE.md" not in coordinator.resume_prompt(project).split("<project-coordinator-skill>")[0]
    assert phrase not in coordinator.welcome_prompt(dialogue)
    assert "agentop coordinator yield" not in coordinator.welcome_prompt(dialogue)
    assert coordinator.resume_prompt(dialogue) == ""
    assert phrase not in coordinator.member_header(project, "dev")


def test_names_and_the_default_project(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    assert Projects.is_valid_name("my-app_2") and not Projects.is_valid_name("My App") and not Projects.is_valid_name("")
    assert Projects.default().owner == Projects.CORE
    Projects.create("alpha", owner="projects", welcome="plan things")
    assert (Projects.folder("alpha") / "code").is_dir()
    with pytest.raises(ProjectError):
        Projects.create("alpha", owner="projects")
    assert [p.name for p in Projects.list(owner="projects")] == ["alpha"]
    with pytest.raises(ProjectError):
        Projects.default().close(while_running=True)
    assert not Projects.kept("alpha")
    Projects.get("alpha").close(while_running=True)
    assert Projects.find("alpha") is None and Projects.folder("alpha").is_dir() and Projects.kept("alpha")
    assert [p.name for p in Projects.list(owner="projects", state=ProjectState.CLOSED)] == ["alpha"]
    assert Projects.list(owner="dialogue", state=ProjectState.CLOSED) == []
    Projects.create("alpha", owner="projects")
    assert Projects.list(owner="projects", state=ProjectState.CLOSED) == []
    assert not hasattr(Projects, "remove")


def test_the_instructions_are_written_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    found = Projects.create("alpha", owner="projects", instructions="Run the alpha project.")
    coordinator.write_instructions(found)
    agents = Projects.folder("alpha") / "AGENTS.md"
    assert "Coordinator of alpha" in agents.read_text() and "Run the alpha project." in agents.read_text()
    assert f"{Projects.folder('alpha')}/code/<source-tree>" in agents.read_text()
    assert "You own the project's objective" not in agents.read_text()
    assert (Projects.folder("alpha") / "CLAUDE.md").read_text() == "@AGENTS.md\n"
    assert (Projects.folder("alpha") / coordinator.COORDINATOR_SKILL_FILE).read_text() == COORDINATOR_SKILL_SOURCE.read_text()
    assert not (Projects.folder("alpha") / "STATE.md").exists()
    assert "# Direction 1" in (Projects.folder("alpha") / "track/1/DIRECTION.md").read_text()
    assert "## M1 " in (Projects.folder("alpha") / "track/1/PLAN.md").read_text()
    # The owner's text stays; only agentop's rules block is added, then kept up to date.
    agents.write_text("the owner's own")
    coordinator.write_instructions(found)
    text = agents.read_text()
    assert text.startswith("the owner's own") and text.count(coordinator.RULES_BEGIN) == 1
    agents.write_text(text.replace("## Coordinator rules", "## Old rules"))
    coordinator.write_instructions(found)
    assert agents.read_text() == text
    dialogue = Projects.create("talk", owner="dialogue")
    coordinator.write_instructions(dialogue)
    (Projects.folder("talk") / "AGENTS.md").write_text("the dialogue's own")
    coordinator.write_instructions(dialogue)
    assert (Projects.folder("talk") / "AGENTS.md").read_text() == "the dialogue's own"


def test_a_session_inside_the_project_needs_no_extra_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="projects")
    repo = Projects.folder("alpha") / "code" / "app"
    repo.mkdir()

    assert ops._launch_params({}, str(Projects.folder("alpha")), "alpha") == {}
    assert ops._launch_params({}, str(repo), "alpha") == {}
    assert ops._launch_params({}, str(tmp_path / "outside"), "alpha") == {
        "add_dir": str(Projects.folder("alpha"))
    }


def test_only_default_sessions_get_remote_control(tmp_path, monkeypatch):
    from agentop.harnesses.claude import ClaudeHarness

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="projects")
    assert ops._launch_params({}, str(tmp_path / "repo"), Projects.DEFAULT) == {"remote_control": True}
    assert "remote_control" not in ops._launch_params({}, str(tmp_path / "repo"), "alpha")
    claude = ClaudeHarness()
    assert "--remote-control" not in claude.launch_cmd and "--remote-control" not in claude.get_resume_cmd("S")
    assert claude._build_cmd(claude.launch_cmd, {"remote_control": True}).endswith(" --remote-control")
    assert "--remote-control" not in claude._build_cmd(claude.launch_cmd, {"add_dir": "/x"})


def test_a_default_session_gets_no_project_header(fake_agents, quick_boot, tmp_path):
    name = ops.start("fakeagent", str(tmp_path), "dev").name
    ops.first_prompt(name, "build it")
    wait_for_screen(name, "got: build it")
    assert "[agentop project" not in CapturePane.scrollback(name)


def test_a_session_outside_the_folder_is_told_about_its_project(fake_agents, quick_boot, tmp_path):
    Projects.create("alpha", owner="projects")
    name = ops.start("fakeagent", str(tmp_path), "dev", project="alpha").name
    ops.first_prompt(name, "build it")
    wait_for_screen(name, "[agentop project alpha] You are `dev`")
    wait_for_screen(name, "got: build it")
    assert "The Coordinator owns pursuit" not in CapturePane.scrollback(name)
    assert registry.load()["sessions"][name]["project"] == "alpha"


def test_the_projects_plugin_makes_closes_and_loads_again_its_own(fake_agents, quick_boot):
    with run_service() as service:
        base = "/plugin/projects/projects"
        assert service.http.post(base, json={"name": "Bad Name"}).status_code == 400
        made = service.http.post(base, json={"name": "alpha"})
        assert made.status_code == 201, made.text
        assert [p["name"] for p in service.http.get(base).json()] == ["alpha"]
        coordinator_row = next(
            r for r in service.http.get("/core/projects/alpha/sessions").json() if r["display_name"] == "Coordinator"
        )
        service.wait_for(coordinator_row["id"], "running")
        wait_for_screen(coordinator_row["id"], "Your job is pursuit")
        assert "Run the alpha" not in (Projects.folder("alpha") / "AGENTS.md").read_text()
        assert "You run this project" in (Projects.folder("alpha") / "AGENTS.md").read_text()
        skill = Projects.folder("alpha") / coordinator.COORDINATOR_SKILL_FILE
        assert skill.is_file()
        instructions = (Projects.folder("alpha") / "AGENTS.md").read_text()
        assert "git status --porcelain=v1 --untracked-files=all" not in instructions
        assert "git status --porcelain=v1 --untracked-files=all" in skill.read_text()
        assert service.http.post(f"{base}/alpha/coordinator").json()["id"] == coordinator_row["id"]

        registry.upsert_session(coordinator_row["id"], {"agent_session_id": "ALPHA-COORD-1"})
        assert service.http.post(f"/core/sessions/{coordinator_row['id']}/stop").status_code == 200
        service.wait_gone(coordinator_row["id"], timeout=5)
        refused = service.http.post(f"{base}/alpha/coordinator")
        assert refused.status_code == 409, refused.text
        for _ in range(3):
            assert service.http.get(base).json()[0]["name"] == "alpha"
            assert service.http.get("/core/projects/alpha").status_code == 200
            assert service.http.get("/core/projects/alpha/sessions").json() == []
        assert service.http.post(f"{base}/alpha/close").status_code in (404, 405)
        assert service.http.post(f"{base}/default/close").status_code in (404, 405)
        assert service.http.post(f"{base}/nope/coordinator").status_code == 404
        assert service.http.delete(f"{base}/alpha").status_code in (404, 405)
        assert Projects.find("alpha") is not None

    # Service startup and its scans preserve a project without a Coordinator.
    with run_service() as service:
        assert service.http.get(base).json()[0]["name"] == "alpha"
        assert service.http.get("/core/projects/alpha/sessions").json() == []
        assert service.http.post(f"{base}/alpha/coordinator").status_code == 409

        # A closed project's kept folder, created again, is loaded as it is and its Coordinator resumes.
        (Projects.folder("alpha") / "track/1/CLOSED.md").write_text("# Closed\n\n- 2026-11-25 10:00 closed by `Coordinator` of alpha\n")
        Projects.get("alpha").close(while_running=True)
        assert service.http.get(base).json() == []
        closed = service.http.get(f"{base}/closed").json()
        assert [p["name"] for p in closed] == ["alpha"]
        assert service.http.post(f"{base}/missing/reopen").status_code == 404
        again = service.http.post(f"{base}/alpha/reopen")
        assert again.status_code == 201, again.text
        assert service.http.get(f"{base}/closed").json() == []
        assert service.http.post(f"{base}/alpha/reopen").status_code == 404
        row = next(r for r in service.http.get("/core/projects/alpha/sessions").json()
                   if r["display_name"] == "Coordinator" and r["id"] != coordinator_row["id"])
        service.wait_for(row["id"], "running")
        wait_for_screen(row["id"], "You are resuming this project's Coordinator session")
        assert registry.load()["sessions"][row["id"]]["agent_session_id"] == "ALPHA-COORD-1"
        assert (Projects.folder("alpha") / "track/1/CLOSED.md").read_text().splitlines()[-1].endswith(
            "reopened by the owner, in the app")


@pytest.mark.parametrize("status", [None, "exited", "failed"])
def test_stale_coordinator_requests_cannot_start_or_resume_projects(tmp_path, monkeypatch, status):
    from agentop import ops
    from agentop.ops import OpsError

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    found = Projects.create("alpha", owner="projects")
    rows = [{"id": "coord-1", "project": "alpha", "display_name": "Coordinator", "status": status}] if status else []

    def unexpected(*args, **kwargs):
        pytest.fail("a stale request must not write instructions, close, create or resume")

    monkeypatch.setattr(coordinator, "write_instructions", unexpected)
    monkeypatch.setattr(ops, "start", unexpected)
    monkeypatch.setattr(ops, "resume_session", unexpected)
    for _ in range(2):
        with pytest.raises(OpsError):
            ops.ensure_coordinator("alpha", ["codex"], rows)

    # The project closes while a request is reading its metadata.
    def closing(name):
        (Projects.meta_dir(name) / "project.json").unlink()
        return found

    monkeypatch.setattr(Projects, "get", staticmethod(closing))
    with pytest.raises(OpsError):
        ops.ensure_coordinator("alpha", ["codex"], rows)
    assert not (Projects.folder("alpha") / "AGENTS.md").exists()


def test_a_chosen_coordinator_tool_is_checked_first_then_started(fake_agents, quick_boot):
    with run_service() as service:
        base = "/plugin/projects/projects"
        for tool in ("brokenagent", "nope", ""):
            refused = service.http.post(base, json={"name": "beta", "tool": tool})
            assert refused.status_code == 400, refused.text
        assert Projects.find("beta") is None and not Projects.folder("beta").exists()

        def coordinator_of(name):
            return next(r for r in service.stream.list() if r["project"] == name and r["display_name"] == "Coordinator")

        # Picked by default, fakeagent would start; the chosen tool wins.
        assert service.http.post(base, json={"name": "beta", "tool": "slowagent"}).status_code == 201
        assert coordinator_of("beta")["tool"] == "slowagent"
        assert service.http.post(base, json={"name": "gamma"}).status_code == 201
        assert coordinator_of("gamma")["tool"] == "fakeagent"

        # A kept folder: a refused tool leaves its closed track as it was.
        Projects.get("gamma").close(while_running=True)
        closed = Projects.folder("gamma") / "track/1/CLOSED.md"
        closed.parent.mkdir(parents=True, exist_ok=True)
        closed.write_text("# Closed\n\n- 2026-11-25 10:00 closed by `Coordinator` of gamma\n")
        assert service.http.post(base, json={"name": "gamma", "tool": "nope"}).status_code == 400
        assert "reopened" not in closed.read_text()
        assert Projects.find("gamma") is None


def test_a_kept_project_resumes_its_coordinator_only_with_the_same_tool(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agentop import ops
    from agentop.ops import OpsError

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="projects")
    registry.upsert_session("old-coord", {
        "project": "alpha", "display_name": "Coordinator", "tool": "codex", "agent_session_id": "OLD-1", "created_at": 1,
    })
    started = []
    monkeypatch.setattr(ops, "resume_session", lambda tool, resume_id, *a, **k: started.append((tool, resume_id)) or SimpleNamespace(name=tool))
    monkeypatch.setattr(ops, "start", lambda tool, *a, **k: started.append((tool, None)) or SimpleNamespace(name=tool))
    monkeypatch.setattr(ops, "first_prompt", lambda *a, **k: None)
    monkeypatch.setattr(coordinator, "write_instructions", lambda found: None)

    ops.ensure_coordinator("alpha", ["codex", "claude"], [], creating=True)
    ops.ensure_coordinator("alpha", ["codex", "claude"], [], creating=True, tool="codex")
    ops.ensure_coordinator("alpha", ["codex", "claude"], [], creating=True, tool="claude")
    with pytest.raises(OpsError, match="not an installed"):
        ops.ensure_coordinator("alpha", ["codex"], [], creating=True, tool="claude")
    running = [{"id": "coord-1", "project": "alpha", "display_name": "Coordinator", "status": "running", "tool": "codex"}]
    with pytest.raises(OpsError, match="still running with codex"):
        ops.ensure_coordinator("alpha", ["codex", "claude"], running, creating=True, tool="claude")
    assert ops.ensure_coordinator("alpha", ["codex", "claude"], running, creating=True, tool="codex") == "coord-1"
    assert started == [("codex", "OLD-1"), ("codex", "OLD-1"), ("claude", None)]


def test_closed_projects_from_before_close_records(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("old", owner="projects")
    coordinator.write_instructions(Projects.find("old"))
    Projects.get("old").close(while_running=True)
    (Projects.meta_dir("old") / "closed.json").unlink()
    Projects.folder("unrelated").mkdir()
    Projects.create("dialogue", owner="dialogue")
    Projects.get("dialogue").close(while_running=True)
    assert [p.name for p in Projects.list(owner="projects", state=ProjectState.CLOSED)] == ["old"]
