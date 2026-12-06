import pytest

from agentop import core
from agentop.core import Project, Projects, ProjectState, Sessions, events
from agentop.results import OpsError


def test_a_project_is_its_record_and_its_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    project = Projects.create("alpha", owner="projects", welcome="hi", instructions="do it")
    assert isinstance(project, Project) and project.state is ProjectState.OPEN
    assert (project.name, project.owner, project.welcome, project.settings) == ("alpha", "projects", "hi", {})
    assert project.dir == Projects.root_dir() / "alpha"
    assert project.data_dir("relay") == project.dir / ".project" / "relay" and project.data_dir("relay").is_dir()
    project.save(instructions="do it well", settings={"a": 1})
    assert Projects.get("alpha").instructions == "do it well" and Projects.get("alpha").settings == {"a": 1}
    assert Projects.find("nope") is None and Projects.default().name == "default"
    with pytest.raises(core.ProjectNotFound):
        Projects.get("nope")
    project.set_layout({"left": 1})
    assert project.layout() == {"left": 1}
    assert {p.name for p in Projects.list()} == {"default", "alpha"}
    assert [p.name for p in Projects.list(owner="projects")] == ["alpha"]


def test_a_closed_project_keeps_its_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    project = Projects.create("alpha", owner="projects")
    project.close()
    assert project.state is ProjectState.CLOSED and project.dir.is_dir()
    assert Projects.find("alpha") is None
    [closed] = Projects.list(owner="projects", state=ProjectState.CLOSED)
    assert (closed.name, closed.state) == ("alpha", ProjectState.CLOSED)


def test_a_projects_sessions_are_started_found_and_moved(fake_agents, tmp_path):
    alpha, beta = Projects.create("alpha", owner="projects"), Projects.create("beta", owner="projects")
    started = []
    off = alpha.on_session_start(started.append)
    try:
        session = Sessions.start("fakeagent", str(alpha.dir), project="alpha", display_name="dev")
        events.drain()
        assert session.project == "alpha" and session.id.startswith("dev-")
        assert [e.session_id for e in started] == [session.id]
        assert alpha.get_session("DEV").id == session.id and alpha.get_session(session.id).id == session.id
        with pytest.raises(core.SessionNotFound):
            beta.get_session("dev")
        with pytest.raises(OpsError):
            alpha.close()
        alpha.start_session("fakeagent", display_name="dev")
        with pytest.raises(OpsError) as several:
            alpha.get_session("dev")
        assert len(several.value.matches) == 2
        alpha.move_session(session.id, beta)
        assert [s.id for s in beta.sessions] == [session.id]
    finally:
        off()


def test_a_projects_ended_sessions_are_its_past_sessions(fake_agents, tmp_path, monkeypatch):
    from agentop.core import past_session, records

    alpha = Projects.create("alpha", owner="projects")
    session = alpha.start_session("fakeagent", display_name="dev")
    records.upsert_session(session.id, {"agent_session_id": "conv-1"})
    monkeypatch.setattr(past_session.history, "last_active", lambda tool, conversation: 1000.0)
    session.stop()
    assert alpha.sessions == []
    [past] = alpha.past_sessions
    assert alpha.get_past_session(session.id) == past and past.conversation_id == "conv-1"
    with pytest.raises(core.SessionNotFound):
        Projects.default().get_past_session(session.id)
