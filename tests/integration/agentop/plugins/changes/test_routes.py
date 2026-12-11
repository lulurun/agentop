import shutil

import pytest
from fastapi.testclient import TestClient

from agentop.api import create_app
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.support.fixtures import signed_in
from tests.support.git import project
from tests.support.service import AUTH, TOKEN, QuietStream

__all__ = ["project"]


@pytest.fixture
def client(tmp_path, project):
    root = tmp_path / "plugins"
    for plugin in ("changes", "viewer"):
        shutil.copytree(DEFAULT_ROOT / plugin, root / plugin)
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        store.set_rows(
            {
                "one": {"id": "one", "tool": "fake", "session_id": "s1", "cwd": str(project), "status": "running"},
                "gone": {"id": "gone", "tool": "fake", "session_id": "s2", "cwd": str(tmp_path / "missing"), "status": "running"},
            }
        )
        yield test_client


def test_the_route_lists_a_sessions_changes(client):
    body = client.get("/api/v3/plugin/changes/changes", params={"session": "one"}, headers=AUTH).json()
    assert {r["path"] for r in body["repos"]} == {"code/app", "other/app"}
    get = lambda session: client.get("/api/v3/plugin/changes/changes", params={"session": session}, headers=AUTH).status_code
    assert get("gone") == 404 and get("nobody") == 404


def test_the_route_needs_a_token(client):
    assert client.get("/api/v3/plugin/changes/changes", params={"session": "one"}).status_code == 401


def test_the_plugin_is_on_by_default_and_fills_the_right_panel(client):
    [info] = [p for p in client.get("/api/v3/plugin/list", headers=AUTH).json() if p["id"] == "changes"]
    assert info["state"] == "enabled" and info["params"]["ui"] == ["right-panel"]


def test_turned_off_its_route_is_gone(client):
    response = client.post("/api/v3/plugin/changes/disable", headers=AUTH)
    assert response.json()["state"] == "disabled"
    assert client.get("/api/v3/plugin/changes/changes", params={"session": "one"}, headers=AUTH).status_code == 404


def test_the_viewer_diffs_a_file_in_a_nested_repository(client):
    diff = lambda **p: client.get("/api/v3/plugin/viewer/diff", params={"session": "one", **p}, headers=AUTH)
    body = diff(path="code/app/a.txt", repo="code/app", stage="unstaged").json()
    assert "+v2" in body["text"] and body["absolute"].endswith("code/app/a.txt")
    assert diff(path="other/app/a.txt", repo="code/app", stage="unstaged").status_code == 403
    assert diff(path="code/app/a.txt", repo="code/app", stage="bogus").status_code == 422
    assert diff(path="code/app/a.txt", repo="code/app", stage="staged").status_code == 404


def test_an_ended_sessions_work_dir_is_still_found(client, project, monkeypatch):
    from agentop.core import history

    monkeypatch.setattr(history, "record", lambda name: {"id": name, "tool": "fake", "session_id": "s9", "cwd": str(project)} if name == "past" else None)
    body = client.get("/api/v3/plugin/changes/changes", params={"session": "past"}, headers=AUTH).json()
    assert {r["path"] for r in body["repos"]} == {"code/app", "other/app"}
