
import pytest

from agentop import core
from agentop.core import (
    Project,
    ProjectError,
    Projects,
    ProjectState,
)


def test_a_project_is_its_record_and_its_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    project = Projects.create("alpha", owner="plugin")
    assert isinstance(project, Project) and project.state is ProjectState.OPEN
    assert (project.name, project.owner, project.settings) == ("alpha", "plugin", {})
    assert project.dir == Projects.root_dir() / "alpha"
    assert project.data_dir("relay") == project.dir / ".project" / "relay" and project.data_dir("relay").is_dir()
    project.save(settings={"a": 1})
    assert Projects.get("alpha").settings == {"a": 1}
    assert Projects.find("nope") is None and Projects.default().name == "default"
    with pytest.raises(core.ProjectNotFound):
        Projects.get("nope")
    project.set_layout({"left": 1})
    assert project.layout() == {"left": 1}
    assert {p.name for p in Projects.list()} == {"default", "alpha"}
    assert [p.name for p in Projects.list(owner="plugin")] == ["alpha"]


def test_names_and_the_default_project(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    assert Projects.is_valid_name("my-app_2") and not Projects.is_valid_name("My App") and not Projects.is_valid_name("")
    assert Projects.default().owner == Projects.CORE
    Projects.create("alpha", owner="plugin")
    assert (Projects.folder("alpha") / "code").is_dir()
    with pytest.raises(ProjectError):
        Projects.create("alpha", owner="plugin")
    assert [p.name for p in Projects.list(owner="plugin")] == ["alpha"]
    with pytest.raises(ProjectError):
        Projects.default().close(while_running=True)
    assert not Projects.kept("alpha")
    Projects.get("alpha").close(while_running=True)
    assert Projects.find("alpha") is None and Projects.folder("alpha").is_dir() and Projects.kept("alpha")
    assert [p.name for p in Projects.list(owner="plugin", state=ProjectState.CLOSED)] == ["alpha"]
    assert Projects.list(owner="dialogue", state=ProjectState.CLOSED) == []
    Projects.create("alpha", owner="plugin")
    assert Projects.list(owner="plugin", state=ProjectState.CLOSED) == []
    assert not hasattr(Projects, "remove")
