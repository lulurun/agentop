"""/api/v3: the service's own areas (core, plugin, auth, ops, conn) and the plugins' /plugin/{id}/ routes."""

import json
import shutil
import sys

import pytest
from fastapi.testclient import TestClient

from agentop import plugin_manifest, projects
from agentop.service.app import create_app
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.conftest import signed_in
from tests.test_changes import make_repo
from tests.test_plugins import AUTH, TOKEN, QuietStore

V3 = "/api/v3"


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "work"
    app = make_repo(root / "code" / "app")
    (app / "a.txt").write_text("v2\n")
    (root / "code" / "plain").mkdir()
    (root / "notes.md").write_text("hello\n")
    return root


@pytest.fixture
def client(tmp_path, work):
    root = tmp_path / "plugins"
    for plugin in ("changes", "files", "input"):
        shutil.copytree(DEFAULT_ROOT / plugin, root / plugin)
    store = QuietStore()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as c:
        store.set_rows({"one": {"id": "one", "tool": "fake", "session_id": "s1", "cwd": str(work), "status": "running"}})
        yield c


def test_every_area_needs_a_client_token(client):
    for path in ("/plugin/list", "/conn/info", "/conn/default_cli_models", "/ops/update", "/core/projects", "/plugin/files/list?session=one"):
        assert client.get(V3 + path).status_code == 401, path
    assert client.post(V3 + "/ops/signout").status_code == 401


def test_plugins_are_listed_with_their_state_and_params_and_switch(client):
    listed = {p["id"]: p for p in client.get(V3 + "/plugin/list", headers=AUTH).json()}
    assert set(listed) == {"changes", "files", "input"}
    assert listed["files"]["enabled"] and listed["files"]["state"] == "enabled"
    assert listed["input"]["params"]["ui"] == ["terminal-input"] and listed["input"]["params"]["default_enabled"] is True

    off = client.post(V3 + "/plugin/files/disable", headers=AUTH).json()
    assert (off["enabled"], off["state"]) == (False, "disabled")
    assert client.get(V3 + "/plugin/files/list?session=one", headers=AUTH).status_code == 404
    assert client.post(V3 + "/plugin/files/enable", headers=AUTH).json()["enabled"]
    assert client.get(V3 + "/plugin/files/list?session=one", headers=AUTH).status_code == 200
    assert client.post(V3 + "/plugin/nope/enable", headers=AUTH).status_code == 404


def test_the_service_token_signs_a_client_in_and_signout_revokes_it(client):
    assert client.post(V3 + "/auth", json={"name": "phone"}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    signed = client.post(V3 + "/auth", json={"name": "phone"}, headers={"Authorization": "Bearer service-token"})
    assert signed.status_code == 201
    mine = {"Authorization": f"Bearer {signed.json()['token']}"}
    assert client.get(V3 + "/plugin/list", headers=mine).status_code == 200

    assert client.post(V3 + "/ops/signout", headers=mine).json() == {"client_id": signed.json()["client_id"]}
    assert client.get(V3 + "/plugin/list", headers=mine).status_code == 401
    assert client.get(V3 + "/plugin/list", headers=AUTH).status_code == 200


def test_conn_tells_the_host_and_keeps_default_cli_models(client, private_cli_catalogue):
    private_cli_catalogue.write_text(json.dumps({"version": 1, "tools": {"claude": {"status": "ok", "models": [{"id": "claude-opus-5-5", "label": "Opus"}]}}}))
    info = client.get(V3 + "/conn/info", headers=AUTH).json()
    assert info["name"] == "test" and {t["name"] for t in info["tools"]} >= {"claude", "codex"}
    assert {t["name"] for t in client.get(V3 + "/conn/cli_models", headers=AUTH).json()} >= {"claude", "codex"}

    defaults = client.get(V3 + "/conn/default_cli_models", headers=AUTH).json()
    assert defaults["claude"] is None
    saved = client.post(V3 + "/conn/default_cli_models", json={"claude": "opus"}, headers=AUTH).json()
    assert saved["claude"] == "claude-opus-5-5" and saved["codex"] is None
    assert client.get(V3 + "/conn/default_cli_models", headers=AUTH).json() == saved
    assert client.post(V3 + "/conn/default_cli_models", json={"nope": "x"}, headers=AUTH).status_code == 400
    assert client.post(V3 + "/conn/default_cli_models", json={"claude": "nope"}, headers=AUTH).status_code == 400


def test_the_core_is_served_under_v3_too(client):
    assert client.get(V3 + "/core/projects", headers=AUTH).status_code == 200


def test_changes_lists_repos_their_changes_and_a_diff(client):
    repos = client.get(V3 + "/plugin/changes/repos?session=one", headers=AUTH).json()
    assert repos["repos"] == ["code/app"]
    every = client.get(V3 + "/plugin/changes/changes?session=one", headers=AUTH).json()
    assert [r["path"] for r in every["repos"]] == ["code/app"]
    one = client.get(V3 + "/plugin/changes/changes?session=one&repo=code/app", headers=AUTH).json()
    assert [f["path"] for f in one["files"]] == ["a.txt"]
    assert client.get(V3 + "/plugin/changes/changes?session=one&repo=code/plain", headers=AUTH).status_code == 404
    assert client.get(V3 + "/plugin/changes/changes?session=one&repo=../..", headers=AUTH).status_code == 403
    diff = client.get(V3 + "/plugin/changes/diff?session=one&repo=code/app&path=code/app/a.txt", headers=AUTH).json()
    assert "+v2" in diff["text"]


def test_files_lists_and_reads_inside_the_folder_only(client):
    listed = client.get(V3 + "/plugin/files/list?session=one", headers=AUTH).json()
    assert {e["name"] for e in listed["entries"]} == {"code", "notes.md"}
    assert client.get(V3 + "/plugin/files/list?session=one&path=code", headers=AUTH).json()["path"] == "code"
    content = client.get(V3 + "/plugin/files/content?session=one&path=notes.md", headers=AUTH).json()
    assert content["text"] == "hello\n" and not content["binary"]
    assert client.get(V3 + "/plugin/files/content?session=one&path=../x", headers=AUTH).status_code == 403
    assert client.get(V3 + "/plugin/files/content?session=one&path=missing", headers=AUTH).status_code == 404
    assert client.get(V3 + "/plugin/files/list", headers=AUTH).status_code == 422
    assert client.get(V3 + "/plugin/files/list?session=nope", headers=AUTH).status_code == 404


def test_files_hides_a_projects_own_records(client):
    projects.create("alpha", projects.DEFAULT)
    (projects.folder("alpha") / "readme.md").write_text("hi\n")
    names = {e["name"] for e in client.get(V3 + "/plugin/files/list?project=alpha", headers=AUTH).json()["entries"]}
    assert "readme.md" in names and projects.META_DIR not in names
    assert client.get(V3 + f"/plugin/files/list?project=alpha&path={projects.META_DIR}", headers=AUTH).status_code == 403
    assert client.get(V3 + "/plugin/files/content?project=alpha&path=readme.md", headers=AUTH).json()["text"] == "hi\n"


def test_plugin_v3_routes_are_not_under_v2(client):
    assert client.get("/api/v2/plugins/files/list?session=one", headers=AUTH).status_code == 404


def test_reception_model_is_chosen_and_checked(client, monkeypatch):
    # The service loads the plugin from its own folder, as a module of its own.
    reception = sys.modules["agentop.plugins.input.reception"]
    monkeypatch.setattr(reception, "can_ask", lambda agent: agent.name in ("claude", "codex"))
    found = client.get(V3 + "/plugin/input/reception_model", headers=AUTH).json()
    assert found["chosen"] == {"tool": None, "model": None} and found["tool"] == "claude"
    assert {c["tool"] for c in found["choices"]} == {"claude", "codex"}

    chosen = client.post(V3 + "/plugin/input/reception_model", json={"tool": "codex"}, headers=AUTH).json()
    assert chosen["chosen"] == {"tool": "codex", "model": None} and chosen["tool"] == "codex"
    assert client.post(V3 + "/plugin/input/reception_model", json={"tool": "antigravity"}, headers=AUTH).status_code == 400
    assert client.post(V3 + "/plugin/input/reception_model", json={"tool": "codex", "model": "no-such"}, headers=AUTH).status_code == 400
    assert client.post(V3 + "/plugin/input/reception_model", json={}, headers=AUTH).json()["tool"] == "claude"


def test_a_renamed_plugin_keeps_its_flag_and_folder(tmp_path):
    flags = tmp_path / "plugins.json"
    flags.write_text('{"email-code": {"enabled": true}}')
    assert plugin_manifest.read_flags(flags)["email_code"] == {"enabled": True}

    (tmp_path / "email-code").mkdir()
    (tmp_path / "email-code" / "config.toml").write_text("x")
    moved = plugin_manifest.data_dir(tmp_path, "email_code")
    assert moved == tmp_path / "email_code" and (moved / "config.toml").read_text() == "x"
    assert not (tmp_path / "email-code").exists()


@pytest.fixture
def alone(tmp_path):
    from agentop.service import v3

    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "files", root / "files")
    store = QuietStore()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = v3.create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as c:
        yield c


def test_the_v3_service_runs_alone_with_no_v2(alone):
    assert alone.get(V3 + "/conn/health").json() == {"status": "ok"}
    assert alone.get("/api/v2/health").status_code in (404, 405)
    assert alone.get(V3 + "/conn/info", headers=AUTH).json()["name"] == "test"
    signed = alone.post(V3 + "/auth", json={"name": "phone"}, headers={"Authorization": "Bearer service-token"})
    assert signed.status_code == 201


def test_alone_a_plugins_routes_still_need_a_token(alone):
    assert alone.get(V3 + "/plugin/files/list?session=x").status_code == 401
    assert alone.get(V3 + "/plugin/files/list?session=x", headers=AUTH).status_code == 404  # no such session


def test_alone_the_events_socket_takes_a_v3_ticket(alone):
    ticket = alone.post(V3 + "/auth/ticket", json={"purpose": "events"}, headers=AUTH).json()["ticket"]
    with alone.websocket_connect(f"{V3}/core/events?ticket={ticket}") as ws:
        assert ws.receive_json()["type"] == "snapshot"
