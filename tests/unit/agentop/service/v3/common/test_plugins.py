import json
from pathlib import Path

import pytest

from agentop import files, plugin
from agentop.service.v3.common.plugins import PluginHost
from tests.support.broken_plugins import BROKEN, FAILS_LATER, install
from tests.support.service import QuietStream


def test_a_project_folder_work_dir_hides_its_records(tmp_path, monkeypatch):
    from agentop.core import Projects
    from agentop.service.v3.common.plugins import PluginAPI

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "home"))
    folder = Projects.create("alpha", owner="plugin").dir
    (folder / "notes.md").write_text("hi")
    assert PluginAPI.inside(folder, "notes.md") == (folder / "notes.md").resolve()
    with pytest.raises(files.OutsideRoot):
        PluginAPI.inside(folder, ".project/project.json")
    with pytest.raises(files.OutsideRoot):
        PluginAPI.inside(folder, "../other")
    outside = tmp_path / "repo"
    (outside / ".project").mkdir(parents=True)
    assert PluginAPI.inside(outside, ".project/x") == (outside / ".project/x").resolve()


def test_the_service_finds_the_built_in_plugins_and_the_extra_folders(tmp_path, monkeypatch):
    install(tmp_path / "broken")
    monkeypatch.setenv(plugin.DIRS_ENV, str(tmp_path / "broken"))
    host = PluginHost(QuietStream(), data_dir=tmp_path / "home")
    names = [folder.name for folder in host._folders()]
    assert {"dialogue", "memory", "viewer"} <= set(names)
    assert set(BROKEN) | set(FAILS_LATER) <= set(names)


def test_flags_that_cannot_be_parsed_are_moved_aside(tmp_path):
    host = PluginHost(QuietStream(), data_dir=tmp_path / "home")
    host.flags_path.parent.mkdir(parents=True)
    host.flags_path.write_text('{"memory": {"enabled": tr')
    host._write_flag("viewer", True)
    assert json.loads(host.flags_path.read_text()) == {"viewer": {"enabled": True}}
    [aside] = host.flags_path.parent.glob("plugins.json.corrupt-*")
    assert aside.read_text() == '{"memory": {"enabled": tr'


def test_flags_that_cannot_be_read_are_not_written(tmp_path, monkeypatch):
    host = PluginHost(QuietStream(), data_dir=tmp_path / "home")
    host._write_flag("memory", False)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        host._write_flag("viewer", True)
    monkeypatch.undo()
    assert json.loads(host.flags_path.read_text()) == {"memory": {"enabled": False}}
