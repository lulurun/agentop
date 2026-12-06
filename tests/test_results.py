"""Result files: the P{N}_M{m}A{a}_ prefix of a task's artifact, and reading results through the file viewer."""

import os
import shutil

import pytest
from fastapi.testclient import TestClient

from agentop import projects
from agentop.api import create_app
from agentop.plugins.relay import results
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.conftest import signed_in
from tests.test_plugins import AUTH, TOKEN, QuietStream


@pytest.mark.parametrize("name, key", [
    ("P7_M1A4_x.md", (7, "M1A4")), ("P7_M1A10_x", (7, "M1A10")), ("P7_M1A1_", None), ("P07_M1A1_x", None),
    ("P7_M1A1-2_x", None), ("p7_m1a1_x", None), ("P7_M1A1x", None),
])
def test_prefix_key_is_exact(name, key):
    assert results.prefix_key(name) == key


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "viewer", root / "viewer")
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "plugin-data")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    found = projects.create("alpha", "relay")
    base = projects.folder(found["name"])
    (base / "results").mkdir()
    (base / "results/P1_M1A1_report.md").write_text("# Done\n")
    (base / "results/P1_M1A1_blob.bin").write_bytes(b"\0\1\2")
    (tmp_path / "outside.txt").write_text("no")
    os.symlink(tmp_path / "outside.txt", base / "results/P1_M1A1_escape.txt")
    os.symlink(tmp_path, base / "results/P1_M1A1_dir")
    with TestClient(app) as test_client:
        yield test_client


def read(client, **params):
    return client.get("/api/v3/plugin/viewer/file", params={"source": "project", "project": "alpha", **params}, headers=AUTH)


def test_a_project_result_reads_as_text_through_the_file_viewer(client):
    body = read(client, path="results/P1_M1A1_report.md").json()
    assert body["text"] == "# Done\n" and body["binary"] is False and body["conversation"] is False
    assert body["absolute"].endswith("projects/alpha/results/P1_M1A1_report.md")
    assert read(client, path="results/P1_M1A1_blob.bin").json()["binary"] is True


@pytest.mark.parametrize("params, status", [
    ({"path": "../outside.txt"}, 403),
    ({"path": "results/../../outside.txt"}, 403),
    ({"path": "results/P1_M1A1_escape.txt"}, 403),
    ({"path": "results/P1_M1A1_dir/outside.txt"}, 403),
    ({"path": ".project/project.json"}, 403),
    ({"path": "results/missing.md"}, 404),
    ({"path": "results"}, 404),
    ({"path": "x", "project": "nope"}, 404),
    ({"path": "x", "project": "../alpha"}, 404),
    ({"path": "x", "project": ""}, 422),
])
def test_project_reads_stay_inside_the_project_folder(client, params, status):
    assert read(client, **params).status_code == status


def test_a_session_source_still_needs_a_session(client):
    response = client.get("/api/v3/plugin/viewer/file", params={"path": "x"}, headers=AUTH)
    assert response.status_code == 422
    assert client.get("/api/v3/plugin/viewer/file", params={"path": "x"}).status_code == 401
