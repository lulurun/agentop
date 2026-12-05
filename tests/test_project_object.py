import pytest

from agentop import core, projects
from agentop.core import events
from agentop.results import OpsError


def test_a_project_is_its_record_and_its_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    project = projects.create("alpha", "projects", "hi", "do it")
    assert (project.name, project.owner, project["welcome"], project.settings) == ("alpha", "projects", "hi", {})
    assert project.dir() == projects.root_dir() / "alpha"
    assert project.data_dir("relay") == project.dir() / ".project" / "relay" and project.data_dir("relay").is_dir()
    project.save(instructions="do it well", settings={"a": 1})
    assert projects.find("alpha")["instructions"] == "do it well" and projects.get("alpha").settings == {"a": 1}
    assert projects.find("nope") is None and projects.default().name == "default"
    project.set_layout({"left": 1})
    assert project.layout() == {"left": 1}


def test_a_projects_sessions_are_started_found_and_moved(fake_agents, tmp_path):
    alpha, beta = projects.create("alpha", "projects"), projects.create("beta", "projects")
    started = []
    off = alpha.on_session_start(started.append)
    try:
        agent = alpha.start_session(core.StartSpec(tool="fakeagent", work_dir=str(alpha.dir()), name="", display_name="dev"))
        events.drain()
        assert agent.project == "alpha" and agent.id.startswith("dev-")
        assert [e.session_id for e in started] == [agent.id]
        assert alpha.get_session("DEV").id == agent.id and alpha.get_session(agent.id).id == agent.id
        with pytest.raises(core.SessionNotFound):
            beta.get_session("dev")
        alpha.start_session(core.StartSpec(tool="fakeagent", work_dir=str(alpha.dir()), name="", display_name="dev"))
        with pytest.raises(OpsError) as several:
            alpha.get_session("dev")
        assert len(several.value.matches) == 2
        alpha.move_session(agent.id, beta)
        assert [a.id for a in beta.sessions()] == [agent.id]
    finally:
        off()
